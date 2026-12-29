# Ticket 01: Lease Anti-False-Completion & 64 KB Full Response Extraction

- **Spec:** `docs/specs/gtalk-lease-reliability-and-agent-ui.md` (AC-1, AC-2)
- **Blocked By:** None
- **Target Files:** `extension/bg_lease.js`, `extension/content_lease.js`, `extension/content_main.js`, `tests/lease_harness.js`

## Acceptance Criteria

1. **AC-1:** In `extension/bg_lease.js` `computeLeaseStatus(lease, tabAlive, rec, now)`, when `lease.turnSeq >= 1`:
   - If the live tab URL (`rec?.url`) is present and is NOT a canonical `/app/<id>` URL (e.g., drifted to bare `https://gemini.google.com/app`) OR does not match the canonical `lease.chatUrl` chat ID, MUST NOT return `TURN_COMPLETED` (stay non-completed / surface drift).
   - If `rec.respCount <= lease.baselineRespCount` AND `!(rec.latestResponse || '').trim()`, MUST NOT return `TURN_COMPLETED`.
2. **AC-2:** Raise `extractLatestResponse` default limit in `extension/content_lease.js` and call site in `extension/content_main.js` from `8192` to `65536`.
3. **Tests (TDD):** Add behavioral tests in `tests/lease_harness.js` covering AC-1 (bare `/app` + empty response does not return `TURN_COMPLETED`) and a unit check for AC-2 (`extractLatestResponse` returns 20,000 chars without truncating at 8,192).
4. **Constraints:** Keep all JS files `<= 800` lines, zero bilingual regexes, `node tests/lease_harness.js` green.
