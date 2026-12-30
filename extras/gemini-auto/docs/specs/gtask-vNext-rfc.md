# GTask vNext Architecture & Self-Evolution RFC

> **Status:** Historical Record / Superseded (originally Converged RFC, Audit-C Synthesis; references retired paths `task/commander.py` — replaced by `task/exception_wake.py` — and `skill/gtask/SKILL.md` — replaced by `skill/norn/`) | **Date:** 2026-12-26 (20:10 CST)  
> **Inputs Cross-Examined:** `docs/specs/audit-a-trajectory-dx.md` (Audit-A) & `docs/specs/audit-b-arch-efficiency.md` (Audit-B)  
> **Verification Method:** Direct read-only inspection of primary source code (`task/{commander,meta_audit,patrol,snapshot,mission,cli_ux,repo_guard,benchmark}.py`, `extension/bg_warm.js`, `app/bridge.py`, `skill/gtask/SKILL.md`) and live host state (`gtask snapshot --json`, `~/.local/share/gemini-auto/`, `systemctl --user list-timers`, `memory/playbooks.json`).  
> **Prerequisite Gate:** Enqueue vNext missions **only after** human merge of commit `1191a19` (`feat/gtask-control-plane` -> `main`) clears `commit_deferred`.

---

## 1. Critic Verdict Table (Audit-A & Audit-B Cross-Examination)

