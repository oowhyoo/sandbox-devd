# GTask Architecture, Control-Plane Efficiency & Self-Evolution Audit

> **Status:** Historical Record / Superseded (point-in-time audit; references retired path `task/commander.py`, replaced by `task/exception_wake.py`).

**Date:** 2026-12-26 (19:40 CST)  
**Scope:** Read-only code & live-telemetry audit of `~/projects/sandbox-devd/extras/gemini-auto/` (`AGENTS.md`, `ARCHITECTURE.md`, `ADR-001`–`010`, `task/*.py`, `extension/*.js`, `app/bridge.py`, `docs/meta-system-audit.md`) and `~/.local/share/gemini-auto/` (`patrol_log.jsonl`, `patrol_status.json`, `dispatcher_state.json`, `commander.json`, `meta_audit_state.json`, `quota_state.json`, `missions.json`, `tasks.json`, `accounts/{pro,pro01}/state/*`).  
**Constraints Observed:** Zero edits to source code, tests, `missions.json`, or git state; zero container restarts.

---

## Executive Summary

After 43 completed missions and 10 ADRs, `gtask` successfully eliminated LLM polling from steady-state dispatch (`scheduling_llm_tokens = 0` across 95 cycles) and hardened browser automation (`ext v4.0.19`). However, live telemetry reveals four systemic pathologies that eroded real agent productivity:

1. **Counter & Metric Illusions:** `pro`'s `253` `total_dead_stream_refreshes` (vs `3` on `pro01`) is **92.1% historical pre-fix baggage** (`234/254` events occurred Dec 20–25 before `pro01` existed) carried forever by an unwindowed monotonic counter (`app/bridge.py:165-173`). Likewise, `commander.json`'s `47/48` `restarts_completed` is a **counter bug** (`task/commander.py:349`): it increments on every in-place `continued` turn (`33` turns + `5` spawns + `9` real rotations = `47`), placing the Commander 1 wake from auto-disabling itself.
2. **Latency & Serialization Bottlenecks:** `warm_pool` sat at `hits=0, misses=0` on `pro01` because `ext v4.0.19` deployed only to a `92%`-hot sandbox while `ADR-010` routed 100% of dispatches to `pro` (running a pre-warm-pool extension until 19:37 CST). Far larger than browser spawn latency (`3–12.6s` cold vs `2–5s` warm) is **repo-mutex serialization**: `33/43` (`76.7%`) missions targeted `gemini-auto` on a single shared checkout, accumulating `21,875s` (`6.08h`) of inter-mission gaps across an `11.04h` wall span while 9 of 10 fleet worker slots sat idle.
3. **Complexity & I/O Debt:** The `task/` control plane + `gtask` CLI has ballooned to **8,477 LOC across 21 Python files** (4 files hugging the 800-line harness cap), **10 lock files** (including duplicate `.missions.lock` + orphan `missions.json.lock`), **12+ state files** (including dead `patrol_queue.json` and `observer_handoff.md`), and a **1.19 MB `patrol_log.jsonl` for just 200 lines (`5,953 B/line`)** rewritten atomically every 120s (`~36 MB/hr` write amplification).
4. **Goodhart Drift in Self-Evolution:** **28/43 (`65.1%`)** of completed missions and **34/122 (`27.9%`)** of all tasks were internal control-plane/meta-audit work rather than user-facing product or DX improvements. `task/meta_audit.py:217-221,314` created a self-feeding loop: hardcoded `avg_concurrency < 1.5` alerts fired during single-repo waves and drained queues, prompting the 30-minute Sentinel to inject high-priority (`P5–P15`) `META-*`/`ARCH-*` cards that preempted external repos, further serialized `gemini-auto`, and re-triggered `efficiency_alert=True`.

---

## 1. Reliability & Latency Bottlenecks

### 1.1 Root Cause: `pro` `total_dead_stream_refreshes = 253` vs `pro01 = 3`

