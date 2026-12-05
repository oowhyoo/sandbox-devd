# devctl & devx Reference

## 1. Direct CLI (`devctl`)

`devctl` provides built-in read-only inspection verbs alongside execution, file sync, and background jobs:

```bash
devctl status                                # Connectivity, host OS/arch, active endpoint
devctl df [remote_path...]                   # Mounted filesystems & free space
devctl ls [remote_path...]                   # Directory listing (handles spaces & multi-path)
devctl du [remote_path...]                   # Sorted top-level directory size breakdown
devctl cat <remote_path...>                  # Read UTF-8 text files
devctl exec [-C dir] -- <prog> [args...]     # Direct argv execution without shell parsing
devctl sync ./work projects/app --delete     # Incremental workspace directory sync
devctl job start --label build -- make test  # Restart-surviving background job
devctl job logs <job_id> --follow            # Stream job output
```

- Pass home-relative remote paths (`projects/<repo>`, without `~`) to `pull`, `push`, and `sync`.
- Protected host paths (`~/.config/devd`, `~/.local/bin/devd`, `~/.config/systemd/user/devd.service`) reject remote HTTP file writes; update via source repo and host installer instead.

## 2. Python Module (`devx`)

For multi-step Python automation (`import devx`), `devx` wraps `devctl` (`devx.status()`, `devx.cmd()`, `devx.sh()`, `devx.py()`, `devx.pull()`, `devx.push()`, `devx.sync()`, `devx.job_start()`, `devx.job_logs()`).

## 3. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
