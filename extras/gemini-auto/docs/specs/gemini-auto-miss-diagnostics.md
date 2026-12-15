# Gemini Auto Miss Diagnostics & Unified Logging (`ext-v4`)

## 1. Problem & Release Scope

- **Problem Statement:** Users running `gemini-auto` in Debian container guard mode frequently encounter Gemini Web conversations where confirmation cards are not auto-clicked and must be approved manually. Today, `events.jsonl` (`./gauto logs`) only logs successful outcomes (`auto_approved`, `tab_opened`, `entered_standby`) while `docker logs gemini-auto` is empty, leaving zero visibility into *why* a specific **Chat Record** was missed (e.g., missing or changed **Sidebar Signal** icon, tab pool starvation, skipped card/button state, CDP fallback exhaustion, extension disconnect, or silent `auth_required` standby).
- **Solution & Release Boundary:** Add change-driven, anomaly-focused **Diagnostic Trace** capture across `extension/` and `app/bridge.py`, persisted to an isolated 7-day / 10 MB rolling store (`diagnostics.jsonl`) with **Incident Snapshot** context on high-severity misses, and unify querying under `./gauto logs` (`--chat`, `--errors`, `--since`, `--json`) plus a recent-anomaly summary in `./gauto status`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Modify desktop browser extension popup logging (`popup.js` / `notifier.js`) or add external push/webhook/desktop notifications for misses or standby transitions.
- DO NOT: Record full conversation bodies, user prompts, cookies, auth tokens, or credentials in any log file; preserve the existing local privacy ceiling (title, URL, button label, and `<= 160`-char snippet).
- DO NOT: Poll or log steady-state 1.5s heartbeats (`ADR-002`); all **Diagnostic Trace** writes must be strictly transition- or anomaly-driven with per-key rate limiting.
- DO NOT: Mix **Diagnostic Trace** records into `events.jsonl` or alter `./gauto stats` cumulative approval/refresh counters.
- DO NOT: Change `gswarm` **Worker Lease** scheduling, `ghistory` workflows, or introduce bilingual text-matching regexes (`ADR-001`).

## 3. User Stories

1. As a `gemini-auto` operator who just had to manually click a confirmation card, I want to run `./gauto logs --chat <title-or-id> --since 30m` and see the exact chronological timeline of that **Chat Record** (sidebar icons/rank, tab open/block decision, card skip reason, or click failure), so that I can pinpoint the root cause in seconds.
2. As an operator checking daemon health via `./gauto status`, I want to immediately see the most recent 3 anomalies (such as `auth_required` trigger source, CDP click exhaustion, or pool starvation), so that silent failures stand out without digging through raw files.
3. As an operator troubleshooting Gemini UI regressions or container hiccups, I want unrecognized sidebar `mat-icon` names, `softSync` failures, extension disconnects, script injection failures, and uncaught runtime errors unified under `./gauto logs --errors`, so that I have one single troubleshooting entrypoint.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:**
  - `app/diag_store.py` (new stdlib-only module shared by `app/bridge.py` and `gauto`): owns `diagnostics.jsonl` atomic append, 7-day + 10 MB rolling compaction, merged chronological querying across `events.jsonl` (**Guard Event**) and `diagnostics.jsonl` (**Diagnostic Trace**), `--chat` / `--errors` / `--since` filtering, and 24-hour recent-anomaly extraction.
  - `app/bridge.py`: handles incoming WebSocket `DIAG` frames via `diag_store.append_diag(...)` and emits bridge-side WebSocket lifecycle traces (`bridge_ws_connected`, `bridge_ws_disconnected`). Leaves `events.jsonl` and `log_event(...)` untouched for **Guard Event** records.
  - `extension/content_main.js` & `extension/reflex_core.js`: enrich `collectSidebarLinks()` with 1-based `rank` and raw `icons` list; emit rate-limited `card_skipped` diagnostics when `<remy-confirmation-card-v2>` is present but yields no clickable target; emit `card_click_exhausted` in server mode instead of silent `emitAttention()` no-op; forward uncaught content errors in server mode.
  - `extension/bg_pool.js` & `extension/background.js`: diff **Sidebar Signal** transitions (`sidebar_signal_changed`, `sidebar_unknown_icon`), emit pool/sync/auth/click-failure traces (`pool_open_blocked`, `soft_sync_failed`, `reload_budget_exhausted`, `trusted_click_failed`, `auth_required_detected`, `ext_inject_failed`, `ext_runtime_error`), and attach **Incident Snapshot** payloads to high-severity misses.
  - `gauto`: extends `cmd_logs` with `--chat`, `--errors`, `--since`, `--json` and adds a `Recent Anomalies` block (up to 3 items from the last 24h) to `cmd_status`.

