# 04: Two-Phase Guarded Cloud Deletion (`ghistory delete`)

**What to build:** Deliver end-to-end two-phase guarded cloud deletion: `POST /v1/history/delete` in `app/bridge.py`, extension-side **Active Session Guard** (`HUB`, active `PASSIVE` tabs, active `WORKER` leases, pinned protection) and low-priority `bg_ui.js` queued sidebar row delete-menu + confirmation dialog actuation in `extension/bg_history.js` + `extension/content_history.js`, and host `./ghistory delete (--plan plan.json | --ids ...) [--execute] [--include-pinned] [--delay-range ...] [--json]` enforcing `dry-run` default, mandatory pre-delete **Trash Backup**, rate limiting, circuit breaker, and `delete-report.json`.

**Blocked by:** 02: Incremental Dual-Format Export Vertical Slice, 03: Offline Local Filter & Deletion Plan Generator

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `./ghistory delete --plan plan.json` without `--execute` performs a `dry-run` check against **Active Session Guard**, outputs planned actions, and sends zero `POST /v1/history/delete` RPCs.
- [ ] Both host pre-check and extension-side `/v1/history/delete` refuse to delete any `chat_id` open in **Pinned `/app` Hub**, a **Passive Guard Tab**, an active **Worker Lease**, or marked `pinned` without `--include-pinned` (`409 ERR_PROTECTED_CHAT`), recording it under `skipped_guard`.
- [ ] Under `--execute`, every unprotected target must complete a verified `trash_backup/<timestamp>/<chat_id>.{json,md}` write (reusing or freshly exporting the transcript) before calling `/v1/history/delete`; any backup failure skips cloud deletion for that `chat_id` and records `skipped_backup_failed`.
- [ ] Extension delete actuation queues foreground UI clicks through `bg_ui.js` low-priority lane (`P1`) so `P0` confirmation-card approvals always preempt history deletion.
- [ ] Writes `delete-report.json`, marks deleted entries in `index.json`, and aborts remaining targets on `auth_required`, `captcha_challenge`, or `3` consecutive failures.
- [ ] Host contract tests verify `dry-run`, all four **Active Session Guard** blocks, `--include-pinned`, **Trash Backup** failure abort, and circuit-breaker reporting.
