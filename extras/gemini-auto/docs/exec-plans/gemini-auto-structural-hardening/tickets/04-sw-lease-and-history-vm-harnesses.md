# 04: Sub-second Node VM unit test suites for `bg_lease.js` and `bg_history.js`

**What to build:** Add fast, deterministic Node `vm.runInNewContext` unit test suites for `extension/bg_lease.js` (`tests/lease_harness.js` + `tests/test_bg_lease.py`) and `extension/bg_history.js` (`tests/history_harness.js` + `tests/test_bg_history.py`) at their public `createLeaseController` and `createHistoryController` seams, automatically executed by `./ops/verify-harness.sh`.

**Blocked by:** 01: Zero-px structural sidenav auto-heal, CDP hover fallback, and harnesscheck mechanical gate

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `tests/lease_harness.js` + `tests/test_bg_lease.py` verify `create_lease` 5-slot capacity enforcement (`ERR_LEASE_CAPACITY`), `request_id` idempotent coalescing/caching, Hub baseline mode restoration on failure, `rehydrate()` recovery from `chrome.storage.session`, `TURN_COMPLETED` transition after stream + 10s post-click quiet window, and `release_lease` cleanup.
- [ ] `tests/history_harness.js` + `tests/test_bg_history.py` verify single-concurrency `ERR_HISTORY_BUSY` locking, `Active Session Guard` (`ERR_PROTECTED_CHAT` blocking deletion of Hub, Leased, and Passive chats while ignoring the dedicated History Worker Tab itself), dynamic `scroll_timeout_ms` deadline forwarding on `history_export`, and `onTabRemoved` recovery.
- [ ] `./ops/verify-harness.sh` runs all unit suites cleanly in `< 20s` total with zero `harnesscheck.py` violations.
