# Multi-Account Sandboxes for `gemini-auto`

## 1. Problem & Release Scope

- **Problem Statement:** `gemini-auto` was built around a singleton container (`gemini-auto`) and a single `~/.local/share/gemini-auto/` directory tree. Switching between multiple Google accounts either required logging out and back in over noVNC or relying on fragile `/u/N/app` multi-login URLs (`--authuser`), which couple browser cookies, suffer from `/u/N` index drift on re-authentication, mix `ghistory` archives and guard logs across accounts, and prevent watching multiple accounts concurrently. Users also had no at-a-glance visibility into which Google account was actually signed in inside a running container.
- **Solution & Release Boundary:** Elevate **Account Sandbox** to a first-class, fully isolated runtime unit across `gauto`, `gswarm`, and `ghistory` (`ADR-006`). Each named **Account Sandbox** owns its own host directory (`~/.local/share/gemini-auto/accounts/<name>/`), its own Docker container (`gemini-auto-<name>`), and its own non-conflicting noVNC port. Multiple **Account Sandbox** containers can run concurrently without mutual exclusion. This release delivers:
  1. Shared host-side account resolution (`account_ctx.py`) reused by `gauto`, `gswarm`, and `ghistory`.
  2. `gauto account {add,ls,use,rm}` lifecycle commands, `-a/--account <name>` targeting, multi-sandbox `gauto status` overview (default when `-a` is omitted), and `--all` batch operations for `start`, `stop`, `reload`, plus multi-container hot-swap in `gauto build`.
  3. Read-only extraction of the signed-in Google account display name from the **Pinned `/app` Hub** into `status.json`, surfaced in `gauto status` and `gauto account ls`.
  4. Full removal of the tactical `--authuser` / `/u/N` multi-login routing code across `gauto`, `app/bridge.py`, and `extension/*.js`, and zero legacy singleton-directory runtime fallbacks.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Retain legacy singleton directory fallbacks (`~/.local/share/gemini-auto/{profile,state,history}`) or maintain compatibility symlinks for old `supervisor.sock` paths. (Pre-cutover archiving of existing host `state/` and `history/` is an operational one-off step, not runtime fallback code.)
- DO NOT: Keep `--authuser` CLI flags or `/u/\d+` URL-prefix routing branches in `gauto`, `app/bridge.py`, or `extension/*.js`.
- DO NOT: Support single-container profile hot-swapping or forced mutual-exclusion account switching (`account use` never stops other running sandboxes).
- DO NOT: Span a single `gswarm` run or a single `ghistory` operation across multiple **Account Sandbox** instances simultaneously; each invocation targets one resolved **Account Sandbox**.
- DO NOT: Store Google credentials, cookies, or full email addresses in `account.json` or `config.json`, or automate `accounts.google.com` sign-in forms (`AGENTS.md` login safety invariant).
- DO NOT: Modify internal `swarm/{git_ops,lease_client,integrate,preflight}.py` or `history/{client,store,planner,runner}.py` business logic beyond passing resolved paths from CLI/orchestrator entrypoints.

## 3. User Stories

1. As a multi-account Gemini user, I want to add and run multiple named **Account Sandbox** containers concurrently, so that pending approvals on all my active Google accounts are auto-approved without manual switching.
2. As an operator checking daemon health, I want `gauto status` (without `-a`) to display a single overview table of all **Account Sandbox** instances—including their container status, guard mode, auth state, active **Worker Lease** count, and actual signed-in Google display name—so that I immediately spot standby timeouts, expired logins, or wrong-account sign-ins.
3. As a user running `gswarm` or `ghistory`, I want `-a/--account <name>` and `GAUTO_ACCOUNT` to resolve the same default **Account Sandbox** as `gauto`, so that worker leases and chat history archives stay isolated per account without manually passing `--sock` or `--data-dir`.
4. As a user retiring an account, I want `gauto account rm <name>` to refuse deletion if the container is running, has active **Worker Lease** slots, or lacks `--yes`, so that I cannot accidentally destroy an active session or lose local archives.

## 4. Architecture & Contract Decisions

### Owning Slice & Reused Modules

