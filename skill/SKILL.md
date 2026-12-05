---
name: devctl
description: Connect to and manage the user's Linux server and workspace via the pre-installed devx Python module (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
# devctl

Access the remote Linux workspace through the pre-installed `devx` Python module.

## Rules

- Always write `.devx.py` in the current working directory and run the exact zero-argument command `python3 -m devx` (never build remote CLI chains in bash).
- On the first remote call of a task, read `AGENTS.md` if present (`devx.sh("test -f AGENTS.md && cat AGENTS.md || true")`) and follow its context links on demand.
- Develop and pass tests locally first (`TMPDIR="${TMPDIR:-$HOME/.cache/tmp}"`), then sync verified changes with `devx.sync(...)`. Always pass home-relative remote paths (`projects/app`, without `~`).
- Run `python3 -m devx` with no `.devx.py` to check connectivity and list `devx` primitives (`sh`, `py`, `cmd`, `pull`, `push`, `sync`, `job_start`, `job_logs`).
- If local client files are missing after a container reset, ask the user for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
