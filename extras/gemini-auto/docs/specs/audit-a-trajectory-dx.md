# GTask Micro-Trajectory & DX Audit Report (Audit-A)

> **Status**: Historical Record / Superseded (point-in-time audit; references retired paths `task/commander.py` — replaced by `task/exception_wake.py` — and `skill/gtask/SKILL.md` — replaced by `skill/norn/`).
> **Date**: 2026-12-26 (19:36–19:45 CST) | **Auditor**: GTask Micro-Trajectory & DX Auditor (Read-Only on Code)
> **Host**: `ffmx_debian@debian` (`devctl` / `devd` `0.5.0+eb4e647`)
> **Scope**: Runtime state (`~/.local/share/gemini-auto/{tasks,missions,quota_state,commander,meta_audit_state,patrol_status,dispatcher_state}.json`, `memory/playbooks.json`, `commander_state.md`), `devd` RPC audit log (`~/.local/share/devd/audit.jsonl`, `5,728` deduplicated server RPCs on Dec 26 across `83` matched `gtask` sessions), CLI/Skill ergonomics (`skill/gtask/SKILL.md`, `task/{cli_ux,snapshot,commander,meta_audit,mission,memory}.py`), and `8` representative completed session micro-trajectories.

---

## Executive Summary

Across `2026-12-26`, the `gtask` autonomous control plane drove **`42/43` missions to `DONE`** across `87` sessions (`~133` estimated LLM turns, **`3.17` turns/DONE**) and **`5,728` deduplicated `devctl` server RPCs** (overall non-zero exit rate: `3.07%`, `176/5,728`). While ADR-009 successfully drove deterministic DAG scheduling to `0` scheduling tokens, **post-launch tool-call ergonomics and state-file bloat remain the single largest source of wasted tokens, latency, and 5h Chrome quota**:

1. **`missions.json` is a `108 KiB` (`1,142`-line) truncation and edit-failure bomb**: `98.1%` (`96.4 KiB`) of the file is `42` already-`DONE` missions kept inline. Reading it accounted for **`40.0%` (`88/220`) of all `>=16 KiB` output spills** on Dec 26 (`155` reads ingesting **`2,758.2 KiB` / `~700K` tokens**), and patching it via `devctl edit_file` failed **`12.7%` of the time (`10/79`)** — the #1 failing edit target on the host.
2. **Severe `gtask snapshot` adoption gap (Tool-Density Tax)**: Meta-Triage Sentinels used `gtask snapshot` **`0` times across `12` sessions**, spending **`77.0%` (`177/230`)** of all tool calls on legacy 6–8-file manual state reads. Field Commanders spent **`52.4%` (`335/639`)** of calls on legacy reads (`10` snapshot calls across `11` sessions). Root cause: `task/commander.py:168` and `task/meta_audit.py:312` still hardcode the legacy multi-file read list in their prompts, and repo `skill/gtask/SKILL.md` omits `snapshot`, `capabilities`, `commander`, `--reuse`, `--prompt-file`, and `--partial`.
3. **Commander `neon` burn & per-turn re-hydration**: `commander.json` hardcodes `model: "neon"` (`46` `neon` turns across `11` sessions = `34.6%` of all Dec 26 turns) and hit `restarts_completed=47/48` and `stall_rotations_1h=2/2`. Multi-turn Commanders (`t_0cf925`, `t_965125`) re-read `missions.json`, `patrol_status.json`, and `commander_state.md` `6–10x` per session.
4. **Methodology & Live `POLICY_DECISION_DENY` Note**: Two attempts to invoke `ghistory export --ids <16-hex>` (both via full path with `-w` and via `devctl -C ... -- ./ghistory -a pro01 export --ids 1f5f557db3150f2a --include-thoughts-md --json`) were blocked by the outer sandbox `POLICY_DECISION_DENY` filter on raw 16-hex IDs / script export args. Per `devctl` deny-recovery rules, we circuit-broke after 2 distinct pivots and reconstructed exact per-call, per-second micro-trajectories by joining `devd_audit.jsonl` (`sid == chat_id`, filtering out `record_kind == "client_timing"` to avoid 2x overcounting) with `tasks.json`, `missions.json`, `quota_state.json`, and verified session reports in `docs/{gtask-bootstrap-report,meta-system-audit}.md`.

---

## 1. Tool-Call Friction & Ergonomics

