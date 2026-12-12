---
name: devctl
description: Connect to and manage a remote Linux or Windows host and LAN nodes via devctl.
---
<!-- skill-rev: v0.3.0 -->
# devctl

Manage the remote host (Linux or Windows) and LAN nodes via `devctl` on `PATH`:

- **2-Step Progressive Context:** Read `devctl cat AGENTS.md` on first host touch. When a task targets a secondary LAN node, device, or browser, co-read the host's node card (`docs/nodes.md`, `docs/nodes/<target>.md`, or bundled `references/<target>.md`) in the **same** initial command.
- **Batch Recon & Consolidated Writes:** Combine multi-step read-only probes into a single `devctl [-C dir] << 'EOF' ... EOF` heredoc (or `devctl [-C dir] -- <prog> [args...]`); never use legacy `devctl exec` or wrap `devctl` inside local Python `subprocess` loops. Probe target OS/shell quirks read-only first, then apply mutations in one consolidated script.
- **Bounded Long Tasks:** Use `devctl -w [-C dir] 'cmd'` for foreground builds/tests, or `devctl job start` followed by `devctl job wait <id> --timeout 60 --tail 50` (exits `124` cleanly while the job continues); never run `sleep && devctl job logs` polling loops.
- **Policy & Privilege Circuit-Breaker:** Never read or echo `.env` files, private keys, or raw auth tokens, and avoid bare `rm -rf` strings. On `POLICY_DECISION_DENY` or non-whitelisted `sudo` failure, stop retrying immediately and pivot to local sandbox processing or emit one copy-pasteable user command.
- **Parallel Git Swarm:** When acting as the main Hub session (outside `.swarm/` worktrees) on `>= 2` independent Git slices, load `gswarm` to coordinate isolated worktree workers instead of built-in subagents.
- **Artifacts & Bootstrap:** Use `devctl pull` / `devctl push` (`--include-all` when needed) only for real file transfers; edit remote code directly on the host. Check connectivity with `devctl status`; if unconfigured after a container reset, ask for `devctl-bundle.tar.gz` and run `python3 devctl-bundle/install.py`.
