import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    WakeTrigger,
    account_from_dict,
    derive_lock_key,
    evaluate_commander_wake_gate,
    evaluate_wake_triggers,
    locks_conflict,
    mission_from_dict,
    normalize_repo_key,
    plan_dispatch,
    resolve_ready_missions,
    select_account_and_model,
    topological_order,
    validate_dag,
)


class DagDependencyAndCycleTest(unittest.TestCase):
    def test_linear_and_diamond_dependency_resolution(self):
        nodes = [
            MissionNode(id="A", priority=10, status="DONE"),
            MissionNode(id="B", priority=20, depends_on=("A",)),
            MissionNode(id="C", priority=15, depends_on=("A",)),
            MissionNode(id="D", priority=5, depends_on=("B", "C")),
        ]
        ready, skipped = resolve_ready_missions(nodes)
        self.assertEqual([n.id for n in ready], ["C", "B"])
        self.assertEqual([(s.mission_id, s.reason) for s in skipped], [("D", "waiting_dependency")])
        self.assertEqual(topological_order(nodes), ["A", "C", "B", "D"])

    def test_critical_path_fanout_breaks_priority_ties(self):
        nodes = [
            MissionNode(id="M_LEAF", priority=10),
            MissionNode(id="M_ROOT", priority=10),
            MissionNode(id="M_CHILD1", priority=20, depends_on=("M_ROOT",)),
            MissionNode(id="M_CHILD2", priority=30, depends_on=("M_ROOT",)),
        ]
        ready, _ = resolve_ready_missions(nodes)
        self.assertEqual([n.id for n in ready], ["M_ROOT", "M_LEAF"])

    def test_failed_upstream_blocks_downstream(self):
        nodes = [
            MissionNode(id="A", status="FAILED"),
            MissionNode(id="B", depends_on=("A",)),
        ]
        ready, skipped = resolve_ready_missions(nodes)
        self.assertEqual(ready, [])
        self.assertEqual([(s.mission_id, s.reason) for s in skipped], [("B", "dependency_failed")])

    def test_cycle_detection_and_acyclic_branch_progress(self):
        nodes = [
            MissionNode(id="C1", repo="~/repo-c1", depends_on=("C2",)),
            MissionNode(id="C2", repo="~/repo-c2", depends_on=("C3",)),
            MissionNode(id="C3", repo="~/repo-c3", depends_on=("C1",)),
            MissionNode(id="SELF", repo="~/repo-s", depends_on=("SELF",)),
            MissionNode(id="OK", priority=10, repo="~/repo-ok"),
        ]
        cycles, missing = validate_dag(nodes)
        self.assertEqual(missing, {})
        self.assertIn(("C1", "C2", "C3"), cycles)
        self.assertIn(("SELF",), cycles)
        with self.assertRaises(ValueError):
            topological_order(nodes)

        ready, skipped = resolve_ready_missions(nodes)
        self.assertEqual([n.id for n in ready], ["OK"])
        skip_map = {s.mission_id: s.reason for s in skipped}
        self.assertEqual(skip_map["C1"], "cycle_detected")
        self.assertEqual(skip_map["SELF"], "cycle_detected")

    def test_missing_dependency_detected(self):
        nodes = [MissionNode(id="X", depends_on=("GHOST",))]
        cycles, missing = validate_dag(nodes)
        self.assertEqual(cycles, [])
        self.assertEqual(missing, {"X": ("GHOST",)})
        ready, skipped = resolve_ready_missions(nodes)
        self.assertEqual(ready, [])
        self.assertEqual([(s.mission_id, s.reason) for s in skipped], [("X", "missing_dependency")])


