# Cross-Account Task Session Control Plane (`gtask`)

> **Status:** Historical Record / Superseded (point-in-time control-plane spec; references retired path `skill/gtask/SKILL.md`, replaced by `skill/norn/`).

## 1. Problem & Release Scope

- **Problem Statement:** Today, `gemini-auto` exposes browser **Worker Lease** control only through `gswarm`, which couples every delegated session to a host Git repository, worktree branches, and test-verification loops. A user operating a primary Gemini Task cannot dispatch general non-Git tasks across one or more **Account Sandbox** instances, attach to manually opened **Chat Record** conversations to inspect or steer them, or manage multiple concurrent **Task Session** handles from a single interface.
- **Solution & Release Boundary:** Deliver a standalone, Git-agnostic host CLI (`gtask`), its backing `task/` package, a minimal extension/bridge attach capability (`POST /v1/leases/attach`), and a thin `@gtask` user skill (`skill/gtask/SKILL.md`). This release supports single-sandbox closed-loop operation by default and seamless multi-sandbox routing (`-a <name>` or `--auto`), spawning new **Task Session** instances, attaching existing **Chat Record** URLs/IDs, asynchronous fan-out, on-demand `read`/`wait`/`send`/`stop`/`rm`, idle slot reclamation, and structured failure/halt reporting.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT modify, refactor, or break existing `gswarm` CLI behavior, `swarm/orchestrator.py` Git worktree flows, or existing `gswarm` test suites.
- DO NOT build Phase 2 autonomous 24x7 daemons, cron/systemd timers, automatic **Supervisor Session** schedulers, or external alert integrations (`astrbot`, email, webhooks) in this release.
- DO NOT introduce `--readonly` attach modes or runtime caller-identity self-loop locks (`ADR-007`).
- DO NOT bypass disabled safety confirmation cards (`card_skipped`), Google sign-in prompts (`auth_required`), or `/sorry` CAPTCHAs (`captcha_challenge`).
- DO NOT add `/u/N` multi-account URL routing (`ADR-006`) or mount host Git repositories into the browser container (`ADR-003`).

## 3. User Stories

1. As a user operating a primary Gemini Task, I want to check all registered **Account Sandbox** statuses and free **Worker Lease** slots in one command, so that I know which sandbox can accept work.
2. As a user, I want to spawn one or more **Task Session** instances asynchronously (defaulting to `default_account`, targeting `-a <name>`, or picking the least-loaded online sandbox via `--auto`), so that I can fan out research or long-running tasks in parallel without blocking.
3. As a user, I want to attach an existing **Chat Record** (by `chat_url` or `chat_id`) into a managed **Task Session**, so that my primary Gemini Task can read its latest output and send follow-up steering messages.
4. As a user, I want to wait for one or more **Task Session** instances to finish their current turn, read their latest responses, send follow-ups (including escalating difficulty to `hard` / `Carbon` or interrupting), and stop or release sessions explicitly, so that I can supervise multiple tasks from one window.
5. As a user with limited browser slots (`MAX_WORKER_LEASES = 5` per sandbox), I want completed **Task Session** leases to stay alive for follow-up turns but reclaim automatically after an idle window (default 2 hours) without deleting the cloud **Chat Record**, so that forgotten sessions never starve the sandbox.
6. As a user operating a Gemini Task conversation, I want a concise `@gtask` skill documenting the `gtask` workflow, so that I can direct multi-session work in natural language without repeating CLI flags.

## 4. Architecture & Contract Decisions

### Owning Slice & Reused Modules

- **New host slice:**
  - `gtask` (executable Python entrypoint, symlinked to `~/.local/bin/gtask`)
  - `task/store.py`: `flock`-protected atomic JSON registry at `<GAUTO_ROOT>/tasks.json` mapping short task IDs (`t_<6hex>`) to `(account, lease_id, chat_url, title, difficulty, status, steer_count, max_steers, created_at, updated_at, last_activity_at, idle_timeout_sec)`.
  - `task/router.py`: Multi-sandbox health/slot aggregator and target selector (`-a <name>` > `--auto` least-loaded `auth_state == OK` online sandbox > `default_account`).
  - `task/service.py`: Command orchestration (`accounts`, `new`, `attach`, `ls`, `read`, `wait`, `send`, `stop`, `rm`, `prune`) enforcing finite-autonomy steer/retry budgets and structured error/halt payloads.
  - `skill/gtask/SKILL.md`: Thin user-facing skill for human-operated Gemini Tasks.
