---
id: ADR-003
applies_to: ["cmd/devctl/**/*", "cmd/devd/**/*", "internal/clientembed/**/*"]
status: accepted
---

# Native Static Go Client and Persistent Unix-Socket HTTP/1.1 Multiplexer

## Context

Opening fresh short-lived HTTP clients per command suffers repeated TLS handshakes, dual-stack DNS stalls, and HTTP/2 proxy idle resets. A single local Unix-socket multiplexer keeps one warm upstream connection across commands and handles endpoint failover transparently.

## Rules

- MUST: Build `cmd/devctl` as a zero-dependency static Go binary sharing the repository's `go.mod`.
- MUST: Route all `devctl` operations (`status`, `ls`, `cat`, `df`, `du`, `exec`, `run`, `job`, `push`, `pull`) through the local `--pool-daemon` Unix domain socket (`pool.sock`) speaking streaming HTTP/1.1 without full-body buffering.
- MUST: Configure the daemon's upstream `http.Transport` to dial `tcp4` (except explicit IPv6 literals), disable HTTP/2 (`ForceAttemptHTTP2: false`), maintain a 12s active `/v1/health` keepalive while used within the last 5 minutes, and exit cleanly after 5 minutes of inactivity.
- MUST: Serve the compiled `devctl` binary from `GET /v1/client` with `X-Content-Sha256` and expose `client_sha256` on `GET /v1/health` for automatic background binary self-updates.

## Verify

```bash
./ops/verify-harness.sh && go test -race ./...
```
