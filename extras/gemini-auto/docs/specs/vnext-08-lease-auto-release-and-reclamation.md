# VNEXT-08: Lease Auto-Release, Superseded-Attempt Cleanup & Quota-Saturated Reclamation

- **Status:** Implemented
- **References:** `ADR-003` (Containerized Task-Mode Worker Leases), `ADR-007` (Task Session Control Plane), `ADR-008` (Quota-Aware Routing & Patrol Loop), `ADR-009` (Event-Driven DAG Kernel)
- **Modules:** `task/reclamation.py`, `task/lifecycle.py`, `task/service.py`, `task/store.py`, `task/dispatcher.py`, `task/patrol.py`, `task/meta_audit.py`, `task/exception_wake.py`, `gtask`

## 1. Problem Statement & Root Causes

Operational forensics on `pro01` (`t_8cd882` during VNEXT-06 retry) exposed three compounding lease-retention bugs that could occupy `MAX_WORKER_LEASES = 5` slots (`ADR-003`) for hours without doing useful work:

1. **Superseded Attempt Orphaning:** Retrying or re-dispatching a mission overwrote `mission.last_task_id` without recording prior attempt IDs. Patrol only reclaimed `last_task_id` on `DONE`/`PARKED_NEEDS_DECISION` missions, leaving earlier-attempt leases open on previous sandboxes.
2. **Passive Read Idle-Timer Starvation:** `cmd_read` (`task/service.py`) unconditionally overwrote `last_activity_at = utc_now_iso()` even on `TURN_COMPLETED` leases, and `extension/bg_lease.js` bumped `lease.lastActivityAt` on `get_lease`. Because `gtask patrol` polls `cmd_read` every ~5 minutes, `TURN_COMPLETED` idle timers were perpetually reset and could never expire.
3. **Saturated-Sandbox & Autonomous-Task Retention:** Autonomous workers (`worker`, `brain:*`, `observer`, `critic`, `meta_audit`, `exception_wake`) defaulted to 1h-2h idle windows, and completed leases on 5h-quota-saturated sandboxes (`current_pct >= 95%` or active cooldown) occupied scarce worker slots even though follow-up turns could not execute before reset.

## 2. Lease Lifecycle State Machine

```
[CREATED / ATTACHED]
        |
        v
    (ACTIVE: STARTING / RUNNING / SETTLING)
        |  ^  (cmd_send / turn_seq++ clears turn_completed_at, bumps last_activity_at)
        |  |
        |  +-------------------------------+
        v                                  |
    (ACTIVE: TURN_COMPLETED) --------------+
        |   [stamps turn_completed_at ONCE; passive cmd_read/ls NEVER refreshes idle anchor]
        |
        +---> [Safe Reclamation Triggered] ---> (RELEASED; chat_url preserved, cloud history untouched)
        |
    (HALTED: AUTH_REQUIRED / CAPTCHA_HALT / CARD_BLOCKED / TAB_CLOSED)
        |
        +---> [Current mission / interactive] ---> Preserved for noVNC / surfaced as orphaned_halted_lease
        +---> [Superseded attempt / terminal mission / superseded control] ---> (RELEASED; chat_url preserved)
```

### Universal Safety Invariant (`is_lease_safe_to_reclaim`)

No automatic reclamation path may release a lease while **any** of the following holds:
- `is_generating == True`
- `has_pending_card == True`
- `active_streams > 0`
- `keep_warm == True` or `pinned == True` (explicit protection; bypassed only by explicit user `gtask rm`)

All reclamation paths invoke `cmd_rm` **without** `purge_opts`, preserving canonical `chat_url` in `tasks.json` (`status = "RELEASED"`) and leaving cloud Gemini history intact (`ADR-004`).

## 3. Idle-Timer Anchor Semantics

For `TURN_COMPLETED` leases, `resolve_idle_anchor_ts(lease, task)` determines idle age strictly in this order:
1. `lease.turn_completed_at` (forward-compatible extension field)
2. `task.turn_completed_at` (stamped once by host `cmd_read` or `reconcile_account` when `TURN_COMPLETED` is first observed with no active streams/generation/cards)
3. `task.completed_at`
4. Legacy fallback (only when no completion timestamp exists): `lease.last_activity_at` -> `task.last_activity_at` -> `task.updated_at`

