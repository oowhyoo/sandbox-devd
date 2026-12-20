# Antigravity-Aligned Parallel File Primitives & Output Cap (`v0.5.0`)

## 1. Problem & Release Scope

- **Problem Statement:** Production telemetry across 10,888 `devctl` calls (179 sessions) shows three high-friction bottlenecks for Gemini coding agents:
  1. `devctl patch` (Codex `apply_patch` syntax) fails **14.6%** of the time (rising to **36.8%** on 5-file batches) due to model-format mismatch, cross-file atomic rollback blast radius, and lack of line-numbered mismatch context—forcing extra `sed`/`read` recovery rounds or fallbacks to inline `python3 -c base64`.
  2. Multi-step temp-file workflows (`write_to_file /tmp/x.patch` → `devctl patch -f`) block single-step parallel edits across independent files and risk temp-file collisions.
  3. Unbounded command output dumped **49.36 MB** into agent context (313 calls `>= 16 KB`, 48 calls `>= 64 KB`), while bare commands without `--` (such as `devctl cat ...` or `devctl git ...`) unnecessarily fell back to `run-shell`.
- **Solution & Release Boundary (`v0.5.0`):**
  - Replace `devctl patch` and `devctl read` in the public surface (`--help` and `skill/SKILL.md`) with Google Antigravity-aligned, single-file **File Primitives**: `devctl read_file`, `devctl write_file`, and `devctl edit_file` (per `ADR-004`).
  - Keep terminal execution transparent (`devctl [-C dir] -- <cmd>` + `devctl job`) and reserve `push`/`pull` strictly for directory and binary **Artifact Transfers**.
  - Enable single-step parallel invocation (`--target`/`--replacement` inline flags or `<<'EOF'` stdin) backed by server-side per-path locking and atomic writes.
  - Enforce a default **Output Cap** (`16 KiB`) on remote command stdout with automatic spill-to-temp-file and `read_file` continuation hints, plus automatic `run-argv` dispatch when a bare command contains no shell metacharacters.
  - Retain `devctl read`, `devctl patch`, and `POST /v1/patch` as hidden compatibility aliases for one release cycle.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Add `read_many_files`, `run_command`, or `grep_search` wrapper subcommands; rely on parallel `devctl read_file` calls and transparent `devctl [-C dir] -- <cmd>` pass-through (`rg`, `fd`, `git`, test runners).
- DO NOT: Modify `devd audit` (multi-account `gemini-auto` event joins or `friction_retries` heuristics); those belong to the follow-up `v0.5.1` release.
- DO NOT: Remove `POST /v1/patch` or break existing `devctl patch` / `devctl read` callers during the `v0.5.0` transition cycle.
- DO NOT: Add `sha256` digests or extra metadata headers to `read_file` responses; keep output minimal to protect agent attention.
- DO NOT: Relax `internal/{config,auth,pathguard}` invariants (`ADR-002`) or introduce third-party Go dependencies (`ADR-001`).
- DO NOT: Merge `POST /v1/runs` with `POST /v1/jobs` for auto-async timeout promotion in `v0.5.0` (deferred to a later release).

## 3. User Stories

1. As a Gemini coding agent, I want to invoke `devctl edit_file` on independent files in parallel in a single turn (via inline flags or stdin `SEARCH/REPLACE` blocks), so that one file mismatch never rolls back sibling edits and I avoid multi-step `/tmp` patch files.
2. As a Gemini coding agent, I want `devctl edit_file` to tolerate minor whitespace/punctuation drift while rejecting ambiguous multi-matches and returning the nearest ±10 numbered lines on mismatch, so that I can fix a failed edit in one round without extra `sed`/`read` probes.
3. As a Gemini coding agent, I want `devctl write_file` to create new files or overwrite/append short files (`< 200` lines) in one step with safe overwrite protection by default, so that remote file creation feels identical to local tools.
4. As a Gemini coding agent, I want `devctl read_file` to support line slices and byte-offset continuation cleanly, and I want `devctl -- <cmd>` to cap oversized stdout with a spill file path, so that large outputs never flood my working context.

## 4. Architecture & Contract Decisions

### Owning Slices & Reused Modules

- **`internal/patch/` (Owning Slice for File Primitives):** Depends only on `internal/pathguard` (preserving the `ARCHITECTURE.md` import DAG). Reuses `seek.go` (4-pass matcher), `textfile.go` (CRLF/BOM preservation), `diff.go` (unified diff rendering), and `atomicWriteFile`. Adds:
  - `PerPathLocker`: in-memory per-canonical-path mutex map (with ref-counted cleanup) serializing concurrent writes/edits to the same file while allowing distinct files to execute fully in parallel.
  - `EditFile`: single-file atomic multi-block replacement with strict uniqueness checks at every matching pass and nearest-match ±10-line numbered diagnostic extraction on mismatch.
  - `WriteFile`: single-file create/overwrite/append with `pathguard.ValidateWrite` and atomic rename.
  - `ReadSlice` extension: optional `ByteOffset` continuation parameter alongside `StartLine`/`EndLine`.
