# 05: `@gtask` User Skill, CLI Install & Full Verification

**What to build:** Ship the thin `@gtask` user skill (`skill/gtask/SKILL.md`), install the `~/.local/bin/gtask` symlink, update `AGENTS.md` and `ARCHITECTURE.md` with `gtask` and `ADR-007` pointers, and verify the full repository test suite and harness gates pass green with zero regressions to `gswarm`.

**Blocked by:** `01: gtask Tracer Bullet — Accounts, Spawn, List & Release`, `02: Attach Existing Chat Record End-to-End`, `03: Multi-Session read, wait, send, stop & Halt Guardrails`, `04: Idle Worker Lease Reclamation & gtask prune`

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `skill/gtask/SKILL.md` provides a concise, actionable workflow for human-operated Gemini Tasks (checking `gtask accounts`, spawning/attaching sessions, parallel `gtask wait`/`read`, steering/escalating to `Carbon`, handling `HALTED` anomalies, and cleaning up with `rm`/`prune`).
- [ ] `~/.local/bin/gtask` symlinks to `~/projects/sandbox-devd/extras/gemini-auto/gtask` and is executable on `PATH`.
- [ ] `AGENTS.md` and `ARCHITECTURE.md` document `gtask` commands, `task/` modules, and `ADR-007` while staying within `AGENTS.md` budget gates.
- [ ] `./ops/verify-harness.sh`, `python3 -m unittest discover -s tests -p "test_*.py" -v`, and Node VM lease harnesses (`node tests/lease_harness.js`) all exit `0` with zero modifications or regressions to `gswarm`.
