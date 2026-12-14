# Gemini History Manager (`ghistory`)

## 1. Problem & Release Scope

- **Problem Statement:** The user's Debian `gemini-auto` Chromium container maintains a persistent Google Gemini session, but currently exposes no structured way to enumerate all historical conversations beyond the initial 20-item sidebar slice, export full conversation transcripts locally for inspection or information extraction, or safely batch-delete unwanted conversations without manually clicking through noVNC or risking active `guard`/`gswarm` sessions.
- **Solution & Release Boundary:** Deliver an integrated history management slice inside `gemini-auto` consisting of:
  1. Browser-side isolated-world primitives (`list`, `export`, `delete`) running in a dedicated single-concurrency **History Worker Tab** inside `gauto-ext` and exposed via `app/bridge.py` over `supervisor.sock` (`/v1/history/*`).
  2. A host-side `./ghistory` CLI and `history/` Python package supporting `list`, `export`, `plan` (pure local filtering), and `delete` with human-readable summaries by default and `--json` machine-readable output for AI agents via `devctl`.
  3. An incrementally synced host archive under `~/.local/share/gemini-auto/history/` storing the **History Index**, dual-format **Export Archive** (JSON + Markdown), and pre-deletion **Trash Backup**, guarded by **Active Session Guard**, `dry-run` default, rate limiting, and failure circuit breakers.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT expose `--remote-debugging-port` CDP on the `gemini-auto` container, inject `MAIN`-world scripts, or replay private `batchexecute` RPC tokens (`ADR-001`, `ADR-004`).
- DO NOT cover Gems (`/gem/...`), temporary/incognito chats, conversation renaming, bulk pinning, editing historical messages, share-link management, or downloading binary attachments/generated images in v1.
- DO NOT place semantic analysis, LLM classification, or bilingual text-matching regexes inside `extension/*.js`; all complex extraction and filtering operate locally on exported files.
- DO NOT modify existing `/v1/leases/*` contracts, **Pinned `/app` Hub** discovery, **Passive Guard Tab** LRU rotation, or P0 confirmation-card auto-approval priority.
- DO NOT mount host Git repositories into the `gemini-auto` container (`ADR-003`).

## 3. User Stories

1. As a user or AI agent operating via `devctl`, I want to run `./ghistory list --json` to paginate through all `/app/<id>` **Chat Record** entries in the account and update the local **History Index**, so that I have a complete catalog beyond the initial 20 sidebar items.
2. As a user or AI agent, I want to run `./ghistory export` to incrementally save full conversation transcripts (user prompts, Gemini final Markdown/code blocks, optional thinking blocks, and attachment metadata) into the local **Export Archive**, so that I can search, extract information, or summarize offline without repeatedly scraping Gemini Web.
3. As a user or AI agent, I want to run `./ghistory plan` against local `index.json` and `chats/*.md` using regex/pin/limit filters to produce a **Deletion Plan**, so that I can review exact deletion targets before touching the cloud account.
4. As a user, I want `./ghistory delete --plan <file>` to default to `dry-run`, enforce **Active Session Guard**, and require a verified **Trash Backup** per conversation when `--execute` is passed, so that batch deletion never destroys active `guard`/`gswarm` work or unbacked-up conversations.

## 4. Architecture & Contract Decisions

### Owning Slice & Reused Modules

- **Extension (`extension/`):** Add dedicated `bg_history.js` (single-concurrency **History Worker Tab** coordinator + RPC handlers) and `content_history.js` (isolated-world structural DOM sidebar paginator, transcript extractor, and row delete-menu actuator), wired into `background.js` RPC dispatch and `manifest.json` `content_scripts`. Reuse `bg_ui.js` foreground `uiQueue` (low-priority lane yielding to P0 approvals), `bg_pool.js` / `bg_lease.js` active URL queries, and `content_main.js` `LAYOUT_CSS` + auth/captcha detection.
- **Bridge (`app/bridge.py`):** Add `/v1/history/list`, `/v1/history/export`, and `/v1/history/delete` Unix-socket HTTP routes forwarding to `gauto-ext` via the existing `RPC` WebSocket frame mechanism and returning structured `{ok, ...}` / `{ok: false, error: {code, message}}` envelopes.
- **Host CLI & Package (`ghistory`, `history/`):** Add top-level executable `./ghistory` alongside `./gauto` and `./gswarm`, backed by modular Python files under `history/` (client, archive store, local planner, batch runner with lock/rate-limit/circuit-breaker). Reuse the Unix-socket HTTP client pattern from `swarm/lease_client.py`.
- **Harness (`ops/harnesscheck.py`):** Include `ghistory` and `history/*.py` in `discover_py_targets()` so AST complexity, nesting, param-count, zero-`global`, and JS file-size/syntax checks apply automatically.