| Source & Claim | Verdict | Primary Code / Live-State Proof |
| :--- | :---: | :--- |
| **Audit-A #1:** `missions.json` is `~108 KiB` (`98%` `DONE` bloat), causing `40%` of `>=16 KiB` spills and `12.7%` `edit_file` failures; no atomic CLI mutator. | **VERIFIED** | Live `ls -la`: `missions.json` = `109,083 B` (`43/43` `DONE` in `gtask snapshot --json`). `task/mission.py:57` tells workers to edit `missions.json` directly; `task/mission.py:160-184` only supports `status\|pause\|resume\|tick` (no `done`/`add`/`ls`). |
| **Audit-A #2:** `commander.py` & `meta_audit.py` prompts hardcode legacy 6–8-file read lists; `snapshot.py` lacks `patrol` & `dispatcher` blocks; repo `SKILL.md` is stale (`72` lines). | **VERIFIED (+Bonus Bug)** | `task/commander.py:168` & `task/meta_audit.py:312` hardcode raw file lists. `task/snapshot.py:283-293` omits `patrol` and `dispatcher`. `skill/gtask/SKILL.md` is `72` lines and omits `snapshot`, `capabilities`, `commander`, `mission`, `--reuse`, `--prompt-file`. **Bonus bug found by Audit-C:** `task/snapshot.py:17,222` looks up `_META_SENTINEL_ROLE = "meta_sentinel"`, whereas `task/meta_audit.py:247` registers `"meta_audit"` (masked only when `tracked_id` matches). |
| **Audit-A #3:** Downgrade Commander to `helium` + inject trigger delta on `continuing` turns. | **REVISED** | Directionally right on `helium` quota savings, **but superseded by Audit-B #1**: keeping the 767L multi-turn Commander preserves dead-stream stall rotations, `commander_state.md` prose drift, and the `48/48` lockout bug. Replace with `<100L` stateless `helium` exception wake instead. |
| **Audit-A #4:** `cli_ux.py` lacks nested subcommand aliases (`mission ls/list`); raw 16-hex `ghistory` args trip `POLICY_DECISION_DENY`. | **VERIFIED** | `task/cli_ux.py:9-23,91-101` only checks top-level `GTASK_CMD_ALIASES`; nested subparser errors (`gtask mission ls`) fall through without targeted hints. Adding `gtask export <task_id>` resolves `(account, chat_id)` host-side cleanly. |
| **Audit-A #5:** `quota_state.json` `mission_roi` inflates concurrent-worker deltas (`DDZ-02` `56%`) and logs `0.0%` on saturation/cache-lag. | **VERIFIED** | Confirmed in live `gtask snapshot --json`: `W2-04`, `DDZ-03`, `W3-01` logged `0.0%` at `100% -> 100%`; `ARCH-07` (`0% -> 0%`) and `META-07` (`16% -> 16%`) logged `0.0%` cache-lag; `META-10` logged `end_5h_pct: null`. |
| **Audit-B #1a:** `commander.py:349` unconditionally increments `restarts_completed` on every `continued` wake, placing Commander 1 wake from auto-disabling at `48/48`. | **VERIFIED (NOW TRIGGERED)** | `task/commander.py:349,362-363,720` confirmed verbatim. Live `gtask snapshot --json` (`20:07:53 CST`) confirms **lockout already occurred**: `commander.enabled = false`, `restarts_completed = 48 / 48`. |
| **Audit-B #1b:** `app/bridge.py:165-173,216` persists unwindowed lifetime `total_dead_stream_refreshes` forever (`pro=253` is 92% historical). | **VERIFIED** | `app/bridge.py:165-173` reloads `total_dead_stream_refreshes` from `status.json` into `total_refreshes`, never resets/windows it, and re-injects it via `SET_MODE` (`app/bridge.py:216`). |
| **Audit-B #1c:** `extension/bg_warm.js:279-285` unconditionally spawns/recycles warm tabs regardless of quota saturation. | **VERIFIED** | `extension/bg_warm.js:264-285` gates only on `mode === 'guard' && auth === 'OK' && !captcha && hubId` and `activeLeases < MAX_WORKER_LEASES`; zero quota awareness. |
| **Audit-B #2a:** `task/meta_audit.py:217-221,314` has hardcoded `avg_concurrency < 1.5` firing on single-repo waves & drained queues, driving Goodhart `P5-P15` injection. | **REVISED** | **Partially stale on lines 217-221:** HEAD (`task/meta_audit.py:127-130,190-191,217-221`) *already* checks `(not quiescent)` and `eff_min_conc = min(1.5, distinct_repos)` (fixed in `META-07`/`META-09`). **Verified on line 314 & timer:** `meta_audit.py:314` *still* mandates injecting `P5-P15` `META-*`/`ARCH-*` cards on `efficiency_alert=True`, and `gtask-meta-observer.timer` *still* fires every 30m (`NEXT 20:26:59 CST`). |
| **Audit-B #2b:** `task/benchmark.py` (197L) has "zero production callers" and can be blindly deleted. | **REVISED** | `task/dispatcher.py:23,767-768`, `gtask:425,562`, and `tests/test_dispatcher.py:379-410` import and test `run_benchmark` via `gtask dispatch benchmark`. Move to `tests/benchmark_adr009.py` and remove production import + CLI hook cleanly. |
| **Audit-B #3a:** `patrol_log.jsonl` is `1.19 MB` for 200 lines (`~36 MB/hr` rewrite) because `patrol.py:639-665,754-780` dumps `mission_roi` & `repo_health` every 2m; dual timers race at 1ms; orphan `missions.json.lock` exists. | **VERIFIED** | Live `ls -la`: `patrol_log.jsonl` = `1,188,414 B`, `patrol_queue.json` = `759 B`, `observer_handoff.md` = `1,866 B`, `missions.json.lock` = `0 B` (0 code refs via `rg`, confirming ad-hoc worker origin). `systemctl --user list-timers`: `gtask-dispatcher.timer` and `gtask-patrol.timer` fire identically at `20:07:58` / `20:09:59 CST`. `task/patrol.py:639-665,754-780` confirmed verbatim. |
| **Audit-B #3b:** Migrate 18 state/lock files into SQLite WAL `state.db`. | **REJECTED (for vNext)** | Over-engineered migration churn across 21 modules & 14 test suites; breaks `devctl read_file` transparency. Archiving `DONE` missions + deleting dead/commander files + unifying timers + compacting `patrol_log.jsonl` captures >90% of the benefit at <15% of the cost. |
| **Audit-B #5:** Enable per-mission git worktree parallelism + subsystem `lock_scope` to eliminate `6.08h` single-repo serialization. | **VERIFIED (Low Effort)** | `task/mission.py:122,133-138` and `task/repo_guard.py` *already* implement `prepare_mission_worktree`; it only needs subsystem `lock_scope` support + default `use_worktrees: true` post-`1191a19` merge. |

