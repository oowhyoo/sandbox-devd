# 04: Client Ring Buffer & Piggyback E2E Latency

**What to build:** Implement a symlink-safe, file-locked atomic **claim-and-restore** local ring buffer (`<= 50` records, `<= 16 KiB`, drop oldest on overflow) in `cmd/devctl`; measure monotonic `client_dur_ms` (full CLI invocation including pool retries), `dial_ms` (`httptrace`, `0` on keep-alive reuse), `pool_reused` (warm pool daemon), `auto_tilde`, `cap_mode`, and `input_mode`; piggyback `X-Devctl-Telemetry` (`<= 8 KiB` bounded batch) on outgoing requests with zero trailing flush; validate, deduplicate, and persist `client_timing` on authenticated `devd` requests; and display `e2e_latency` in `devd audit`.

**Blocked by:** 01: Audit Event Schema, req_id Correlation & Metric Isolation

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `cmd/devctl` atomically claims up to `<= 8 KiB` of buffered items into `X-Devctl-Telemetry` (base64url compact JSON), commits deletion only after receiving a `devd` HTTP response, restores items on transport failure, and retains remaining items within the `<= 50` / `<= 16 KiB` cap (dropping oldest on overflow).
- [ ] Local buffer operations reject symlinks (`Lstat` / `O_NOFOLLOW`), handle concurrent `devctl` processes safely under `-race`, and fail open silently on unwritable/read-only cache directories with zero stdout/stderr warnings.
- [ ] `devd` parses `X-Devctl-Telemetry` only after auth succeeds, enforces closed enums, array/duration/timestamp bounds, single-line size below `DEVD_AUDIT_MAX_BYTES`, and item-ID deduplication across pool retries; malformed or oversized headers are silently ignored without affecting the primary request.
- [ ] `devd audit` `[observability]` displays `e2e_latency` (client E2E p50/p95 vs. server p50/p95, `dial` p50/p95, and sample size `n`) using only populated `client_timing` events as the denominator, with full breakdown in `--json`.
- [ ] Zero trailing flush HTTP requests are emitted on `devctl` exit; `go test -race ./cmd/devctl/... ./internal/audit/...` and `go test ./ops/harnesscheck` pass.
