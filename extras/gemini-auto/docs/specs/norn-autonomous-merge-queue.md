# Spec: Single-Writer Autonomous Merge Queue (`ADR-011`)

## 1. Problem & Architectural Goal
Today, Norn's merge responsibility is split across four loosely coupled modules (`task/integrator.py`, `task/primary_commit.py`, `task/epic_gate.py`, and ad-hoc `commit_worker` dispatches). Verified missions enter `NEEDS_MERGE` whenever an inline integration attempt fails, and `reconcile_needs_merge_missions()` only retries a narrow subset of dirty-primary reasons. As a result, verified work routinely strands whenever a new failure class appears (`ephemeral_worktree_failed`, primary harness gate failure, transient git lock, etc.).

**Goal:** Converge all post-verification branch integration into a single-owner, per-`(repo, target_branch)` serialized **Autonomous Merge Queue** (`task/merge_queue.py`) that:
1. Drains every verified branch to `DONE` autonomously via a 3-tier funnel (Tier 0 deterministic → Tier 1 `merge_agent` → Tier 2 `PARKED_NEEDS_DECISION` on redline/exhaustion);
2. Eliminates all reason-based retry whitelists;
3. Maintains 100% backward compatibility with existing `missions.json` (`NEEDS_MERGE`), `home-hub` Norn Console, and all 679+ existing tests.

---

## 2. State Machine & Backward-Compatible `missions.json` Migration

### 2.1 Canonical Queue States
| State | Meaning | Owner |
| :--- | :--- | :--- |
| `READY_TO_MERGE` | Verified mission queued for target-branch integration (replaces new entries to `NEEDS_MERGE` after Phase 2). | `MergeQueueController` |
| `MERGING` | Optional transient sub-state (stored in `mission["merge_queue"]["phase"]`: `TIER0` / `TIER1_AGENT_ACTIVE` / `COOLDOWN`) while `status` remains `READY_TO_MERGE` (or `NEEDS_MERGE` in Phase 1). | `MergeQueueController` |
| `DONE` | Integrated into `target_branch`, post-merge `runtime_sync` + `auto_push` triggered (for `main`), worktree cleaned, archived. | Terminal |
| `PARKED_NEEDS_DECISION` | Hard security/authority redline OR `merge_attempts >= max_merge_attempts` (default `2`). Surfaces in `needs_human_action` with exact digest. | Human |

### 2.2 Zero-Downtime Migration of Legacy `NEEDS_MERGE`
To avoid breaking `home-hub` (`BLOCKER_STATUSES`), `gtask board`, `blocker_routing.py`, or any in-flight `missions.json` during rollout:
- Define `MERGE_QUEUE_STATUSES = frozenset({"READY_TO_MERGE", "NEEDS_MERGE"})`.
- **Phase 1 (Controller Introduction)**: Keep existing `NEEDS_MERGE` writes intact, but route `patrol` supervision through `MergeQueueController.drain_queue()`, which treats **both** `READY_TO_MERGE` and `NEEDS_MERGE` identically.
- **Phase 2 (Status Cutover)**: Emit `READY_TO_MERGE` for newly verified missions entering the queue (with `merge_queue` metadata block), while continuing to read/drain any legacy `NEEDS_MERGE` entries automatically until zero remain.
- **Blocker Routing Alignment (`task/blocker_routing.py`)**:
  - `READY_TO_MERGE` (and `NEEDS_MERGE` while `merge_attempts < max_merge_attempts` and not redlined) is classified as **autonomous in-progress work**, NOT `needs_human_action` and NOT a DAG deadlock!
  - Only `PARKED_NEEDS_DECISION` (redline or Tier 1 exhaustion) surfaces to `needs_human_action`.

### 2.3 `mission["merge_queue"]` Schema (Additive, Optional)
```json
"merge_queue": {
  "target_branch": "main",
  "source_branch": "mission/norn-xx",
  "phase": "TIER1_AGENT_ACTIVE",
  "attempts": 1,
  "max_attempts": 2,
  "last_tier0_reason": "cherry_pick_conflict",
  "last_error_tail": "CONFLICT (content): Merge conflict in task/patrol.py",
  "last_fingerprint": "a1b2c3d4e5f6",
  "agent_task_id": "t_9a8b7c",
  "updated_at": "2026-12-28T18:30:00Z"
}
```

---

## 3. Single-Writer `MergeQueueController` Design (`task/merge_queue.py`)

