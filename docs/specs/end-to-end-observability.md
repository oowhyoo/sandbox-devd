# End-to-End Observability: Piggyback Telemetry & Structured Call Context

## 1. Problem & Release Scope

- **Problem Statement:** `devd`'s `audit.jsonl` currently captures only authenticated server-side request execution, leaving blind spots in sandbox-side E2E latency (network/proxy/pool overhead vs. server execution), **Unreachable Failure** events (network/proxy outages, timeouts, config/daemon startup failures, local CLI typos/usage errors, retired `patch`/`read` calls), auth denial volume, and primitive execution quality (`edit_file` **Match Tier** & error classes, `read_file` **Spill Readback** & slice pagination, `run` termination reasons).
- **Solution & Release Boundary:** Add zero-RTT **Piggyback Telemetry** (`X-Devctl-Telemetry`) backed by a bounded, concurrency-safe local sandbox ring buffer; add 1:1 `req_id` correlation across client timing, pool retries, and server events; extend `audit.Event` with closed optional structured **Call Context** fields (plus rate-limited `auth_denied` auditing); and extend `devd audit` (default text + `--json`) with a dedicated `[observability]` decision section while preserving full backward compatibility and server error-rate isolation.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Add telemetry or lifecycle correlation for `devctl job` (`job-start` / `job-logs` / `job-cancel`), as the `job` subcommand is a candidate for retirement.
- DO NOT: Add a standalone telemetry HTTP endpoint, trailing flush request on CLI exit, background uploader daemon, or external metrics storage.
- DO NOT: Emit per-call latency echoes, telemetry buffer warnings, or real-time alerts to `devctl` stdout or stderr.
- DO NOT: Record free-text command arguments, file bodies, raw error strings, URL queries/userinfo, stack traces, model prompts, or credentials (`Authorization`, `DEVD_*`) in `audit.jsonl` or local telemetry buffers.
- DO NOT: Mix `client_timing`, `client_failure`, or `auth_denied` records into existing overall or per-version server `TotalEvents`, server error rates, or server p50/p95 denominators.
- DO NOT: Introduce third-party dependencies beyond Go stdlib and `golang.org/x/*`, or break parsing of historical `audit.jsonl` records.

## 3. User Stories

1. As a `devctl`/`devd` maintainer, I want `devd audit` to compare client E2E p50/p95 against server execution p50/p95 (with `dial_ms` and sample size `n`), so that I can distinguish proxy/network jitter from host execution slowness.
2. As a maintainer, I want `devd audit` to report sampled **Unreachable Failure** counts and top causes (network, timeout, TLS/proxy, config, daemon startup, CLI typos/usage, retired `patch`/`read`) alongside `auth_denied` counts, so that I can detect environment breakage and agent prompt drift without polluting server error rates.
3. As a maintainer, I want `devd audit` to surface unique-command **Spill Readback** rate, `read_file` pagination context, `edit_file` **Match Tier** and file error classes, and `run` termination reasons, so that I can tune **Output Cap** thresholds and catch anchor-matching regressions early.
4. As a maintainer, I want `req_id` and client concurrency timestamps recorded cleanly so that parallel tool calls and pool retries are never misclassified as friction retries or double-counted.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:**
  - `cmd/devctl/`:
    - Generate a per-CLI-invocation `req_id` (sent via `X-Devctl-Req-Id` and reused across pool retries for that invocation).
    - Measure `client_dur_ms` (full CLI invocation via monotonic `time.Since`, including pool hop and retries) and `dial_ms` (via `net/http/httptrace`; `0` when HTTP keep-alive reused); record `pool_reused` strictly as whether the call routed through an already-running local pool daemon.
    - Replace unlocked sequence-file I/O for telemetry with a dedicated, symlink-safe (`Lstat` / `O_NOFOLLOW`), file-locked atomic **claim-and-restore** ring buffer (`$XDG_CACHE_HOME/devctl/telemetry.jsonl` or `os.UserCacheDir()/devctl/telemetry.jsonl`; cap `<= 50` records and `<= 16 KiB`, drop oldest on overflow).
    - Claim up to `<= 8 KiB` of oldest-trimmed / newest-preserved items onto `X-Devctl-Telemetry` (base64url compact JSON); commit deletion only after receiving an HTTP response from `devd`; restore unclaimed/unsent items on transport failure.
    - Classify local failures with deterministic priority: `retired_cmd` > `cli_typo` > `cli_usage` > `config` > `daemon_start` > `tls` > `proxy` > `timeout` > `network` > `unknown`.
  - `internal/auth/`:
    - Keep `auth.Middleware` outside `rec.Middleware` so unauthenticated requests never parse `X-Devctl-Telemetry`.
    - Emit a minimal, rate-limited `auth_denied` audit record (via optional audit callback) containing only `record_kind="auth_denied"`, HTTP status (`401`/`403`), closed reason enum, path class, and sanitized `client_ip` (loopback-only forwarded header).
  - `internal/audit/`:
    - Extend `Event` with optional (`omitempty`) `req_id`, **Call Context**, and client telemetry fields.
    - Parse and validate `X-Devctl-Telemetry` only inside authenticated `rec.Middleware`: enforce closed enum whitelists, bounded array length (`<= 50`), valid non-negative duration bounds, bounded timestamp skew, deduplication by item/request ID across pool retries, and strict single-line byte cap safely below `DEVD_AUDIT_MAX_BYTES`.
    - Update `internal/audit/metrics.go` & `analyze.go` (`computeVersions`, `Analyze`) to strictly filter server metrics to `record_kind == ""`, compute optional-field metrics over populated-only denominators (reporting `n`), and render the compact `[observability]` text section plus full `--json` breakdown.
  - `internal/patch/`:
    - Expose structured primitive quality metadata from `edit_file`, `write_file`, and `read_file` handlers to `audit.Recorder` (via context-bound audit hook / internal response metadata, never file content): `match_tier` (`1..4`), unified `file_err` enum (`none | parse | conflict | match | forbidden | io | invalid`), `read_lines`, `read_bytes`, `slice_truncated` (bool), `continue_mode` (`none | next_line | next_offset`), and `spill_readback` (bool) + `spill_id` when targeting a spill file.
  - `internal/runner/`:
    - Emit stable short `spill_id` (derived from the spill file basename) alongside existing `truncated` / `spill_bytes`, plus `term_reason` (`exit | timeout | canceled | signal`) and optional `exit_sig` (POSIX signal number when `term_reason == "signal"`).

