# 02: Sidebar Signal, Tab Pool, Auth & Runtime Diagnostics

**What to build:** End-to-end extension observability for why a **Chat Record** was never opened, synced, or watched: enrich **Sidebar Signal** reports with 1-based `rank` and raw `icons`, emit change-driven `sidebar_signal_changed` and once-per-session `sidebar_unknown_icon` traces, attach **Incident Snapshot** context to `pool_open_blocked` (`pool_full_no_victim`), `reload_budget_exhausted`, and `auth_required_detected`, and capture `soft_sync_failed`, `ext_inject_failed`, and uncaught `ext_runtime_error` traces in server mode.

**Blocked by:** 01: Diagnostic Store, Bridge WS Ingestion, and Unified `gauto` CLI

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extension/content_main.js` `collectSidebarLinks()` includes 1-based `rank` and deduplicated raw `icons` list per sidebar entry, and forwards uncaught server-mode errors via `GAUTO_DIAG`.
- [ ] `extension/bg_pool.js` diffs **Sidebar Signal** state per `chat_id` and emits `sidebar_signal_changed` (`info`) strictly on icon/priority change (0 traces while unchanged) and `sidebar_unknown_icon` (`warn`) once per `(chat_id, icon)` per session for icons outside the known allowlist.
- [ ] `extension/bg_pool.js` emits rate-limited `pool_open_blocked` (30s cooldown per `chat_id + reason`, with **Incident Snapshot** on `pool_full_no_victim`), `soft_sync_failed` (non-benign failure reasons), `reload_budget_exhausted` (with **Incident Snapshot**), and `auth_required_detected` (with exact `url_accounts_google` or `dom_signin_link` reason + **Incident Snapshot**).
- [ ] `extension/background.js` routes `emitDiag` to `DIAG` WS frames only in `serverRole`, emits `ext_inject_failed` on injection failure and rate-limited `ext_runtime_error` on SW `error`/`unhandledrejection`, and emits zero `DIAG` frames in desktop mode (`serverRole === false`).
- [ ] `./ops/verify-harness.sh` passes (all JS files `<= 800` lines, `node --check` clean, zero banned regexes).