### 3.1 Per-`(repo_root, target_branch)` Serialization
- Group all missions in `MERGE_QUEUE_STATUSES` by `(canonical_repo_root, target_branch)` where `target_branch = mission.get("integration_branch") or primary_branch`.
- Order items within each group by `(priority ASC, verified_at ASC, created_at ASC)` so higher-priority / older verified work integrates first.
- Acquire per-target lock (`<state_dir>/locks/merge_<sha1(repo+branch)[:12]>.lock`) — **at most 1 active merge or 1 active `merge_agent` per `(repo_root, target_branch)` at any time**.
- Multiple distinct repos or distinct `epic/*` branches drain in parallel safely.

### 3.2 Three-Tier Self-Healing Funnel (Zero Reason Whitelists)

#### Hard Redline Check (Pre-Tier 1 Gate — Never Auto-Bypassed)
Only these explicit redlines skip Tier 1 and escalate directly to `PARKED_NEEDS_DECISION`:
1. `secret_detected` (credentials, `.env`, keys/tokens in diff or dirty tree);
2. `guarded_harness_files_touched` when `mission["allow_guarded"]` is `False`;
3. `primary_harness_tampered` (tampered harness scripts on primary checkout);
4. `branch_missing_and_unrecoverable` (source branch deleted and worktree gone with 0 commits).

#### Tier 0 — Deterministic 0-Token Integration
For the head mission of a `(repo_root, target_branch)` queue:
1. Run `integrate_mission_worktree(...)` (which already covers clean fast-forward, cherry-pick, clean secondary worktree reuse, verification side-effect auto-revert, and safe deterministic primary-checkout commit when `auto_commit_primary=True`).
2. If `INTEGRATED` or `NO_CHANGES`:
   - Transition mission to `DONE`, run post-merge hooks (`runtime_sync`, `auto_push` for `main`), clean worktree, release lease, archive, and **immediately advance to the next item in the same `(repo, target_branch)` queue** in the same tick!
3. If Tier 0 fails with a non-redline error (ANY reason: `cherry_pick_conflict`, `primary_commit_harness_gate_failed`, `primary_commit_test_failed`, `primary_commit_diff_too_large`, `integration_branch_worktree_dirty`, `ephemeral_worktree_failed`, `worktree_uncommitted_changes`, or any unknown git error):
   - Proceed directly to **Tier 1**.

#### Tier 1 — Autonomous `merge_agent` (Unified Replacement for Ad-Hoc `commit_worker`)
1. **Single-Flight Check**: If an active `merge_agent` task (`agent_task_id` in `RUNNING`/`STARTING`/`ACTIVE`) is already running for this `(repo_root, target_branch)`, skip this tick without spawning a duplicate.
2. **Completion Reconciliation**: If a previous `merge_agent` reached `TURN_COMPLETED`/`RELEASED`, immediately re-run Tier 0 verification/integration once before counting another failure!
3. **Cooldown & Budget Check**:
   - Compute state fingerprint `sha1(target_head + source_head + dirty_tree_fp + tier0_reason)`.
   - If `attempts >= max_attempts` (`2`): escalate to **Tier 2** (`PARKED_NEEDS_DECISION`).
   - If same fingerprint was dispatched within `cooldown_sec` (default `300s`): defer cleanly until cooldown expires or state changes.
4. **Dispatch `merge_agent`** (`role: "merge_agent"`, `model: "neon"`, `worktree: False` on `repo_root` with exclusive target lock):
   - Prompt provides exact context: `repo_root`, `source_branch`, `target_branch`, `worktree_path`, `last_tier0_reason`, `last_error_tail` (bounded <= 1200 chars), and `blocked_mission_ids`.
   - Contract: resolve the exact blocker (split/fix dirty primary tree, resolve merge/cherry-pick conflict onto `target_branch`, fix failing gate/tests without `--no-verify`, never touch secrets/protected files), leave `target_branch` clean and green, then run `gtask mission integrate <id>` (or let Tier 0 verify on next tick).
   - Increment `merge_queue.attempts` and persist `agent_task_id` under `.missions.lock`.

#### Tier 2 — Bounded Human Escalation
- Set `status = "PARKED_NEEDS_DECISION"`, `blocker_reason = f"merge_queue_exhausted:{last_tier0_reason}"` (or `merge_redline:{reason}`), preserve `source_branch` and `worktree_path` (NEVER discard verified commits), and surface a concise actionable summary in `patrol_status.json` (`needs_human_action`).

---

## 4. Target-Branch Single-Writer Hygiene
1. **Epic Initializer Worktree Release (`task/epic.py` / `task/epic_gate.py`)**:
   - When `materialize_epic_plan()` transitions an Epic from `PLANNING` to `RUNNING` (tickets materialized), immediately call `cleanup_clean_worktree(repo_raw, init_wt_path)` so `epic/<id>` is never left checked out by a finished initializer.