- **Public Interfaces & Schema Contracts:**
  - **Request Headers:**
    - `X-Devctl-Req-Id`: short client-generated opaque ID per CLI invocation (e.g., 16-hex token, reused across pool retries).
    - `X-Devctl-Telemetry`: base64url-encoded compact JSON (`<= 8 KiB`):
      ```json
      {
        "v": 1,
        "items": [
          {"id": "t1", "k": "timing", "op": "run", "req_id": "a1b2c3d4e5f60708", "client_dur_ms": 412, "dial_ms": 38, "pool_reused": true, "at_ms": 1766346000000},
          {"id": "f1", "k": "failure", "op": "patch", "err_cat": "retired_cmd", "client_dur_ms": 4, "at_ms": 1766346001200}
        ]
      }
      ```
  - **Optional `audit.Event` Fields (all `omitempty`):**
    - Correlation & Kind: `req_id` (string), `record_kind` (`""` server | `"client_timing"` | `"client_failure"` | `"auth_denied"`), `client_sent_ms` (int64), `batch_id` (string).
    - Client Telemetry: `client_dur_ms` (int64), `dial_ms` (int64), `err_cat` (closed enum), `auth_reason` (closed enum for `auth_denied`).
    - Call Environment: `pool_reused` (bool), `auto_tilde` (bool), `cap_mode` (`default | unlimited | custom`), `input_mode` (`none | stdin | file | inline`).
    - Primitive Quality: `match_tier` (`1..4`), `file_err` (`none | parse | conflict | match | forbidden | io | invalid`), `read_lines` (int), `read_bytes` (int64), `slice_truncated` (bool), `continue_mode` (`none | next_line | next_offset`), `spill_readback` (bool), `spill_id` (string), `term_reason` (`exit | timeout | canceled | signal`), `exit_sig` (int).
  - **`devd audit` Output Contract:**
    - Default text output appends one compact `[observability]` block with 4 decision metrics (plus `auth_denied` count when `> 0`):
      1. `e2e_latency`: client E2E p50/p95 vs. server p50/p95 (`ms`, with `dial` p50/p95 and explicit `n=...`).
      2. `unreachable_failures (sampled lower bound)`: total count & top `err_cat` breakdown (isolated from server error rate).
      3. `spill_readback`: unique spilled `run` commands (`spill_id`) read back at least once via `read_file` / total spilled `run` commands (`0%`–`100%`, `n=...`).
      4. `edit_quality`: `edit_file` Tier 1–4 distribution & `file_err` distribution (`n=...`).
    - `devd audit --json` outputs full structured breakdowns including raw `spill_readback_calls`, `read_file` pagination stats (`slice_truncated`, `continue_mode`), `term_reason`/`exit_sig` counts, `auth_denied` counts, and per-metric denominators (`n`).

