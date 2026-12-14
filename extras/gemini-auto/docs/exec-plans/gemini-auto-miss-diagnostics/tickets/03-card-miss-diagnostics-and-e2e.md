# 03: Card Skip & Click Exhaustion Diagnostics + Container E2E

**What to build:** End-to-end card-level miss attribution and containerized Chromium verification: emit rate-limited `card_skipped` traces when `<remy-confirmation-card-v2>` is present in DOM but cannot be clicked, emit `trusted_click_failed` and `card_click_exhausted` (with **Incident Snapshot**) in server mode instead of silently swallowing failures, verify desktop non-regression, and prove the full pipeline end-to-end in `tests/selftest.py`.

**Blocked by:** 01: Diagnostic Store, Bridge WS Ingestion, and Unified `gauto` CLI; 02: Sidebar Signal, Tab Pool, Auth & Runtime Diagnostics

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extension/reflex_core.js` reports structured skip reasons (`no_primary_button`, `button_not_visible`, `button_disabled`, `already_exhausted`, `cooldown_active`, `guard_disabled`) whenever `<remy-confirmation-card-v2>` is present without triggering a click, and `extension/content_main.js` forwards rate-limited (30s per `chat_id + card_sig + reason`) `card_skipped` diagnostics in server mode.
- [ ] `extension/background.js` emits `trusted_click_failed` (`error`, with **Incident Snapshot**) when `performTrustedClick` fails in `serverRole`, and `extension/content_main.js` + `background.js` emit `card_click_exhausted` (`error`, with **Incident Snapshot**) when a button hits `maxTries` in server mode.
- [ ] Desktop mode (`serverRole === false`) preserves existing popup logging and completion notifications with zero `DIAG` traffic (`tests/test_desktop_notifier.py` passes).
- [ ] `tests/selftest.py` verifies `sidebar_signal_changed`, `sidebar_unknown_icon`, `card_skipped` / `card_click_exhausted` (with **Incident Snapshot**), `auth_required_detected`, `./gauto logs --chat ... --errors`, and `./gauto status` end-to-end inside the container.
- [ ] Full test suite (`unittest` + `verify-harness.sh`) passes cleanly.