### 1.1 Global Dec 26 `devctl` / `gtask` Friction Baseline (`5,728` Server RPCs)

| Metric | Count / Value | Rate / Share | Primary Driver |
| :--- | ---: | ---: | :--- |
| Total deduplicated server RPCs (`2026-12-26`) | `5,728` | `100%` | `run-argv` (`2,069`), `read_file` (`1,940`), `edit_file` (`803`), `job-start`/`job-logs` (`312` each), `write_file` (`249`) |
| Non-zero exit codes | `176` | `3.07%` | `edit_file missions.json` (`10x`), `python3 -c` (`6x`), `uv run ty/ruff/complexipy` (`10x+`) |
| CLI usage / wrong-flag errors (`exit_code=2`) | `23` | `0.40%` | `gtask mission ls/list` (`5x`), `devctl --` unexpanded globs (`ls tests/test_*.py`, `ls logs/mob-*/...`, `5x+`), `gtask list` (`1x`), `gauto --sandbox pro tabs` (`1x`) |
| `>= 16 KiB` truncated/spilled outputs | `220` | `3.84%` | `read_file` (`203/220`); **`missions.json` alone = `88/220` (`40.0%`)** |
| Redundant/paginated `read_file` (`>=2nd` read of same file in 1 session) | `618` | `31.9%` of reads | `missions.json` (`88x`), `patrol_status.json` (`62x`), `test_gtask_quota_patrol.py` (`30x`), `commander_state.md` (`26x`) |
| `gtask` CLI invocations / errors | `678` / `12` | `1.77%` error | `read` (`138`), `ls` (`114`), `dispatch` (`109`), `commander` (`59`), `quota` (`56`), `rm` (`40`), `accounts` (`34`), `mission` (`24`), `new` (`23`), **`snapshot` (`19`)** |

### 1.2 Tool-Density Tax: Legacy Multi-Hop State Discovery vs. `gtask snapshot`

| Role (`tasks.json`) | Dec 26 Sessions | Total Server RPCs | Avg RPCs / Session | Legacy State-Obs Calls | Share of All Calls | `gtask snapshot` Calls |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `meta_audit` (Meta-Triage Sentinel) | `12` | `230` | `19.2` | `177` (`14.8`/sess) | **`77.0%`** | **`0`** |
| `commander` (Field Commander) | `11` | `639` | `58.1` | `335` (`30.5`/sess) | **`52.4%`** | `10` |
| `worker` (Mission Workers) | `23` | `1,742` | `75.7` | `126` (`5.5`/sess) | `7.2%` | `5` |

**Concrete Evidence & Root Cause**:
- **Meta-Triage Sentinel (`task/meta_audit.py:312`)**: The prompt explicitly instructs: *"Check `dispatcher_state.json`, `patrol_status.json`, `missions.json`, `quota_state.json`, `memory/{playbooks.json,episodes.jsonl}`, `devctl -- gtask ls`, and `accounts/{pro,pro01}/state/{status.json,diagnostics.jsonl}`"*. Every 30-minute Sentinel run therefore executes **8–14 sequential/batched reads** (`t_bd51c0` executed `13` legacy obs calls; `t_9fdae5` executed `14`) and **never once called `gtask snapshot`**.
- **Field Commander (`task/commander.py:168`)**: The prompt hardcodes *"read `commander_state.md`, `missions.json`, `patrol_status.json`, `quota_state.json`, plus `devctl -- gtask ls` and `devctl -- gtask dispatch status`"* — a 6-call tax paid on **every single turn** (`t_0cf925` paid `64` legacy obs calls across `8` turns; `t_965125` paid `49` across `6` turns).
- **Skill Documentation Drift (`skill/gtask/SKILL.md`)**: The repo's `skill/gtask/SKILL.md` (`72` lines) still documents the pre-DX-01 surface: it omits `gtask snapshot`, `gtask capabilities`, `gtask commander`, `gtask mission`, `--reuse`, `--prompt-file`, `--stdin`, `--fallback`, `gtask wait --partial`, and `devctl -- gtask` atomicity rules. Even `task/snapshot.py` itself lacks two fields Sentinels need (`patrol_status.health_anomalies` / `efficiency` and `dispatcher_state`), forcing fallback reads even if `snapshot` were called.

### 1.3 `missions.json` 16 KiB Truncation & Edit-Failure Tax

