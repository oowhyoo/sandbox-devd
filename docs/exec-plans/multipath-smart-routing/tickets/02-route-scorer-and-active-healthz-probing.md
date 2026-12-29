# 02: Dynamic Route Scorer, Anti-Flap Hysteresis & Active-Session /healthz Probing

**What to build:** Replace `poolDaemon`'s blind `180s` `endpoint.json` snap-back with a dynamic **Route Scorer** that ranks all **Ingress Pool** URLs as peers using EWMA response-header latency, per-path circuit breakers, anti-flap hysteresis, and active-session `/healthz` probing (exiting cleanly on the existing `300s` idle timeout).

**Blocked by:** 01 (Unauthenticated /healthz, Server-Advertised Ingress & Additive Ingress Pool)

**Status:** ready-for-agent

**File Scope & Guardrails:**
- `cmd/devctl/router.go` *(new cohesive module)*, `cmd/devctl/router_test.go` *(new)*
- `cmd/devctl/daemon.go`, `cmd/devctl/config.go`
- `tests/e2e/multipath_routing_test.go` *(new)*
- Constraints: Go stdlib + `golang.org/x/*` only; every Go file `<= 20,000 B` (`5,000` tokens); AST complexity `<= 15`, nesting `<= 4`, params `<= 5`.

## Acceptance Criteria

- [ ] `cmd/devctl/router.go` implements **Route Scorer** with per-path state (`healthy`, `degraded`, `open`, `half_open`), EWMA response-header latency (`alpha = 0.3`), exponential circuit-breaker cooldown (`15s` -> `30s` -> `60s` -> `120s` cap), and single-path safety (never permanently locks out a sole configured endpoint).
- [ ] Anti-flap hysteresis keeps the active `healthy` path sticky unless it degrades/opens OR a `healthy` challenger beats active EWMA by `>= 25%` AND `>= 50ms` after a `>= 30s` dwell window; blind time-based snap-back to `base_url` is removed while `config.json` `failover_cooldown_sec` remains accepted without error.
- [ ] `poolDaemon.backgroundLoop` runs low-frequency `GET /healthz` probes (`5s` timeout, `>= 30s` per non-active/open path) across **Ingress Pool** paths ONLY while `poolDaemon` is running (zero permanent daemon; exits on existing `300s` idle timeout), falling back cleanly to authenticated `/v1/health` if a legacy `devd` returns `404`/`401`.
- [ ] Upstream `http.Transport.ResponseHeaderTimeout` is tightened from `60s` to `15s` without bounding streaming response body duration.
- [ ] Unit tests (with injectable clock) and E2E tests verify EWMA ranking, circuit-breaker open/half-open/close transitions, hysteresis stability, no blind snap-back, and pre-call detection of silent `530` stalls via `/healthz` probing.
- [ ] Verification passes:
  - `go test -race ./cmd/devctl/...`
  - `go test -race ./tests/e2e -run TestRouteScorer`
  - `go test ./ops/harnesscheck && ./ops/verify-harness.sh`
