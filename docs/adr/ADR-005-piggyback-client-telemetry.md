---
id: ADR-005
applies_to: ["cmd/devctl/**/*", "internal/audit/**/*", "internal/auth/**/*", "internal/patch/**/*", "internal/runner/**/*"]
status: accepted
---

# Zero-RTT Piggyback Client Telemetry and Structured Call Context

## Context

`devd`'s `audit.jsonl` previously recorded only authenticated server-side request execution, leaving blind spots in sandbox-to-host E2E latency, unreachable network/proxy outages, local CLI misuse (typos, usage errors, retired `patch`/`read` calls), auth denials, `edit_file` anchor quality, and `read_file` **Spill Readback** loops. Adding a separate telemetry endpoint, trailing flush request, or background uploader would add tail latency and failure modes inside ephemeral sandboxes.

## Rules

- MUST: Buffer prior client timing and **Unreachable Failure** summaries in a bounded, symlink-safe local sandbox ring buffer (`<= 50` records, `<= 16 KiB`, drop oldest on overflow) using atomic claim-and-restore semantics, and attach them via `X-Devctl-Telemetry` (`<= 8 KiB`) only to existing outgoing `devctl` requests with zero trailing flush requests.
- MUST: Generate a client `req_id` per CLI invocation (reused across pool retries) and record it on both the server `audit.Event` and piggybacked `client_timing` records, with deduplication on retry/replay so multi-endpoint retries never double-count telemetry.
- MUST: Measure `client_dur_ms` (full CLI invocation including pool hop and retries) and `dial_ms` (transport connect time; `0` on keep-alive reuse) strictly via monotonic client clocks, and define `pool_reused` strictly as routing through an already-running local pool daemon.
- MUST: Treat all local telemetry I/O and server-side `X-Devctl-Telemetry` parsing/validation (closed enum whitelist, numeric bounds, array cap, per-line cap under `DEVD_AUDIT_MAX_BYTES`) as strictly fail-open without emitting warnings to `devctl` stdout/stderr.
- MUST: Isolate `client_timing`, `client_failure`, and rate-limited `auth_denied` records from server `TotalEvents`, per-version server error rates, and server p50/p95 denominators in `devd audit`, and label client failure counts as a sampled lower bound.
- MUST: Keep all new **Call Context** and telemetry fields optional (`omitempty`) so `devd audit` remains backward-compatible with historical logs and computes new metrics using only populated events as the denominator, attributing **Spill Readback** via a stable `spill_id` shared between `run` and `read_file`.
- MUST NOT: Parse or persist `X-Devctl-Telemetry` on unauthenticated requests, or record free-text command arguments, file bodies, URL queries/userinfo, raw error strings, stack traces, or credentials (`Authorization`, `DEVD_*`) in telemetry or **Call Context**.

## Considered Options

- **Standalone telemetry endpoint or trailing flush on exit**: Rejected because it adds an extra RTT to every short CLI invocation and creates orphan failure paths when the sandbox tears down.
- **Merging client failures into headline server error rate**: Rejected because proxy drops or model CLI typos would distort `devd` server reliability and break comparability with historical `audit.jsonl` logs.

## Verify

```bash
go test -v ./ops/harnesscheck
```
