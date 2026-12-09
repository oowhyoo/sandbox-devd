# 05: All-Green `Integration Worktree` Merge, Dirty Checkout Guard, and Hub Skill Docs

**What to build:** Complete the host-side delivery pipeline (`gswarm integrate` and `gswarm finalize`) enforcing the all-green task gate, merging completed **Task Worktree** branches (including incidental cross-file edits outside advisory **Ownership Scope**) inside an **Integration Worktree**, surfacing overlapping hunk conflicts for **Hub Session** resolution, updating the user's local target branch safely without overwriting concurrent local edits or running `git push`, and documenting the **Hub Session** orchestration workflow.

**Blocked by:** `01: Isolate Default devctl Pool Socket in Container-Local TempDir`, `03: Task-Mode Model Switching, Turn Settlement, and supervisor.sock Lease RPC`, `04: gswarm Dirty-Baseline Snapshot, 5-Slot Wave Runner, and In-Place Carbon Steering`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `gswarm integrate --run <id> [--verify-cmd <cmd>]` rejects integration (`ERR_TASKS_NOT_GREEN`) if any non-canceled task is not `VERIFIED`, creates an **Integration Worktree** on branch `swarm/ready/<run_id>`, serially merges task deltas cleanly atop `orig_head_sha` (allowing non-overlapping edits outside advisory **Ownership Scope** without folding synthetic baseline snapshot commits into final branch history), and executes `--verify-cmd`.
- [ ] When merge conflicts or integration test failures occur, `gswarm integrate` leaves the **Integration Worktree** intact and reports conflicted files / test output so the **Hub Session** can resolve them and complete delivery via `gswarm finalize --run <id> [--verify-cmd <cmd>]`.
- [ ] On green verification, `integrate` / `finalize` updates the user's local target branch and working tree atomically when no concurrent overlapping edits occurred in the main checkout since `init` (otherwise preserving `swarm/ready/<run_id>` without touching the user's dirty files), closes all remaining container **Worker Lease** tabs while retaining cloud chat history, prunes temporary worktrees, and never executes `git push`.
- [ ] Verified end-to-end in `extras/gemini-auto/tests/test_gswarm_git.py` against real `git` repositories with a bare remote (asserting zero remote refs pushed) across cross-file soft-ownership merges, overlapping conflict resolution + `finalize`, partial-failure block -> repair -> all-green merge, and concurrent dirty-checkout write-back protection.
- [ ] Updates `skill/SKILL.md`, `AGENTS.md`, and `extras/gemini-auto/{AGENTS.md,ARCHITECTURE.md}` within context line budgets (`<= 150` lines), passing both root and `extras/gemini-auto` harness checks.
