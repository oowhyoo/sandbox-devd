---
id: ADR-010
applies_to: ["gtask", "task/**"]
status: accepted
---

# Task-Typed Models, 5h-Reset Account Routing, and Quota Pacing Without Silent Downshift

## Context

Under `ADR-008` and `ADR-009`, `task/quota.py`, `task/dag_kernel.py`, `task/router.py`, and `task/commander.py` silently downshifted `neon -> helium` whenever a sandbox reached `current_pct >= 60%` or non-imminent `weekly_pct >= 75%`. In production operation across multi-account sandboxes (`pro`, `pro01`), this created three structural defects:

1. **Task-type quality drift**: Complex architectural, debugging, or verification missions explicitly configured for `neon` were silently downgraded to `helium` based on transient 5h utilization rather than task requirements.
2. **Split scoring & blind 5h reset windows**: `task/router.py` and `task/dag_kernel.py` maintained separate ranking functions, and neither parsed `current_reset` (the 5h rolling reset countdown), missing opportunities to burn expiring 5h quota windows before rollover.
3. **Thundering-herd over-admission**: Account admission inspected only point-in-time `current_pct` without reserving projected 5h burn for already active in-flight workers. Live `quota_state.json` telemetry (`17` completed missions) shows materially different per-model 5h burn (`neon` avg `22.4%` vs `helium` avg `6.33%`).

## Decision

Decouple model selection from quota pressure and replace silent downshifting with unified 5h-reset-aware routing, model-weighted in-flight burn reservation, and concurrency pacing:

1. **Task-Typed Fixed Models (Zero Silent Downshift)**:
   - Remove quota-driven silent `neon -> helium` downshifting across `task/quota.py` (`should_downshift_model` disabled), `task/dag_kernel.py` (`select_account_and_model`), `task/router.py` (`_select_auto_sandbox`), `task/commander.py` (`_send_or_spawn_commander`), and `task/meta_audit.py`.
   - Model selection is governed strictly by task type / mission config (`model`). Explicit CLI `-a/--account <name>` override continues to bypass `--auto` routing and honor the requested account and model verbatim.

2. **Unified Reset-Window-Aware Account Scoring (`task/dag_kernel.py` -> `task/router.py`, `task/dispatcher.py`, `task/patrol.py`)**:
   - Parse `current_reset` (`minutes_until_5h_reset`, `next_5h_reset_ts`, `is_5h_reset_imminent`, supporting English/Chinese clock and relative formats) alongside `weekly_reset` in `task/quota.py`.
   - Centralize headroom checks (`has_projected_headroom`), ranking (`account_rank_key`), pacing (`compute_pacing_state`), and deferral refresh calculation (`compute_next_refresh_at`) as pure deterministic functions in `task/dag_kernel.py`, consumed uniformly by `task/router.py`, `task/dispatcher.py`, and `task/patrol.py`.
   - Prioritize accounts with expiring 5h windows (`mins_to_5h_reset <= 90m`) and expiring weekly windows (`<= 24h`) whenever safe projected headroom exists (`projected_5h_pct < soft_5h_pct` and post-dispatch `<= 100%`).

3. **Model-Weighted In-Flight Burn Reservation**:
   - Compute per-model 5h burn estimates (`estimate_model_5h_costs`) from `quota_state.json` `mission_roi` `delta_5h_pct` averages (excluding reset-crossed samples, clamped to `[3%, 35%]`), falling back to conservative defaults (`neon=12%`, `helium=6%`, `carbon=18%`).
   - Compute `projected_5h_pct = min(100.0, current_pct + sum(est_cost[m] for m in in_flight_models))` across active tasks and newly admitted batch slots so concurrent dispatch never overshoots the 5h window.

4. **Quota Pacing & `DEFERRED_QUOTA_WAIT`**:
   - Dynamically pace concurrency based on fleet projected headroom: `normal` (full `target_concurrency`), `paced` (`max(1, cap - 1)` when best non-expiring account `projected_5h_pct >= 65%`), `tight` (`1` single-flight when `>= 85%`), and `deferred` (`0` when no account has headroom `< 95%` / weekly `< 98%`).
   - When no account has sufficient projected headroom (`projected_5h_pct < 95%` and `projected_5h_pct + est_cost[model] <= 100%`) for a mission's fixed model, emit `DEFERRED_QUOTA_WAIT` with `next_refresh_at` (earliest of 5h reset, cooldown expiry, or in-flight recheck) instead of downshifting, and suppress spurious `DEADLOCK_EXCEPTION` brain wakes during clean quota waits.
   - Surface `projected_5h_pct`, `mins_to_5h_reset`, `pacing`, and routing/deferral reasons in `gtask dispatch status --json` and `patrol_status.json`.

## Rules

- MUST: Keep `task/dag_kernel.py` pure and deterministic (zero I/O, zero `global`, compliant with `ops/harnesscheck.py`).
- MUST: Never silently downshift a mission or control-plane model (`neon -> helium`) based on 5h or weekly quota thresholds.
- MUST: Preserve explicit `-a/--account <name>` CLI override without auto-routing or deferral interference.
- MUST NOT: Wake `DEADLOCK_EXCEPTION` LLM brains solely because ready missions are cleanly waiting in `DEFERRED_QUOTA_WAIT`.

## Verify

```bash
python3 -m unittest tests.test_dag_kernel tests.test_dispatcher tests.test_gtask_quota_patrol tests.test_harness_gates
python3 ops/harnesscheck.py
```
