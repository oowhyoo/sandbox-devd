# Norn Autonomous Control Plane & Runtime Map

Load this reference when operating or inspecting the autonomous DAG dispatcher, NORN-01 scheduled missions, Meta-Triage Sentinel, or host runtime state.

## Host Runtime State Map (`/home/ffmx_debian/.local/share/gemini-auto/`)

- `snapshot.json` — Atomic pre-computed fleet snapshot (accounts, quota, active leases, missions) written by `gtask snapshot` / `patrol` / `dispatch` for zero-subprocess reads.
- `patrol_status.json` & `patrol_log.jsonl` — Latest consolidated patrol telemetry snapshot and rolling patrol log.
- `missions.json` & `missions_archive.jsonl` — Single source of truth for the autonomous mission backlog (`priority`, `repo`, `model`, `status`, `objective`, `done_criteria`, plus NORN-01 `run_at` ISO-8601 tz/`Z` time-gate and `recur` `daily@HH:MM` / `weekly@DAYS@HH:MM` / `every:Nm|Nh|Nd`) and compacted `DONE` archive. Always mutate via `gtask mission` or atomic write (`tmp` + `os.replace`).
- `tasks.json` — `flock`-protected active and historical Task Session lease registry.
- `dispatcher_state.json` — Event-driven DAG dispatcher cycle telemetry, pacing state (`ADR-010`), blocker fingerprints, and deferred mission records.
- `meta_audit_state.json` & `audits/` — Meta-Triage Sentinel run history, 2h efficiency telemetry, and out-of-tree audit logs (`meta-system-audit.md`, escalated RFCs).
- `quota_state.json` — Rolling 5h turn counters, live Chrome 5h/weekly usage cache, mission ROI, and active cooldowns.
- `memory/playbooks.json` — Empirical reusable playbooks (`PB-*`) injected via Top-3 recall (`hits`/`helped` tracked).
- `reports/mission-reports.md` — Out-of-tree mission report ledger appended automatically by `gtask mission done` (never dirty Git-tracked docs with mission reports).
- `spool/` — Host File-Spool queue (`inbox/`, `running/`, and `outbox/`) watched by `gtask-spool.path` for `POLICY_DECISION_DENY` fallback.
- `accounts/<sandbox>/state/status.json` — Live browser bridge state, `auth_state`, `ext_version`, `usage`, and open `tabs[]` (`HUB`/`PASSIVE`/`LEASED`/`WARM`).

## Host Systemd Units (`~/.config/systemd/user/`)

- **Active loaded units:**
  - `gtask-patrol.timer` (2 min) -> `gtask-patrol.service` (`gtask patrol --idle 90m --supervise`) — Standby recovery, dead-lease reaper, quota/memory hygiene, idle parity reload, stateless exception wake, and mission dispatch via `run_mission_tick`.
  - `gtask-spool.path` -> `gtask-spool.service` — Watches `spool/inbox/` and executes queued host commands into `spool/outbox/`.
- **Optional on-disk unit (unloaded unless enabled):**
  - `gtask-dispatcher.service` (`Type=simple`, template: `ops/systemd/gtask-dispatcher.service`) — Long-running `inotify` DAG kernel dispatcher (`gtask dispatch run --fallback-sec 30`) for `<5s` reactive dispatch and concurrent cross-account `helium` L2 Critic verification.
- **Retired units:** `gtask-dispatcher.timer` and `gtask-meta-observer.timer` are superseded by `gtask-patrol.timer`, L2 Critic fan-out, and batch/reactive L3 audits.
