# Gemini Auto Retro Environment Hardening & Sync Escalation

## 1. Problem & Release Scope

- **Problem Statement:** Our session retrospective and live cross-browser verification surfaced five concrete environment and runtime gaps: (1) parent repository `sandbox-devd` had no active `.git/hooks/pre-commit` hook and did not trigger `extras/gemini-auto/ops/verify-harness.sh` when `extras/gemini-auto/**` changed; (2) `extension/bg_ui.js` (`trustedClickRaw`) still used two `MAIN`-world `Runtime.evaluate` calls instead of isolated-world messaging, preventing a total mechanical ban on `Runtime.evaluate`; (3) when an ultra-long or background **Passive Guard Tab** missed an SPA `softSyncChat` (due to collapsed passive-tab sidebar anchors or cached Angular route state), `bg_pool.js` repeated the same no-op SPA soft-sync 3 times without ever performing a hard `chrome.tabs.reload`, while `./gauto status` lacked Hub signal freshness telemetry (`last_delta`, `hub_refresh`) and `STALE_FLAG` anomaly hints; (4) `ghistory export` lacked `--chat-id` / `--chat` flag aliases matching `gauto logs`, and `./gauto status` spawned `docker exec` on every call to read `BrowserSignin`; and (5) `tests/{pool,lease,history}_harness.js` duplicated virtual-clock and `chrome.tabs` fakes.
- **Solution & Release Boundary:** Activate `.git/hooks/pre-commit` with automatic `extras/gemini-auto` subproject gating; eliminate all `Runtime.evaluate` usage in `extension/bg_ui.js` via isolated-world `GAA_TRUSTED_BTN_PROBE` messaging and mechanically ban `Runtime.evaluate` in `ops/harnesscheck.py`; upgrade `bg_pool.js` flag recovery to an escalation ladder (`Try 1: SPA soft-sync` -> `Try 2: hard chrome.tabs.reload` -> `Try 3+: STALE_FLAG` + `stale_flag_orphaned_card` diagnostic) and expose Hub freshness telemetry (`last_delta_s`, `hub_refresh_s`) in `status.json` / `./gauto status`; add `--chat-id` / `--chat` aliases to `ghistory export` and bake `gauto.browser_signin=0` into Docker image labels so `./gauto status` avoids `docker exec` when labeled; and consolidate Service Worker VM test boilerplate into `tests/sw_vm_common.js`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Modify parent-repository `sandbox-devd/ops/verify-harness.sh` or `sandbox-devd/ops/harnesscheck/main.go` (respect anti-tamper lock).
- DO NOT: Auto-send messages or mutate user conversations when `stale_flag_orphaned_card` is detected.
- DO NOT: Break desktop extension fallback mode (`serverRole === false`).

## 3. User Stories

1. As a coding agent committing changes under `extras/gemini-auto/`, I want `.git/hooks/pre-commit` to run `extras/gemini-auto/ops/verify-harness.sh` automatically when `extras/gemini-auto/` files are staged, so broken JS/AST invariants cannot be committed silently.
2. As a security-conscious maintainer, I want zero `Runtime.evaluate` calls anywhere in `extension/*.js` enforced mechanically by `ops/harnesscheck.py`, so CDP never executes JS in Gemini's `MAIN` world.
3. As an operator working across desktop and headless Chrome on long conversations, I want `bg_pool.js` to escalate from SPA soft-sync (Try 1) to a real tab reload (Try 2) before declaring `STALE_FLAG` (Try 3), and I want `./gauto status` to display Hub signal freshness (`delta=... refresh=...`) plus an explicit anomaly trace when a cloud `BLOCKED` chat has an unclickable/missing card.
4. As a CLI user or agent, I want `ghistory export --chat-id <id>` (or `--chat <id>`) to work identically to `--ids <id>`, and `./gauto status` to read `BrowserSignin` from container/image labels without spawning `docker exec` on every check.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:**
  - `extension/reflex_core.js`, `extension/content_main.js`, `extension/bg_ui.js`, `ops/harnesscheck.py`: Isolated-world `{ type: 'GAA_TRUSTED_BTN_PROBE', pid, phase: 'prep' | 'verify' }` message replacing `Runtime.evaluate` in `trustedClickRaw`; `ops/harnesscheck.py` bans `'Runtime.evaluate'` across `extension/*.js`.
  - `extension/bg_pool.js` & `gauto`: Flag sync escalation (`softSyncCount === 1` -> `GAA_SOFT_SYNC_IF_NEEDED`; `softSyncCount === 2` -> `markNavigating` + `chrome.tabs.reload` + `sidebar_flag_hard_reloaded` event; `softSyncCount >= 3` -> `STALE_FLAG` + `stale_flag_orphaned_card` throttled diagnostic); Hub DTO adds `last_delta_s` and `hub_refresh_s` printed by `gauto status`.
  - `gauto` & `ghistory`: `BROWSER_SIGNIN_LABEL = "gauto.browser_signin"` added during `docker build` (`--label gauto.browser_signin=0`) and inspected via `docker inspect` before falling back to `docker exec`; `--chat-id` / `--chat` added as aliases appending/merging into `ids` on `ghistory export`.
  - `tests/sw_vm_common.js` & `tests/{pool,lease,history}_harness.js`: Shared virtual clock, `chrome.tabs` mock builder, and test runner.
  - `ops/pre-commit`: Version-controlled Git pre-commit router (linked into `.git/hooks/pre-commit` on host) that runs `./extras/gemini-auto/ops/verify-harness.sh` whenever staged files include `extras/gemini-auto/*` and runs root `./ops/verify-harness.sh` when files outside `extras/gemini-auto/` are staged.
