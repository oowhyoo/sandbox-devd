# AGENTS.md

Native Go remote execution daemon (`devd`) and persistent multiplexed CLI (`devctl`) with strict security isolation and cross-platform support.
Quality bar: `PRODUCTION` (fight entropy; leave touched modules cleaner than you found them).

## Fast Commands (Prefer File-Scoped Checks)

- Format + single-package vet (<3s): `gofmt -l <file> && go vet ./<pkg>/...`
- Cross-OS static check: `GOOS=windows GOARCH=amd64 go vet ./...`
- Single-package test (default loop): `go test ./<pkg> -run <TestRegex>`
- Harness & AST gate: `go test ./ops/harnesscheck`
- Change-time harness check: `./ops/verify-harness.sh`
- Full race suite (before final PR or skeleton edits): `go test -race ./...`
- Audit logs (`~/.local/share/devd/audit.jsonl` + `.1~.4`): `devd audit [--since 24h] [--join-gauto <events.jsonl>] [--json]`
- Local deploy/release (keeps `devd`, `devctl`, `devctl-linux-amd64`, and recovery bundle in sync): `ops/deploy-local.sh`

## Plan Mode

- Keep plans extremely concise; sacrifice grammar for concision.
- End every plan with a numbered list of unresolved questions, if any.

## Ask First (Human Checkpoint Required)

- Modifying the Immutable Security Skeleton (`internal/{config,auth,pathguard,archiveio}`).
- Changing HTTP wire contracts, token/auth schemes, `allowed_roots`, or adding third-party dependencies.
- Altering guardrail configs, hooks, `.claude/settings.json`, or CI workflows.

## Core Invariants & Red Lines

- **Minimal dependencies:** Prefer Go standard library and official `golang.org/x/*` packages; avoid heavy third-party web or CLI frameworks.
- **Security skeleton (`internal/{config,auth,pathguard,archiveio}`):** Never bind `devd` to `0.0.0.0`/`::` by default, store plaintext tokens, leak `Authorization`/`DEVD_*` into child envs/logs, or extract archives via shell `tar`.
- **Cross-platform runtime contracts:** `internal/clientembed` serves target-matched `devctl` binaries (`/v1/client?os=&arch=`) for `client_sha256` self-updates; `devctl --pool-daemon` multiplexes commands over `pool.sock` (isolated per UID + config digest in `os.TempDir()` when `DEVCTL_STATE_DIR` is unset); `runner` isolates process trees (`Setpgid` on Unix, Win32 Job Objects on Windows) and defaults `PYTHONUNBUFFERED=1`; `jobs` reloads `meta.json` across restarts.
- **Extras isolation:** Leave `extras/gemini-auto/` untouched during Go core changes; it carries its own `AGENTS.md` and `ops/verify-harness.sh`.
- **Verification discipline:** Verify behavior changes through real-server `tests/e2e` black-box tests alongside package unit tests.

## Progressive Context Index (Load On Demand)

- Package layout, security skeleton & import DAG -> read `ARCHITECTURE.md`
- Fresh-context PR review criteria -> read `REVIEW.md`
- Ubiquitous domain glossary -> read `GLOSSARY.md`
- Host deployment (Linux & Windows), HTTPS ingress, bundle & token ops -> read `docs/deploy.md`
- Executable Architecture Decision Records (matching `applies_to`) -> read `docs/adr/`
- `devctl` CLI reference -> read `docs/references/devctl-usage.md`
- Client workflow skill template -> read `skill/SKILL.md`
- Gemini Web reflex & swarm orchestrator -> read `extras/gemini-auto/AGENTS.md`
