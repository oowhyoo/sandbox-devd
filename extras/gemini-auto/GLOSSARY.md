# Gemini Auto & Norn Glossary

Automated browser runtime and host orchestration tools for managing Gemini Web sessions, parallel task workers, autonomous missions (**Norn**), and account conversation history across isolated per-account Debian Chromium containers (**Account Sandbox** instances).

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

**Warm Pool**:
Pre-warmed idle Gemini Web tabs maintained by `extension/bg_warm.js` so new **Worker Lease** allocations attach immediately without cold-boot latency.
_Avoid_: standby tabs, spare windows

**Worker Lease**:
A time-bounded, eviction-exempt Gemini Task-mode tab allocated to a host controller (`gtask` or `gswarm`) for isolated delegated work or attached conversation control.
_Avoid_: worker tab, job slot

**Norn**:
The autonomous multi-account agent control plane operated via the `gtask` CLI (`task/*.py`, `skill/norn/SKILL.md`), encompassing the mission backlog, **DAG Kernel**, **Event-Driven Dispatcher**, **Patrol Loop**, **L2 Critic**, and **3-Tier Agent Memory**.
_Avoid_: commander bot, gtask daemon

**Task Session**:
A host-tracked handle binding a short task ID to a target **Account Sandbox**, its active **Worker Lease**, and its cloud **Chat Record**, created either by spawning a fresh Gemini Task or attaching an existing **Chat Record**.
_Avoid_: job, thread handle, proxy session

**Scheduled Mission**:
A mission entry in `missions.json` gated by `run_at` (ISO-8601 deferred execution) and/or `recur` (`daily@HH:MM`, `weekly@DAYS@HH:MM`, `every:Nh/Nd`) evaluated by `task/schedule.py` (`NORN-01`) and controllable via `gtask mission pause|resume|tick`.
_Avoid_: cron mission, timer card

**DAG Kernel**:
The pure, deterministic scheduling engine (`task/dag_kernel.py`) that resolves mission dependency graphs, enforces per-repo/per-worktree/scoped mutex locks, budgets quota across **Account Sandbox** instances, and selects concurrent missions with zero LLM token overhead (`ADR-009`).
_Avoid_: priority script, mission sorter

**Event-Driven Dispatcher**:
The host control-plane coordinator (`task/dispatcher.py`, `gtask dispatch`) that watches lease state transitions via Linux `inotify`, reconciles mission states against `missions.json`, injects 3-tier memory playbooks, and wakes **Semantic Brain** sessions strictly on the 4 `ADR-009` triggers.
_Avoid_: commander loop, polling scheduler

**Semantic Brain**:
A one-shot LLM **Task Session** (`role: "brain:<trigger>"`) woken by the **Event-Driven Dispatcher** strictly on one of the 4 `ADR-009` triggers (`dag_decomposition`, `anti_laziness_verification`, `deadlock_exception`, `paradigm_rfc_reflection`), never for routine polling or prose state copying.
_Avoid_: macro observer, polling commander, supervisor queue

**L2 Critic**:
A read-only cross-account `helium` verification session fanned out by `task/critic_fanout.py` to independently audit `VERIFY_PENDING` mission worktrees before integration.
_Avoid_: verifier bot, PR reviewer

**3-Tier Agent Memory**:
The host-side memory store (`task/memory.py`, under `<GAUTO_ROOT>/memory/`) comprising Hot Injected Playbooks (`playbooks.json`, Top-3 `<= 900` chars injected on dispatch), Warm Distilled Rules (promoted from failure episodes and pruned on low help-rate/staleness), and Cold Episode Logs (`episodes.jsonl`).
_Avoid_: chat cache, prompt dump

**Quota Cooldown**:
A per-(**Account Sandbox**, model) temporary backoff window recorded on the host when a model hits its 5-hour rolling quota or a sandbox halts on CAPTCHA/auth, steering `--auto` dispatch to fail over to another healthy **Account Sandbox** or emit `DEFERRED_QUOTA_WAIT`. Quota-driven silent `neon -> helium` downshifting is disabled (`ADR-010`); model fallback to `helium` occurs only with explicit `--fallback`.
_Avoid_: rate-limit flag, ban timer, throttle cache

**Patrol Loop**:
A host-side watchdog check (`gtask patrol`) that reconciles live **Worker Lease** states, reclaims idle leases and completed `brain:*` sessions, records **Quota Cooldown** transitions, detects dead-stream stalls (`META-06`), runs **3-Tier Agent Memory** maintenance, and delegates mission dispatch to the **Event-Driven Dispatcher**.
_Avoid_: cron poller, infinite watcher, patrol queue

**Portfolio Patrol**:
Cross-repository hygiene scanning (`gtask patrol --portfolio`, `task/portfolio_patrol.py`) that inspects active host projects for drift, dirty trees, and follow-up maintenance opportunities.
_Avoid_: repo scanner, fleet linter

**File-Spool**:
The host-side inbox/outbox fallback queue (`<GAUTO_ROOT>/spool/`, `task/spool.py`, watched by `gtask-spool.path`) used when direct `devctl` CLI commands hit `POLICY_DECISION_DENY`.
_Avoid_: file pipe, drop folder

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
