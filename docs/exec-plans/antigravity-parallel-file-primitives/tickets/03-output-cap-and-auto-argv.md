# 03: Command Output Cap and Auto-Argv Dispatch

**What to build:** Protect agent working context and eliminate unnecessary shell spawns on remote command execution (`devctl [-C DIR] -- <cmd>` and bare commands): add a default `16 KiB` server-side **Output Cap** on stdout that streams normal outputs untouched, caps oversized stdout to head+tail excerpts while spilling full output to a `devd`-managed spill directory readable by `read_file` (with lazy pruning of files `> 24h` or `> 50` files and `--no-trunc` opt-out), and automatically route metacharacter-free bare commands via `run-argv` instead of `run-shell`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] Remote commands with stdout `<= 16 KiB` stream identically to current behavior with zero spill files created.
- [ ] Remote commands with stdout `> 16 KiB` without `--no-trunc` preserve the remote exit code verbatim, emit head (`8 KiB`) + tail (`4 KiB`) excerpts with a `devctl read_file <spill_path>` hint, and return full stdout when `--no-trunc` is passed (AC-7).
- [ ] `devctl read_file <spill_path>` can read `devd`-managed spill files even when `allowed_roots` excludes `/tmp`, while writes to the spill directory remain blocked and stale spill files (`> 24h` or beyond latest 50) are lazily pruned (AC-7b).
- [ ] Bare `devctl <prog> <args...>` invocations without `--` and without shell metacharacters (`|`, `&&`, `||`, `;`, `>`, `<`, `$`, `` ` ``, `~`, `*`, `?`, `\n`) dispatch via `run-argv` instead of `run-shell`, while commands containing metacharacters continue using `run-shell` (AC-8).
- [ ] Covered by `tests/e2e/` black-box tests verifying Output Cap spill + `read_file` readback, `--no-trunc`, exit-code preservation, and auto-argv dispatch under `go test -race ./...` and `GOOS=windows GOARCH=amd64 go vet ./...`.
