# `gemini-auto` Backend Bug Registry & Hardening Plan

> Created: 2026-12-13  
> Scope: `extras/gemini-auto/app/*.py` (8 backend modules)  
> Sources: Live outage forensics (2026-12-13 `Mode: guard | Auth: AUTH_REQUIRED` deadlock + 48× `tab_rotated` loop) and GPT-6.2 Sol contract-level architectural audit (`~/tmp/sol_gauto_audit.md`).

---

## 1. Recorded Structural Bugs

### B1 (High) — Lease admission, target attachment, and passive eviction lack a single ownership commit point
- **Files**: `app/tab_pool.py` (`reserve_lease_tab`, `attach_target_info`, `reconcile_targets`, `evict_tab`), `app/pool_sync.py`
- **Root cause**: `reserve_lease_tab` checks `active_lease_count() >= MAX_WORKER_LEASES` without holding `self.lock`, calls `create_target()`, and only registers `_pending_leases` afterwards. Concurrent RPC calls can exceed 5 leases; `Target.targetCreated` and RPC `attach_target_info` can double-attach the same target; `evict_tab` does not verify current role/identity and can close a tab promoted to `LEASED`; `reconcile_targets` can prune a newly created target using a stale `Target.getTargets` list.

### B2 (High) — `TURN_COMPLETED` can settle from the previous turn's evidence
- **Files**: `app/lease_rpc.py` (`send_turn`, `_refresh_from_dom`, `compute_lease_status`)
- **Root cause**: `send_turn` increments `turn_seq` and clears `saw_turn_activity` *before* waiting on `ActuationLock`, while `_baseline_resp` and browser `phaseTracker` are only updated once actuation begins/completes. A concurrent `GET /v1/leases/<id>` reads the previous turn's `COMPLETED` phase and `respCount > old_baseline`, setting `saw_turn_activity = True` and prematurely settling the new turn as `TURN_COMPLETED`.

### B3 (High) — Gap between browser submit, RPC failure, and target cleanup
- **Files**: `app/cdp_port.py` (`actuate_lease_turn`, `_select_tab_mode`), `app/lease_rpc.py` (`create_lease`, `send_turn`, `release_lease`), `app/tab_pool.py` (`release_lease_tab`)
- **Root cause**: Exceptions after `clickSubmit()` (URL polling or Hub baseline restore) return `502 ERR_ACTUATION_FAILED`, leaving `send_turn` with mutated `difficulty`/`turn_seq` or tearing down an already-submitted lease; `selectModeId()` returning `ok: false` is ignored; `create_lease`/`send_turn` lack idempotent `request_id`; `release_lease_tab` removes indexes before calling swallow-all `close_target()`, allowing failed closes to be re-attached as `PASSIVE`.

### B4 (High) — Dual mode state & cross-thread page-config overwrite
- **Files**: `app/supervisor.py` (`reload_control`, `check_lifecycle_breakers`), `app/tab_pool.py` (`set_guard_mode`, `_push_tab_guard`), `app/lease_rpc.py` (`ensure_ready`), `app/cdp_port.py` (`update_boot_script`)
- **Root cause**: `Supervisor.mode` and `SessionPool.mode` drift across main thread (`control.json`) and RPC threads (`/v1/wake`, auto-wake). Concurrent `set_guard_mode` calls push boot scripts without a monotonic config generation, allowing a paused `guard` wake to overwrite a newer `login` disable. Partial `update_boot_script` failure keeps a removed `boot_script_id`.

### B5 (High) — Event reordering in `drain_events` & unconfirmed auth samples
- **Files**: `app/supervisor.py` (`drain_events`), `app/tab_health.py` (`is_pre_nav_echo`, `classify_pool_auth`), `app/tab_pool.py` (`on_detached`, `_recompute_auth_and_workers`)
- **Root cause**: `drain_events` processes all `page_push` events before deferred `Page.loadEventFired`, so a real post-load redirect arriving in the same batch is judged against stale `last_nav_ts` and can be dropped by `is_pre_nav_echo`. `classify_pool_auth` includes `pending_auth_sample` tabs and `on_detached` does not recompute pool auth when the sole evidence tab closes.

### B6 (High) — Half-open CDP connection & `ActuationLock` blocking main guard loop
- **Files**: `app/cdp_client.py` (`_connect`, `_read_loop`, `call`), `app/cdp_port.py` (`actuate_lease_turn`), `app/lease_rpc.py` (`ensure_ready`)
- **Root cause**: `CDPConnection` disables read timeout after handshake and never pings/fails half-open sockets; `call()` timeout starts only after acquiring `_tx_lock` and sending; `/v1/health` ignores transport health. `ActuationLock.send_turn()` wraps `_wait_for_composer()` (up to 12s) and `_await_post_submit_url()` (up to 6s), blocking the Supervisor main thread whenever `need_trusted_click` contends for the lock.

