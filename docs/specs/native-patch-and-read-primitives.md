# Native Patch & Bounded Read Primitives (`v0.4.0`)

## 1. Problem & Release Scope

- **Empirical Problem Statement (from 399 production `audit.jsonl` calls across 6 sessions):**
  1. **Fragile Remote Inline Patching:** Because Gemini Task's sandbox exposes only `view_file` and whole-file `write_to_file` (no built-in partial code-edit tool) and lacks host build toolchains (`go`, `dotnet`, `pnpm`, `cargo`), agents perform ~100% of multi-file development directly on the remote host (`devctl pull` = `0` calls). For targeted edits, agents fall back to inline `bash -lc` / `python3` scripts—including 18–36 KB Base64-encoded Python patches—suffering a **23.4% failure rate** (`11/47` on `>= 400B` `bash -lc` calls, `4/6` on Base64-Python patches) and non-atomic partial writes.
  2. **Policy-Classifier Friction on Inline Code Strings:** Embedding code edits, test tokens, or Base64 payloads inside `execute_bash` command strings triggers `POLICY_DECISION_DENY` and manual approval popups, whereas dedicated top-level `devctl` primitives (e.g., `devctl push`, `17/17` success) are consistently auto-allowed.
  3. **Fragmented File Inspection:** Agents combine `nl`, `sed -n`, `head`, and `tail` in shell pipelines (`10.3%` error rate) to inspect line ranges before editing.

- **Solution & Release Boundary (`v0.4.0`):**
  1. **Pure-Go Codex `apply_patch` Engine (`internal/patch/`):** 1:1 port of the 4 core algorithmic modules from OpenAI's Apache-2.0 [`openai/codex`](https://github.com/openai/codex/tree/main/codex-rs/apply-patch) (`parser.rs`, `seek_sequence.rs`, `file_update.rs`, `text_file.rs`) into zero-dependency Go, upgraded with **all-or-nothing multi-file virtual preflight**, **atomic temp-file + rename**, **UTF-8 BOM & per-line ending preservation**, and strict `pathguard.Guard` enforcement.
  2. **HTTP & CLI Patch Surface (`POST /v1/patch` & `devctl patch`):** Accept `*** Begin Patch` envelopes via `-f <local_sandbox_file>` (paired with sandbox `write_to_file` for zero shell escaping and zero literal exposure in `execute_bash`) or `stdin`, with `--dry-run` preview and compact unified diff output.
  3. **Bounded Line-Slice Reader (`GET /v1/read` & `devctl read`):** Read remote UTF-8 text files by `--lines START:END` with optional line numbers (`-n`), binary-file rejection, and `total_lines`/`truncated` metadata.
  4. **Telemetry & Skill Update:** Record `op="patch"` and `op="read"` in `audit.jsonl` (logging only path/file count/byte size, never raw patch bodies) and update `skill/SKILL.md` (`<= 45` lines) to prefer `write_to_file` + `devctl patch -f`.

## 2. Explicit Non-Goals (Out of Scope)

- **DO NOT** introduce external Go dependencies (`ADR-001`) or CGO / Tree-sitter bindings.
- **DO NOT** weaken `internal/pathguard` (`ADR-002`): every `Add`, `Update`, `Move to`, `Delete`, and `Read` target must pass `ResolveRead` / `ResolveWrite`.
- **DO NOT** adopt stateful `hashline` anchors that force a dedicated `read` before every edit (incompatible with `grep`/`git diff` batch recon).
- **DO NOT** adopt JSON-escaped `{oldText, newText}` edit schemas or expose raw patch/file contents in `audit.jsonl`.
- **DO NOT** ship a separate Rust `apply_patch` binary; keep `sandbox-devd` a single static cross-platform Go binary (Linux + Windows).

## 3. Upstream Reference Blueprint (`openai/codex` Apache-2.0)

Derived directly from `codex-rs/apply-patch/src/` (retaining Apache-2.0 attribution header in `internal/patch/`):

| Upstream Rust File | Bytes | Target Go File (`internal/patch/`) | Ported Responsibilities & Local Hardening |
| :--- | :--- | :--- | :--- |
| `parser.rs` | 22.4 KB | `parser.go` | Strict & lenient (`<<EOF` unwrap) parser for `*** Begin Patch`, `*** Add File:`, `*** Update File:`, `*** Move to:`, `*** Delete File:`, `@@ [context]`, `+`/`-`/` ` lines, and `*** End of File`. Rejects empty update hunks (unless move-only). |
| `seek_sequence.rs` | 5.9 KB | `seek.go` | 4-pass deterministic line matching from `start` (or `max(start, len-patLen)` when `eof=true`): (1) exact, (2) `TrimRight` whitespace, (3) `TrimSpace`, (4) Unicode punctuation normalization (dashes `U+2010..U+2015, U+2212` -> `-`, smart quotes -> `'`/`"`, exotic spaces -> ` `). |
| `file_update.rs` | 7.8 KB | `apply.go` | Sequential chunk resolution advancing `lineIndex`; trailing empty-line EOF sentinel retry; preserves exact untouched context lines via `contextLineIndices`; emits actionable mismatch errors with target path and expected lines. |
| `text_file.rs` | 3.8 KB | `textfile.go` | Splits content preserving per-line endings (`\n`, `\r\n`, `\r`) and `preferredEnding` for inserted lines. **Added:** strips/restores leading UTF-8 BOM (`\xEF\xBB\xBF`) cleanly without breaking line-1 matching. |
| `file_update_tests.rs` | 6.7 KB | `patch_test.go` | Direct port of Codex unit tests (exact/rstrip/trim/Unicode match, mixed CRLF/LF, EOF sentinel, multi-hunk, add/delete/move, malformed hunks) plus multi-file atomicity & `pathguard` escape tests. |
| *(New)* | — | `diff.go`, `handler.go` | Zero-dep compact unified diff renderer + virtual multi-file transaction engine (validates all hunks in an in-memory overlay before any disk write; atomic temp-file + `os.Rename` preserving original file mode; `POST /v1/patch` & `GET /v1/read` HTTP handlers). |

