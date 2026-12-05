# AGENTS.md

## Fast Commands

- Format & vet: `gofmt -w . && go vet ./...`
- Harness & AST gate: `./ops/verify-harness.sh`
- Targeted E2E test: `go test ./tests/e2e -run <TestRegex> -v`
- Full race suite: `go test -race ./...`

## Core Invariants & Red Lines

- **Zero external Go dependencies:** Keep `go.mod` free of `require` directives; build `cmd/devd` and `cmd/devctl` with the Go standard library only.
- **Security skeleton (`internal/{config,auth,pathguard}`):** Never bind `devd` to `0.0.0.0`/`::` by default, store plaintext tokens, weaken `0600` config checks, leak `Authorization`/`DEVD_*` into child envs/logs, or extract archives via shell `tar`.
- **Client & runtime contracts:** `internal/clientembed` serves sibling `devctl` at `/v1/client` for `client_sha256` self-updates; `devctl --pool-daemon` multiplexes all commands over `pool.sock`; `runner` defaults `PYTHONUNBUFFERED=1` with `-pgid` cleanup; `jobs` reloads `meta.json` across restarts.
- **Complexity & tests:** Keep per-function cyclomatic/cognitive complexity `<= 15`, max nesting `<= 4`, max params `<= 5`, and verify edits through real-server `tests/e2e` black-box tests.

## Progressive Context Index (Load On Demand)

- Host deployment, prerequisites, HTTPS ingress, bundle & token ops: `docs/deploy.md`
- Package layout, security skeleton & import DAG: `ARCHITECTURE.md`
- Executable Architecture Decision Records: `docs/adr/`
- Python `devx` SDK & `devctl` CLI reference: `docs/references/devctl-usage.md`
- Client workflow skill template: `skill/SKILL.md`
