# Sandbox-Devd & Gemini-Auto Glossary

Ubiquitous language for remote host execution (`devd` / `devctl`) and browser-backed multi-agent orchestration (`extras/gemini-auto`).

## Swarm Orchestration

**Hub Session**:
The primary Gemini Web Task-mode conversation where the user collaborates with the lead model, which silently decomposes multi-module work into a **Swarm Run**, assigns each task a **Difficulty Profile**, dynamically re-steers workers when user intent shifts, repairs failing units (escalating to `Carbon` when needed) until the full batch passes, and merges locally without pushing to remotes unprompted.
_Avoid_: Master tab, controller chat, main agent

**Swarm Run**:
A coordinated batch of delegated tasks dispatched by a **Hub Session** from a snapshot baseline (including tracked uncommitted edits), running up to five **Worker Lease** tabs concurrently with excess tasks queued, and retaining `[Swarm]`-prefixed cloud chat history after container tab closure.
_Avoid_: Job batch, parallel pool, subagent group

**Worker Lease**:
An eviction-immune reservation of a containerized browser tab switched into Gemini Task mode (`Hydrogen`, `Neon`, or `Carbon`), dedicated to executing and iterating on a single delegated task under **Hub Session** direction until released, with unrestricted auto-approval and no artificial time or action caps.
_Avoid_: Sub-tab, background worker, child window

**Difficulty Profile**:
The Gemini Task-mode model tier (`Simple` = `Hydrogen`, `Standard` = `Neon`, `Hard` = `Carbon`) selected for a **Worker Lease** according to task complexity, with automatic escalation to `Carbon` for targeted repair while preserving the user's personal default mode.
_Avoid_: Thinking level, model flag, prompt preset

**Passive Guard Tab**:
An unleased browser tab monitored by `gemini-auto` solely to auto-approve confirmations for the **Hub Session** and conversations opened manually by the user across synced devices.
_Avoid_: Normal tab, unmanaged tab, watcher tab

**Task Worktree**:
An isolated Git worktree and dedicated branch where a single **Worker Lease** modifies and commits code guided by soft **Ownership Scope** without interfering with sibling workers or the user's main checkout.
_Avoid_: Temp repo, clone folder, sandbox copy

**Ownership Scope**:
Advisory primary module boundaries assigned to a **Task Worktree** to minimize parallel overlap without mechanically rejecting incidental cross-file edits.
_Avoid_: File lock, hard path allowlist, folder permission

**Integration Worktree**:
A staging Git worktree where the **Hub Session** serially merges completed **Task Worktree** branches, resolves overlapping edits, runs full verification, and protects dirty user checkouts before updating the local target branch.
_Avoid_: Merge folder, temp branch, test clone

## Remote File & Execution Primitives

**File Primitives** (`read_file`, `write_file`, `edit_file`):
The Antigravity-aligned, single-file remote operations exposed by `devctl` for bounded reading, whole-file writing (defaulting to non-destructive create), and single-file target/replacement editing with safe uniqueness checks, designed to be invoked in parallel across independent files.
_Avoid_: Patch, apply_patch, view_file, replace_file_content, read_many_files

**Artifact Transfer** (`push`, `pull`):
The `devctl` subcommands reserved strictly for directory synchronization and binary or large-file transfers between the sandbox and the remote host, distinct from **File Primitives**.
_Avoid_: Code upload, text write

**Output Cap**:
The default stdout truncation limit on remote command execution that preserves head/tail excerpts in context and spills full output to a remote temporary file readable via `read_file`.
_Avoid_: Hard drop, silent truncate

## End-to-End Observability

**Piggyback Telemetry**:
Client-side latency records and **Unreachable Failure** summaries buffered in a bounded, symlink-safe sandbox ring buffer (`<= 50` records, `<= 16 KiB`) using atomic claim-and-restore semantics and attached via `X-Devctl-Telemetry` (`<= 8 KiB`) to the next outgoing `devctl` request, with zero trailing flush and strict fail-open behavior.
_Avoid_: Sidecar telemetry, trailing flush, heartbeat report

**Unreachable Failure**:
Any `devctl` invocation that fails before receiving a `devd` HTTP response—including network/TLS/proxy outages, timeouts, config or pool daemon startup failures, and local CLI misuse (typos, usage errors, retired `patch`/`read` calls)—reported via **Piggyback Telemetry** as a sampled lower bound and isolated from server error rates in `devd audit`.
_Avoid_: Client error, dropped request, lost call

**Call Context**:
The closed set of optional structured enums, booleans, numbers, and error codes attached to an `audit.Event` covering call environment (`pool_reused`, `auto_tilde`, `cap_mode`, `input_mode`), primitive quality (`match_tier`, `file_err`, `read_lines`, `read_bytes`, `slice_truncated`, `continue_mode`, `spill_readback`, `spill_id`, `term_reason`, `exit_sig`), and concurrency batching (`req_id`, `client_sent_ms`, `batch_id`), strictly excluding free text and credentials.
_Avoid_: Request metadata, free-text context, debug payload

**Spill Readback**:
A `read_file` call targeting a spill file generated by a `run` command that exceeded the **Output Cap**, linked via a stable `spill_id` so `devd audit` computes the default spill readback rate by unique spilled commands read back at least once divided by total spilled commands (`0%`–`100%`).
_Avoid_: Output re-read, truncation retry

**Match Tier**:
The discrete matching stage (Tier 1–4) by which `edit_file` located its target block, recorded alongside the closed `file_err` class in **Call Context** to track anchor-matching quality over time.
_Avoid_: Fuzzy level, edit strategy

## Multi-Path Ingress & Routing

**Ingress Pool**:
The heterogeneous set of HTTPS endpoints (such as Tailscale Funnel, Cloudflare CDN to IPv6 Caddy, and Cloudflare Tunnel) forwarding to loopback `devd`, formed by merging local `config.json` seed URLs additively with **Server-Advertised Ingress** entries so `devctl` treats all healthy paths as peers.
_Avoid_: Primary/backup pair, fallback list, tunnel list

**Server-Advertised Ingress**:
Optional `https://` endpoint URLs returned by `devd` on authenticated `/v1/health` responses so existing `devctl` clients automatically discover added or changed host paths without re-exporting `devctl-bundle.tar.gz`, merged additively without deleting local seed URLs.
_Avoid_: Remote config override, dynamic bundle, URL push

**Route Scorer**:
The `poolDaemon` path selector combining smoothed latency, failure state, circuit-breaker cooldown, hysteresis, and active-session `/healthz` probing to pick the healthiest **Ingress Pool** path on each call without blind time-based snap-back to `base_url`.
_Avoid_: Static failover, round-robin, load balancer

**Hedged Read**:
A bounded speculative secondary request sent to the next-best healthy **Ingress Pool** path when an idempotent read-only call (`status`, `read_file`, `pull`) receives no response headers within the hedge threshold, returning the first valid response and canceling the slower branch; strictly forbidden for side-effecting calls.
_Avoid_: Parallel retry, broadcast call, speculative write

**Pre-Origin Failover**:
The zero-double-execute safety boundary for side-effecting calls (`run`, `write_file`, `edit_file`, `push`, `job start`) that permits automatic path switching only when failure is provably pre-origin (DNS/TCP/TLS dial error or edge-unreachable `521`/`522`/`523`/`525`/`526`/`530`), tripping the path circuit breaker without retrying on ambiguous post-send `502`/`504` or mid-flight EOF.
_Avoid_: Blind retry, write replay, unconditional failover
