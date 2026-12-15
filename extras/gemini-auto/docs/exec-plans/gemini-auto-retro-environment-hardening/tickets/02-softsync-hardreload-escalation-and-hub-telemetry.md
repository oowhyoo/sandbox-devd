# 02: Soft-sync -> Hard-reload -> `STALE_FLAG` escalation ladder and Hub freshness telemetry

**What to build:** Upgrade `extension/bg_pool.js` flag recovery so persistent `priority >= 2` flags with `anyPendingCard === false` escalate from SPA soft-sync (attempt 1) to a full `chrome.tabs.reload` (attempt 2, 15s later via `FLAG_ESCALATE_MS`) before entering `STALE_FLAG` + emitting `stale_flag_orphaned_card` (attempt 3, 15s after reload), and surface `last_delta_s` and `hub_refresh_s` in `status.json` and `./gauto status`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] On persistent `sidebarPrio >= 2` without pending cards, attempt 1 sends `GAA_SOFT_SYNC_IF_NEEDED`, attempt 2 calls `chrome.tabs.reload` (`sidebar_flag_hard_reloaded`) while preserving `softSyncCount` across same-URL `markNavigating`, and attempt 3 transitions to `STALE_FLAG` and emits `stale_flag_orphaned_card`.
- [ ] `pool.buildSummary()` and `./gauto status` expose `last_delta_s` (`delta=Xs`) and `hub_refresh_s` (`refresh=Xs`) on the Hub tab line.