### B7 (Moderate) — Hub sidebar authority & stale snapshot inside `sync_workers`
- **Files**: `app/tab_health.py` (`authoritative_sidebar_links`), `app/tab_pool.py` (`_apply_state_push`), `app/pool_sync.py` (`_elect_healthy_hub`, `sync_workers`)
- **Root cause**: `authoritative_sidebar_links` falls back to non-Hub passive tabs (violating ADR-002); empty `sidebarLinks` arrays are ignored instead of clearing stale entries; `_elect_healthy_hub` does not require `has_app_shell`; `sync_workers` reuses pre-election/pre-prune `tabs` and `links` for `mounted_urls()`.

### B8 (Moderate) — `events.jsonl` rotation race & `status.json` snapshot/contract drift
- **Files**: `app/state_store.py` (`log_event`), `app/tab_pool.py` (`summary`), `app/supervisor.py` (`write_status`)
- **Root cause**: Concurrent `log_event` calls can race between append and `>1.2MB` `os.replace()` rotation, dropping events. `summary()` samples `tabs` and `active_lease_count()` under separate lock acquisitions. Entering `standby` sets `running: false` in `status.json` even though the supervisor process and RPC socket remain alive.

---

## 2. Architecture Invariants to Enforce

1. **Atomic ownership & capacity**: Lease capacity reservation (`_reserved_leases` + `_pending_leases` + `LEASED`), target attachment deduplication (`_attaching_tids`), closing quarantine (`_closing_tids`), and role-checked passive eviction (`evict_tab(..., expect_role="PASSIVE")`) commit under `SessionPool.lock`.
2. **Single mode & monotonic config generation**: `SessionPool.mode` is the single source of truth; every mode transition increments `_config_gen`, and `_push_tab_guard` aborts stale generations.
3. **Turn serialization & submission boundary**: Per-lease lock serializes `send`/`stop`/`release`; `turn_dispatching` prevents previous-turn DOM/push evidence from settling a queued turn; `ActuationLock` protects only the minimal foreground UI submit window (not composer/URL polling); `create`/`send` accept idempotent `request_id`.
4. **Causal event ordering & strict Hub authority**: `drain_events` preserves arrival order (`page_loaded` before subsequent `page_push`); `classify_pool_auth` ignores unconfirmed `pending_auth_sample` tabs and re-evaluates on detach; `authoritative_sidebar_links` accepts only a healthy `has_app_shell` Hub and respects empty lists.
5. **Bounded transport & atomic persistence**: `CDPConnection` enforces end-to-end monotonic call deadlines, frame-size caps, idle Ping/Pong liveness, and `/v1/health` transport checks; `events.jsonl` serializes append/rotate under a lock; `status.json` publishes single-lock snapshots with accurate `running` semantics.

---

## 3. Execution Plan

| Phase | Target Bugs | Scope | Verification |
| :--- | :--- | :--- | :--- |
| **Phase 1 (P0)** | B1, B4, B7, B8 | `app/tab_pool.py`, `app/pool_sync.py`, `app/tab_health.py`, `app/supervisor.py`, `app/state_store.py` | Atomic lease reservation, attach dedup, role-checked eviction, monotonic `_config_gen`, single mode source, causal `drain_events`, strict Hub sidebar, locked `events.jsonl`, single-lock `summary()`. |
| **Phase 2 (P1)** | B2, B3, B6 | `app/lease_rpc.py`, `app/cdp_port.py` | Per-lease lock, `turn_dispatching` settlement barrier, idempotent `request_id`, shrink `ActuationLock` outside composer/URL waits, post-submit non-fatal URL/restore handling, strict `selectModeId` check. |
| **Phase 3 (P2)** | B5, B6 | `app/cdp_client.py`, `app/tab_pool.py`, `app/lease_rpc.py` | Monotonic end-to-end `call()` deadline, 16 MiB frame limit, idle WS Ping/Pong liveness, `/v1/health` CDP liveness check. |
| **Phase 4 (Verify)** | B1–B8 | `tests/test_supervisor_unit.py` + live container | Add 4 concurrent/interleaving regression tests + `ops/harnesscheck.py` + full `unittest` + live container hot-reload check. |
