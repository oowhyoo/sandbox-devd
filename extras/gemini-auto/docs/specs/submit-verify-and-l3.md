# Spec: Unconfirmed Prompt Submit Fix, Fast Blank-Tab Zombie GC & L3 Sentinel Coverage (`NORN-SUBMIT-VERIFY-01`)

## Root Cause
1. `extension/content_lease.js:336-353` (`actuateTurn`) injects text into the composer and calls `clickSynthetic(btn)` without verifying that submission actually took effect, immediately returning `{ ok: true }`.
2. `extension/bg_lease.js:424-433` (`createLease`) swallows `awaitChatUrl()` failure via `.catch(() => '')`, returning HTTP 201 `ok: true` even when the tab remains on bare `/app` (or `/app?google_abuse=...`) with `IDLE` DOM state and 0 streams.
3. `task/lease_gc.py` waits `BLANK_TAB_ZOMBIE_SEC = 600.0` (10 minutes) before reaping bare-`/app` zombies, and `task/sentinel.py` has zero L3 visibility into repeated unconfirmed submits or blank-tab zombies.

## Required Changes (keep all modified files <= 800 lines & AST complexity <= 15)
1. **L0 Extension Submit Verification (`extension/content_lease.js`, `extension/bg_lease.js`)**:
   - In `actuateTurn()`, after clicking submit, poll up to `2500ms` to confirm submission took effect (composer cleared OR stop button visible OR URL navigated away from bare `/app` OR `respCount` increased).
   - If unconfirmed, retry once (Enter key / secondary click or trusted click fallback via `background.js`) and re-verify; if still unconfirmed, return `{ ok: false, code: 'ERR_SUBMIT_NOT_CONFIRMED' }`.
   - In `bg_lease.js` `createLease()`, do NOT silently swallow `awaitChatUrl()` failure when the tab remains on bare `/app` (including `?google_abuse=...`) with zero stream/generation activity: emit `ctx.emitDiag('submit_not_confirmed', 'warn', { lease_id, url, title, reason })`, close the empty tab, and throw HTTP 502 `ERR_SUBMIT_NOT_CONFIRMED` so callers retry immediately.
   - Bump `extension/manifest.json` patch version.
2. **L0.5 Fast Blank-Tab Zombie GC (`task/lease_gc.py`)**:
   - Tighten `BLANK_TAB_ZOMBIE_SEC` from `600.0` to `120.0`.
   - Ensure bare `/app?google_abuse=...` URLs without `/app/<16hex>` are reliably caught.
3. **L3 Sentinel Coverage (`task/sentinel.py`, `task/patrol.py`)**:
   - Add `detect_repeated_submit_unconfirmed()` scanning recent `diagnostics.jsonl` / events for `submit_not_confirmed` and `zombie_blank_tab_*` occurrences (`>= 3` within 1 hour) and surfacing a structured sentinel alert for L3 investigation.
4. **Tests & Verification**:
   - Add unit tests covering all 3 layers (submit verification + retry + diag emission, 120s blank-tab zombie GC, and L3 sentinel detection).
   - Copy this spec to `extras/gemini-auto/docs/specs/submit-verify-and-l3.md`.
   - `extras/gemini-auto/ops/verify-harness.sh` must pass 100%.
