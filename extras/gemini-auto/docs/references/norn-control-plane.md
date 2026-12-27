# Norn Control Plane & Scheduling Reference (`gtask`)

**Norn** is the autonomous multi-account agent control plane operated via `./gtask` (`~/.local/bin/gtask`). Query `./gtask --help`, `./gtask <subcmd> --help`, or `./gtask capabilities --json` for the live flag schema.

## 1. Scheduled Missions (`NORN-01`, `task/schedule.py`)

`gtask mission` manages the backlog (`~/.local/share/gemini-auto/missions.json`) with deferred and recurring execution:

- **Actions:** `status | ls | list | add | done | compact | pause | resume | tick`
- **Deferred start (`--run-at`):** ISO-8601 timestamp (e.g., `2026-12-28T09:00:00+08:00`); the DAG kernel holds the mission in time-deferred state until due.
- **Recurrence (`--recur`):**
  - `daily@HH:MM` (e.g., `daily@08:30`)
  - `weekly@MON,FRI@HH:MM` (comma-separated 3-letter weekdays)
  - `every:Nh` / `every:Nd` (interval in hours or days)
- **Lifecycle controls:** `gtask mission pause <ID>` / `gtask mission resume <ID>` suspend or re-arm a mission without deleting it; `gtask mission tick` forces one scheduling/dispatch evaluation pass.
- **Scoping & dependencies:** `--lock-scope`, `--depends-on`, `--objective-file`, `--severity`, `--worktree`, `--read-only`, `--force`.

## 2. Core Control-Plane Entrypoints

- **Fleet & mission views:** `gtask snapshot --json` (full fleet/tab/task/mission snapshot), `gtask board` (mission board), `gtask digest` (compact status digest).
- **Dispatch & patrol:** `gtask dispatch {status|once|run}` (event-driven `inotify` DAG dispatcher), `gtask patrol [--idle 10m] [--supervise] [--portfolio] [--projects-root DIR] [--dry-run-portfolio]`.
- **Quota, audit & skills:** `gtask quota [--refresh]`, `gtask meta-audit [--force] [--json]`, `gtask sync-skills {status|pack|push}`.

## 3. Host Runtime State vs. Repository Docs

All mutable Norn runtime files live out-of-tree under `~/.local/share/gemini-auto/` (never dirtying Git):

- `snapshot.json`, `patrol_status.json`, `patrol_log.jsonl`, `dispatcher_state.json`
- `missions.json` & `missions_archive.jsonl` (SSOT for missions, including `run_at`/`recur`)
- `tasks.json`, `quota_state.json`, `memory/playbooks.json`, `spool/{inbox,outbox}/`
- `reports/mission-reports.md` (appended automatically by `gtask mission done`)
- `audits/meta-system-audit.md` & `meta_audit_state.json` (runtime audit ledger — distinct from the historical repo file `docs/meta-system-audit.md`)

See `skill/norn/references/control-plane.md` and `skill/norn/references/topology-and-safety.md` for live systemd unit bindings and multi-agent topology guardrails.

## 4. Active 60h (12x5h) Dual-Track Evolution Plan

- **Architecture & governance spec:** `docs/specs/norn-60h-dual-track-evolution.md` (Asymmetric Dual-Track: Track A 90% in-band pipeline + Track B `<= 150`L frozen out-of-band watchdog & `lkg/norn-main` rollback; `SOAK` epochs prohibit runtime control-plane edits).
- **12-epoch schedule & gated tickets (`01`–`05`):** `docs/exec-plans/norn-dual-track-evolution/README.md` (`tickets/01..05-*.md` stay out of `missions.json` until preceding `SOAK` gate records `GO`).
- **Out-of-tree epoch ledger & evaluator:** `~/.local/share/gemini-auto/evolution/{epoch_ledger.json,soak_checkpoints.jsonl,evaluate_epoch.py,norn-5h-evolution-plan.html}` (`python3 ~/.local/share/gemini-auto/evolution/evaluate_epoch.py --json`).
