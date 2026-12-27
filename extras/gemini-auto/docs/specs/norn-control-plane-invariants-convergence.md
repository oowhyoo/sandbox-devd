# Norn Control-Plane Invariants Convergence

## 1. Problem & Release Scope

- **Problem Statement:** Across L3 Runs #43–#50 (`NORN-33`–`NORN-46`), Norn's control plane entered a self-amplifying maintenance loop caused by five structural defects: (1) duplicated state/lifecycle gates across modules causing bypass bugs (`cmd_prune` bypassing `reclamation.py` grace windows; `dispatcher.py` bypassing `mission.py` clean-worktree gates; split-scale `VERIFY_PENDING` accounting between `dag_kernel.py` and `sentinel.py`), (2) edge-triggered transitions without level-triggered reconciliation leaving orphan cards stuck indefinitely (`NEEDS_MERGE` with `commit_count=0`), (3) over-trusting noisy browser DOM signals (`TURN_COMPLETED`, `sidebar_signal_changed`) over deterministic host-side truth (`devd` activity, git worktree state), (4) unscoped telemetry polluting L3 sensors (passive user tabs driving `devd_error_rate` to 65%; `info` logs evicting `warn/error` diagnostics), and (5) four core modules pinned at the 800-line ceiling (`patrol.py`, `mission.py`, `dispatcher.py`, `meta_audit.py`) with additive patches instead of structural consolidation.
- **Solution & Release Boundary:** Stabilize Norn's control-plane base before layering new capabilities (`NORN-44`, `NORN-47`) via two sequential, strictly bounded consolidation slices:
  1. **`NORN-48` (Single-Source Invariant Predicates & Control-Plane Deduplication):** Extract the 3 authoritative lifecycle/pipeline predicates into `task/invariants.py`, enforce host `devd` activity veto over transient DOM `TURN_COMPLETED`, and delete duplicated gate logic from the 4 hot files.
  2. **`NORN-49` (Level-Triggered State Reconciler + Sensor Isolation & L3 Oscillation Damping):** Add an idempotent per-tick reconciler (`task/reconciler.py`) to converge orphan mission states, isolate Norn telemetry from passive user tabs, protect `warn/error` diagnostics from `info` eviction, and bound consecutive L3 self-infra enqueues.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Add narrow command allowlists, permission cages, or anti-prompt-injection restrictions on `task/spool.py` (keep default-trust host execution).
- DO NOT: Add external push notifications or chat webhooks (keep concise local logs).
- DO NOT: Rewrite the MV3 browser extension architecture, `app/bridge.py`, or `missions.json` top-level schema.
- DO NOT: Introduce new product features (`NORN-44` retry ceiling / `NORN-47` Condition Watchers remain downstream after this base convergence merges).

## 3. User Stories

