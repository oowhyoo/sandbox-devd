# 04: Consolidate Service Worker Node VM harnesses onto shared `tests/sw_vm_common.js`

**What to build:** Extract shared `FakeDate` virtual clock, `createFakeChromeTabs` boundary mock, and sequential test runner from `tests/{pool,lease,history}_harness.js` into `tests/sw_vm_common.js` so all Service Worker unit suites share a single, async-faithful test substrate.

**Blocked by:** 02: Soft-sync -> Hard-reload -> `STALE_FLAG` escalation ladder and Hub freshness telemetry

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `tests/sw_vm_common.js` provides shared virtual clock, async `setTimeout` (`setImmediate`), `chrome.tabs` fake, and test runner used by `pool_harness.js`, `lease_harness.js`, and `history_harness.js`.
- [ ] `./ops/verify-harness.sh` passes all unit and static checks in `< 20s` with reduced duplication across `tests/*_harness.js`.