- **Non-Functional Budgets:** All Python/JS files `<= 800` lines; Python complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global`; `./ops/verify-harness.sh` `< 20s`.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Trusted Click Prep (Cleared)` | Button disconnected/disabled before CDP click | Isolated-world `GAA_TRUSTED_BTN_PROBE` returns `{ state: 'cleared' }`; `bg_ui.js` returns `{ ok: true, reason: 'already_cleared' }` with zero CDP attach |
| `Trusted Click Prep (Ready)` | Button visible in isolated world | Attaches debugger, dispatches `Input.dispatchMouseEvent` (`mouseMoved`, `mousePressed`, `mouseReleased`), verifies clearance via `phase: 'verify'`, detaches debugger |
| `Flag Sync Try 1 (SPA)` | `raw >= 2 && !r.anyPendingCard` with `softSyncCount === 0` | Increments `softSyncCount` to `1`, sends `GAA_SOFT_SYNC_IF_NEEDED`, emits `sidebar_flag_soft_synced` |
| `Flag Sync Try 2 (Hard Reload)` | `raw >= 2 && !r.anyPendingCard` 15s (`FLAG_ESCALATE_MS`) after Try 1 (`softSyncCount === 1`) | Increments `softSyncCount` to `2`, calls `markNavigating` (preserving `softSyncCount`) + `chrome.tabs.reload(t.id)`, emits `sidebar_flag_hard_reloaded` |
| `Flag Sync Try 3+ (Stale Flag)` | `raw >= 2 && !r.anyPendingCard` 15s (`FLAG_ESCALATE_MS`) after hard reload (`softSyncCount >= 2`) | Increments `softSyncCount` to `3`, transitions state to `STALE_FLAG`, emits `stale_flag_orphaned_card` `Diagnostic Trace`, backs off to `300s` |
| `Labeled Container Status` | Container has `gauto.browser_signin=0` label | `read_image_health` resolves `browser_signin_policy = 0` via `docker inspect` with zero `docker exec` calls |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Zero `Runtime.evaluate`):** IF any `extension/*.js` file contains `Runtime.evaluate` THE SYSTEM SHALL fail `ops/harnesscheck.py`, while `performTrustedClick` continues clicking confirmation buttons via isolated-world `GAA_TRUSTED_BTN_PROBE` + CDP `Input.dispatchMouseEvent`.
- **AC-2 (Soft-Sync -> Hard-Reload -> `STALE_FLAG` Escalation):** WHEN a passive tab's **Sidebar Signal** remains `priority >= 2` with `anyPendingCard === false` across consecutive sync checks THE SYSTEM SHALL execute SPA soft-sync on attempt 1, hard `chrome.tabs.reload` on attempt 2 (preserving `softSyncCount` across `markNavigating` to the same URL), and transition to `STALE_FLAG` with a `stale_flag_orphaned_card` diagnostic on attempt 3.
- **AC-3 (Hub Freshness Telemetry):** WHEN `pool.buildSummary()` and `./gauto status` format the **Pinned `/app` Hub** row THE SYSTEM SHALL include `last_delta_s` and `hub_refresh_s` alongside `sample_age_s`.
- **AC-4 (CLI Aliases & Zero-Exec Policy Check):** WHEN `ghistory export --chat-id <id>` or `--chat <id>` is invoked THE SYSTEM SHALL export `<id>` identically to `--ids <id>`; WHEN `read_image_health` inspects a container labeled `gauto.browser_signin=0` THE SYSTEM SHALL return `browser_signin_policy: 0` without invoking `docker exec`.
- **AC-5 (Shared VM Harness & Pre-Commit Router):** WHEN `./ops/verify-harness.sh` runs THE SYSTEM SHALL execute `pool_harness.js`, `lease_harness.js`, and `history_harness.js` backed by `tests/sw_vm_common.js`, and `ops/pre-commit` SHALL route staged `extras/gemini-auto/*` changes to `extras/gemini-auto/ops/verify-harness.sh` and non-subproject changes to root `ops/verify-harness.sh`.

## 7. Testing Decisions & Seams

- **Public Seams:** `ops/harnesscheck.py`, `self.GautoUI.createForegroundUI().performTrustedClick`, `self.GautoPool.createPoolController`, `gauto` CLI (`read_image_health`, `_hub_diag_suffix`, `cmd_build`), and `ghistory` `build_parser()`.
- **Behavioral Test Focus:** Assert observable CDP mouse events without `Runtime.evaluate`, Try 1 -> Try 2 `chrome.tabs.reload` -> Try 3 `STALE_FLAG` + diagnostic emission, CLI parser output, and zero `docker exec` calls when image label is present.
- **Prior Art:** `tests/notifier_harness.js`, `tests/pool_harness.js`, `tests/test_diag_store_cli.py`, `tests/test_history_cli.py`.