### Public Interfaces & Schema Contracts

#### Bridge Unix-Socket HTTP RPC (`/v1/history/*`)

| Route | Request Payload | Success Response (`200 OK`) |
| :--- | :--- | :--- |
| `POST /v1/history/list` | `{"max_items": 0, "scroll_delay_ms": 750, "idle_rounds": 3}` | `{"ok": true, "items": [{"chat_id", "url", "title", "pinned", "sidebar_index"}], "complete": true, "total": N}` |
| `POST /v1/history/export` | `{"chat_id": "<id>", "timeout_ms": 15000}` | `{"ok": true, "chat": {"chat_id", "url", "title", "captured_at", "turns": [{"turn_index", "role", "markdown", "thoughts", "attachments": [{"kind", "label", "url"}]}]}}` |
| `POST /v1/history/delete` | `{"chat_id": "<id>", "allow_pinned": false}` | `{"ok": true, "chat_id": "<id>", "deleted": true}` |

All browser RPCs check `auth_required` / `captcha_challenge` and **Active Session Guard** (`HUB`, active `PASSIVE` tabs, active `WORKER` leases, and `pinned` state unless `allow_pinned: true`) inside the extension before mutating state.

#### Host CLI (`./ghistory`)

- `./ghistory list [--max N] [--delay-range 0.5,1.0] [--json]` — Paginates sidebar via `/v1/history/list`, merges discovered **Chat Record** entries into `index.json` (preserving prior export/deletion metadata).
- `./ghistory export [--ids id1,id2 | --ids-file path | --all] [--force] [--include-thoughts-md] [--delay-range 0.8,1.5] [--json]` — Incrementally exports matching records to `chats/<chat_id>.{json,md}` (skips already-exported records unless `--force`), updating `index.json` after each record for crash/abort resumability.
- `./ghistory plan [--title-re RE] [--body-re RE] [--only-exported] [--include-pinned] [--limit N] --out plan.json [--json]` — Pure local filter over `index.json` and `chats/*.md` producing a **Deletion Plan** JSON (`{"version": 1, "created_at", "filters", "targets": [{"chat_id", "title", "pinned"}]}`).
- `./ghistory delete (--plan plan.json | --ids id1,id2) [--execute] [--include-pinned] [--delay-range 1.5,2.5] [--json]` — Defaults to `dry-run` (validates targets against **Active Session Guard** and prints summary with zero side effects). With `--execute`, enforces per-record **Trash Backup** verification before calling `/v1/history/delete`, writes `delete-report.json`, and marks deleted entries in `index.json`.

#### Local Archive Layout (`~/.local/share/gemini-auto/history/`)

- `history.lock` — Host `flock` advisory lock enforcing single-concurrency execution across `list` / `export` / `delete`.
- `index.json` — **History Index** keyed by `chat_id` (`title`, `url`, `pinned`, `first_seen_at`, `last_seen_at`, `exported_at`, `deleted_at`, `status`).
- `chats/<chat_id>.json` — Canonical structured **Export Archive** payload (prompt text, Markdown answer, separate `thoughts` field when present, `attachments` metadata array).
- `chats/<chat_id>.md` — Human/AI-readable Markdown with YAML frontmatter (`chat_id`, `title`, `url`, `exported_at`), fenced code blocks preserved, and optional `<details>` thoughts block.
- `trash_backup/<YYYYMMDDTHHMMSSZ>/<chat_id>.{json,md}` — Immutable **Trash Backup** written and fsync-verified prior to each cloud deletion.
- `delete-report.json` — Latest deletion run summary (`mode`, `attempted`, `deleted`, `skipped_guard`, `skipped_backup_failed`, `failed`, `aborted_reason`, `remaining_ids`).

### Non-Functional Budgets