- **Non-Functional Budgets:**
  - Zero extra RTT on any `devctl` invocation; local buffer claim/write `< 2ms`.
  - Local ring buffer `<= 50` records and `<= 16 KiB`; `X-Devctl-Telemetry` header `<= 8 KiB`; serialized audit lines strictly below `DEVD_AUDIT_MAX_BYTES`.
  - Complexity & dependency limits per `AGENTS.md`: stdlib + `golang.org/x/*` only; cyclomatic/cognitive complexity `<= 15`, max nesting `<= 4`, max params `<= 5`.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / Historical Log` | `audit.jsonl` contains only pre-upgrade rows without new optional fields | `devd audit` parses cleanly; new metrics report `n=0` / `n/a` without divide-by-zero or misinterpreting missing fields as zero values |
| `Cold Buffer / First Call` | Sandbox cache file does not exist yet | Request proceeds without `X-Devctl-Telemetry`; upon completion, `timing` record is written to local buffer |
| `Happy Path (Piggyback Flush)` | Buffered `timing`/`failure` items exist on next `devctl` call | Process atomically claims up to `<= 8 KiB` batch, sends `X-Devctl-Telemetry`, deletes claimed items only after HTTP response, then appends current call's `timing` |
| `Pool Cross-Endpoint Retry` | Pool daemon retries same CLI call across endpoints | Same `X-Devctl-Req-Id` reused; `client_dur_ms` covers whole CLI invocation; server deduplicates piggybacked item IDs so retries never double-count |
| `Session Final Call` | Last `devctl` call finishes before sandbox teardown | Server event persisted normally; client E2E timing remains in sandbox buffer and is discarded on teardown with zero trailing flush |
| `Unreachable / Local CLI Failure` | Network/TLS/proxy/timeout, config, daemon startup, typo, usage error, or retired `patch`/`read` | Existing CLI error message and exit code unchanged (zero telemetry noise); closed `err_cat` summary appended to local buffer |
| `Buffer Overflow` | `> 50` records or `> 16 KiB` accumulated while offline | Oldest entries deterministically dropped; newest entries preserved; business command unaffected |
| `Batch Larger Than Header Cap` | Buffered records fit in 16 KiB disk cap but exceed 8 KiB header cap | Claim only the newest subset fitting within 8 KiB for this request; retain remaining items (within ring cap) for subsequent request |
| `Unwritable / Symlink Cache Path` | Read-only FS, permission denied, or symlink at cache file path | Strict fail-open: skip local read/write silently, zero stdout/stderr warnings, command executes normally |
| `Malformed / Out-of-Range Telemetry` | Invalid base64/JSON, `> 8 KiB`, unknown enum, negative duration, or oversized batch | Server silently discards invalid telemetry items/header and executes the primary request normally |
| `Unauthorized Request` | Invalid/missing auth token (`401`/`403`) | `auth.Middleware` rejects before `rec.Middleware`; `X-Devctl-Telemetry` is never parsed; rate-limited `auth_denied` summary recorded without polluting server metrics |
| `Concurrent Invocations` | Multiple `devctl` processes run in parallel | File-locked atomic claim/restore prevents lost updates or duplicate flushes; `client_sent_ms`/`batch_id` prevents false retry friction; lock failure fails open |
| `Spill Readback Multi-Page` | Same spilled `run` (`spill_id=S`) is read 3 times via `read_file` | Default spill readback rate counts `S` once (unique spilled commands read back / total spilled commands, `<= 100%`); `--json` also exposes `spill_readback_calls: 3` |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Zero-RTT Piggyback & `req_id` Correlation):** WHEN `devctl` completes call `A` with `X-Devctl-Req-Id=R` and subsequently issues call `B` WHILE the local cache dir is writable THE SYSTEM SHALL persist `req_id=R` on `A`'s server event, piggyback `A`'s `client_timing` (with `req_id=R`, `client_dur_ms`, `dial_ms`, `pool_reused`) on `B`, persist it in `audit.jsonl`, and issue zero extra HTTP requests on exit.
- **AC-2 (Unreachable & Local CLI Failure Capture):** WHEN `devctl` fails due to network/proxy/TLS/timeout, config/daemon startup, or local CLI misuse (typo, usage, retired `patch`/`read`) THE SYSTEM SHALL classify it via the deterministic closed `err_cat` priority, buffer a `client_failure` summary, flush it on the next authenticated request, and emit zero telemetry warnings to stdout/stderr.
- **AC-3 (Metric & Error-Rate Isolation):** WHEN `devd audit` analyzes logs containing server events alongside `client_timing`, `client_failure`, and `auth_denied` records THE SYSTEM SHALL keep `TotalEvents`, overall/per-version server error rates, and server p50/p95 identical to server-only logs, while reporting client failures as a sampled lower bound and `auth_denied` separately.
- **AC-4 (Stable `spill_id` Unique-Command Readback Rate):** WHEN a `run` command spills output with `spill_id=S` and `read_file` reads that spill file `K >= 1` times THE SYSTEM SHALL record `spill_readback=true` and `spill_id=S` on each read, compute default spill readback rate as `unique_spilled_ids_read_back / total_spilled_runs` (`0%`–`100%`), and expose raw `spill_readback_calls=K` in `--json`.
- **AC-5 (Primitive Quality Capture):** WHEN `edit_file`, `write_file`, `read_file`, or `run` completes on `devd` THE SYSTEM SHALL persist optional structured fields (`match_tier` 1–4, `file_err`, `read_lines`, `read_bytes`, `slice_truncated`, `continue_mode`, `term_reason`, `exit_sig`) and surface `edit_file` tier/error distributions in `devd audit`.
- **AC-6 (Atomic Concurrent Claim & Retry Dedup):** WHEN multiple `devctl` processes invoke concurrently or a pool daemon retries an attempt across endpoints THE SYSTEM SHALL atomically claim/restore buffered telemetry without corrupting the buffer file and deduplicate piggybacked item IDs on the server.
- **AC-7 (Backward Compatibility & Denominators):** WHEN `devd audit` processes mixed historical and new `audit.jsonl` records THE SYSTEM SHALL parse all lines without error and compute every optional-field metric strictly over events carrying that field while reporting sample size `n`.
- **AC-8 (Bounded Buffer, Header Cap & Strict Fail-Open):** WHEN `> 50` records or `> 16 KiB` accumulate, OR the cache path is read-only/symlinked, OR `X-Devctl-Telemetry` is malformed/oversized (`> 8 KiB`) THE SYSTEM SHALL drop oldest records on overflow or silently ignore bad telemetry while completing the primary command normally.
- **AC-9 (Auth & Privacy Boundary):** IF an unauthenticated request carries `X-Devctl-Telemetry` THE SYSTEM SHALL reject it in `auth.Middleware` without parsing telemetry and log only a rate-limited `auth_denied` summary; AND across all telemetry and **Call Context** records THE SYSTEM SHALL contain zero free-text arguments, file bodies, URL queries, raw error strings, or credentials.

## 7. Testing Decisions & Seams

- **Public Seams:**
  1. **Audit Recorder, Auth & Analyzer Seam (`internal/audit`, `internal/auth`):** Verify mixed historical/v2 log parsing, server-vs-client/auth-denied denominator isolation, `req_id` correlation, retry item-ID deduplication, `spill_id` unique-command readback math, strict enum/bounds validation, and unauthenticated telemetry rejection.
  2. **CLI Dispatch, Pool & Buffer Seam (`cmd/devctl`):** Drive real `devctl` commands against `httptest.Server` to verify `X-Devctl-Req-Id` + `X-Devctl-Telemetry` piggybacking, concurrent atomic claim/restore under `-race`, `> 50` drop-oldest and `8 KiB` header splitting, unreachable/typo/retired-command classification, symlink/read-only fail-open, and zero stdout/stderr noise.
  3. **End-to-End Integration Seam (`tests/e2e`):** Run full `devd` + `devctl` + `devd audit` (text + `--json`) under isolated `DEVD_AUDIT_LOG` verifying `edit_file` **Match Tier** & `file_err`, `run` spill → multi-page `read_file` **Spill Readback**, `term_reason`/`exit_sig`, and `auth_denied` isolation.
  4. **Harness Invariant Seam (`ops/harnesscheck`):** Verify zero forbidden dependencies and function complexity `<= 15`, nesting `<= 4`, params `<= 5`.
- **Behavioral Test Focus:** Assert only observable behavior across public seams (`audit.jsonl` rows, HTTP responses, `devd audit` text/JSON output, CLI exit codes/output) without mocking internal collaborators.
- **Prior Art:** Mirror `internal/audit/recorder_test.go`, `internal/auth/auth_test.go`, `cmd/devctl/dispatch_test.go`, `tests/e2e/main_test.go`, and `tests/e2e/output_cap_test.go`.
