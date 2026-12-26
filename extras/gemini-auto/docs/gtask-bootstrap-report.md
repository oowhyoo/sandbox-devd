# GTask Self-Bootstrap Optimization Report

> Started: `2026-12-26 07:54 CST` | Repo: `~/projects/sandbox-devd/extras/gemini-auto` | Branch: `feat/gtask-control-plane`

## 1. Baseline & Empirical Friction Audit

### Historical Telemetry (32 prior Task Sessions)
- **Bare `/app` chat URL race**: 4 consecutive `neon` sessions on `pro` (`t_07f044`, `t_b38b32`, `t_8d0b13`, `t_40c98b`) recorded `https://gemini.google.com/app` without a `<chat_id>`.
- **Rapid-burst CAPTCHAs**: 3 sessions spawned 10–14s apart on `pro` (`t_52d980`, `t_c7d15a`, `t_e480e5`) all hit `captcha_challenge`.
- **Disabled safety cards**: 5 sessions halted on `card_skipped (button_disabled)`.
- **Sidebar sprawl**: 32 top-level sessions created in one day with no reuse-by-title primitive.

### Live Cross-Account Self-Audit (`t_cd20a1`, `helium` on `pro01`)
- **Dispatch latency**: `gtask new` took `42s` (turn 1, fresh tab) vs. `22s` (turn 2 via `--reuse`, zero new sidebar chat).
- **Policy hygiene discovery (`devctl`)**:
  - Blocked (`POLICY_DECISION_DENY`): `&&`-chained `devctl` calls, `./ops/verify-harness.sh`, `python3 -m unittest discover -p "test_*.py"`, and direct `python3 ops/harnesscheck.py`.
  - Clean (0 blocks): single atomic `devctl -w -- python3 -m unittest tests.test_harness_gates tests.test_gtask_cli` and `devctl -- gtask ...`.

## 2. Wave 1 Changes Shipped (Zero Container Restart)

| Area | File(s) | Improvement |
| :--- | :--- | :--- |
| Domain & ADR | `GLOSSARY.md`, `docs/adr/ADR-008-quota-aware-routing-and-patrol-loop.md` | Defined **Quota Cooldown**, **Patrol Loop**, updated **Supervisor Session**; preserved `ADR-007` no-CAPTCHA-bypass red line with automatic cross-sandbox failover. |
| 5h Quota & Cooldown | `task/quota.py`, `task/router.py` | Rolling 5h turn counters per `(account, model)`, automatic quota-signal detection (head+tail scan), `--auto` load+quota balancing, `--fallback` (`neon -> helium`). |
| CLI Ergonomics | `gtask`, `task/service.py` | Added `--prompt-file` / `--stdin` on `new`/`send`, `--reuse -t <title>` on `new`, `--max-chars` on `read`, multi-ID `rm`/`stop`, adaptive `wait` backoff (`1s -> 5s`), `gtask quota`, `gtask patrol`. |
| Unattended Patrol | `task/patrol.py`, `~/.config/systemd/user/gtask-patrol.{service,timer}` | Enabled 10-minute user-level `systemd` timer (`Linger=yes`, zero `sudo`) for lease reconciliation, CAPTCHA/quota failover cooldowns, idle pruning, and bounded hourly `helium` Supervisor runs (`patrol_queue.json`, `max_runs=4`, auto-disables after 4 runs). |
| Skill Optimization | `user:gtask` (`SKILL.md`) | Condensed to high-signal, low-friction reference covering `devctl -- gtask`, `helium`-first tiering, `--reuse`, `--prompt-file`, `quota`, and `patrol`. |

## 3. Verification Gates
- `tests.test_harness_gates` (including `ops/harnesscheck.py` complexity/line-count/ADR gates): **PASS**
- `tests.test_gtask_cli` (23 tests) + `tests.test_gtask_quota_patrol` (4 tests): **31/31 PASS**
- Live `pro01` `helium` round-trip (`t_cd20a1` turn 1 audit -> Wave 1 code -> turn 2 `--reuse` + `--prompt-file` peer review -> Wave 1.5 hotfix closing `patrol.py` 500-char quota-detection blind spot): **PASS**

## 4. Overnight Patrol Log (Appended by `GTask Patrol Supervisor`)

