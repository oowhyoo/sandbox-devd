# 04: `gswarm` Dirty-Baseline Snapshot, 5-Slot Wave Runner, and In-Place `Carbon` Steering

**What to build:** Deliver the host-side `extras/gemini-auto/gswarm` CLI and `swarm/{git_ops.py,orchestrator.py}` from repository baseline initialization (including tracked uncommitted edits) through 5-slot wave scheduling, isolated **Task Worktree** setup with `.swarm/task.md` pointer prompts, two-channel `.swarm/result.json` + DOM fallback inspection, mid-run steering, targeted `4 Carbon` repair escalation, and task cancellation.

**Blocked by:** `02: Prefactor SessionPool for Eviction-Immune LEASED Roles and ActuationLock`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `gswarm init --repo <path>` rejects non-Git paths (`exit 2`, `ERR_NOT_GIT_REPO`), synthesizes `baseline_sha` capturing all tracked staged and unstaged edits via a temporary `GIT_INDEX_FILE` without mutating the user's working tree or index, and records `pre_status_digest` in `~/.local/share/gemini-auto/swarms/<run_id>/manifest.json`.
- [ ] `gswarm run --run <id> --plan <plan.json>` creates isolated **Task Worktree** branches (`swarm/<run_id>/<task_id>`) from `baseline_sha`, hides `.swarm/` via `<wt_git_dir>/info/exclude`, writes `<wt_dir>/.swarm/task.md`, dispatches `[Swarm:<repo>/<task_id>]` pointer prompts up to 5 concurrent **Worker Lease** slots (`depends_on` wave-aware, queueing `> 5` tasks automatically), auto-commits stray tracked worktree edits when `result.json` reports `done`, runs optional `verify_cmd`, and classifies tasks into `VERIFIED`, `NEEDS_REPAIR`, or `HALTED`.
- [ ] `gswarm steer --run <id> --task <tid> --message <msg> [--difficulty hard] [--interrupt]` appends guidance to `.swarm/task.md` and steers or upgrades the active lease to `4 Carbon` in-place (or spawns a replacement lease on the same **Task Worktree** if closed), while `gswarm status` and `gswarm cancel` inspect or cleanly close leases and prune canceled worktrees.
- [ ] Verified in `extras/gemini-auto/tests/test_gswarm_git.py` against real temporary `git` repositories and a local `supervisor.sock` test server covering dirty tracked baselines, 7-task wave queueing across 5 slots, missing-`result.json` DOM fallback, mid-run `--interrupt` steering, and `Carbon` repair escalation, passing `ops/harnesscheck.py`.
