---
name: devctl
description: Connect to and manage a remote Linux or Windows host and LAN nodes via devctl.
---
# devctl

Run commands on the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH`:

- **Context:** Read `devctl cat AGENTS.md` first when touching host projects, services, or LAN nodes, loading linked docs on demand.
- **Execute (SSH-style):** Pass any shell command (`devctl [-C dir] 'rg -n pattern && git status'`), multi-line heredoc (`devctl [-C dir] << 'EOF' ... EOF`), or direct argv (`devctl [-C dir] -- <prog> [args...]`).
- **Long tasks & daemons:** Add `-w` (`devctl -w [-C dir] 'go test -race ./...'`) to run builds or test suites as disconnect-surviving remote jobs streamed to completion; use `devctl job <start|list|logs|cancel>` for persistent background daemons.
- **Parallel Git Swarm:** When acting as the main Hub session (not inside a `.swarm/` worker worktree) on multi-module Git work (`>= 2` independent slices; keep 1-2 file edits direct), load the `gswarm` skill to coordinate isolated worktree workers rather than built-in subagents.
- **Artifacts & safety:** Use `devctl pull` / `devctl push` only when transferring real files; edit remote code directly on the host rather than staging local copies to upload, and never echo `.env` files or raw `Bearer` tokens in CLI args/stdout.
- **Bootstrap:** Run `devctl status` to verify host OS/endpoint; if unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
