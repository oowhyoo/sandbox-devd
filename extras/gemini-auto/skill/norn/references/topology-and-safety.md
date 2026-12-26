# Multi-Agent Topology, Memory & Safety Rules

Load this reference when designing multi-agent workflows, auditing efficiency, or handling sandbox failovers.

## Quantitative Scaling & Topology Rules (PB-11)

1. **Parallelize only across orthogonal boundaries:** Centralized hub-and-spoke multi-agent orchestration yields large gains on truly decomposable work (e.g., independent repos or orthogonal audits).
2. **Keep strict sequential work in one continuous agent:** Never split tightly coupled sequential reasoning, architecture design, or deep debugging into peer-to-peer multi-agent debates (context fragmentation degrades sequential performance by 39–70%).
3. **Centralized validation bottleneck:** Never run unvalidated independent workers (up to 17.2x error amplification). Enforce orchestrator verification or a single-pass fresh-context Critic (`helium`, read-only) at key gates (RFC sign-off, pre-merge).
4. **Minimize tool-density tax:** Prefer one-shot snapshot/atomic commands (`gtask snapshot --json`) over multi-hop discovery chains.

## Three-Tier Memory Discipline

- Operational playbooks live in `~/.local/share/gemini-auto/memory/playbooks.json`.
- Record only execution-grounded lessons (root cause + concrete rule + source anchor).
- Periodically prune or archive playbooks with low `helped/hits` ratio so recall stays sharp.

## Non-Negotiable Safety & Sandbox Guardrails

- **Never bypass safety halts:** On `CAPTCHA_HALT`, `AUTH_REQUIRED`, or `card_skipped (button_disabled)`, mark cooldown, fail over to another healthy sandbox, and surface `halt_reason`, `chat_url`, and `vnc_port` for human recovery.
- **Alternate-sandbox-only reload:** Check `gtask ls` before restarting any container; never restart the sandbox hosting your own active session or any sandbox with `active_leases > 0`.
- **Two-tier harness & WIP guard:** Never use `--no-verify` or edit guarded harness files; work in isolated git worktrees whenever a target repo has pre-existing user WIP.