- **Bloat Composition**: Of `108.3 KiB` (`1,142` lines) in `~/.local/share/gemini-auto/missions.json`, **`42` `DONE` missions consume `96.4 KiB` (`98.1%`)**, while the `1` active `IN_PROGRESS` mission (`META-10`) consumes **`1.8 KiB` (`1.9%`)**.
- **Spill Amplification**: `missions.json` was read `155` times on Dec 26 (`2,758.2 KiB` total stdout, avg `17.8 KiB`/read), triggering **`88` of `220` (`40.0%`)** of all `>=16 KiB` outputs. Notice only `2` explicit `devd-spill` readbacks occurred across the entire day — instead, agents paid `88` extra paginated `read_file` calls with `--start-line`/`--end-line` to hunt for their card or the tail of the JSON array.
- **Edit Collisions**: Raw `devctl edit_file` on `missions.json` failed **`10/79` times (`12.7%`)** (e.g., concurrent `dispatcher`/`patrol` writes updating `last_outcome`, `quota_start`, or `memory_outcome_recorded` invalidate an agent's search block). There is no atomic CLI mutator (`gtask mission done/add/update`), forcing every worker and Sentinel to read and text-patch a 108 KiB JSON file.

### 1.4 CLI Misuse (`exit_code=2`), `run-argv` Globbing, and `POLICY_DECISION_DENY`

1. **Nested Subcommand Blind Spot (`task/cli_ux.py`)**: `5` of `12` `gtask` CLI errors on Dec 26 were agents guessing `gtask mission ls` / `gtask mission list` (`--json`) (e.g., `t_9fdae5` Meta-Triage Run #14). `task/cli_ux.py:9-23` defines `GTASK_CMD_ALIASES` only for top-level commands (`list`, `status`, `ps`), leaving nested subcommand choices (`mission`, `commander`, `dispatch`, `quota`) without aliases or targeted hints.
2. **Flag-Before-Subcommand Misuse**: `gauto --sandbox pro tabs` (`exit_code=2`) and `gtask list` (`exit_code=2`) both occurred live; `cli_ux.py:130-135` handles flag-before-subcommand hints well, but `gtask` does not accept `ls`/`list` under `mission`.
3. **`devctl --` `run-argv` Shell-Globbing Trap**: Because `devctl --` executes `execve` directly without a shell, agents routinely hit `exit_code=2` on unexpanded globs and unquoted regex pipes: `ls tests/test_*.py` (`2x`, incl. `t_39e488`), `ls -la logs/mob-*/snapshots/` (`t_a0ef88`), `wc -l task/*.py` (`2x`), and unquoted `rg -n supervise|is_commander_enabled|ensure_commander_alive tests` (`t_aeb435`).
4. **Outer Sandbox `POLICY_DECISION_DENY`**: Passing raw 16-char hex chat IDs to `./ghistory -a pro01 export --ids 1f5f557db3150f2a ...` tripped `POLICY_DECISION_DENY` twice in this session (`run_command`), alongside historical `PB-01` triggers (`&&`-chained `devctl`, `./ops/verify-harness.sh`, `unittest discover -p`, `/tmp/` scripts).

---

## 2. Thinking Trajectory Waste (8 Representative Completed Sessions)

### 2.1 Micro-Trajectory Matrix (`devd_audit.jsonl` Joined with `tasks.json` & `quota_state.json`)

| Session (`task_id` / `chat_id`) | Role / Model / Acct | Mission / Scope | RPCs | Span | Stdout | `rd`/`ed`/`wr`/`run`/`job` | Errs | `>=16K` Spills | Legacy Obs / `snap` | 5h Delta |
| :--- | :--- | :--- | ---: | ---: | ---: | :---: | ---: | ---: | :---: | ---: |
| `t_a0ef88` / `1f5f557db3150f2a` | `worker` / `neon` / `pro01` | `DDZ-04` (Vision Flywheel) | `185` | `41.0m` | `435.1 KiB` | `31/56/11/42/22` | `10` | `4` | `7` / `0` | `26.0%` |
| `t_39e488` / `473b5e09578f9eaf` | `worker` / `neon` / `pro` | `ARCH-08` (Event-Only Wake) | `74` | `12.2m` | `307.2 KiB` | `26/22/1/13/6` | `1` | `4` | `5` / `0` | `8.0%` |
| `t_aeb435` / `814ebdb845529b62` | `worker` / `helium` / `pro01` | `META-08` (Dispatcher Liveness) | `56` | `6.9m` | `192.8 KiB` | `23/9/3/17/2` | `1` | `0` | `3` / `0` | `14.0%` |
| `t_564073` / `5ed8c494cde882e0` | `worker` / `helium`* / `pro` | `DX-02` (`devctl` UX, downshifted) | `88` | `10.6m` | `183.2 KiB` | `28/23/7/19/5` | `2` | `1` | `4` / `0` | `20.0%` |
| `t_0cf925` / `9c4cfcfa275348e2` | `commander` / `neon` / `pro01` | Field Commander (`8` turns) | `94` | `36.4m` | `262.4 KiB` | `30/0/8/56/0` | `0` | `5` | **`64`** / `1` | *(shared)* |
| `t_965125` / `269862a1ac1f68b7` | `commander` / `neon` / `pro01` | Field Commander (`6` turns) | `64` | `14.1m` | `225.8 KiB` | `21/0/6/37/0` | `0` | `1` | **`49`** / `0` | *(shared)* |
| `t_bd51c0` / `8bcd1c40298f8ac3` | `meta_audit` / `helium` / `pro01` | Sentinel Run #13 (`dispatcher_stale`) | `27` | `2.4m` | `98.6 KiB` | `13/0/1/13/0` | `3` | `2` | **`13`** / `0` | *(shared)* |
| `t_9fdae5` / `2fd1f67cad7d0a31` | `meta_audit` / `helium` / `pro` | Sentinel Run #14 | `20` | `1.6m` | `101.6 KiB` | `8/0/1/11/0` | `1` | `0` | **`14`** / `0` | *(shared)* |

*\*`DX-02` requested `neon` in `missions.json` but was auto-downshifted to `helium` on `pro`.*

### 2.2 Four Structural Trajectory Waste Patterns

1. **Per-Turn State Re-Hydration Loops in Multi-Turn Commanders (`t_0cf925`, `t_965125`)**:
   - In `t_0cf925` (`8` turns, `94` RPCs) and `t_965125` (`6` turns, `64` RPCs), **every wake turn repeats the exact same 5–6 read sequence**: `commander_state.md` (`8x` / `6x`), `missions.json` (`10x` / `7x`, hitting `24.6 KiB` truncation every turn), `patrol_status.json` (`9x` / `7x`), `quota_state.json`, and `gtask ls`, followed by `gtask commander sync-state` at turn end (`304s–324s` gaps between turns). `68%–77%` of all Commander RPCs are pure state re-reading and prose bookkeeping rather than exception resolution.
   - Worse, `commander.json` hit **`restarts_completed = 47 / 48`** and **`stall_rotations_1h = 2 / 2`** due to repeated `REMOTE_THINKING` dead-stream stalls (`t_427ee9` stalled `812s`, `t_ab972a` stalled `381s`), burning fresh-context cold-start tokens on every rotation.
2. **Reactive Edit-Lint-Fix Churn in Deep Workers (`t_a0ef88`, `t_39e488`, `t_564073`)**:
   - `t_a0ef88` (`DDZ-04`, `185` RPCs, `41.0m`) made `56` `edit_file` calls (`eval_gate.py` **`15x`**, `trainer.py` **`13x`**, `cli.py` **`8x`**, `dataset_builder.py` **`8x`**) and hit `10` command errors (`ruff`, `complexipy`, `ty`, missing glob, `torch` probe), with `17` thinking gaps `>=30s` (up to `259.2s`).
   - `t_39e488` (`ARCH-08`) edited `commander.py` `10x` and re-read `test_gtask_quota_patrol.py` `4x`; `t_564073` (`DX-02`) edited `read.go` `7x`. Writing smaller, cohesive helper functions upfront and running a single combined pre-flight check instead of piecemeal edit->fail loops would cut edit/test cycles by `30–40%`.
3. **Stale-Prose Verification & Pagination Re-Reads (`618 / 1,940 = 31.9%` of all reads)**:
   - Nearly one-third of all `read_file` calls on Dec 26 were `2nd+` reads of a file already opened in the same session, driven primarily by `missions.json` (`88` extra reads), `patrol_status.json` (`62`), `test_gtask_quota_patrol.py` (`30`), and `commander_state.md` (`26`).
   - Earlier Meta-Audit Runs #4 and #5 documented `commander_state.md` dropping `4–5` backlog cards in consecutive runs, forcing downstream Sentinels and Commanders to re-verify `missions.json` anyway.
4. **Duplicate Concurrent Worker Execution (`DDZ-03`)**:
   - Before `W3-02` fixed `gtask dispatch status` mutating state (`dry_run=False`), `DDZ-03` was dispatched **twice simultaneously** on `pro` at `100%` 5h quota (`t_9b0373` + `t_54864f`), burning `230+` combined server RPCs on duplicate work.

---

## 3. Token & Quota ROI Analysis

### 3.1 Turns per Mission & Control-Plane Overhead (`2026-12-26`)

| Role | Dec 26 Tasks | Est. LLM Turns | Share of Turns | Notes |
| :--- | ---: | ---: | ---: | :--- |
| `commander` (`neon`) | `11` | `46` | **`34.6%`** | Hardcoded `model: "neon"` in `commander.json`; multi-turn (`6–8` turns) + stall rotations (`47/48`) |
| `worker` (`helium`: 16, `neon`: 7) | `23` | `24` | `18.0%` | Post-M01e role-tagged workers (~`1.04` turns/worker) |
| `meta_audit` (`helium`) | `12` | `12` | `9.0%` | `1` turn/run; `2` runs (#12/#13) wasted on drained/stale-dispatcher recovery |
| Untagged (pre-M01e workers + Macro Observers + probes) | `41` | `51` | `38.3%` | Includes legacy Macro Observer turns (`t_a098a3`, `t_c66413`) and `M08` probes |
| **Total (`42` `DONE` missions)** | **`87`** | **`133`** | **`100%`** | **`3.17` total turns / `DONE` mission** (post-ADR-009 worker-only = `~1.04` turns/mission) |

### 3.2 5h Chrome Quota % per Mission (`quota_state.json` `mission_roi`, `n = 21`)

| Model Tier | Recorded Missions (`n`) | Sum `delta_5h_pct` | Mean `delta_5h_pct` | Non-Zero Mean (`n`) | Weekly Delta Sum |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `neon` | `7` | `120.0%` | **`17.14%`** | **`20.00%`** (`n=6`) | `+7.0%` |
| `helium` | `14` | `85.0%` | **`6.07%`** | **`9.44%`** (`n=9`) | `+4.0%` |

**Critical Measurement Distortions Discovered in `quota_state.json`**:
1. **Concurrent-Mission Attribution Inflation**: `mission_roi` computes raw `end_5h_pct - start_5h_pct` on the account without dividing by concurrent workers. `DDZ-02` (`pro`/`neon`, `70.6m`) logged **`56.0%`** (`37% -> 93%`), double-counting the quota burned concurrently by `M02` (`15%`), `M01d` (`4%`), `ARCH-03` (`11%`), `M06` (`8%`), and `DX-02` (`20%`) on `pro` during the same 70-minute window!
2. **Saturation & Cache-Lag `0.0%` Floor**: `6` of `21` records (`28.6%`) logged `delta_5h_pct = 0.0%` — either because `pro` was pegged at `100% -> 100%` (`W2-04`, `DDZ-03`, `W3-01`) or because Chrome `/usage` cache refresh lag (`5m`) hadn't sampled post-completion (`ARCH-07` `0% -> 0%`, `META-07` `16% -> 16%`, `W3-02` `10% -> 10%`).

### 3.3 Prompt, Playbook & State Injection Bloat

| Injection Surface | Measured Size | Est. Tokens | Verdict |
| :--- | ---: | ---: | :--- |
| Worker initial prompt (`mission.py:26-60`: boilerplate `1,277` chars + Top-3 playbooks `<=900` chars + avg objective/criteria `871` chars) | `~3,128` chars | `~782` tok | **Lean & well-bounded** (`memory.py:19` caps playbooks at `900` chars) |
| Commander prompt (`commander.py:149-173`) | `~1,150` chars | `~287` tok | Lean text, **but triggers `30.5` legacy obs calls (`~225–262 KiB`)** |
| Meta-Triage prompt (`meta_audit.py:281-316`) | `~1,650` chars | `~412` tok | Lean text, **but triggers `14.8` legacy obs calls (`~100 KiB`)** |
| **Post-launch `missions.json` `read_file` ingestion (Dec 26)** | **`2,758.2 KiB`** | **`~700,000` tok** | **PRIMARY TOKEN HEMORRHAGE** (`98.1%` is archived `DONE` history) |

### 3.4 `neon` vs. `helium` Tiering Mismatches

- **Over-Tiered Control Plane**: Field Commander is hardcoded to `model: "neon"` (`commander.json`), burning **`46` `neon` turns** (roughly **2.1x–2.8x** more 5h quota per turn than `helium`) even though post-ARCH-08 Commander wakes are predominantly single-trigger triage/verification (`dead_stream_stall`, lease checks, queue inspection).
- **Under-Tiered Downshifts**: `3` `neon` missions were auto-downshifted to `helium` (`M08`, `DDZ-03`, `DX-02`). While `M08` succeeded cleanly (`7%` 5h), `DX-02` (multi-file Go CLI refactor across `sandbox-devd`) took **`88` RPCs and `20.0%` 5h quota** on `helium`, and `META-08` (`helium`) burned **`14.0%`** 5h quota — showing that complex multi-file edits on `helium` can burn as much 5h quota via extra edit/test rounds as a clean `neon` pass (`ARCH-08` `neon` burned only `8.0%` in `74` RPCs).

---

## 4. Top-5 High-ROI DX & Token Optimizations (Ranked by Impact / Effort)

### Rank #1: Archive `DONE` Missions Out of `missions.json` + Add Atomic `gtask mission` Mutators
- **Impact / Effort**: **Very High / Low** (`~120` LOC in `task/mission.py` + `gtask` CLI)
- **Exact Changes**:
  1. Add automatic compaction on `DONE` transition (or `gtask patrol`) moving completed mission records (`objective`, `done_criteria`, `notes`) into append-only `~/.local/share/gemini-auto/missions_archive.jsonl`, keeping only a 1-line ID/status stub (or `done_ids[]`) in `missions.json`.
  2. Add atomic CLI subcommands to `gtask mission`: `gtask mission ls` / `list` (alias for `status`), `gtask mission done <ID> --notes "..."` (acquires `.missions.lock`, updates status + archive atomically), and `gtask mission add --id ... --priority ... --repo ... --model ... --title ... --objective-file ...`.
  3. Update `task/mission.py:_build_worker_prompt` line 57 to instruct `devctl -- gtask mission done <ID> --notes "..."` instead of manually editing `missions.json`.
- **Verifiable Acceptance Metrics**:
  - `missions.json` size drops from `108 KiB` -> **`< 5 KiB`** (`>= 95%` reduction).
  - `missions.json` `>=16 KiB` spill count drops from `88/day` -> **`0/day`** (`-40%` of all host spills).
  - `edit_file missions.json` failure rate drops from `12.7%` (`10/79`) -> **`0%`**.
  - `gtask mission ls/list` `exit_code=2` errors drop from `5/day` -> **`0/day`**.

### Rank #2: Prompt-Wire `gtask snapshot --json` Across Commander & Meta-Triage + Enrich `snapshot.py` + Sync `skill/gtask/SKILL.md`
- **Impact / Effort**: **Very High / Low** (`~60` LOC in `task/{snapshot,commander,meta_audit}.py` + `skill/gtask/SKILL.md`)
- **Exact Changes**:
  1. Extend `task/snapshot.py:cmd_snapshot()` to include compact `patrol` (`health_anomalies`, `efficiency`, `stuck_worker_tabs`, `quota_alerts`) and `dispatcher` (`total_cycles`, `updated_at`, `last_projected_concurrency`) blocks so a single `gtask snapshot --json` answers 100% of Stage-1 triage questions.
  2. Replace the legacy 6–8-file manual read lists in `task/commander.py:168` and `task/meta_audit.py:312` with: *"Run `devctl -- gtask snapshot --json` as your single Stage-1 observation call; read individual files only if a specific anomaly requires deep drill-down."*
  3. Sync repo `~/projects/sandbox-devd/extras/gemini-auto/skill/gtask/SKILL.md` with `user:gtask` (`gtask snapshot`, `capabilities`, `commander`, `mission`, `--reuse`, `--prompt-file`, `--partial`, and `devctl -- gtask` atomicity).
- **Verifiable Acceptance Metrics**:
  - Meta-Triage `gtask snapshot` adoption rises from `0/12` (`0%`) -> **`100%`**, cutting Meta-Triage avg RPCs/session from `19.2` -> **`<= 5.0`** (`-74%`).
  - Field Commander legacy state-obs share drops from `52.4%` (`30.5`/sess) -> **`<= 15%`** (`<= 8`/sess).

### Rank #3: Default Field Commander to `helium` (Escalate Only on Deadlock/RFC) + Inject Trigger Delta on `continuing` Turns
- **Impact / Effort**: **High / Low** (`~40` LOC in `task/commander.py` + `commander.json`)
- **Exact Changes**:
  1. Switch `commander.json` default `model` from `"neon"` -> `"helium"`, reserving `neon` (`--model neon` override) strictly for `deadlock_escalation` or `paradigm_rfc` triggers.
  2. In `task/commander.py:_build_commander_prompt()`, when `continuing=True`, inject a compact (`<= 400` chars) machine-generated trigger delta (exact stalled `task_id`, `halt_reason`, or `queue_empty` summary) and explicitly instruct: *"Do NOT re-read `commander_state.md` or `missions.json` if unchanged; act only on the surfaced delta."*
- **Verifiable Acceptance Metrics**:
  - Commander `neon` turn share drops from `34.6%` (`46` turns/day) -> **`< 5%`**, cutting control-plane 5h quota burn by **`~55–65%`**.
  - Multi-turn Commander redundant reads (`missions.json` `7–10x`, `patrol_status.json` `7–9x`) drop by **`>= 70%`**.

### Rank #4: Close Nested CLI Alias Gaps (`cli_ux.py`), Add Policy-Safe `gtask export <task_id>`, and Document `run-argv` No-Glob Rule
- **Impact / Effort**: **Medium-High / Low** (`~80` LOC in `task/cli_ux.py`, `gtask`, `PB-01`)
- **Exact Changes**:
  1. In `task/cli_ux.py`, add nested subcommand alias maps (`NESTED_CMD_ALIASES = {("mission", "ls"): ..., ("mission", "list"): ..., ("commander", "ls"): ...}`) so `SelfGuidingArgumentParser` gives exact 1-line corrections for nested subcommand typos.
  2. Add `gtask export <task_id> [--include-thoughts]` that resolves `task_id` (`t_xxxxxx`) to `(account, chat_id)` host-side and invokes `ghistory` internally — eliminating raw 16-hex CLI arguments that trigger outer sandbox `POLICY_DECISION_DENY`.
  3. Add one line to `PB-01` and `user:devctl` SKILL.md: *"Never pass unexpanded shell globs (`*.py`, `mob-*`) or unquoted `|` pipes to `devctl --` (`run-argv` uses `execve`, not `sh -c`); pass explicit paths or `rg --glob`."*
- **Verifiable Acceptance Metrics**:
  - `exit_code=2` CLI usage & glob errors drop from `23/day` -> **`<= 3/day`** (`-87%`).
  - `gtask export <task_id>` succeeds with **`0` `POLICY_DECISION_DENY`** across `pro` and `pro01`.

### Rank #5: Concurrent-Normalized Quota ROI Accounting + Single-Pass Worker Pre-Flight Check
- **Impact / Effort**: **Medium / Medium** (`~70` LOC in `task/quota.py`, `task/mission.py`)
- **Exact Changes**:
  1. In `task/quota.py:record_mission_roi()`, normalize `delta_5h_pct` by overlapping active-worker-minutes on the same account (`attributed_delta_5h_pct`) and tag `saturated_100pct: true` or `cache_stale: true` when `start == end` at `100%` or cache age `> 120s`, eliminating phantom `56%` spikes (`DDZ-02`) and `0.0%` noise.
  2. In `task/mission.py:_build_worker_prompt()`, add a 1-line edit-discipline rule: *"Batch multi-hunk edits per file and run one combined test+lint check (`devctl -w -- ...`) rather than single-line edit/fail loops."*
- **Verifiable Acceptance Metrics**:
  - Zero concurrent-overlap ROI distortions (`sum(attributed_delta_5h_pct)` matches actual account 5h delta within `+-5%`).
  - Deep-worker single-file edit churn (`>=10` `edit_file` calls on one file, as in `t_a0ef88` and `t_39e488`) drops by **`>= 40%`**.
