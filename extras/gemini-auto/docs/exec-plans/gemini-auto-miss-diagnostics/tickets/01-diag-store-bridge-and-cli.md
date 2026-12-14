# 01: Diagnostic Store, Bridge WS Ingestion, and Unified `gauto` CLI

**What to build:** End-to-end host & bridge tracer bullet: ingest `DIAG` frames over `127.0.0.1:9223/ws` and bridge WS connect/disconnect lifecycle events into an isolated 7-day / 10 MB rolling `diagnostics.jsonl` store (`app/diag_store.py` + `app/bridge.py`), and expose unified chronological querying via `./gauto logs [--chat] [--errors] [--since] [--json]` plus `Recent Anomalies` in `./gauto status [--json]` while leaving `events.jsonl` and `./gauto stats` untouched.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `app/diag_store.py` appends sanitized **Diagnostic Trace** records (`stream: "diag"`) to `diagnostics.jsonl`, prunes entries older than 7 days (`604800s`), compacts atomically via `os.replace` to ~6 MB when exceeding `10 MB`, and skips corrupt JSONL lines without crashing.
- [ ] `app/bridge.py` handles incoming `{"type": "DIAG", "kind": ..., "severity": ..., "fields": ...}` frames into `diagnostics.jsonl` without writing to `events.jsonl`, and emits `bridge_ws_connected` (`info`) and `bridge_ws_disconnected` (`warn`) on WS lifecycle transitions.
- [ ] `./gauto logs [-n N] [--chat QUERY] [--errors] [--since DURATION] [--json]` merges `events.jsonl` and `diagnostics.jsonl` chronologically, filters accurately by chat keyword/ID, anomaly severity/kind, and relative duration, and handles missing/empty files cleanly.
- [ ] `./gauto status [--json]` displays up to 3 most recent anomalies from the last 24 hours (`Recent Anomalies`) and includes `recent_anomalies` in JSON output, while `./gauto stats` continues reading only `events.jsonl`.
- [ ] Unit tests (`tests/test_diag_store_cli.py`) and bridge WS contract tests (`tests/test_bridge_rpc.py`) pass, and `./ops/verify-harness.sh` passes.
