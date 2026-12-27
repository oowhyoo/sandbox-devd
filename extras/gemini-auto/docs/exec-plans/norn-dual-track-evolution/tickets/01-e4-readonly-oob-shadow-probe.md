# 01: Deploy read-only out-of-band shadow probe and 15m systemd timer (E4)

**Model:** neon
**Priority:** 5
**Lock scope:** oob-watchdog/
**Blocked by:** None
**Status:** gated-by-e3-soak
**What to build:** Create a pure-stdlib read-only out-of-band health probe `extras/gemini-auto/ops/norn_oob_probe.py` (`<= 120` lines, zero imports from `task/` or `app/`, zero LLM calls) plus user-unit templates for `norn-oob-watchdog.{service,timer}` (`15m` interval) running strictly in shadow mode, and protect the probe under `ops/harnesscheck.py`.

## Acceptance Criteria

- [ ] `extras/gemini-auto/ops/norn_oob_probe.py` is `<= 120` lines of pure Python standard library (`zero` `task.*` imports) and completes a full host check in `< 3s` with zero network/LLM calls.
- [ ] Probe samples raw ground truth directly (`sandbox-devd` primary `git status` & `ops/harnesscheck.py` exit code, `missions.json` raw state timestamps for `VERIFY_PENDING`/`IN_PROGRESS` age, and running `gemini-auto-*` container status), compares against `patrol_status.json`, and appends structured JSON lines to `~/.local/share/gemini-auto/oob_watchdog.jsonl` without mutating `missions.json` or `tasks.json`.
- [ ] `extras/gemini-auto/ops/harnesscheck.py` enforces the `<= 150` line cap on `ops/norn_oob_probe.py` and registers it in the guarded-file list so regular Track A worker missions cannot modify it without `--allow-guarded`.
- [ ] Unit tests in `extras/gemini-auto/tests/test_oob_probe.py` cover healthy parity, stale `patrol_status.json` drift detection, `> 30m` `VERIFY_PENDING` stall detection, and red harness gate detection; `./ops/verify-harness.sh` exits `0`.
