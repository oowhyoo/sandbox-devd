# sandbox-devd

Loopback HTTP/1.1 workspace runner, artifact transfer bridge, and detached job daemon for Linux and Windows, built with Go.

## Components

- `cmd/devd`: Loopback HTTP server (`127.0.0.1:19443`) for authenticated command streams, SHA-256 verified file/directory transfers, and persisted background jobs.
- `cmd/devctl`: Static client CLI (`status`, `ls`, `cat`, `df`, `du`, `run`, `exec`, `push`, `pull`, `job`) with a local Unix-socket HTTP/1.1 connection multiplexer (`pool.sock`), endpoint failover, and SHA-256 binary self-update.

## Build & Verify

```bash
go test -race ./...
./ops/setup-host.sh --help      # Linux host
pwsh ./ops/setup-host.ps1       # Windows host
```

See `AGENTS.md` and `docs/deploy.md` for host deployment, bundle export, and module boundaries.
