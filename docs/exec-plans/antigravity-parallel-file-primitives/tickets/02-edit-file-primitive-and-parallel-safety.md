# 02: `edit_file` Single-File Parallel Primitive

**What to build:** Deliver the Antigravity-aligned `devctl edit_file <path>` primitive end-to-end (`POST /v1/edit`, `internal/patch/` `EditFile`, `cmd/devctl/edit_file.go`, and passive audit `op="edit_file"`), supporting single-step inline `--target`/`--replacement` and stdin `SEARCH/REPLACE` blocks for intra-file atomic multi-block edits, reusing `seek.go`'s 4-pass safe whitespace/punctuation matching with strict uniqueness enforcement (`--all` opt-in), CRLF/BOM preservation, nearest-match ±10-line numbered mismatch diagnostics, and parallel independence across distinct files.

**Blocked by:** 01 (`read_file` Continuation and `write_file` Primitive — reuses `PerPathLocker` and `-C` subcommand dispatch wiring)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `devctl edit_file <path>` applies single-line `--target`/`--replacement` edits and multi-line/multi-block `SEARCH/REPLACE` edits via stdin `<<'EOF'` (or optional `-f`) atomically to `<path>`, preserving CRLF/BOM and printing a unified diff (AC-1); `--dry-run` returns the diff without writing.
- [ ] All 4 `seek.go` tolerance passes enforce strict uniqueness at the matched tier: a unique match succeeds, while `>= 2` matches without `--all` abort the entire file edit with HTTP `409` listing all matched 1-based line numbers (AC-2).
- [ ] Any unmatched block aborts the entire file edit with zero writes, returning HTTP `422` and the closest ±10 numbered source lines around the nearest candidate window (AC-3).
- [ ] Parallel `devctl edit_file` calls on distinct files succeed/fail independently without cross-file rollback; parallel calls on the same canonical path serialize safely via `PerPathLocker` under `go test -race ./...` (AC-4).
- [ ] Passive audit middleware records `op="edit_file"` with compact path and edit count metadata; unauthorized or `pathguard`-forbidden targets fail with `401`/`403` and zero side effects (AC-10).
- [ ] Covered by `internal/patch/` unit tests and `tests/e2e/` parallel black-box tests passing `go test -race ./...` and `GOOS=windows GOARCH=amd64 go vet ./...`.