### Key Hardening Over Vanilla Codex

1. **Multi-File Virtual Preflight (All-or-Nothing):** Sequential hunks in one envelope share an in-memory virtual overlay (e.g., `Move to` vacates source before a subsequent `Add`; later `Update` sees earlier edits). If any hunk fails validation, **zero files are modified on disk**.
2. **Atomic Writes & Mode Preservation:** Every written file uses same-directory `os.CreateTemp` + `Chmod` (matching original `os.FileMode`, or `0644` for new files) + `os.Rename` (Windows-safe replace fallback).
3. **Path Security (`pathguard.Guard`):** Every path (relative to `cwd` or home-relative) is resolved through `Guard.ResolveRead` / `Guard.ResolveWrite`; escapes outside `allowed_roots` or writes into protected `.config/devd` / `devd` binary / `devd.service` return `403 Forbidden`.

## 4. Wire Contracts, CLI & Telemetry

### 4.1 `POST /v1/patch` (`devd`) & `devctl [-C DIR] patch [-f FILE] [--dry-run]`

- **Request (`application/json`, max 4 MiB):**
  ```json
  { "cwd": "projects/sandbox-devd", "patch": "*** Begin Patch\n...", "dry_run": false }
  ```
- **Response (`200 OK` on full apply/dry-run; `422 Unprocessable Entity` on parse/match failure; `403` on pathguard violation):**
  ```json
  {
    "dry_run": false,
    "files": [
      { "op": "M", "path": "internal/patch/seek.go", "diff": "@@ ... @@\n-old\n+new\n" }
    ]
  }
  ```
- **CLI Ergonomics:**
  - `devctl [-C DIR] patch -f /tmp/change.patch [--dry-run]` (reads local sandbox file and sends over HTTP; primary workflow with sandbox `write_to_file`).
  - `devctl [-C DIR] patch [--dry-run] << 'EOF' ... EOF` (reads from `stdin` when `-f` is omitted).
  - Prints compact summary (`M path`, `A path`, `D path`, `R src -> dst`) plus unified diff; exits `0` on success, `1` on mismatch/parse error, `2` on invalid flags.

### 4.2 `GET /v1/read` (`devd`) & `devctl [-C DIR] read <remote_path> [--lines START:END] [-n]`

- **Query Parameters:** `path` (required), `cwd` (optional), `start` (1-indexed, default `1`), `end` (inclusive, default `start+199`), `numbered` (`1`/`0`, default `1`).
- **Behavior:** Enforces `Guard.ResolveRead`, rejects NUL-byte binary files with `415 Unsupported Media Type`, caps response at 512 KiB / 800 lines per call, and returns `{ "path", "start", "end", "total_lines", "truncated", "content" }`.
- **CLI Output:** Prints header `[<path> lines <start>-<end>/<total_lines>]` followed by `<line>: <text>` (or raw lines with `--no-numbers`).

### 4.3 Audit Telemetry (`internal/audit`)

- `POST /v1/patch` records `op="patch"`, `cmd_head="<N> files: <first_path>..."`, `req_bytes`, `exit_code` (`0` vs `1`), `dur_ms` — **never** persists raw patch text.
- `GET /v1/read` records `op="read"`, `cmd_head="<path>:<start>-<end>"`, `out_bytes`, `exit_code`, `dur_ms`.
- Update `cmd/devd/main.go` routes and `internal/audit/recorder.go` URL/op classifier accordingly.

## 5. Acceptance Criteria

- **AC-1 (Codex Grammar & Matching Parity):** `internal/patch` passes 100% of ported Codex `parser.rs`, `seek_sequence.rs`, and `file_update_tests.rs` test cases (exact, rstrip, trim, Unicode normalization, mixed CRLF/LF, EOF sentinel, add/update/move/delete, lenient `<<EOF` unwrapping).
- **AC-2 (BOM & Atomic Multi-File Safety):** Updating a UTF-8 BOM + CRLF file preserves both BOM and CRLF; if hunk #2 in a 2-file patch fails to match, file #1 remains byte-for-byte untouched on disk.
- **AC-3 (PathGuard Enforcement):** Any patch or read targeting outside `allowed_roots`, via symlink escape, or touching `~/.config/devd` / `devd` binary is rejected with `403` before any filesystem mutation.
- **AC-4 (Bounded Read):** `devctl read` returns accurate 1-indexed slices with `total_lines`, rejects binary files cleanly, and enforces line/byte caps.
- **AC-5 (Cross-Platform & Zero-Dep Gate):** `go test -race ./...`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `./bin/harnesscheck` pass with zero external entries added to `go.mod`.
- **AC-6 (Telemetry & E2E):** `tests/e2e/patch_read_test.go` verifies `devctl patch -f`, `devctl patch --dry-run`, `devctl read --lines`, and confirms `audit.jsonl` records `op="patch"` / `op="read"` with zero raw patch leakage.
- **AC-7 (Skill Update):** `skill/SKILL.md` adds the `write_to_file` + `devctl patch -f` / `devctl read` guidance while staying `<= 45` lines and passing `ops/verify-harness.sh`.
