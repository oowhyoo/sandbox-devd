---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via devctl (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
# devctl

Access the remote workspace (Linux or Windows host) directly through the pre-installed `devctl` CLI on `PATH` (`/usr/local/bin/devctl`).

## Rules

- **Read-Only Inspection (single standalone `execute_bash`, zero local files):**
  - Use `devctl status`, `devctl df [path...]`, `devctl ls [path...]`, `devctl du [path...]`, and `devctl cat <path...>` directly.
- **Remote Authoring, Edits & Verification (write directly on remote host via `devctl exec`):**
  - Create or update remote scripts, configs, and source files directly on the remote host in a single `devctl exec` call (e.g., `devctl exec --stdin - -- python3 - << 'EOF' ... EOF` using `pathlib.Path`), and run linters/tests/builds directly on the remote host (`devctl exec [-C dir] -- go test ./...`).
  - Do not stage files in the local cloud container with `write_to_file` and export them via `devctl sync` or `devctl push`. Reserve `devctl push` / `pull` strictly for transferring user-uploaded chat attachments when explicitly requested.
- **Core CLI Verbs:**
  - Read-only: `devctl status`, `devctl df`, `devctl ls`, `devctl du`, `devctl cat`
  - Direct execution & authoring: `devctl exec [-C dir] [--stdin -] -- <prog> [args...]`, `devctl run [-C dir] [cmd]`
  - Background jobs: `devctl job start [-C dir] --label <name> -- <prog> [args...]`, `devctl job list`, `devctl job logs <id>`
- **Workspace Hygiene:**
  - Do not create `.devx.py` dotfile runners or inspect local container dotfiles (`~/.config`, `~/.local`).
  - Keep remote commands scoped to the user's goal; avoid speculative cloud-CLI discovery loops (`gcloud`, `gsutil`, `aws`).
  - When modifying repositories or host services, read `devctl cat AGENTS.md` first and follow its links on demand.
- If `devctl` reports missing configuration after a container reset, ask the user for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
