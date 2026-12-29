# 03: Pre-Origin Failover Safety Boundary & Idempotent Hedged Read

**What to build:** Enforce the zero-double-execute **Pre-Origin Failover** boundary on all side-effecting calls (`run`, `write_file`, `edit_file`, `push`, `job start`, `job cancel`) and implement bounded **Hedged Read** strictly for idempotent read-only `GET` calls (`status`, `read_file`, `pull`, `/v1/client`, `job list/get`).

**Blocked by:** 02 (Dynamic Route Scorer, Anti-Flap Hysteresis & Active-Session /healthz Probing)

**Status:** ready-for-agent

**File Scope & Guardrails:**
- `cmd/devctl/routing_exec.go` *(new cohesive module)*, `cmd/devctl/routing_exec_test.go` *(new)*
- `cmd/devctl/daemon.go`, `cmd/devctl/failover_status_test.go`
- `tests/e2e/failover_test.go`, `tests/e2e/multipath_routing_test.go`
- Constraints: Go stdlib + `golang.org/x/*` only; every Go file `<= 20,000 B` (`5,000` tokens); AST complexity `<= 15`, nesting `<= 4`, params `<= 5`.

## Acceptance Criteria

- [ ] `httptrace.ClientTrace` tracks whether request headers/bytes were written (`WroteHeaders`/`WroteRequest`) so **Pre-Origin Failover** auto-switches paths on side-effecting calls ONLY on pre-write transport errors (DNS/TCP/TLS/proxy dial) or edge-unreachable statuses (`521`, `522`, `523`, `525`, `526`, `530`).
- [ ] Ambiguous post-send failures (`502`, `503`, `504`, `520`, `524`, post-write EOF/reset, or `ResponseHeaderTimeout`) on side-effecting calls NEVER auto-retry; they trip the path's circuit breaker in **Route Scorer** (protecting subsequent calls) and surface the error directly to the caller.
- [ ] **Hedged Read** activates ONLY on idempotent `GET` requests when `>= 2` non-open **Ingress Pool** paths exist, launching at most one secondary `GET` to the next-best healthy path after `clamp(2*primaryEWMA, 300ms, 1500ms)` (default `750ms`, overridable via `DEVCTL_HEDGE_DELAY_MS`), streaming the first valid response and immediately canceling/draining the losing branch.
- [ ] `POST`, `PUT`, and `DELETE` requests never trigger **Hedged Read** even when response headers exceed the hedge delay.
- [ ] Unit and E2E tests prove: (a) zero double execution on `POST /v1/runs`, `write_file`, and `edit_file` under `502`/`504`/mid-flight EOF (with subsequent call routed to healthy peer), (b) automatic failover on `530`/TCP-refused, and (c) **Hedged Read** returning fast from secondary when primary headers stall while canceling the primary request.
- [ ] Verification passes:
  - `go test -race ./cmd/devctl/...`
  - `go test -race ./tests/e2e -run "TestFailover|TestPreOrigin|TestHedgedRead"`
  - `go test ./ops/harnesscheck && ./ops/verify-harness.sh`
