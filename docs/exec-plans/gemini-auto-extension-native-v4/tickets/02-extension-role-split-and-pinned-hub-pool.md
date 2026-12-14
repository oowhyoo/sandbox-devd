# 02: Unify Extension Role Split and Pinned Hub 24x7 Passive Pool

**What to build:** Upgrade `extras/gemini-auto/extension/` to serve as the single browser runtime across desktop and server via `chrome.storage.managed` role detection (`role: "server"` vs. desktop fallback), top-frame `sender.documentId`-scoped content telemetry (`content_main.js`), persistent loopback WebSocket client to `bridge.py` (`background.js`), and the 24×7 **Passive Guard Tab** controller (`bg_pool.js`) with a Pinned `/app` Hub tab and stream-stall self-healing.

**Blocked by:** None (can start immediately; touches only `extras/gemini-auto/extension/`).

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extension/manifest.json` declares MV3 `permissions: ["storage", "tabs", "scripting", "alarms", "debugger", "webRequest", "notifications"]`, `host_permissions: ["https://gemini.google.com/*"]`, `"storage": {"managed_schema": "schema.json"}`, and top-frame-only `content_scripts` (`"all_frames": false`).
- [ ] When `chrome.storage.managed` lacks `role: "server"`, the extension runs strictly in desktop fallback mode: auto-approving open Gemini tabs, falling back to `chrome.debugger` physical click when needed, and firing `notifier.js` completion alerts without pinning tabs, opening tabs, or connecting to `127.0.0.1:9223`.
- [ ] When `chrome.storage.managed` provides `role: "server"` and `bridgeUrl`, `notifier.js` short-circuits silently and `background.js` maintains a reconnecting WebSocket to `bridgeUrl` with 15s keepalive frames, applying `SET_MODE` (`guard` | `standby` | `login`) via `chrome.storage.session` across all tabs immediately.
- [ ] `extension/content_main.js` (`<= 400` lines, structural DOM selectors only per `ADR-001`) mounts `reflex_core.js`, reports state transitions (DOM state, `hasAppShell`, `authRequired`, `captchaChallenge`, `/app` sidebar links & priorities, DOM mutation timestamp) to `background.js`, and supports SPA `softSyncChat`.
- [ ] `extension/bg_pool.js` (`<= 400` lines) pins exactly one `/app` Hub tab (`tab.pinned === true`, `autoDiscardable: false`) as the sole authoritative sidebar source (`ADR-002`), discards stale messages whose `sender.documentId` was superseded by navigation/reload, maintains `>= 3` cold-first LRU **Passive Guard Tab** slots, enforces a 120s redirect-bounce cooldown, prunes idle non-task and stale sign-in passive tabs after 15s grace, derives `auth_state` (`OK` | `AUTH_REQUIRED` | `CHECKING`) and `CAPTCHA_HALT`, and reloads stalled generating tabs (`> 15s` post-`webRequest` stream failure/end with stuck spinner or `> 120s` zero DOM mutation, capped at 6 reloads/hour/tab).