- **Public Interfaces & Schema Contracts:**
  - **WS Frame (`extension -> bridge.py`):**
    ```json
    {
      "type": "DIAG",
      "kind": "card_skipped",
      "severity": "warn",
      "fields": {
        "chat_id": "samplechat000001",
        "url": "https://gemini.google.com/app/samplechat000001",
        "title": "Sample Task Conversation",
        "reason": "button_not_visible",
        "button": "允许",
        "snippet": "..."
      }
    }
    ```
  - **Persisted `diagnostics.jsonl` Record:**
    ```json
    {
      "ts": "2026-12-15T05:45:17+0800",
      "epoch": 1797284717.14,
      "stream": "diag",
      "severity": "error",
      "kind": "auth_required_detected",
      "chat_id": "",
      "url": "https://accounts.google.com/ServiceLogin",
      "title": "Sign in - Google Accounts",
      "reason": "url_accounts_google",
      "snapshot": {
        "hub_sample_age_s": 0,
        "sidebar_hot": [{"chat_id": "...", "title": "...", "rank": 1, "icons": ["flag"], "priority": 2}],
        "tabs": [{"chat_id": "...", "role": "HUB", "state": "AUTH_REQUIRED", "dom_state": "IDLE", "is_generating": false, "any_pending_card": false, "is_task_chat": false, "active_streams": 0}]
      }
    }
    ```
  - **Canonical `Diagnostic Trace` Kinds:**
    - `sidebar_signal_changed` (`info`): **Sidebar Signal** `icons` or `priority` changed for a **Chat Record** (`chat_id`, `url`, `title`, `rank`, `prev_icons`, `icons`, `prev_priority`, `priority`).
    - `sidebar_unknown_icon` (`warn`): sidebar item contains a `mat-icon` outside the known allowlist (`flag`, `progress_activity`, `keep`, `push_pin`, `more_vert`, `chat_bubble_outline`, `edit`, `delete`, `push_pin_off`, `share`, `drive_file_rename_outline`).
    - `pool_open_blocked` (`warn`): hot **Chat Record** could not be opened (`reason`: `pool_full_no_victim` | `stagger_cooldown` | `bounce_cooled`); attaches **Incident Snapshot** when `pool_full_no_victim`.
    - `soft_sync_failed` (`warn`): `GAA_SOFT_SYNC_IF_NEEDED` returned `{ ok: false }` with non-benign reason (`nav_anchors_missing`, `path_mismatch`, `not_chat_route`, `send_message_failed`).
    - `reload_budget_exhausted` (`warn`, with **Incident Snapshot**): tab hit `MAX_RELOADS_PER_HOUR`.
    - `card_skipped` (`warn`): `<remy-confirmation-card-v2>` detected in DOM but skipped (`reason`: `no_primary_button` | `button_not_visible` | `button_disabled` | `already_exhausted` | `cooldown_active` | `guard_disabled`).
    - `trusted_click_failed` (`error`, with **Incident Snapshot**): `performTrustedClick` returned `{ ok: false, reason }` in server mode.
    - `card_click_exhausted` (`error`, with **Incident Snapshot**): confirmation button reached `maxTries` (`data-gaa-exhausted="1"`) in server mode.
    - `auth_required_detected` (`error`, with **Incident Snapshot**): `authState` transitioned to `AUTH_REQUIRED` (`reason`: `url_accounts_google` | `dom_signin_link`).
    - `ext_inject_failed` (`error`): `ensureTabInjected` failed (`tab_id`, `url`, `error`).
    - `ext_runtime_error` (`error`): uncaught Service Worker or server-mode content script error (`source`, `message`).
    - `bridge_ws_disconnected` (`warn`) / `bridge_ws_connected` (`info`): bridge WebSocket transitions (`ws_gen`, `reason`).
  - **CLI Surface (`gauto`):**
    - `./gauto logs [-n 25] [--chat QUERY] [--errors] [--since DURATION] [--json]`
    - `./gauto status [--json]` (adds `Recent Anomalies` section in text output and `recent_anomalies` array in JSON output).

