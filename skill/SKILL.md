---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via the pre-installed devx Python module (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
# devctl

Access the remote workspace (Linux or Windows host) through the pre-installed `devx` Python module.

## Rules

- Always write `.devx.py` in the current working directory and run the exact zero-argument command `python3 -m devx` (never build remote CLI chains in bash).
- Run `python3 -m devx` with no `.devx.py` (or `devx.status()`) to check `os=<linux|windows>/<arch>` and list primitives (`sh`, `py`, `cmd`, `pull`, `push`, `sync`, `job_start`, `job_logs`). `devx.sh(...)` runs Bash on Linux hosts and PowerShell on Windows hosts.
- On the first remote call of a task, read `AGENTS.md` in the remote workspace if present and follow its context links on demand.
- Develop and pass tests locally first (`TMPDIR="${TMPDIR:-$HOME/.cache/tmp}"`), then sync verified changes with `devx.sync(...)`. Always pass home-relative remote paths (`projects/app`, without `~`).
- If local client files are missing after a container reset, ask the user for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
