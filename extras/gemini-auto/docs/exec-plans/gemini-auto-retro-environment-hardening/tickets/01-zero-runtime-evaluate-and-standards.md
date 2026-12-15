# 01: Eliminate `Runtime.evaluate` in `bg_ui.js` and enforce mechanical ban in `harnesscheck.py`

**What to build:** Replace the remaining `MAIN`-world `Runtime.evaluate` calls in `extension/bg_ui.js` (`trustedClickRaw`) with isolated-world `GAA_TRUSTED_BTN_PROBE` messaging handled by `content_main.js` / `reflex_core.js`, mechanically ban `Runtime.evaluate` across all `extension/*.js` in `ops/harnesscheck.py`, and record review judgement rules in `CODING_STANDARDS.md`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `ops/harnesscheck.py` rejects any `extension/*.js` file containing `Runtime.evaluate` (verified by unit test in `tests/test_bridge_rpc.py`).
- [ ] `performTrustedClick` in `extension/bg_ui.js` prepares coordinates and verifies button clearance strictly via `chrome.tabs.sendMessage(tabId, { type: 'GAA_TRUSTED_BTN_PROBE', ... })` + CDP `Input.dispatchMouseEvent`, covered by unit tests in `tests/notifier_harness.js` and E2E `tests/selftest.py`.
