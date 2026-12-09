# 01: Isolate Default `devctl` Pool Socket in Container-Local TempDir

**What to build:** Prevent cross-container Unix domain socket collisions when up to 5 concurrent Gemini Task-mode cloud sandboxes share `$HOME` by placing the default ephemeral `pool.sock` in container-local `os.TempDir()` scoped by UID and config-path digest, while preserving persistent endpoint/home caches in `~/.cache/devctl` and honoring `DEVCTL_STATE_DIR` overrides.

**Blocked by:** None (can start immediately).

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] When `DEVCTL_STATE_DIR` is unset, `sockPath()` in `cmd/devctl/config.go` resolves to `filepath.Join(os.TempDir(), fmt.Sprintf("devctl-%d-%s.sock", os.Getuid(), sha256Hex(configPath())[:8]))` (`0600`), while `endpointCachePath()` and `remoteHomeCachePath()` remain inside `~/.cache/devctl`.
- [ ] When `DEVCTL_STATE_DIR` is explicitly set, `sockPath()` continues resolving inside `DEVCTL_STATE_DIR` (with existing `> 106`-byte path fallback) so isolated test harnesses remain unchanged.
- [ ] Black-box E2E tests in `tests/e2e/failover_test.go` verify `devctl` creates its socket under `TMPDIR` / `os.TempDir()` when `DEVCTL_STATE_DIR` is unset, persists `remote_home.txt` under `$HOME/.cache/devctl`, and keeps distinct config paths isolated under a shared `$HOME`.
- [ ] `gofmt`, `go run ./ops/harnesscheck`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` all pass.
