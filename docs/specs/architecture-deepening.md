# Architecture Deepening: Unified Gemini Reflex Core, Stateful SessionPool, and Shared Go Stream/Failover Primitives

## 1. Problem & Release Scope

- **Problem Statement:** Across `sandbox-devd` and its companion `extras/gemini-auto/`, recent feature and bug-fix velocity has exposed four architectural friction points where shallow modules leak complexity across seams:
  1. **Forked Gemini DOM Reflex & Harness Blind Spot (Candidate 1):** `extras/gemini-auto/app/page_reflex.js` (CDP container) and `extras/gemini-auto/extension/{content,notifier}.js` (desktop MV3 Chrome extension) independently implement confirmation-card discovery, `.pending` CSS reveal, `.ng-animating` visibility checks, `<gem-button>` disabled guards, 6/min click loop fuses, and generation/thinking phase detection. Furthermore, `extras/gemini-auto/ops/harnesscheck.py` only inspects `app/page_reflex.js`, allowing forbidden bilingual regex heuristics (`DANGER_DIALOG_RE`, `PROMPT_CUE_RE`, `EXACT_CONFIRM_RE`, `NEGATIVE_BTN_RE`, banned by `extras/gemini-auto` ADR-001) to reappear in `extension/content.js` without automated DOM test coverage.
  2. **Anemic `TabTracker` & `supervisor.py` Ceiling (Candidate 2):** `extras/gemini-auto/app/supervisor.py` sits at 497/500 lines, and `TabTracker` in `tab_pool.py` exposes 29 mutable fields mutated across both files while mixing pure policy helpers with imperative `cdp.call(...)` side effects. Pure helper unit tests pass while multi-step state transitions (such as `login` -> `guard` recovery leaving workers stranded in `AUTH_REQUIRED`, or `state_store.py` reaching back into 10 private `Supervisor` attributes) break across the seam.
  3. **Duplicated Go Archive & Atomic Stream I/O (Candidate 3):** `cmd/devctl/{push,pull}.go` and `internal/artifacts/{archive,handler}.go` share `go.mod` yet maintain parallel implementations of `tar.gz` directory packing, symlink-escape validation, `precompressedExts` smart-gzip tables, and SHA-256 verified atomic file writes. Behavioral drift already exists: `devd` excludes `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` on directory download and enforces atomic temp-file extraction + 2 GiB quota, whereas `devctl push` packs directories with zero default exclusions and `devctl pull` overwrites files in-place (`O_TRUNC`) without extraction byte caps.
  4. **Split Streaming Failover & Asymmetric CLI Task Parsing (Candidate 4):** For unbuffered large artifact uploads (`PUT /v1/artifacts`), `poolDaemon` (`cmd/devctl/daemon.go`, currently 493/500 lines) attempts only a single upstream endpoint and mutates fallback order on error, forcing `cmd/devctl/push.go` to know `isFailoverStatus` and manually reopen/retry once. Meanwhile, `devctl -w <cmd>` (`positionalIsShell=true`) and `devctl job start -w <cmd>` (`positionalIsShell=false`) share `parseTaskWithStdinFallback` with inverted positional semantics.