- **Reused modules (do not reinvent):**
  - `account_ctx.py`: Unified **Account Sandbox** discovery, `default_account` resolution, `status.json` reading, and `sock_path` lookup.
  - `swarm/lease_client.py`: Reuse `UnixLeaseClient` (extending it with `list_leases()` and `attach_lease(chat_url, request_id="")`, keeping all existing method signatures backward-compatible for `gswarm`).
- **Minimal container/bridge extension:**
  - `app/bridge.py`: Add route `POST /v1/leases/attach` -> `_require_ws_and_env(wake=True)` -> `_call_idempotent("attach:<rid>", "attach_lease", body)`.
  - `extension/bg_lease.js`: Add `attachLease(payload, opts)` (validating canonical `https://gemini.google.com/app/<id>` path, claiming an existing passive tab or opening a tab at that URL, waiting for composer readiness without toggling Task mode, setting `turnSeq: 0` and `sawTurnActivity: true` so `serializeLease` immediately exposes `latest_response`, and returning `409 ERR_ALREADY_LEASED` with `existing_lease_id` if already leased). Track `lastActivityAt` on each lease and sweep completed/idle leases exceeding `idle_timeout_sec` (default `7200`s).

### Public Interfaces & Schema Contracts

- **Host CLI (`gtask`, all commands support `--json`):**
  - `gtask accounts` — Lists all registered **Account Sandbox** instances with `running`, `auth_state`, `signed_in_account`, `active_leases`, `free_slots` (`5 - active_leases`), and `recent_halt_reason`.
  - `gtask new [-a <name> | --auto] [-d simple|standard|hard] [-t <title>] [--max-steers N] [--idle 2h] <prompt>` — Wakes target sandbox, creates a **Worker Lease**, persists a **Task Session** in `tasks.json`, and returns immediately with `task_id`, `account`, `lease_id`, `chat_url`, `status`.
  - `gtask attach [-a <name>] [--max-steers N] [--idle 2h] <chat_url_or_id>` — Normalizes `<chat_url_or_id>` to `https://gemini.google.com/app/<id>`, calls `POST /v1/leases/attach`, persists a **Task Session**, and returns `task_id`, `account`, `lease_id`, `chat_url`, `status`, and current `latest_response` preview.
  - `gtask ls [-a <name>] [--all]` — Lists active **Task Session** records reconciled against live `GET /v1/leases` (add `--all` to include `RELEASED`/`HALTED` records).
  - `gtask read <task_id> [--full]` — Fetches live `GET /v1/leases/<lease_id>`, updates `tasks.json`, and returns status, `turn_seq`, `approvals`, `chat_url`, `latest_response` (bounded preview by default; full text with `--full`), and any halt/diagnostic anomaly (`card_skipped`, `auth_required`, `captcha_challenge`).
  - `gtask wait <task_id> [<task_id> ...] [--timeout 10m] [--any]` — Polls target session(s) until `TURN_COMPLETED`, `HALTED` (`AUTH_REQUIRED` / `CAPTCHA_HALT` / `TAB_CLOSED` / `CARD_BLOCKED`), or timeout.
  - `gtask send <task_id> [-d simple|standard|hard] [--interrupt] [-t <title>] <message>` — Checks `steer_count < max_steers`, sends next turn via `POST /v1/leases/<lease_id>/send`, increments `steer_count`, and returns asynchronously.
  - `gtask stop <task_id>` — Calls `POST /v1/leases/<lease_id>/stop` to halt generation without releasing the slot.
  - `gtask rm <task_id> [--keep-record]` — Calls `DELETE /v1/leases/<lease_id>` to close the browser tab and free the slot, marking the **Task Session** `RELEASED` (preserving `chat_url` in cloud history).
  - `gtask prune [--idle 2h]` — Reclaims any idle completed **Task Session** leases exceeding their idle window across all online sandboxes.

- **Bridge Attach RPC (`POST /v1/leases/attach`):**
  - Request: `{"chat_url": "https://gemini.google.com/app/<id>", "idle_timeout_sec": 7200, "request_id": "<optional-uuid>"}`
  - Success (`201`): `{"ok": true, "lease_id": "ls_...", "target_id": "<tab_id>", "chat_url": "https://gemini.google.com/app/<id>", "title": "...", "status": "TURN_COMPLETED|RUNNING", "latest_response": "..."}`
  - Duplicate (`409`): `{"ok": false, "error": {"code": "ERR_ALREADY_LEASED", "message": "...", "existing_lease_id": "ls_..."}}`

