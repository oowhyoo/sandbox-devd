# devctl CLI Reference

Run `devctl --help` or `devctl <subcmd> --help` for the authoritative flag list. Key workflows and non-obvious runtime contracts follow.

## 1. Common Usage

```bash
devctl -C projects/app -- rg -n pattern src/              # Direct argv execution without shell parsing (preferred)
devctl 'rg -n pattern'                                    # Run remote command (metacharacter-free uses run-argv)
devctl -C projects/app read_file main.go --start-line 1 --end-line 120   # Bounded read (800L / 46 KiB; --lines A:B, --offset BYTES, -n/-N, --wait SEC)
devctl -C projects/app write_file note.txt --content "hi" # Create file (--overwrite / --append; --stdin / -f FILE)
devctl -C projects/app edit_file main.go --target A --replacement B      # Atomic single-file edit (--all / --dry-run; stdin SEARCH/REPLACE or -f FILE)
devctl -w -C projects/app 'go test -race ./...'           # Detached job streamed to completion
devctl status [--routes]                                  # Connectivity, versions, active endpoint (--routes for path health)
devctl job start [-w] [-C DIR] [--label srv] 'cmd'        # Persistent background job (-f SCRIPT, --shell CMD, --timeout SEC)
devctl job list                                           # List running and recent background jobs
devctl job wait <job_id> [--timeout SEC] [--tail N]       # Bounded wait + tail (exit 124 if still running)
devctl job logs <job_id> [--follow] [--timeout SEC]       # Stream job output
devctl job cancel <job_id>                                # Terminate background job process group
devctl push [--include-all] [--mode OCTAL] <local> <remote>  # Upload file or directory
devctl pull [--include-all] <remote>... <dst>             # Download file(s) or directory
```

## 2. Non-Obvious Runtime Contracts

- **Parallel file primitives:** Independent `read_file`, `write_file`, and `edit_file` calls can be issued in parallel in one turn; `-C DIR` works both before and after these subcommands.
- **Output cap & spill readback:** Remote command stdout is capped at `16 KiB` by default with a spill path readable via `devctl read_file <spill_path>` (pass `--no-trunc` or `--max-output 0` to opt out).
- **Automatic `run-argv` dispatch:** Bare commands without shell metacharacters (`|`, `;`, `>`, `<`, `$`, `` ` ``, `~`, `*`, `?`, `\n`, `{`, `}`, `!`, `#`, `\`, `&&`), leading `KEY=VAL` env assignments, or single-arg whitespace/quotes automatically dispatch via `run-argv`.
- **Retired subcommands:** Legacy `devctl read` and `devctl patch` are retired; invoking them exits `2` with a migration hint pointing to `read_file` / `edit_file`.
- **Archive exclusions:** Directory `push`/`pull` exclude `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` unless `--include-all` is set.
- **Protected host paths:** `~/.config/devd`, `~/.local/bin/devd`, `~/.local/bin/devd.exe`, and `~/.config/systemd/user/devd.service` reject remote HTTP writes; update via the host repo installer.

## 3. Troubleshooting

- `401 ERR_UNAUTHORIZED`: Token expired or rotated; re-export bundle via `devd bundle` or mint a key with `devd token static`.
- `403 ERR_PATH_OUTSIDE_ROOT`: Path resolved outside `allowed_roots` in `~/.config/devd/config.json`; pass home-relative paths (`projects/app`).