- **Solution & Release Boundary:** Deepen all four areas without breaking existing wire protocols, security invariants, Docker bind-mount boundaries, or Go↔Python zero-coupling:
  1. Build a single structural-DOM **Gemini Reflex & Phase Core** mirrored cleanly across the Docker/MV3 directory sandbox (`extras/gemini-auto/app/reflex_core.js` and byte-identical `extras/gemini-auto/extension/reflex_core.js`, enforced by SHA-256 equality in `ops/harnesscheck.py`) behind two thin host **Adapters** (CDP Container Adapter and MV3 Extension Adapter), eliminate bilingual button-text regexes in favor of structural selectors, and enforce `ops/harnesscheck.py` across every `.js` file in both `app/` and `extension/`.
  2. Consolidate all 29 per-tab fields and tab-pool invariants into a stateful **`SessionPool`** deep module (`extras/gemini-auto/app/tab_pool.py`) driven through a narrow **`BrowserPort`** seam (satisfied by a live CDP adapter in production and a fake browser adapter in tests), shrinking `supervisor.py` below 260 lines and passing a typed status snapshot DTO to `state_store.py`.
  3. Introduce a stdlib-only leaf Go module **`internal/archiveio`** (registered in `ops/harnesscheck/main.go` with explicit human guardrail checkpoint approval, respecting root ADR-001 DAG rules) unifying symmetric directory exclusion rules (`--include-all` on both `push` and `pull`), symlink-safe bounded `tar.gz` extraction with Windows-safe close-before-rename atomic file replacement, smart gzip extension detection, and SHA-256 verified atomic single-file writes across `internal/artifacts` and `cmd/devctl`.
  4. Internalize replayable file-stream failover inside `cmd/devctl/replay.go` (keeping `daemon.go < 500` lines, traversing N>=2 configured endpoints for large uploads without masking `4xx` auth/validation errors) and unify `devctl job start` positional command parsing with top-level `devctl [-w]` while updating CLI `--help` text and `docs/references/devctl-usage.md`.

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Introduce any build-time, import-time, or runtime coupling between the Go `devd`/`devctl` core and `extras/gemini-auto/`.
- DO NOT: Add third-party Go dependencies beyond the Go standard library and `golang.org/x/sys`, or add npm/bundler build toolchains (Webpack/Vite/Rollup) to `extras/gemini-auto/`.
- DO NOT: Relax `internal/{config,auth,pathguard}` security invariants (loopback default bind, `0600`/NTFS user ACL config checks, hashed/HMAC tokens, workspace containment, or protected binary/config paths).
- DO NOT: Reintroduce periodic `Page.reload` polling loops in `gemini-auto`, audio/offscreen chimes in the MV3 extension, or automated interaction with `accounts.google.com` login forms / `/sorry` CAPTCHA pages.
- DO NOT: Break wire compatibility of `/v1/health`, `/v1/client`, `/v1/runs`, `/v1/jobs`, or `/v1/artifacts` HTTP endpoints, nor break CLI backward compatibility for `devctl job start -- <prog> [args...]`, `--shell`, or `-f`.

## 3. User Stories

1. As a developer running Gemini Web concurrently on Windows Chrome (MV3 extension) and Debian (`gauto` container), I want both hosts to execute the exact same structural DOM reflex and generation-phase state machine, so that a selector fix or false-positive guard immediately protects both environments without dual maintenance.
2. As an operator recovering `gauto` from Google session expiry (`./gauto login` -> `./gauto start`) or transient stream stalls, I want `SessionPool` to own all tab lifecycle transitions atomically, so that workers never deadlock in `AUTH_REQUIRED` and `supervisor.py` stays well below complexity and line ceilings.
3. As a `devctl` user pushing and pulling project directories across Linux and Windows, I want `devctl push` and `devctl pull` to share identical default directory exclusions (`.git`, `node_modules`, `__pycache__`, `.venv`, `target`, overridable via `--include-all`) and atomic symlink-safe extraction, so that accidental multi-hundred-MB `.git`/`.venv` uploads and half-written local files are prevented.
4. As a `devctl` user operating across multi-endpoint tunnels (e.g., primary tunnel + LAN/Tailscale fallback), I want large file and directory uploads to fail over transparently across all configured endpoints and `devctl job start` to accept natural command syntax consistently with `devctl -w`.

## 4. Architecture & Contract Decisions

### 4.1 Candidate 1: Unified Gemini DOM Reflex & Phase Core (`extras/gemini-auto/`)

