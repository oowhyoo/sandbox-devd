# devctl CLI Reference

## 1. Usage

`devctl` acts as a transparent remote shell pipe backed by a persistent local HTTP/1.1 multiplexer (`pool.sock`), plus file transfer and detached job controls:

```bash
devctl 'rg -n pattern && git status'                # Run shell command on remote host
devctl -C projects/app << 'EOF' ... EOF             # Stream multi-step script in target directory
devctl -C projects/app -- python3 -c '...'          # Direct argv execution without shell parsing
devctl -w -C projects/app 'go test -race .'         # Detached job streamed to completion in 1 call
devctl status                                       # Connectivity, host OS/arch, active endpoint
devctl job start [-w] --label srv 'cmd'             # Persistent background job (positional cmd, -f, --shell, stdin, or -- prog args)
devctl job start --label srv -- ./bin/server        # Direct argv background daemon (prints job_id)
devctl job list                                     # Inspect running and recent background jobs
devctl job logs <job_id> --follow [--timeout SEC]   # Stream output and exit code (exit 124 on timeout)
devctl job wait <job_id> [--timeout SEC] [--tail N] # Wait bounded time, print last N lines (default 50; exit 124 on timeout)
devctl job cancel <job_id>                          # Terminate background job process group
devctl push [--include-all] <local> <remote>        # Upload file or filtered directory (gzip / tar.gz + SHA-256)
devctl pull [--include-all] <remote>... <dst>       # Download file(s) or filtered directory archive
```

- Directory `push` and `pull` symmetrically exclude `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` by default; pass `--include-all` to include them.
- Paths under the local container `$HOME` are automatically rewritten to `~/...` when targeting a remote host with a different home directory.
- Protected host paths (`~/.config/devd`, `~/.local/bin/devd`, `~/.config/systemd/user/devd.service`) reject remote HTTP file writes; update via source repo and host installer instead.

## 2. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
