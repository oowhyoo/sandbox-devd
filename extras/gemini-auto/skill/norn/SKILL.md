---
name: norn
description: Operate Norn — the user's autonomous multi-account agent control plane (gtask CLI, mission DAG, L2/L3 self-optimization, and multi-sandbox sessions; triggers on Norn, @norn, or @gtask). Use when dispatching autonomous missions, spawning or waiting on cross-account sessions, inspecting fleet snapshots, or syncing skills.
allowed-tools: execute_bash
---
# Norn

**Norn** is the user's autonomous multi-account agent control plane, operated via `~/.local/bin/devctl -- gtask` (CLI command names remain `gtask` / `devctl` / `gswarm`). All `gtask` subcommands support `--json` and `--help` (run `gtask capabilities --json` for the live manifest).

## Core Workflow

- **Fleet state (prefer static read first):** `~/.local/bin/devctl read_file /home/ffmx_debian/.local/share/gemini-auto/snapshot.json` (fallback: `patrol_status.json`, `gtask snapshot --json`, `gtask board`, `gtask digest`, `gtask accounts --json`, `gtask ls --json`, or File-Spool if policy-denied).
- **Autonomous missions (design -> build -> L2 Critic verify; NORN-01 scheduling):**
  `gtask mission ls|status` | `mission add --id <ID> --priority <N> --repo <DIR> --model <helium|neon|carbon> --title "..." --objective "..." --done-criteria "..." [--run-at <ISO-8601>] [--recur <daily@HH:MM|weekly@DAYS@HH:MM|every:Nm|Nh|Nd>]` | `mission done <ID> --notes "..." [--verified]` | `mission pause|resume|tick|compact`
- **Ad-hoc sessions (`MAX_WORKER_LEASES = 5` per sandbox):**
  - Spawn / attach: `gtask new --auto -m <helium|neon|carbon> -t "<title>" [--reuse] [--prompt-file F | --stdin] [-f attach] "<prompt>"` or `gtask attach -a <acct> <canonical_url_or_id>`
  - Track / inspect: `gtask wait <ids...> --timeout 10m [--any|--partial]`, `gtask read <id> [--full]`, `gtask export <id>`
  - Steer / release: `gtask send <id> [-m model] [--interrupt] "<msg>"`, `gtask stop <id>`, `gtask rm <id>`, `gtask prune`
- **Control plane & skill sync:** `gtask dispatch status|once`, `gtask patrol --supervise`, `gtask quota --refresh`, `gtask meta-audit [--force] [--json]` (status: `devctl read_file /home/ffmx_debian/.local/share/gemini-auto/meta_audit_state.json`), `gtask sync-skills status|pack|push`.

## Guardrails

- **Atomic calls only:** Invoke `~/.local/bin/devctl -- gtask ...` without globs (`*`, `?`), `&&` chains, or raw 16-hex `ghistory` IDs (use `gtask export <task_id>`). On `POLICY_DECISION_DENY`, write `spool/inbox` via atomic `devctl write_file` and read `spool/outbox` via `devctl read_file` (no `&&`, `--wait`, or `--no-trunc` on `read_file`; see `devctl`'s `facets/spool-fallback.md`).
- **HALTED anomalies:** Never bypass `AUTH_REQUIRED`, `CAPTCHA_HALT`, `CARD_BLOCKED`, or `TAB_CLOSED`; report `halt_reason`, `chat_url`, and `vnc_port` to the user.
- **Worktree code work:** Use `gswarm` (or `gtask mission add`) for multi-module Git repo work requiring worktree isolation and verification gates.

## References (load via `get_skill_resources` only when needed)

- `references/control-plane.md` — Host state file map (`snapshot.json`, `patrol_status.json`, `missions.json`, `tasks.json`, `quota_state.json`, `playbooks.json`, `reports/`, `spool/`, `audits/`), NORN-01 scheduling, and active systemd units.
- `references/topology-and-safety.md` — Multi-agent topology rules, 3-tier memory discipline, and safe reload guardrails.