- **`internal/runner/` & `cmd/devctl/runs.go` (Execution & Output Cap):**
  - Client-side bare-command classifier: routes metacharacter-free invocations to `run-argv` instead of `run-shell`.
  - Server-side **Output Cap** (`default 16384` bytes for stdout when enabled): normal outputs under the cap stream untouched; only oversized stdout captures head + tail excerpts and spills full output to a `devd`-managed spill directory readable by `read_file` (with lazy pruning of files older than 24h or beyond the latest 50) plus a trailing hint line pointing to `devctl read_file <spill_path>`.
- **`cmd/devd/main.go` & `internal/audit/recorder.go`:** Registers `POST /v1/edit` and `POST /v1/write` alongside existing `GET /v1/read` and legacy `POST /v1/patch`; maps `/v1/edit` (`op="edit_file"`) and `/v1/write` (`op="write_file"`) in the passive audit middleware to record compact path/count/size metadata so `audit.jsonl` stays clean and small.
- **`cmd/devctl/` & `skill/SKILL.md`:** Exposes `read_file`, `write_file`, `edit_file` in `--help` and `skill/SKILL.md` (`skill-rev: v0.5.0`, `<= 45` lines); supports `-C DIR` both before and after these subcommands; adds typo hints in `likelySubcommandTypos` (`view_file → read_file`, `write_to_file → write_file`, `replace_file_content/edit → edit_file`, `write → write_file`); keeps `read` and `patch` as hidden aliases.

### Public Interfaces & Schema Contracts

#### 1. `devctl read_file` (`GET /v1/read`)
- **CLI:** `devctl [-C DIR] read_file <path> [--start-line N] [--end-line M] [--lines N:M] [--offset BYTES] [-N|--no-numbers]`
- **HTTP Query:** `path`, optional `cwd`, `start`, `end`, `offset`, `numbered` (default `true`).
- **Response (`200 OK`):** Minimal header `[<path> lines A-B/Total]` (plus `[truncated; next: --start-line C]` or `[truncated; next: --offset B]` when capped at 800 lines / 46 KiB), followed by numbered lines. No `sha256` field.

#### 2. `devctl write_file` (`POST /v1/write`)
- **CLI:** `devctl [-C DIR] write_file <path> [--overwrite | --append] [--content STR | --stdin | -f LOCAL_FILE]` (reads stdin automatically when neither `--content` nor `-f` is given and stdin is not a TTY).
- **HTTP JSON Request:**
  ```json
  { "cwd": "...", "path": "...", "content": "...", "overwrite": false, "append": false }
  ```
- **HTTP JSON Response (`200 OK`):**
  ```json
  { "path": "...", "mode": "created|overwritten|appended", "bytes": 1234, "lines": 42 }
  ```
- **Rule:** `--overwrite` and `--append` are mutually exclusive (`400 Bad Request`). Creating parent directories automatically is allowed within `pathguard.ValidateWrite`.

#### 3. `devctl edit_file` (`POST /v1/edit`)
- **CLI (Inline single edit):**
  `devctl [-C DIR] edit_file <path> --target STR --replacement STR [--all] [--dry-run]`
- **CLI (Multi-line / multi-block via stdin or `-f`):**
  `devctl [-C DIR] edit_file <path> [--all] [--dry-run] <<'EOF'`
  ```text
  <<<<<<< SEARCH
  old block 1
  =======
  new block 1
  >>>>>>> REPLACE
  ```
  (One or more `SEARCH/REPLACE` blocks targeting the single `<path>`; optional `-f FILE` accepted for scripts.)
- **HTTP JSON Request:**
  ```json
  {
    "cwd": "...",
    "path": "...",
    "edits": [{ "target": "...", "replacement": "...", "allow_all": false }],
    "dry_run": false
  }
  ```
- **HTTP JSON Response (`200 OK`):**
  ```json
  { "path": "...", "applied": 2, "diff": "..." }
  ```
- **Mismatch Diagnostic (`422 Unprocessable Entity`):**
  ```json
  {
    "error": "edit_file: block 1 target not found in <path>",
    "nearest_start_line": 42,
    "nearest_snippet": "42: ...\n43: ...\n..."
  }
  ```
