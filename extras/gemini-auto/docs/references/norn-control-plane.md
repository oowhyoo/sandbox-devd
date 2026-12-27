# Norn Control Plane Reference (`gtask` & `ghistory`)

Use `./gtask capabilities --json` or `./gtask <subcmd> --help` (and `./ghistory --help`) as the authoritative CLI flag reference.

## 1. NORN-01 Scheduled & Recurring Missions (`task/schedule.py`)

`gtask mission add` supports pure deterministic time-gating (`--run-at`) and recurrence (`--recur`):

- `--run-at <ISO-8601>`: Requires an explicit timezone offset or trailing `Z` (e.g., `2026-12-28T09:00:00+08:00` or `2026-12-28T01:00:00Z`). Missions stay deferred while `now < run_at`.
- `--recur <spec>`: Supported formats:
  - `daily@HH:MM` (e.g., `daily@09:00`)
  - `weekly@DAYS@HH:MM` (`MON`..`SUN`, comma-separated, e.g., `weekly@MON,FRI@09:30`)
  - `every:Nm|Nh|Nd` (integer `>= 1`, e.g., `every:30m`, `every:4h`, `every:2d`)
- Lifecycle commands: `gtask mission {status,ls,add,done,compact,pause,resume,tick}`.
- Completion reports: `gtask mission done <ID> --notes "..."` appends automatically to the out-of-tree ledger `~/.local/share/gemini-auto/reports/mission-reports.md` without dirtying Git-tracked files.

## 2. Host Runtime State Map (`~/.local/share/gemini-auto/`)

- `config.json` & `accounts/<name>/`: Account Sandbox registry, per-sandbox `account.json`, Chromium profile, and `state/{status.json,control.json,events.jsonl,supervisor.sock}`.
- `snapshot.json`: Atomic pre-computed fleet snapshot (accounts, quota, active leases, missions) for zero-subprocess reads.
- `patrol_status.json` & `patrol_log.jsonl`: Latest consolidated patrol telemetry and rolling log.
- `missions.json` & `missions_archive.jsonl`: Single source of truth for the autonomous mission backlog and compacted `DONE` archive (always mutate via `gtask mission` or atomic `tmp` + `os.replace`).
- `tasks.json`: `flock`-protected active and historical Task Session lease registry.
- `dispatcher_state.json`: DAG dispatcher cycle telemetry, pacing state (`ADR-010`), blocker fingerprints, and deferred records.
- `quota_state.json`: Rolling 5h turn counters, live Chrome 5h/weekly usage cache, mission ROI, and active cooldowns.
- `meta_audit_state.json` & `audits/`: Meta-Triage Sentinel run history and out-of-tree audit reports.
- `memory/{playbooks.json,episodes.jsonl}`: 3-Tier Agent Memory playbooks (`PB-*`) and episode logs.
- `reports/mission-reports.md`: Out-of-tree mission completion report ledger.
- `spool/{inbox,running,outbox}/`: Host File-Spool queue watched by `gtask-spool.path` for `POLICY_DECISION_DENY` fallback.

## 3. Host Systemd User Units (`~/.config/systemd/user/`)

- **Active loaded units:**
  - `gtask-patrol.timer` (2 min) -> `gtask-patrol.service`: Standby recovery, dead-lease reaper, quota/memory hygiene, idle parity reload, stateless exception wake, and `run_mission_tick` dispatch delegation (`task/patrol.py`).
  - `gtask-spool.path` -> `gtask-spool.service`: Watches `spool/inbox/` and writes results to `spool/outbox/`.
- **Optional on-disk unit (unloaded by default):**
  - `gtask-dispatcher.service` (template: `ops/systemd/gtask-dispatcher.service`): Long-running `Type=simple` `inotify` dispatcher (`gtask dispatch run --fallback-sec 30`). Enable only when sub-5s event-driven dispatch is desired over the 2-min patrol tick.
- **Retired units:** `gtask-dispatcher.timer` and `gtask-meta-observer.timer` are superseded by `gtask-patrol.timer`, L2 Critic fan-out, and reactive/batch L3 audits.
