# sandbox-devd

Loopback HTTP/1.1 remote shell bridge, artifact transfer server, and detached job daemon for Linux and Windows, built with Go.

## Components

- `cmd/devd`: Loopback HTTP server (`127.0.0.1:19443`) for authenticated command streams, SHA-256 verified file/directory transfers, and persisted background jobs.
- `cmd/devctl`: Transparent SSH-style client (`devctl [-C dir] [-w] ...`, `status`, `push`, `pull`, `job`) with a local Unix-socket HTTP/1.1 connection multiplexer (`pool.sock`), endpoint failover, and SHA-256 binary self-update.

## Build & Verify

```bash
go test -race ./...
./ops/setup-host.sh --help      # Linux host
pwsh ./ops/setup-host.ps1       # Windows host
```

See `AGENTS.md` and `docs/deploy.md` for host deployment, bundle export, and module boundaries.

## Optional Extras

- `extras/gemini-auto/`: Optional Linux/Docker Chromium CDP helper for auto-confirming Gemini Web tool approval cards across multiple tabs. Completely decoupled from the Go `devd`/`devctl` build and runtime. See `extras/gemini-auto/README.md`.