---

## 2. Arbitration of Core Architectural Tensions

### Tension 1: Downgrade Commander to `helium` (Audit-A #3) vs. Delete `commander.py` + `<100L` Stateless Wake (Audit-B #1)
- **Decision:** **Adopt Audit-B #1 (Delete & Replace) with Audit-A #3's `helium` default.**
- **Rationale:** `task/commander.py` (767L) just proved its own failure mode by self-disabling at `48/48` in production. Keeping a multi-turn stateful Commander session—even on `helium`—retains per-turn re-hydration loops (`64` obs calls in `t_0cf925`), dead-stream stall rotations, and lossy `commander_state.md` prose drift. Post-`ADR-009`, deterministic scheduling lives in `dispatcher.py` (`0` tokens). Replacing `commander.py` + `commander.json` + `commander_state.md` with a **`<100L` stateless `wake_exception_handler()`** (default `helium`, single-shot prompt carrying the exact trigger payload + `gtask snapshot --json`, cooldown stored in `dispatcher_state.json`, `--model neon` only for explicit deadlock/RFC escalation) achieves **both** Audit-A's `~60%` control-plane quota cut **and** Audit-B's `-767 LOC` / `-4 files` subtraction.

### Tension 2: Archive `DONE` Missions + Atomic CLI (Audit-A #1) vs. SQLite WAL `state.db` (Audit-B #3)
- **Decision:** **Adopt Audit-A #1 + Audit-B's `patrol_log.jsonl` compaction & dead-file cleanup. Defer SQLite `state.db`.**
- **Rationale:** `missions.json` (`109 KiB`) is the #1 token hemorrhage (`40%` of spills) and #1 edit failure (`12.7%`). Auto-archiving `DONE` cards to append-only `missions_archive.jsonl` + adding `gtask mission done/add/ls` fixes both in `~120 LOC` while preserving zero-friction `devctl read_file` inspectability. Migrating 8 JSON stores to SQLite WAL touches every module and test for marginal concurrency gain once the dual-timer race is removed and `patrol_log.jsonl` shrinks `-93%` (`1.19 MB` -> `<80 KB`). *Revisit SQLite only if fleet scale exceeds 10+ concurrent sandboxes.*

### Tension 3: Self-Evolution Redesign (Minimal Anti-Goodhart L0/L1/L2/L3 Loop)
- **Decision:** **Converge Audit-B's 4-layer event/batch topology with Audit-A's primary-trajectory mining (`devd_audit.jsonl` + `gtask export <task_id>`) and code-enforced anti-Goodhart caps.**
- **Minimal Loop Architecture:**
  - **L0 — Deterministic Kernel (`0` LLM tokens, single `gtask-patrol.timer` every 2m):** Runs `dispatch once` inline, lease/worktree hygiene, `ADR-010` quota pacing, idle `parity` reload, compact `<400 B/row` `patrol_log.jsonl`, and `<100L` stateless `helium` exception wake **only** on hard P0/deadlock triggers (`auth_required_detected`, `bridge_ws_disconnected`, `repo_harness_tampered`, `reload_budget_exhausted`, `deadlock`).
  - **L1 — Orthogonal Workers (`neon` / `helium`, isolated git worktrees):** Execute user-prioritized missions across disjoint repos or subsystem `lock_scope` (`extension/`, `task/`, `docs/`, `none`). Complete via `devctl -- gtask mission done <ID> --notes "..."` (transitions code cards to `VERIFY_PENDING`; doc/audit cards with `critic_skip: true` go directly to `DONE`).
  - **L2 — Event-Driven Fresh-Context Critic (`helium`, read-only, ZERO wall-clock timer):** Fires **only** on (a) `VERIFY_PENDING` code completion, or (b) `attempt >= 2` failure. Runs `gtask snapshot --json`, inspects primary `git diff` + test output + worker trajectory tail (`gtask read <task_id>`), and issues a 3-way verdict: `PASS` (`gtask mission done <ID> --verified`), `REJECT` (1 targeted retry with root-cause note), or `PARK` (`PARKED_NEEDS_DECISION`).
  - **L3 — Batch Trajectory Miner (`helium`, BATCH-DRIVEN ONLY):** **Disable `gtask-meta-observer.timer` (30m wall-clock)** and **delete `meta_audit.py:314`'s `efficiency_alert -> P5-P15` injection mandate**. Runs **only** every `N = 10` completed **user/product** missions, or if `First-Pass Critic Pass Rate < 70%`, or on manual `gtask meta-audit --force`. Mines `~/.local/share/devd/audit.jsonl` (`record_kind != "client_timing"`) + policy-safe `gtask export <task_id>` + `git log` + normalized `quota_state.json`.
  - **Code-Enforced Anti-Goodhart Invariants (in `gtask mission add`):**
    1. **Hard 20% Self-Infra Cap:** Reject (or mark `PARKED_NEEDS_DECISION`) any `META-*`/`ARCH-*` card if active+pending self-infra share would exceed `20%` of the non-`DONE` queue (exempt only for `severity == "P0"` outages).
    2. **Priority Floor (`P >= 20`):** Non-P0 `META-*`/`ARCH-*` cards cannot take `priority < 20`, guaranteeing they never preempt user missions (`P1–P19`).
    3. **No Self-Enqueued Rewrites:** L3 writes RFC proposals to `docs/specs/` and requires human approval before activating architectural rewrite cards.

