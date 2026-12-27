# gtask Autonomous Control Plane & Runtime Map

Load this reference when operating or inspecting the autonomous DAG dispatcher, Mission queue, Meta-Triage Sentinel, or host runtime state.

## Host Runtime State Map (`/home/ffmx_debian/.local/share/gemini-auto/`)

- `patrol_status.json` & `patrol_log.jsonl` — Latest consolidated fleet/patrol snapshot (use instead of nonexistent `snapshot.json`) and rolling patrol telemetry log.
- `missions.json` & `missions_archive.jsonl` — Single source of truth for the autonomous mission backlog (`priority`, `repo`, `model`, `status`, `objective`, `done_criteria`) and compacted `DONE` archive. Always mutate via `gtask mission` or atomic write (`tmp` + `os.replace`).
- `tasks.json` — `flock`-protected active and historical Task Session lease registry.
- `dispatcher_state.json` — Event-driven DAG dispatcher cycle telemetry, pacing state (`ADR-010`), blocker fingerprints, and deferred mission records.
- `meta_audit_state.json` & `audits/` — Meta-Triage Sentinel run history, 2h efficiency telemetry, and audit logs (`meta-system-audit.md`, escalated RFCs).
- `quota_state.json` — Rolling 5h turn counters, live Chrome 5h/weekly usage cache, mission ROI, and active cooldowns.
- `memory/playbooks.json` — Empirical reusable playbooks (`PB-*`) injected via Top-3 recall (`hits`/`helped` tracked).
- `spool/` — Host File-Spool queue (`inbox/` and `outbox/`) watched by `gtask-spool.path` for `POLICY_DECISION_DENY` fallback.
- `accounts/<sandbox>/state/status.json` — Live browser bridge state, `auth_state`, `ext_version`, `usage`, and open `tabs[]` (`HUB`/`PASSIVE`/`LEASED`/`WARM`).

## Host Systemd Units (`~/.config/systemd/user/`)

- **Active (`timers.target.wants`):** `gtask-patrol.timer` (2 min) -> `gtask-patrol.service` (`gtask patrol --idle 90m --supervise`) — Consolidated control-plane loop driving standby recovery, dead-lease GC, quota/memory hygiene, 0-token DAG dispatch ticks, stateless exception wake, and reactive L3 meta-audit.
- **Active (`default.target.wants`):** `gtask-spool.path` -> `gtask-spool.service` — Watches `spool/inbox/` and executes queued host commands into `spool/outbox/`.
- **Inactive / retained units:** `gtask-dispatcher.timer` and `gtask-meta-observer.timer` — Unit files remain on disk for manual/standalone use; currently disabled because `gtask-patrol.service --supervise` consolidates them.
