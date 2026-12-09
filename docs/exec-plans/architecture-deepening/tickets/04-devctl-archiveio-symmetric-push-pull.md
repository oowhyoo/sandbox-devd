# 04: Cut Over devctl push/pull to internal/archiveio with Symmetric --include-all & Atomic Pull

**What to build:** Migrate `cmd/devctl/{push,pull,config}.go` to use `internal/archiveio`, add symmetric default directory exclusions and `--include-all` support to `devctl push`, replace in-place `O_TRUNC` local extraction in `devctl pull` with atomic bounded `ExtractTarGzSafe`, update CLI `--help` (`cmd/devctl/main.go`) and `docs/references/devctl-usage.md`, and lock symmetric push/pull filtering plus corrupted-stream file preservation in `tests/e2e/artifacts_dir_test.go`.

**Blocked by:** 03 (Shared internal/archiveio & Server Cutover)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `cmd/devctl/push.go`, `cmd/devctl/pull.go`, and `cmd/devctl/config.go` remove duplicated `precompressedExts`, tar packing/unpacking, and symlink validation in favor of `internal/archiveio` + `archiveio.LocalRootResolver`.
- [ ] `devctl push <dir> <remote>` omits `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` by default, and includes them when `--include-all` is passed; `devctl push --help` and `docs/references/devctl-usage.md` document `--include-all`.
- [ ] `devctl pull` writes extracted regular files atomically and enforces the 2 GiB extraction cap so mid-stream truncation or checksum/symlink errors never corrupt pre-existing destination files.
- [ ] New black-box E2E cases in `tests/e2e/artifacts_dir_test.go` verify default vs. `--include-all` directory `devctl push` and atomic preservation on failed pull; `./ops/verify-harness.sh`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` all pass.
