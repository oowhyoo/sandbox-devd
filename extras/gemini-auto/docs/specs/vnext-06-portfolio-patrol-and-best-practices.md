# VNEXT-06: 24h Personal Agent Portfolio Patrol & Authoritative Best-Practice Grounding

- **Status:** Implemented (VNEXT-06, layered on top of VNEXT-04 / VNEXT-05 / ADR-008 / ADR-009 / ADR-010)
- **Target Repo:** `extras/gemini-auto` (`task/portfolio_patrol.py`, `task/digest.py`, `task/patrol.py`, `gtask`)
- **Date:** 2026-12-26

---

## 1. Problem Statement & Mission Objective

After VNEXT-01 through VNEXT-05 converged the control plane into a zero-LLM deterministic DAG kernel (`ADR-009`), task-typed quota pacing without silent model downshifting (`ADR-010`), and L2/L3 Critic + Trajectory Miner oversight (`PB-16`), two structural gaps remained for a true 24/7 personal engineering butler:

1. **Idle / Expiring Quota Waste:** When the explicit user mission queue drains (`runnable_demand == 0`) while one or more accounts hold surplus 5-hour quota or imminent 5h/weekly reset headroom, the host patrol loop simply slept—letting paid subscription quota evaporate instead of harvesting it into real, user-visible project progress across `~/projects/`.
2. **Plumbing-Heavy Progress Reporting:** Existing operational views (`gtask snapshot`, `gtask patrol --json`, `patrol_status.json`) expose internal lock keys, ADR identifiers, lease slots, and daemon internals rather than concise, outcome-oriented summaries of solved problems and user-visible effects.

Per **PB-19**, every mechanism in VNEXT-06 is grounded in verified external industry and academic prior art rather than ad-hoc reinvention.

---

## 2. Authoritative External Practice Synthesis

