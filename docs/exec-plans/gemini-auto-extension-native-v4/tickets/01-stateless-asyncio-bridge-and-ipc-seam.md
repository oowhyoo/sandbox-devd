# 01: Build Stateless `asyncio` IPC Bridge and Public Socket Seam

**What to build:** Create the standalone single-threaded Python `asyncio` IPC daemon (`extras/gemini-auto/app/bridge.py`, `<= 300` lines, zero thread locks, zero browser/CDP shadow state) that bridges `/data/state/supervisor.sock` HTTP/JSON RPCs, `/data/state/control.json` mode & breaker timers, `/data/state/status.json`, and `/data/state/events.jsonl` to the extension Service Worker over a loopback WebSocket (`127.0.0.1:9223/ws`), verified end-to-end through `extras/gemini-auto/tests/test_bridge_rpc.py`.

**Blocked by:** None (can start immediately; touches only `app/bridge.py` and `tests/test_bridge_rpc.py`).

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/app/bridge.py` runs in a single stdlib `asyncio` event loop with zero `threading.Lock`, zero `global` statements, cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, and `<= 300` lines.
- [ ] Loopback WebSocket server on `127.0.0.1:9223/ws` exchanges 15s `ping`/`pong` keepalive frames, routes `RPC` and `SET_MODE` frames by correlation `id`, waits up to `3.0s` for an extension connection on startup/reconnect, and returns `503 ERR_EXTENSION_DISCONNECTED` when no extension peer is connected.
- [ ] `0600` Unix HTTP server on `/data/state/supervisor.sock` implements `GET /v1/health`, `POST /v1/wake`, `POST /v1/leases`, `GET /v1/leases`, `GET /v1/leases/<id>`, `POST /v1/leases/<id>/send`, `POST /v1/leases/<id>/stop`, and `DELETE /v1/leases/<id>`, rejecting bodies `> 2 MiB` with `413 ERR_BODY_TOO_LARGE` and malformed JSON with `400 ERR_BAD_JSON`.
- [ ] Duplicate or concurrent `POST /v1/leases` and `POST /v1/leases/<id>/send` requests carrying the same `request_id` coalesce onto a single in-flight `asyncio.Future` and a 256-entry completed result cache so browser actuation runs strictly once.
- [ ] `control.json` changes and lifecycle breakers (`ttl_sec`, `idle_sec` deferred while `active_leases > 0`; `auth_required` after 25s in `guard`; immediate `captcha_challenge`) push `SET_MODE` to the extension, reset `mode_started_ts` and `standby_reason` on wake, write `status.json` (`engine: "ext-v4"`, `running: true` in `guard`/`login`/`standby` and `false` on exit) only when dirty, and rotate `events.jsonl` atomically at `1.2 MiB`.
- [ ] `extras/gemini-auto/tests/test_bridge_rpc.py` verifies all `/v1/*` routes, concurrent `request_id` coalescing, WS disconnect/reconnect, standby auto-wake, `auth_required` breaker, and `events.jsonl` rotation against a real Unix socket and loopback WebSocket peer.
