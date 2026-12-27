# sandbox-devd

Loopback HTTP/1.1 remote shell bridge, artifact transfer server, and detached job daemon for Linux and Windows, built with Go.

## Components

- `cmd/devd`: Loopback HTTP server (`127.0.0.1:19443`) for authenticated command streams, SHA-256 verified file/directory transfers, and persisted background jobs.
- `cmd/devctl`: Transparent SSH-style client (`devctl [-C dir] [-w] ...`, `status`, `read_file`, `write_file`, `edit_file`, `push`, `pull`, `job`) with a local Unix-socket HTTP/1.1 connection multiplexer (`pool.sock`), endpoint failover, and SHA-256 binary self-update.

## Build & Verify

```bash
go test -race ./...
./ops/setup-host.sh --help      # Linux host
pwsh ./ops/setup-host.ps1       # Windows host
```

See `AGENTS.md`, `docs/references/devctl-usage.md`, and `docs/deploy.md` for CLI usage, host deployment, bundle export, and module boundaries.

## Optional Extras

- `extras/gemini-auto/`: Optional multi-account Gemini Web browser runtime (`gauto`) and **Norn** autonomous control plane (`gtask`, `gswarm`, `ghistory`). Completely decoupled from the Go `devd`/`devctl` build and runtime. See `extras/gemini-auto/README.md`.
