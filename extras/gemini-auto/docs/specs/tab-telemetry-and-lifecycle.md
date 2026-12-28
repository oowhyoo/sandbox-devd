# Spec: Tab Telemetry, Memory Attribution & Unified Tab Lifecycle (`NORN-TAB-TELEMETRY-01`)

## 1. Problem & Goal
Before tightening Chrome tab cleanup rules (e.g., `about:blank`, `chrome://newtab`, `PASSIVE_IDLE_CLOSE_MS`, `HISTORY` worker auto-close), we need quantitative, low-overhead telemetry across all `gemini-auto` accounts to measure:
1. Exact per-role tab counts (including unmanaged `about:blank` / `chrome://newtab` tabs currently invisible to `isWatchableUrl`);
2. Real container and Chromium renderer memory attribution (`Pss` / `Pss_Anon` + cgroup v2 `memory.current` / `anon`, avoiding 3–4x `VmRSS` double-counting);
3. Full single-tab lifecycle (`tab_id`, `role`, `origin`, `url_kind`, `age_s`, `idle_s`, `had_chat`, `close_reason`) across all creation/closure paths including external/manual closures.

## 2. Architecture & File Budget Constraints (CRITICAL)
`ops/verify-harness.sh` enforces a strict **800-line file cap** and **AST complexity <= 15** across Python and JS files:
- `app/bridge.py` (794 lines), `extension/background.js` (798 lines), and `extension/bg_pool.js` (786 lines) are near the cap.
- **MUST create dedicated modules** instead of bloating existing files:
  1. `extras/gemini-auto/extension/bg_tab_telemetry.js` (loaded via `importScripts('bg_tab_telemetry.js')` in `background.js`):
     - Tracks per-`tab_id` lifecycle metadata (`createdAt`, `lastActiveAt`, `role`, `origin`, `urlKind`, `hadChat`, `chatId`, `closedEmitted`) in memory (cleaned up on `onRemoved`).
     - Exposes helpers for `bg_pool.js`, `bg_warm.js`, `bg_lease.js`, `bg_history.js`, `bg_usage.js` to record tab creation/role transitions/closures with unified fields.
     - Attaches `chrome.tabs.onRemoved` listener to emit fallback `tab_closed` (`close_reason: "external_closed"`) when a tab is closed outside extension helpers (e.g., manual close or Chrome crash/close).
     - Builds full-window tab telemetry snapshots using `chrome.tabs.query({})` (ALL tabs, including `about:blank`, `chrome://newtab`, auth, other) and emits `TAB_TELEMETRY` WS frame on periodic request or on `tabs.total` / `empty_count` delta (10s throttle cooldown).
  2. `extras/gemini-auto/app/tab_telemetry.py` (stdlib-only):
     - Collects container memory metrics directly from `/sys/fs/cgroup/memory.current`, `/sys/fs/cgroup/memory.stat` (`anon`), and `/proc/<pid>/{cmdline,smaps_rollup,status}` for Chromium process tree (`browser`, `renderer`, `gpu`, `other`).
     - Persists records to `<state_dir>/tab_telemetry.jsonl` with atomic append, 7-day retention (`604800s`), and `4 MB -> 2 MB` atomic compaction via `os.replace` (isolated from `events.jsonl` and `diagnostics.jsonl` per ADR-005).
     - Implements `tab-report` quantitative aggregator (`build_tab_report(...)` + human & `--json` formatters).
  3. Minimal glue in `app/bridge.py` (keep `<= 800` lines), `extension/background.js` (keep `<= 800` lines), `extension/bg_pool.js` (keep `<= 800` lines), and `gauto` (`tab-report` subcommand).
  4. Copy this spec to `extras/gemini-auto/docs/specs/tab-telemetry-and-lifecycle.md` and bump `extension/manifest.json` patch version.

## 3. Unified Tab Lifecycle Events (`events.jsonl`)
Preserve backward compatibility with all existing event names and `./gauto stats` counters. Enrich existing events and add missing creation/closure events with common fields:

