# 01: History List Vertical Slice (`ghistory list` + Bridge/Extension Foundation + Harness Wiring)

**What to build:** Deliver the end-to-end `list` tracer bullet across every layer: Unix-socket route `POST /v1/history/list` in `app/bridge.py`, isolated-world single-concurrency **History Worker Tab** and sidebar scroll paginator in `extension/bg_history.js` + `extension/content_history.js` (wired into `background.js` and `manifest.json`), host `history/` package (Unix-socket client, `flock` job lock, atomic `index.json` store) + `./ghistory list [--max N] [--delay-range ...] [--json]`, and `ops/harnesscheck.py` target wiring.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `POST /v1/history/list` on `supervisor.sock` forwards to `gauto-ext` and returns `{"ok": true, "items": [...], "complete": bool, "total": N}` with `chat_id`, `url`, `title`, `pinned`, and `sidebar_index`.
- [ ] Extension executes sidebar pagination strictly inside MV3 isolated world using a dedicated **History Worker Tab**, rejecting concurrent `/v1/history/*` requests with `409 ERR_HISTORY_BUSY` and failing fast on `auth_required` (`401`) or `captcha_challenge` (`429`).
- [ ] `./ghistory list --json` acquires `~/.local/share/gemini-auto/history/history.lock` (failing with `ERR_HISTORY_LOCKED` on concurrent invocation), merges discovered **Chat Record** entries atomically into `index.json` without losing existing `exported_at`/`deleted_at` fields, and outputs valid JSON.
- [ ] `ops/harnesscheck.py` includes `ghistory` and `history/*.py` in `discover_py_targets()` and passes `./ops/verify-harness.sh`.
- [ ] Host contract tests (`tests/test_history_cli.py`, using `ExtensionBridge` + `FakeExtensionPeer`) verify happy-path >20-item listing, empty sidebar, lock contention (`ERR_HISTORY_LOCKED` & `409`), and auth/captcha error handling.
