---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via devctl (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
# devctl

Drive the remote workspace through `devctl` on `PATH`:

- **Progressive context first:** Start tasks touching host files, services, browsers, or LAN nodes with `devctl cat AGENTS.md` and load its linked docs only on demand.
- **Read-only verbs:** Run `devctl status`, `devctl df [path...]`, `devctl ls [path...]`, `devctl du [path...]`, and `devctl cat <path...>` as standalone `execute_bash` calls.
- **Direct remote authoring:** Coalesce edits and mutations into one `devctl exec --stdin - -- python3 - << 'EOF' ... EOF` call rather than fragmented `bash -c` or bare destructive shell strings (never stage `.devx.py` or local files to `sync`/`push`, never chain `write_to_file` + `waitForPreviousTools: true`, and never pass `.env` paths or raw `Bearer` secrets in commands).
- **Background jobs & servers:** Run tasks >20s or HTTP servers via `devctl job start [-C dir] --label <name> -- <prog> [args...]`, `job logs <id>`, and `job cancel <id>` (never `nohup ... &` or `pkill -f`).
- **Bootstrap fallback:** If unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