---

## 3. Final Architecture & Subtraction Blueprint

| Component / Path | Action | Target State & Invariant Preserved |
| :--- | :---: | :--- |
| `task/commander.py` (767L) | **DELETE** | Replaced by `<100L` stateless `wake_exception_handler()` (`helium` default, cooldown in `dispatcher_state.json`). Eliminates `48/48` lockout & multi-turn stall rotations. |
| `commander.json`, `commander_state.md`, `.commander.lock`, `.commander_state.lock` | **DELETE** | Removes 4 runtime files and 100% of lossy Markdown prose-handoff drift (`PB-10`). |
| `patrol_queue.json`, `observer_handoff.md`, `missions.json.lock` | **DELETE** | Removes dead pre-`ADR-008`/`009` artifacts and stray ad-hoc lock file. |
| `gtask-dispatcher.timer` + `gtask-meta-observer.timer` | **DELETE / DISABLE** | Consolidate `dispatch once` inline inside `gtask-patrol.timer` (eliminates 1ms dual-timer lock race) and disable 30m idle Meta-Observer polling. |
| `task/benchmark.py` (197L) | **MOVE -> `tests/`** | Move to `tests/benchmark_adr009.py`; remove production import from `dispatcher.py:23,767` and `gtask:425,562`. |
| `task/mission.py` (184L) | **KEEP & UPGRADE** | Keep as focused Mission Store + Atomic CLI mutator module (`done`/`add`/`ls` + `missions_archive.jsonl` compaction); do *not* bloat `dispatcher.py` (already 787L/800L cap). |
| `task/snapshot.py` (409L) | **KEEP & ENRICH** | Add compact `patrol` (`health_anomalies`, `efficiency`, `quota_alerts`) & `dispatcher` blocks; fix `_META_SENTINEL_ROLE = "meta_audit"` bug (`line 17`). |
| `task/patrol.py` (781L) | **KEEP & COMPACT** | Strip per-tick `mission_roi` and `repo_health.harness_drift_files` from `patrol_log.jsonl` rows (`<400 B/row`, `-93%` disk I/O); invoke `dispatch once` inline. |
| `task/meta_audit.py` (442L) | **REFACTOR** | Convert from 30m polling Sentinel into event-driven L2 Critic + batch-10 L3 Trajectory Miner (`devd_audit.jsonl` + `gtask export`). |
| `app/bridge.py`, `extension/bg_warm.js`, `task/repo_guard.py`, `task/quota.py`, `task/cli_ux.py`, `skill/gtask/SKILL.md` | **KEEP & HARDEN** | 24h windowed refresh counter; quota-gated warm pool (`current_pct < 80%`); default worktrees + `lock_scope`; concurrent-normalized ROI; nested CLI aliases; synced `SKILL.md`. |