- **New shared host module (`account_ctx.py`):** Owns `AccountContext` dataclass, global registry (`config.json`), account metadata (`account.json`), name validation, port allocation, and resolution order. Zero module-level mutable globals; Python complexity `<= 15`, params `<= 5`, `<= 800` lines/file.
- **`gauto`:** Refactored to accept `AccountContext` per operation instead of module-level `CONTAINER_NAME` / `DATA_DIR` / `PROFILE_DIR` / `STATE_DIR` constants. Reuses existing `app/diag_store.py`, Docker lifecycle helpers, and `x11_shot.py`.
- **`gswarm` & `swarm/orchestrator.py`:** Add `-a/--account` to `gswarm` common parser; when `--sock` / `GSWARM_SOCK` / `GSWARM_STATE_DIR` are not explicitly overridden, resolve `state_root` (`accounts/<name>`) and `sock_path` (`accounts/<name>/state/supervisor.sock`) via `account_ctx`.
- **`ghistory`:** Add `-a/--account` to `ghistory` parser; when `--sock` / `--data-dir` are not explicitly overridden, resolve `sock_path` (`accounts/<name>/state/supervisor.sock`) and `data_dir` (`accounts/<name>/history`) via `account_ctx`.
- **`extension/*.js` & `app/bridge.py`:** Revert `/u/N` routing and `authuser` plumbing from `background.js`, `bg_pool.js`, `bg_lease.js`, `bg_history.js`, `content_main.js`, `content_history.js`, and `app/bridge.py`; bump `extension/manifest.json` version (`4.0.3` -> `4.0.4`). Add read-only `signed_in_account` extraction on the **Pinned `/app` Hub** in `content_main.js` -> `bg_pool.js` summary -> `app/bridge.py` `status.json`.

### Public Interfaces & Schema Contracts

- **Host Directory Layout (strictly under `GAUTO_ROOT`, default `~/.local/share/gemini-auto`):**
  ```text
  <GAUTO_ROOT>/
  ├── config.json
  └── accounts/
      └── <name>/
          ├── account.json
          ├── profile/        # container /data/profile
          ├── state/          # container /data/state (status.json, control.json, events.jsonl, diagnostics.jsonl, supervisor.sock)
          ├── home/           # container /data/home
          ├── history/        # ghistory Host History Index, Export Archive, Trash Backup
          └── swarms/         # gswarm per-account run metadata
  ```
- **Account Name & Container Contract:**
  - Valid `<name>`: `^[a-z0-9][a-z0-9_-]{0,31}$` (lowercased, max 32 chars, safe for filesystem paths and Docker container names).
  - Container name: `gemini-auto-<name>`.
  - Container bind mount: `<GAUTO_ROOT>/accounts/<name>:/data` (RW), plus existing read-only `app/ -> /opt/gauto:ro` and `extension/ -> /opt/gauto-ext:ro`.
- **Persistence Schemas (atomic write via `.tmp` + `os.replace`):**
  - `config.json`: `{"version": 1, "default_account": "<name>" | null}`
  - `account.json`: `{"name": "<name>", "vnc_port": 6080, "created_at": "<ISO-8601 UTC>", "note": ""}`
    - Auto-allocated `vnc_port` picks the lowest unused integer `>= 6080` across all existing `account.json` entries (overridable via `gauto account add <name> --port <N>`).
  - `status.json` addition: `"signed_in_account": "<display name>" | null` (truncated `<= 60` chars, read-only display label extracted from the **Pinned `/app` Hub** account profile button/avatar `aria-label` or sidebar account footer; `null` when signed out or unavailable; `authuser` field removed).
- **Unified Account Resolution Precedence (shared across `gauto`, `gswarm`, `ghistory`):**
  1. Explicit CLI `-a / --account <name>`
  2. Environment variable `GAUTO_ACCOUNT`
  3. `config.json` -> `default_account`
  - Explicit `--sock` / `--data-dir` (in `ghistory`) and `--sock` / `GSWARM_SOCK` / `GSWARM_STATE_DIR` (in `gswarm`) continue to take precedence over `AccountContext` paths for testability and ad-hoc overrides.
- **CLI Surface (`gauto`):**
  - Global/subcommand flag: `-a, --account <name>`.
  - `gauto account add <name> [--port N] [--note TEXT] [--no-login]`: creates **Account Sandbox**, sets as `default_account` if none exists, and launches `login` (noVNC) unless `--no-login` is passed.
  - `gauto account ls [--json]`: lists all **Account Sandbox** entries with default marker (`*`), container state, guard mode, auth state, active **Worker Lease** count, `vnc_port`, and `signed_in_account`.
  - `gauto account use <name>`: validates `<name>` exists and updates `config.json` `default_account` without stopping or pausing any running container.
  - `gauto account rm <name> --yes`: removes container (if stopped) and deletes `accounts/<name>/`; if `<name>` was `default_account`, reassigns `default_account` to the first remaining account or `null`.
  - `gauto status [-a <name>] [--json]`: without `-a`, renders multi-sandbox overview across all registered accounts; with `-a <name>`, renders the existing detailed single-sandbox view (timers, counters, tabs, recent anomalies).
  - `gauto start|stop|reload [-a <name> | --all]`: without `-a` or `--all`, targets the resolved default **Account Sandbox**; with `--all`, applies to every registered **Account Sandbox** (and `gauto build` hot-swaps every currently running **Account Sandbox** container).
  - `gauto login|logs|stats|shot [-a <name>]`: targets the resolved **Account Sandbox** (default if `-a` omitted).

