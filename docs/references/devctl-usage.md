# devctl CLI Reference

## 1. Subcommands

`devctl` provides read-only inspection shims, direct execution, artifact transfers, and detached background jobs over a persistent local HTTP/1.1 multiplexer (`pool.sock`):

```bash
devctl status                                       # Connectivity, host OS/arch, active endpoint
devctl ls [remote_path...]                          # Directory listing (handles spaces & multi-path)
devctl cat <remote_path...>                         # Read UTF-8 text files
devctl df [remote_path...]                          # Mounted filesystems & free space
devctl du [remote_path...]                          # Sorted top-level directory size breakdown
devctl run [-C dir] << 'EOF' ... EOF                # Stream multi-step shell script on remote host
devctl exec [-C dir] -- <prog> [args...]            # Direct argv execution without shell parsing
devctl job start --wait --label test -- make test   # Detached job streamed to completion in 1 call
devctl job start --label srv -- ./bin/server        # Detached background daemon (prints job_id)
devctl job logs <job_id> --follow                   # Stream output and exit code of a background job
devctl job cancel <job_id>                          # Terminate background job process group
devctl push <local_path> <remote_path>              # Upload file or directory (gzip / tar.gz + SHA-256)
devctl pull [--include-all] <remote>... <local>     # Download file(s) or filtered directory archive
```

- Paths under the local container `$HOME` are automatically rewritten to `~/...` when targeting a remote host with a different home directory.
- Protected host paths (`~/.config/devd`, `~/.local/bin/devd`, `~/.config/systemd/user/devd.service`) reject remote HTTP file writes; update via source repo and host installer instead.

## 2. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