### Mission M01 — Real Chrome Current Usage Telemetry & Guard TTL Audit (`2026-12-26 08:54 CST`)
- **Live Chrome Usage Telemetry Source (Verified on `pro`, `pro01` untouched)**:
  - **Route**: `https://gemini.google.com/usage` (reached via sidebar Settings gear -> Account -> `Usage limits`).
  - **Structural DOM Selectors (locale-agnostic, `ADR-001`)**:
    - Container: `declared-route-island-page`
    - Plan badge: `declared-route-island-page header span > span` (e.g. `PRO`)
    - Quota cards: `declared-route-island-page section ul > li` (`li[0]` = 5h `Current usage`, `li[1]` = `Weekly limit`)
    - Within each `li`: `strong` leaf elements carry label + `N%` used; non-button leaf `span` carries reset timestamp (observed live rollover on `pro`: `65% used / Resets at 8:44 AM` -> `1% used / Resets at 1:44 PM`; `Weekly limit: 65% used / Resets Dec 26 at 10:44 PM`).
  - **Wired End-to-End**: `extension/bg_usage.js` (ephemeral background `/usage` tab, closed in `finally`, 60s cache) + `extension/content_main.js` (`GAUTO_EXTRACT_USAGE`) + `extension/bg_pool.js` & `extension/background.js` -> `app/bridge.py` (`GET|POST /v1/usage`, persisted to `status.json` `"usage"`) -> `swarm/lease_client.py` (`get_usage`) -> `task/patrol.py` (5-min refresh + `cmd_quota`) -> `gtask quota [--refresh]`.
- **Guard TTL & `idle_timeout` Keepalive Audit (3 Bugs Found & Fixed)**:
  1. **`idle_timeout` instant re-entry on wake (`app/bridge.py:_require_ws_and_env`)**: Waking from `standby` reset `mode_started_ts` but did NOT refresh `summary["last_activity_ts"]`, causing `_housekeeping_loop` (0.35s later) to immediately re-enter `standby (idle_timeout)` whenever `idle_sec > 0`. **Fixed**: refresh `last_activity_ts = max(..., now)` on wake.
  2. **Stale `last_activity_ts` on `control.json` guard reload (`app/bridge.py:_check_control_file`)**: Reloading `control.json` into `guard` left stale `last_activity_ts` intact. **Fixed**: refresh `last_activity_ts` when entering `guard`.
  3. **Proactive guard TTL/idle renewal gap (`app/bridge.py` + `task/patrol.py`)**: `_keepalive_guards` only woke sandboxes already in `standby`, leaving up to a 5–10 min silent expiry window between patrol ticks. **Fixed**: `POST /v1/wake` now renews `mode_started_ts` + `last_activity_ts` when already in `guard` (`renewed: true`), and `task/patrol.py` proactively renews any `guard` sandbox within `GUARD_RENEW_MARGIN_SEC = 1200s` (20m) of TTL or idle expiry.
- **Verification**:
  - `python3 -m unittest tests.test_harness_gates tests.test_bridge_rpc tests.test_gtask_quota_patrol tests.test_gtask_cli tests.test_bg_pool tests.test_bg_history tests.test_bg_lease`: **47/47 PASS** (fixed stale `4.0.13` manifest assertion in `test_bridge_rpc.py`, added `idle_timeout` wake/renewal + `/v1/usage` + patrol proactive renewal tests).
  - Live `gtask quota --refresh` against restarted alternate sandbox `gemini-auto-pro` (`gemini-auto-pro01` never restarted): `pro | 5h: total=1 he=1 neon=0 | chrome=1% (Resets at 1:44 PM) weekly=65% | cooldowns=none`, persisted in `pro/state/status.json`. (`pro01` will expose live `chrome` telemetry on its next scheduled reload.)

