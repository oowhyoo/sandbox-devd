# 01: `read_file` Continuation and `write_file` Primitive

**What to build:** Deliver the Antigravity-aligned `devctl read_file` (with `--start-line`, `--end-line`, `--lines`, and `--offset` byte-offset continuation, minimal header without `sha256`) and `devctl write_file` (create-by-default, `--overwrite`, `--append`, auto parent directory creation within `pathguard`, inline `--content` or single-step stdin `<<'EOF'`) end-to-end across `internal/patch/`, `cmd/devd/`, `internal/audit/recorder.go`, and `cmd/devctl/`, including server-side `PerPathLocker` serialization for concurrent writes and `-C` before/after flag compatibility.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `devctl read_file <path>` supports `--start-line`, `--end-line`, `--lines A:B`, `--offset BYTES`, and `-N`, printing minimal path/range headers without `sha256` and clear continuation hints when truncated (AC-6).
- [ ] `devctl write_file <path>` rejects existing files with HTTP `409` and zero changes when neither `--overwrite` nor `--append` is passed, rejects `--overwrite` + `--append` together with `400`/exit `2`, and atomically creates, overwrites, or appends (including creating missing parent directories within `pathguard`) via `--content`, stdin `<<'EOF'`, or `-f` (AC-5).
- [ ] Concurrent `write_file` requests to the same canonical path serialize cleanly via `PerPathLocker` with zero corruption under `go test -race ./...`, while distinct paths execute without blocking each other.
- [ ] Both `devctl -C DIR <subcmd>` and `devctl <subcmd> -C DIR` work for `read_file` and `write_file`; legacy `devctl read` remains functional as a compatibility alias.
- [ ] Passive audit middleware records `op="write_file"` with compact path/mode/byte metadata (never raw file bodies) and rejects unauthorized or `pathguard`-forbidden paths with `401`/`403` (AC-10).
- [ ] Covered by `internal/patch/` unit tests and `tests/e2e/` black-box tests passing `go test -race ./...` and `GOOS=windows GOARCH=amd64 go vet ./...`.
