# `gtalk` Bridge Reliability, Lease Anti-False-Completion & Agent UI Convergence

## 1. Problem & Release Scope

- **Problem Statement:** When `dsh` (or an operator) drives multi-day conversations against Gemini Web **Account Sandbox** containers via `gtalk` / `gtask`, four compounding failure modes cause silent empty replies, deadlocked exports, and manual X11 intervention:
  1. Informational modal dialogs (e.g., Gemini "take a break" reminders) block turn actuation, causing the **Worker Lease** tab to drift back to bare `https://gemini.google.com/app` while the actual **Chat Record** opens elsewhere.
  2. `computeLeaseStatus()` marks a drifted bare `/app` or empty-response **Worker Lease** as `TURN_COMPLETED` with `latest_response: ""` instead of surfacing a drift/failure error.
  3. `extractLatestResponse()` hard-truncates at `8,192` chars, forcing callers of long replies (>8 KB) to fall back to `gtask export` (**History Worker Tab**), which skips any tab not in `IDLE`.
  4. In Gemini's Agent UI, a finished turn that awaits an Agent-mode close action keeps the stop/agent affordance visible, causing `reflex_core.js` to lock `domState` in `TOOL_RUNNING` (`REMOTE_THINKING`, up to 600s) and block both `gtask export` and `gtalk` busy guards.
  5. When `gtalk` hits `ERR_LEASE_URL_MISMATCH`, its reconnect path calls `gtask attach` without releasing the drifted **Task Session** first, causing `409 ERR_ALREADY_LEASED` to relink back to the broken bare `/app` **Worker Lease**.
- **Solution & Release Boundary:** Deliver an end-to-end reliability upgrade spanning the MV3 extension (`extension/`) and the host `gtalk` CLI (`~/.local/bin/gtalk`) so that:
  1. **Worker Lease** completion never certifies bare `/app` or empty-response false completions, and `gtask read --full` returns up to `65,536` chars directly.
  2. `gtalk` self-heals drifted leases (`gtask rm` then `gtask attach`) and rejects empty responses explicitly.
  3. The extension structurally dismisses benign single-button informational modals (`ADR-001`) and accurately distinguishes active tool/stream execution from settled Agent UI replies.
  4. `~/.dsh/AGENTS.md` routes all `dsh` Gemini Web conversations strictly through `gtalk`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Build a native `dsh` Cordis plugin or MCP server; CLI + `~/.dsh/AGENTS.md` remains the sole integration seam.
- DO NOT: Introduce bilingual/localized text-matching regexes for modal dismissal or Agent UI state detection (`ADR-001` strict structural DOM invariant).
- DO NOT: Interact with `accounts.google.com` login forms, `/sorry` CAPTCHA challenges, or destructive confirmation dialogs (e.g., chat deletion confirms).
- DO NOT: Change canonical `/app/<id>` URL routing (`ADR-006`), `MAX_WORKER_LEASES = 5` capacity, or `adoptedPassive` tab-preservation semantics (`v4.0.39`).
- DO NOT: Automatically click irreversible Agent-mode action/confirmation cards outside existing `<remy-confirmation-card-v2>` approval rules.

## 3. User Stories

1. As a `dsh` operator running multi-day conversations via `gtalk`, I want `gtalk` to recover automatically from a drifted bare `/app` **Worker Lease** and never return an empty string as a successful reply, so that delegated workflows do not stall or silently corrupt downstream reasoning.
2. As an operator reading long diagnostic replies (>8 KB), I want `gtask read --full` and `gtalk -n <alias>` to return full responses up to 64 KB directly from the **Worker Lease**, so that I do not need a separate `gtask export` round-trip.
3. As an **Account Sandbox** operator, I want benign informational modals dismissed structurally and settled Agent UI replies recognized as idle/readable, so that neither modal overlays nor Agent UI chrome wedge turns or exports without manual VNC clicks.

## 4. Architecture & Contract Decisions

- **Owning Slices & Reused Modules:**
  - **Extension Lease & Response Slice (`extension/bg_lease.js`, `extension/content_lease.js`, `extension/content_main.js`):** Owns **Worker Lease** completion classification (`computeLeaseStatus`), response extraction (`extractLatestResponse`), and benign modal dismissal inside the existing reactive loop (no new polling timers, preserving `ADR-002` and `<= 800` lines/JS file).
  - **Extension Activity Classifier (`extension/reflex_core.js`):** Owns four-state `classifyDomActivity()` (`WAITING_APPROVAL` / `THINKING` / `TOOL_RUNNING` / `IDLE`) and structural stop/agent indicators (`ADR-001`).
  - **Host Bridge Slice (`~/.local/bin/gtalk` & `~/.dsh/AGENTS.md`):** Owns persistent alias state (`~/.local/state/gtalk/peers.json`), busy-guard checks, bad-lease teardown (`gtask rm`) before re-attach, and empty-response rejection.
