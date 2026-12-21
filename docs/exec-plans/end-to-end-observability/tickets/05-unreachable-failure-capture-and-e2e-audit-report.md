# 05: Unreachable Failure Capture & Full-Stack E2E Audit Verification

**What to build:** Capture all **Unreachable Failure** paths in `cmd/devctl`—network/TLS/proxy outages, timeouts, config/daemon startup failures, and local CLI misuse (typos, missing flags, retired `patch`/`read`)—into the local piggyback ring buffer using deterministic closed `err_cat` classification, render `unreachable_failures (sampled lower bound)` and top causes in `devd audit`, and complete full-stack E2E verification across all four observability metrics and backward compatibility.

**Blocked by:** 04: Client Ring Buffer & Piggyback E2E Latency

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `cmd/devctl` classifies pre-response failures with deterministic priority (`retired_cmd` > `cli_typo` > `cli_usage` > `config` > `daemon_start` > `tls` > `proxy` > `timeout` > `network` > `unknown`), buffers a `client_failure` summary (zero raw error strings, URL queries, or credentials), and preserves existing CLI exit codes and stdout/stderr output verbatim.
- [ ] On the next successful authenticated `devctl` call, buffered `client_failure` summaries flush via `X-Devctl-Telemetry` and persist in `audit.jsonl` with `record_kind="client_failure"`.
- [ ] `devd audit` `[observability]` reports `unreachable_failures (sampled lower bound)` total count and top `err_cat` causes (full map in `--json`), completely isolated from server `TotalEvents` and per-version server error rates.
- [ ] Full-stack `tests/e2e` suite verifies all 4 `[observability]` metrics (`e2e_latency`, `unreachable_failures`, `spill_readback`, `edit_quality`), `auth_denied` isolation, and mixed historical + v2 `audit.jsonl` parsing under isolated `DEVD_AUDIT_LOG`.
- [ ] `gofmt`, `go vet ./...`, `GOOS=windows GOARCH=amd64 go vet ./...`, `go test -race ./...`, and `go test ./ops/harnesscheck` all pass cleanly.