- **Container & MV3 Physical Sandbox Alignment (Zero Bundler):**
  - Because `Dockerfile` (`COPY app/ /opt/gauto/`) and `gauto` (`-v ${REPO_DIR}/app:/opt/gauto:ro`) mount only `app/` inside the container—while Chrome unpacked MV3 extensions cannot load scripts outside `extension/`—the shared core lives at `extras/gemini-auto/app/reflex_core.js` and is mirrored verbatim to `extras/gemini-auto/extension/reflex_core.js`.
  - `extras/gemini-auto/ops/harnesscheck.py` MUST compute SHA-256 digests of `app/reflex_core.js` and `extension/reflex_core.js` and `FAIL` immediately if they diverge by even 1 byte.
  - Injection & loading order:
    - **CDP Container (`app/state_store.py`):** `reflex_script_version()` hashes `app/reflex_core.js + app/page_reflex.js`; `build_reflex_call()` evaluates `app/reflex_core.js` followed by the thin `app/page_reflex.js` CDP adapter in a single atomic evaluation.
    - **MV3 Extension (`extension/manifest.json`):** `content_scripts.js` loads `["reflex_core.js", "content.js", "notifier.js"]` in order (`background.js` `CONTENT_FILES` updated identically for programmatic injection).
- **Structural DOM Contract (Reconciling ADR-001):**
  - Remove `DANGER_DIALOG_RE`, `PROMPT_CUE_RE`, `EXACT_CONFIRM_RE`, and `NEGATIVE_BTN_RE` from `extension/content.js`.
  - Confirmation targets are matched **strictly structurally** inside `<remy-confirmation-card-v2>`:
    1. Primary action button: `gem-button.primary-button button:not([disabled]):not([aria-disabled="true"])` (fallback: last `gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])` inside `<remy-confirmation-card-v2>`), verifying layout visibility (`.ng-animating` opacity-exempt) and checking host `<gem-button>` for `.gem-button-disabled` and `aria-disabled="true"`.
    2. Generic `.cdk-overlay-container` dialogs (such as "Delete chat") outside `<remy-confirmation-card-v2>` are never auto-clicked.
    3. Command-only card filter (`onlyCommandCards: true` in MV3 popup): structural DOM predicate `Boolean(card.querySelector('pre, code, code-block, .code-block, [data-test-id*="code"], [class*="terminal"], [class*="command"]'))`—zero bilingual natural-language regexes.
- **Core Public Interface (`window.__GeminiReflexCore`):**
  ```js
  const engine = window.__GeminiReflexCore.mount({
    namespace: 'gauto' | 'gaa',   // Isolates data-* attributes & generation keys so CDP and MV3 never collide
    version: SCRIPT_VER,          // Teardown & replace older generation on same namespace via documentElement.dataset
    appOrigin: 'https://gemini.google.com',
    enabled: true,
    onlyCommandCards: false,
    clickDelayMs: 0,              // 0ms for gauto container, configurable (default 200ms) for MV3
    settleMs: 4000,               // Quiet window before RUNNING/SETTLING -> COMPLETED
    approveCooldownMs: 10000,     // Post-approval tool execution grace window
    responseQuietMs: 3500,        // Latest <model-response> DOM quiet threshold
    minRunDurationSec: 5,
    onCandidateAction(ev) {},     // { status: 'approved'|'need_trusted'|'exhausted'|'fuse_tripped', pid, label, snippet, latencyMs }
    onPhaseChange(ev) {},         // { phase: 'IDLE'|'RUNNING'|'SETTLING'|'COMPLETED', durationSec, activeReasons }
    onStateSnapshot(ev) {}        // { url, title, authRequired, offDomain, captchaChallenge, hasAppShell, isGenerating, respLen, anyPendingCard }
  });
  // Methods: engine.setConfig(patch), engine.scanNow(), engine.notifyTrustedOutcome(pid, ok), engine.prepareTrustedClick(pid), engine.isButtonCleared(pid), engine.getDiagnostics(), engine.destroy()
  ```
- **Harness Enforcement (`extras/gemini-auto/ops/harnesscheck.py` & `ops/verify-harness.sh`):**
  - Expand `JS_TARGETS` to **all** `.js` files under `app/` and `extension/`.
  - Enforce `node --check` on every JS file, `<= 400` lines per JS file, SHA-256 byte parity between `app/reflex_core.js` and `extension/reflex_core.js`, structural `remy-confirmation-card-v2` locator presence in `reflex_core.js`, and zero banned bilingual button-regex identifiers across all JS files.

