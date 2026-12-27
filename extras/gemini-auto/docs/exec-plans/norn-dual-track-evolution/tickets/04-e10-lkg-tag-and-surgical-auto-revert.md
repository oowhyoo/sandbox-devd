# 04: Add live-proven lkg/norn-main promotion, 10m surgical repair, and non-destructive auto-revert (E10)

**Model:** carbon
**Priority:** 5
**Lock scope:** oob-watchdog/
**Blocked by:** 03
**Status:** gated-by-e9-soak
**What to build:** Implement the 3-step `lkg/norn-main` recovery protocol (`docs/specs/norn-60h-dual-track-evolution.md` §4): promote floating tag `lkg/norn-main` only on live-proven commits, launch a 10-minute single-session `neon` surgical repair when trunk gates break or dispatch stalls `>= 45m`, and perform a non-destructive `git revert` back to `lkg/norn-main` on timeout while preserving worktree evidence.

## Acceptance Criteria

- [ ] Watchdog advances `lkg/norn-main` on `sandbox-devd` only when `ops/verify-harness.sh` exits `0` on `main` AND at least 1 mission has archived `DONE` post-commit within 30 minutes with zero deadlock alerts.
- [ ] On red `main` `verify-harness.sh` or `>= 45m` runnable-mission stall, watchdog holds an integration freeze flag, dispatches 1 out-of-band `neon` surgical repair lease with raw probe diagnostics, and enforces a 10-minute deadline.
- [ ] If `main` remains broken or stalled after 10 minutes, watchdog creates a clean forward `git revert --no-edit` commit restoring `lkg/norn-main` tree state (never `git reset --hard` or `push --force`), leaves `mission/*` worktrees untouched, and requeues the offending mission to `PENDING` with revert evidence in `repair_context`.
- [ ] End-to-end tests in an isolated `tempfile` Git repository clone verify LKG promotion, surgical repair pass-through, and timeout `git revert` + offending-card requeue while keeping Track B code `<= 150` lines (updating `ops/immutable_evaluators.sha256`).