- **Code Root Cause (Unwindowed Lifetime Persistence + Conflated Events):**
  - `app/bridge.py:165-173` (`_initial_summary`) reloads `total_dead_stream_refreshes` from `status.json` on every startup and re-injects it into the extension via `SET_MODE` (`app/bridge.py:216`). It is never reset or windowed.
  - `extension/bg_pool.js:439-442` increments the exact same `totalRefreshes` counter for both `dead_stream_refreshed` and `remote_stall_refreshed`, exposing both under the misleading field name `total_dead_stream_refreshes` (`app/bridge.py:204`).
- **Live Telemetry Proof (`accounts/pro/state/events.jsonl`, 3,161 lines):**
  - Daily distribution of all `254` `remote_stall_refreshed` events on `pro` (`253` persisted in `status.json`):
    - `2026-12-20`: `12` | `12-21`: `27` | `12-22`: `10` | `12-23`: `40` | `12-24`: `63` | `12-25`: `82` | **`12-26`: `20`**
  - **234 of 254 (`92.1%`)** occurred *before* `2026-12-26`—before `pro01` was even provisioned (`2026-12-25 06:50`) and before `M01b`/`ext v4.0.15` raised the `TOOL_RUNNING` stall ceiling to `600s` (`extension/bg_pool.js:423`) and bounded reloads via `MAX_RELOADS_PER_HOUR`.
  - A single legacy passive tab (`app/b5f1e71b55ab316a`) generated **65** `remote_stall_refreshed` reloads alone; the top 5 pre-fix tabs (`b5f1e71b55ab316a`, `75fdc25835082ce0`, `ee769dd98ba1211f`, `92a5acf0661eb3be`, `dba082d1758a03fb`) account for `141/254` (`55.5%`).
  - Only **3** refreshes occurred on `pro` after Meta-Audit Run #5 (`250 -> 253`), identical to `pro01`'s `3` (`ead93d508ea4b0ea`, `1f5f557db3150f2a`, `b514300eb55f98f3`).
- **Operational Impact:** Meta-Audit Run #15 (`docs/meta-system-audit.md:243`) cited `pro`'s `253` refreshes as evidence of active sandbox unreliability—a false diagnosis induced by a cumulative lifetime counter.

### 1.2 Root Cause: `commander.json` `restarts_completed = 47 / 48`

- **Code Root Cause (Wake Counter Misnamed as Restart Counter):**
  - In `task/commander.py:717-724`, `ensure_commander_alive()` calls `_send_or_spawn_commander()`, which returns `reused=True, rotated=False` (`action="continued"`) when steering an existing session via `cmd_send` (`task/commander.py:448`).
  - Line `720` unconditionally calls `_update_cfg_after_launch()`, where **`task/commander.py:349`** unconditionally executes:
    ```python
    fresh["restarts_completed"] = int(fresh.get("restarts_completed") or 0) + 1
    ```
  - Line `362-363` then permanently sets `fresh["enabled"] = False` once `restarts_completed >= 48`.
- **Live Telemetry Proof (`patrol_log.jsonl`, 200 lines; `commander.json:7-8`):**
  - Exact breakdown of `supervised` actions that invoked `_update_cfg_after_launch()`:
    - `continued` (`reused=True, rotated=False`): **`33`**
    - `spawned` (`reused=False, rotated=False`): **`5`**
    - `rotated` (`reason="dead_stream_stall"`): **`5`**
    - `rotated` (`reason=None`, age/turn limit): **`4`**
  - **Sum: `33 + 5 + 5 + 4 = 47`**—an exact 1:1 match with `commander.json` (`restarts_completed: 47`).
  - Only **9 actual rotations** (and 14 total sessions) occurred; 70.2% (`33/47`) of the "restart budget" was burned by normal in-place `cmd_send` continuations. One more wake will silently disable the Commander.

### 1.3 Root Cause: `warm_pool` `hits=0 / misses=0`