### Non-Functional Budgets

- **Code hygiene (`AGENTS.md`):** Python functions cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, `<= 800` lines/file, zero `global` statements; `extension/bg_lease.js` `<= 800` lines and zero bilingual regexes (`ADR-001`).
- **Concurrency & persistence:** `tasks.json` uses POSIX `flock` + temp-file atomic rename (mirroring `history/store.py`); `POST /v1/leases` and `POST /v1/leases/attach` pass client-generated `request_id` for idempotent retry safety.
- **Guardrails:** Default `max_steers = 5` (configurable per session, hard-capped on `send` unless explicitly raised); default `idle_timeout_sec = 7200` (2h); never leak cookies, tokens, or `.env` contents in CLI output.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / Idle` | No registered **Task Session** records or zero active leases | `gtask ls` returns `[]` (`--json`) or a clean empty-state line; exit code `0`. |
| `In-Flight / Concurrency` | Concurrent `gtask` processes updating `tasks.json`, or duplicate `attach` on an already-leased `chat_url` | `tasks.json` serializes writes via `flock`; duplicate `attach` receives `409 ERR_ALREADY_LEASED` with `existing_lease_id` and `gtask attach` re-links/returns the existing **Task Session** without opening a second tab. |
| `Success (Spawn & Attach)` | Valid prompt or canonical `/app/<id>` target on a healthy sandbox with `< 5` leases | Allocates **Worker Lease**, writes `ACTIVE` **Task Session** to `tasks.json`, returns immediately with `task_id`, `account`, `lease_id`, `chat_url`; exit code `0`. |
| `Validation Failure` | Empty prompt, non-`/app/<id>` URL (including `/u/N/app/...` or external domain), unknown `task_id`, invalid difficulty, or mutually exclusive `-a` + `--auto` | Rejected at CLI/bridge boundary with `400` / exit code `2` and structured error code (`ERR_INVALID_CHAT_URL`, `ERR_UNKNOWN_TASK`, `ERR_INVALID_ARGS`); zero partial writes to `tasks.json` and zero browser tabs opened. |
| `Safety / Auth / Captcha Halt` | Target sandbox enters `AUTH_REQUIRED` or `CAPTCHA_HALT`, or target chat emits `card_skipped (button_disabled)` | Never retries or bypasses; `gtask read`/`wait` marks session `HALTED`, returns halt reason, `chat_url`, and sandbox noVNC port (`vnc_port`) for human intervention; `gtask new`/`send` fails fast with `503 ERR_AUTH_REQUIRED` or `503 ERR_CAPTCHA_HALT`. |
| `Steer Budget Exhausted` | `gtask send` called when `steer_count >= max_steers` | Rejects dispatch with `ERR_STEER_BUDGET_EXCEEDED` (exit code `3`), surfaces current `steer_count`/`max_steers` and `chat_url`, leaving browser state unchanged. |
| `Capacity & Dependency Failure` | Target sandbox offline (`supervisor.sock` missing/unreachable), `MAX_WORKER_LEASES = 5` reached (`429 ERR_LEASE_CAPACITY`), or `--auto` finds zero eligible sandboxes | Fails cleanly with structured error (`ERR_SUPERVISOR_OFFLINE`, `ERR_LEASE_CAPACITY`, `ERR_NO_ELIGIBLE_SANDBOX`) and actionable hint (which sandbox to start or which leases to `rm`/`prune`); zero partial records written. |
| `Stale / Reclaimed Lease` | Container restarted (`chrome.storage.session` cleared), browser tab manually closed (`TAB_CLOSED`), or idle timeout (`2h`) reclaimed the lease | `gtask ls`/`read`/`send` reconciles against `GET /v1/leases`, transitions local record to `RELEASED` (preserving `chat_url`), and informs caller it can be re-attached via `gtask attach <chat_url>`. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Default Single-Sandbox Spawn):** WHEN a user runs `gtask new "Summarize X"` WHILE `default_account` is online with `auth_state == OK` and `< 5` active leases THE SYSTEM SHALL create a **Worker Lease** on `default_account`, persist a **Task Session** in `tasks.json`, and return `task_id`, `account`, `lease_id`, and `chat_url` asynchronously without blocking for turn completion.
- **AC-2 (Cross-Account Auto Routing):** WHEN a user runs `gtask new --auto "Task Y"` WHILE multiple **Account Sandbox** instances are online THE SYSTEM SHALL select the online `auth_state == OK` sandbox with the fewest active leases (skipping stopped, full, `AUTH_REQUIRED`, or `CAPTCHA_HALT` sandboxes) and create the **Task Session** there.
- **AC-3 (Attach Existing Chat Record):** WHEN a user runs `gtask attach -a pro01 <chat_url_or_id>` WHILE `<chat_url_or_id>` resolves to a canonical `/app/<id>` path THE SYSTEM SHALL attach a **Worker Lease** to that conversation without creating a new chat, persist the **Task Session**, and return the conversation's current `latest_response` immediately on `gtask read <task_id>`.
- **AC-4 (Attach URL Validation):** IF a user passes a non-canonical URL (such as `/u/1/app/<id>` or a non-Gemini host) to `gtask attach` or `POST /v1/leases/attach` THE SYSTEM SHALL reject the request with `ERR_INVALID_CHAT_URL` and open zero browser tabs.
- **AC-5 (Multi-Session Wait & Steer):** WHEN a user runs `gtask wait <id1> <id2>` followed by `gtask send <id1> -d hard "Refine section 2"` WHILE both sessions are active THE SYSTEM SHALL block until both reach a terminal turn state (`TURN_COMPLETED` or `HALTED`), then dispatch the follow-up on `<id1>` with `difficulty=hard` and increment `steer_count`.
- **AC-6 (Finite-Autonomy Circuit Breaker):** IF `gtask send <task_id>` is invoked WHILE `steer_count >= max_steers` THE SYSTEM SHALL reject the send with `ERR_STEER_BUDGET_EXCEEDED` and leave the remote **Worker Lease** untouched.
- **AC-7 (Safety & Auth Halt Surfacing):** WHEN a managed **Task Session** encounters `AUTH_REQUIRED`, `CAPTCHA_HALT`, or a `card_skipped` diagnostic anomaly WHILE `gtask wait` or `gtask read` inspects it THE SYSTEM SHALL transition the session to `HALTED`, exit non-zero on `wait`, and output the halt reason, `chat_url`, and sandbox `vnc_port` without attempting to bypass the block.
- **AC-8 (Idle Reclamation & Clean Release):** WHEN a completed **Task Session** remains idle beyond `idle_timeout_sec` (or when `gtask rm <task_id>` / `gtask prune` runs) THE SYSTEM SHALL release the browser **Worker Lease** tab to free the slot, mark the **Task Session** `RELEASED` in `tasks.json`, and preserve the `chat_url` for future re-attachment.

## 7. Testing Decisions & Seams

- **Public Seams:**
  1. **Host CLI & Store Seam (`tests/test_gtask_cli.py`):** Invoke `gtask` subcommands end-to-end against temporary `GAUTO_ROOT` directories with multiple simulated **Account Sandbox** Unix sockets (`FakeBridgeServer`), verifying `accounts`, `new`, `attach`, `--auto` routing, `ls` reconciliation, `read`, `wait`, `send` budget enforcement, `stop`, `rm`, `prune`, and `flock` concurrency without mocking internal `task/*` helpers.
  2. **Bridge HTTP-to-WS Contract Seam (`tests/test_bridge_rpc.py`):** Extend the existing Unix-socket + loopback-WS test suite to verify `POST /v1/leases/attach` routing, `request_id` idempotency coalescing, `wake=True`, and error passthrough (`400`, `409`, `503`).
  3. **Extension Service Worker Seam (`tests/lease_harness.js`):** Extend the existing Node VM harness to verify `attach_lease` (canonical `/app/<id>` validation, passive-tab promotion vs. new tab creation, immediate `latest_response` serialization at `turnSeq: 0`, `409 ERR_ALREADY_LEASED` duplicate guard) and idle-timeout lease reclamation.
  4. **Repository Determinism Gate (`./ops/verify-harness.sh`):** Verify AST complexity/nesting/param limits, zero `global`, JS line budget (`<= 800L`), `node --check`, and banned-regex compliance.
- **Behavioral Test Focus:** Test strictly through the CLI, HTTP Unix-socket, and `handleRpc` public boundaries; assert persisted `tasks.json` state, exit codes, and JSON payloads rather than internal call order.
- **Prior Art:** Mirror `tests/test_history_cli.py` (CLI + `flock` store), `tests/test_account_ctx.py` (multi-sandbox fixtures), `tests/test_bridge_rpc.py` (Unix-socket bridge RPC), and `tests/lease_harness.js` (Service Worker lease VM tests).