### 4.2 Candidate 2: Stateful `SessionPool` & `BrowserPort` Seam (`extras/gemini-auto/app/`)

- **Owning Slice & Module Responsibilities:**
  - `extras/gemini-auto/app/tab_pool.py` (`<= 500` lines) owns the stateful **`SessionPool`** deep module, encapsulating per-tab state (`_TabSession`, not mutated outside `tab_pool.py`), `LiveCDPBrowserAdapter` implementing **`BrowserPort`**, Hub authoritative sidebar resolution, `login` -> `guard` stale-auth worker recovery, cold-first LRU rotation, `StreamGenerate` byte/half-open/dead-stream/remote-stall evaluation, and rolling hourly reload budget (`MAX_RELOADS_PER_HOUR = 6`).
  - `extras/gemini-auto/app/supervisor.py` (`< 260` lines) owns only CDP connection bootstrap, `wakeup` event queue draining, mode/TTL/idle/auth/captcha circuit breakers (`guard` | `login` | `standby`), and dirty-gated status persistence.
  - `extras/gemini-auto/app/state_store.py` accepts an explicit `SupervisorStatusSnapshot` dataclass/dict rather than reading private attributes off `Supervisor`.
- **`BrowserPort` Seam & `SessionPool` Interface:**
  ```python
  class BrowserPort(Protocol):
      def list_page_targets(self) -> list[dict]: ...
      def attach_tab(self, target_id: str, boot_js: str, active: bool) -> tuple[str, str]: ...  # (session_id, boot_script_id)
      def detach_tab(self, session_id: str) -> None: ...
      def create_tab(self, url: str) -> str: ...
      def navigate(self, session_id: str, url: str) -> None: ...
      def reload(self, session_id: str) -> None: ...
      def set_active(self, session_id: str, active: bool) -> None: ...
      def sync_boot_script(self, session_id: str, old_id: str, boot_js: str, enabled: bool) -> str: ...
      def eval_js(self, session_id: str, expr: str, timeout: float = 3.0) -> Any: ...
      def trusted_click(self, session_id: str, pid: str) -> bool: ...

  class SessionPool:
      def reconcile_targets(self, infos: list[dict], guard_active: bool, boot_js: str) -> None: ...
      def on_detached(self, session_id: str) -> None: ...
      def on_page_loaded(self, session_id: str, guard_active: bool, boot_js: str) -> None: ...
      def on_network_event(self, session_id: str, method: str, params: dict, now: float) -> bool: ...
      def on_page_push(self, session_id: str, payload: dict, mode: str, boot_js: str, now: float) -> list[dict]: ...
      def tick(self, mode: str, max_tabs: int, boot_js: str, want_ver: str, sweep: bool, now: float) -> list[dict]: ...
      def set_guard_mode(self, guard_active: bool, boot_js: str) -> None: ...
      def summary(self, now: float) -> dict: ...  # auth_state, has_captcha, pending_sync, total_approved, total_refreshes, tabs
  ```

### 4.3 Candidate 3: Shared Go Safe Archive & Atomic Stream I/O (`internal/archiveio`)

- **DAG Placement, Guardrail Checkpoint & Cross-OS Rules:**
  - Create `internal/archiveio` as a **skeleton-tier leaf package** (`skeletonSlices["archiveio"] = true` in `ops/harnesscheck/main.go`), importing **only** Go standard library packages. Updating `ops/harnesscheck/main.go` triggers the guardrail modification warning in `ops/verify-harness.sh` and requires explicit human checkpoint acknowledgement recorded in the ticket commit.
  - Both `internal/artifacts` and `cmd/devctl` import `devd/internal/archiveio`; `internal/archiveio` never imports `internal/pathguard` or capability slices, accepting a narrow `ResolveEntryFunc func(relPath string) (string, error)` seam instead.
  - **Windows Compatibility Rule:** Every atomic file replacement in `internal/archiveio` MUST explicitly `Close()` the temporary file handle before calling `chmod` and `os.Rename(tmpPath, dstPath)` (Windows NTFS fails `Rename` on open handles), and `GOOS=windows GOARCH=amd64 go vet ./...` MUST pass on every Go change.
