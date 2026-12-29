# Black-Box Multi-Path Smart Routing and Pre-Origin Failover

## 1. Problem & Release Scope

- **Problem Statement:** Single-tunnel ingress (`cloudflared` over residential ISP or proxy nodes) suffers intermittent silent stalls (`HTTP 530`), late-night disconnects, and high tail latency, even when the host already exposes multiple heterogeneous HTTPS paths (Tailscale Funnel, Cloudflare CDN to IPv6 Caddy, and Cloudflare Tunnel). Currently, `devctl` retries `base_url` twice sequentially before trying fallbacks, waits up to `60s` on hung response headers, blindly retries ambiguous `502`/`503`/`504`/`520`/`524` responses on side-effecting calls, and snaps back to `base_url` after `180s` regardless of path health.
- **Solution & Release Boundary:** Replace static cooldown failover with a black-box **Ingress Pool** and dynamic **Route Scorer** inside `poolDaemon` (EWMA response-header latency, per-path circuit breaker, anti-flap hysteresis, and active-session `/healthz` probing), enforce **Pre-Origin Failover** for side-effecting calls, add bounded **Hedged Read** for idempotent GETs, expose optional **Server-Advertised Ingress** (`ingress_urls`) on authenticated `/v1/health`, keep normal CLI output strictly silent while adding operator opt-in `devctl status --routes`, and audit agent-facing skills/docs per `writing-for-agents`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Run a permanent background daemon outside `poolDaemon`'s existing `300s` idle timeout.
- DO NOT: Auto-retry or hedge side-effecting calls (`run`, `write_file`, `edit_file`, `push`, `job start`, `job cancel`) after request bytes have been written to the upstream connection or on ambiguous `502`/`503`/`504`/`520`/`524` responses.
- DO NOT: Break backward compatibility with existing client `config.json` (`base_url`, `fallback_urls`, optional `failover_cooldown_sec`) or older `devd` servers lacking `/healthz` or `ingress_urls`.
- DO NOT: Emit routing, failover, circuit-breaker, or hedge diagnostics to `devctl` `stdout`/`stderr` during normal calls.
- DO NOT: Add multi-path routing descriptions, failover instructions, or negative `DEVD_URL` prohibitions to always-loaded `skill/SKILL.md`.
- DO NOT: Add third-party dependencies beyond Go stdlib and `golang.org/x/*`, or touch `extras/gemini-auto/`.

## 3. User Stories

1. As a `devctl` caller (AI agent or script), I want every command to route automatically over the healthiest, lowest-latency **Ingress Pool** path without printing transport chatter or requiring manual URL switches, so that tunnel stalls stay invisible.
2. As a `devctl` caller running mutating operations (`run`, `write_file`, `edit_file`, `push`, `job start`), I want **Pre-Origin Failover** to switch paths only when failure is provably pre-origin and never double-execute after send, so that remote host state cannot be corrupted.
3. As a `devctl` caller running read-only operations (`status`, `read_file`, `pull`), I want **Hedged Read** to race a single secondary path if primary headers stall, so that tail-latency spikes do not stall interactive reads.
4. As a host operator, I want to add or rotate host HTTPS paths via `ingress_urls` in `~/.config/devd/config.json` (**Server-Advertised Ingress**) and inspect live path health via `devctl status --routes`, without regenerating `devctl-bundle.tar.gz` across sandboxes.

## 4. Architecture & Contract Decisions

### 4.1 Owning Slices & Reused Modules

