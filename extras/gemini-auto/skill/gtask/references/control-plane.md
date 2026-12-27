# gtask Autonomous Control Plane & Runtime Map

Load this reference when operating or inspecting the autonomous DAG dispatcher, Mission queue, Meta-Triage Sentinel, or host runtime state.

## Host Runtime State Map (`~/.local/share/gemini-auto/`)

- `missions.json` & `missions_archive.jsonl` — Single source of truth for the autonomous mission backlog (`priority`, `repo`, `model`, `status`, `objective`, `done_criteria`) and compacted `DONE` archive. Always mutate via `gtask mission` or atomic write (`tmp` + `os.replace`).
- `dispatcher_state.json` — Event-driven DAG dispatcher cycle telemetry, pacing state (`ADR-010`), and deferred mission records.
- `meta_audit_state.json` — Meta-Triage Sentinel run history and 2h efficiency telemetry.
- `quota_state.json` — Rolling 5h turn counters, live Chrome 5h/weekly usage cache, and active cooldowns.
- `memory/playbooks.json` — Empirical reusable playbooks (`PB-*`) injected via Top-3 recall (`hits`/`helped` tracked).
- `accounts/<sandbox>/state/status.json` — Live browser bridge state, `auth_state`, `ext_version`, `usage`, and open `tabs[]` (`HUB`/`PASSIVE`/`LEASED`/`WARM`).

## Host Systemd Units (`~/.config/systemd/user/`)

- `gtask-dispatcher.service` (long-running `Type=simple`, template: `ops/systemd/gtask-dispatcher.service`) — Event-driven 0-token DAG kernel dispatcher (`gtask dispatch run --fallback-sec 30`) reacting in `<5s` via Linux `inotify` to lease/mission/spool transitions, dispatching workers and concurrent cross-account read-only `helium` L2 Critics for isolated `VERIFY_PENDING` worktrees. Replaces the legacy 2-min `gtask-dispatcher.timer`.
- `gtask-patrol.timer` (2 min) — Guard TTL keepalive, dead-lease reaper, quota/memory hygiene, idle parity reload, and stateless exception wake (`gtask patrol --idle 90m --supervise`).
- Legacy `gtask-dispatcher.timer` and `gtask-meta-observer.timer` are retired (replaced by event-driven `gtask-dispatcher.service`, L2 Critic fan-out, and batch/reactive L3 Trajectory Miner).
