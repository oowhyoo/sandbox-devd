---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via devctl (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
<!-- skill-rev: v0.4.7 -->
# devctl

Manage the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH` (use `devctl --help` / `devctl <subcmd> --help` for flags):

- **Context:** Read `devctl cat AGENTS.md` on first host touch, then follow its Progressive Context Index on demand.
- **Inspect & Edit:** Use `devctl [-C dir] -- rg ...` and `devctl read <path> [--lines A:B]` for targeted slices. Edit existing files via local `write_to_file` (Codex `*** Begin Patch`) + `devctl patch -f /tmp/x.patch`; transfer whole files via `devctl push` / `devctl pull`.
- **Direct Execution:** Prefer direct, single-command `devctl -C <dir> -- <cmd>` calls—run independent checks as parallel tool calls, and invoke standard tool entrypoints (`go test`, `pytest`, `unittest`, `go build`, atomic `git`/`gh` with `-F`/`--body-file`) over opaque `.sh`/`.py` wrappers or `&&`/heredoc chains. Use `devctl -w` for foreground builds/tests, or `devctl job start` + `devctl job wait` for long runs.
- **Clean Context & Deny Recovery:** Keep secret-scanner regexes, deny-rule lists, raw tokens, and Base64 payloads out of chat context and CLI arguments to avoid session contamination. On `POLICY_DECISION_DENY`, stop immediately on `sudo`/destructive ops; otherwise try at most 2 structurally distinct pivots (transparent primitive or simpler atomic command), then circuit-break with one exact command for the user (or recommend a fresh session if benign commands fail).
- **Bootstrap:** Check with `devctl status`; after a container reset, ask for `devctl-bundle.tar.gz` and install to `~/.local/bin` (prefer `tar -xzf ... -O` if `install.py` is blocked).
