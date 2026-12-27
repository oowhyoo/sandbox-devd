# 02: Lock evaluator SHA-256 hashes and wire direct File-Spool L3 wake (E6)

**Model:** neon
**Priority:** 5
**Lock scope:** oob-watchdog/
**Blocked by:** 01
**Status:** gated-by-e5-soak
**What to build:** Add a deterministic SHA-256 anti-tamper manifest check for `ops/norn_oob_probe.py` and `task/meta_efficacy.py` in `ops/harnesscheck.py`, and upgrade `ops/norn_oob_probe.py` from shadow-only logging to emit a state-fingerprint-deduplicated File-Spool L3 wake request whenever runnable missions stall `>= 30m` or `patrol_status.json` diverges from raw host state.

## Acceptance Criteria

- [ ] `extras/gemini-auto/ops/harnesscheck.py` verifies `ops/norn_oob_probe.py` and `task/meta_efficacy.py` against a committed SHA-256 manifest (`ops/immutable_evaluators.sha256`), failing deterministically on unapproved edits unless explicitly updated under human-authorized guarded flow.
- [ ] When `norn_oob_probe.py` detects `>= 30m` zero mission transitions with runnable demand or summary-vs-raw state divergence, it writes one atomic `gtask meta-audit --force` request into `~/.local/share/gemini-auto/spool/inbox/` bypassing `gtask-patrol`.
- [ ] Wake emission persists a deadlock state fingerprint in `~/.local/share/gemini-auto/oob_watchdog_state.json` so an unchanged stall triggers at most 1 wake until mission state advances (`0` wake storms).
- [ ] `ops/norn_oob_probe.py` remains `<= 150` lines total, and `tests/test_oob_probe.py` verifies SHA-256 mismatch rejection, single wake emission on synthetic drift, and duplicate suppression on repeated ticks.
