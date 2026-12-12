# 01: Agent-Transparent Telemetry Pipeline, Build Version Anchors & Redacted Audit Log

**What to build:** Inject build-time `0.3.0+<git_sha>` version anchors into `devd` and `devctl`, silently emit `X-Devctl-Meta` (`sid`, `seq`, `cver`, `op`, `legacy_exec`, `tag`) from `devctl` through `--pool-daemon` (adding `ep` and `retries` while narrowing `replay.go` header stripping), unwrap legacy `devctl exec` transparently, and persist redacted size-rotated JSONL records to `<UserDataDir>/devd/audit.jsonl` via `internal/audit` while suppressing background `/v1/health` keepalives.

**Blocked by:** None (can start immediately)

**Status:** done

## Acceptance Criteria

- [ ] `devctl` commands run from `/working_dir/c_<hex>` produce identical `stdout`/`stderr`/exit codes as `v0.2.0` while appending one redacted JSONL entry to `audit.jsonl` with bare `<hex>` `sid`, monotonic `seq`, `cver`, `sver`, `ep`, `retries`, `op`, `exit_code`, and `dur_ms`.
- [ ] Background `--pool-daemon` `/v1/health` keepalives write zero lines to `audit.jsonl`; explicit `devctl status` writes one `op="status"` entry.
- [ ] Secrets (`Bearer`, `dvk1_`, `dvt1.`, `KEY=/TOKEN=/SECRET=/PASSWORD=`) are replaced with `[REDACTED]` in `cmd_head` and `StdinB64` bodies are never written to `audit.jsonl`.
- [ ] `audit.jsonl` rotates at `DEVD_AUDIT_MAX_BYTES` (default `10 MiB`, up to `.4`, mode `0600`) without failing requests under concurrency.
- [ ] `devctl exec -- <prog>` / `devctl exec '<cmd>'` runs transparently and records `legacy_exec=true` and `anti_patterns` containing `legacy_exec`.
- [ ] `ops/setup-host.sh` and `ops/setup-host.ps1` pass `-ldflags` version injection; `ops/verify-harness.sh`, `GOOS=windows go vet ./...`, and `go test -race ./...` pass.