- **Public Interface & Symmetric Invariants (`internal/archiveio`):**
  - `DefaultExcludedNames`: `.git`, `node_modules`, `__pycache__`, `.venv`, `target`. Applied identically by `PackTarGzDir(rootDir string, w io.Writer, includeAll bool)` in both `devd` (`GET /v1/artifacts` directory download) and `devctl push [--include-all] <local_dir> <remote_dir>`.
  - `ShouldCompressExt(path string, size int64) bool`: Single canonical table of precompressed extensions and `MinGzipBytes = 4096`.
  - `WriteAtomicVerified(r io.Reader, dstPath string, opts AtomicWriteOptions) (int64, string, error)`: Streams into a sibling `.tmp-*` file bounded by `MaxBytes` (default 2 GiB), computes SHA-256 on the fly, verifies `ExpectedSHA256` when non-empty, closes handle, applies `Perm`, and atomically `os.Rename`s into `dstPath` (cleaning up temp files and newly-created empty parent dirs on failure).
  - `ExtractTarGzSafe(r io.Reader, baseCanon string, resolve ResolveEntryFunc, maxBytes int64) (int, error)`: Unpacks directories, regular files (via `WriteAtomicVerified` so `devctl pull` never truncates pre-existing local files on mid-stream error), and relative symlinks (verifying resolved link target through `resolve`), enforcing aggregate `maxBytes` quota against gzip bombs.
- **CLI Help & Reference Docs Alignment:**
  - Update `cmd/devctl/push.go` (`parsePushArgs`), `cmd/devctl/main.go` (`subHelpText["push"]` -> `Usage: devctl push [--include-all] <local_path> <remote_path> [--mode OCTAL]`), and `docs/references/devctl-usage.md` so `--help` and documentation reflect `--include-all`.

### 4.4 Candidate 4: Replayable Stream Failover & Unified Task Spec CLI (`cmd/devctl/`)

- **Replayable Large-Stream Failover (`cmd/devctl/replay.go` + `daemon.go`):**
  - Place file-backed replayable body opening, optional streaming gzip pipe wrapping, and `X-Devctl-*` header stripping in a dedicated `cmd/devctl/replay.go` file so `cmd/devctl/daemon.go` stays well below the 500-line soft warning ceiling.
  - Local Unix-socket seam (`http://unix/v1/artifacts`): `push.go` sends empty socket body plus `X-Devctl-Local-Body-File: <abs_path>` and optional `X-Devctl-Body-Gzip: 1`, while keeping `X-Content-Sha256` set to the **uncompressed** source file's SHA-256 (or `.tar.gz` archive SHA-256 for directory uploads).
  - Upstream request construction per attempt in `poolDaemon`:
    - Strip all `X-Devctl-*` headers before forwarding upstream (`copyNonHopHeaders` / `copyRequestHeaders`).
    - Reopen `<abs_path>` fresh on each attempt in `buildAttemptPlan(true)` (primary retry + all configured `fallback_urls`).
    - When `X-Devctl-Body-Gzip: 1` is set: wrap the freshly opened file in a streaming `gzip.NewWriterLevel(..., 3)` pipe, set `Content-Encoding: gzip`, and leave `upReq.ContentLength = -1` (chunked transfer); otherwise set `upReq.ContentLength = fileInfo.Size()`.
    - Failover status invariant: retry/failover **only** on transport dial/IO errors or gateway failover HTTP codes (`502, 503, 504, 521, 522, 523, 524`); never retry or fail over on `400, 401, 403, 404, 409, 413, 422` (`TestFailoverDoesNotMaskAuthErrors` invariant).
  - Remove manual retry / `isFailoverStatus` checks from `cmd/devctl/push.go`.
- **Unified CLI Task Parsing (`cmd/devctl/runs.go`, `cmd/devctl/jobs.go`):**
  - Update `jobStart` in `cmd/devctl/jobs.go` to call `parseTaskWithStdinFallback(cleanArgs, true, true)` so `devctl job start [-w] <cmd...>` and `devctl [-w] <cmd...>` share identical positional-shell vs. `-- <prog> [args...]` argv semantics; update `subHelpText["job"]` and `docs/references/devctl-usage.md` accordingly.

