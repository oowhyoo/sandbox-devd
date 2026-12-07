# Architecture — `gemini-auto`

## Layout

- `gauto`: Host CLI managing container lifecycle (`build`, `login`, `start`, `reload`, `stop`, `status`, `stats`, `logs`) and computing live timers from persisted timestamps.
- `app/page_reflex.js`: Standalone frontend reflex script injected via CDP (`MutationObserver` + Tier-1 `DOM-Instant` click + 6/min single-source loop fuse + calm CSS / `content-visibility` fix).
- `app/tab_pool.py`: Pure data model & policy helpers (`TabTracker`, Hub authoritative sidebar, cold-first LRU victim picker, stall state machine).
- `app/supervisor.py`: Event-driven CDP coordinator (zero inline JS) (target attachment, Tier-2 `CDP+Front` trusted click fallback, `StreamGenerate` dead-stream detector, authoritative Hub sidebar LRU tab pool, on-demand `status.json` writes).
- `app/cdp_client.py`: Threaded RFC 6455 WebSocket multiplexer for local CDP (`127.0.0.1:9222`).
- `ops/`: Fast AST/JS/ADR gate (`harnesscheck.py`, `verify-harness.sh`).
- `docs/adr/`: Executable Architecture Decision Records.
- `tests/`: Fast unit tests (`test_supervisor_unit.py`) and full real-Chromium E2E suite (`selftest.py`).