**Net Subtraction:** `-1,000+` production LOC, `-7` runtime state/lock files, `-2` systemd timers, `-95%` `missions.json` size (`109 KiB -> <5 KiB`), `-93%` `patrol_log.jsonl` I/O (`1.19 MB -> <80 KB`).

---

## 4. Ordered Phased Implementation Plan (Enqueue After Human Merge of `1191a19`)

### Mission `VNEXT-01` — Lean `missions.json` Archiving, Atomic Mission CLI & Policy-Safe Export
- **Priority:** `P10` | **Model:** `helium` | **Depends On:** *(human merge of `1191a19`)* | **Lock Scope:** `task/mission+cli_ux`
- **Scope:**
  1. Auto-archive `DONE` missions out of `missions.json` into append-only `~/.local/share/gemini-auto/missions_archive.jsonl` (keeping `done_ids[]` stub in `missions.json` for dependency resolution).
  2. Add atomic CLI subcommands (`_FileLock(.missions.lock)`): `gtask mission ls|list`, `gtask mission done <ID> --notes "..." [--verified]`, and `gtask mission add --id ... --priority ... --repo ... --model ... --lock-scope ... --title ... --objective-file ...` (including hard 20% self-infra cap & `P >= 20` floor for non-P0 `META`/`ARCH`).
  3. Update `task/mission.py:_build_worker_prompt` (`line 57`) to use `devctl -- gtask mission done <ID> --notes "..."` and add single-pass batched-edit guidance.
  4. Add nested subcommand aliases (`NESTED_CMD_ALIASES`) in `task/cli_ux.py` and policy-safe `gtask export <task_id> [--include-thoughts]` wrapping `ghistory` host-side.
- **Verifiable Acceptance Tests:**
  - `devctl -C ~/projects/sandbox-devd/extras/gemini-auto -w -- python3 -m unittest tests.test_gtask_cli tests.test_dispatcher` passes `0` failures.
  - Compaction test verifies `43` `DONE` missions shrink `missions.json` from `>100 KiB` to `<5 KiB` while `depends_on` resolution still recognizes archived `done_ids`.
  - `gtask mission ls --json` exits `0`; `gtask mission add` rejects a `P10` `META-99` card when self-infra share `> 20%`.
  - `gtask export <task_id>` resolves `(account, chat_id)` host-side with `0` raw 16-hex CLI args.

### Mission `VNEXT-02` — Delete `commander.py` & Replace With `<100L` Stateless Exception Wake + Enrich `snapshot.py`
- **Priority:** `P12` | **Model:** `neon` | **Depends On:** `VNEXT-01` | **Lock Scope:** `task/commander+snapshot+skill`
- **Scope:**
  1. Delete `task/commander.py` (767L) and replace with `<100L` stateless `wake_exception_handler()` (default `model="helium"`, `--model neon` only on `deadlock`/`rfc`, cooldown persisted in `dispatcher_state.json`, prompt uses `devctl -- gtask snapshot --json`). Remove `commander` references from `gtask`, `patrol.py`, `dispatcher.py`, and `snapshot.py`.
  2. Clean up obsolete runtime artifacts (`commander.json`, `commander_state.md`, `.commander.lock`, `.commander_state.lock`, `patrol_queue.json`, `observer_handoff.md`, `missions.json.lock`).
  3. Extend `task/snapshot.py:cmd_snapshot()` with compact `patrol` (`health_anomalies`, `efficiency`, `quota_alerts`) and `dispatcher` (`total_cycles`, `updated_at`) blocks; fix `_META_SENTINEL_ROLE = "meta_audit"` (`task/snapshot.py:17`).
  4. Sync `skill/gtask/SKILL.md` with current CLI (`snapshot`, `capabilities`, `mission done/add/ls`, `export`, `--reuse`, `--prompt-file`, `--partial`, `devctl --` no-glob rule).