2. **Primary Checkout Protection**:
   - Workers with `worktree: true` never mutate `main` or `epic/*`.
   - Only `MergeQueueController` (Tier 0) or its serialized `merge_agent` (Tier 1) writes to `target_branch`.

---

## 5. Module Budget & File Cap Plan (Strict `<= 5,000` Tokens / `20,000 B` & Complexity `<= 15`)
`ops/harnesscheck.py` enforces a **5,000-token (`20,000 B`)** cap for all new/standard files and a non-growing ratchet (`ops/file_token_ratchet.json`) for legacy oversized files (`patrol.py`, `mission.py`, `primary_commit.py`, `epic_gate.py`, `integrator.py`). Therefore:
- **NEW `task/merge_queue.py`** (strictly `<= 20,000 B` / `<= 5,000` tokens): Owns `MergeQueueController`, `drain_merge_queue()`, redline classifier, per-`(repo, target_branch)` lock & fingerprint state. If prompt rendering / Tier 1 dispatch helpers push near `18,000 B`, split into `task/merge_queue_agent.py` (`<= 20,000 B`).
- **`task/patrol.py`**: Replace `reconcile_needs_merge_missions(...)` call with `drain_merge_queue(...)` (net `<= 0` bytes against ratchet).
- **`task/primary_commit.py`**: Retain `commit_primary_checkout()` as a pure Tier 0 helper called by `merge_queue.py`; remove duplicate `reconcile_needs_merge_missions` reason-filtering & ad-hoc `commit_worker` dispatch in Phase 2 (net shrinking along the ratchet).
- **`task/integrator.py`**: Stay focused on single-branch git integration primitives (`integrate_mission_worktree`, `_try_integrate_commits`).
- **`task/epic.py` / `task/epic_gate.py`**: Add clean initializer worktree release on `PLANNING -> RUNNING`.

---

## 6. Phased Rollout Plan (Safe Incremental Slices for Norn)

### Phase 1 (`NORN-MQ-01`): Core `task/merge_queue.py` + Patrol Cutover (Backward-Compatible)
- Implement `task/merge_queue.py` (`drain_merge_queue`, per-`(repo, target_branch)` lock, 3-tier funnel, redline gate, unified `merge_agent` dispatch, `MERGE_QUEUE_STATUSES` supporting legacy `NEEDS_MERGE`).
- Wire `patrol.py` to call `drain_merge_queue()` instead of `reconcile_needs_merge_missions()`.
- Keep `NEEDS_MERGE` status name externally for now so zero callers break; add comprehensive unit tests (`tests/test_merge_queue.py`).

### Phase 2 (`NORN-MQ-02`): `READY_TO_MERGE` State Cutover, Blocker-Routing Alignment & Epic Worktree Release
- Emit `READY_TO_MERGE` for newly verified missions (while still draining any legacy `NEEDS_MERGE`).
- Update `task/blocker_routing.py`, `task/dag_kernel.py`, and `task/board.py` so `READY_TO_MERGE` is shown as an active pipeline stage (not a human blocker) and only `PARKED_NEEDS_DECISION` alerts the human.
- Release Epic initializer worktree automatically on `PLANNING -> RUNNING`.
- Remove superseded ad-hoc `commit_worker` dispatch paths from `task/primary_commit.py` (net code reduction).

### Phase 3 (`NORN-MQ-03`): Observability & `home-hub` Console Alignment
- Surface `merge_queue` summary (queued count, active `merge_agent` tasks, Tier 0 vs Tier 1 resolution rate) in `patrol_status.json` and `gtask board`.
- Update `home-hub` Norn Console (`builders.py` / `norn_console.js`) to render `READY_TO_MERGE` as an active queue lane and fold `PAUSED`/`CANCELLED` cleanly.

---

## 7. Acceptance Criteria
1. Any non-redline `NEEDS_MERGE` / `READY_TO_MERGE` failure (including `ephemeral_worktree_failed`, `cherry_pick_conflict`, `primary_commit_harness_gate_failed`, or a synthetic unknown error) is automatically retried by Tier 0 and escalated to Tier 1 `merge_agent` without any reason whitelist.
2. Only hard redlines or `attempts >= max_attempts` (`2`) transition a mission to `PARKED_NEEDS_DECISION`; verified commits are never discarded.
3. Per-`(repo, target_branch)` serialization guarantees at most 1 active `merge_agent` per target branch, while distinct repos/epics integrate concurrently.
4. `extras/gemini-auto/ops/verify-harness.sh` passes 100% with all new/standard files `<= 5,000` tokens (`20,000 B`), zero ratchet regressions, and AST complexity `<= 15`.