- **Ambiguity Diagnostic (`409 Conflict`):** Lists exact 1-based line numbers of all matches and instructs caller to expand context or pass `--all`.

#### 4. Output Cap on `devctl [-C DIR] -- <cmd>` (`POST /v1/runs`)
- **CLI:** Default enabled (`16384` bytes stdout cap); opt-out via `--no-trunc` (or `--max-output 0`).
- **Behavior when stdout exceeds cap:** Returns head (`8 KiB`) + separator marker (`... [truncated N bytes; full output saved to <remote_path> — inspect with: devctl read_file <remote_path>] ...`) + tail (`4 KiB`). Exit code of the remote command is preserved verbatim.

### Non-Functional Budgets

- **Concurrency:** Concurrent `edit_file`/`write_file` requests to different canonical paths execute without blocking each other; concurrent mutations to the same canonical path serialize cleanly with zero lost updates under `go test -race ./...`.
- **Complexity & Style:** Every new/modified Go function MUST keep cyclomatic/cognitive complexity `<= 15`, max nesting `<= 4`, max params `<= 5`, pass `gofmt`, `go vet ./...`, and `GOOS=windows GOARCH=amd64 go vet ./...`.
- **Skill Budget:** `skill/SKILL.md` MUST remain `<= 45` lines with `<!-- skill-rev: v0.5.0 -->` and zero private IPs/hostnames.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Empty / No-op Edit` | Empty `edits` array or empty `target` | Reject with HTTP `400` / CLI exit `2`; zero file writes. |
| `Concurrent Same-File Mutation` | Two parallel `edit_file`/`write_file` calls target the same canonical path | Server `PerPathLocker` serializes both operations; atomic temp-file rename prevents partial reads; second call sees committed state of first. |
| `Concurrent Distinct-File Mutation` | Parallel `edit_file`/`write_file` calls target different files | Execute concurrently without cross-file locking; failure in file A never rolls back file B. |
| `Success (edit_file)` | Every block uniquely matches (or `allow_all: true`) | Apply all blocks atomically to target file (preserving CRLF/BOM), return `200` + unified diff summary; `--dry-run` returns diff without writing. |
| `Edit Mismatch (0 matches)` | Any block fails all 4 `seek.go` passes | Abort entire file edit (zero writes), return HTTP `422` / CLI exit `1` with `block #` and ±10 numbered lines around the closest candidate window in the file. |
| `Edit Ambiguity (>1 matches)` | A block matches `>= 2` locations at the matched tolerance tier and `allow_all` is false | Abort entire file edit (zero writes), return HTTP `409` / CLI exit `1` listing all matched line numbers. |
| `Write Conflict` | `write_file` targets an existing file with `overwrite: false` and `append: false` | Reject with HTTP `409` / CLI exit `1` instructing caller to pass `--overwrite`, `--append`, or use `edit_file`; existing file untouched. |
| `Validation Failure` | Malformed `SEARCH/REPLACE` markers, `--overwrite` + `--append` together, or missing required path | Reject at CLI/boundary with exit `2` / HTTP `400`; zero partial writes. |
| `Binary / Oversized Read` | `read_file` targets a binary file or out-of-range `--offset` | Reject binary with HTTP `415`/`400`; clamp/report EOF cleanly on offset past EOF. |
| `Output Cap Spill` | `run-argv` / `run-shell` stdout exceeds cap (default 16 KiB) and `--no-trunc` not set | Preserve original command exit code; emit head+tail excerpt plus `devctl read_file <spill_path>` hint; spill file written `0600` in host temp dir. |
| `Unauthorized / PathGuard Denied` | Missing/invalid Bearer token, path outside `allowed_roots`, or write to protected `devd` paths | Reject with HTTP `401` or `403`; log audit event; zero filesystem changes. |
| `Dependency / Upstream Failure` | Host unreachable or pool-daemon reset mid-request | Existing `pool.sock` failover/error path returns non-zero exit with safe diagnostic; non-idempotent writes (`edit_file`/`write_file`) are not blindly replayed after server receipt. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (`edit_file` Single-Step Happy Path):** WHEN a caller runs `devctl edit_file <path> --target A --replacement B` or pipes one or more `SEARCH/REPLACE` blocks via stdin WHILE `<path>` exists and every block matches uniquely THE SYSTEM SHALL atomically update `<path>` preserving CRLF/BOM and print a unified diff with exit code `0`.
- **AC-2 (`edit_file` 4-Pass Safe Tolerance & Strict Uniqueness):** WHEN a block matches only via whitespace/punctuation normalization (`seek.go` passes 2–4) IF exactly one location matches THE SYSTEM SHALL apply the edit; IF two or more locations match and `--all` is omitted THE SYSTEM SHALL reject with HTTP `409` and leave `<path>` unchanged.
- **AC-3 (`edit_file` Mismatch Nearest-Context Diagnostic):** WHEN any block in `edit_file` fails to match THE SYSTEM SHALL leave `<path>` unchanged, return HTTP `422`, and include the closest ±10 numbered source lines in the error output.
- **AC-4 (`edit_file` Parallel Independence & Same-File Serialization):** WHEN two parallel `devctl edit_file` calls target different files and one fails THE SYSTEM SHALL commit the valid file independently; WHEN two parallel `devctl edit_file` calls target the same file THE SYSTEM SHALL serialize them via `PerPathLocker` with zero data corruption under `-race`.
- **AC-5 (`write_file` Create / Overwrite / Append Safety):** WHEN a caller runs `devctl write_file <path>` on an existing file without `--overwrite` or `--append` THE SYSTEM SHALL reject with HTTP `409` leaving the file untouched; WHEN `--overwrite` or `--append` is passed THE SYSTEM SHALL atomically replace or append content and return exit code `0`.
- **AC-6 (`read_file` Slice & Byte-Offset Continuation):** WHEN a caller runs `devctl read_file <path> --start-line A --end-line B` or `--offset N` THE SYSTEM SHALL return numbered lines from that window without `sha256` metadata and print a continuation hint if truncated.
- **AC-7 (Output Cap & Spill Readback):** WHEN a remote command emits stdout exceeding 16 KiB without `--no-trunc` THE SYSTEM SHALL preserve the command's exit code, return head+tail excerpts with a spill file path readable by `devctl read_file`, and return full stdout when `--no-trunc` is passed.
- **AC-7b (Spill Readability & Pruning):** WHEN `devctl read_file <spill_path>` is called on a `devd`-generated spill file (even if `allowed_roots` excludes `/tmp`) THE SYSTEM SHALL allow read-only access and lazily prune stale spill files (`> 24h` or `> 50` files).
- **AC-8 (Metacharacter-Free Auto-Argv):** WHEN a caller invokes `devctl <prog> <args...>` without `--` and without shell metacharacters (`|`, `&&`, `||`, `;`, `>`, `<`, `$`, `` ` ``, `~`, `*`, `?`, `\n`) THE SYSTEM SHALL dispatch via `run-argv` instead of `run-shell`.
- **AC-9 (Hidden Compatibility Aliases & Clean Surface):** WHEN `devctl --help` is run THE SYSTEM SHALL list `read_file`, `write_file`, `edit_file`, `status`, `push`, `pull`, `job` and omit `patch` and `read`; WHEN legacy `devctl patch` or `devctl read` is invoked THE SYSTEM SHALL still succeed for one transition cycle.
- **AC-9b (Flag Position & Typo Hints):** WHEN a caller passes `-C DIR` either before or after `read_file`/`write_file`/`edit_file` THE SYSTEM SHALL accept both forms; WHEN a caller invokes legacy Antigravity names (`view_file`, `write_to_file`, `replace_file_content`) or short typos (`edit`, `write`) THE SYSTEM SHALL return a 1-line hint instead of executing them as remote shell commands.
- **AC-10 (Security, Cross-OS & Harness Gates):** IF an unauthorized token or `pathguard`-forbidden path is passed to `read_file`, `write_file`, or `edit_file` THE SYSTEM SHALL reject with `401`/`403` and zero side effects; `./ops/verify-harness.sh`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` SHALL all exit `0`.

## 7. Testing Decisions & Seams

- **Primary Public Seam (`tests/e2e/`):** Drive the compiled `devctl` binary against an ephemeral real `devd` HTTP instance (mirroring `tests/e2e/patch_read_test.go` and `tests/e2e/runs_test.go`). This single black-box seam verifies CLI flag parsing, stdin piping, `pool.sock` multiplexing, HTTP routes, `pathguard` enforcement, parallel file editing under `-race`, Output Cap spill + `read_file` readback, and hidden alias compatibility without mocking internal collaborators.
- **Focused Domain Seam (`internal/patch/`):** Unit tests (mirroring `internal/patch/patch_test.go`) covering 4-pass unique-match enforcement, multi-block intra-file atomicity, nearest-match ±10-line diagnostic accuracy, CRLF/BOM preservation, `WriteFile` modes, and `PerPathLocker` race stress.
- **Static & Cross-OS Verification:** `go test ./ops/harnesscheck` (enforcing `ADR-001`–`ADR-004`, complexity caps, and `skill/SKILL.md <= 45` lines) plus `GOOS=windows GOARCH=amd64 go vet ./...`.