- **Public Interfaces & Schema Contracts:**
  - **`bg_lease.js` `computeLeaseStatus()` Guard:** A **Worker Lease** with `turnSeq >= 1` MUST NOT transition to `TURN_COMPLETED` when either (a) the live tab URL is not a canonical `/app/<id>` matching `lease.chatUrl` (emits `HALTED` / `ERR_LEASE_URL_MISMATCH` drift diag), or (b) `rec.respCount <= lease.baselineRespCount` and `(rec.latestResponse || '').trim() === ''`.
  - **Response Extraction Limit:** `content_lease.js` `extractLatestResponse(limit = 65536)` and `content_main.js` snapshot call site raise the inline response cap from `8192` to `65536` chars.
  - **Benign Modal Dismissal Contract (`ADR-001`):** A modal is eligible for auto-dismissal ONLY when ALL hold:
    - Root is an open `mat-dialog-container` or `[role="dialog"]` (and NOT inside `accounts.google.com` or `/sorry`).
    - Contains zero `<input>`, `<textarea>`, or `<remy-confirmation-card-v2>` elements (excludes rename dialogs, auth forms, and tool approvals).
    - Contains exactly one enabled action button (excludes two-button Cancel/Delete destructive confirmations).
    - Emits a structured `modal_dismissed` **Diagnostic Trace** (`ADR-005`) with a per-tab cooldown (`>= 10s`) to prevent click loops.
  - **Agent UI Settled-Response Contract:** When `hasStopButton` is true solely due to Agent UI chrome while `activeStreams.size === 0`, `!hasPendingCard`, `!hasThinking`, `isResponseCompleted(latestResp)` is true, and DOM response text has been quiescent past a bounded settle window, `classifyDomActivity()` / `computeLeaseStatus()` treats the turn as settled rather than wedging `TOOL_RUNNING` for 600s.
  - **`gtalk` Self-Heal & Error Contract:**
    - On `ERR_LEASE_URL_MISMATCH` during `gtalk -n <alias>`, `gtalk` invokes `gtask rm --json <stale_task_id>` (best-effort) before `gtask attach`, retrying `send` at most once.
    - When `gtask read --full --json` returns an empty `latest_response` after `wait`, `gtalk` exits non-zero (`exit_code = 1`) with error code `ERR_EMPTY_RESPONSE` instead of writing an empty `<alias>.last.md` and returning `0`.
- **Non-Functional Budgets:**
  - All `extension/*.js` files remain `<= 800` lines and pass `node --check` + `ops/harnesscheck.py` (zero bilingual regexes, zero `global`, AST complexity `<= 15`).
  - `extension/manifest.json` version increments on any `extension/*.js` change.
  - `gtalk` self-heal retry cap is strictly `1` teardown+reattach cycle per invocation (bounded latency, zero infinite loops).

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / Idle` | Bound alias exists in `peers.json`, tab is `IDLE` or `DETACHED` | `gtalk ls` reports `IDLE` / `DETACHED`; `gtalk -n <alias>` reuses active `task_id` or attaches on demand (30s composer timeout). |
| `In-Flight / Concurrency` | Target tab is `TOOL_RUNNING` / `THINKING` / `WAITING_APPROVAL` or active task has `is_generating: true` | `gtalk -n <alias>` exits `3` with `ERR_TARGET_BUSY` (zero `--interrupt`); with `--wait-idle`, polls every 3s until idle or exits `124` (`ERR_WAIT_IDLE_TIMEOUT`). |
| `Success (Long Reply <= 64 KB)` | Turn completes on canonical `/app/<id>` with 12 KB–64 KB response | `computeLeaseStatus` returns `TURN_COMPLETED`; `gtask read --full` returns complete text without truncation; `gtalk` saves `<alias>.last.md` and exits `0`. |
| `Drifted Lease (Bare /app)` | Leased tab drifts to `/app` or another chat ID before or during turn | `computeLeaseStatus` refuses `TURN_COMPLETED`; `gtask send` returns `409 ERR_LEASE_URL_MISMATCH`; `gtalk` runs `gtask rm <old_tid>` -> `gtask attach` -> retries `send` once. |
| `Empty Response After Wait` | `gtask wait` returns terminal state but `read --full` yields empty `latest_response` | `gtalk` rejects with `ERR_EMPTY_RESPONSE` (`exit_code = 1`, JSON error payload when `--json`); does not overwrite `<alias>.last.md` with empty content. |
| `Benign Info Modal Overlay` | Single-button, input-free informational dialog appears on `/app*` | Content script dismisses dialog once (10s cooldown) and emits `modal_dismissed` **Diagnostic Trace**; two-button or input dialogs remain untouched. |
| `Settled Agent UI Turn` | Agent UI shows completed response with `activeStreams = 0` and quiescent DOM | Tab exits `TOOL_RUNNING` to settled/idle state; `gtask read --full` and `gtask export` succeed without manual "Done" click. |
| `Auth / CAPTCHA / Offline` | `AUTH_REQUIRED`, `CAPTCHA_HALT`, or stopped **Account Sandbox** | Modal auto-dismissal is disabled; `gtalk` surfaces upstream error code (`ERR_AUTH_REQUIRED`, `ERR_CAPTCHA_HALT`, `ERR_SUPERVISOR_OFFLINE`) with `exit_code = 1`. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (No False Completion on Bare `/app`):** WHEN a **Worker Lease** with `turnSeq >= 1` has its tab URL drifted to bare `https://gemini.google.com/app` WHILE `rec.phase === 'COMPLETED'` and `latestResponse === ''`, THE SYSTEM SHALL NOT return `TURN_COMPLETED` from `computeLeaseStatus()`.
- **AC-2 (64 KB Full Response Extraction):** WHEN `extractLatestResponse()` runs on a `model-response` containing 20,000 characters, THE SYSTEM SHALL return all 20,000 characters without truncating at 8,192.
- **AC-3 (`gtalk` Bad-Lease Self-Heal):** WHEN `gtalk -n <alias>` receives `ERR_LEASE_URL_MISMATCH` from `gtask send`, THE SYSTEM SHALL invoke `gtask rm` on the stale `task_id`, re-attach via `gtask attach`, and retry `gtask send` once, returning `exit_code = 0` with the valid reply.
- **AC-4 (`gtalk` Empty-Response Guard):** WHEN `gtask read --full --json` returns `latest_response: ""` after `gtask wait`, THE SYSTEM SHALL exit with code `1` and emit `ERR_EMPTY_RESPONSE` without overwriting `<alias>.last.md`.
- **AC-5 (Structural Benign Modal Dismissal):** WHEN a `mat-dialog-container` containing zero inputs, zero `<remy-confirmation-card-v2>`, and exactly one enabled button mounts on `/app*`, THE SYSTEM SHALL click that button once, record a `modal_dismissed` **Diagnostic Trace**, and respect a 10s cooldown; IF the dialog has 2+ buttons or an `<input>` (e.g., delete confirm or rename), THE SYSTEM SHALL leave it untouched.
- **AC-6 (Agent UI Settled State):** WHEN an Agent-mode `/app/<id>` page has `isResponseCompleted(latestResp) === true`, zero active streams, zero pending cards, and zero thinking indicators past the settle window, THE SYSTEM SHALL NOT remain locked in `TOOL_RUNNING` for 600s and SHALL allow `TURN_COMPLETED` and `gtask export`.

