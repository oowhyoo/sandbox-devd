# Agent-Transparent Telemetry, Friction Elimination & User-Adaptive Progressive Skills (`v0.3.0`)

## 1. Problem & Release Scope

- **Problem Statement:**
  1. **Blind Iteration & Unmeasured Friction:** `devctl` and `devd` emit no structured per-call telemetry and embed a hardcoded `ServerVersion = "0.2.0"`, while `cmd/devctl/replay.go` strips all `X-Devctl-*` headers at the local `pool.sock` boundary. Maintainers cannot objectively measure retry clusters, fragmented read-only micro-probes, job-polling loops, legacy `devctl exec` drift, endpoint failovers, unused subcommands/shims, or `gemini-auto` approval popup rates across iterations without manually reading chat transcripts.
  2. **Long-Job Polling Loops & Log Floods:** `devctl job logs <job_id> --follow` lacks a `--timeout` bound and always streams full output from offset `0`. Inside timeout-capped cloud agent sandboxes, agents fall back to 10–18 manual `sleep N && devctl job list && devctl job logs` turns or flood their context window with multi-megabyte build logs when they only need completion status and trailing lines.
  3. **Legacy Command Drift & Uncodified Anti-Popups Discipline:** Historical audits (142+ calls across 10+ sessions) show recurring friction from legacy `devctl exec -- ...` invocations, fragmented write scripts multiplying approval popups, local Python scripts wrapping `subprocess("devctl")` instead of top-level calls, and repeated blind retries after `POLICY_DECISION_DENY` or non-whitelisted `sudo` failures.
  4. **Monolithic vs. User-Adaptive Progressive Skills:** External users of `sandbox-devd` run diverse device topologies (single Linux server, standalone Windows PC, or a Linux hub bridging Windows, OpenWrt, NAS, Android `adb`, and CDP browsers). Stuffing multi-OS quirks into L0 `skill/SKILL.md` wastes tokens on unrelated turns and leaks personal topology assumptions, while shipping only a bare `SKILL.md` leaves other users without composable building blocks to adapt progressive disclosure to their own devices.

