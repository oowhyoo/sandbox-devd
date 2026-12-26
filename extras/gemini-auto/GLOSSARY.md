# Gemini Auto

Automated browser runtime and host orchestration tools for managing Gemini Web sessions, parallel task workers, and account conversation history across isolated per-account Debian Chromium containers (**Account Sandbox** instances).

## Multi-Account Isolation

**Account Sandbox**:
A named, self-contained local runtime unit—owning one isolated Chromium container, browser profile, guard state, and event log—bound to a single Google account.
_Avoid_: account, profile, slot, instance

## Browser Runtime & Guard

**Pinned `/app` Hub**:
The single always-open `https://gemini.google.com/app` tab that serves as the authoritative source for sidebar discovery and account-level session operations.
_Avoid_: main tab, home tab

**Passive Guard Tab**:
A monitored Gemini Web tab held in the browser's LRU pool to auto-approve confirmation cards and recover stalled streams without stealing desktop focus.
_Avoid_: background tab, watcher tab

**Worker Lease**:
A time-bounded, eviction-exempt Gemini Task-mode tab allocated to a host controller (`gtask` or `gswarm`) for isolated delegated work or attached conversation control.
_Avoid_: worker tab, job slot

**Task Session**:
A host-tracked handle binding a short task ID to a target **Account Sandbox**, its active **Worker Lease**, and its cloud **Chat Record**, created either by spawning a fresh Gemini Task or attaching an existing **Chat Record**.
_Avoid_: job, thread handle, proxy session

**Supervisor Session**:
A lightweight **Task Session** (defaulting to `helium` and reused by title when active) triggered by the **Patrol Loop** to inspect, steer, or advance another **Task Session** without self-attachment or sidebar pollution.
_Avoid_: monitor loop, self-watcher, watchdog tab

**Quota Cooldown**:
A per-(**Account Sandbox**, model) temporary backoff window recorded on the host when a model hits its 5-hour rolling quota or a sandbox halts on CAPTCHA/auth, steering `--auto` dispatch to fail over to another healthy **Account Sandbox** or downgrade from `neon` to `helium`.
_Avoid_: rate-limit flag, ban timer, throttle cache

**Patrol Loop**:
A host-side scheduled check (`gtask patrol`) that reconciles live **Worker Lease** states, reclaims idle leases, records **Quota Cooldown** transitions, and optionally triggers a **Supervisor Session** for queued missions.
_Avoid_: cron poller, infinite watcher, daemon loop

**History Worker Tab**:
A dedicated, single-concurrency background Gemini Web tab managed by the extension to execute structural DOM sidebar pagination, conversation export, and cloud deletion without disrupting the **Pinned `/app` Hub**, **Passive Guard Tab** pool, or active **Worker Lease** slots.
_Avoid_: scraper tab, temp tab

## History Management

**Chat Record**:
A single Gemini Web `/app/<id>` conversation in the user's account history, uniquely identified by its `chat_id`.
_Avoid_: thread, item, chat entry

**History Index**:
The local metadata catalog of discovered **Chat Record** entries (IDs, titles, pinned status, and export/deletion state) stored on the host.
_Avoid_: cache, list file

**Export Archive**:
The incrementally synced local copy of exported **Chat Record** contents stored in dual JSON and Markdown formats on the host.
_Avoid_: dump, snapshot

**Deletion Plan**:
An explicit manifest of target **Chat Record** IDs validated in dry-run mode before executing cloud deletion.
_Avoid_: delete list, batch file

**Trash Backup**:
An immutable local copy of a **Chat Record** written immediately prior to cloud deletion so removed conversations remain recoverable locally.
_Avoid_: temp copy, archive

**Active Session Guard**:
The deletion safety rule that prevents removing any **Chat Record** currently active in the **Pinned `/app` Hub**, a **Passive Guard Tab**, a **Worker Lease**, or marked as pinned unless explicitly overridden.
_Avoid_: skip list, protection flag

## Observability & Miss Diagnostics

**Sidebar Signal**:
The live state indicator observed for a **Chat Record** inside the **Pinned `/app` Hub** sidebar, comprising its list rank, raw icon set (such as `flag`, `progress_activity`, or unrecognized icons), and derived priority.
_Avoid_: sidebar status, hot flag, nav icon

**Stale Flag**:
A **Sidebar Signal** `flag` state that persists on a **Chat Record** in the **Pinned `/app` Hub** even after its mounted **Passive Guard Tab** escalates through SPA soft-sync and a full tab reload without finding any pending confirmation card or active generation stream, causing the tab to emit a `stale_flag_orphaned_card` **Diagnostic Trace**, back off, and yield eviction priority to active hot chats.
_Avoid_: stuck tab, ghost flag, zombie approval

**Guard Event**:
A lifecycle or outcome record emitted by the container runtime (such as auto-approval, tab opening, stall refresh, or standby transition) that drives cumulative counters and audit history.
_Avoid_: audit log, metric event

**Diagnostic Trace**:
A state-change or anomaly record capturing why a **Chat Record** or **Passive Guard Tab** was skipped, blocked, failed to click, or lost connectivity, isolated from **Guard Event** approval counters.
_Avoid_: debug log, miss log, error entry

**Incident Snapshot**:
A point-in-time capture of active tab states and **Sidebar Signal** entries attached to a high-severity **Diagnostic Trace** (such as click exhaustion, pool starvation, or `auth_required` standby) for post-mortem miss attribution.
_Avoid_: state dump, context blob