1. As the Norn operator, I want every lease-reclaim, verify-entry, and pipeline-progress check to share a single authoritative predicate, so fixing a lifecycle rule in one place never leaves a bypass bug in another module.
2. As the Norn operator, I want `patrol` to level-reconcile orphan mission states automatically on every tick, so cards produced under transient failures (such as `NEEDS_MERGE` with `0` commits or stranded `VERIFY_PENDING` cards) converge without manual intervention.
3. As the Norn operator, I want Norn's sensors isolated from my interactive browser tabs and bounded against self-infra patch storms, so L3 spends quota on real systemic issues instead of oscillating on telemetry noise.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:** `extras/gemini-auto/task/` (control plane). Introduce at most two small, deep modules (`task/invariants.py <= 250L`, `task/reconciler.py <= 220L`) and **reduce** line counts in `patrol.py`, `mission.py`, `dispatcher.py`, `meta_audit.py`, `reclamation.py`, `lifecycle.py`, `dag_kernel.py`, and `sentinel.py` by removing duplicated predicates (target `<= 720L` for each of the 4 hot files, strictly `<= 800L` per repo harness).
- **Public Interfaces & Contracts:**
  1. **`task/invariants.py` (Single Source of Truth):**
     - `can_reclaim_lease(role: str, lease: Mapping, task: Mapping, *, now_ts: float, recent_devd_sid_ts: Mapping[str, float] | None = None, grace_sec: int = 180) -> tuple[bool, str]`
       - Sole authority called by `reclamation.py` (`safe_reclaim_completed_task`), `lifecycle.py` (`_is_idle_completed` / `cmd_prune`), and `patrol.py` (`_reclaim_completed_control_leases`).
       - **Host-Truth Veto:** If `task`'s `sid` has host `devd/audit.jsonl` activity within `grace_sec` of `now_ts`, returns `(False, "recent_devd_activity")` regardless of browser DOM `TURN_COMPLETED`.
     - `can_enter_verify(mission: Mapping, worktree_state: Mapping) -> tuple[bool, str]`
       - Sole authority called by `mission.py` (`gtask mission done`) and `dispatcher.py` (`TURN_COMPLETED -> VERIFY_PENDING`).
       - For `read_only=True` missions, bypasses git commit requirement; for code missions, requires `ahead_count >= 1` and `dirty == False`.
     - `classify_pipeline_progress(missions: Sequence[Mapping], *, now_ts: float | None = None) -> dict`
       - Sole authority called by `dag_kernel.py` (`_is_queue_stalled`, `_has_unhandled_halt_or_deadlock`) and `sentinel.py` (`is_mission_runnable_now`, `detect_concurrency_starvation`).
       - Computes transitive `scheduled_wait` closure once; separates `active_workers` (`IN_PROGRESS`), `active_verifications` (`VERIFY_PENDING`), and `ready_pending` (unblocked `PENDING` excluding transitive `scheduled_wait`), ensuring `dag_kernel` counts `active_workers + active_verifications` as active progress while `sentinel` worker starvation compares `ready_pending` strictly against `active_workers`.
  2. **`task/reconciler.py` (Level-Triggered Patrol Reconciler):**
     - `reconcile_orphan_missions(missions: list[dict], *, active_leases: Mapping[str, dict], worktree_probe: Callable, now_ts: float) -> list[dict]`
       - Executed deterministically once per `patrol` tick before dispatch/supervision; returns structured reconciliation actions for `patrol_status.json`.
  3. **Sensor Isolation & L3 Throttle (`task/silent_friction.py`, `task/anomalies.py`, `task/meta_efficacy.py`):**
     - `summarize_devd_audit(..., norn_sids: set[str] | None = None)` computes `devd_error_rate` strictly over records matching known Norn task `sid`s (tracking non-Norn interactive tab errors separately as `external_nonzero_exits` without polluting Norn efficacy).
     - `warn`/`error` diagnostics are written to a dedicated ring/file (or protected bucket) so high-frequency `info` events cannot evict `reload_budget_exhausted` or auth/bridge alerts.
     - `enqueue_or_enrich_infra_finding(...)` enforces `MAX_SELF_INFRA_ENQUEUED_PER_2H = 2` (non-P0): beyond cap, appends concise `l3_evidence` to the most relevant open `NORN-*` card instead of creating another chained patch mission.