## 7. Testing Decisions & Seams

- **Public Seams:**
  - **Extension Service Worker VM Seam (`tests/lease_harness.js`):** Verifies `computeLeaseStatus()` anti-false-completion on bare `/app` and empty response, plus existing `adoptedPassive` and 30s `attachLease` timeout invariants.
  - **Extension Content DOM Seam (`tests/reflex_core` / content harness):** Verifies `extractLatestResponse(65536)` on >8 KB fixtures, structural single-button modal dismissal vs. 2-button/input preservation, and Agent UI settled-state classification.
  - **Host CLI Seam (`~/tmp/test_gtalk.py` or `tests/test_gtalk.py`):** Verifies `gtalk` subprocess behavior against a mock `gtask` binary for `ERR_LEASE_URL_MISMATCH` -> `rm` -> `attach` -> `send` self-heal and `ERR_EMPTY_RESPONSE` rejection.
  - **Repository Gate (`./ops/verify-harness.sh`):** Enforces `ADR-001` zero-regex rules, `<= 800` line caps, `manifest.json` version bump, and full unit regression suite.
- **Behavioral Test Focus:** Assert observable RPC responses, DOM click side effects, emitted **Diagnostic Trace** kinds, and CLI exit codes/JSON payloads through public entrypoints; never mock internal helper functions.
- **Prior Art:** Mirror `tests/lease_harness.js` (`testSendTurnBlocksDriftedTabWith409`), `tests/test_bg_lease.py`, `tests/test_bg_pool.py`, and `~/tmp/test_gtalk.py`.

## 8. Resolved DOM & Structural Clarifications

- **Agent UI Settled State (AC-6):** Verified via `extension/reflex_core.js` (`STOP_BTN_SEL`, `isResponseCompleted`) and `extension/content_main.js` (`buildSnapshot`): `hasComposerStopButton()` matches lingering stop buttons even after `latestResp` renders visible `message-actions` buttons (`isResponseCompleted(latestResp) === true`). Gating `TOOL_RUNNING` on `!isResponseCompleted(latestResp)` when `!hasPendingCard && !hasThinking` resolves Agent UI lockup purely structurally under `ADR-001`.
- **Benign Modal Dismissal (AC-5):** Pure structural rule — visible `mat-dialog-container, [role="dialog"]` on `/app*` with zero `input, textarea, select, remy-confirmation-card-v2` and exactly 1 visible enabled `button, [role="button"]`, plus 10s cooldown.