- **`internal/config/` (Immutable Security Skeleton — Human Checkpoint Required):** Add optional `IngressURLs []string` (`json:"ingress_urls,omitempty"`) to `config.Config` with strict `https://`-only validation in `config.Validate`.
- **`internal/clientembed/`:** Add optional `IngressURLs []string` (`json:"ingress_urls,omitempty"`) to `HealthResponse` via `NewHealthHandler(ingressURLs []string)` (preserving `HandleHealth` compatibility).
- **`cmd/devd/`:** Mount unauthenticated `GET /healthz` inside `stripDevdPrefix` BEFORE `auth.MiddlewareWithAudit` (handling both `/healthz` and `/devd/healthz`), and wire `cfg.IngressURLs` into authenticated `GET /v1/health`.
- **`cmd/devctl/`:** Decompose cleanly across cohesive files (`<= 20,000 B` / `5,000` tokens per file; AST limits: cyclomatic `<= 15`, cognitive `<= 15`, nesting `<= 4`, params `<= 5`):
  - `cmd/devctl/ingress_pool.go`: **Ingress Pool** normalization, additive merge, and atomic `0600` cache (`<stateDir>/ingress_cache.json`).
  - `cmd/devctl/router.go`: **Route Scorer** (EWMA latency, circuit breaker, anti-flap hysteresis, and route snapshot).
  - `cmd/devctl/routing_exec.go`: **Pre-Origin Failover** classifier, `httptrace` send-boundary tracker, and **Hedged Read** coordinator.
  - `cmd/devctl/daemon.go`, `config.go`, `runs.go`, `main.go`: integrate **Ingress Pool**, **Route Scorer**, active-session `/healthz` probing, `GET /_daemon/routes`, and `devctl status --routes`.

### 4.2 Ingress Pool & Server-Advertised Ingress Contract

- **Additive Merge:** `IngressPool = dedup(normalize(config.BaseURL, config.FallbackURLs...) + normalizeHTTPS(cachedAdvertisedURLs...))`.
  - Local `config.json` seed URLs are never deleted by **Server-Advertised Ingress** updates and remain valid even if they use `http://127.0.0.1` / `http://localhost` (loopback/E2E tests).
  - `config.json` continues to accept `base_url`, `fallback_urls`, and optional `failover_cooldown_sec` (parsed without error; blind time-based snap-back is removed).
- **Server-Advertised Ingress Validation (both server `config.Validate` and client merge):**
  - Scheme MUST be `https` (case-insensitive normalized to `https://`).
  - Non-empty host required; userinfo, query string, and fragment are forbidden; trailing `/` stripped.
  - Hard cap: `<= 16` unique entries, each `<= 256` bytes. Invalid entries from a remote response are silently ignored on the client; invalid entries in host `config.json` fail `config.Validate`.
- **Wire Contract:**
  - `GET /healthz` (unauthenticated, no `audit.jsonl` entry): `200 OK`, `Content-Type: application/json; charset=utf-8`, body `{"ok":true}\n`. Never exposes `ingress_urls` or host metadata.
  - `GET /v1/health` (authenticated): appends `"ingress_urls":["https://..."]` ONLY when configured (`omitempty`).
  - Client persists validated advertised URLs atomically (`0600`) to `<stateDir>/ingress_cache.json` (`{"urls":["https://..."],"updated_at":<unix_sec>}`) and refreshes the active **Ingress Pool** in memory.

### 4.3 Route Scorer Contract

All **Ingress Pool** entries are ranked as peers inside `poolDaemon` with zero blind snap-back to `base_url`:

- **Per-Path State Machine:** `healthy` | `degraded` | `open` | `half_open`.
  - Initial state: `healthy` (EWMA uninitialized = `0`, treated neutrally until first observation).
  - EWMA response-header latency (`headers_ms`): `ewma = alpha*sample + (1-alpha)*ewma` with `alpha = 0.3` (first sample seeds `ewma = sample`).
  - **Circuit Breaker:**
    - Trips to `open` immediately on ambiguous post-send failure (`502`/`503`/`504`/`520`/`524` or post-write EOF/timeout) OR after `2` consecutive pre-origin/probe failures (or `1` pre-origin failure when another healthy peer exists, marking `degraded` on 1st and `open` on 2nd consecutive failure; probing/failover immediately skips `degraded` behind `healthy` peers).
    - Cooldown backoff: `15s` -> `30s` -> `60s` -> capped at `120s` per consecutive open cycle; resets on any `200`/`healthy` observation.
    - When cooldown elapses, state transitions to `half_open`; a single successful `/healthz` or `2xx` call transitions back to `healthy`, while failure re-opens with the next backoff step.
    - Single-path pool (`len(pool) == 1`): never permanently blocks requests; always permits attempts when no peer is available.