- **Non-Functional Budgets:**
  - **Zero Steady-State Disk Churn:** Idle or unchanged tabs emit 0 **Diagnostic Trace** lines.
  - **Rate Limiting:** Per-key cooldowns (`30s` for `card_skipped` and `pool_open_blocked`; `10s` for `ext_runtime_error`; once-per-session per `(chat_id, icon)` for `sidebar_unknown_icon`).
  - **Bounded Storage:** `diagnostics.jsonl` enforces dual retention: prune entries older than `7 days` (`604800s`) and compact atomically via `os.replace` down to `6 MB` whenever file size exceeds `10 MB`.
  - **Payload & Privacy Bounds:** `title <= 60` chars, `snippet <= 160` chars, `snapshot.sidebar_hot <= 10` entries, `snapshot.tabs <= 12` entries; never log cookies, tokens, or chat message bodies.
  - **Harness Compliance:** All JS/Python files `<= 800` lines, Python cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global` statements.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / No Logs` | Neither `events.jsonl` nor `diagnostics.jsonl` exists or matches filter | `./gauto logs` prints `[gauto] No matching log entries.` (or `[]` with `--json`); `./gauto status` prints `Recent Anomalies: none (24h)`. |
| `Steady-State Idle` | All tabs idle and sidebar icons unchanged across 1.5s ticks | Zero `DIAG` frames sent; zero writes to `diagnostics.jsonl`. |
| `Diagnostic Burst / Flood` | Repeated DOM mutations on an unclickable card or persistent pool starvation | Extension-side per-key cooldown (`30s` / `10s`) suppresses duplicate traces; bridge compacts `diagnostics.jsonl` at `10 MB` cap without blocking WS loop. |
| `Corrupt JSONL Line` | Truncated or malformed line in `events.jsonl` or `diagnostics.jsonl` | `diag_store` silently skips malformed lines and returns all valid records without crashing `gauto logs` or `gauto status`. |
| `Invalid CLI Filter` | Malformed `--since` duration (e.g., `--since abc`) | `gauto` exits non-zero with clear argparse error message before reading files. |
| `WS Disconnected During Error` | Extension emits `DIAG` while bridge WS is temporarily down | `sendBridgeFrame` drops non-blocking frame safely (zero throw); bridge itself logs `bridge_ws_disconnected` and `bridge_ws_connected` on reconnect. |
| `Desktop Extension Role` | Extension running outside container (`serverRole === false`) | Zero `DIAG` frames sent; desktop `popup.js` and `notifier.js` behavior unchanged. |
| `Disk Write Failure` | `OSError` appending or compacting `diagnostics.jsonl` | `diag_store` catches `OSError` safely without disrupting `bridge.py` WS/RPC or `auto_approved` flow. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Sidebar Signal Transition):** WHEN a **Chat Record** in the **Pinned `/app` Hub** sidebar changes its `mat-icon` set or priority WHILE in `serverRole` THE SYSTEM SHALL emit a `sidebar_signal_changed` **Diagnostic Trace** containing `chat_id`, `title`, 1-based `rank`, `prev_icons`, `icons`, `prev_priority`, and `priority`, and SHALL emit zero further `sidebar_signal_changed` traces while those values remain unchanged.
- **AC-2 (Unknown Sidebar Icon):** WHEN a sidebar item displays a `mat-icon` outside the known icon allowlist WHILE in `serverRole` THE SYSTEM SHALL emit one `sidebar_unknown_icon` (`warn`) trace per `(chat_id, icon)` per session.
- **AC-3 (Card Skip & Exhaustion Attribution):** WHEN `<remy-confirmation-card-v2>` is present in a **Passive Guard Tab** and is skipped or fails CDP fallback `maxTries` times WHILE in `serverRole` THE SYSTEM SHALL emit `card_skipped` (rate-limited 30s) or `trusted_click_failed` / `card_click_exhausted` (with an **Incident Snapshot** and `<= 160`-char snippet) instead of silently dropping the failure.
- **AC-4 (Pool Starvation & Auth Source Attribution):** WHEN a hot **Chat Record** cannot be opened due to `pool_full_no_victim` OR `authState` transitions to `AUTH_REQUIRED` WHILE in `guard` mode THE SYSTEM SHALL emit `pool_open_blocked` or `auth_required_detected` containing the exact `reason` and an **Incident Snapshot** of active tabs and hot sidebar items.
- **AC-5 (Storage Isolation & Retention):** WHEN **Diagnostic Trace** records are written to `diagnostics.jsonl` THE SYSTEM SHALL leave `events.jsonl` and `./gauto stats` counters completely unchanged, prune entries older than 7 days during compaction, and enforce a `<= 10 MB` rolling file size bound atomically.
- **AC-6 (Unified CLI Query & Status Summary):** WHEN the user runs `./gauto logs --chat <query> --errors --since <duration>` THE SYSTEM SHALL return chronologically merged matching **Guard Event** and **Diagnostic Trace** records (supporting `--json`), and WHEN the user runs `./gauto status` THE SYSTEM SHALL display up to 3 most recent anomalies from the last 24 hours.
- **AC-7 (Desktop Role Non-Regression):** IF the extension runs in desktop mode (`serverRole === false`) THE SYSTEM SHALL emit zero `DIAG` frames and preserve existing desktop popup logging and completion notifications.