- **Non-Functional Budgets:** All invariant checks and reconciliation steps are deterministic, idempotent, pure-Python (zero LLM tokens), and execute in `< 50ms` per patrol tick. Every Python file remains `<= 800` lines with function complexity `<= 15`, nesting `<= 4`, params `<= 5`.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Transient DOM TURN_COMPLETED` | Control-plane (`critic`/`meta_audit`/`brain`) or worker tab reports `TURN_COMPLETED` while `devd` saw activity `< 180s` ago | `can_reclaim_lease` returns `(False, "recent_devd_activity")`; both `patrol` and `cmd_prune` skip reclamation |
| `Zero-Commit Worker Completion` | Code mission hits `TURN_COMPLETED` or `gtask mission done` with `ahead_count == 0` or `dirty == True` | `can_enter_verify` returns `(False, reason)`; never enters `VERIFY_PENDING`; requeues to `PENDING` with commit-required note (or rejects CLI done) |
| `Orphan NEEDS_MERGE (0 commits)` | Existing `NEEDS_MERGE` card has `commit_count == 0` and uncommitted worktree changes | Reconciler auto-drops (`AUTO_DROPPED` + worktree cleanup) if `priority >= 15` routine auto task; otherwise requeues to `PENDING` (bounded by `max_attempts`) |
| `Stranded VERIFY_PENDING` | Card in `VERIFY_PENDING` with `verified=False` and no live Critic lease (`RELEASED`/missing beyond grace) | Reconciler clears stale `critic_already_dispatched` marker so supervision re-dispatches cleanly |
| `Passive User Tab Polling 404` | Interactive non-Norn tab generates `devd` 404s or nonzero exits | Excluded from Norn `devd_error_rate`; recorded only in `external_nonzero_exits`; never triggers `REGRESSED` or L3 wake |
| `High-Frequency Info Log Burst` | Extension emits rapid `info` diagnostics (`sidebar_signal_changed`, etc.) | `warn`/`error` records remain intact in protected diagnostic log; L3 always sees triggering `warn`/`error` event |
| `L3 Self-Infra Storm` | L3 attempts to enqueue a 3rd non-P0 `NORN-*` infra card within 2 hours | Enqueue throttled; evidence merged into existing open `NORN-*` card (`enriched=True`, no new card created); `severity="P0"` remains exempt per `NORN-39` |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Unified Reclaim Gate):** WHEN `cmd_prune` (`lifecycle.py`), `safe_reclaim_completed_task` (`reclamation.py`), or `_reclaim_completed_control_leases` (`patrol.py`) evaluates a finished lease WHILE the task's `sid` has host `devd` activity within `grace_sec` THE SYSTEM SHALL delegate to `task/invariants.can_reclaim_lease` and refuse reclamation across all three paths.
- **AC-2 (Unified Verify-Entry Gate):** WHEN a non-read-only mission reaches `TURN_COMPLETED` in `dispatcher.py` OR `gtask mission done` in `mission.py` IF `ahead_count == 0` or `dirty == True` THE SYSTEM SHALL reject `VERIFY_PENDING` entry via `task/invariants.can_enter_verify`.
- **AC-3 (Unified Pipeline Progress Scale):** WHEN `dag_kernel.py` evaluates stalled-queue deadlock OR `sentinel.py` evaluates worker concurrency starvation THE SYSTEM SHALL consume `task/invariants.classify_pipeline_progress` so `VERIFY_PENDING` counts as active progress in deadlock detection and never inflates worker starvation demand.
- **AC-4 (Level-Triggered Orphan Convergence):** WHEN `patrol` runs `reconcile_orphan_missions` on a `NEEDS_MERGE` mission with `commit_count == 0` (or a `VERIFY_PENDING` mission whose Critic lease is absent/released) THE SYSTEM SHALL deterministically converge it (requeue, `AUTO_DROPPED` for routine `P >= 15`, or clear stale Critic lock) idempotently on a single tick.
- **AC-5 (Sensor Isolation & Log Protection):** WHEN non-Norn `sid`s produce `devd` errors OR high-frequency `info` diagnostics rotate the primary log THE SYSTEM SHALL keep Norn `devd_error_rate` unaffected and preserve recent `warn`/`error` diagnostics for L3 inspection.
- **AC-6 (L3 Self-Infra Throttle & File Budget):** WHEN L3 attempts `> 2` non-P0 self-infra enqueues within 2 hours THE SYSTEM SHALL enrich an existing open `NORN-*` card instead of creating a new card, AND all modified files in `extras/gemini-auto/task/` SHALL remain `<= 800` lines with `./ops/verify-harness.sh` passing.

## 7. Testing Decisions & Seams

- **Public Seams:**
  - `task/invariants.py` unit seam: table-driven tests covering all 3 predicates (`can_reclaim_lease`, `can_enter_verify`, `classify_pipeline_progress`) plus integration assertions that `lifecycle._is_idle_completed`, `reclamation.safe_reclaim_completed_task`, `dispatcher`, `mission`, `dag_kernel`, and `sentinel` produce identical decisions.
  - `task/reconciler.py` behavioral seam: idempotency tests (running `reconcile_orphan_missions` twice produces zero actions on pass 2) across `NEEDS_MERGE(commit_count=0)`, stranded `VERIFY_PENDING`, and dead-lease `IN_PROGRESS`.
  - `task/silent_friction.py` & `task/meta_efficacy.py` seams: synthetic `devd/audit.jsonl` mixing Norn and non-Norn `sid`s, and 2h self-infra throttle boundary tests.
- **Prior Art:** Mirror existing test style in `tests/test_norn39_p0_fast_lane_and_firewall.py` and `tests/test_harness_gates.py`; run full `python3 -m unittest discover -s tests -p "test_*.py"` and `./ops/verify-harness.sh`.
