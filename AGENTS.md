# AGENTS.md

## Fast Commands

- Format & vet: `gofmt -w . && go vet ./...`
- Cross-OS static check: `GOOS=windows GOARCH=amd64 go vet ./...`
- Harness & AST gate: `go test ./ops/harnesscheck`
- Full race suite: `go test -race ./...`
- Audit logs (`~/.local/share/devd/audit.jsonl` + `.1~.4`): `devd audit [--since 24h] [--join-gauto <events.jsonl>] [--json]`
- Local deploy/release (always use to keep `devd`, `devctl`, `devctl-linux-amd64`, and recovery bundle in sync): `ops/deploy-local.sh`

## Core Invariants & Red Lines

- **Minimal dependencies:** Prefer Go standard library and official `golang.org/x/*` packages; avoid heavy third-party web or CLI frameworks.
- **Security skeleton (`internal/{config,auth,pathguard}`):** Never bind `devd` to `0.0.0.0`/`::` by default, store plaintext tokens, leak `Authorization`/`DEVD_*` into child envs/logs, or extract archives via shell `tar`.
- **Cross-platform runtime contracts:** `internal/clientembed` serves target-matched `devctl` binaries (`/v1/client?os=&arch=`) for `client_sha256` self-updates; `devctl --pool-daemon` multiplexes all commands over `pool.sock` (isolated per UID + config digest in `os.TempDir()` when `DEVCTL_STATE_DIR` is unset); `runner` isolates process trees (`Setpgid` on Unix, Win32 Job Objects on Windows) and defaults `PYTHONUNBUFFERED=1`; `jobs` reloads `meta.json` across restarts.
- **Complexity & tests:** Keep per-function cyclomatic/cognitive complexity `<= 15`, max nesting `<= 4`, max params `<= 5`, and verify edits through real-server `tests/e2e` black-box tests.

## Progressive Context Index (Load On Demand)

- Ubiquitous domain glossary: `GLOSSARY.md`
- Host deployment (Linux & Windows), HTTPS ingress, bundle & token ops: `docs/deploy.md`
- Package layout, security skeleton & import DAG: `ARCHITECTURE.md`
- Executable Architecture Decision Records: `docs/adr/`
- `devctl` CLI reference: `docs/references/devctl-usage.md`
- Client workflow skill template: `skill/SKILL.md`
- Gemini Web reflex & swarm orchestrator (`extras/gemini-auto/`): `extras/gemini-auto/AGENTS.md`