- **Verifiable Acceptance Tests:**
  - `task/commander.py` deleted; replacement module `<100` LOC; `rg "commander_state\.md" task gtask` returns `0` hits.
  - `devctl -C ~/projects/sandbox-devd/extras/gemini-auto -w -- python3 -m unittest tests.test_dx01_observability tests.test_gtask_quota_patrol tests.test_gtask_cli` passes `0` failures.
  - `devctl -- gtask snapshot --json` includes `patrol` and `dispatcher` keys and stays `<12 KiB`.

### Mission `VNEXT-03` — Compact Telemetry, 24h Windowed Refresh Counter & Single Unified Timer
- **Priority:** `P14` | **Model:** `helium` | **Depends On:** `VNEXT-02` | **Lock Scope:** `task/patrol+bridge+timers`
- **Scope:**
  1. In `task/patrol.py:639-665,754-780`, strip `mission_roi` and `repo_health.harness_drift_files` from `patrol_log.jsonl` rows (keep them in `patrol_status.json` only) so each ring row is `<400 B` (`patrol_log.jsonl` `<80 KB` for 200 rows).
  2. In `app/bridge.py:165-216`, keep `total_dead_stream_refreshes` for backward compatibility and add a `24h` rolling `dead_stream_refreshes_24h` counter computed from recent `events.jsonl` timestamps.
  3. Move `task/benchmark.py` -> `tests/benchmark_adr009.py` and remove the production import from `task/dispatcher.py` + `gtask`.
  4. Consolidate `gtask-dispatcher.timer` into `gtask-patrol.timer` (calling `dispatch once` inline inside `patrol --supervise`) and disable `gtask-meta-observer.timer`.
- **Verifiable Acceptance Tests:**
  - `devctl -C ~/projects/sandbox-devd/extras/gemini-auto -w -- python3 -m unittest tests.test_bridge_rpc tests.test_gtask_quota_patrol tests.test_dispatcher` passes `0` failures.
  - Unit test confirms compacted `patrol_log.jsonl` row `<500 B` and `dead_stream_refreshes_24h` excludes events `>24h` old.
  - `systemctl --user list-timers` shows only `gtask-patrol.timer` active for `gtask` (0 dual-timer overlap).

### Mission `VNEXT-04` — Anti-Goodhart L2 Event-Driven Critic, Batch L3 Trajectory Miner & Normalized Quota ROI
- **Priority:** `P16` | **Model:** `neon` | **Depends On:** `VNEXT-01`, `VNEXT-02` | **Lock Scope:** `task/meta_audit+quota`
- **Scope:**
  1. Refactor `task/meta_audit.py`: delete the `efficiency_alert -> P5-P15 META/ARCH` injection mandate (`line 314`); split into:
     - **L2 Critic (`trigger_critic`):** event-driven on `VERIFY_PENDING` or `attempt >= 2` failure (`helium`, read-only, inspects `git diff` + test output + `gtask read`, outputs `PASS|REJECT|PARK`; bypassed when `critic_skip: true`).
     - **L3 Trajectory Miner (`run_trajectory_audit`):** batch-driven every `N=10` completed user missions or `first_pass_rate < 70%`; reads `devd_audit.jsonl` (excluding `record_kind == "client_timing"`) + `gtask export <task_id>` + `gtask snapshot --json`.
  2. In `task/quota.py:record_mission_roi()`, compute overlap-normalized `attributed_delta_5h_pct` and tag `saturated_100pct` / `cache_stale` flags so concurrent missions and `100% -> 100%` windows no longer distort ROI.
- **Verifiable Acceptance Tests:**
  - `devctl -C ~/projects/sandbox-devd/extras/gemini-auto -w -- python3 -m unittest tests.test_meta_audit tests.test_gtask_quota_patrol` passes `0` failures.
  - Unit test proves L2 Critic triggers on `VERIFY_PENDING` / `attempt >= 2` and skips when `critic_skip: true`; L3 never fires on idle/wall-clock ticks.
  - Unit test proves 2 overlapping missions on `pro` split `delta_5h_pct` proportionally (`sum(attributed_delta_5h_pct)` matches account delta within `+-5%`).

