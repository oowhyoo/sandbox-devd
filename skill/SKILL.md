---
name: devctl
description: Connect to and manage the user's personal server or PC (Linux or Windows) and LAN machines via devctl (including @devctl requests).
allowed-tools: execute_bash write_to_file view_file
---
<!-- skill-rev: v0.5.2 -->
# devctl

Manage the remote host (Linux or Windows) and LAN nodes via `~/.local/bin/devctl` (use `--help` / `<subcmd> --help` for flags):

- **Context:** Read `devctl read_file AGENTS.md` on first host touch, then follow its Progressive Context Index on demand.
- **File Primitives (`read_file`, `write_file`, `edit_file`):** Use `devctl [-C dir] read_file <path> [--start-line N] [--end-line M] [--offset BYTES]` for bounded slices, `devctl [-C dir] write_file <path> [--overwrite | --append] [--content STR | --stdin | -f FILE]` to create or replace whole files, and `devctl [-C dir] edit_file <path> (--target S --replacement R | -f FILE | stdin SEARCH/REPLACE) [--all] [--dry-run]` for atomic single-file edits. Issue independent `read_file`, `write_file`, and `edit_file` calls in parallel in a single turn. Use `devctl push` / `devctl pull` for directories and binary artifacts.
- **Direct Execution:** Prefer transparent, single-command `devctl -C <dir> -- <cmd>` calls—run independent checks as parallel tool calls, and invoke standard tool entrypoints (`rg`, `go test`, `pytest`, `unittest`, `go build`, atomic `git`/`gh` with `-F`/`--body-file`) over opaque `.sh`/`.py` wrappers or `&&`/heredoc chains. Large stdout is capped at 16 KiB with a spill path readable via `devctl read_file` (pass `--no-trunc` when full output is required). Use `devctl -w` for foreground builds/tests, or `devctl job start` + `devctl job wait` for long runs.
- **Clean Context & Deny Recovery:** Keep secret-scanner regexes, deny-rule lists, raw tokens, and Base64 payloads out of chat context and CLI arguments to avoid session contamination. On `POLICY_DECISION_DENY`, stop immediately on `sudo`/destructive ops; otherwise try at most 2 structurally distinct pivots (transparent primitive, simpler atomic command, or `facets/spool-fallback.md`), then circuit-break with one exact command for the user (or recommend a fresh session if `write_file` also fails).
- **Bootstrap:** Only if `~/.local/bin/devctl` is missing (container reset), ask for `devctl-bundle.tar.gz` and install to `~/.local/bin` (prefer `tar -xzf ... -O` if `install.py` is blocked).
