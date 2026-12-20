# 04: CLI Surface Cutover, Skill `v0.5.0`, and Release Verification

**What to build:** Complete the public cutover to the Antigravity-aligned File Primitives: update `devctl --help` and subcommand help to expose `read_file`, `write_file`, `edit_file`, `status`, `push`, `pull`, and `job` while hiding legacy `read` and `patch` (preserving both as working compatibility aliases), add `likelySubcommandTypos` hints for legacy Antigravity/short names (`view_file`, `write_to_file`, `replace_file_content`, `edit`, `write`), update `skill/SKILL.md` (`skill-rev: v0.5.0`, `<= 45` lines) and reference docs (`ARCHITECTURE.md`, `docs/references/devctl-usage.md`), and pass all release gates.

**Blocked by:** 01 (`read_file` and `write_file`), 02 (`edit_file`), 03 (`Output Cap` and Auto-Argv)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `devctl --help` lists `read_file`, `write_file`, `edit_file`, `status`, `push`, `pull`, `job` and omits `read` and `patch`, while legacy `devctl read` and `devctl patch` still execute cleanly (AC-9).
- [ ] Invoking `view_file`, `write_to_file`, `replace_file_content`, `edit`, or `write` prints a 1-line `likelySubcommandTypos` correction instead of executing a remote shell command (AC-9b).
- [ ] `skill/SKILL.md` is updated to `<!-- skill-rev: v0.5.0 -->` within the `<= 45` line cap with zero private IPs/hostnames, teaching `read_file`, `write_file`, `edit_file`, parallel invocation, and transparent `devctl -C <dir> -- <cmd>` (replacing `devctl cat AGENTS.md` with `devctl read_file AGENTS.md`).
- [ ] `ARCHITECTURE.md` and `docs/references/devctl-usage.md` accurately reflect the `v0.5.0` CLI surface and `internal/patch/` responsibilities.
- [ ] Full release verification passes cleanly: `./ops/verify-harness.sh`, `go test ./ops/harnesscheck`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` (AC-10).