class RepoWorktreeMutexLockTest(unittest.TestCase):
    def test_lock_key_derivation_and_conflicts(self):
        whole = derive_lock_key(MissionNode(id="M1", repo="~/projects/repo-a/"))
        scoped_a = derive_lock_key(MissionNode(id="M2", repo="~/projects/repo-a", lock_scope="arch-01"))
        scoped_b = derive_lock_key(MissionNode(id="M3", repo="~/projects/repo-a", lock_scope="meta-03"))
        wt_1 = derive_lock_key(MissionNode(id="M4", repo="~/projects/repo-a", worktree="/tmp/wt-1"))
        wt_2 = derive_lock_key(MissionNode(id="M5", repo="~/projects/repo-a", worktree="/tmp/wt-2"))
        ro = derive_lock_key(MissionNode(id="M6", repo="~/projects/repo-a", read_only=True))

        self.assertEqual(normalize_repo_key("~/projects/repo-a/"), "~/projects/repo-a")
        self.assertEqual(ro, "")
        self.assertTrue(locks_conflict(whole, whole))
        self.assertTrue(locks_conflict(whole, scoped_a))
        self.assertTrue(locks_conflict(scoped_a, whole))
        self.assertFalse(locks_conflict(scoped_a, scoped_b))
        self.assertFalse(locks_conflict(wt_1, wt_2))
        self.assertFalse(locks_conflict(wt_1, whole))
        self.assertFalse(locks_conflict(ro, whole))

    def test_same_repo_serialized_while_worktrees_and_scopes_parallelize(self):
        missions = [
            MissionNode(id="RUN", status="IN_PROGRESS", repo="~/repo-a", lock_scope="meta-03"),
            MissionNode(id="BLOCKED_WHOLE", priority=5, repo="~/repo-a"),
            MissionNode(id="DISJOINT_SCOPE", priority=10, repo="~/repo-a", lock_scope="arch-01"),
            MissionNode(id="ISOLATED_WT", priority=15, repo="~/repo-a", worktree="/tmp/wt-arch02"),
        ]
        accounts = [AccountBudget(name="pro", active_leases=1), AccountBudget(name="pro01")]
        plan = plan_dispatch(missions, accounts, BudgetPolicy(target_concurrency=3))
        self.assertEqual([d.mission_id for d in plan.dispatches], ["DISJOINT_SCOPE", "ISOLATED_WT"])
        self.assertEqual(plan.projected_concurrency, 3)
        skip_map = {s.mission_id: s.reason for s in plan.skipped}
        self.assertEqual(skip_map["BLOCKED_WHOLE"], "lock_conflict")

    def test_vnext05_disjoint_lock_scope_and_worktree_true_dispatch_concurrently(self):
        m_ext = mission_from_dict({
            "id": "M_EXT",
            "priority": 10,
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "lock_scope": "extension/",
            "worktree": True,
            "model": "helium",
        })
        m_task = mission_from_dict({
            "id": "M_TASK",
            "priority": 12,
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "lock_scope": "task/",
            "worktree": True,
            "model": "helium",
        })
        self.assertNotEqual(derive_lock_key(m_ext), derive_lock_key(m_task))
        self.assertFalse(locks_conflict(derive_lock_key(m_ext), derive_lock_key(m_task)))

        # Path normalization & overlap on shared checkout (without worktree)
        ext_dir = derive_lock_key(MissionNode(id="A", repo="~/repo", lock_scope="extension/"))
        ext_file = derive_lock_key(MissionNode(id="B", repo="~/repo", lock_scope="extension/bg_warm.js"))
        docs_dir = derive_lock_key(MissionNode(id="C", repo="~/repo", lock_scope="docs/"))
        none_a = derive_lock_key(MissionNode(id="D", repo="~/repo", lock_scope="none"))
        none_b = derive_lock_key(MissionNode(id="E", repo="~/repo", lock_scope="NONE"))
        self.assertTrue(locks_conflict(ext_dir, ext_file))
        self.assertFalse(locks_conflict(ext_dir, docs_dir))
        self.assertEqual(none_a, "")
        self.assertFalse(locks_conflict(none_a, none_b))
        self.assertFalse(locks_conflict(none_a, ext_dir))

        accounts = [
            AccountBudget(name="pro", current_pct=20.0, weekly_pct=30.0),
            AccountBudget(name="pro01", current_pct=25.0, weekly_pct=30.0),
        ]
        plan = plan_dispatch([m_ext, m_task], accounts, BudgetPolicy(target_concurrency=3))
        self.assertEqual([d.mission_id for d in plan.dispatches], ["M_EXT", "M_TASK"])
        self.assertEqual(plan.projected_concurrency, 2)
        self.assertEqual(len({d.account for d in plan.dispatches}), 2)


