# Norn Autonomous Control Plane & Runtime Map

Load this reference when operating or inspecting the autonomous DAG dispatcher, Mission queue (`NORN-01` scheduling), Meta-Triage Sentinel, or host runtime state.

## Host Runtime State Map (`/home/ffmx_debian/.local/share/gemini-auto/`)

- `snapshot.json` — Atomic pre-computed fleet snapshot (accounts, quota, active leases, missions) written by `gtask snapshot` / `patrol` / `dispatch` for zero-subprocess reads.
- `patrol_status.json` & `patrol_log.jsonl` — Latest consolidated patrol telemetry snapshot and rolling patrol log.
- `missions.json` & `missions_archive.jsonl` — Single source of truth for the autonomous mission backlog (`priority`, `repo`, `model`, `status`, `objective`, `done_criteria`, plus `NORN-01` `run_at` and `recur` schedule fields) and compacted `DONE` archive. Always mutate via `gtask mission` or atomic write (`tmp` + `os.replace`).
- `tasks.json` — `flock`-protected active and historical Task Session lease registry.
- `dispatcher_state.json` — Event-driven DAG dispatcher cycle telemetry, pacing state (`ADR-010`), blocker fingerprints, and deferred mission records.
- `meta_audit_state.json` & `audits/` — Meta-Triage Sentinel run history, 2h efficiency telemetry, and live host audit logs (`~/.local/share/gemini-auto/audits/meta-system-audit.md`, distinct from the historical repo copy under `docs/`).
- `quota_state.json` — Rolling 5h turn counters, live Chrome 5h/weekly usage cache, mission ROI, and active cooldowns.
- `memory/playbooks.json` — Empirical reusable playbooks (`PB-*`) injected via Top-3 recall (`hits`/`helped` tracked).
- `reports/mission-reports.md` — Out-of-tree mission completion ledger updated automatically by `gtask mission done`.
- `spool/` — Host File-Spool queue (`inbox/` and `outbox/`) watched by `gtask-spool.path` for `POLICY_DECISION_DENY` fallback.
- `accounts/<sandbox>/state/status.json` — Live browser bridge state, `auth_state`, `ext_version`, `usage`, and open `tabs[]` (`HUB`/`PASSIVE`/`LEASED`/`WARM`).

## Host Systemd Units (`~/.config/systemd/user/`)

- `gtask-dispatcher.service` (long-running `Type=simple`, template: `ops/systemd/gtask-dispatcher.service`) — Event-driven 0-token DAG kernel dispatcher (`gtask dispatch run --fallback-sec 30`) reacting in `<5s` via Linux `inotify` to lease/mission/spool transitions, dispatching workers and concurrent cross-account read-only `helium` L2 Critics for isolated `VERIFY_PENDING` worktrees.
- `gtask-patrol.timer` (2 min) -> `gtask-patrol.service` (`gtask patrol --idle 90m --supervise`) — Standby recovery, dead-lease reaper, quota/memory hygiene, idle parity reload, and stateless exception wake.
- `gtask-spool.path` -> `gtask-spool.service` — Watches `spool/inbox/` and executes queued host commands into `spool/outbox/`.
