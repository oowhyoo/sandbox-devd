# devctl CLI Reference

## 1. Usage

```bash
devctl 'rg -n pattern && git status'                      # Run shell command on remote host
devctl -C projects/app << 'EOF' ... EOF                   # Run multi-step script in target directory
devctl -C projects/app -- rg -n pattern src/              # Direct argv execution without shell parsing
devctl -C projects/app read_file main.go --start-line 1 --end-line 120   # Bounded read (800L / 46 KiB; --offset BYTES supported)
devctl -C projects/app write_file note.txt --content "hi" # Create file (--overwrite / --append; --stdin / -f FILE)
devctl -C projects/app edit_file main.go --target A --replacement B      # Atomic single-file edit (--all / --dry-run; stdin SEARCH/REPLACE or -f FILE)
devctl -w -C projects/app 'go test -race ./...'           # Detached job streamed to completion
devctl status                                             # Connectivity, client/server version, active endpoint
devctl job start [-w] --label srv 'cmd'                   # Persistent background job
devctl job list                                           # List running and recent background jobs
devctl job wait <job_id> [--timeout SEC] [--tail N]       # Bounded wait + tail (exit 124 if still running)
devctl job logs <job_id> [--follow] [--timeout SEC]       # Stream job output
devctl job cancel <job_id>                                # Terminate background job process group
devctl push [--include-all] <local> <remote>              # Upload file or directory
devctl pull [--include-all] <remote>... <dst>             # Download file(s) or directory
```

- Independent `read_file`, `write_file`, and `edit_file` calls can be issued in parallel in one turn; `-C DIR` works both before and after these subcommands.
- Remote command stdout is capped at `16 KiB` by default with a spill path readable via `devctl read_file <spill_path>` (pass `--no-trunc` or `--max-output 0` to opt out).
- Metacharacter-free bare commands (no `|`, `&&`, `||`, `;`, `>`, `<`, `$`, `` ` ``, `~`, `*`, `?`, `\n`) automatically dispatch via `run-argv`.
- Legacy `devctl read` and `devctl patch` have been retired; invoking them prints a migration hint pointing to `read_file` / `edit_file`.
- Directory `push`/`pull` exclude `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` unless `--include-all` is set.
- Protected host paths (`~/.config/devd`, `~/.local/bin/devd`, `~/.config/systemd/user/devd.service`) reject remote HTTP writes; update via the host repo installer.

## 2. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