### 3.1 Common Fields
- `tab_id` (int): Chrome tab ID.
- `role` (str): one of `LEASED`, `WARM`, `PASSIVE`, `HISTORY`, `USAGE`, `ORPHAN`, `BLANK`, `AUTH`, `EXTERNAL`.
- `origin` (str): one of `pool_open`, `fallback_hub`, `warm_pool`, `lease_create`, `lease_attach`, `history_export`, `usage_probe`, `captcha_recover`, `external`.
- `url_kind` (str): `chat` (`/app/<id>`), `hub` (bare `/app`), `blank` (`about:blank` or `chrome://newtab*`), `auth` (Google login/accounts), `other`.

### 3.2 Lifecycle Coverage
- **Creation**: Ensure `tab_opened`, `fallback_tab_opened`, `warm_tab_created`, and newly emitted `lease_tab_created`, `history_tab_created`, `usage_tab_created` all include `tab_id`, `role`, `origin`, `url_kind`.
- **Closure**: Ensure `orphan_hub_tab_closed`, `non_task_tab_closed`, `idle_passive_tab_closed`, `stale_auth_tab_closed`, `duplicate_tab_closed`, `warm_tab_recycled`, `lease_released`, `lease_reclaimed`, `usage_tab_closed`, and `chrome.tabs.onRemoved` fallback `external_tab_closed` all include:
  - `tab_id` (int)
  - `role` (str)
  - `age_s` (int, total seconds since tab creation/first-seen)
  - `idle_s` (int, seconds since last active/generating/approved signal)
  - `had_chat` (bool, whether the tab ever hosted a concrete `/app/<chat_id>`)
  - `close_reason` (str, e.g., `orphan_hub`, `non_task`, `idle_passive`, `stale_auth`, `duplicate`, `warm_recycled`, `lease_released`, `lease_reclaimed`, `usage_done`, `external_closed`).
- Deduplicate so `chrome.tabs.onRemoved` does NOT double-emit when an extension helper already emitted a closure event for that `tab_id`.

## 4. `tab_telemetry.jsonl` JSON Schema & Cadence

### 4.1 Record Schema (`v: 1`)
```json
{
  "ts": "2026-12-29T00:55:00+0800",
  "epoch": 1798476900.12,
  "v": 1,
  "sample_reason": "periodic",
  "ext_version": "4.0.32",
  "mode": "guard",
  "passive_guard": true,
  "tabs": {
    "total": 6,
    "managed": 5,
    "unmanaged": 1,
    "by_role": {
      "leased": 1,
      "warm": 1,
      "passive": 2,
      "history": 1,
      "usage": 0,
      "orphan_hub": 0,
      "blank": 1,
      "auth": 0,
      "other": 0
    },
    "empty_count": 2,
    "idle_over_60s": 2,
    "idle_over_180s": 1,
    "max_idle_s": 214,
    "discarded": 0,
    "unmanaged_hosts": {"about:blank": 1}
  },
  "mem": {
    "cgroup_current_mb": 642.5,
    "cgroup_anon_mb": 418.2,
    "chrome_pss_mb": 588.4,
    "chrome_rss_mb": 1412.0,
    "renderer_count": 6,
    "renderer_pss_mb": 264.8,
    "renderer_anon_mb": 218.5,
    "browser_pss_mb": 182.1,
    "gpu_pss_mb": 112.4,
    "other_pss_mb": 29.1,
    "source": "smaps_rollup"
  }
}
```

### 4.2 Field Definitions
- `tabs.empty_count`: count of tabs across the entire browser whose current URL is NOT a concrete `/app/<chat_id>` (i.e., bare `/app`, `about:blank`, `chrome://newtab`, `other`) AND are NOT `LEASED` or actively generating.
- `tabs.unmanaged_hosts`: map of sanitized protocol/host (e.g., `about:blank`, `chrome://newtab`, `accounts.google.com`) to count; NEVER store full URLs, paths, or query parameters.
- `tabs.discarded`: count of tabs where `tab.discarded === true`.
- `sample_reason`: `"periodic"` (60s timer), `"tab_delta"` (on `tabs.total` or `tabs.empty_count` change, 10s cooldown), or `"periodic_no_ext"` (60s bridge timer when extension WS is disconnected, `tabs: null`, `mem` still populated).