- **Asymmetric Deployment + Quota Routing Mismatch:**
  - `ARCH-03` (`extension/bg_warm.js`, `ext v4.0.19`) was activated only on `pro01` at `19:01:39 CST` because `pro` held active leases (`PB-04` forbids restarting active sandboxes).
  - At `19:01–19:37 CST`, `pro01` was saturated at `current_pct = 92%` (`turns_5h = 57–59`), whereas `pro` had freshly reset (`0% -> 31%`, `weekly_reset_imminent = true`). `ADR-010` routing therefore directed **100% of dispatches** (`ARCH-07`, `ARCH-08`, `META-07`, `META-09`, `META-10`) to `pro`—which had no `bg_warm.js` loaded.
  - Consequently, `pro01`'s warm tab idled for 30 minutes (`19:05:40 -> 19:35:40`), tripped `WARM_MAX_AGE_MS` (`stale_ttl` recycle, `extension/bg_warm.js:6,251`), and logged `hits=0, misses=0, recycles=1`. Immediately after `pro` finally restarted at `19:37:56 CST` on `v4.0.19`, `pro` scored `warm_tab_claimed = 2` (`hits=1` in `status.json`) within 90 seconds.
- **Unconditional Warm-Tab Waste (`extension/bg_warm.js:279-285`):** `reconcile()` spawns and recycles a warm `/app` tab on *every* online `guard` sandbox regardless of quota state—burning Chromium RAM and triggering 30-minute tab churn on a `92%–100%` quota-blocked sandbox that cannot receive work for 90+ minutes.

### 1.4 Quantified Latency & Repo-Mutex Serialization Cost

| Operation / Stage | Measured / Code-Bounded Latency | Primary Evidence (`file:line` / Telemetry) |
| --- | --- | --- |
| CLI Read-Only RTT (`ls` / `snapshot` / `accounts` / `dispatch --dry-run`) | **`211.8 – 261.0 ms`** | Live subprocess timing (`ls=211.8ms`, `snapshot=215.4ms`, `accounts=236.2ms`, `dispatch=261.0ms`) |
| `gtask read` (DOM snapshot) | **`~250 – 600 ms`** | `extension/bg_lease.js:314-335` (`LEASE_GET_SNAPSHOT`, 2s timeout, bypasses `uiQueue`) |
| `gtask send` (existing lease) | **`~1.0 – 3.0 s`** | `extension/bg_lease.js:511-558` (`withLeaseLock` + `LEASE_WAIT_COMPOSER` + `uiQueue` P1 + `LEASE_ACTUATE_TURN`) |
| Cold `gtask new` (tab hydration + actuation) | **`~6.0 – 16.0 s`** | `warm_tab_ready.hydrate_ms`: `pro=[2.95–3.40s]`, `pro01=[3.01–12.57s]` + `uiQueue` P1 + `awaitChatUrl` (`bg_lease.js:383-426`) |
| Warm `gtask new` (pre-hydrated claim) | **`~2.0 – 5.0 s`** | Saves `3.0–12.6s` hydration (`bg_lease.js:361-370`, 2s `LEASE_WAIT_COMPOSER` check) |
| Bridge Burst Spawn Pacing | **`+4.0 – 7.0 s` per burst spawn** | `app/bridge.py:42-43,452-465` (`spawn_min_interval_sec=4.0` + `0–3.0s` jitter) |
| **Repo-Mutex Serialization (`gemini-auto`)** | **`21,875 s` (`6.08 h`) inter-mission gaps; `133 s` median gap** | `missions.json`: `33/43` (`76.7%`) on `gemini-auto`, `5.79h` active run time stretched across `11.04h` wall span (`3` overlaps) |

**Key Takeaway:** Browser spawn latency (`~3–12s` saved by `warm_pool`) is **two orders of magnitude smaller** than median mission runtime (`494s` / `8.2m`) and **three orders of magnitude smaller** than repo-mutex serialization (`6.08h` lost across 33 single-repo missions). Even with `10` total fleet slots (`5` on `pro` + `5` on `pro01`), shared-checkout repo locking capped `gemini-auto` throughput at `<= 1.0` concurrent worker.

---

## 2. Architecture & Complexity Debt (Subtraction Audit)

### 2.1 Codebase & Module Fragmentation

The `task/` control plane + `gtask` CLI now spans **8,477 LOC across 21 Python files** (out of ~16,782 LOC total across `task/`, `extension/`, `app/`, and host CLIs). Four files sit right below the 800-line harness cap (`dag_kernel.py` 795L, `dispatcher.py` 787L, `patrol.py` 781L, `commander.py` 767L), which drove artificial micro-splits (`anomalies.py` 125L, `lifecycle.py` 211L, `parity.py` 248L) rather than clean domain boundaries.