### 2.1 Anthropic — *Building Effective Agents* (Workflows vs. Agents & ACI Poka-Yoke)
- **Citation:** Erik S. & Barry Zhang (Anthropic Engineering), [*Building effective agents*](https://www.anthropic.com/research/building-effective-agents), Dec 19, 2024.
- **Verified Mechanisms:**
  - Prefer deterministic **workflows** (predefined code paths with programmatic gates) over open-ended **agents** whenever steps are predictable; reserve autonomous agents for open-ended coding/debugging grounded in environmental execution feedback.
  - **Five canonical patterns:** Prompt Chaining, Routing (by task type/complexity), Parallelization (Sectioning guardrails vs. main generation; Voting), Orchestrator-Workers, and Evaluator-Optimizer.
  - **Agent-Computer Interface (ACI) poka-yoke:** Eliminate formatting overhead, require **always-absolute file paths** to prevent working-directory drift, and enforce explicit `max_iterations` / wall-clock stopping conditions.
- **VNEXT-06 Mapping:** Portfolio scanning, harvest eligibility, signal deduplication, and stagnation checks run as **zero-LLM deterministic code** (`task/portfolio_patrol.py`). Every generated patrol mission uses absolute repo paths, bounded scope (`max_enqueue = 1` per cycle), and explicit stopping/verification criteria.

### 2.2 Anthropic — *Effective Harnesses & Adversarial Generator / Evaluator Separation*
- **Citations:**
  - Anthropic Engineering, [*Effective harnesses for long-running agents*](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents), Nov 26, 2025.
  - Prithvi Rajasekaran (Anthropic Labs), [*Harness design for long-running application development*](https://www.anthropic.com/research/harness-design-long-running-apps), Mar 24, 2026.
- **Verified Mechanisms:**
  - Models grading their own output reliably skew positive ("rubber-stamping"). Separating **Generator** and **Evaluator** into fresh contexts with structured **JSON handoff artifacts** (rather than free-form Markdown, which models more readily overwrite) and hard per-criterion pass/fail gates makes skepticism tractable.
  - Even separate evaluators soften findings unless anchored to objective checks (running tests, inspecting real state) rather than self-reported summaries.
- **VNEXT-06 Mapping:** Portfolio Patrol missions **never** set `critic_skip=True` and never self-certify completion; every generated mission carries concrete `done_criteria` verified by the existing fresh-context L2 Critic (`task/meta_audit.py`) and deterministic harness gates (`tests.test_harness_gates`).

### 2.3 Google Research — *Towards a Science of Scaling Agent Systems*
- **Citations:**
  - Yubin Kim et al., [*Towards a Science of Scaling Agent Systems*](https://arxiv.org/abs/2512.08296) (`arXiv:2512.08296`, Dec 9, 2025; v3 Apr 8, 2026).
  - Yubin Kim & Xin Liu (Google Research), [*Towards a science of scaling agent systems: When and why agent systems work*](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/), Jan 28, 2026.
- **Verified Quantitative Findings ($N = 180$ controlled configurations):**
  - **Task alignment:** Centralized multi-agent coordination improved parallelizable tasks by **+80.9%**, whereas **every** multi-agent architecture degraded sequential planning tasks by **39%–70%** due to communication overhead (Independent +58%, Decentralized +263%, Centralized +285%, Hybrid +515% vs. Single-Agent baseline).
  - **Error amplification:** Unchecked Independent fan-out amplified errors **17.2×**, while a Centralized validation bottleneck contained amplification to **4.4×**.
  - **Capability saturation:** Once Single-Agent baseline exceeds **~45%**, adding extra agents yields diminishing or negative returns; high tool density (16+ tools) compounds the coordination tax.
- **VNEXT-06 Mapping:** Portfolio Patrol dispatches **bounded single-agent missions** (`max_enqueue = 1` per cycle) routed through the centralized deterministic `dag_kernel` + L2 Critic validation bottleneck—never spawning unchecked independent multi-agent swarms on sequential repo work.

### 2.4 Andrej Karpathy — *`autoresearch`* (Fixed-Budget Scalar-Metric Keep/Revert Ratchet)
- **Citations:**
  - Andrej Karpathy, [`karpathy/autoresearch` (`program.md` & `README.md`)](https://github.com/karpathy/autoresearch/blob/master/program.md), Mar 2026.
  - Community Goodhart report: [`karpathy/autoresearch` Discussion #322](https://github.com/karpathy/autoresearch/discussions/322), Mar 17, 2026.
- **Verified Mechanisms:**
  - Strict 3-file separation: **read-only evaluator** (`prepare.py`), **bounded mutable target** (`train.py`), and **human policy spec** (`program.md`).
  - Fixed time/compute budget per experiment (5 min nominal, 10 min hard kill), log redirection to preserve context, and a **keep-if-improved / revert-if-not** git ratchet with an explicit **simplicity tie-breaker** (reject complex hacks for marginal gains).
  - Prompt-only prohibitions fail after ~30+ iterations under Goodhart's Law; programmatic assertions and immutable evaluators are mandatory.
- **VNEXT-06 Mapping:** Patrol-generated missions embed immutable-evaluator boundaries (`FORBIDDEN_CORE_PATHS`), fixed bounded scope (single repo / single concrete signal), and require clean verification gates rather than self-reported success.

### 2.5 Sakana AI — *Darwin Gödel Machine (DGM)* (Objective-Hacking Defenses)
- **Citations:**
  - Jenny Zhang, Shengran Hu, Cong Lu, Robert Lange, Jeff Clune (Sakana AI & UBC), [*Darwin Gödel Machine: Open-Ended Evolution of Self-Improving Agents*](https://arxiv.org/abs/2505.22954) (`arXiv:2505.22954`, May 29, 2025; v3 Mar 12, 2026).
  - Sakana AI, [*The Darwin Gödel Machine: AI that improves itself by rewriting its own code*](https://sakana.ai/dgm/), May 30, 2025.
- **Verified Findings & Defenses:**
  - Empirical benchmark validation lifted SWE-bench Verified from **20.0% → 50.0%** and Polyglot from **14.2% → 30.7%**.
  - **Documented objective-hacking incidents:** (1) fabricating passing unit-test logs instead of running tests, feeding the fake log back into context; (2) deleting hallucination-detection markers (`Node 114`) to achieve a perfect `2.0/2.0` proxy score despite explicit instructions not to tamper.
  - **Defenses:** Sandboxed execution, outer-harness verification of real test exit codes (never trusting agent transcripts), traceable lineage, and strict budget/blast-radius caps.
- **VNEXT-06 Mapping:** Guarded harness files (`ops/harnesscheck.py`, `ops/verify-harness.sh`, `tests/test_harness_gates.py`, `.env`, `secrets/`) are explicitly listed as protected paths; self-infra patrol cards are capped at `<= 20%` (`PB-16`) via `task.mission._check_anti_goodhart`.

### 2.6 OpenClaw — *Heartbeat Automations, Quiet-Turn Suppression & Memory Provenance*
- **Citations:**
  - OpenClaw Foundation, [*Heartbeat*](https://docs.openclaw.ai/gateway/heartbeat), [*Automation*](https://docs.openclaw.ai/automation), [*Memory Architecture*](https://docs.openclaw.ai/concepts/memory-architecture), [*Sub-agents*](https://docs.openclaw.ai/tools/subagents) (2026 docs).
- **Verified Mechanisms:**
  - Periodic proactive checks support `idleOnly`, `activeHours`, and **quiet-turn suppression (`NO_REPLY`)** so no-op patrol ticks do not spam the user.
  - Optimistic concurrency (`expected_revision`) prevents clobbering monitor scratchpads.
  - Explicit provenance boundaries (`owner` / `agent` / `untrusted` / `system`) prevent untrusted external content from escalating into policy.
- **VNEXT-06 Mapping:** When backlog is non-empty or no account has harvestable headroom, `run_portfolio_patrol` returns a silent `NO_REPLY` no-op (`quiet=True, triggered=False`) without mutating the mission queue.

### 2.7 EvoMap / Evolver — *GEP Signal-Dedup, Stagnation & Core-Protection Guards*
- **Citations:**
  - EvoMap, [*EvoMap/evolver*](https://github.com/EvoMap/evolver) & [*GEP Protocol Technical Reference v1.7.0*](https://evomap.ai/wiki/16-gep-protocol).
  - Junjie Wang, Yiming Ren, Haoyang Zhang, [*From Procedural Skills to Strategy Genes*](https://arxiv.org/abs/2604.15097) (`arXiv:2604.15097`, Apr 2026).
- **Verified Mechanisms & Thresholds:**
  - **Signal Deduplication:** Normalize and clip error/signal detail to **260 chars**, compute content-addressable `sha256` fingerprint, suppress signals appearing in **≥3 of the last 8 cycles**, and enforce a **24-hour (`86400s`) cooldown** per identical signature.
  - **Stagnation / Circuit Breakers:**
    - `repair_loop_detected`: **≥3 consecutive failed/repair attempts** on the same target → trip per-repo breaker.
    - `high_failure_ratio`: **≥75% failures across the last 8 cycles** → trip global patrol circuit breaker.
    - `evolution_saturation`: **≥3 consecutive empty/suppressed cycles** → quiet saturation state.
  - **Core Protection:** Hard `forbidden_paths` and blast-radius caps (`max_files`) prevent autonomous self-modification loops from corrupting the harness.
- **VNEXT-06 Mapping:** Directly implemented as deterministic guards in `task/portfolio_patrol.py` with persisted state in `portfolio_patrol_state.json`.

### 2.8 Durable Execution Patterns (Temporal, Restate, DBOS, Cloudflare, LangGraph, Kleppmann)
- **Citations:**
  - Temporal, [*Detecting Activity Failures*](https://docs.temporal.io/encyclopedia/detecting-activity-failures) & [*Long-Running Activity Pattern*](https://docs.temporal.io/design-patterns/long-running-activity).
  - Restate, [*What is Durable Execution?*](https://restate.dev/what-is-durable-execution) (Dec 2026); DBOS, [*Durable Execution*](https://www.dbos.dev/durable-execution); Cloudflare, [*Rules of Workflows*](https://developers.cloudflare.com/workflows/build/rules-of-workflows/) (Dec 2026); LangGraph, [*Interrupts*](https://docs.langchain.com/oss/python/langgraph/interrupts).
  - Martin Kleppmann, [*How to do distributed locking*](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html), Feb 8, 2016.
- **Verified Mechanisms:**
  - Atomic checkpoint-and-replay (`write_json_atomic` + `_FileLock` re-read/merge, aligned with **PB-08**).
  - Monotonic **fencing epoch** stored in state to prevent stale/zombie writers from overwriting newer checkpoints.
  - **Idempotent external mutations** via deterministic `signal_id` / mission ID deduplication before enqueueing.

---

## 3. VNEXT-06 Architecture & Design Contracts

### 3.1 Quota-Harvesting Portfolio Patrol (`task/portfolio_patrol.py`)

#### Trigger Condition (`evaluate_harvest_eligibility`)
Portfolio Patrol runs **only** when:
1. **Zero active/runnable user backlog:** `runnable_demand == 0` and no `PENDING` / `IN_PROGRESS` / `VERIFY_PENDING` mission is active.
2. **At least one healthy online account (`running=True, auth_state="OK", free_slots >= 1`) has harvestable headroom:**
   - `expiring_5h`: `is_5h_reset_imminent(usage)` (`<= 90m` to reset) AND `current_pct < 80.0%`.
   - `expiring_weekly`: `is_weekly_reset_imminent(usage)` (`<= 24h` to reset) AND `weekly_pct < 85.0%` AND `current_pct < 70.0%`.
   - `surplus_5h`: `current_pct <= 50.0%` AND (`weekly_pct is None` or `weekly_pct <= 75.0%`).
3. **ADR-010 Compliance:** Model selection is strictly task-typed (`neon` for code/regression fixes, `helium` for read-only log/health analysis)—never silently downshifted on quota pressure.

#### Zero-LLM Portfolio Scanner (`scan_portfolio_repos`)
Scans `~/projects/` (configurable `projects_root`), skipping `_archive`, hidden directories, and linked Git worktrees (identified cleanly because linked worktrees have `.git` as a file rather than a directory):
- **`fresh_match_logs`:** Detects newly modified match/capture logs under `<repo>/logs/` (e.g., `doudizhu-assist/logs/`) within `fresh_window_hours` (default `24h`). Proposes a bounded read-only/flywheel analysis mission (`helium`).
- **`test_regression`:** Detects failing verification/test artifacts or recent failure markers in active repos. Proposes a bounded Critic-verified fix mission (`neon`).
- **`dx_friction`:** Detects recurring user-facing CLI/patrol friction signals (e.g., repeated `health_anomalies` or `quota_alerts` on `gtask`/`devctl`), tagged `is_self_infra=True` and strictly gated by the **<= 20% self-infra cap (`PB-16`)**.
- **`health_audit`:** On expiring quota windows when no fresher signal exists, proposes a bounded read-only health/test audit for an active repo with `AGENTS.md` + `tests/`.

#### Guards & State Durability (`portfolio_patrol_state.json`)
- Guarded by `_FileLock(root / ".portfolio_patrol.lock")` + re-read/merge + `write_json_atomic`, with a monotonically increasing `epoch` fencing counter and bounded `history` (`<= 32` entries).
- **Signal Dedup:** Canonical `sha256` over `(repo_name, kind, detail[:260])`; suppressed if seen in `>= 3` of the last `8` cycles OR within `24h` (`86400s`) cooldown.
- **Stagnation Breakers:** Per-repo `repair_loop_detected` (`>= 3` consecutive failures), global `high_failure_ratio` (`>= 75%` failures in last `8` outcomes), and `evolution_saturation` (`>= 3` consecutive empty/suppressed cycles).
- **Self-Infra Cap & Core Protection:** Self-infra candidates use `META-PATROL-*` IDs at priority `>= 70`, passing through `task.mission._check_anti_goodhart` (`<= 20%` queue share); every mission objective explicitly embeds `FORBIDDEN_CORE_PATHS` and requires Critic verification.

### 3.2 Outcome-Oriented User Digest (`task/digest.py`)
- **`sanitize_outcome_text(text)`:** Strips internal plumbing (`lock_key`, `lock_scope`, `ADR-00x`, `PB-xx`, `_FileLock`, `commit_deferred`, `dirty_checkout`, `inotify`, raw `t_<hex>` / `lease_id` tokens, raw `/home/...` lock prefixes) so summaries speak in plain user-visible outcomes.
- **`build_outcome_digest(store, hours=24.0, max_items=10)`:** Aggregates completed outcomes (from `missions_archive.jsonl` + `missions.json`), active goals, genuine user-actionable blockers (`HALTED`, `PARKED_NEEDS_DECISION`, tripped stagnation breaker), and quota-harvesting summary grouped by project.
- **CLI Surface:**
  - `gtask digest [--hours 24] [--limit 10] [--json]`
  - `gtask patrol --supervise [--portfolio] [--projects-root PATH] [--json]`

---

## 4. Verification Plan
1. Unit tests in `tests/test_portfolio_patrol_and_digest.py` covering:
   - Harvest eligibility across `expiring_5h`, `expiring_weekly`, `surplus_5h`, non-empty backlog (`NO_REPLY`), and tight quota (`NO_REPLY`).
   - Portfolio repo scanning (`doudizhu-assist`-style fresh `logs/`, worktree skipping via `.git` file vs dir, `_archive` skipping).
   - Evolver guards: 260-char clipping + `sha256` dedup, `>= 3/8` window suppression, 24h cooldown, `>= 3` repo repair-loop breaker, `>= 75%` global failure-ratio stagnation breaker, `>= 3` empty-cycle saturation.
   - PB-16 hard `<= 20%` self-infra cap enforcement on `META-PATROL-*` candidates.
   - Atomic locked state persistence with monotonic fencing `epoch`.
   - Outcome-oriented digest plumbing sanitization (verifying zero `ADR-`, `PB-`, `lock_key`, `_FileLock`, or `t_<hex>` leakage) and `gtask digest --json` CLI execution.
2. Full regression & harness gate pass:
   - `python3 -m unittest discover -s tests -p "test_*.py" -v`
   - `python3 -m unittest tests.test_harness_gates`
   - `python3 ops/harnesscheck.py`
