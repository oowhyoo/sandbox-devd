# 01: Audit Event Schema, req_id Correlation & Metric Isolation

**What to build:** Establish the backward-compatible `audit.Event` schema for optional **Call Context** and client telemetry fields, wire a client-generated `X-Devctl-Req-Id` (`req_id`) end-to-end from `devctl` (reused across pool retries) into `devd`'s `audit.jsonl`, and isolate non-server records (`record_kind != ""`) from existing server `TotalEvents`, server error rates, and server p50/p95 in `devd audit`. Also replace heuristic concurrency guesses with `client_sent_ms` / `batch_id` when present.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `cmd/devctl` generates a short opaque `req_id` per CLI invocation, sends it via `X-Devctl-Req-Id` (reused across pool cross-endpoint retries), and attaches `client_sent_ms` (and `batch_id` when applicable).
- [ ] `internal/audit.Event` adds optional (`omitempty`) fields for `req_id`, `record_kind` (`"" | "client_timing" | "client_failure" | "auth_denied"`), `client_sent_ms`, `batch_id`, and `audit.Recorder` persists `req_id` on authenticated server events.
- [ ] `internal/audit` (`Analyze` and `computeVersions`) strictly filters `TotalEvents`, overall/per-version server error rates, and server p50/p95 to `record_kind == ""` events, leaving metrics identical on logs with injected `client_timing`, `client_failure`, or `auth_denied` rows.
- [ ] `devd audit` parses historical `audit.jsonl` files lacking any new fields without error, and reports `n=0` / `n/a` cleanly for unpopulated optional metrics.
- [ ] Concurrency-aware retry attribution in `internal/audit/metrics.go` uses `client_sent_ms` / `batch_id` when present so parallel tool calls are not miscounted as friction retries.
- [ ] `go test -race ./internal/audit/... ./cmd/devctl/...` and `go test ./ops/harnesscheck` pass with zero complexity/nesting/param violations.
