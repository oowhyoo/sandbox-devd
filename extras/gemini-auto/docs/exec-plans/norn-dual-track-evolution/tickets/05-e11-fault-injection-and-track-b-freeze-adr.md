# 05: Execute E11 fault-injection drills and freeze Track B in ADR-011 (E11-E12)

**Model:** neon
**Priority:** 5
**Lock scope:** oob-watchdog/
**Blocked by:** 04
**Status:** gated-by-e10-build
**What to build:** Build and run a non-destructive fault-injection drill suite verifying `< 15m` autonomous recovery across (1) a simulated dead-Critic `VERIFY_PENDING` stall and (2) a disposable-clone red trunk harness commit, then author `extras/gemini-auto/docs/adr/ADR-011-asymmetric-dual-track-watchdog.md` sealing Track B's `<= 150` line and SHA-256 freeze invariants.

## Acceptance Criteria

- [ ] Automated fault-injection drill test simulates both a `> 30m` dead-Critic `VERIFY_PENDING` mission and a red-gate trunk commit in an isolated clone/state fixture, proving autonomous green recovery within simulated/wall `< 15m` and accurate offending-card attribution without human escalation.
- [ ] `extras/gemini-auto/docs/adr/ADR-011-asymmetric-dual-track-watchdog.md` documents the Asymmetric Dual-Track boundary, `<= 150` line cap, `ops/immutable_evaluators.sha256` anti-tamper contract, and `lkg/norn-main` non-destructive revert protocol.
- [ ] `ops/immutable_evaluators.sha256` matches final Track B code, and both `extras/gemini-auto/ops/verify-harness.sh` and root `./ops/verify-harness.sh` exit `0`.