### Non-Functional Budgets

- **Isolation & Concurrency:** Each **Account Sandbox** has an independent Unix socket (`0600`) and host data directory; concurrent `gauto` / `gswarm` / `ghistory` calls targeting different sandboxes never contend on locks or ports.
- **Privacy:** `signed_in_account` stores only the visible display label (`<= 60` chars), never raw cookies, session tokens, or passwords.
- **Code & Harness Budget:** Every modified/added Python and JS file remains `<= 800` lines, passes `ops/harnesscheck.py` (AST complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global` statements, JS syntax, and manifest version bump rule).

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / No Accounts` | Zero entries under `accounts/` | `gauto account ls` and `gauto status` exit `0` with a clear empty-state message prompting `gauto account add <name>` (or `[]` with `--json`); commands requiring a target sandbox (`start`, `login`, `logs`, `gswarm`, `ghistory` without explicit `--sock`) exit non-zero with `ERR_NO_ACCOUNT` guidance. |
| `Invalid Account Name` | `<name>` fails `^[a-z0-9][a-z0-9_-]{0,31}$` | Reject immediately before any filesystem or Docker call; exit non-zero with clear naming rule; zero partial writes. |
| `Duplicate Account` | `gauto account add <name>` when `accounts/<name>/` already exists | Reject with non-zero exit (`Account already exists: <name>`); existing `account.json` and profile remain untouched. |
| `Unknown Account` | `-a <name>`, `GAUTO_ACCOUNT`, `account use <name>`, or `account rm <name>` references unregistered account | Reject with non-zero exit listing available **Account Sandbox** names; zero state mutation. |
| `Port Conflict` | `account add --port N` or `start/login --port N` collides with another registered account's `vnc_port` | Reject at boundary with non-zero exit naming the conflicting account; zero partial directory creation or container start. |
| `Mutually Exclusive Flags` | Passing both `-a <name>` and `--all` to `start`, `stop`, or `reload` | Reject at CLI argument validation with non-zero exit; no containers touched. |
| `Unsafe Removal Blocked` | `account rm <name>` without `--yes`, or while container is running/paused, or while `active_leases > 0` | Reject with non-zero exit stating the exact blocker (`--yes required`, `container is running — run gauto stop -a <name> --kill first`, or `active worker leases > 0`); directory and container remain untouched. |
| `Multi-Account Partial Failure` | One sandbox fails during `start --all`, `stop --all`, `reload --all`, or `build` hot-swap | Continue processing remaining sandboxes, report per-account success/error summary, and exit non-zero if any sandbox failed. |
| `Signed-In Account Unavailable` | Hub page is signed out (`AUTH_REQUIRED`), still loading, or DOM lacks profile label | `status.json` records `"signed_in_account": null`; CLI displays `-` without failing or throwing in content script. |
| `Container / Bridge Down` | Target sandbox container is stopped or `supervisor.sock` unreachable | `gauto status` reports `STOPPED` with last known metadata; `gswarm`/`ghistory` surface existing connection error pointing to the target account's socket path. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Account Creation & Isolation):** WHEN `gauto account add alpha --no-login` and `gauto account add beta --no-login` are executed on an empty `GAUTO_ROOT` THE SYSTEM SHALL create distinct directories `accounts/alpha/` and `accounts/beta/`, assign distinct `vnc_port` values (`6080` and `6081`), set `default_account` to `"alpha"`, and target distinct container names `gemini-auto-alpha` and `gemini-auto-beta`.
- **AC-2 (Default Resolution Precedence):** WHEN `config.json` has `default_account="alpha"`, `GAUTO_ACCOUNT="beta"`, and CLI passes `-a gamma` THE SYSTEM SHALL resolve `"gamma"`; WHEN `-a` is omitted THE SYSTEM SHALL resolve `"beta"`; WHEN both `-a` and `GAUTO_ACCOUNT` are unset THE SYSTEM SHALL resolve `"alpha"`.
- **AC-3 (Non-Destructive Default Switch):** WHEN `gauto account use beta` is executed WHILE `gemini-auto-alpha` is running THE SYSTEM SHALL update `config.json` `default_account` to `"beta"` AND leave `gemini-auto-alpha` running without invoking `docker stop` or `docker pause`.
- **AC-4 (Default Status Overview vs Single Detail):** WHEN `gauto status` is executed without `-a` WHILE multiple **Account Sandbox** entries exist THE SYSTEM SHALL display a summary row for every registered **Account Sandbox** including its `signed_in_account` value; WHEN `gauto status -a alpha` is executed THE SYSTEM SHALL display the detailed single-sandbox view for `alpha`.
- **AC-5 (Batch Lifecycle & Build Hot-Swap):** WHEN `gauto start --all` or `gauto stop --all` is executed THE SYSTEM SHALL invoke start/stop on every registered **Account Sandbox**; WHEN `gauto build` completes WHILE `gemini-auto-alpha` and `gemini-auto-beta` are running THE SYSTEM SHALL hot-swap both containers to the new image preserving each container's `control.json` mode.
- **AC-6 (Removal Guardrails):** IF `gauto account rm alpha` is executed without `--yes`, OR WHILE `gemini-auto-alpha` is running/paused, OR WHILE `alpha`'s `status.json` reports `active_leases > 0` THE SYSTEM SHALL reject with non-zero exit AND leave `accounts/alpha/` intact; WHEN `gemini-auto-alpha` is stopped with `active_leases == 0` AND `--yes` is passed THE SYSTEM SHALL remove `accounts/alpha/` and update `default_account` if it pointed to `alpha`.
- **AC-7 (No `/u/N` or `--authuser` Debt):** WHEN `extension/*.js`, `app/bridge.py`, and `gauto` are inspected THE SYSTEM SHALL contain zero `--authuser` CLI arguments, zero `authuser` control/status fields, and zero `/u/\d+` URL-prefix routing branches, operating exclusively on canonical `/app` paths.
- **AC-8 (Signed-In Account Readout):** WHEN the **Pinned `/app` Hub** renders a signed-in Google account profile label THE SYSTEM SHALL report `signed_in_account` (trimmed, `<= 60` chars) in `bg_pool.js` summary -> `app/bridge.py` `status.json` -> `gauto status` and `gauto account ls`; WHEN signed out THE SYSTEM SHALL report `null`.
- **AC-9 (`gswarm` & `ghistory` Unified Resolution):** WHEN `ghistory` or `gswarm` is invoked with `-a beta` (or `GAUTO_ACCOUNT=beta` or `default_account="beta"`) without explicit `--sock`/`--data-dir` overrides THE SYSTEM SHALL target `accounts/beta/state/supervisor.sock` (and `accounts/beta/history` for `ghistory`, `accounts/beta/swarms` for `gswarm`); WHEN explicit `--sock` or `--data-dir` is passed THE SYSTEM SHALL honor the explicit override.
- **AC-10 (Harness & Regression Gate):** WHEN `./ops/verify-harness.sh` and `python3 -m unittest discover -s tests -p "test_*.py"` are executed THE SYSTEM SHALL pass all existing and newly added multi-account tests with exit code `0`.

## 7. Testing Decisions & Seams

- **Public Seams:**
  1. **`account_ctx.py` & `gauto` CLI seam (`subprocess` / `cmd_*` with stubbed `docker` runner and temp `GAUTO_ROOT`):** Verifies `account add/ls/use/rm`, port allocation, conflict/guardrail rejections, resolution precedence, multi-sandbox `status` overview, `--all` batch operations, and multi-container `build` hot-swap without requiring live Docker.
  2. **`gswarm` & `ghistory` CLI entrypoint seam (temp `GAUTO_ROOT` + mock Unix socket):** Verifies `-a` / `GAUTO_ACCOUNT` / `default_account` path resolution alongside explicit `--sock` / `--data-dir` override precedence.
  3. **Extension Service Worker & Content VM seam (`tests/pool_harness.js` + `tests/test_bridge_rpc.py`):** Verifies `signed_in_account` propagation from content report -> `bg_pool.buildSummary()` -> `app/bridge.py` `status.json`, and verifies canonical `/app`-only routing after `/u/N` removal.
  4. **Harness static gate seam (`ops/harnesscheck.py` via `tests/test_harness_gates.py`):** Verifies file line budgets (`<= 800`), Python AST complexity/param/zero-global limits, JS syntax, and `extension/manifest.json` version bump (`4.0.4`).
- **Behavioral Test Focus:** Test through public CLI arguments, filesystem artifacts (`config.json`, `account.json`, `control.json`, `status.json`), and bridge/SW message contracts; do not mock internal helpers inside `account_ctx.py` or `bg_pool.js`.
- **Prior Art:** Mirror `tests/test_diag_store_cli.py` (for `gauto` CLI & `build` hot-swap tests), `tests/test_bridge_rpc.py` (for `bridge.py` WebSocket + `status.json` contracts), `tests/test_bg_pool.py` / `tests/pool_harness.js` (for Service Worker summary behavior), `tests/test_history_cli.py`, and `tests/test_gswarm_git.py`.