class QuotaBudgeterTest(unittest.TestCase):
    def test_excludes_offline_halted_full_and_hard_weekly(self):
        node = MissionNode(id="M1", model="neon")
        accounts = [
            AccountBudget(name="off", running=False),
            AccountBudget(name="cap", auth_state="CAPTCHA_HALT"),
            AccountBudget(name="full", active_leases=5, max_leases=5),
            AccountBudget(name="hard_wk", weekly_pct=98.5),
            AccountBudget(name="healthy", current_pct=20.0, weekly_pct=30.0),
        ]
        choice = select_account_and_model(node, accounts)
        self.assertEqual(choice, ("healthy", "neon", False))

    def test_no_downshift_under_pressure_and_model_fidelity(self):
        # ADR-010: neon stays neon under 5h/weekly quota pressure (no silent downshift)
        accounts = [AccountBudget(name="pro", current_pct=68.0, weekly_pct=80.0)]
        choice = select_account_and_model(MissionNode(id="M1", model="neon"), accounts)
        self.assertEqual(choice, ("pro", "neon", False))

        pinned = select_account_and_model(MissionNode(id="M2", model="neon", pin_model=True), accounts)
        self.assertEqual(pinned, ("pro", "neon", False))

    def test_reset_window_aware_expiring_5h_and_weekly_headroom_preferred(self):
        # Expiring 5h window with safe headroom beats cooler non-expiring account
        pro_5h = AccountBudget(name="pro", current_pct=40.0, mins_to_5h_reset=35.0, weekly_pct=20.0)
        pro01_far = AccountBudget(name="pro01", current_pct=15.0, mins_to_5h_reset=240.0, weekly_pct=20.0)
        plan = plan_dispatch([MissionNode(id="M_5H", model="neon")], [pro01_far, pro_5h])
        self.assertEqual(plan.dispatches[0].account, "pro")
        self.assertEqual(plan.dispatches[0].model, "neon")
        self.assertEqual(plan.dispatches[0].reason, "expiring_5h_window")

        # Expiring 5h window WITHOUT safe headroom (92 + 12 > 100) does NOT win over cooler account
        pro_full = AccountBudget(name="pro", current_pct=92.0, mins_to_5h_reset=20.0)
        self.assertEqual(select_account_and_model(MissionNode(id="M_SAFE", model="neon"), [pro_full, pro01_far]), ("pro01", "neon", False))

        # Expiring weekly window preference preserved
        pro_wk = AccountBudget(name="pro", current_pct=10.0, weekly_pct=66.0, weekly_reset_imminent=True)
        pro01_wk = AccountBudget(name="pro01", current_pct=10.0, weekly_pct=3.0, weekly_reset_imminent=False)
        self.assertEqual(select_account_and_model(MissionNode(id="M_WK", model="neon"), [pro01_wk, pro_wk]), ("pro", "neon", False))

    def test_in_flight_model_weighted_burn_reservation(self):
        # pro has 78% + 1 in-flight neon (12%) = 90% projected -> another neon (90+12=102>100) cannot fit
        pro_busy = AccountBudget(name="pro", current_pct=78.0, in_flight_models=("neon",), mins_to_5h_reset=120.0)
        pro01_cool = AccountBudget(name="pro01", current_pct=20.0, mins_to_5h_reset=200.0)
        self.assertEqual(select_account_and_model(MissionNode(id="M_NEON", model="neon"), [pro_busy, pro01_cool]), ("pro01", "neon", False))
        # When only pro_busy exists, neon defers, while lighter helium (90+6=96<=100) still fits
        self.assertIsNone(select_account_and_model(MissionNode(id="M_NEON2", model="neon"), [pro_busy]))
        self.assertEqual(select_account_and_model(MissionNode(id="M_HE", model="helium"), [pro_busy]), ("pro", "helium", False))

        # Custom ROI-derived per-model cost (neon=25%) sizes 60% account to 1 slot (floor((95-60)/25)=1), preventing double-admitting neon
        pol = BudgetPolicy(target_concurrency=3, max_concurrency=3, model_5h_costs=(("helium", 6.0), ("neon", 25.0)))
        acct = AccountBudget(name="pro", current_pct=60.0, mins_to_5h_reset=150.0)
        plan = plan_dispatch(
            [MissionNode(id="M1", priority=10, repo="~/r1", model="neon"), MissionNode(id="M2", priority=20, repo="~/r2", model="neon")],
            [acct],
            policy=pol,
            now_ts=1798282000.0,
        )
        self.assertEqual([d.mission_id for d in plan.dispatches], ["M1"])
        self.assertEqual(plan.skipped[0].mission_id, "M2")
        self.assertEqual(plan.skipped[0].reason, "concurrency_cap_reached")

        # When 1 neon (25%) is already in-flight on 60% account (projected 85%), a second neon (85+25=110>100) defers with DEFERRED_QUOTA_WAIT
        acct_in_flight = AccountBudget(name="pro", current_pct=60.0, in_flight_models=("neon",), mins_to_5h_reset=150.0)
        defer_plan = plan_dispatch(
            [MissionNode(id="M2", priority=20, repo="~/r2", model="neon")],
            [acct_in_flight],
            policy=pol,
            now_ts=1798282000.0,
        )
        self.assertEqual(defer_plan.dispatches, ())
        self.assertEqual(defer_plan.skipped[0].mission_id, "M2")
        self.assertEqual(defer_plan.skipped[0].reason, "DEFERRED_QUOTA_WAIT")
        self.assertTrue(defer_plan.skipped[0].next_refresh_at.endswith("Z"))

    def test_cooldown_failover_and_deferred_quota_wait_post_refresh(self):
        now_ts = 1798282000.0
        pro = AccountBudget(name="pro", cooldown_models=("neon",), cooldown_until=(("neon", now_ts + 1200),))
        pro01 = AccountBudget(name="pro01", current_pct=15.0)
        self.assertEqual(select_account_and_model(MissionNode(id="M1", model="neon"), [pro, pro01]), ("pro01", "neon", False))

        # When only cooled-down neon account exists, defer with DEFERRED_QUOTA_WAIT instead of downshifting
        self.assertIsNone(select_account_and_model(MissionNode(id="M2", model="neon"), [pro]))
        deferred_plan = plan_dispatch([MissionNode(id="M2", model="neon")], [pro], now_ts=now_ts)
        self.assertEqual(deferred_plan.dispatches, ())
        self.assertEqual(deferred_plan.skipped[0].reason, "DEFERRED_QUOTA_WAIT")
        self.assertTrue(deferred_plan.skipped[0].next_refresh_at.endswith("Z"))
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in deferred_plan.wake_events})

        # Post-refresh (cooldown cleared / 5h reset): dispatches immediately with original fixed neon model
        pro_refreshed = AccountBudget(name="pro", current_pct=0.0, mins_to_5h_reset=295.0)
        after_plan = plan_dispatch([MissionNode(id="M2", model="neon")], [pro_refreshed], now_ts=now_ts + 1201)
        self.assertEqual(len(after_plan.dispatches), 1)
        self.assertEqual((after_plan.dispatches[0].account, after_plan.dispatches[0].model, after_plan.dispatches[0].downshifted), ("pro", "neon", False))

    def test_fresh_chrome_5h_pct_overrides_stale_local_turns_5h_cap(self):
        # Live W3-01 regression: pro01 reset to 5% 5h / 6% wk with turns_5h=47 beats hot pro at 100% 5h
        pro = AccountBudget(name="pro", turns_5h=31, current_pct=100.0, weekly_pct=71.0, weekly_reset_imminent=True)
        pro01 = AccountBudget(name="pro01", turns_5h=47, current_pct=5.0, weekly_pct=6.0, usage_fresh=True)
        choice = select_account_and_model(MissionNode(id="DDZ-03", model="neon"), [pro, pro01])
        self.assertEqual(choice, ("pro01", "neon", False))

        # Unavailable/stale usage or current_pct >= soft_5h_pct falls back to local turns_5h cap
        stale = AccountBudget(name="stale", turns_5h=45, current_pct=5.0, usage_fresh=False)
        no_usage = AccountBudget(name="no_usage", turns_5h=45, current_pct=None)
        hot_over = AccountBudget(name="hot_over", turns_5h=45, current_pct=85.0, usage_fresh=True)
        self.assertIsNone(select_account_and_model(MissionNode(id="M1", model="neon"), [stale, no_usage, hot_over]))

        # account_from_dict defaults usage_fresh=True when current_pct is present, False when absent
        self.assertTrue(account_from_dict({"name": "a", "usage": {"current_pct": 5}}).usage_fresh)
        self.assertFalse(account_from_dict({"name": "b", "usage": {}}).usage_fresh)


