# 05: Docs Update, Host Cutover Prep, and Full Harness Verification

**What to build:** Synchronize repository architecture docs (`AGENTS.md`, `ARCHITECTURE.md`) with the new **Account Sandbox** model and `ADR-006`, document the one-off host backup/cutover command for existing `~/.local/share/gemini-auto/{state,history}`, and run the full deterministic harness and test suite to confirm release readiness.

**Blocked by:** 03: gauto Multi-Sandbox Runtime, Status Overview, and Batch Ops, 04: gswarm and ghistory Unified Account Resolution

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `AGENTS.md` and `ARCHITECTURE.md` reflect `account_ctx.py`, `ADR-006-multi-account-sandboxes.md`, `gauto account {add,ls,use,rm}`, `-a/--account`, and `--all` operations while staying within the `AGENTS.md` line budget enforced by `ops/harnesscheck.py`.
- [ ] `python3 -m unittest discover -s tests -p "test_*.py" -v` and `./ops/verify-harness.sh` pass with exit code `0` (`AC-10`).
- [ ] All acceptance criteria `AC-1` through `AC-10` in `docs/specs/gemini-auto-multi-account-sandboxes.md` are verified against passing automated tests, with zero leftover `--authuser` or `/u/\d+` references in runtime code.
