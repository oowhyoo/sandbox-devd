# 01: Extract Unified Gemini Reflex Core & Full-Extension Harness Gate

**What to build:** Extract a single zero-bundler structural DOM reflex and generation-phase core (`window.__GeminiReflexCore`) mirrored identically between `extras/gemini-auto/app/reflex_core.js` and `extras/gemini-auto/extension/reflex_core.js`, convert `app/page_reflex.js` and `extension/{content,notifier}.js` into thin host adapters, remove all banned bilingual button-text regexes from `extension/` (replacing `onlyCommandCards` with a structural code/command DOM check), enforce full-JS linting and SHA-256 parity in `extras/gemini-auto/ops/harnesscheck.py`, and verify both auto-approval and completion-phase invariants in `extras/gemini-auto/tests/selftest.py`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/app/reflex_core.js` and `extras/gemini-auto/extension/reflex_core.js` are byte-identical (`SHA-256` match) and expose `window.__GeminiReflexCore.mount(...)` with namespace-isolated `data-*` generation teardown, structural `<remy-confirmation-card-v2>` button matching, `.pending` reveal CSS, 6/min click fuse, and `IDLE -> RUNNING -> SETTLING -> COMPLETED` phase tracking.
- [ ] `extras/gemini-auto/extension/content.js` contains zero bilingual button-text regexes (`DANGER_*`, `PROMPT_CUE_*`, `EXACT_CONFIRM_*`, `NEGATIVE_BTN_*`); `onlyCommandCards` filters strictly by structural code/command DOM nodes inside `<remy-confirmation-card-v2>`, and `.cdk-overlay-container` dialogs outside `<remy-confirmation-card-v2>` are never clicked.
- [ ] `extras/gemini-auto/app/state_store.py` hashes and bundles `app/reflex_core.js` + `app/page_reflex.js`; `extension/manifest.json` and `extension/background.js` load `["reflex_core.js", "content.js", "notifier.js"]`.
- [ ] `extras/gemini-auto/ops/harnesscheck.py` and `extras/gemini-auto/ops/verify-harness.sh` run `node --check`, `<= 400` lines cap, structural locator check, zero-regex check, and `reflex_core.js` SHA-256 parity across all `.js` files in `app/` and `extension/`.
- [ ] `./ops/verify-harness.sh --all` passes and `python3 extras/gemini-auto/tests/selftest.py` passes (including structural `onlyCommandCards`, non-confirmation dialog non-click safety, thinking anti-false-positive, and title/favicon restore).
