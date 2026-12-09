# 05: Replayable Multi-Endpoint Stream Failover & Unified devctl job start CLI

**What to build:** Add `cmd/devctl/replay.go` so `poolDaemon` handles `X-Devctl-Local-Body-File` and optional `X-Devctl-Body-Gzip` requests over the local `0600` Unix socket—reopening the local file per failover attempt across all configured endpoints, streaming chunked gzip when requested, stripping all `X-Devctl-*` headers before forwarding upstream, and preserving `4xx` non-failover semantics—while removing manual failover retry from `cmd/devctl/push.go`; also align `devctl job start [-w]` positional command parsing with top-level `devctl [-w]` and verify both in `tests/e2e/{failover_test.go,jobs_test.go}`.

**Blocked by:** 04 (devctl push/pull ArchiveIO Cutover)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `cmd/devctl/replay.go` implements file-backed replayable upstream bodies and header stripping while keeping `cmd/devctl/daemon.go < 500` lines; `cmd/devctl/push.go` contains zero `isFailoverStatus` checks or manual retry loops.
- [ ] `tests/e2e/failover_test.go` verifies a single `devctl push` of a `> 64 KiB` compressible file and directory succeeds across `[dead_ep1, dead_ep2, live_ep3]`, confirms zero `X-Devctl-*` headers reach `live_ep3`, and confirms `401`/`403` errors are never masked by failover.
- [ ] `devctl job start [-w] <cmd...>` parses positional commands identically to `devctl [-w] <cmd...>` while preserving `-- <prog> [args...]`, `-f`, `--shell`, and stdin heredocs; `subHelpText["job"]` and `docs/references/devctl-usage.md` are updated and verified in `tests/e2e/jobs_test.go`.
- [ ] `./ops/verify-harness.sh`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` all pass.
