---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via devctl (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
# devctl

Access the remote workspace (Linux or Windows host) directly through the pre-installed `devctl` CLI on `PATH` (`/usr/local/bin/devctl`).

## Rules

- **Use built-in read-only subcommands first (single `execute_bash` call, no helper scripts):**
  - Connectivity & host OS: `devctl status`
  - Mounted disks & free space: `devctl df`
  - Directory listing (supports spaces & multiple paths): `devctl ls /srv/ssd` or `devctl ls /mnt/data /mnt/share`
  - Subdirectory size breakdown: `devctl du /srv/ssd`
  - Read remote text file: `devctl cat AGENTS.md`
- **Mutations, sync & background jobs:**
  - Direct argv execution (no shell): `devctl exec [-C dir] -- <prog> [args...]`
  - File transfer & incremental sync (use home-relative paths like `projects/app`, without `~`): `devctl pull <remote> <local>`, `devctl push <local> <remote>`, `devctl sync <local_dir> <remote_dir>`
  - Detached background jobs: `devctl job start --label <name> -- <prog> [args...]`, `devctl job list`, `devctl job logs <id>`
- **Sandbox safety hygiene:**
  - Never write `.devx.py` hidden files or inspect local container dotfiles (`~/.config`, `~/.local`) — `devctl` is already configured and ready to call directly.
  - Keep remote commands strictly scoped to what the user asked; do not run speculative cloud-CLI discovery loops (`gcloud`, `gsutil`, `aws`).
  - When modifying repositories or host services, read `devctl cat AGENTS.md` first and follow its links on demand.
- If `devctl` reports missing configuration after a container reset, ask the user for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
