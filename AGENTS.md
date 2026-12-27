# AGENTS.md

Native Go remote execution daemon (`devd`) and persistent multiplexed CLI (`devctl`) with strict security isolation and cross-platform support.

## Fast Commands (Prefer File-Scoped Checks)

- Format + single-package vet (<3s): `gofmt -l <file> && go vet ./<pkg>/...`
- Cross-OS static check: `GOOS=windows GOARCH=amd64 go vet ./...`
- Single-package test (default loop): `go test ./<pkg> -run <TestRegex>`
- Harness & AST gate: `go test ./ops/harnesscheck`
- Change-time harness check: `./ops/verify-harness.sh`
- Full race suite (before final PR or skeleton edits): `go test -race ./...`
- Audit logs (`~/.local/share/devd/audit.jsonl` + `.1~.4`): `devd audit [--since 24h] [--join-gauto <events.jsonl>] [--json]`
- Local deploy/release (keeps `devd`, `devctl`, `devctl-linux-amd64`, and recovery bundle in sync): `ops/deploy-local.sh`

## Ask First (Human Checkpoint Required)

- Modifying the Immutable Security Skeleton (`internal/{config,auth,pathguard,archiveio}`).
- Changing HTTP wire contracts, token/auth schemes, `allowed_roots`, or adding third-party dependencies.
- Altering guardrail configs, hooks, `.claude/settings.json`, or CI workflows.

## Core Invariants & Red Lines

- **Minimal dependencies:** Use Go standard library and official `golang.org/x/*` packages; avoid heavy third-party web or CLI frameworks.
- **Security skeleton (`internal/{config,auth,pathguard,archiveio}`):** Bind `devd` to loopback (`127.0.0.1:19443`) by default, hash stored keys/tokens, scrub `Authorization`/`DEVD_*` from child envs and logs, and extract archives in pure Go (never shell `tar`).
- **Cross-platform runtime contracts:** Preserve `clientembed` self-update parity, `pool.sock` per-UID/config isolation, OS-isolated process trees (`Setpgid` / Win32 Job Objects), and `jobs` restart persistence (details in `ARCHITECTURE.md`).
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
- Multi-account Gemini Web runtime & Norn (`gtask`/`gswarm`) control plane -> read `extras/gemini-auto/AGENTS.md`