### 2.2 State, Lock & Log File Sprawl (`~/.local/share/gemini-auto/`)

- **10 Lock Files:** `.commander.lock`, `.commander_state.lock`, `.dispatcher.lock`, `.meta_audit.lock`, `.missions.lock`, `.patrol.lock`, `.quota.lock`, `.tasks.lock`, `memory/.memory.lock`, **plus** an orphan `missions.json.lock` (0 bytes, Dec 26 18:57) created outside `task/store.py`'s `.missions.lock` convention—meaning concurrent writers using different lock filenames can race on `missions.json`.
- **12+ State/Log Files (including dead legacy files):**
  - **Dead/Obsolete:** `patrol_queue.json` (759B, untouched since 08:09 CST; banned by `ADR-008`), `observer_handoff.md` (1,866B, untouched since 13:22 CST).
  - **Redundant Prose Mirror:** `commander_state.md` (2,221B) exists solely as a lossy summary of `missions.json`, already responsible for two dropped-card incidents (`13/18` vs `13/23` in Run #4; `14/23` vs `14/27` in Run #5).
- **`patrol_log.jsonl` Write Amplification (`1.19 MB` for 200 lines = `5,953 B/line`):**
  - Even after `META-02`, `task/patrol.py:639-665,754-780` only strips `drift_files` from `health_anomalies` and `skipped_blocked`, while dumping full snapshots on **every 2-minute tick** and rewriting the entire `1.19 MB` file atomically (`~36 MB/hr`):
    - `mission_roi`: **`320 KB` (`26.9%`)** — repeats the entire historical ROI summary every 2 minutes!
    - `health_anomalies`: **`220 KB` (`18.5%`)**
    - `supervised`: **`204 KB` (`17.2%`)**
    - `repo_health`: **`194 KB` (`16.3%`)** — still dumps the full 8-file `harness_drift_files` array every 2 minutes!
    - `accounts` (`90 KB`, `7.6%`) + `active_tasks` (`60 KB`, `5.0%`).
- **Dual-Timer Race:** `systemctl --user list-timers` shows `gtask-dispatcher.timer` (2m) and `gtask-patrol.timer` (2m) firing **1 ms apart** (`19:39:17 CST`, `22ms` vs `23ms` ago), competing on `.missions.lock`, `.tasks.lock`, and `.quota.lock` every 120 seconds.

### 2.3 Explicit Subtraction Matrix (Delete / Merge Without Losing Invariants)

| Target | Current Size | Action | Invariant Preserved |
| --- | --- | --- | --- |
| `task/benchmark.py` | 197 LOC | **DELETE** (or move to `tests/`) | Offline synthetic workload (`~/repo-a..d`); zero production callers. |
| `task/commander.py` + `commander.json` + `commander_state.md` | 767 LOC + 2 state + 2 lock files | **DELETE / REPLACE** with `<100L` stateless exception wake | `ADR-009`/`ARCH-08` already moved scheduling to `dispatcher.py`; removes `47/48` lockout bug and prose drift. |
| `task/mission.py` | 184 LOC | **MERGE** into `dispatcher.py` + `repo_guard.py` | Thin 184L pass-through wrapper (`run_mission_tick -> dispatch_once`). |
| `patrol_queue.json`, `observer_handoff.md`, `missions.json.lock` | 3 runtime files | **DELETE** | Dead pre-`ADR-008`/`009` artifacts & stray lock file. |
| `gtask-dispatcher.timer` + `gtask-meta-observer.timer` | 2 systemd timers | **CONSOLIDATE** into single `gtask-patrol.timer` (calling `dispatch once` inline) | Eliminates 1ms dual-timer lock contention and 30m idle Sentinel burn. |
| 10 `.lock` + 8 JSON state files | 18 runtime files | **CONSOLIDATE** into 1 stdlib `sqlite3` WAL DB (`state.db`) or 1 `.control_plane.lock` + compact 400B/line ring log | Preserves ACID atomicity with zero external dependencies and `-93%` patrol log bytes. |

---

## 3. Self-Evolution & Multi-Agent Mutual Supervision Redesign

### 3.1 Structural Diagnosis: Why Overnight Autonomy Drifted Into Goodhart Navel-Gazing

Quantitative audit of all **43 missions** (`missions.json`) and **122 tasks** (`tasks.json`) proves severe internal-metric drift:

- **Mission Mix:** **`28 / 43` (`65.1%`)** were internal control-plane/meta-audit/self-infra missions (`10 META-*`, `8 ARCH-*`, `3 W3-*`, `6 M01*/M02`, `W2-04`). Only **`15 / 43` (`34.9%`)** delivered external repo or real user/DX value (`4 DDZ-*`, `2 DX-*`, `M00`, `M03`–`M08`, `M06b`, `W2-03`).
- **Supervision Tax:** **`34 / 122` (`27.9%`)** of all spawned sessions were pure supervisors (`12 commander + 8 legacy commander/observer + 12 meta_audit + 2 legacy meta_audit`), burning scarce `neon` and `helium` 5h quota without writing user-facing code.

Three structural design flaws guaranteed this drift:

1. **Proxy KPIs Disconnected From User Value (`task/meta_audit.py:21-22,217-221`):** `efficiency_alert` fires strictly on `avg_concurrency < 1.5` or `idle_ratio > 0.25`. Neither metric knows whether a mission actually improved code quality, reduced human friction, or produced a mergeable diff.
2. **Self-Feeding Card-Injection Loop (`task/meta_audit.py:314`):** Whenever `efficiency_alert=True`, the Sentinel prompt explicitly mandates: *"PARADIGM-QUESTIONING MANDATE... write a concise Architecture RFC... Inject/reprioritize 1-2 P5-P15 structural META-* or ARCH-* cards in missions.json."* Because `P5–P15` preempts user missions (`P23–P80`), every false-positive alert (Runs #12, #14, #15) injected more `gemini-auto` cards -> which serialized behind the single repo mutex -> which held concurrency at `1.0 < 1.5` -> which re-triggered `efficiency_alert=True` 30 minutes later.
3. **Blindness to Real Trajectories & DX:** Neither `meta_audit.py` nor `commander.py` ever inspected actual worker transcripts (`gtask read`), `POLICY_DECISION_DENY` counts, test-retry loops, or `git diff` quality—only its own JSON telemetry files (`patrol_status.json`, `dispatcher_state.json`, `quota_state.json`). That is why human intervention was still required to audit trajectories and DX.

### 3.2 Proposed Clean, Low-Burn Multi-Agent Mutual Supervision Topology

Follow `PB-11` (orthogonal parallelism + centralized validation bottleneck + zero peer-to-peer chatter) with **4 strict layers**:

```text
L0: Deterministic Kernel (0 LLM tokens, single 2m timer / inotify)
    ├── Lease hygiene, quota-aware routing (ADR-010), worktree lock manager
    ├── Compact telemetry ring (<400 B/row) & hard P0 outage alerts only
    └── Dispatches L1 Workers + triggers L2 Critic on completion/failure

L1: Orthogonal Workers (neon/helium by task type, isolated git worktrees)
    └── Execute user-prioritized missions across disjoint repos/subsystems

L2: Fresh-Context Verification Critic (helium, read-only, EVENT-DRIVEN ONLY)
    ├── Triggered ONLY on: (a) worker TURN_COMPLETED (pre-DONE gate), or (b) attempt >= 2 failure
    ├── Inspects primary artifacts: actual `git diff`, test results, and worker trajectory tail
    └── Verdict: PASS (mark DONE) | REJECT (1 targeted retry with root-cause feedback) | PARK (escalate to human)

L3: Trajectory-Mining North-Star Auditor (helium, BATCH-DRIVEN: every N=10 user missions or on demand)
    ├── NEVER runs on a 30m wall-clock timer
    ├── Mines real worker trajectories + git diffs + devctl deny/retry logs (not just JSON counters)
    └── Subject to Hard 20% Self-Infra Cap: META/ARCH cards <= 20% of queue and P >= 20 unless P0 outage
```

### 3.3 Human-Aligned North-Star KPIs (Replacing `avg_concurrency` / `idle_ratio`)

| North-Star KPI | Definition | Target / Action Threshold |
| --- | --- | --- |
| **User-Value Quota Yield** | Verified external-repo / DX missions completed per `100%` 5h quota burned | `>= 6.0` missions / 100% 5h (currently dragged down by 65% self-infra mix) |
| **First-Pass Critic Pass Rate** | `%` of missions passing L2 Critic + tests on `attempt = 1` without human rescue | `>= 85%` (drop below `70%` triggers L3 trajectory mining) |
| **Trajectory Friction Index** | (`POLICY_DECISION_DENY` + dead-stream stalls + failed retries) per completed mission | `<= 0.5` / mission |
| **Self-Infra Overhead Ratio** | `(META + ARCH + Supervision turns) / Total turns` | Hard ceiling **`<= 20%`** (currently `~65%` of missions / `~28%` of sessions) |

---

## 4. Top-5 High-ROI Architecture & Autonomy Upgrades (Ranked by Impact / Effort)

| Rank | Upgrade (Including Explicit Deletions) | Impact / Effort | Expected Quantitative Gain |
| --- | --- | --- | --- |
| **1** | **Fix & Retire Commander Bloat:** Fix `restarts_completed` (`task/commander.py:349`) immediately, then **DELETE** `task/commander.py` (767L), `task/mission.py` (184L), `task/benchmark.py` (197L), `commander.json`, `commander_state.md`, `patrol_queue.json`, and `observer_handoff.md`; replace with `<100L` stateless exception wake in `dispatcher.py`. | **Very High / Low** | **-1,148 LOC**, eliminates imminent `48/48` lockout, removes 4 stale/redundant state+lock files and 100% of prose-handoff drift. |
| **2** | **Break Goodhart Loop (Event-Driven Critic + Batch Trajectory Auditor):** Disable 30m `gtask-meta-observer.timer`; replace `efficiency_alert -> P5 META-*` injection (`task/meta_audit.py:217,314`) with event-driven L2 Critic (`helium`, inspects real `git diff` + trajectory) + every-10-missions L3 Trajectory Miner + **hard 20% self-infra cap**. | **Very High / Low-Med** | Cuts **~28% supervision session overhead** and shifts fleet quota from `35%` -> **`>= 80%` real user/product missions**. |
| **3** | **Compact Telemetry & Windowed Counters:** Strip `mission_roi` and `harness_drift_files` from per-tick `patrol_log.jsonl` rows (`task/patrol.py:639-665,754-780`), replace 10 `.lock` files (+ orphan `missions.json.lock`) with 1 SQLite WAL `state.db` (or 1 `.control_plane.lock`), and add `24h` rolling `dead_stream_refreshes_24h` alongside lifetime counter (`app/bridge.py:204`). | **High / Low** | Cuts `patrol_log.jsonl` from `1.19 MB` (`5,953 B/line`) to **`<80 KB` (`<400 B/line`, -93% I/O)**; eliminates `pro=253` false-alarm illusions and lock-file races. |
| **4** | **Unify Timers + Quota-Gated Warm Pool + Idle Parity Reload:** Merge `gtask-dispatcher.timer` into `gtask-patrol.timer` (1 timer, 0ms race); gate `bg_warm.js:279` so warm tabs only spawn on routable sandboxes (`current_pct < 80%`); auto-reload lagging idle sandboxes (`active_leases == 0`) via `parity.py`. | **High / Medium** | Raises `warm_pool` hit rate from **`0%` -> `>80%`** (saving `3–12s`/spawn), eliminates idle warm-tab churn on `92%`-hot sandboxes, removes dual-timer lock contention. |
| **5** | **Per-Mission Git Worktree Parallelism (`repo_guard.py`):** Enable isolated worktrees + subsystem lock scopes (`extension/`, `task/`, `docs/`) by default for non-overlapping missions on `gemini-auto` (and read-only audit missions with `lock_scope: none`). | **High / Medium** | Breaks the `1.0` single-repo ceiling that caused **`6.08h` of serialization gaps** across 33 missions, unlocking **2–3x true parallel throughput** across `pro` + `pro01`. |
