# 01: Unauthenticated /healthz, Server-Advertised Ingress & Additive Ingress Pool

**What to build:** Expose unauthenticated `GET /healthz` (and `/devd/healthz`) on `devd`, add optional `https://`-validated **Server-Advertised Ingress** (`ingress_urls`) to `devd` config and authenticated `GET /v1/health`, and implement the additive **Ingress Pool** merge and atomic `0600` local cache (`<stateDir>/ingress_cache.json`) in `devctl` without deleting local `config.json` seed URLs.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

**File Scope & Guardrails:**
- `internal/config/config.go`, `internal/config/config_test.go` *(Human-Owned Immutable Security Skeleton: request human checkpoint before merging skeleton edits)*
- `internal/clientembed/health.go`, `internal/clientembed/client_test.go`
- `cmd/devd/main.go`
- `cmd/devctl/ingress_pool.go` *(new cohesive file)*, `cmd/devctl/ingress_pool_test.go` *(new)*, `cmd/devctl/config.go`, `cmd/devctl/daemon.go`, `cmd/devctl/runs.go`
- `tests/e2e/multipath_ingress_test.go` *(new)*
- Constraints: Go stdlib + `golang.org/x/*` only; every Go file `<= 20,000 B` (`5,000` tokens); AST complexity `<= 15`, nesting `<= 4`, params `<= 5`.

## Acceptance Criteria

- [ ] `internal/config.Config` adds optional `IngressURLs []string` (`json:"ingress_urls,omitempty"`), and `config.Validate` enforces `https://`-only, non-empty host, zero userinfo/query/fragment, `<= 16` unique normalized entries, each `<= 256` bytes.
- [ ] `devd` serves unauthenticated `GET /healthz` (and `/devd/healthz` via `stripDevdPrefix` before `auth.MiddlewareWithAudit`) returning `200 OK` with `{"ok":true}\n`, exposing zero host/auth/ingress metadata and writing zero `audit.jsonl` records.
- [ ] Authenticated `GET /v1/health` returns `"ingress_urls"` only when configured (`omitempty`), and omits the field when empty.
- [ ] `cmd/devctl/ingress_pool.go` merges local `config.json` seed URLs (`base_url` + `fallback_urls`, accepting `failover_cooldown_sec` backward-compatibly) additively with validated `https://`-only **Server-Advertised Ingress** persisted atomically (`0600`) to `<stateDir>/ingress_cache.json`; invalid/non-`https://` advertised URLs are silently ignored and local seed URLs are never deleted.
- [ ] Authenticated `/v1/health` responses received by `cmdStatus` and `poolDaemon` refresh `<stateDir>/ingress_cache.json` and update the live **Ingress Pool**.
- [ ] Verification passes:
  - `go test -race ./internal/config/... ./internal/clientembed/... ./cmd/devd/... ./cmd/devctl/...`
  - `go test -race ./tests/e2e -run TestMultipathIngress`
  - `go test ./ops/harnesscheck && ./ops/verify-harness.sh`