- **Solution & Release Boundary:** Deliver `v0.3.0` in `sandbox-devd` across five cohesive capabilities:
  1. **Agent-Transparent Telemetry & Build Version Anchors:** Inject build-time `0.3.0+<git_sha>` into `devd` and `devctl`; silently propagate `X-Devctl-Meta` from `devctl` through `--pool-daemon` to `devd`; persist redacted, size-rotated JSONL records (`audit.jsonl`, `10 MiB × 5`, `0600`) via a new zero-dependency `internal/audit` slice with zero `stdout`/`stderr` side effects.
  2. **Bounded Job Waiting & Tail Summarization (`devctl job wait` & `job logs --timeout`):** Add `devctl job wait <job_id> [--timeout <sec>] [--tail <lines>]` (waits up to `<sec>`, returns only final exit code + last `<lines>` of combined/streamed output without flooding context, exiting `124` cleanly on timeout while the job continues) and add `--timeout <sec>` to `devctl job logs <job_id> --follow`.
  3. **Zero-Friction Legacy `exec` Alias + Drift Tagging:** Transparently unwrap optional leading `devctl exec ...` in `cmd/devctl/main.go` so legacy agent muscle-memory never fails with exit errors, while tagging `legacy_exec=1` in `X-Devctl-Meta` so `devd audit` tracks and verifies drift elimination.
  4. **Cross-Source Friction, Anti-Pattern & Redundancy Analyzer (`devd audit`):** Add a pure-Go `devd audit` subcommand analyzing `audit.jsonl` (and optionally joining `gemini-auto` `events.jsonl` by 16-hex session ID) to output version deltas, rapid error-retry clusters, fragmented probe bursts, job-polling loops, anti-pattern hits, progressive-disclosure compliance, and zero-hit subcommands/shims.
  5. **User-Adaptive Progressive Skill Kit (`skill/`):** Upgrade L0 `skill/SKILL.md` (`<= 45` lines, tagged with `skill_rev`) with empirically proven anti-friction & anti-popup rules while keeping it 100% platform-agnostic; ship modular device facets (`skill/facets/*.md`), `skill/templates/AGENTS.md.tmpl`, and an agent-driven self-discovery adaptation guide (`skill/ADAPTATION.md`).

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Add mandatory CLI flags, interactive prompts, or extra `stdout`/`stderr` banners to existing `devctl` commands; telemetry must remain 100% invisible to agents.
- DO NOT: Persist raw `StdinB64` payloads, file transfer contents, environment variable values, or `Authorization` / `Bearer` / `dvk1_` / `dvt1.` secrets in `audit.jsonl`.
- DO NOT: Introduce external Go module dependencies (`ADR-001`) or weaken `internal/{config,auth,pathguard}` security skeleton invariants (`ADR-002`).
- DO NOT: Hardcode personal IP addresses, private hostnames, or maintainer-specific host scripts (`lan-doctor` host checks live in the host's `server-config` repo, specified separately in `server-config/docs/specs/lan-hub-diagnostics-and-l2-hardening.md`).
- DO NOT: Build an MCP server transport or Windows GUI automation engine in `devd`.

## 3. User Stories

1. As an **AI Agent / Hub Session**, I want `devctl` to capture session/version telemetry silently, tolerate legacy `devctl exec` habits without failing, and let me wait on long builds via `devctl job wait <id> --timeout 60 --tail 40`, so that my commands stay concise, `stdout` stays clean, and long builds neither hang my bash tool nor dump megabytes of intermediate logs into context.
2. As a **`sandbox-devd` Maintainer**, I want `devd audit` to correlate `audit.jsonl` and `gemini-auto/state/events.jsonl` by 16-hex session ID and version tag, so that after updating `devctl` or `SKILL.md` I can immediately inspect objective deltas in retries, probe fragmentation, approval popups, anti-patterns, progressive-doc compliance, and unused shims/flags.
3. As an **External `sandbox-devd` User**, I want modular device facets and a one-pass read-only discovery workflow to generate my own progressive `AGENTS.md` / node cards (or multi-file cloud skill), so that agents adapt cleanly to my exact OS and LAN devices without loading irrelevant platform rules.

## 4. Architecture & Contract Decisions

### 4.1 Owning Slices & Dependency DAG

- **New Capability Slice (`internal/audit`):** Pure Go standard library package importing zero sibling capability slices (`clientembed`, `artifacts`, `runner`, `jobs`) and zero `cmd/*` packages, complying with `ADR-001` and `ops/harnesscheck` without editing `ops/harnesscheck/main.go`.
- **Modified Modules:**
  - `internal/clientembed`: Replace `const ServerVersion = "0.2.0"` with linker-overridable `var ServerVersion = "0.3.0-dev"`.
  - `cmd/devctl`: Add linker-overridable `var clientVersion = "0.3.0-dev"`; unwrap optional leading `exec` subcommand alias with `legacy_exec=1` metadata; inject `X-Devctl-Meta`; narrow `replay.go` stripping to local transport headers only; enrich `X-Devctl-Meta` in `daemon.go` with `ep` and `retries`; add `job wait` and `job logs --timeout` in `jobs.go`.
  - `cmd/devd`: Wrap authenticated `/v1/*` routes with `audit.Recorder` (suppressing background `/v1/health` keepalives) and add `devd audit` subcommand.
  - `ops/setup-host.sh` & `ops/setup-host.ps1`: Inject `0.3.0+<git_short_sha>` (`-dirty` when modified) via `-ldflags` across `devd`, `devctl`, and cross-compiled `devctl-<os>-<arch>` binaries.
  - `skill/`: Provide universal L0 `skill/SKILL.md`, `skill/ADAPTATION.md`, `skill/templates/AGENTS.md.tmpl`, and `skill/facets/{windows-ssh,openwrt,android-adb,browser-cdp,custom-ssh-node}.md`.

### 4.2 Public Interfaces & Schema Contracts

- **Wire Header (`X-Devctl-Meta`):** URL-query-encoded key-value header attached by `devctl` CLI and enriched by `--pool-daemon`:
  - `sid`: Extracted automatically from `os.Getwd()` matching `/working_dir/c_([0-9a-f]{8,32})` (normalized to bare `<hex>` matching `https://gemini.google.com/app/<hex>` in `gemini-auto`), falling back to `DEVCTL_SESSION`, else `local:<hostname>`.
  - `seq`: Monotonic per-`stateDir()` counter (`1, 2, ...`) persisted in `<stateDir>/seq` (best-effort; `0` on I/O failure).
  - `cver`: `clientVersion` (`0.3.0+<sha>`).
  - `op`: `run-shell`, `run-argv`, `status`, `push`, `pull`, `job-start`, `job-list`, `job-logs`, `job-wait`, `job-cancel`.
  - `legacy_exec`: `"1"` when the caller invoked `devctl exec ...`, omitted otherwise.
  - `tag`: Optional opaque tag from `DEVCTL_TAG` (max `64` safe ASCII chars).
  - `ep` & `retries`: Appended by `--pool-daemon` (`ep` = winning upstream host, `retries` = failover attempts on that request).
- **Header Filtering (`cmd/devctl/replay.go`):**
  - Strip only `X-Devctl-Local-Body-File` and `X-Devctl-Body-Gzip` when copying headers to upstream `devd`; forward `X-Devctl-Meta`.
- **Audit Log Record (`audit.jsonl`):** Stored at `<UserDataDir>/devd/audit.jsonl` (`~/.local/share/devd/audit.jsonl` on Linux/macOS, `%LOCALAPPDATA%\devd\audit.jsonl` on Windows; dir `0700`, files `0600`). Rotated at `10 MiB` (`DEVD_AUDIT_MAX_BYTES` override for tests), retaining `audit.jsonl` + `.1`..`.4`.
  - Fields: `ts`, `sid`, `seq`, `cver`, `sver`, `tag`, `ep`, `retries`, `op`, `legacy_exec`, `cwd`, `cmd_head` (`<= 160` runes, first non-comment line or artifact path, redacting `Bearer`, `dvk1_`, `dvt1.`, and `TOKEN/KEY/SECRET/PASSWORD=...` to `[REDACTED]`), `tools` (up to `5` leading invoked command/shim basenames), `context_docs` (markdown context filenames read, e.g. `AGENTS.md`, `nodes.md`), `anti_patterns` (matched heuristic tags such as `legacy_exec`, `raw_ssh_powershell`, `raw_rm_rf`, `dotenv_touch`), `http_status`, `exit_code`, `dur_ms`, `req_bytes`, `out_bytes`, `err_bytes`.
- **Bounded Job Waiting & Follow (`cmd/devctl/jobs.go`):**
  - `devctl job wait <job_id> [--timeout <sec>] [--tail <lines>]`:
    - Polls `/v1/jobs/<job_id>` until `state != "running"` or `<sec>` elapses (default `--tail 50`, `0` suppresses log tail; default `--timeout 0` waits indefinitely).
    - On completion, prints the trailing `<lines>` of `stdout` (to `stdout`) and `stderr` (to `stderr`) and exits with the job's exit code.
    - On timeout while still `running`, prints trailing `<lines>` collected so far, writes `devctl job wait: timeout after <sec>s (job_id=<id> state=running); job continues in background` to `stderr`, and exits **`124`**.
  - `devctl job logs <job_id> [--follow|-f] [--timeout <sec>]`:
    - Streams full output from offset `0`; when `--timeout <sec>` (implies `--follow`) expires while `state == "running"`, flushes chunks received so far, prints timeout notice to `stderr`, and exits **`124`**.
- **Analyzer CLI (`devd audit`):**
  - Signature: `devd audit [--log <path>] [--since <duration>] [--join-gauto <events.jsonl>] [--shims-dir <dir>] [--json]`
  - Outputs 6 deterministic report sections:
    1. `versions`: Per-`(cver, sver, tag)` calls, sessions, error rate, P50/P95 `dur_ms`, failover rate, plus `gemini-auto` `auto_approved` popups/session and `remote_stall_refreshed` when joined.
    2. `friction_retries`: Same-`sid` non-zero exit followed within `45s` by a retry in the same `cwd`.
    3. `friction_fragmentation`: Sessions with `>= 4` consecutive `< 3s` read-only calls spaced `< 20s` apart, or `>= 3` consecutive `job-logs` polls on the same `job_id`.
    4. `anti_patterns`: Counts and session examples for `legacy_exec`, `raw_ssh_powershell`, `raw_rm_rf`, and `dotenv_touch`.
    5. `progressive_compliance`: Percentage of cross-node sessions (`ssh`, `scp`, `win-ps`, `win-browser`, `owrt-apply`, `adb`, `fastboot`) that read `nodes.md` / `docs/nodes/*.md` at or before the first cross-node call, with error-rate comparison (`compliant` vs `skipped`).
    6. `redundancy`: Zero-hit and low-hit table across all `devctl` `op` types and executable scripts/symlinks in `--shims-dir`.
- **User-Adaptive Progressive Skill Kit (`skill/`):**
  - **Universal L0 (`skill/SKILL.md`, `<= 45` lines, `<!-- skill-rev: v0.3.0 -->`):** Platform-agnostic execution contract encoding all empirically verified anti-friction rules:
    1. **2-Step Progressive Context Router:** Read `~/AGENTS.md` on first host touch; when a prompt targets a secondary node/device or browser, co-read the host's node card (`docs/nodes.md` or `docs/nodes/<target>.md` / skill `references/<target>.md`) in the **same** initial command.
    2. **Batch Read-Only & Pre-Write Reconnaissance:** Combine multi-step diagnostics into a single `devctl << 'EOF'` heredoc; probe target OS/shell differences read-only first, then apply mutations in one consolidated script (never wrap `devctl` inside local Python `subprocess` loops for multi-file reads).
    3. **Bounded Long Tasks:** Use `devctl -w` for foreground builds, or `devctl job start` + `devctl job wait <id> --timeout 60 --tail 50` (never run `sleep && job logs` polling loops).
    4. **Policy & Privilege Circuit-Breaker:** Never read/echo `.env` or raw tokens, avoid bare `rm -rf` strings; on `POLICY_DECISION_DENY` or non-whitelisted `sudo` rejection, halt retries immediately and pivot to local sandbox processing or emit a single copy-pasteable user command.
  - **Composable Device Facets (`skill/facets/*.md`) & Host Template (`skill/templates/AGENTS.md.tmpl`):** Parameterized `< 50`-line facet cards (`windows-ssh.md` teaching UTF-8 `win-ps << 'PS'` heredocs, `openwrt.md` teaching rollback guards & BusyBox POSIX limits, `android-adb.md` teaching `timeout + adb exec-out`, `browser-cdp.md`, and `custom-ssh-node.md`).
  - **Self-Discovery Adaptation Guide (`skill/ADAPTATION.md`):** Guides any user through **Pattern A (Host-Resident L1/L2, single `nodes.md` up to 150 lines, directory split above 150 lines)** or **Pattern B (Multi-File Cloud Skill `SKILL.md` + `references/*.md`)**, including a copy-paste read-only discovery prompt that inspects a user's host and generates their tailored files automatically.

### 4.3 Non-Functional Budgets

- **Audit Overhead:** `< 1 ms` P99 request overhead; non-fatal best-effort disk writes (rate-limited `stderr` warning on I/O failure; never aborts `/v1/*` requests).
- **Keepalive Noise Suppression:** Background 12-second `--pool-daemon` `/v1/health` keepalives MUST write zero lines to `audit.jsonl`.
- **Harness Compliance:** Every Go file/function obeys `ops/harnesscheck` (`cyclomatic <= 15`, `cognitive <= 15`, `nesting <= 4`, `params <= 5`, `<= 500` soft line budget) and `<= 600` non-`docs/` diff lines per ticket commit.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Legacy Unversioned Client` | Client/curl calls `devd` without `X-Devctl-Meta` | Request succeeds normally; `audit.jsonl` logs `sid="unknown"`, `cver="legacy"`; unannotated `/v1/health` is ignored. |
| `Legacy 'devctl exec' Habit` | Agent runs `devctl exec -- git status` or `devctl -C dir exec 'ls'` | `devctl` transparently unwraps `exec` and runs the task normally (`exit 0`), setting `legacy_exec=1` in `X-Devctl-Meta` for `devd audit`. |
| `Background Pool Keepalive` | `--pool-daemon` sends 12s idle `GET /v1/health` | `200 OK` returned; zero records written to `audit.jsonl`. |
| `Secret in Command Line` | Command includes `Bearer tok`, `dvk1_...`, `dvt1....`, `API_KEY=xyz` | Command runs unmodified; `cmd_head` stores `[REDACTED]`; raw secret never hits disk. |
| `Audit Log Reaches Size Cap` | `audit.jsonl` size `>= 10 MiB` (`DEVD_AUDIT_MAX_BYTES`) | Rotates `.3 -> .4` .. `audit.jsonl -> .1` (`0600`) under mutex and writes new record cleanly. |
| `Audit Disk Unwritable` | Read-only disk or full partition on audit directory | Command still succeeds normally; `devd` logs at most 1 warning/min to `stderr`. |
| `Job Wait / Follow Completes Early` | `job wait <id> --timeout 30 --tail 20` and job exits `0` at `1s` | Prints last `<= 20` lines of output and exits `0` immediately at `1s`. |
| `Job Wait / Follow Times Out` | `job wait <id> --timeout 5 --tail 20` and job is still `running` | Prints last `<= 20` lines seen so far, emits 1 timeout status line to `stderr`, exits `124`; remote job stays `running`. |
| `Invalid Timeout or Tail Flag` | `--timeout 0`, `--timeout -3`, or `--tail -1` | Rejects locally at CLI flag parse with usage message on `stderr` and non-zero exit (`2`). |
| `Malformed Log / Missing Gauto` | `devd audit` sees truncated JSONL line or missing `events.jsonl` | Counts `skipped_lines` without crashing; outputs `devd`-only metrics when `events.jsonl` is absent. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Transparent Telemetry):** WHEN `devctl` runs any operation from `/working_dir/c_46b3a9bf5b0e2269` THE SYSTEM SHALL preserve exact `v0.2.0` `stdout`/`stderr`/exit behavior while writing one `audit.jsonl` record with `sid="46b3a9bf5b0e2269"`, monotonic `seq`, `cver`, `sver`, `ep`, `op`, `exit_code`, and `dur_ms`.
- **AC-2 (Keepalive Silence):** WHILE `--pool-daemon` issues background `/v1/health` keepalives THE SYSTEM SHALL write zero keepalive records to `audit.jsonl`, while `devctl status` writes exactly one `op="status"` record.
- **AC-3 (Secret Redaction):** WHEN a command contains `Bearer`, `dvk1_`, `dvt1.`, or `KEY=/TOKEN=/SECRET=/PASSWORD=` tokens or `StdinB64` script bodies THE SYSTEM SHALL redact secret substrings to `[REDACTED]` in `cmd_head` and omit `StdinB64` from `audit.jsonl`.
- **AC-4 (Size Rotation):** WHEN `audit.jsonl` reaches `DEVD_AUDIT_MAX_BYTES` (default `10 MiB`) THE SYSTEM SHALL rotate up to `.4` with `0600` mode without losing concurrent entries or failing requests.
- **AC-5 (Failover Attribution):** WHEN primary `base_url` fails and `--pool-daemon` fails over to a fallback URL THE SYSTEM SHALL record the fallback `ep` and `retries >= 1` in `audit.jsonl`.
- **AC-6 (Bounded `job wait --tail` & `job logs --timeout`):** WHEN `devctl job wait <id> --timeout <sec> --tail <N>` or `devctl job logs <id> -f --timeout <sec>` times out on a running job THE SYSTEM SHALL output at most `<N>` tail lines (for `job wait`) or streamed chunks (for `job logs`), exit `124`, and leave the remote job running; WHEN the job finishes within `<sec>` THE SYSTEM SHALL exit immediately with the job's exit code.
- **AC-7 (Legacy `exec` Compatibility & Drift Tag):** WHEN an agent invokes `devctl exec -- <prog> ...` or `devctl exec '<cmd>'` THE SYSTEM SHALL execute the command transparently and record `legacy_exec=true` in `audit.jsonl` and `anti_patterns`.
- **AC-8 (`devd audit` Full Diagnostics):** WHEN `devd audit --json` runs on `audit.jsonl` + `gemini-auto` `events.jsonl` fixtures THE SYSTEM SHALL report per-version call/error/popup metrics, retry clusters (`<= 45s`), fragmented probe bursts (`>= 4` calls), anti-patterns, progressive-doc compliance, and zero-hit ops/shims.
- **AC-9 (Portable Skill Gate):** WHEN `./ops/verify-harness.sh` runs THE SYSTEM SHALL enforce `skill/SKILL.md` `<= 45` lines, valid `skill-rev` marker, zero private IPs/hostnames in `skill/`, and full `harnesscheck` + `GOOS=windows go vet` compliance.

## 7. Testing Decisions & Seams

- **Confirmed Public Seams:**
  1. **Seam 1 — `tests/e2e` Black-Box CLI ↔ Daemon ↔ Server Seam:** Drives compiled `devctl` (from synthetic `/working_dir/c_<hex>`) against real ephemeral `devd serve` instances (including failover) to test transparent `audit.jsonl` emission, keepalive silence, secret redaction, rotation (`DEVD_AUDIT_MAX_BYTES=2048`), legacy `devctl exec` unwrap, `job wait --timeout --tail`, and `job logs -f --timeout` (`exit 124`).
  2. **Seam 2 — `devd audit --json` CLI Seam:** Runs `devd audit` against deterministic JSONL + shim-dir fixtures to verify retry, fragmentation, anti-pattern, progressive-compliance, `gemini-auto` popup join, and zero-hit redundancy outputs.
  3. **Seam 3 — `ops/verify-harness.sh` Static & Portability Seam:** Enforces Go AST boundaries/complexity (`ops/harnesscheck`), cross-OS `go vet`, and `skill/` portability/line-count checks.
- **Behavioral Test Focus:** Verify strictly via compiled `devctl`/`devd` processes, HTTP boundaries, and filesystem outputs without mocking internal packages.
- **Prior Art:** `tests/e2e/runs_test.go`, `tests/e2e/jobs_test.go`, and `tests/e2e/failover_test.go`.
