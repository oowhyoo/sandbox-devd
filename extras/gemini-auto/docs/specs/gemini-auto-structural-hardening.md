# Gemini Auto Structural Hardening & Operational Diagnostics

## 1. Problem & Release Scope

- **Problem Statement:** Headless operation of `gemini-auto` exposed four compounding environment and runtime fragility points: (1) sidenav auto-expansion inferred collapsed state from hardcoded pixel thresholds (`width < 60` / `width < 160`), which breaks across Gemini Web's mini-rail redesigns and fails on cold boot when the toggle button requires pointer hover to materialize; (2) operators and coding agents had no built-in way to capture the headless `:99` Xvfb display when diagnosing UI regressions; (3) `./gauto build` tore down the active container before building, left Chromium's crash-restore bubble on restart, required manual `./gauto start` recovery, and accumulated gigabytes of displaced `<untagged>` images; and (4) `extension/bg_lease.js` and `extension/bg_history.js` lacked sub-second Node VM unit harnesses comparable to `bg_pool.js`.
- **Solution & Release Boundary:** Replace pixel-threshold sidenav heuristics with zero-`px` structural DOM/ARIA checks backed by a two-tier (synthetic + dynamic-rect CDP hover-click) expansion fallback and a deterministic `ops/harnesscheck.py` rule; add `./gauto shot [--out PATH] [--json]` defaulting to `~/.local/share/gemini-auto/state/latest_screen.png`; upgrade `./gauto build` to build online first, hot-swap running containers automatically using `control.json`, suppress crash-restore bubbles, and prune the displaced image ID; and add fast Node VM unit suites for `bg_lease.js` and `bg_history.js`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Modify `gswarm` host Git worktree orchestration or `ghistory` archive/index JSON schemas.
- DO NOT: Add third-party `apt` screenshot binaries (`scrot`, `imagemagick`, `xdotool`) to `Dockerfile` or introduce external npm/pip dependencies.
- DO NOT: Prune unrelated Docker images belonging to other projects during `./gauto build` (only remove the specific previous `gemini-auto:latest` image ID if it became untagged and unreferenced).

## 3. User Stories

1. As an operator restarting `gemini-auto`, I want the **Pinned `/app` Hub** to detect and expand a collapsed mini-rail sidebar structurally on cold boot (including hover-gated menu buttons) without hardcoded pixel thresholds, so **Sidebar Signal** monitoring always starts automatically.
2. As an operator or debugging agent, I want `./gauto shot` to save a PNG capture of `:99` to `~/.local/share/gemini-auto/state/latest_screen.png` (or `--out PATH`) in under 1 second, so headless UI issues are immediately inspectable without leftover temp files.
3. As an operator running `./gauto build`, I want the new image built while the current container keeps running, automatically hot-swapped back into `guard`/`login` mode if previously running, and the displaced old image ID cleaned up automatically.
4. As a developer running `./ops/verify-harness.sh`, I want deterministic AST/regex enforcement against pixel-dimension threshold heuristics in `extension/*.js` plus sub-second Node VM unit coverage across `bg_pool.js`, `bg_lease.js`, and `bg_history.js`.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:**
  - `extension/content_main.js`, `extension/content_history.js`, `extension/bg_ui.js`, `extension/background.js`: Zero-`px` structural sidenav collapsed predicate (`isSidenavCollapsed`) + `GAUTO_TRUSTED_EXPAND_SIDENAV` dynamic-rect CDP hover-and-click fallback in `bg_ui.js`.
  - `ops/harnesscheck.py`: Mechanical static check rejecting arbitrary pixel-threshold comparisons (`> N` / `< N` where `N > 0` on `.width`, `.height`, `.left`, `.top`, `.right`, `.bottom`, `.offsetWidth`, `.clientWidth`) across `extension/*.js`.
  - `gauto` & `app/entrypoint.sh`: `./gauto shot [--out PATH] [--json]` using stdlib `ctypes` (`libX11.so.6`) + `zlib`/`struct` PNG encoder inside the container; online-first `cmd_build` + displaced image GC; `--hide-crash-restore-bubble` flag on Chromium launch.
  - `tests/selftest.py`, `tests/lease_harness.js`, `tests/test_bg_lease.py`, `tests/history_harness.js`, `tests/test_bg_history.py`: Updated semantic collapsed Hub fixture + sub-second VM harnesses.
- **Public Interfaces & Schema Contracts:**
  - CLI `./gauto shot [--out PATH] [--json]`: Captures root window of `:99`, writes atomic PNG to `PATH` (default `~/.local/share/gemini-auto/state/latest_screen.png`), prints path and dimensions (or `{"ok": true, "path": "...", "width": 1280, "height": 800, "bytes": N}` when `--json`). Exits non-zero with clear error if container is not running.
  - CLI `./gauto build`: Records prior `gemini-auto:latest` image ID and whether `gemini-auto` container was `running`; executes `docker build` first; if container was `running`, stops/removes old container and launches new container honoring `control.json` (`mode`, `ttl_sec`, `idle_sec`, `max_tabs`); if old image ID differs from new image ID, executes non-fatal `docker rmi <old_image_id>`.
  - Extension internal message `{ type: 'GAUTO_TRUSTED_EXPAND_SIDENAV' }`: Enqueued on `ui.enqueue(0, ...)` (or `1` so P0 approvals still preempt); evaluates dynamic `getBoundingClientRect()` of the sidenav header / toggle anchor, dispatches CDP `mouseMoved` to reveal hover-gated `button[data-test-id="side-nav-menu-button"]`, then clicks its dynamic center.