Passive `cmd_read` (`_apply_lease_update`) and `cmd_ls` (`reconcile_account`) **never** bump `last_activity_at` on `TURN_COMPLETED` or `HALTED` leases. Only active execution (`RUNNING`/`STARTING`/`SETTLING`), `turn_seq` advancement, `cmd_send`, or `cmd_stop` refreshes `last_activity_at` (and `cmd_send` / `turn_seq` advancement clears `turn_completed_at`). Because host-side `task.turn_completed_at` takes precedence over `lease.last_activity_at`, host pruning is immediately immune to legacy extension `get_lease` timestamp refreshes without requiring an extension reload or causing `ext_version_drift`.

## 4. Reclamation Precedence & Triggers

During `gtask patrol` and `gtask dispatch`, reclamation executes in strict precedence order:

1. **Dispatcher Superseded & Completed Mission Cleanup (`task/dispatcher.py`, `task/reclamation.py`)**
   - Every dispatch appends prior `last_task_id` and new `task_id` to `mission.attempt_task_ids` (deduplicated, order-preserving).
   - If a prior attempt was superseded, `release_superseded_task_quietly` immediately releases it if it is `TURN_COMPLETED` or `HALTED` and passes `is_lease_safe_to_reclaim`. Still-running prior attempts remain tracked in `attempt_task_ids` for patrol reclamation once finished.
   - `reconcile_running_missions` enforces `cfg.auto_release_completed` on `IN_PROGRESS -> VERIFY_PENDING` transitions and across already-terminal (`DONE`, `VERIFY_PENDING`, `PARKED_NEEDS_DECISION`, `FAILED`) and superseded mission attempts.
2. **Idle & Explicit `--auto-release` Pruning (`task/lifecycle.py`, `gtask prune`)**
   - Tasks created or attached with `--auto-release` (`auto_release: true`) — including all autonomous workers (`worker`, `brain:*`, `meta_audit`, `critic`, `exception_wake`) — are reclaimed immediately once `TURN_COMPLETED` and safe.
   - Interactive user sessions (`auto_release` unset/false) retain the default `2h` idle window (`DEFAULT_IDLE_SPEC = "2h"`, or explicit `--idle` override) anchored to `turn_completed_at`.
3. **Patrol Terminal & Superseded Mission Cleanup (`task/reclamation.py:reclaim_mission_leases`)**
   - Reclaims `last_task_id` and all `attempt_task_ids` for terminal/verifying missions (`DONE`, `PARKED_NEEDS_DECISION`, `VERIFY_PENDING`, `FAILED`), plus all `tid != last_task_id` in `attempt_task_ids` for active/retried missions, covering `TURN_COMPLETED`, `HALTED`, and `META-06` dead-stream stalled tabs.
4. **Patrol Autonomous Control-Role Cleanup (`task/patrol.py`)**
   - Immediately reclaims safe `TURN_COMPLETED` leases for `meta_audit`, `brain:*`, `observer`, `critic`, `exception_wake`, and any `auto_release: true` task.
   - Reclaims superseded `HALTED` control leases; surfaces remaining non-superseded `HALTED` leases with live Chrome tabs as `orphaned_halted_lease`.
5. **Quota-Saturated Sandbox Proactive Reclamation (`task/reclamation.py:reclaim_saturated_sandbox_leases`)**
   - An online sandbox (`running == True` and `auth_state == "OK"`) is saturated when `usage.current_pct >= 95` (`SATURATED_5H_PCT`) or when an active cooldown matches `"*"` or the task model.
   - Patrol proactively reclaims safe `TURN_COMPLETED` leases on saturated sandboxes (respecting `keep_warm`/`pinned` protection), freeing slots ahead of reset while preserving `chat_url` for re-attachment via `gtask attach`.

## 5. Verification

- Unit test suite: `tests/test_vnext08_reclamation.py` covering:
  - Superseded-attempt tracking and quiet release on retry/re-dispatch and patrol (including `HALTED` prior attempts and preservation of still-`RUNNING` attempts).
  - `cmd_read` and `cmd_ls` immunity for `TURN_COMPLETED` idle timers (even when extension `lease.last_activity_at` is refreshed).
  - Quota-saturated sandbox reclamation (`current_pct >= 95%` and active cooldown) with `keep_warm`/`pinned` protection.
  - Explicit `--auto-release` opt-in vs. default 2h interactive user session preservation.
- Full regression suite: `python3 -m unittest discover -s tests -p "test_*.py" -v` and `tests.test_harness_gates`.