## 7. Testing Decisions & Seams

- **Public Seams:**
  1. **Host Persistence & CLI Seam (`app/diag_store.py` + `gauto` CLI):** Unit tests exercising `append_diag`, 7-day + byte-cap compaction, malformed-line resilience, merged `--chat` / `--errors` / `--since` / `--json` querying, `cmd_status` recent-anomaly rendering, and `cmd_stats` isolation against temporary state directories.
  2. **Bridge WebSocket -> Disk Seam (`tests/test_bridge_rpc.py`):** Contract tests sending real `DIAG` frames over loopback WebSocket to `ExtensionBridge` and asserting `diagnostics.jsonl` persistence, `events.jsonl` isolation, and `bridge_ws_connected` / `bridge_ws_disconnected` emission.
  3. **Containerized Chromium E2E Seam (`tests/selftest.py`):** End-to-end verification in the real Chromium + unpacked `/opt/gauto-ext` mock-Gemini harness confirming `sidebar_signal_changed`, `sidebar_unknown_icon`, `card_skipped` / `card_click_exhausted` (with **Incident Snapshot**), and `auth_required_detected` flow all the way to `./gauto logs --chat ... --errors` and `./gauto status`.
- **Behavioral Test Focus:** Assert observable JSONL outputs, CLI stdout/JSON payloads, and real extension-to-bridge frames without mocking internal collaborators; keep `./ops/verify-harness.sh` green on every change.
- **Prior Art:** Mirror `tests/test_bridge_rpc.py` (loopback WS + Unix socket bridge tests), `tests/test_history_cli.py` (CLI arg/output tests), `tests/test_desktop_notifier.py` (desktop non-regression), and `tests/selftest.py` (containerized Chromium E2E).