- **Non-Functional Budgets:** All Python files `<= 800` lines, cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global`; all `extension/*.js` `<= 800` lines; `./gauto shot` `< 1.0s`; new VM test suites `< 2.0s` each.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Sidenav Already Open` | `<conversations-list>` is connected, not `aria-hidden="true"`, and has `rect.width > 0 && rect.height > 0` (and toggle button is not `aria-expanded="false"`) | Zero click or CDP hover dispatched; open drawer is never toggled closed |
| `Sidenav Collapsed (DOM Clickable)` | App shell ready, `<conversations-list>` missing or zero-box / `aria-expanded="false"`, synthetic click expands it | Expands via synthetic pointer/click sequence; schedules state push |
| `Sidenav Collapsed (Hover-Gated)` | Synthetic click fails or toggle button only mounts on `:hover` in server mode | Dispatches `GAUTO_TRUSTED_EXPAND_SIDENAV`; CDP moves pointer to header anchor rect center, locates revealed menu button rect center, clicks, and verifies expansion |
| `Shot While Container Stopped` | Operator runs `./gauto shot` when `gemini-auto` is not running | Prints clear error to `stderr` (or JSON `{"ok": false, ...}`) and exits with code `1`; zero partial files written |
| `Build Fails Mid-Dockerfile` | `docker build` returns non-zero while container is running | `cmd_build` aborts before stopping the running container; active guard session stays uninterrupted |
| `Build Succeeds (Was Running)` | `docker build` succeeds while `gemini-auto` is `running` | Replaces container, restores `control.json` mode (`guard` or `login`) and parameters, waits for supervisor readiness, and removes displaced old image ID |
| `Build Succeeds (Was Stopped)` | `docker build` succeeds while `gemini-auto` is stopped/absent | Tags new image and removes displaced old image ID without starting a container |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Zero-px Structural Sidenav):** WHEN `pushStateNow` or `ensureSidenavOpen` runs on an authenticated Gemini shell WHILE `<conversations-list>` is absent, `aria-hidden="true"`, or zero-sized (or `side-nav-menu-button` has `aria-expanded="false"`) THE SYSTEM SHALL expand the sidebar without referencing any nonzero pixel-width threshold, and SHALL NOT re-click once `<conversations-list>` has `width > 0 && height > 0`.
- **AC-2 (Hover-Gated Cold-Boot Fallback):** WHEN synthetic DOM expansion leaves the sidebar collapsed in server mode THE SYSTEM SHALL invoke `GAUTO_TRUSTED_EXPAND_SIDENAV` via CDP dynamic bounding-box hover and click to expand the rail without hardcoded coordinates.
- **AC-3 (Mechanical Harness Gate):** IF any `extension/*.js` file contains a nonzero pixel-dimension threshold comparison (such as `.width < 60` or `.width < 160`) THE SYSTEM SHALL fail `ops/harnesscheck.py` with a non-zero exit code.
- **AC-4 (`./gauto shot` Diagnostic Capture):** WHEN `./gauto shot` is invoked against a running container THE SYSTEM SHALL write a valid PNG header and image payload of `:99` to `~/.local/share/gemini-auto/state/latest_screen.png` (or `--out PATH`) atomically and exit `0`.
- **AC-5 (Online Build & Hot-Swap GC):** WHEN `./gauto build` runs against a running container THE SYSTEM SHALL complete `docker build` before stopping the old container, relaunch the container under existing `control.json` parameters, and remove the displaced old image ID if untagged.
- **AC-6 (Service Worker VM Suites):** WHEN `python3 -m unittest discover -s tests -p "test_*.py"` runs THE SYSTEM SHALL execute isolated Node VM regression suites for `bg_pool.js`, `bg_lease.js`, and `bg_history.js`, covering idempotency, capacity limits, active-session deletion guards, and error propagation.

## 7. Testing Decisions & Seams

- **Public Seams:**
  - `ops/harnesscheck.py` CLI/function boundary for mechanical banned-pixel-threshold detection.
  - `window.__GAA_INSTANCE__` + `self.GautoUI.createForegroundUI` in `tests/notifier_harness.js` (and `tests/selftest.py` full Chromium E2E) for structural + hover-gated sidenav healing.
  - `gauto` Python CLI functions (`cmd_shot`, `cmd_build`) tested via `unittest` boundary mocks + live container verification.
  - `self.GautoLease.createLeaseController` (`tests/lease_harness.js`) and `self.GautoHistory.createHistoryController` (`tests/history_harness.js`) public RPC/lifecycle interfaces with boundary-only `chrome.*` and `ctx` fakes.
- **Behavioral Test Focus:** Assert observable RPC responses, tab mutations, CDP mouse packet sequences, PNG file output, and Docker command ordering without coupling to private helper names.
- **Prior Art:** `tests/pool_harness.js`, `tests/notifier_harness.js`, `tests/test_diag_store_cli.py`, and `tests/selftest.py`.