### 4.5 Non-Functional & Delivery Budgets

- **Complexity & File Size Gates:** Every Go and Python function MUST stay at cyclomatic `<= 15`, cognitive `<= 15`, max nesting `<= 4`, max parameters `<= 5`; Python files `<= 500` lines (`supervisor.py < 260`), JS files `<= 400` lines, Go files `<= 500` lines (zero soft warnings), zero Python `global` statements.
- **Per-Ticket Diff Radius Gate (`ops/verify-harness.sh` Step 4):** `ops/verify-harness.sh` enforces a hard cap of `600` changed non-`docs/**` lines (`400` soft warning) against `main`. Therefore, execution tickets MUST be committed and merged to `main` incrementally per vertical slice so each slice's working diff stays cleanly within budget.
- **CPU, Anti-Bot & Stream Budgets:** Zero periodic `Page.reload` polling; rolling `MAX_RELOADS_PER_HOUR = 6`; `#gauto-calm-css` suppresses `thinking-dots-animation` SVG rasterization in `guard` mode; 2 GiB cap enforced symmetrically on `devd` uploads and `devctl pull` extractions without full-file RAM buffering.

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `Idle / Empty Conversation` | Gemini page loaded with no active composer stop button, thinking spinner, or pending `<remy-confirmation-card-v2>` | Reflex Core stays in `phase = "IDLE"`, zero clicks or notifications emitted; `SessionPool` marks tab `WATCHING`. |
| `Thinking / Multi-Step Tool Gap` | Stop button flickers off between tool calls while `thinking-dots-animation`, `response-element.pending`, `< 3.5s` response mutation, or `< 10s` post-approval cooldown is active | Reflex Core remains in `RUNNING` (or returns from `SETTLING` to `RUNNING` before `4000ms`), emitting zero premature `COMPLETED` alerts. |
| `Task Completed` | `RUNNING` lasted `>= 5s`, all active signals stay clear for `4000ms`, and zero `<remy-confirmation-card-v2>` buttons are pending | Core transitions `SETTLING -> COMPLETED` -> `IDLE`; MV3 adapter triggers silent persistent OS notification, taskbar `drawAttention`, 4-frame `▶▶ 任务完成 ◀◀` title + pulsing green SVG favicon, and in-page toast. |
| `Tab Focus / User Return` | User activates/focuses the alerted tab, clicks notification, or interacts (`pointerdown` / `keydown` / `wheel` after 600ms) | Title and original favicon restore immediately from `documentElement.dataset`, toast removes, OS notification clears, and window `drawAttention` resets to `false`. |
| `Extension Hot-Reload / Reinjection` | Newer script generation mounts on an already-open Gemini tab | New namespace generation token invalidates prior generation; old instance disconnects `MutationObserver`/intervals on next tick, and startup self-heals any stuck `data:image/svg+xml` favicon. |
| `Command-Only Card Filter` | `onlyCommandCards = true` in MV3 settings and `<remy-confirmation-card-v2>` appears without vs. with code/command DOM structure | Cards containing `pre/code/.code-block/[class*="command"]` are auto-approved; non-command confirmation cards (e.g., email/calendar cards without code blocks) and all `.cdk-overlay-container` dialogs are left untouched. |
| `Core Mirror Drift` | Developer edits `app/reflex_core.js` without syncing `extension/reflex_core.js` (or vice versa) | `./ops/verify-harness.sh --all` fails deterministically with SHA-256 mismatch error before commit. |
| `Approval Loop Fuse / Exhausted Click` | `>= 6` clicks within 60s on one tab, or Tier-1 DOM + 2 Tier-2 CDP trusted clicks fail to clear button | Core trips 60s fuse (`loop_paused`) or marks button exhausted; container logs `loop_fuse_tripped`/`trusted_click_unverified`; MV3 triggers orange `▶▶ 需手动确认 ◀◀` alert (`button_gone_or_hidden` treated as approved). |
| `Login -> Guard Recovery` | Google session expires (`AUTH_REQUIRED`), user signs in via `./gauto login`, then switches to `./gauto start` | Once Hub reports `hasAppShell && !authRequired`, `SessionPool` excludes stale `auth_required` workers from `mounted_urls`, rotates them first onto authoritative sidebar URLs, and resets `auth_required = False`. |
| `CAPTCHA / /sorry Circuit Breaker` | Any container tab navigates to `/sorry` or `recaptcha` | `SessionPool` flags `CAPTCHA_HALT`, releases focus emulation, blocks reloads/rotations, and `Supervisor` immediately transitions to `standby` (`stop_reason = "captcha_challenge"`). |
| `Directory Push Exclusion & Override` | `devctl push <dir> <remote>` without vs. with `--include-all` | Default excludes `.git`, `node_modules`, `__pycache__`, `.venv`, `target` (matching `devctl pull`); `--include-all` includes all entries subject to `pathguard`. |
| `Malicious / Corrupted Archive Stream` | SHA-256 mismatch, `../` or symlink target escaping root, or uncompressed bytes `> 2 GiB` on `push` or `pull` | `archiveio` aborts extraction, closes and removes uncommitted `.tmp-*` file, leaves pre-existing target files intact (zero `O_TRUNC` corruption), and returns non-zero exit / HTTP `403`/`413`/`422`. |
| `Multi-Endpoint Large Upload Failover vs 4xx` | `devctl push` (>64 KiB raw/gzip or dir) hits `502/522`/reset on primary & fallback #1 vs. `401/403` auth error on primary | On `502/522`/reset: `poolDaemon` reopens local file per attempt, fails over to live fallback #2, strips `X-Devctl-*` headers, and succeeds; on `401/403`: returns error immediately without failing over. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Unified Structural DOM Reflex, Parity & ADR-001 Gate):** WHEN `./ops/verify-harness.sh --all` runs THE SYSTEM SHALL syntax-check (`node --check`) and scan every `.js` file in `extras/gemini-auto/app/` and `extras/gemini-auto/extension/`, asserting `<= 400` lines, exact SHA-256 parity between `app/reflex_core.js` and `extension/reflex_core.js`, structural `<remy-confirmation-card-v2>` selection, and zero bilingual button-text regexes (`DANGER_*`, `PROMPT_CUE_*`, `EXACT_CONFIRM_*`, `NEGATIVE_BTN_*`).
- **AC-2 (Zero Thinking False-Positive & Clean Alert Teardown):** WHEN a Gemini tab is actively generating or in a `< 4s` inter-tool gap (or `< 10s` post-approval cooldown) THE SYSTEM SHALL remain in `RUNNING`/`SETTLING` without firing completion alerts; WHEN generation ceases for `>= 4s` after `>= 5s` total runtime THE SYSTEM SHALL emit `COMPLETED`, and UPON tab activation, window focus, or user input THE SYSTEM SHALL restore the original tab title and non-SVG favicon 100% of the time.
- **AC-3 (Structural Command-Only Filter & Dialog Safety):** WHEN `onlyCommandCards` is enabled THE SYSTEM SHALL auto-click `<remy-confirmation-card-v2>` containing structural code/command elements while ignoring `<remy-confirmation-card-v2>` lacking them; IF any dialog opens in `.cdk-overlay-container` outside `<remy-confirmation-card-v2>` THE SYSTEM SHALL perform zero clicks regardless of settings.
- **AC-4 (Stateful `SessionPool` Login Recovery & Size/Complexity Budget):** WHEN `SessionPool` transitions from `AUTH_REQUIRED` to `OK` on the Hub tab WHILE worker tabs hold stale `auth_required = True` state THE SYSTEM SHALL rotate those stale workers onto authoritative sidebar conversation URLs without container restart, while keeping `supervisor.py < 260` lines, `tab_pool.py <= 500` lines, and all functions `<= 15` cyclomatic/cognitive complexity.
- **AC-5 (Symmetric Directory Exclusions, Cross-OS Vet & Atomic Pull):** WHEN `devctl push <dir> <remote>` executes without `--include-all` THE SYSTEM SHALL omit `.git`, `node_modules`, `__pycache__`, `.venv`, and `target` (and include them WHEN `--include-all` is passed); WHEN `devctl pull` encounters a mid-stream truncation, checksum mismatch, or symlink escape THE SYSTEM SHALL fail without corrupting or truncating pre-existing destination files; AND `GOOS=windows GOARCH=amd64 go vet ./...` SHALL pass with zero warnings.
- **AC-6 (N-Endpoint Large Stream Failover & Zero Header Leak):** WHEN `devctl push` uploads a compressible file (`> 64 KiB`), precompressed binary, or directory against `[dead_ep1, dead_ep2, live_ep3]` THE SYSTEM SHALL fail over through `poolDaemon` (`cmd/devctl/replay.go`) and succeed on `live_ep3` in a single `devctl push` invocation without leaking any `X-Devctl-*` headers upstream or masking `401`/`403` responses, while keeping `daemon.go < 500` lines.
- **AC-7 (Unified `devctl job start` & `devctl -w` CLI Grammar):** WHEN a caller runs `devctl job start -w "echo hello"`, `devctl job start "echo hello"`, `devctl -w "echo hello"`, OR `devctl job start -w -- echo hello` THE SYSTEM SHALL parse and execute the task identically and expose updated `--help` usage strings.

