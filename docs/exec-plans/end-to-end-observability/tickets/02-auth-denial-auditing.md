# 02: Rate-Limited Auth Denial Auditing

**What to build:** Record minimal, rate-limited `auth_denied` events in `audit.jsonl` when `internal/auth.Middleware` rejects an unauthenticated request (`401`/`403`) without ever parsing `X-Devctl-Telemetry`, and surface the `auth_denied` count in `devd audit` (shown in default text `[observability]` when `> 0`, always present in `--json`) while keeping server error rates unaffected.

**Blocked by:** 01: Audit Event Schema, req_id Correlation & Metric Isolation

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `auth.Middleware` remains outside `rec.Middleware`; rejected requests (`401`/`403`) never parse or persist `X-Devctl-Telemetry` headers.
- [ ] Rejected requests emit a rate-limited `audit.Event` with `record_kind="auth_denied"`, HTTP status, closed `auth_reason` enum, path class, and loopback-only sanitized `client_ip` (never logging tokens, `Authorization` headers, or raw URL queries).
- [ ] `devd audit` reports `auth_denied` count in `--json` and in the `[observability]` text section when `> 0`, while keeping server `TotalEvents` and per-version server error rates completely unchanged.
- [ ] Unit and integration tests in `internal/auth` and `internal/audit` (plus E2E test with invalid token + `X-Devctl-Telemetry` header) pass under `go test -race` and `go test ./ops/harnesscheck`.
