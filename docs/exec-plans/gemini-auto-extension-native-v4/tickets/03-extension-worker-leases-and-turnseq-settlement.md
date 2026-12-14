# 03: Add Extension Worker Lease Engine, Priority `uiQueue`, and `turnSeq` Settlement

**What to build:** Implement the 5-slot eviction-immune **Worker Lease** engine inside `extras/gemini-auto/extension/` (`content_lease.js` and `bg_lease.js`) with `chrome.storage.session` persistence, a two-priority single-threaded foreground `uiQueue`, structural Task-mode (`data-value="40"`) and **Difficulty Profile** (`Hydrogen` / `Neon` / `Carbon`) switching with Hub baseline restoration, and content-stamped `turnSeq` `TURN_COMPLETED` settlement wired to `bridge.py` RPC actions.

**Blocked by:** `02: Unify Extension Role Split and Pinned Hub 24x7 Passive Pool`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extension/content_lease.js` (`<= 400` lines, zero bilingual regexes per `ADR-001` & `ADR-003`) implements structural Task-mode activation (`gem-segmented-button[data-value="40"]`, failing explicitly with `ERR_TASK_TOGGLE_FAILED` when present and unconfirmed), model selection (`56fdd199312815e2` `Hydrogen`, `797f3d0293f288ad` `Neon`, `95a4c0abcba24364` `Carbon`, failing with `ERR_MODE_SELECT_FAILED` if missing), composer fill/submit/stop, `<model-response>` snapshot extraction, and sidebar chat rename, stamping `activeTurnSeq = turnSeq` and `baselineRespCount` atomically upon successful `clickSubmit()`.
- [ ] `extension/bg_lease.js` (`<= 400` lines) persists up to `MAX_WORKER_LEASES = 5` active leases in `chrome.storage.session` (rejecting a 6th concurrent reservation with `429 ERR_LEASE_CAPACITY`), excludes leased `tabId`s from `bg_pool.js` LRU rotation and pruning, and rehydrates lease ownership from `chrome.storage.session` + `chrome.tabs.query` on Service Worker startup.
- [ ] Foreground actions share a single-threaded async priority queue (`uiQueue`): **P0** `chrome.debugger` physical mouse click (`Input.dispatchMouseEvent` with `finally` detach) preempts **P1** prompt/menu submissions (staggered by `2.5s`), while composer readiness wait (`<= 12s`), post-submit `/app/<chat_id>` URL capture, Hub baseline `data-mode-id` restoration, and async sidebar rename run outside `uiQueue`.
- [ ] Failed `create_lease` actuation closes the reserved tab and frees the slot (`502 ERR_ACTUATION_FAILED`), whereas failed `send_turn` actuation preserves the existing leased tab, prior `turnSeq`, and prior `difficulty` untouched (`502 ERR_ACTUATION_FAILED`).
- [ ] `bg_lease.js` reports `TURN_COMPLETED` for turn `N` if and only if `report.turnSeq === N`, `report.documentId` matches the tab's active document, post-submit response activity occurred (`respCount > baselineRespCount` or post-submit generation observed), `activeStreams === 0`, `!isGenerating`, `!hasPendingCard`, `>= 10s` elapsed since the last approval click, and the phase tracker reached `COMPLETED`.
