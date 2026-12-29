# 04: Black-Box CLI Silence, Operator `devctl status --routes` & Skill/Doc Audit

**What to build:** Guarantee strict black-box `stdout`/`stderr` silence on normal calls (with concise single-line total-outage reporting and silent **Piggyback Telemetry**), add local `GET /_daemon/routes` introspection plus opt-in `devctl status --routes` for operators, and complete the `writing-for-agents` doc/skill audit.

**Blocked by:** 03 (Pre-Origin Failover Safety Boundary & Idempotent Hedged Read)

**Status:** ready-for-agent

**File Scope & Guardrails:**
- `cmd/devctl/daemon.go`, `cmd/devctl/runs.go`, `cmd/devctl/main.go`, `cmd/devctl/dispatch_test.go`
- `tests/e2e/multipath_routing_test.go`
- `docs/references/devctl-usage.md`, `docs/deploy.md`
- Audit-only (verify zero routing/failover/`DEVD_URL` sediment; do NOT add transport prose): `skill/SKILL.md`, `skill/facets/*.md`
- Constraints: Go stdlib + `golang.org/x/*` only; every Go file `<= 20,000 B` (`5,000` tokens); `skill/SKILL.md <= 45` lines; AST complexity `<= 15`, nesting `<= 4`, params `<= 5`.

## Acceptance Criteria

- [ ] Normal `devctl` commands (`run`, `read_file`, `write_file`, `edit_file`, `push`, `pull`, `job`, default `status`) emit zero routing, failover, circuit-breaker, or hedge messages to `stdout`/`stderr`, while continuing to record `ep` and `retries` silently via `X-Devctl-Meta` and **Piggyback Telemetry**.
- [ ] Total outage across all **Ingress Pool** paths emits a single concise `stderr` line (`devctl: unreachable across <N> paths (last: <err_cat>)`) and exits `1`.
- [ ] `poolDaemon` exposes local Unix-socket `GET /_daemon/routes` returning per-path `url`, `source` (`seed|advertised`), `state`, `active`, `ewma_ms`, `consec_failures`, `last_status`, `last_probe_age_ms`, and `cooldown_rem_ms`.
- [ ] `devctl status --routes` displays the compact per-path metrics table (and `devctl status --help` documents `--routes`), while default `devctl status` output remains unchanged.
- [ ] `docs/references/devctl-usage.md` documents `devctl status [--routes]` concisely, `docs/deploy.md` documents optional `ingress_urls` in `~/.config/devd/config.json` for host operators, and `skill/SKILL.md` + `skill/facets/*.md` remain free of routing/failover/`DEVD_URL` prose.
- [ ] Full verification passes:
  - `go test -race ./cmd/devctl/... ./cmd/devd/... ./internal/config/... ./internal/clientembed/... ./tests/e2e/...`
  - `GOOS=windows GOARCH=amd64 go vet ./...`
  - `go test ./ops/harnesscheck && ./ops/verify-harness.sh`
