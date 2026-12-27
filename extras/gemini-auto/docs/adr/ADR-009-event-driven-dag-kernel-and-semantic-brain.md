---
id: ADR-009
applies_to: ["gtask", "task/**"]
status: accepted
---

# Event-Driven DAG Kernel and Semantic Brain Separation

> **Partially superseded by [ADR-010](ADR-010-task-typed-models-and-quota-pacing.md):** Quota-driven silent `neon -> helium` downshifting (at `60%`/`75%`), fixed `target_concurrency=2..3`, and the legacy `commander_state.md` / `sync_commander_state` sync path are retired. Current runtime uses task-typed fixed models (explicit `--fallback` only), dynamic tier-weighted per-account pacing, and `missions.json` as the single source of truth.

## Context & Commander-Mode Baseline Metrics

Operating an LLM (`neon`) as the polling Field Commander and state-keeper (`commander_state.md` + 2-minute `gtask-patrol.timer`) exposed two structural limits: low fleet utilization and lossy prose state sync (e.g., `commander_state.md` silently dropping 5 `ARCH-*` cards and leaving live `RUNNING` mission `META-03` as `PENDING` in `missions.json`).

Live baseline telemetry collected from `~/.local/share/gemini-auto/{patrol_log.jsonl,quota_state.json,missions.json,patrol_status.json}` and `docs/meta-system-audit.md` (2026-12-26 13:50–14:00 CST):

| Metric | Live 2h Window (14:00 CST) | Live 5h Window (14:00 CST) | Audit Run #4 (13:50 CST) | Target (`ADR-009`) |
| --- | --- | --- | --- | --- |
| Patrol samples | `44` | `120` | `44` | Event-driven (<5s) |
| `avg_concurrency` | `1.09` | `0.71` | `0.91` | `>= 1.5` (`2.0–2.5` nominal) |
| `idle_ratio` | `0.50` | `0.52` | `0.59` | `<= 0.25` (`<= 0.20` nominal) |
| `efficiency_alert` | `True` | `True` | `True` | `False` |
| 5h dispatches (`quota_state.json`) | `36` (`pro=18`, `pro01=18`; `26 neon`, `10 helium`) | `36` | `32` turns | Zero scheduling turns |
| Missions completed (`missions.json`) | `13 / 23` (`3 IN_PROGRESS`, `7 PENDING`, `19` ticks) | `13 / 23` | `13 / 23` | `2–3x` throughput/quota |
| 5h Quota ROI | `0.361 DONE/dispatch` (`2.77 dispatches/DONE`) | `0.361 DONE/dispatch` | `~38–41%` scheduling overhead | `~2.2x–2.7x` ROI gain |

At baseline, both online sandboxes (`pro` and `pro01`) had `4/5` free worker lease slots (`8` idle slots total), yet shared-checkout serialization and LLM polling kept `avg_concurrency <= 1.09` and `idle_ratio >= 0.50`. Meanwhile, `pro` carried `weekly_pct=66%` resetting tonight (`22:44` CST, `~34%` expiring headroom) versus `pro01` at `weekly_pct=3%` (resetting Jan 2).

## Decision

Separate **deterministic scheduling** from **semantic reasoning**:

1. **Pure Deterministic DAG Kernel (`task/dag_kernel.py`)**: Owns DAG dependency resolution, cycle/missing-dependency validation, per-repo/per-worktree/scoped mutex locking, quota-aware account and model-tier budgeting, and 2–3x concurrent dispatch selection. It performs zero I/O, zero network calls, and burns zero LLM tokens.
2. **Event-Driven Dispatcher (`task/dispatcher.py`, converged with `task/mission.py` & `task/patrol.py`)**: Reacts to lease state transitions immediately (<5s) via `inotify` using `task/dag_kernel.py` over `missions.json` as the single source of truth, enforces `task/repo_guard.py` preflight checks, and injects and records **3-Tier Agent Memory** (`task/memory.py`). Legacy `commander_state.md` / `sync_commander_state`, `patrol_queue.json`, and Macro Observer scheduling paths are retired; `gtask patrol` serves as a watchdog/keepalive (preserving `META-06` dead-stream stall recovery and running memory maintenance).
3. **Semantic LLM Brains (`neon` / `helium`, `role: "brain:<trigger>"`)**: Never run as polling schedulers or Markdown state copiers. They wake strictly on the **4 exact triggers** below and are reclaimed automatically on completion/halt.
4. **3-Tier Agent Memory (`task/memory.py`)**: Injects Top-3 relevant playbooks (`<= 900` chars) on worker dispatch (`build_prompt_memory_block`), records idempotent completion/failure outcomes and distills avoidance rules (`record_mission_outcome`), and prunes stale or low-help-rate playbooks during `gtask patrol` and `gtask meta-audit` (`run_memory_maintenance` + `get_memory_summary`).