- **Anti-Flap Hysteresis:**
  - The current active healthy path stays sticky unless: (a) it leaves `healthy` state (`degraded` or `open`), OR (b) a `healthy` challenger with initialized EWMA has `ewma_challenger <= 0.75 * ewma_active` AND `ewma_active - ewma_challenger >= 50ms`, AND at least `30s` (`dwellWindow`) have elapsed since the last active-path switch.
- **Active-Session `/healthz` Probing:**
  - Runs inside `poolDaemon.backgroundLoop` ONLY while `poolDaemon` is running (exits cleanly on the existing `300s` `idleTimeout` with zero permanent daemon).
  - On each `12s` keepalive tick, probes due non-active or `open`/`half_open` paths (minimum `30s` interval per path; active path probed if `wireAge >= 12s` with `5s` probe timeout).
  - Probe targets `GET <path>/healthz` (unauthenticated). On `404` or `401` (legacy `devd`), falls back to authenticated `GET <path>/v1/health?<target>` (which `audit.Recorder` already suppresses when `op != "status"`).
  - Upstream `http.Transport.ResponseHeaderTimeout` is tightened from `60s` to `15s` (bounding time-to-first-header only; streaming response bodies remain unbounded).

### 4.4 Pre-Origin Failover & Hedged Read Contract

- **Request Safety Classification:**
  - **Idempotent Read-Only (`GET`):** `/v1/health`, `/v1/read`, `/v1/artifacts`, `/v1/client`, `/v1/jobs`, `/v1/jobs/{job_id}`. Eligible for both **Pre-Origin Failover** and **Hedged Read**.
  - **Side-Effecting (Non-GET):** `POST /v1/runs`, `POST /v1/write`, `POST /v1/edit`, `PUT /v1/artifacts`, `POST /v1/jobs`, `DELETE /v1/jobs/{job_id}`. Strictly governed by **Pre-Origin Failover**; **Hedged Read** is forbidden.
- **Pre-Origin Failover Boundary:**
  - Attach `httptrace.ClientTrace` tracking `wroteAny` (`WroteHeaders` or `WroteRequest` fired).
  - **Provably Pre-Origin (auto-switch allowed):**
    1. Transport error before `wroteAny` (DNS lookup error, TCP dial refusal/timeout, TLS handshake/cert error, proxy connect error).
    2. Edge-unreachable HTTP status codes: `521`, `522`, `523`, `525`, `526`, `530`.
  - **Ambiguous Post-Send (auto-retry FORBIDDEN on side-effecting calls):**
    1. HTTP `502`, `503`, `504`, `520`, `524`.
    2. Any transport error after `wroteAny == true` (mid-flight EOF, connection reset, `ResponseHeaderTimeout`).
    - Action: trip the path's circuit breaker in **Route Scorer** (so subsequent calls avoid it) and return the error/response directly to the caller.
- **Hedged Read Contract (Idempotent GETs Only):**
  - Active only when `len(nonOpenPeers) >= 2` and request method is `GET`.
  - Hedge delay threshold: `clamp(2 * primaryEWMA, 300ms, 1500ms)` (default `750ms` when primary EWMA is uninitialized; overridable in tests via `DEVCTL_HEDGE_DELAY_MS`).
  - Fires at most **1** speculative secondary `GET` to the next-best healthy peer if primary response headers have not arrived by the threshold.
  - First branch returning a non-pre-origin HTTP response wins and streams back; the losing branch's context is canceled immediately and its response body (if any) is drained/closed.

### 4.5 Black-Box Output, Operator Introspection & Skill/Doc Audit