## 7. Testing Decisions & Seams

- **Confirmed Public Seams (3 High-Level Boundaries):**
  1. **Seam 1 — Gemini DOM Reflex Core Contract Seam (`window.__GeminiReflexCore` + real headless Chromium E2E):** Tested in `extras/gemini-auto/tests/selftest.py` against a local mock Gemini Angular DOM fixture covering both host adapters: Tier-1 DOM click, Tier-2 trusted click escalation, structural `onlyCommandCards` positive/negative cards, non-confirmation `.cdk-overlay-container` dialog non-click safety, thinking/tool-gap anti-false-positive phase transitions, and title/favicon restore on focus/hot-reload.
  2. **Seam 2 — `SessionPool` + `BrowserPort` Seam (`extras/gemini-auto/app/tab_pool.py`):** Tested in `extras/gemini-auto/tests/test_supervisor_unit.py` by driving `SessionPool` public methods (`reconcile_targets`, `on_page_push`, `on_network_event`, `tick`, `summary`) with a deterministic `FakeBrowserPort` adapter—verifying multi-step sequences (`AUTH_REQUIRED` -> `login` -> `guard` worker recovery, cold-first LRU rotation with hot-tab pinning, dead-stream/half-open reload budget, and `/sorry` CAPTCHA circuit breaker) without mocking or calling private helpers.
  3. **Seam 3 — `devctl` ↔ `devd` Black-Box E2E Seam (`tests/e2e/`):** Tested by compiling real `devctl` and ephemeral `devd` instances over `pool.sock` and HTTP (`go test -race ./...`), verifying symmetric `push`/`pull` directory exclusions (`--include-all`), symlink-escape rejection and atomic pull preservation of pre-existing files on corrupted streams, 3-endpoint large-file/directory upload failover + zero `X-Devctl-*` header leak (`failover_test.go`), and unified `devctl job start [-w]` positional vs. `--` argv execution (`jobs_test.go`, `v2_client_test.go`).
- **Behavioral Test Focus:** Assert observable state transitions, filesystem outcomes, HTTP headers, and DOM attributes at the 3 public seams above; replace white-box tests coupled to deleted internal `tab_pool` helpers with `SessionPool` state-sequence tests.
- **Prior Art:**
  - `extras/gemini-auto/tests/selftest.py` (containerized real-Chromium mock server suite)
  - `extras/gemini-auto/tests/test_supervisor_unit.py` (fast `<1s` deterministic Python unit suite)
  - `tests/e2e/{artifacts_dir_test.go, artifacts_single_test.go, failover_test.go, jobs_test.go, v2_client_test.go}` (Go black-box `-race` contract suite)
