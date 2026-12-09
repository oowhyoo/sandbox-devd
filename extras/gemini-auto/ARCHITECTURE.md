# Architecture — `gemini-auto`

## Layout

- `gauto`: Host CLI managing container lifecycle (`build`, `login`, `start`, `reload`, `stop`, `status`, `stats`, `logs`).
- `gswarm` & `swarm/`: Host-side Git worktree & **Worker Lease** orchestrator (`git_ops.py` dirty tracked baseline snapshot & worktrees, `lease_client.py` Unix socket client, `orchestrator.py` 5-slot dependency wave scheduler & in-place `Carbon` steering, `integrate.py` all-green **Integration Worktree** merge & concurrent-edit checkout guard).
- `app/reflex_core.js` & `extension/reflex_core.js`: Byte-identical structural DOM reflex & turn-phase state machine shared across headless CDP and desktop MV3 Chrome extension (`v1.3.0`).
- `app/page_reflex.js`: Top-frame CDP adapter wiring `createPhaseTracker` and structural Task-mode (`data-value="40"`), model tier (`Hydrogen` / `Neon` / `Carbon`), composer submission, and latest `<model-response>` extraction helpers.
- `app/cdp_port.py`: `BrowserPort` protocol, `LiveCDPBrowserAdapter`, and `ActuationLock` foreground focus serializer with 2.5s send stagger.
- `app/tab_health.py` & `app/tab_pool.py`: Stateful `SessionPool` with `HUB | PASSIVE | LEASED` roles (up to 5 eviction-immune **Worker Lease** tabs + `>= 3` guaranteed **Passive Guard Tab** slots, stream stall recovery, standby auto-wake & deferral).
- `app/lease_rpc.py`: `LeaseManager` and `0600` Unix domain socket HTTP server (`/data/state/supervisor.sock`) evaluating multi-condition `TURN_COMPLETED` settlement.
- `app/supervisor.py`: Event-driven CDP coordinator and lifecycle breaker loop.
- `app/cdp_client.py`: Thread-safe RFC 6455 WebSocket multiplexer for local CDP (`127.0.0.1:9222`).
- `ops/`: Deterministic AST, complexity, JS syntax, and `reflex_core.js` SHA-256 parity gate (`harnesscheck.py`, `verify-harness.sh`).
- `tests/`: Fast `FakeBrowserPort` + Unix socket unit suite (`test_supervisor_unit.py`), real-Git `gswarm` suite (`test_gswarm_git.py`), and containerized Chromium E2E suite (`selftest.py`).