class ConcurrencyAndWakeTriggersTest(unittest.TestCase):
    def test_two_to_three_x_concurrency_selection_and_load_balancing(self):
        missions = [
            MissionNode(id="M1", priority=10, repo="~/repo-1"),
            MissionNode(id="M2", priority=20, repo="~/repo-2"),
            MissionNode(id="M3", priority=30, repo="~/repo-3"),
            MissionNode(id="M4", priority=40, repo="~/repo-4"),
        ]
        accounts = [
            AccountBudget(name="pro", current_pct=10.0, active_leases=0, turns_5h=5),
            AccountBudget(name="pro01", current_pct=10.0, active_leases=0, turns_5h=5),
        ]
        plan = plan_dispatch(missions, accounts, BudgetPolicy(target_concurrency=3, max_concurrency=3))
        self.assertEqual([d.mission_id for d in plan.dispatches], ["M1", "M2", "M3"])
        self.assertEqual(plan.projected_concurrency, 3)
        assigned_accounts = [d.account for d in plan.dispatches]
        self.assertIn("pro", assigned_accounts)
        self.assertIn("pro01", assigned_accounts)
        self.assertEqual([(s.mission_id, s.reason) for s in plan.skipped], [("M4", "concurrency_cap_reached")])
        self.assertEqual(plan.wake_events, ())

    def test_exact_four_wake_triggers_and_silence_on_healthy_dispatch(self):
        self.assertEqual(len(WakeTrigger), 4)
        self.assertEqual(
            {t.value for t in WakeTrigger},
            {
                "dag_decomposition",
                "anti_laziness_verification",
                "deadlock_exception",
                "paradigm_rfc_reflection",
            },
        )
        nodes = [
            MissionNode(id="EPIC", status="PENDING", needs_decomposition=True),
            MissionNode(id="DONE_CAND", status="VERIFY_PENDING"),
            MissionNode(id="STUCK", status="HALTED"),
        ]
        eff = {"samples": 10, "avg_concurrency": 0.91, "idle_ratio": 0.59, "efficiency_alert": True}
        events = evaluate_wake_triggers(nodes, cycles=[], missing_deps={}, efficiency=eff)
        by_trigger = {e.trigger: e for e in events}
        self.assertEqual(set(by_trigger.keys()), set(WakeTrigger))
        self.assertEqual(by_trigger[WakeTrigger.DAG_DECOMPOSITION].mission_ids, ("EPIC",))
        self.assertEqual(by_trigger[WakeTrigger.ANTI_LAZINESS_VERIFICATION].mission_ids, ("DONE_CAND",))
        self.assertEqual(by_trigger[WakeTrigger.DEADLOCK_EXCEPTION].mission_ids, ("STUCK",))
        self.assertEqual(by_trigger[WakeTrigger.PARADIGM_RFC_REFLECTION].recommended_model, "helium")

    def test_paradigm_rfc_reflection_gated_on_runnable_demand(self):
        done_nodes = [MissionNode(id=f"M{i}", status="DONE") for i in range(1, 37)]
        stale_alert = {"samples": 45, "avg_concurrency": 0.91, "idle_ratio": 0.59, "efficiency_alert": True}
        events_drained = evaluate_wake_triggers(done_nodes, cycles=[], missing_deps={}, efficiency=stale_alert)
        self.assertNotIn(WakeTrigger.PARADIGM_RFC_REFLECTION, {e.trigger for e in events_drained})

        pending_nodes = [MissionNode(id="ARCH-06", status="PENDING")]
        quiescent_eff = {"samples": 10, "demand_samples": 0, "avg_concurrency": 0.5, "idle_ratio": 0.8, "quiescent": True, "efficiency_alert": True}
        events_quiescent = evaluate_wake_triggers(pending_nodes, cycles=[], missing_deps={}, efficiency=quiescent_eff)
        self.assertNotIn(WakeTrigger.PARADIGM_RFC_REFLECTION, {e.trigger for e in events_quiescent})

        starved_eff = {"samples": 10, "demand_samples": 5, "demand_avg_concurrency": 0.4, "demand_idle_ratio": 0.6, "quiescent": False, "efficiency_alert": False}
        events_starved = evaluate_wake_triggers(pending_nodes, cycles=[], missing_deps={}, efficiency=starved_eff)
        self.assertIn(WakeTrigger.PARADIGM_RFC_REFLECTION, {e.trigger for e in events_starved})

    def test_dict_adapters_and_determinism(self):
        m = mission_from_dict({
            "id": "ARCH-01",
            "priority": 8,
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "depends_on": ["META-01"],
            "lock_scope": "arch-01",
        })
        a = account_from_dict({
            "name": "pro",
            "running": True,
            "auth_state": "OK",
            "active_leases": 1,
            "turns_5h": 17,
            "usage": {"current_pct": 0, "weekly_pct": 66},
            "weekly_reset_imminent": True,
        })
        self.assertEqual(m.depends_on, ("META-01",))
        self.assertEqual(a.current_pct, 0.0)
        self.assertEqual(a.weekly_pct, 66.0)

        done_dep = MissionNode(id="META-01", status="DONE")
        p1 = plan_dispatch([done_dep, m], [a])
        p2 = plan_dispatch([done_dep, m], [a])
        self.assertEqual(p1, p2)
        self.assertEqual([d.mission_id for d in p1.dispatches], ["ARCH-01"])

    def test_event_only_commander_wake_gate_triggers_and_healthy_silence(self):
        # Run #14 healthy kernel: active IN_PROGRESS + serialized PENDING, fresh dispatcher -> silent
        healthy = [
            MissionNode(id="ARCH-07", status="IN_PROGRESS", repo="~/repo-a"),
            MissionNode(id="META-07", status="PENDING", repo="~/repo-a"),
        ]
        self.assertEqual(
            evaluate_commander_wake_gate(
                healthy,
                {"missions_configured": True, "dispatcher_stale": False, "pacing_state": "normal", "deferred_count": 0},
            ),
            (),
        )
        # Ready PENDING waiting for healthy 2m dispatcher -> silent
        ready_only = [MissionNode(id="M1", status="PENDING", repo="~/repo-a")]
        self.assertEqual(evaluate_commander_wake_gate(ready_only, {"missions_configured": True, "dispatcher_stale": False}), ())
        # Partial quota deferral while another worker is actively running -> silent
        self.assertEqual(
            evaluate_commander_wake_gate(healthy, {"missions_configured": True, "pacing_state": "paced", "deferred_count": 1}),
            (),
        )
        # Unconfigured missions.json -> silent
        self.assertEqual(evaluate_commander_wake_gate([], {"missions_configured": False}), ())

        # Trigger 1: unhandled halt / deadlock / cycle / exhausted retries / orphaned halted lease
        self.assertEqual(evaluate_commander_wake_gate([MissionNode(id="H1", status="HALTED")]), ("unhandled_halt_or_deadlock",))
        self.assertEqual(
            evaluate_commander_wake_gate([MissionNode(id="C1", depends_on=("C2",)), MissionNode(id="C2", depends_on=("C1",))]),
            ("unhandled_halt_or_deadlock",),
        )
        self.assertEqual(
            evaluate_commander_wake_gate([MissionNode(id="EX", status="PENDING", attempts=3, max_attempts=3)]),
            ("unhandled_halt_or_deadlock",),
        )
        self.assertEqual(
            evaluate_commander_wake_gate(healthy, {"missions_configured": True, "orphaned_halted_leases": 1}),
            ("unhandled_halt_or_deadlock",),
        )

        # Trigger 2: empty queue refill when all missions are DONE
        self.assertEqual(
            evaluate_commander_wake_gate([MissionNode(id="D1", status="DONE")], {"missions_configured": True}),
            ("empty_queue_refill",),
        )

        # Trigger 3: quota deferral escalation (deferred pacing, zero active with deferrals, or live quota alert)
        self.assertEqual(
            evaluate_commander_wake_gate(ready_only, {"missions_configured": True, "pacing_state": "deferred", "deferred_count": 1}),
            ("quota_deferral_escalation",),
        )
        self.assertEqual(
            evaluate_commander_wake_gate(ready_only, {"missions_configured": True, "pacing_state": "tight", "deferred_count": 1}),
            ("quota_deferral_escalation",),
        )
        self.assertEqual(
            evaluate_commander_wake_gate(healthy, {"missions_configured": True, "quota_alerts": 1}),
            ("quota_deferral_escalation",),
        )

        # Trigger 4: stale dispatcher when gtask-dispatcher.timer is down
        self.assertEqual(
            evaluate_commander_wake_gate(ready_only, {"missions_configured": True, "dispatcher_stale": True}),
            ("dispatcher_stale",),
        )


    def test_control_plane_lease_does_not_flip_paced_to_tight(self):
        from task.dag_kernel import (
            compute_control_in_flight_burn,
            compute_in_flight_burn,
            compute_pacing_state,
            compute_projected_5h_pct,
            compute_worker_in_flight_burn,
            compute_worker_projected_5h_pct,
        )
        from task.quota import classify_account_leases, is_control_plane_role
        from task.router import build_account_budget, summarize_account_quota

        for role in ("meta_audit", "critic", "exception_wake", "commander", "brain:deadlock_exception"):
            self.assertTrue(is_control_plane_role(role))
        for role in ("worker", "", "manual"):
            self.assertFalse(is_control_plane_role(role))

        tasks = [
            {"status": "ACTIVE", "account": "pro01", "model": "neon", "role": "worker"},
            {"status": "ACTIVE", "account": "pro01", "model": "neon", "role": "worker"},
            {"status": "ACTIVE", "account": "pro01", "model": "helium", "role": "meta_audit"},
            {"status": "COMPLETED", "account": "pro01", "model": "helium", "role": "critic"},
        ]
        classified = classify_account_leases(tasks)
        self.assertEqual(classified["pro01"]["active_worker_leases"], 2)
        self.assertEqual(classified["pro01"]["active_control_leases"], 1)
        self.assertEqual(classified["pro01"]["worker_models"], ("neon", "neon"))
        self.assertEqual(classified["pro01"]["control_models"], ("helium",))

        policy = BudgetPolicy(
            target_concurrency=3,
            max_concurrency=3,
            model_5h_costs=(("neon", 11.605), ("helium", 6.07), ("carbon", 18.0)),
        )
        snap = {
            "name": "pro01",
            "running": True,
            "auth_state": "OK",
            "active_leases": 3,
            "free_slots": 2,
            "usage": {"current_pct": 58.0},
            "quota": {"turns_5h": {"total": 10}, "cooldowns": []},
        }
        acct = build_account_budget(snap, in_flight_meta=classified["pro01"])
        self.assertEqual(acct.worker_leases, 2)
        self.assertEqual(acct.active_control_leases, 1)
        self.assertAlmostEqual(compute_in_flight_burn(acct, policy), 29.28, places=2)
        self.assertAlmostEqual(compute_control_in_flight_burn(acct, policy), 6.07, places=2)
        self.assertAlmostEqual(compute_worker_in_flight_burn(acct, policy), 23.21, places=2)
        self.assertAlmostEqual(compute_projected_5h_pct(acct, policy), 87.28, places=2)
        self.assertAlmostEqual(compute_worker_projected_5h_pct(acct, policy), 81.21, places=2)

        pacing = compute_pacing_state([acct], policy)
        self.assertEqual(pacing.state, "paced")
        self.assertEqual(pacing.effective_concurrency, 2)

        summary = summarize_account_quota(acct, policy)
        self.assertEqual(summary["active_worker_leases"], 2)
        self.assertEqual(summary["active_control_leases"], 1)
        self.assertAlmostEqual(summary["worker_projected_5h_pct"], 81.21, places=2)
        self.assertAlmostEqual(summary["control_in_flight_burn_pct"], 6.07, places=2)

        # Hard 5h exhaustion cap remains honest even when caused by total burn
        near_hard = build_account_budget(
            dict(snap, usage={"current_pct": 66.0}),
            in_flight_meta=classified["pro01"],
        )
        self.assertGreaterEqual(compute_projected_5h_pct(near_hard, policy), 95.0)
        hard_pacing = compute_pacing_state([near_hard], policy)
        self.assertEqual(hard_pacing.state, "deferred")
        self.assertEqual(hard_pacing.effective_concurrency, 0)


if __name__ == "__main__":
    unittest.main()
