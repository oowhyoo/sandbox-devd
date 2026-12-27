---
name: norn
description: Operate Norn — the user's autonomous multi-account agent control plane (gtask CLI, mission DAG, L2/L3 self-optimization, and multi-sandbox sessions; triggers on Norn, @norn, or @gtask). Use when dispatching autonomous missions, spawning or waiting on cross-account sessions, inspecting fleet snapshots, or syncing skills.
allowed-tools: execute_bash
---
# Norn

**Norn** is the user's autonomous multi-account agent control plane, operated via `~/.local/bin/devctl -- gtask` (CLI command names remain `gtask` / `devctl` / `gswarm`). All `gtask` subcommands support `--json` and `--help`.

## Core Workflow

- **Fleet state (prefer static read first):** `~/.local/bin/devctl read_file /home/ffmx_debian/.local/share/gemini-auto/snapshot.json` (fallback: `patrol_status.json`, `gtask snapshot --json`, `gtask board`, `gtask digest`, `gtask accounts --json`, `gtask ls --json`, or File-Spool if policy-denied).
- **Autonomous & scheduled missions (`NORN-01`, end-to-end design -> build -> L2 Critic verify):**
  `gtask mission ls` | `mission add --id <ID> --priority <N> --repo <DIR> --model <helium|neon|carbon> [--run-at <ISO>] [--recur <daily@HH:MM|weekly@DAYS@HH:MM|every:Nh>] --title "..." --objective "..." --done-criteria "..."` | `mission pause|resume|tick` | `mission done <ID> --notes "..." [--verified]` | `mission compact`
- **Long-horizon epics (multi-wave `epic/<id>` + Final E2E Gate):** `gtask epic {ls,status <ID>,add --id <ID> --title "..." --repo <DIR> --goal "..." [--spawn|--plan-file F],materialize <ID> --plan-file F,verify <ID>,verdict <ID> --verdict PASS|REJECT|PARK}`
- **Ad-hoc sessions (`MAX_WORKER_LEASES = 5` per sandbox):**
  - Spawn / attach: `gtask new --auto -m <helium|neon|carbon> -t "<title>" [--reuse] [--prompt-file F | --stdin] [-f attach] "<prompt>"` or `gtask attach -a <acct> <canonical_url_or_id>`
  - Track / inspect: `gtask wait <ids...> --timeout 10m [--any|--partial]`, `gtask read <id> [--full]`, `gtask export <id>`
  - Steer / release: `gtask send <id> [-m model] [--interrupt] "<msg>"`, `gtask stop <id>`, `gtask rm <id>`, `gtask prune`
- **Control plane & skill sync:** `gtask dispatch status|once`, `gtask patrol --supervise [--portfolio]`, `gtask quota --refresh`, `gtask meta-audit [--force] [--json]` (state: `devctl read_file /home/ffmx_debian/.local/share/gemini-auto/meta_audit_state.json`), `gtask sync-skills status|pack|push`.

## Guardrails

- **Atomic calls only:** Invoke `~/.local/bin/devctl -- gtask ...` without globs (`*`, `?`), `&&` chains, or raw 16-hex `ghistory` IDs (use `gtask export <task_id>`). On `POLICY_DECISION_DENY`, write `spool/inbox` via atomic `devctl write_file` and read `spool/outbox` via `devctl read_file` (no `&&`, `--wait`, or `--no-trunc` on `read_file`; see `devctl`'s `facets/spool-fallback.md`).
- **HALTED anomalies:** Never bypass `AUTH_REQUIRED`, `CAPTCHA_HALT`, `CARD_BLOCKED`, or `TAB_CLOSED`; report `halt_reason`, `chat_url`, and `vnc_port` to the user.
- **Worktree code work:** Use `gswarm` (or `gtask mission add`) for multi-module Git repo work requiring worktree isolation and verification gates.
- **Spec pointers (>1500 chars):** Place specs longer than 1500 chars under repo `docs/specs/` or `docs/exec-plans/` and pass a concise path pointer in `--objective`.

## References (load via `get_skill_resources` only when needed)

- `references/control-plane.md` — Host state file map (`patrol_status.json`, `missions.json`, `tasks.json`, `quota_state.json`, `playbooks.json`, `spool/`, `audits/`) and active systemd units.
- `references/topology-and-safety.md` — Multi-agent topology rules, 3-tier memory discipline, and safe reload guardrails.
