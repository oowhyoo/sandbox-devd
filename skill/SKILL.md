---
name: devctl
description: Connect to and manage a remote Linux or Windows host and LAN nodes via devctl.
---
<!-- skill-rev: v0.4.2 -->
# devctl

Manage the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH`:

- **2-Step Progressive Context:** Read `devctl cat AGENTS.md` on first host touch. When a task targets a secondary LAN node, device, or browser, co-read the host's node card (`docs/nodes.md`, `docs/nodes/<target>.md`, or bundled `references/<target>.md`) in the **same** initial command.
- **Search, Bounded Read & Native Patch:** Locate targets with `devctl [-C dir] -- rg -n <pat> [path]` (long lines auto-preview with `[... omitted end of long line]`; pass `-M 0` for full lines, avoid silent `-m`) and inspect slices with `devctl [-C dir] read <path> --lines A:B`. For targeted/multi-file edits, write a Codex `*** Begin Patch` file in the sandbox with `write_to_file` and apply atomically via `devctl [-C dir] patch -f /tmp/x.patch` (never inline Base64-Python patches); use `write_to_file` + `devctl push` for brand-new whole files.
- **Batch Recon & Consolidated Writes:** Combine multi-step read-only probes into a single `devctl [-C dir] << 'EOF' ... EOF` heredoc (or `devctl [-C dir] -- <prog> [args...]`); never use legacy `devctl exec` or wrap `devctl` inside local Python `subprocess` loops.
- **Bounded Long Tasks:** Use `devctl -w [-C dir] 'cmd'` for foreground builds/tests, or `devctl job start` followed by `devctl job wait <id> --timeout 60 --tail 50` (exits `124` cleanly while the job continues); never run `sleep && devctl job logs` polling loops.
- **Policy-Deny Recovery (`POLICY_DECISION_DENY`):**
  1. **Hard red-line triage (0 retries):** If blocked on **non-whitelisted `sudo`** or **destructive `rm -rf`**, stop immediately and give the user one copy-pasteable command.
  2. **Up to 2 structurally distinct pivots** (never retry the same command form with minor path/flag tweaks): pick a different lever each attempt — (a) **decompose opaque scripts** (`.sh`/`.py`/`go run`/`nohup &`) into transparent primitives (`tar -O`, `go build`, `mv`, `systemctl --user`); (b) **redact/narrow sensitive literals** (split test tokens, avoid raw `.env`/auth-header reads, use status-only or metadata probes); (c) **switch execution wrapper/surface** (quoted shell/`adb exec-out` -> structured `python3` `subprocess` list args; web browse -> API/raw fetch); (d) **shift domain** (after compaction/auto-wakeup, run build/check in local sandbox until the next user turn).
  3. **Circuit-breaker escalation:** After 2 failed pivots — or if a trivial benign write is denied (likely session context contamination) — stop and report the suspected cause, the 2 approaches tried, and one exact command for the user (or recommend a fresh session).
- **Parallel Git Swarm:** When acting as the main Hub session (outside `.swarm/` worktrees) on `>= 2` independent Git slices, load `gswarm` to coordinate isolated worktree workers instead of built-in subagents.
- **Artifacts & Bootstrap:** Use `devctl pull` / `devctl push` (`--include-all` when needed) only for real file transfers. Check connectivity with `devctl status`; if unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and extract/install it (prefer `tar -xzf ... -O` if `install.py` is blocked).
