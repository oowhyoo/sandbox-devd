---
name: devctl
description: Connect to and manage a remote Linux or Windows host and LAN nodes via devctl.
---
# devctl

Manage the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH`:

- **Context:** Read `devctl cat AGENTS.md` first when touching host projects, services, or LAN nodes, loading linked docs on demand.
- **Inspect:** `devctl status`, `devctl ls [path...]`, `devctl cat <path...>`, `devctl df [path...]`, `devctl du [path...]`.
- **Execute:** Run commands or multi-step scripts directly on the host via `devctl run [-C dir] << 'EOF' ... EOF` or `devctl exec [-C dir] -- <prog> [args...]`.
- **Long tasks & daemons:** Use `devctl job start --wait [-C dir] --label <name> -- <prog> [args...]` (or omit `--wait` and use `job logs <id> -f` / `job cancel <id>`) for builds, test suites, and servers so processes survive disconnects and stay tracked.
- **Artifacts & safety:** Use `devctl pull` / `devctl push` only when transferring real files; edit remote code directly on the host rather than staging local copies to upload, and never echo `.env` files or raw `Bearer` tokens in CLI args/stdout.
- **Bootstrap:** If unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
