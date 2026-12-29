import json
import pathlib
import tempfile
import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    compute_account_slot_limit,
    compute_in_flight_burn,
    compute_pacing_state,
    compute_projected_5h_pct,
    compute_remaining_pro_units,
    has_projected_headroom,
    plan_dispatch,
    select_account_and_model,
)
from task.meta_audit import (
    DEFAULT_L3_MODEL,
    META_STATE_FILE,
    MINI_OBSERVER_INTERVAL_SEC,
    MINI_OBSERVER_ROLE,
    parse_mini_observer_verdict,
    poll_mini_observer_and_escalate,
    run_trajectory_audit,
    should_trigger_mini_observer,
    trigger_mini_observer,
)
from task.patrol import cmd_patrol
from task.quota import (
    QuotaStore,
    estimate_model_5h_costs,
    load_account_tier_weights,
    resolve_tier_weight,
)
from task.router import build_account_budget, summarize_account_quota
from task.sentinel import (
    detect_concurrency_starvation,
    detect_idle_expiring_quota,
    detect_repeated_policy_tainted,
    detect_repeated_zero_commit_reopens,
    evaluate_l05_sentinel,
)
from task.store import TaskStore
from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


class TestTierWeightedQuotaAndRouting(unittest.TestCase):
    def test_tier_weight_defaults_and_config_overrides(self):
        self.assertEqual(resolve_tier_weight("ultra"), 5.0)
        self.assertEqual(resolve_tier_weight("ultra01"), 5.0)
        self.assertEqual(resolve_tier_weight("pro"), 1.0)
        self.assertEqual(resolve_tier_weight("pro01"), 1.0)
        self.assertEqual(resolve_tier_weight("custom", configured=3.5), 3.5)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root, names=("pro", "pro01", "ultra"))
            (root / "config.json").write_text(
                json.dumps({"version": 1, "default_account": "pro", "tier_weights": {"ultra": 6.0, "pro01": 1.5}}),
                encoding="utf-8",
            )
            acct_meta = root / "accounts" / "pro" / "account.json"
            doc = json.loads(acct_meta.read_text(encoding="utf-8"))
            doc["tier_weight"] = 2.0
            acct_meta.write_text(json.dumps(doc), encoding="utf-8")

            weights = load_account_tier_weights(root)
            self.assertEqual(weights["ultra"], 6.0)
            self.assertEqual(weights["pro01"], 1.5)
            self.assertEqual(weights["pro"], 2.0)

    def test_in_flight_burn_scaled_by_one_over_tier_weight_and_roi_normalized(self):
        # 4% delta on ultra (5x) == 20% pro-equivalent; 20% delta on pro (1x) == 20% pro-equivalent
        roi_rows = [
            {"account": "ultra", "model": "neon", "attributed_delta_5h_pct": 4.0},
            {"account": "pro", "model": "neon", "attributed_delta_5h_pct": 20.0},
            {"account": "ultra", "model": "helium", "attributed_delta_5h_pct": 1.2},
        ]
        costs = estimate_model_5h_costs(roi_rows)
        self.assertEqual(costs["neon"], 20.0)
        self.assertEqual(costs["helium"], 6.0)

        pol = BudgetPolicy(model_5h_costs=(("neon", 20.0), ("helium", 6.0), ("carbon", 25.0)))
        ultra = AccountBudget(name="ultra", current_pct=20.0, in_flight_models=("neon", "neon"))
        pro = AccountBudget(name="pro", current_pct=20.0, in_flight_models=("neon", "neon"))

        # Ultra scales burn by 1/5 (40/5 = 8.0%) instead of over-reserving 40%
        self.assertEqual(ultra.tier_weight, 5.0)
        self.assertEqual(pro.tier_weight, 1.0)
        self.assertEqual(compute_in_flight_burn(ultra, pol), 8.0)
        self.assertEqual(compute_projected_5h_pct(ultra, pol), 28.0)
        self.assertEqual(compute_remaining_pro_units(ultra, pol), 360.0)

        self.assertEqual(compute_in_flight_burn(pro, pol), 40.0)
        self.assertEqual(compute_projected_5h_pct(pro, pol), 60.0)
        self.assertEqual(compute_remaining_pro_units(pro, pol), 40.0)

        # Ultra at 90% still fits a neon mission (90 + 20/5 = 94 <= 100), while pro at 90% cannot (90 + 20 = 110 > 100)
        ultra_high = AccountBudget(name="ultra", current_pct=90.0)
        pro_high = AccountBudget(name="pro", current_pct=90.0)
        self.assertTrue(has_projected_headroom(ultra_high, "neon", pol))
        self.assertFalse(has_projected_headroom(pro_high, "neon", pol))

        # Router summary exposes tier_weight and remaining_pro_units
        snap = {"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 2, "free_slots": 3, "usage": {"current_pct": 20.0}}
        built = build_account_budget(snap, in_flight_models=("neon", "neon"))
        summary = summarize_account_quota(built, pol)
        self.assertEqual(summary["tier_weight"], 5.0)
        self.assertEqual(summary["in_flight_burn_pct"], 8.0)
        self.assertEqual(summary["remaining_pro_units"], 360.0)

    def test_heavy_to_ultra_light_to_pro_routing_and_weighted_concurrency_scaling(self):
        ultra = AccountBudget(name="ultra", current_pct=30.0, mins_to_5h_reset=200.0)
        pro = AccountBudget(name="pro", current_pct=10.0, mins_to_5h_reset=200.0)
        pro01 = AccountBudget(name="pro01", current_pct=25.0, mins_to_5h_reset=200.0)
        fleet = [pro, pro01, ultra]

        # Heavy neon & carbon route to ultra (even though pro has lower raw current_pct)
        self.assertEqual(select_account_and_model(MissionNode(id="H1", model="neon"), fleet), ("ultra", "neon", False))
        self.assertEqual(select_account_and_model(MissionNode(id="H2", model="carbon"), fleet), ("ultra", "carbon", False))

        # Lightweight helium routes to pro (highest remaining pro units among pro accounts)
        self.assertEqual(select_account_and_model(MissionNode(id="L1", model="helium"), fleet), ("pro", "helium", False))

        # Failover: when pro/pro01 are over soft limit, helium falls over to ultra
        hot_pro = AccountBudget(name="pro", current_pct=90.0, mins_to_5h_reset=200.0)
        self.assertEqual(select_account_and_model(MissionNode(id="L2", model="helium"), [hot_pro, ultra]), ("ultra", "helium", False))

        # Expiring headroom ranking: when both ultra & pro expire within 90m, ultra's larger absolute remaining pro units wins for neon
        ultra_exp = AccountBudget(name="ultra", current_pct=50.0, mins_to_5h_reset=60.0)  # 250 pro units
        pro_exp = AccountBudget(name="pro", current_pct=20.0, mins_to_5h_reset=30.0)      # 80 pro units
        self.assertEqual(select_account_and_model(MissionNode(id="E1", model="neon"), [pro_exp, ultra_exp]), ("ultra", "neon", False))
        # Lightweight helium still prefers expiring pro to save ultra for heavy work
        self.assertEqual(select_account_and_model(MissionNode(id="E2", model="helium"), [pro_exp, ultra_exp]), ("pro", "helium", False))

        # Explicit concurrency cap is strictly honored (no silent override above max_concurrency)
        capped_pol = BudgetPolicy(target_concurrency=3, max_concurrency=3)
        pro_only_pacing = compute_pacing_state([pro, pro01], capped_pol)
        self.assertEqual(pro_only_pacing.effective_concurrency, 3)
        capped_het = compute_pacing_state(fleet, capped_pol)
        self.assertEqual(capped_het.state, "normal")
        self.assertEqual(capped_het.effective_concurrency, 3)
        self.assertEqual(capped_het.weighted_remaining_units, 515.0)

        # Dynamic default policy scales directly from tier-weighted per-account slot limits
        dyn_pacing = compute_pacing_state(fleet, BudgetPolicy())
        self.assertEqual(dyn_pacing.state, "normal")
        self.assertEqual(dyn_pacing.effective_concurrency, 15)
        self.assertEqual(dyn_pacing.weighted_remaining_units, 515.0)

        missions = [MissionNode(id=f"M{i}", priority=10 * i, repo=f"~/r{i}", model="neon") for i in range(1, 7)]
        plan = plan_dispatch(missions, fleet, policy=BudgetPolicy())
        self.assertEqual(len(plan.dispatches), 6)

    def test_tier_weighted_slot_sizing_parity_guardrails_and_pacing(self):
        pol = BudgetPolicy()
        ultra_77 = AccountBudget(name="ultra", current_pct=77.0)
        pro_77 = AccountBudget(name="pro", current_pct=77.0)

        # ultra (5x, neon cost 2.4%) at 77% has floor((95-77)/2.4)=7 -> clamped to 5 slots; pro (1x, 12%) yields 1 slot
        self.assertEqual(compute_account_slot_limit(ultra_77, pol), 5)
        self.assertEqual(compute_account_slot_limit(pro_77, pol), 1)

        # Higher neon cost (20% pro-equivalent -> 4% on ultra): ultra at 77% yields floor(18/4)=4 slots; pro yields 1
        heavy_pol = BudgetPolicy(model_5h_costs=(("neon", 20.0), ("helium", 6.0), ("carbon", 25.0)))
        self.assertEqual(compute_account_slot_limit(ultra_77, heavy_pol), 4)
        self.assertEqual(compute_account_slot_limit(pro_77, heavy_pol), 1)

        # Safety guardrails remain enforced on ultra
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=96.0), pol), 0)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=50.0, weekly_pct=98.0), pol), 0)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=50.0, running=False), pol), 0)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=50.0, auth_state="AUTH_REQUIRED"), pol), 0)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=20.0, recently_challenged=True), pol), 1)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=20.0, weekly_pct=92.0), pol), 1)
        self.assertEqual(
            compute_account_slot_limit(AccountBudget(name="ultra", current_pct=77.0, weekly_pct=92.0, weekly_reset_imminent=True), pol),
            5,
        )
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=77.0, max_leases=3), pol), 3)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="ultra", current_pct=None), pol), 5)

        # Pacing summary uses tier-weighted per-account limits as the single source of truth
        het_77 = compute_pacing_state([ultra_77, pro_77], pol)
        self.assertEqual(het_77.state, "normal")
        self.assertEqual(het_77.effective_concurrency, 6)
        self.assertEqual(dict(het_77.account_limits), {"ultra": 5, "pro": 1})

        pro_only_77 = compute_pacing_state([pro_77, AccountBudget(name="pro01", current_pct=77.0)], pol)
        self.assertEqual(pro_only_77.state, "tight")
        self.assertEqual(pro_only_77.effective_concurrency, 2)
        pro_only_capped = compute_pacing_state(
            [pro_77, AccountBudget(name="pro01", current_pct=77.0)],
            BudgetPolicy(target_concurrency=3, max_concurrency=3),
        )
        self.assertEqual(pro_only_capped.state, "tight")
        self.assertEqual(pro_only_capped.effective_concurrency, 1)

    def test_parity_ready_pro_outranks_ext_lag_ultra_for_neon_below_soft_cap(self):
        pol = BudgetPolicy()
        ultra_lag = AccountBudget(name="ultra", current_pct=20.0, mins_to_5h_reset=200.0, ext_lag=1)
        pro_ready = AccountBudget(name="pro", current_pct=30.0, mins_to_5h_reset=200.0, ext_lag=0)
        fleet = [ultra_lag, pro_ready]

        # Parity-ready pro absorbs neon ahead of ext_lag=1 ultra when both are below soft cap
        self.assertEqual(select_account_and_model(MissionNode(id="N1", model="neon"), fleet, policy=pol), ("pro", "neon", False))

        # When both are parity-ready, tier affinity still sends neon to ultra
        ultra_ready = AccountBudget(name="ultra", current_pct=20.0, mins_to_5h_reset=200.0, ext_lag=0)
        self.assertEqual(select_account_and_model(MissionNode(id="N2", model="neon"), [ultra_ready, pro_ready], policy=pol), ("ultra", "neon", False))

        # over_soft still outranks ext_lag: cool lagging ultra beats hot parity-ready pro
        pro_hot = AccountBudget(name="pro", current_pct=90.0, mins_to_5h_reset=200.0, ext_lag=0)
        self.assertEqual(select_account_and_model(MissionNode(id="N3", model="neon"), [pro_hot, ultra_lag], policy=pol), ("ultra", "neon", False))


