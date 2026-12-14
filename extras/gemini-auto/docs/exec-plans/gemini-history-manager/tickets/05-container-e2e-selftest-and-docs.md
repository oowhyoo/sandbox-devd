# 05: Container Chromium 156 E2E Verification (`tests/selftest.py`) & Docs

**What to build:** Extend `tests/selftest.py`'s local Mock Gemini Server and containerized Chromium 156 E2E suite to prove real MV3 isolated-world execution of `/v1/history/list` (>20-item scroll pagination + pinned), `/v1/history/export` (`user-query` + `model-response` code blocks + `model-thoughts`), and `/v1/history/delete` (menu + dialog + **Active Session Guard** + P0 coexistence), and update `ARCHITECTURE.md` / `AGENTS.md` within harness budgets.

**Blocked by:** 01: History List Vertical Slice, 02: Incremental Dual-Format Export Vertical Slice, 04: Two-Phase Guarded Cloud Deletion

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `tests/selftest.py` Mock Gemini Server renders >20 paginated sidebar items (including pinned items), multi-turn conversation pages with code blocks and `model-thoughts`, and a row delete menu + confirmation dialog.
- [ ] Containerized Chromium 156 E2E verifies `/v1/history/list`, `/v1/history/export`, `/v1/history/delete` (including `409 ERR_PROTECTED_CHAT` for active/pinned chats), and confirms isolated-world stealth + unaffected `HUB`/`PASSIVE`/`WORKER` tabs.
- [ ] `ARCHITECTURE.md` and `AGENTS.md` (`<= 150` lines) document `./ghistory`, `history/`, `extension/bg_history.js`, and `extension/content_history.js`.
- [ ] `./ops/verify-harness.sh`, `python3 -m unittest discover -s tests -p "test_*.py" -v`, and `python3 tests/selftest.py` all pass with exit code `0`.