- **Strict Black-Box CLI Output:** Normal calls emit zero routing, failover, circuit-breaker, or hedge messages to `stdout`/`stderr`. Path host (`ep`) and retry count (`retries`) continue flowing silently via `X-Devctl-Meta` and **Piggyback Telemetry**.
- **Total Outage Summary:** When all **Ingress Pool** paths are exhausted, `devctl` emits a single concise line to `stderr`: `devctl: unreachable across <N> paths (last: <err_cat>)` and exits `1`.
- **Operator Opt-In (`devctl status --routes`):**
  - `poolDaemon` exposes local-only Unix socket `GET /_daemon/routes` returning JSON: `{"routes":[{"url":"...","source":"seed|advertised","state":"healthy|degraded|open|half_open","active":true,"ewma_ms":42,"consec_failures":0,"last_status":200,"last_probe_age_ms":1200,"cooldown_rem_ms":0}]}`.
  - `devctl status` (default) preserves its existing single-line `ok=true ...` format unchanged.
  - `devctl status --routes` appends a compact per-path table (URL, source, state, active `*`, `ewma_ms`, failures, cooldown) after the health line (or prints routes even if health fails, exiting non-zero on failure).
- **`writing-for-agents` Skill & Doc Pruning Audit:**
  - `skill/SKILL.md` (currently 15 lines, `<= 45` cap) and `skill/facets/*.md`: verified clean of single-URL, `DEVD_URL`, and manual-failover sediment; MUST NOT add multi-path descriptions or negative `DEVD_URL` prohibitions.
  - `docs/references/devctl-usage.md`: update `devctl status` entry concisely to `devctl status [--routes]` (operator opt-in only, no routing tutorial).
  - `docs/deploy.md`: document optional `ingress_urls` in `~/.config/devd/config.json` for host operators alongside existing multi-path reverse-proxy guidance.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Cold Start / Single Path` | Only `base_url` configured, no cached `ingress_urls` | Routes to `base_url`; no hedging; circuit breaker never permanently blocks sole path. |
| `Pre-Origin Edge Stall` | Primary returns `530`/`522` or TCP/TLS dial fails before write | Marks primary `degraded`/`open`; auto-switches to next healthy peer (even for `run`/`write_file`/`edit_file`); zero `stdout`/`stderr` chatter. |
| `Ambiguous Post-Send Write Failure` | `POST /v1/runs` or `edit_file` gets `502`/`504` or EOF after `WroteHeaders` | Trips path circuit breaker for subsequent calls; does NOT retry; surfaces HTTP status/error directly to caller. |
| `Slow Read Header (Hedged Read)` | `GET /v1/read` or `status` waits `> hedge_delay` with `>= 2` healthy peers | Fires 1 secondary GET to next-best peer; streams first valid response; cancels losing branch immediately; zero `stdout`/`stderr` chatter. |
| `Circuit Recovery via Probe` | `open` path cooldown expires during active `poolDaemon` session | `backgroundLoop` probes `/healthz` (`half_open`); `200 OK` restores `healthy` without impacting user commands. |
| `Invalid Advertised Ingress` | Remote `/v1/health` returns `http://` or malformed URL in `ingress_urls` | Client silently drops invalid entry, preserves all local `config.json` seed URLs; host `config.Validate` rejects invalid `ingress_urls` at startup. |
| `Total Outage` | All **Ingress Pool** paths fail | Emits single line `devctl: unreachable across <N> paths (last: <err_cat>)` to `stderr`, records **Unreachable Failure** via **Piggyback Telemetry**, exits `1`. |
| `Legacy devd Server` | `devd` lacks `/healthz` (`404`/`401`) or `ingress_urls` | Probe falls back to authenticated `/v1/health`; client operates normally using local `config.json` seed URLs. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Additive Ingress Pool):** WHEN authenticated `GET /v1/health` returns valid `https://` `ingress_urls` THE SYSTEM SHALL persist them atomically (`0600`) in `<stateDir>/ingress_cache.json` and merge them additively with `config.json` seed URLs without ever deleting seed URLs or accepting non-`https://` advertised URLs.
- **AC-2 (Dynamic Peer Scoring & No Blind Snap-Back):** WHILE `poolDaemon` runs with `>= 2` **Ingress Pool** paths THE SYSTEM SHALL rank peers by **Route Scorer** (health state, circuit breaker, EWMA latency, `25%` + `50ms` + `30s` anti-flap hysteresis) and SHALL NOT snap back to `base_url` solely because a fixed `180s` timer expired.
- **AC-3 (Active-Session `/healthz` Probing):** WHILE `poolDaemon` is active THE SYSTEM SHALL probe **Ingress Pool** paths via unauthenticated `GET /healthz` (falling back to `/v1/health` on `404`/`401`) to detect `530` stalls and circuit recoveries, and SHALL exit cleanly after `300s` idle with zero permanent background daemon.
- **AC-4 (Pre-Origin Failover Safety):** WHEN a side-effecting call (`run`, `write_file`, `edit_file`, `push`, `job start`) fails before request bytes are written or receives `521`/`522`/`523`/`525`/`526`/`530` THE SYSTEM SHALL auto-switch to the next healthy peer; WHEN it receives `502`/`503`/`504`/`520`/`524` or post-write EOF/timeout THE SYSTEM SHALL trip the path circuit breaker and SHALL NOT replay the request.
- **AC-5 (Hedged Read Isolation):** WHEN an idempotent `GET` (`status`, `read_file`, `pull`) waits beyond the hedge threshold with `>= 2` healthy peers THE SYSTEM SHALL issue at most one secondary `GET` to the next-best peer and cancel the losing branch on first valid response; THE SYSTEM SHALL NEVER issue hedged requests for `POST`, `PUT`, or `DELETE`.
- **AC-6 (Black-Box Silence & Operator Opt-In):** WHEN failover or **Hedged Read** succeeds on any normal command THE SYSTEM SHALL emit zero routing messages to `stdout`/`stderr`; WHEN all paths fail THE SYSTEM SHALL emit one concise summary line to `stderr`; WHEN an operator runs `devctl status --routes` THE SYSTEM SHALL display per-path state, source, EWMA latency, failure count, and cooldown from `/_daemon/routes`.
- **AC-7 (Skill & Harness Compliance):** WHEN the implementation completes THE SYSTEM SHALL leave `skill/SKILL.md` free of routing/failover/`DEVD_URL` prose (`<= 45` lines), keep all modified Go files `<= 20,000 B` within AST limits, and pass `./ops/verify-harness.sh` and `go test -race ./cmd/devctl/... ./cmd/devd/... ./internal/config/... ./internal/clientembed/... ./tests/e2e/...`.

## 7. Testing Decisions & Seams

- **Public Seams:**
  1. `internal/config.Validate` & `internal/clientembed.NewHealthHandler`: unit tests for `ingress_urls` validation and `omitempty` JSON serialization.
  2. `cmd/devctl` (`IngressPool`, `RouteScorer`, `PreOriginClassifier`, `HedgedRead`, `poolDaemon` HTTP handler): deterministic unit tests with injectable clock and `httptest.Server` stubs (no mocking of internal collaborators).
  3. `tests/e2e/` (`failover_test.go`, `multipath_ingress_test.go`, `multipath_routing_test.go`): black-box tests driving the compiled `devctl` binary against real ephemeral `devd` processes and `httptest` edge proxies simulating `530`, `502`/`504`, mid-flight EOF, slow headers, and total outage.
- **Prior Art:** Mirror `tests/e2e/failover_test.go` (`setupMultiFailoverEnv`, `newStatusStubServer`, `newHeaderInspectingProxy`), `cmd/devctl/failover_status_test.go`, and `internal/clientembed/client_test.go`.