class TestThreeTierEscalationLadder(unittest.TestCase):
    def test_l05_deterministic_sentinel_triggers(self):
        # 1. Idle expiring quota (mins <= 120, current_pct < 30, active_leases == 0)
        snaps = [
            {"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 0},
            {"name": "pro", "running": True, "auth_state": "OK", "active_leases": 1},
        ]
        acct_quota = {
            "ultra": {"mins_to_5h_reset": 95.0, "current_pct": 18.0, "active_leases": 0, "tier_weight": 5.0, "remaining_pro_units": 410.0},
            "pro": {"mins_to_5h_reset": 40.0, "current_pct": 10.0, "active_leases": 1, "tier_weight": 1.0, "remaining_pro_units": 90.0},
        }
        idle_hits = detect_idle_expiring_quota(acct_quota, snaps)
        self.assertEqual(len(idle_hits), 1)
        self.assertEqual(idle_hits[0]["account"], "ultra")
        self.assertEqual(idle_hits[0]["kind"], "idle_expiring_quota")

        # 2. Concurrency starvation (runnable_demand >= 2 & running <= 1 for >= 3 ticks)
        two_rows = [
            {"runnable_demand": 2, "active_tasks": [{"status": "RUNNING"}]},
            {"runnable_demand": 3, "active_tasks": []},
        ]
        self.assertIsNone(detect_concurrency_starvation(two_rows[:1], current_demand=2, current_running=1))
        starv = detect_concurrency_starvation(two_rows, current_demand=2, current_running=1)
        self.assertIsNotNone(starv)
        self.assertEqual(starv["kind"], "concurrency_starvation")
        self.assertEqual(starv["ticks"], 3)

        # 3. Repeated POLICY_TAINTED
        missions_tainted = [
            {"id": "M1", "status": "POLICY_TAINTED"},
            {"id": "M2", "status": "HALTED", "notes": "Blocked due to POLICY_TAINTED command"},
        ]
        taint_hit = detect_repeated_policy_tainted(missions_tainted)
        self.assertIsNotNone(taint_hit)
        self.assertEqual(taint_hit["count"], 2)

        # 4. Repeated 0-commit reopens (requires >=2 on one mission or >=3 distinct missions)
        missions_reopen = [
            {"id": "M3", "status": "PENDING", "attempts": 2, "verification_notes": "REJECT: 0-commit worktree"},
            {"id": "M4", "status": "PENDING", "attempts": 2, "notes": "reopened: zero commit diff"},
            {"id": "M5", "status": "PENDING", "attempts": 2, "reopen_reason": "zero-commit worktree"},
        ]
        reopen_hit = detect_repeated_zero_commit_reopens(missions_reopen)
        self.assertIsNotNone(reopen_hit)
        self.assertEqual(reopen_hit["count"], 3)

        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                {
                    "snaps": snaps,
                    "acct_quota": acct_quota,
                    "recent_rows": two_rows,
                    "runnable_demand": 2,
                    "current_running": 1,
                    "missions": missions_tainted + missions_reopen,
                },
            )
            self.assertTrue(res["triggered"])
            self.assertEqual(
                set(res["reasons"]),
                {"idle_expiring_quota", "concurrency_starvation", "repeated_policy_tainted", "repeated_zero_commit_reopens"},
            )

    def test_l25_mini_observer_4h_gating_verdict_and_l3_neon_escalation(self):
        self.assertEqual(parse_mini_observer_verdict("ALL_CLEAR - fleet healthy"), ("ALL_CLEAR", ""))
        self.assertEqual(parse_mini_observer_verdict("ESCALATE: repeated silent retries"), ("ESCALATE", "repeated silent retries"))
        self.assertEqual(parse_mini_observer_verdict("no verdict here"), ("UNKNOWN", ""))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro", "ultra"))
            # 1 self-infra DONE mission counts toward L2.5 (>=1 mission completed, both user & self-infra)
            (root / "missions.json").write_text(
                json.dumps({"missions": [{"id": "VNEXT-01", "status": "DONE", "attempts": 1}]}),
                encoding="utf-8",
            )
            base_ts = 1_800_000_000.0
            # Blocked if L3 ran within 4h
            ok_recent_l3, r_l3, _ = should_trigger_mini_observer(root, {"enabled": True, "last_run_ts": base_ts - 3600}, now_ts=base_ts)
            self.assertFalse(ok_recent_l3)
            self.assertEqual(r_l3, "l3_ran_recently")

            # Allowed after >= 4h since L3 and >= 1 mission completed
            ok_due, r_due, info = should_trigger_mini_observer(root, {"enabled": True, "last_run_ts": base_ts - MINI_OBSERVER_INTERVAL_SEC - 10}, now_ts=base_ts)
            self.assertTrue(ok_due)
            self.assertEqual(r_due, "mini_observer_4h_due")
            self.assertEqual(info["total_done"], 1)

            store = TaskStore(root=root)
            stubs = {
                "pro": _AcctStub("pro", response="ESCALATE: queue starved on repo lock"),
                "ultra": _AcctStub("ultra"),
            }
            cf = _FakeClient(stubs)

            # Trigger L2.5 helium mini-observer -> routes to pro (light helium affinity), NOT ultra
            mini = trigger_mini_observer(store, opts={"now_ts": base_ts}, client_factory=cf)
            self.assertTrue(mini["triggered"])
            self.assertEqual(mini["model"], "helium")
            self.assertEqual(mini["role"], MINI_OBSERVER_ROLE)
            self.assertEqual(mini["account"], "pro")
            self.assertEqual(len(stubs["pro"].created), 1)
            self.assertEqual(len(stubs["ultra"].created), 0)

            # Second trigger within 4h is gated by cooldown
            mini_cd = trigger_mini_observer(store, opts={"now_ts": base_ts + 1800}, client_factory=cf)
            self.assertTrue(mini_cd["skipped"])
            self.assertEqual(mini_cd["reason"], "mini_observer_cooldown_4h")

            # Mark mini-observer TURN_COMPLETED with ESCALATE -> wakes L3 neon on ultra!
            tid = mini["task_id"]
            rec = store.get_task(tid)
            stubs["pro"].leases[rec["lease_id"]]["status"] = "TURN_COMPLETED"
            poll = poll_mini_observer_and_escalate(store, opts={"now_ts": base_ts + 60}, client_factory=cf)
            self.assertTrue(poll["escalated"])
            self.assertEqual(poll["verdict"], "ESCALATE")
            self.assertTrue(poll["l3"]["triggered"])
            self.assertEqual(poll["l3"]["model"], DEFAULT_L3_MODEL)
            self.assertEqual(poll["l3"]["account"], "ultra")
            self.assertIn("l25_escalate", poll["l3"]["trigger"])

            # Verify L3 stays dormant when L2.5 returns ALL_CLEAR
            (root / "missions.json").write_text(
                json.dumps({"missions": [
                    {"id": "VNEXT-01", "status": "DONE", "attempts": 1},
                    {"id": "VNEXT-02", "status": "DONE", "attempts": 1},
                ]}),
                encoding="utf-8",
            )
            stubs["pro"].response = "ALL_CLEAR"
            later_ts = base_ts + MINI_OBSERVER_INTERVAL_SEC + 120
            mini2 = trigger_mini_observer(store, opts={"now_ts": later_ts}, client_factory=cf)
            self.assertTrue(mini2["triggered"])
            rec2 = store.get_task(mini2["task_id"])
            stubs["pro"].leases[rec2["lease_id"]]["status"] = "TURN_COMPLETED"
            ultra_before = len(stubs["ultra"].created)
            poll2 = poll_mini_observer_and_escalate(store, opts={"now_ts": later_ts + 30}, client_factory=cf)
            self.assertEqual(poll2["verdict"], "ALL_CLEAR")
            self.assertFalse(poll2["escalated"])
            self.assertEqual(len(stubs["ultra"].created), ultra_before)

    def test_patrol_l05_sentinel_wakes_l3_neon(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro", "ultra"))
            # Ultra has idle expiring quota (mins=60 <= 120, current_pct=15 < 30, active_leases=0)
            (root / "accounts" / "ultra" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "active_leases": 0, "usage": {"current_pct": 15.0, "current_reset": "in 60m"}}),
                encoding="utf-8",
            )
            (root / "missions.json").write_text(
                json.dumps({"config": {"enabled": False}, "missions": [{"id": "M-DEMAND", "status": "PENDING", "repo": str(root)}]}),
                encoding="utf-8",
            )
            (root / META_STATE_FILE).write_text(
                json.dumps({"enabled": True, "max_runs": 10, "runs_completed": 0, "reactive_cooldown_sec": 0, "last_run_ts": 0}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "ultra": _AcctStub("ultra")}
            cf = _FakeClient(stubs)
            pat = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertTrue(pat["sentinel"]["triggered"])
            self.assertIn("idle_expiring_quota", pat["sentinel"]["reasons"])
            self.assertTrue(pat["reactive_meta"]["triggered"])
            self.assertEqual(pat["reactive_meta"]["model"], "neon")
            self.assertEqual(pat["reactive_meta"]["account"], "ultra")
            self.assertIn("l05_sentinel:idle_expiring_quota", pat["reactive_meta"]["trigger"])


if __name__ == "__main__":
    unittest.main()