### Mission `VNEXT-05` — Quota-Gated Warm Pool & Default Worktree Parallelism (`lock_scope`)
- **Priority:** `P18` | **Model:** `helium` | **Depends On:** *(human merge of `1191a19`)* | **Lock Scope:** `extension/bg_warm+repo_guard`
- **Scope:**
  1. In `extension/bg_warm.js:259-306` + `app/bridge.py`, gate warm-tab spawning/recycling on routable quota (`current_pct < 80%` or `usage == null`), preventing idle warm-tab churn on `92–100%`-hot sandboxes.
  2. In `task/dag_kernel.py` + `task/repo_guard.py`, support per-mission subsystem `lock_scope` (`extension/`, `task/`, `docs/`, `none`) alongside `use_worktrees: true` default for git repos with clean `HEAD`, unlocking `2–3x` parallel throughput across `pro` + `pro01`.
- **Verifiable Acceptance Tests:**
  - `devctl -C ~/projects/sandbox-devd/extras/gemini-auto -w -- python3 -m unittest tests.test_dag_kernel tests.test_m06b_guards_purge` and JS warm harness (`node tests/warm_harness.js`) pass `0` failures.
  - Warm harness test confirms `canSpawn == false` when `current_pct >= 80%` and `canSpawn == true` when `< 80%`.
  - DAG kernel test confirms two `gemini-auto` missions with disjoint `lock_scope` (`extension/` vs `task/`) and `worktree: true` dispatch concurrently.

---

## 5. Updated North-Star KPIs & Playbook Candidates

### 5.1 Human-Aligned North-Star KPIs (Replacing `avg_concurrency` / `idle_ratio`)

| KPI | Definition | Target / Trigger |
| :--- | :--- | :--- |
| **User-Value Quota Yield** | Verified external-repo / DX missions completed per `100%` attributed 5h quota | `>= 6.0` / 100% 5h |
| **First-Pass Critic Pass Rate** | `%` of non-trivial missions passing L2 Critic + tests on `attempt = 1` without human rescue | `>= 85%` (`< 70%` triggers L3 batch audit) |
| **Trajectory Friction Index** | (`POLICY_DECISION_DENY` + `exit_code=2` CLI errors + dead-stream stalls + failed `edit_file`) / mission | `<= 0.5` / mission |
| **Self-Infra Overhead Ratio** | `(META + ARCH + Exception Wake + L2/L3 turns) / Total turns` | **Hard cap `<= 20%`** |
| **State & Telemetry Hygiene** | `missions.json` size (`<5 KiB`), `patrol_log.jsonl` row size (`<400 B`), `gtask snapshot` adoption (`100%` on control sessions) | Checked in L3 batch audit |

### 5.2 Playbook Status & Net-New Candidates (`~/.local/share/gemini-auto/memory/playbooks.json`)

> **Audit-C Verification:** `PB-12` (Trajectory-Grounded Self-Evolution), `PB-13` (Post-Reload Orphan Re-Attach), `PB-14` (Single-Shot `gtask snapshot` & Lean `missions.json`), `PB-15` (`devctl --` No-Glob & Policy-Safe IDs), and `PB-16` (Hard 20% Self-Infra Cap & Event-Driven Critic) are **already seeded** in `playbooks.json`. Do not duplicate them. Add only these **2 net-new playbooks** after `VNEXT-01`–`VNEXT-05` land:

- **`PB-17` — Batched Multi-Hunk Edits & Single-Pass Pre-Flight Verification (`*`):**
  - *Rule:* Avoid single-line `edit_file -> fail -> edit_file` churn (which caused 10–15 edits/file and 20–26% 5h quota burn in deep workers). Read target functions once, batch cohesive multi-hunk edits per file, and run one combined test+lint verification pass (`devctl -w -- ...`).
- **`PB-18` — Subsystem `lock_scope` & Isolated Worktree Parallelism (`~/projects/sandbox-devd/extras/gemini-auto`):**
  - *Rule:* Never serialize disjoint subsystems (`extension/`, `task/`, `docs/`, or read-only audits `lock_scope: none`) behind a single shared-checkout repo mutex. Assign explicit `lock_scope` + `worktree: true` on non-overlapping cards once `HEAD` is clean (`commit_deferred == false`).
