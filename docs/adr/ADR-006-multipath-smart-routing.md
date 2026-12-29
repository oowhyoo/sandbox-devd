---
id: ADR-006
applies_to: ["cmd/devctl/**/*", "cmd/devd/**/*", "internal/config/**/*", "skill/**/*"]
status: accepted
---

# Black-Box Multi-Path Smart Routing and Pre-Origin Failover

## Context

Single-tunnel ingress (`cloudflared` over residential ISP or proxy nodes) suffers intermittent silent stalls (`HTTP 530`), late-night disconnects, and high tail latency, while the host already exposes multiple heterogeneous zero-cost HTTPS paths (Tailscale Funnel, Cloudflare CDN dual-stack to IPv6 Caddy `:2053`, and Cloudflare Tunnel). Previously, `devctl` retried `base_url` twice sequentially before trying fallbacks, waited up to 60s on hung response headers, and snapped back blindly to `base_url` after 180s regardless of path health. Exposing path selection or retry diagnostics to downstream AI agents or scripts also wastes caller attention and invites brittle manual URL overrides.

## Rules

- MUST: Treat all configured **Ingress Pool** URLs as dynamic peers ranked by **Route Scorer** (health state, circuit breaker, smoothed response-header latency, and anti-flap hysteresis) inside `poolDaemon`, removing blind time-based snap-back to `base_url` while keeping `config.json` (`base_url` + `fallback_urls`) 100% backward-compatible.
- MUST: Enforce **Pre-Origin Failover** on all side-effecting requests (`run`, `write_file`, `edit_file`, `push`, `job start`) — auto-switching paths only on provably pre-origin failures (DNS, TCP/TLS handshake, or edge-unreachable `521`/`522`/`523`/`525`/`526`/`530`), and never auto-retrying ambiguous post-send `502`/`504` or mid-flight EOF (trip the path circuit breaker for subsequent calls and surface the error directly).
- MUST: Restrict **Hedged Read** strictly to idempotent read-only GET requests (`status`, `read_file`, `pull`), firing at most one speculative secondary request to the next-best healthy path after a short header-wait threshold and canceling the losing branch immediately.
- MUST: Run low-frequency `/healthz` probing across **Ingress Pool** paths only inside `poolDaemon` during active sessions (exiting automatically on the existing 300s idle timeout, with zero permanent background daemon), so silent `530` stalls and circuit-breaker recoveries are detected before user commands hit them.
- MUST: Support optional **Server-Advertised Ingress** (`ingress_urls`) on authenticated `/v1/health` responses (`omitempty`, `https://`-only validation), merged additively into a local client cache without ever deleting local `config.json` seed URLs.
- MUST: Preserve a strict black-box downstream contract — normal calls emit zero routing or failover messages to `stdout`/`stderr` (recording path telemetry silently via **Piggyback Telemetry**); total outage emits a single concise summary line; detailed per-path metrics appear only on explicit operator opt-in (`devctl status --routes` / host `devd-doctor`).
- MUST NOT: Add multi-path routing descriptions, failover explanations, or negative `DEVD_URL` prohibitions to always-loaded agent skills (`skill/SKILL.md`); prune stale single-URL or manual-failover sediment instead so callers stay unaware of transport mechanics.

## Considered Options

- **Fixed primary with cooldown fallback (status quo)**: Rejected because silent `530` stalls and slow-but-200 paths incur repeated 60s–120s penalties every 180s.
- **Unconditional retry/hedging for all HTTP methods**: Rejected because retrying side-effecting `run`/`write_file`/`edit_file` after bytes leave the client risks catastrophic duplicate execution.
- **Static client-only `config.json` without Server-Advertised Ingress**: Rejected because adding or rotating a host ingress path would require manually regenerating and re-importing `devctl-bundle.tar.gz` across every active sandbox and Norn worker.
- **Documenting routing/failover rules in `skill/SKILL.md`**: Rejected per agent-writing discipline — mentioning `DEVD_URL` or tunnel failover (even negatively) activates unwanted transport debugging in caller context and breaks black-box encapsulation.

## Verify

```bash
go test -v ./ops/harnesscheck
go test -race ./cmd/devctl/... ./cmd/devd/... ./tests/e2e/...
```