### 4.3 Memory Collection Methodology (`app/tab_telemetry.py`)
- **Container total**:
  - `cgroup_current_mb`: `/sys/fs/cgroup/memory.current` in MiB (rounded to 1 decimal).
  - `cgroup_anon_mb`: `anon` line from `/sys/fs/cgroup/memory.stat` in MiB.
- **Chromium process tree**:
  - Scan `/proc/<pid>/cmdline`; match Chromium/Chrome processes (`chrome`, `chromium`, `chromium-browser` in argv[0] basename).
  - Classify by `--type=`:
    - no `--type=` -> `browser`
    - `--type=renderer` -> `renderer`
    - `--type=gpu-process` -> `gpu`
    - any other `--type=` (`utility`, `zygote`, `broker`, etc.) -> `other`
  - For each matched PID, read `/proc/<pid>/smaps_rollup` and parse `Pss:`, `Pss_Anon:`, and `Rss:` (in kB -> MiB).
  - If `smaps_rollup` is unreadable/missing for a process, fall back to `/proc/<pid>/status` (`VmRSS:`) and set `source: "status_rss_fallback"` (otherwise `"smaps_rollup"`). Gracefully ignore `FileNotFoundError`/`ProcessLookupError`/`PermissionError` for short-lived PIDs.

## 5. Quantitative Analysis CLI (`./gauto tab-report`)
Add `./gauto tab-report [--account NAME|all] [--since DURATION] [--json]` (default `--since 24h`, single current account unless `--account all`):
1. **Capacity & Empty Ratio**: `samples`, `avg / p95 / max` of `tabs.total` and `tabs.empty_count`, plus time-weighted `empty_tab_ratio` (`empty_tab_minutes / total_tab_minutes`).
2. **Memory Attribution**: `avg / max` of `cgroup_current_mb`, `cgroup_anon_mb`, `chrome_pss_mb`, `renderer_pss_mb`, plus OLS linear regression slope estimate of `mb_per_tab` (using `renderer_pss_mb` vs `tabs.total` when `>= 10` distinct-tab-count samples exist, else `null`).
3. **Role Tab-Minutes**: breakdown of estimated tab-minutes by `by_role` keys (`leased`, `warm`, `passive`, `history`, `usage`, `orphan_hub`, `blank`, `auth`, `other`).
4. **Closure & Churn Metrics** (from `events.jsonl` in same `--since` window):
   - Counts by `close_reason`
   - `warm_hit_rate`: `warm_tab_claimed / (warm_tab_claimed + warm_tab_recycled)`
   - `reopen_churn_60s`: count/rate of chat URLs reopened within 60s of being closed by passive/idle cleanup.
5. **Long-Lived Empty Tabs**: closed or observed tabs with `age_s >= 600` and `had_chat == false`, grouped by `(role, origin)`.

## 6. Acceptance Criteria & Verification
1. `extras/gemini-auto/ops/verify-harness.sh` passes 100% (all existing + new unit tests, JS syntax checks, `harnesscheck` 800-line & complexity <= 15 gates).
2. Unit tests cover:
   - `/proc` + `smaps_rollup` + `status` fallback + cgroup parsing (with synthetic fixture directories);
   - `tab_telemetry.jsonl` atomic append, 7-day pruning, and `4 MB -> 2 MB` compaction;
   - `tab-report` aggregation, `empty_tab_ratio`, `mb_per_tab` regression, `warm_hit_rate`, and `reopen_churn_60s`;
   - `bridge.py` handling `TAB_TELEMETRY` frames and `periodic_no_ext` fallback without touching `events.jsonl` or `diagnostics.jsonl`;
   - Extension JS module unit/syntax checks for `bg_tab_telemetry.js` lifecycle tracking & `onRemoved` deduplication.
3. No secrets, no full unmanaged URLs logged, and zero regressions to `./gauto stats` or `./gauto logs`.
