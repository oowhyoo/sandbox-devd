# Architecture — `gemini-auto` (`ext-v4`)

## Layout

- `gauto`: Host CLI managing container lifecycle (`build`, `login`, `start`, `reload`, `stop`, `status`, `stats`, `logs`) and read-only bind mounts (`app/ -> /opt/gauto:ro`, `extension/ -> /opt/gauto-ext:ro`).
- `gswarm` & `swarm/`: Host-side Git worktree & **Worker Lease** orchestrator (`git_ops.py` dirty tracked baseline snapshot & worktrees, `lease_client.py` Unix socket client, `orchestrator.py` 5-slot dependency wave scheduler & in-place `Carbon` steering, `integrate.py` all-green **Integration Worktree** merge & concurrent-edit checkout guard).
- `extension/` (sole browser runtime for both containerized server and desktop fallback, all `.js` files `<= 800` lines):
  - `manifest.json` & `schema.json`: MV3 manifest with deterministic public key (`epafeeafgjmplilgakdbjbgiihcanbnd`), top-frame-only `content_scripts` (`all_frames: false`), and managed policy schema (`role: "server"` vs. desktop fallback).
  - `reflex_core.js`: Single-source structural DOM confirmation locator (`<remy-confirmation-card-v2>` + `gem-button.primary-button`), four-state activity classifier, and turn-phase state machine.
  - `content_main.js` & `content_lease.js`: Page reflex mount, `/app` sidebar priority extractor, SPA `softSyncChat`, structural Task-mode (`data-value="40"`) & **Difficulty Profile** (`Hydrogen` / `Neon` / `Carbon`) model switcher, and submit-time `turnSeq`-stamped composer actuator.
  - `notifier.js` & `popup.{html,js}`: Desktop-only completion alerts, title/favicon animation, and manual toggle UI (automatically muted when `role === "server"`).
  - `bg_ui.js`, `bg_pool.js`, `bg_lease.js` & `background.js`: Single-threaded MV3 Service Worker state machine owning the two-priority foreground `uiQueue` (P0 `chrome.debugger` physical click preempting P1 2.5s-staggered turn submissions), Pinned `/app` Hub sidebar authority, `sender.documentId`-scoped passive LRU pool & stream-stall reloads, `chrome.storage.session`-backed 5-slot **Worker Lease** registry, and `turnSeq`-fenced `TURN_COMPLETED` settlement.
- `app/bridge.py`, `app/entrypoint.sh` & `app/vnc-ctl.sh`: Stateless single-threaded stdlib `asyncio` IPC bridge (`0600` `/data/state/supervisor.sock` HTTP RPC <-> `127.0.0.1:9223/ws` with 15s keepalive + `request_id` in-flight coalescing + on-demand `status.json` / `control.json` / `events.jsonl` persistence) and Xvfb/Chromium/noVNC container supervisor.
- `ops/`: Deterministic Python AST complexity, zero-global, single-source `extension/*.js` (`<= 800L`, `node --check`, banned-regex), and `AGENTS.md` budget gates (`harnesscheck.py`, `verify-harness.sh`).
- `tests/`: Fast `bridge.py` Unix-socket + loopback-WS contract suite (`test_bridge_rpc.py`), real-Git `gswarm` suite (`test_gswarm_git.py`), and containerized Chromium 156 + unpacked `extension/` E2E suite (`selftest.py`).
