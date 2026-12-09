---
name: devctl
description: Connect to and manage a remote Linux or Windows host and LAN nodes via devctl.
---
# devctl

Run commands on the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH`:

- **Context:** Read `devctl cat AGENTS.md` first when touching host projects, services, or LAN nodes, loading linked docs on demand.
- **Execute (SSH-style):** Pass any shell command (`devctl [-C dir] 'rg -n pattern && git status'`), multi-line heredoc (`devctl [-C dir] << 'EOF' ... EOF`), or direct argv (`devctl [-C dir] -- <prog> [args...]`).
- **Long tasks & daemons:** Add `-w` (`devctl -w [-C dir] 'go test -race ./...'`) to run builds or test suites as disconnect-surviving remote jobs streamed to completion; use `devctl job <start|list|logs|cancel>` for persistent background daemons.
- **Parallel Git Swarm (`gswarm`):** On multi-module Git work (`>= 2` independent slices; keep 1-2 file edits direct), silently orchestrate up to 5 containerized Task-mode workers via `~/projects/sandbox-devd/extras/gemini-auto/gswarm`: `init --repo <dir>` -> `run --run <id> --plan <plan.json>` (`difficulty`: `simple`=Hydrogen, `standard`=Neon, `hard`=Carbon) -> `steer [--difficulty hard] [--interrupt]` to adjust intent or repair failing units until all-green -> `integrate --run <id> --verify-cmd '...'` (resolve any merge conflicts in the reported integration worktree and run `finalize`); NEVER run `git push` unless requested.
- **Artifacts & safety:** Use `devctl pull` / `devctl push` only when transferring real files; edit remote code directly on the host rather than staging local copies to upload, and never echo `.env` files or raw `Bearer` tokens in CLI args/stdout.
- **Bootstrap:** Run `devctl status` to verify host OS/endpoint; if unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