## Architecture & Invariants

### 1. DAG Task Dependency Graph
- Every mission node declares explicit `depends_on: list[str]` (default empty).
- Upstream satisfaction requires `status == "DONE"`. Any upstream in `FAILED`, `BLOCKED`, `HALTED`, or `PARKED_NEEDS_DECISION` blocks downstream missions transitively (`dependency_failed`).
- Cycle detection (deterministic 3-color DFS) and missing-dependency checks run before selection; cyclic or broken nodes are excluded without starving unrelated acyclic branches.
- Ready `PENDING` nodes are ordered deterministically by `(priority ASC, downstream_fanout DESC, id ASC)` so critical-path unblocking missions run first.

### 2. Per-Repo / Per-Worktree Mutex Locks
- Lock key derivation (`derive_lock_key`):
  - `read_only=True`: no exclusive write lock (`""`), freely parallelizable.
  - Non-empty `worktree`: isolated lock `wt:<canonical_worktree_path>`, allowing concurrent workers on the same repository when each runs in its own Git worktree (`ADR-003`).
  - Non-empty `lock_scope` on a shared checkout: scoped lock `repo:<canonical_repo>#scope:<scope>`, allowing explicitly disjoint file/module scopes to run in parallel while still conflicting with any whole-repo lock `repo:<canonical_repo>`.
  - Default (shared checkout, no scope): whole-repo mutex `repo:<canonical_repo>`.
- Active `IN_PROGRESS` missions hold their derived locks prior to new selection, preventing write-write collisions while enabling 2–3x concurrency across disjoint repos, worktrees, or scopes.

### 3. Quota Budgeter (Reset-Window Aware)
- Hard exclusions: offline sandbox (`running=False`), halted sandbox (`AUTH_REQUIRED` / `CAPTCHA_HALT`), zero free lease slots (`active_leases >= max_leases`), `weekly_pct >= 98%`, or `turns_5h >= max_turns_5h_per_account`.
- Automatic model tier downshift (`neon -> helium`): *(superseded by `ADR-010`)* quota-driven silent downshifting at `60%`/`75%` is disabled (`task/quota.py:should_downshift_model` is a no-op returning the requested model unchanged); fallback to `helium` occurs only with explicit `--fallback`.
- Account ranking favors: (1) below soft thresholds (`current_pct < 85%`, `weekly_pct < 90%` or `weekly_reset_imminent`), (2) no downshift needed, (3) expiring weekly headroom (`weekly_reset_imminent=True` with remaining headroom), (4) lowest `current_pct`, lowest `active_leases`, lowest `turns_5h`, and account name tie-break.
- Multi-worker selection *(superseded by `ADR-010` dynamic tier-weighted per-account pacing; explicit `target_concurrency`/`max_concurrency` still honored when configured)* simulates each granted lease against a local budget copy so concurrent dispatches balance cleanly across active sandboxes.

### 4. Exact 4 Semantic-Brain Wake Triggers
LLM brains (`WakeTrigger`) wake **only** on these four conditions:
1. **`dag_decomposition`**: A mission is flagged `needs_decomposition=True` (ambiguous/epic scope requiring breakdown into DAG nodes with explicit `depends_on`, `lock_scope`, and `done_criteria`).
2. **`anti_laziness_verification`**: A worker finishes a mission (`status == "VERIFY_PENDING"` or `needs_verification=True`), requiring semantic diff/test/root-cause review before `DONE` transition (catching band-aid patches or skipped tests).
3. **`deadlock_exception`**: The kernel detects a DAG cycle, missing dependency, `HALTED`/`DEADLOCKED` mission, exhausted retry budget (`attempts >= max_attempts`), or queue deadlock (zero running and zero dispatchable while `PENDING` work remains blocked).
4. **`paradigm_rfc_reflection`**: Sustained telemetry triggers `efficiency_alert=True` (`avg_concurrency < 1.5` or `idle_ratio > 0.25` with `samples >= 3`), warranting a paradigm-level RFC/ADR review.

## Rules

- MUST: Keep `task/dag_kernel.py` pure and deterministic (zero filesystem/network/subprocess I/O, zero `global` state, zero mutation of caller inputs) and compliant with `ops/harnesscheck.py` (`<= 800` lines, cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`).
- MUST: Enforce mutex conflict checks across whole-repo locks, scoped locks, and isolated worktree locks before admitting concurrent workers.
- MUST: Restrict LLM brain wakes strictly to the 4 `WakeTrigger` enum members defined above.
- MUST NOT: Use an LLM session to poll timers, compute routine dispatch order, or maintain prose copies of `missions.json` state.

## Verify

```bash
python3 -m unittest tests.test_dag_kernel tests.test_dispatcher tests.test_memory tests.test_harness_gates
python3 ops/harnesscheck.py
```