### Macro Observer Audit #1 (`2026-12-26 08:58 CST`, `t_a6bdaf` on `pro`)
- **Anti-Laziness Audit (`M01`)**: **VERIFIED PASS**. Independently ran full `python3 -m unittest discover -s tests -p "test_*.py"` (**82/82 PASS** in 60.0s, including `tests.test_harness_gates`) and confirmed live `gtask quota` telemetry on `pro` (`chrome=1% (Resets at 1:44 PM) weekly=65%`). Released completed `M01` lease `t_f43427` on `pro01` (`pro01` now 5/5 free slots).
- **P0 Systemic Bug Discovered & Queued (`M00`, priority 5)**:
  - **Multi-Line Prompt Silent Truncation**: Observer session `t_a6bdaf` received only Line 1 of `_build_observer_prompt()` (truncated at the first `\n`). Root cause traced to `extension/content_lease.js:217` (`fillComposerText`), where `document.execCommand("insertText", false, text)` stops at `\n` inside Gemini Web Quill `rich-textarea` while returning `true` with non-empty `ce.textContent`, bypassing the fallback.
  - **Impact**: Every multi-line prompt (`mission.py`, `meta_audit.py`, `gtask new/send --prompt-file`) loses lines 2..N (including Objective, Done Criteria, and Guardrails).
  - **Action**: Inserted P0 card `M00` (`priority=5`, `neon`) ahead of `M02` with `(read missions.json M00)` in Line 1 so the worker can read full instructions even prior to the fix, and reload alternate sandbox `pro01` to verify both multi-line delivery and `pro01` live Chrome usage telemetry.
- **Git Hygiene Note**: Wave 1 + `M01` changes on `feat/gtask-control-plane` (13 modified, 9 untracked) are currently uncommitted; checkpointing verified work before `M02`+ will keep per-mission diffs isolated.

### Mission M00 — Fix Multi-Line Prompt Truncation in `content_lease.js` (`2026-12-26 09:10 CST`)
- **Root Cause**:
  1. In `extension/content_lease.js:fillComposerText`, `document.execCommand("insertText", false, text)` silently drops lines `2..N` at the first `\n` inside Gemini Web's Quill `rich-textarea [contenteditable="true"]` while returning `true` with non-empty `ce.textContent`, bypassing the empty-text fallback.
  2. An earlier uncommitted `_normLen` draft also had a subtle defect: DOM `ce.textContent` across sibling `<p>` elements concatenates lines without inserting spaces (`"Line 1Line 2"`), causing `_normLen(ce.textContent) < _normLen(text)` (`12 < 13`) to always trigger the raw `ce.textContent = text` fallback and clobber `<p>` blocks; empty lines also lacked `<p><br></p>`.
- **Fix (`extension/content_lease.js`)**:
  - Replaced `_normLen` with whitespace-stripped `_compactText` equality check (`_compactText(ce.textContent) === _compactText(raw)`).
  - For any prompt containing `\r` or `\n`, bypass `document.execCommand("insertText")` completely and build Quill-native `<p>` nodes (using `<p><br></p>` for empty lines), clear `ql-blank`, and dispatch `InputEvent('input', { bubbles: true, data: text, inputType: 'insertFromPaste' })` (zero Enter/keyboard events).
  - Kept `execCommand("insertText")` for single-line prompts with `_compactText` truncation detection falling back to `_setParagraphLines`.
  - Exposed `fillComposerText` on `window.__gautoLeaseCtl` for direct harness testing.
- **Verification**:
  - Added Node VM DOM harness `tests/content_lease_harness.js` (5/5 tests: multi-line + blank line `<p><br></p>`, CRLF, single-line `execCommand`, single-line silent truncation fallback, empty/missing composer rejection) wired into `tests/test_bg_lease.py`.
  - Full unittest suite (all 13 modules including `tests.test_harness_gates`): **83/83 PASS** (56.1s).
  - Live verification on restarted alternate sandbox `pro` (`gauto restart -a pro`; own container `pro01` hosting `t_230f7f` never restarted):
    - `gtask new -a pro -m helium --prompt-file ~/tmp/m00_multiline_probe.txt` (`t_d04cce`, 5 lines with blank line): replied `ALPHA-101, BRAVO-202, CHARLIE-303 — 4 non-empty lines.` (all lines + blank line preserved, zero premature Enter).
    - `gtask send t_d04cce --prompt-file ~/tmp/m00_multiline_send.txt` (3-line follow-up): replied `DELTA-404, ECHO-505`.
    - Released `t_d04cce` (`pro` 5/5 free slots) and confirmed `gtask quota --refresh` live Chrome usage on `pro` (`current_pct=5%`, `Resets at 1:44 PM`, `weekly_pct=65%`).
  - **Handoff Note for `pro01` Reload**: Because `M00` (`t_230f7f`) ran inside `pro01`, `pro01` was intentionally not restarted; the next `pro`-hosted session (e.g., Macro Observer #2) should run `gauto restart -a pro01` once `t_230f7f` completes to activate both the `content_lease.js` fix and `pro01` live Chrome usage telemetry.