- **Concurrency:** Strictly 1 active history batch job at a time (host `flock` + extension-side single **History Worker Tab** busy lock returning `409 ERR_HISTORY_BUSY`).
- **Rate Limiting:** Configurable jittered inter-request delays with defaults: `list` scroll step `0.5–1.0s`, `export` `0.8–1.5s/chat`, `delete` `1.5–2.5s/chat`.
- **Circuit Breaker:** Abort remaining batch immediately upon `auth_required`, `captcha_challenge`, or `3` consecutive upstream/RPC failures; persist partial progress to `index.json` and report remaining IDs.
- **UI Coexistence:** All foreground UI clicks in `bg_history.js` execute via `bg_ui.js` low-priority queue (`P1` or lower), never preempting `P0` confirmation-card approvals or closing `HUB` / `PASSIVE` / `WORKER` tabs.
- **Code & Harness Budgets:** Every JS/Python file `<= 800` lines; Python functions `cyclomatic <= 15`, `cognitive <= 15`, `nesting <= 4`, `params <= 5`, zero `global` statements; zero bilingual text-matching regexes in `extension/*.js`.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / Idle` | Zero conversations in sidebar, zero records matching `plan`, or empty `--ids` | Return exit code `0` with empty list/targets (`{"ok": true, "items": [], ...}`), leave existing files unmodified. |
| `In-Flight / Concurrency` | Second `ghistory` job starts while `history.lock` is held, or concurrent `/v1/history/*` RPC hits busy **History Worker Tab** | Host exits non-zero with `ERR_HISTORY_LOCKED`; bridge/extension rejects second RPC with HTTP `409` `ERR_HISTORY_BUSY` without disturbing the active job. |
| `Success` | Valid invocation with authenticated session and passing guards | Update `index.json` atomically (`tmp` + `os.replace`), write `.json`/`.md` or **Trash Backup** + `delete-report.json`, close or idle **History Worker Tab**, return exit code `0`. |
| `Validation Failure` | Malformed `chat_id`, invalid regex in `plan`, missing plan file, invalid `--delay-range`, or malformed JSON body | Reject at CLI/bridge boundary (`400 ERR_INVALID_INPUT`) before touching browser or disk; zero partial writes. |
| `Active Session Guard Block` | Target `chat_id` is open in **Pinned `/app` Hub**, a **Passive Guard Tab**, an active **Worker Lease**, or is pinned without `--include-pinned` | In `dry-run`, flag as `skipped_guard` with exact reason. In `--execute`, both host pre-check and extension-side guard refuse deletion (`409 ERR_PROTECTED_CHAT`), record in `skipped_guard`, and continue remaining targets. |
| `Trash Backup Failure` | Export/write/verify of `trash_backup/<ts>/<chat_id>.{json,md}` fails before deletion | Abort deletion for that `chat_id` (`ERR_BACKUP_FAILED`), never call `/v1/history/delete`, record in `skipped_backup_failed`, and increment consecutive-failure counter. |
| `Auth / Captcha / Dependency Failure` | `supervisor.sock` offline (`503`), extension disconnected (`503`), `auth_required` (`401`), `captcha_challenge` (`429`), RPC timeout (`504`), or 3 consecutive per-item failures | Immediately trip circuit breaker, persist completed items to `index.json`, output partial report with `aborted_reason` and `remaining_ids`, exit non-zero for clean resumability. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Full Sidebar Pagination):** WHEN `./ghistory list --json` runs WHILE the account sidebar contains more than 20 `/app/<id>` **Chat Record** entries THE SYSTEM SHALL scroll-paginate in the **History Worker Tab** until exhausted, emit all unique `chat_id` entries with `title` and `pinned` flags, and persist them to `index.json`.
- **AC-2 (Incremental Dual-Format Export):** WHEN `./ghistory export --all` runs WHILE some `chat_id` entries are already present in `chats/<chat_id>.{json,md}` THE SYSTEM SHALL skip already-exported records (unless `--force` is set), export remaining records with preserved Markdown/code blocks, separate `thoughts` field in JSON, and `attachments` metadata, and update `index.json` after each record.
- **AC-3 (Local Plan Generation):** WHEN `./ghistory plan --title-re <pattern> --out plan.json` runs WHILE `index.json` and `chats/*.md` exist THE SYSTEM SHALL filter strictly offline without contacting `supervisor.sock`, exclude pinned entries unless `--include-pinned` is passed, and write a valid **Deletion Plan** JSON.
- **AC-4 (Dry-Run Default):** WHEN `./ghistory delete --plan plan.json` runs WITHOUT `--execute` THE SYSTEM SHALL validate every target against **Active Session Guard**, output the planned action summary, and issue zero `/v1/history/delete` requests.
- **AC-5 (Active Session Guard Enforcement):** IF `./ghistory delete --execute` targets a `chat_id` currently open in **Pinned `/app` Hub**, a **Passive Guard Tab**, an active **Worker Lease**, or marked `pinned` without `--include-pinned` THE SYSTEM SHALL refuse cloud deletion at both host and extension layers, leave the cloud conversation intact, and record the skip reason in `delete-report.json`.
- **AC-6 (Mandatory Pre-Delete Trash Backup):** WHEN `./ghistory delete --execute` processes an unprotected `chat_id` THE SYSTEM SHALL write and verify `trash_backup/<ts>/<chat_id>.{json,md}` before calling `/v1/history/delete`; IF backup fails THE SYSTEM SHALL skip deleting that `chat_id` and leave it untouched in the cloud.
- **AC-7 (Single-Concurrency Mutual Exclusion):** IF a second `./ghistory` mutation/browser command or `/v1/history/*` RPC arrives WHILE a history job is in flight THE SYSTEM SHALL reject the second caller with `ERR_HISTORY_LOCKED` / `409 ERR_HISTORY_BUSY` without corrupting files or tabs.
- **AC-8 (Circuit Breaker & Resumability):** WHEN `/v1/history/*` returns `auth_required`, `captcha_challenge`, or fails 3 consecutive items THE SYSTEM SHALL halt the remaining batch immediately, retain all already-written `index.json` / `chats/` progress, and output `remaining_ids` in the report.
- **AC-9 (Isolated-World Stealth & P0 Preemption):** WHEN history operations run concurrently with active **Passive Guard Tab** confirmation cards in containerized Chromium THE SYSTEM SHALL execute zero `MAIN`-world scripts and allow `P0` auto-approval clicks to preempt history UI actions without closing `HUB`/`PASSIVE`/`WORKER` tabs.
- **AC-10 (Harness Compliance):** WHEN `./ops/verify-harness.sh` runs after implementation THE SYSTEM SHALL exit `0` across all `extension/*.js`, `app/*.py`, `ghistory`, and `history/*.py` files.

## 7. Testing Decisions & Seams

- **Confirmed Public Seams:**
  1. **Host Contract Seam (`./ghistory` CLI -> `app/bridge.py` Unix Socket -> `FakeExtensionPeer`):** Verifies `/v1/history/*` routing, single-job lock (`409` / `ERR_HISTORY_LOCKED`), incremental **History Index** & **Export Archive** persistence, local `plan` filtering, `dry-run` default, **Active Session Guard**, mandatory **Trash Backup** failure abort, circuit-breaker behavior, and `--json` output contracts in milliseconds without mocking internal collaborators.
  2. **Container Browser E2E Seam (container `supervisor.sock` -> real Chromium 156 + unpacked `gauto-ext` -> extended Mock Gemini Server in `tests/selftest.py`):** Verifies isolated-world stealth, real >20-item sidebar scroll pagination + pinned detection, `user-query` / `model-response` / `model-thoughts` extraction, `gem-nav-list-item` delete menu + confirm dialog actuation, and coexistence with P0 approvals and `HUB`/`PASSIVE`/`WORKER` tabs.
  3. **Static Architecture Gate (`./ops/verify-harness.sh`):** Verifies AST complexity/nesting/params/zero-`global`, JS `<= 800` lines + `node --check`, and `ADR-001` / `ADR-004` locator invariants.
- **Behavioral Test Focus:** Assert observable side effects at public boundaries (HTTP status/JSON envelopes, CLI exit codes & `--json` payloads, on-disk `index.json` / `chats/` / `trash_backup/` / `delete-report.json` contents, and Mock Gemini Server state) rather than internal helper methods.
- **Prior Art:** Mirror `tests/test_bridge_rpc.py` (`ExtensionBridge` + `FakeExtensionPeer`), `tests/selftest.py` (containerized Chromium 156 + `MOCK_SERVER_SRC`), and `ops/harnesscheck.py`.
