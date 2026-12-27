"""NORN-39 TDD tests: Control-Plane P0 Fast Lane (with Soak-abort) + Attention Firewall."""

import json
import pathlib
import tempfile
import time
import unittest

from unittest import mock

from task import critic_fanout, dag_kernel, dispatcher, meta_audit, meta_efficacy, patrol
from task.dag_kernel import AccountBudget, BudgetPolicy, MissionNode, mission_from_dict, plan_dispatch, resolve_ready_missions
from task.mission import DEFAULT_MISSIONS_FILE, _apply_needs_merge_state, _cmd_mission_add, read_missions
from task.store import TaskError, TaskStore


class TestNorn39P0WhitelistAndSoakAbort(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.mpath = self.root / DEFAULT_MISSIONS_FILE
        self.mpath.write_text(
            json.dumps({"config": {"enabled": True, "target_concurrency": 2}, "missions": [], "done_ids": []}),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_p0_whitelist_exported_and_strictly_gates_control_plane_signals(self):
        expected = {
            "verify_pending_critic_deadlock",
            "deadlock_exception",
            "dispatch_stalled",
            "needs_merge_integration_loop",
            "patrol_exception",
            "bridge_ws_disconnected",
        }
        self.assertEqual(set(meta_efficacy.P0_CONTROL_PLANE_SIGNALS), expected)
        self.assertEqual(meta_audit.P0_CONTROL_PLANE_SIGNALS, meta_efficacy.P0_CONTROL_PLANE_SIGNALS)

        # Whitelisted signals qualify
        self.assertTrue(meta_efficacy.is_p0_control_plane_signal("verify_pending_critic_deadlock"))
        self.assertTrue(meta_efficacy.is_p0_control_plane_signal("patrol_exception"))
        self.assertTrue(
            meta_efficacy.is_p0_control_plane_signal({"signal": "deadlock_exception", "repeat_count": 2})
        )
        self.assertTrue(
            meta_efficacy.is_p0_control_plane_signal({"signal": "dispatch_stalled", "repeat_count": 3})
        )
        self.assertTrue(
            meta_efficacy.is_p0_control_plane_signal(
                {"signal": "needs_merge_integration_loop", "repeat_count": 2, "reason": "cherry_pick_conflict"}
            )
        )
        self.assertTrue(
            meta_efficacy.is_p0_control_plane_signal(
                {"signal": "bridge_ws_disconnected", "persistent": True, "repeat_count": 2}
            )
        )

        # Non-whitelisted, single-occurrence, or human-authority signals do NOT qualify
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("efficiency_alert"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("silent_friction_detected"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("prompt_bloat"))
        self.assertFalse(
            meta_efficacy.is_p0_control_plane_signal({"signal": "deadlock_exception", "repeat_count": 1})
        )
        self.assertFalse(
            meta_efficacy.is_p0_control_plane_signal({"signal": "bridge_ws_disconnected", "repeat_count": 1, "persistent": False})
        )
        self.assertFalse(
            meta_efficacy.is_p0_control_plane_signal(
                {"signal": "needs_merge_integration_loop", "repeat_count": 3, "reason": "guarded_harness_files_touched"}
            )
        )
        self.assertFalse(
            meta_efficacy.is_p0_control_plane_signal(
                {"signal": "needs_merge_integration_loop", "repeat_count": 3, "reason": "AUTH_REQUIRED"}
            )
        )
        # Fail-closed: omitted repeat_count/count on repeated signals and omitted persistent/count on bridge_ws_disconnected
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("deadlock_exception"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal({"signal": "deadlock_exception"}))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("dispatch_stalled"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal({"signal": "dispatch_stalled"}))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("needs_merge_integration_loop"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal({"signal": "needs_merge_integration_loop", "reason": "cherry_pick_conflict"}))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal("bridge_ws_disconnected"))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal({"signal": "bridge_ws_disconnected"}))
        self.assertFalse(meta_efficacy.is_p0_control_plane_signal({"signal": "bridge_ws_disconnected", "count": 1}))
        self.assertTrue(meta_efficacy.is_p0_control_plane_signal({"signal": "bridge_ws_disconnected", "persistent": True}))
        self.assertTrue(meta_efficacy.is_p0_control_plane_signal({"signal": "bridge_ws_disconnected", "count": 2}))

    def test_enqueue_p0_assigns_p1_forbids_run_at_and_downgrades_non_whitelisted(self):
        # Non-whitelisted L3 finding requesting severity="P0" is downgraded to regular P20
        non_p0 = meta_efficacy.enqueue_or_enrich_infra_finding(
            self.root,
            {
                "id": "META-L3-01",
                "title": "Minor prompt tuning",
                "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                "severity": "P0",
                "p0_signal": "efficiency_alert",
                "priority": 5,
            },
        )
        self.assertEqual(non_p0["action"], "enqueued")
        self.assertNotEqual(non_p0["mission"].get("severity"), "P0")
        self.assertGreaterEqual(non_p0["mission"]["priority"], 20)

        # Whitelisted P0 with run_at is rejected
        with self.assertRaises(TaskError) as ctx:
            meta_efficacy.enqueue_or_enrich_infra_finding(
                self.root,
                {
                    "id": "META-P0-BAD",
                    "title": "P0 with delay",
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "severity": "P0",
                    "p0_signal": "verify_pending_critic_deadlock",
                    "run_at": "2030-01-01T00:00:00Z",
                },
            )
        self.assertEqual(ctx.exception.code, "ERR_P0_RUN_AT_FORBIDDEN")

        # Direct _cmd_mission_add also forbids run_at on severity="P0"
        with self.assertRaises(TaskError) as ctx2:
            _cmd_mission_add(
                self.mpath,
                {
                    "id": "META-P0-DIRECT",
                    "title": "Direct P0 with delay",
                    "priority": 1,
                    "severity": "P0",
                    "run_at": "2030-01-01T00:00:00Z",
                },
            )
        self.assertEqual(ctx2.exception.code, "ERR_P0_RUN_AT_FORBIDDEN")

    def test_p0_single_flight_enriches_active_p0_card_and_triggers_immediate_dispatch(self):
        dispatch_calls = []
        res1 = meta_efficacy.enqueue_or_enrich_infra_finding(
            self.root,
            {
                "id": "META-P0-01",
                "title": "Fix critic deadlock",
                "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                "severity": "P0",
                "p0_signal": "verify_pending_critic_deadlock",
                "priority": 25,
                "evidence": "VERIFY_PENDING stuck > 30m",
            },
            dispatch_fn=lambda: dispatch_calls.append("dispatched") or {"ok": True, "dispatched": [{"mission_id": "META-P0-01"}]},
        )
        self.assertEqual(res1["action"], "enqueued")
        self.assertEqual(res1["mission"]["severity"], "P0")
        self.assertEqual(res1["mission"]["priority"], 1)
        self.assertEqual(res1["mission"].get("max_attempts"), 2)
        self.assertNotIn("run_at", res1["mission"])
        self.assertEqual(len(dispatch_calls), 1)
        self.assertTrue(res1.get("immediate_dispatch", {}).get("ok"))

        # Mark first P0 as IN_PROGRESS to verify single-flight covers IN_PROGRESS too
        doc = read_missions(self.mpath)
        doc["missions"][0]["status"] = "IN_PROGRESS"
        self.mpath.write_text(json.dumps(doc), encoding="utf-8")

        res2 = meta_efficacy.enqueue_or_enrich_infra_finding(
            self.root,
            {
                "id": "META-P0-02",
                "title": "Fix patrol exception",
                "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                "severity": "P0",
                "p0_signal": "patrol_exception",
                "evidence": "patrol crashed on empty snaps",
            },
            dispatch_fn=lambda: dispatch_calls.append("should_not_dispatch"),
        )
        self.assertEqual(res2["action"], "enriched")
        self.assertTrue(res2.get("single_flight"))
        self.assertEqual(res2["enriched_mission_id"], "META-P0-01")
        # Still only 1 active P0 card
        after = read_missions(self.mpath)["missions"]
        p0_cards = [m for m in after if m.get("severity") == "P0"]
        self.assertEqual(len(p0_cards), 1)
        self.assertEqual(len(p0_cards[0].get("l3_evidence") or []), 1)
        self.assertEqual(len(dispatch_calls), 1)

    def test_soak_abort_on_p0_and_fresh_restart_after_p0_merge(self):
        t0 = 1_700_000_000.0
        soak = meta_efficacy.start_observation_soak(self.root, phase="E1", window_sec=7200, now_ts=t0)
        self.assertTrue(soak["active"])
        self.assertEqual(soak["phase"], "E1")
        self.assertEqual(soak["until_ts"], int(t0) + 7200)

        # P0 fires during active E1 soak -> automatically aborts soak, no run_at deferral
        res = meta_efficacy.enqueue_or_enrich_infra_finding(
            self.root,
            {
                "id": "META-P0-SOAK",
                "title": "Unblock patrol exception",
                "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                "severity": "P0",
                "p0_signal": "patrol_exception",
            },
            now_ts=t0 + 600,
        )
        self.assertEqual(res["action"], "enqueued")
        self.assertTrue(res.get("soak_aborted", {}).get("aborted"))
        self.assertNotIn("run_at", res["mission"])

        soak_mid = meta_efficacy.get_observation_soak(self.root, now_ts=t0 + 601)
        self.assertFalse(soak_mid["active"])
        self.assertTrue(soak_mid["pending_restart"])
        self.assertEqual(soak_mid["aborted_by_p0"], "META-P0-SOAK")

        # After P0 hotfix merges cleanly, fresh soak window restarts
        t_merge = t0 + 1800
        restarted = meta_efficacy.restart_observation_soak_after_p0_merge(
            self.root, "META-P0-SOAK", now_ts=t_merge
        )
        self.assertTrue(restarted["restarted"])
        soak_after = meta_efficacy.get_observation_soak(self.root, now_ts=t_merge + 1)
        self.assertTrue(soak_after["active"])
        self.assertFalse(soak_after["pending_restart"])
        self.assertEqual(soak_after["phase"], "E1")
        self.assertEqual(soak_after["until_ts"], int(t_merge) + 7200)
        self.assertEqual(soak_after["restart_count"], 1)


class TestNorn39P0FastLaneAndCircuitBreaker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)
        self.mpath = self.root / DEFAULT_MISSIONS_FILE
        self.mpath.write_text(
            json.dumps({"config": {"enabled": True, "target_concurrency": 2}, "missions": [], "done_ids": []}),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_p0_fast_lane_slot_guaranteed_under_tight_and_paced_quota_pacing(self):
        # Tight pacing: weekly_pct=91 >= soft_weekly_pct(90) -> slot_limit=1, pacing.state="tight", cap=1
        tight_acct = AccountBudget(
            name="a1", running=True, auth_state="OK",
            active_leases=1, active_worker_leases=1, max_leases=5,
            current_pct=40.0, weekly_pct=91.0, usage_fresh=True,
        )
        running_user = mission_from_dict({"id": "USER-1", "priority": 5, "status": "IN_PROGRESS", "repo": "/tmp/app", "worktree": True})
        ready_user = mission_from_dict({"id": "USER-2", "priority": 5, "status": "PENDING", "repo": "/tmp/app2", "worktree": True})
        ready_p0 = mission_from_dict({
            "id": "META-P0-01", "priority": 1, "severity": "P0", "status": "PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "worktree": True, "model": "neon",
        })
        plan = plan_dispatch([running_user, ready_user, ready_p0], [tight_acct], BudgetPolicy(target_concurrency=2, max_concurrency=2))
        self.assertEqual(plan.pacing.state, "tight")
        dispatched_ids = [d.mission_id for d in plan.dispatches]
        self.assertIn("META-P0-01", dispatched_ids)
        self.assertNotIn("USER-2", dispatched_ids)
        skipped_map = {s.mission_id: s.reason for s in plan.skipped}
        self.assertEqual(skipped_map.get("USER-2"), "concurrency_cap_reached")

        # Paced pacing: current_pct=70 -> slot_limit=2, pacing.state="paced", cap=2
        paced_acct = AccountBudget(
            name="a1", running=True, auth_state="OK",
            active_leases=2, active_worker_leases=2, max_leases=5,
            current_pct=70.0, weekly_pct=30.0, usage_fresh=True,
        )
        running_user2 = mission_from_dict({"id": "USER-3", "priority": 5, "status": "IN_PROGRESS", "repo": "/tmp/app3", "worktree": True})
        plan_paced = plan_dispatch(
            [running_user, running_user2, ready_user, ready_p0],
            [paced_acct],
            BudgetPolicy(target_concurrency=3, max_concurrency=3),
        )
        self.assertEqual(plan_paced.pacing.state, "paced")
        self.assertIn("META-P0-01", [d.mission_id for d in plan_paced.dispatches])
        self.assertNotIn("USER-2", [d.mission_id for d in plan_paced.dispatches])

    def test_p0_verify_pending_critic_prioritized_in_wakes_and_fanout(self):
        # Both USER-1 (P1) and META-P0-01 (P1, severity=P0) are VERIFY_PENDING; only 1 account slot available
        user_vp = {
            "id": "AAA-USER-1", "priority": 1, "status": "VERIFY_PENDING",
            "repo": "/tmp/app", "worktree_path": "/tmp/wt-u1", "worktree_branch": "mission/u1",
        }
        p0_vp = {
            "id": "META-P0-01", "priority": 1, "severity": "P0", "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "worktree_path": "/tmp/wt-p0", "worktree_branch": "mission/p0",
        }
        acct = AccountBudget(
            name="a1", running=True, auth_state="OK",
            active_leases=0, active_worker_leases=0, max_leases=1,
            current_pct=20.0, weekly_pct=20.0, usage_fresh=True,
        )
        planned = critic_fanout.plan_critic_fanout([user_vp, p0_vp], [acct], BudgetPolicy())
        dispatched = [p["mission_id"] for p in planned if not p.get("skipped")]
        self.assertEqual(dispatched, ["META-P0-01"])

        # Also check wake_events ordering in dag_kernel
        plan = plan_dispatch([mission_from_dict(user_vp), mission_from_dict(p0_vp)], [acct], BudgetPolicy())
        critic_wakes = [w.mission_ids[0] for w in plan.wake_events if w.trigger == dag_kernel.WakeTrigger.ANTI_LAZINESS_VERIFICATION]
        self.assertEqual(critic_wakes, ["META-P0-01", "AAA-USER-1"])

    def test_p0_two_failure_circuit_breaker_parks_mission(self):
        cfg = dispatcher.DispatcherConfig(dry_run=True)
        m = {
            "id": "META-P0-CB", "priority": 1, "severity": "P0", "status": "IN_PROGRESS",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "attempts": 1, "max_attempts": 2,
        }
        # First failure -> back to PENDING, p0_failures=1
        tr1 = dispatcher._transition_non_running_mission(self.store, m, ("META-P0-CB", "t1", "RELEASED", "crash"), cfg, mock.MagicMock())
        self.assertEqual(tr1["to"], "PENDING")
        self.assertEqual(m["p0_failures"], 1)

        # Second failure -> PARKED_NEEDS_DECISION (circuit breaker tripped)
        m["status"] = "IN_PROGRESS"
        m["attempts"] = 2
        tr2 = dispatcher._transition_non_running_mission(self.store, m, ("META-P0-CB", "t2", "HALTED", "crash2"), cfg, mock.MagicMock())
        self.assertEqual(tr2["to"], "PARKED_NEEDS_DECISION")
        self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")
        self.assertEqual(m["last_halt_reason"], "p0_circuit_breaker_tripped")
        self.assertEqual(m["p0_failures"], 2)

        # resolve_ready_missions also blocks PENDING P0 with attempts >= 2 or p0_failures >= 2
        stuck_p0 = mission_from_dict({
            "id": "META-P0-STUCK", "priority": 1, "severity": "P0", "status": "PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "attempts": 1, "p0_failures": 2, "max_attempts": 3,
        })
        ready, skipped = resolve_ready_missions([stuck_p0])
        self.assertEqual(ready, [])
        self.assertEqual(skipped[0].reason, "p0_circuit_breaker")

        # Integration failure on 1st failure returns P0 to PENDING instead of NEEDS_MERGE
        m_int1 = {
            "id": "META-P0-INT1", "priority": 1, "severity": "P0", "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "attempts": 1, "p0_failures": 0, "needs_verification": True,
        }
        _apply_needs_merge_state(m_int1, {"status": "NEEDS_MERGE", "reason": "branch_not_found"}, "fail1", "2026-12-28T00:00:00Z")
        self.assertEqual(m_int1["status"], "PENDING")
        self.assertEqual(m_int1["p0_failures"], 1)
        self.assertFalse(m_int1["needs_verification"])

        # Integration failure on 2nd failure parks P0 instead of NEEDS_MERGE
        m_int = {
            "id": "META-P0-INT", "priority": 1, "severity": "P0", "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "attempts": 2, "p0_failures": 1,
        }
        _apply_needs_merge_state(m_int, {"status": "NEEDS_MERGE", "reason": "branch_not_found"}, "fail", "2026-12-28T00:00:00Z")
        self.assertEqual(m_int["status"], "PARKED_NEEDS_DECISION")
        self.assertEqual(m_int["last_halt_reason"], "p0_circuit_breaker_tripped")

        # Critic exhaustion on 1st failure returns P0 to PENDING instead of HALTED; 2nd failure parks
        m_crit = {
            "id": "META-P0-CRIT", "priority": 1, "severity": "P0", "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd/extras/gemini-auto", "attempts": 1, "p0_failures": 0, "needs_verification": True,
        }
        critic_fanout._apply_critic_exhausted_status(m_crit, "2026-12-28T00:00:00Z")
        self.assertEqual(m_crit["status"], "PENDING")
        self.assertEqual(m_crit["p0_failures"], 1)
        self.assertFalse(m_crit["needs_verification"])
        self.assertFalse(m_crit.get("critic_exhausted", False))

        m_crit["status"] = "VERIFY_PENDING"
        critic_fanout._apply_critic_exhausted_status(m_crit, "2026-12-28T00:01:00Z")
        self.assertEqual(m_crit["status"], "PARKED_NEEDS_DECISION")
        self.assertEqual(m_crit["last_halt_reason"], "p0_circuit_breaker_tripped")
        self.assertTrue(m_crit["critic_exhausted"])

    def test_patrol_supervision_triggers_immediate_dispatch_when_l3_enqueues_p0(self):
        tick_calls = []

        def fake_tick(store, force=False, client_factory=None):
            tick_calls.append({"force": force})
            return {"ok": True, "dispatched": []}

        def fake_ladder(store, ladder_ctx, client_factory=None):
            # Simulate L3 enqueuing a ready P0 mission during escalation ladder
            doc = read_missions(self.mpath)
            doc["missions"].append({
                "id": "META-P0-NEW", "priority": 1, "severity": "P0", "status": "PENDING",
                "repo": "/tmp/sandbox-devd/extras/gemini-auto",
            })
            self.mpath.write_text(json.dumps(doc), encoding="utf-8")
            return {"ok": True, "triggered": True}, None

        state = ([], [], {}, {}, [], [], {"triggered": False})
        with mock.patch("task.patrol.run_mission_tick", side_effect=fake_tick), \
             mock.patch("task.patrol.run_escalation_ladder", side_effect=fake_ladder), \
             mock.patch("task.epic_gate.reconcile_epics_final_gate", return_value=None), \
             mock.patch("task.primary_commit.reconcile_needs_merge_missions", return_value={"committed_repos": []}):
            patrol._run_patrol_supervision(self.store, {"supervise": True}, state, mock.MagicMock())
        self.assertEqual(len(tick_calls), 2)
        self.assertTrue(tick_calls[1]["force"])

    def test_meta_audit_wires_p0_whitelist_into_prompt_and_reactive_triggers(self):
        # Prompt bundle surfaces P0_CONTROL_PLANE_SIGNALS and P0_FAST_LANE_TRIGGER flag
        prompt_std = meta_audit._build_meta_prompt_bundle(self.root, 1, "batch_10", {"p0_fast_lane": False})
        for sig in meta_audit.P0_CONTROL_PLANE_SIGNALS:
            self.assertIn(sig, prompt_std)
        self.assertNotIn("P0_FAST_LANE_TRIGGER=true", prompt_std)

        prompt_p0 = meta_audit._build_meta_prompt_bundle(self.root, 2, "l05_sentinel:verify_pending_critic_deadlock", {"p0_fast_lane": True})
        self.assertIn("P0_FAST_LANE_TRIGGER=true", prompt_p0)

        # Reactive L3 trigger classifies whitelisted P0 signals vs non-whitelisted/single-occurrence
        spath = self.root / meta_audit.META_STATE_FILE
        spath.write_text(json.dumps({"enabled": True, "reactive_cooldown_sec": 0, "last_run_ts": 0, "last_reactive_ts": 0}), encoding="utf-8")
        fake_new = mock.MagicMock(return_value={"task_id": "t_l3_1", "account": "ultra", "model": "neon", "reused": False})
        with mock.patch("task.meta_audit.cmd_new", fake_new), \
             mock.patch("task.meta_audit._prepare_sentinel", return_value=(None, False)):
            out_p0 = meta_audit.maybe_trigger_reactive_meta_audit(
                self.store,
                supervised={},
                health_anomalies=[],
                sentinel={"triggered": True, "reasons": ["verify_pending_critic_deadlock"]},
            )
            self.assertTrue(out_p0["triggered"])
            self.assertTrue(out_p0["p0_fast_lane"])
            self.assertIn("P0_FAST_LANE_TRIGGER=true", fake_new.call_args[0][1]["prompt"])

            spath.write_text(json.dumps({"enabled": True, "reactive_cooldown_sec": 0, "last_run_ts": 0, "last_reactive_ts": 0}), encoding="utf-8")
            out_single_ws = meta_audit.maybe_trigger_reactive_meta_audit(
                self.store,
                supervised={},
                health_anomalies=[{"kind": "bridge_ws_disconnected"}],
            )
            self.assertTrue(out_single_ws["triggered"])
            self.assertFalse(out_single_ws["p0_fast_lane"])

            spath.write_text(json.dumps({"enabled": True, "reactive_cooldown_sec": 0, "last_run_ts": 0, "last_reactive_ts": 0}), encoding="utf-8")
            out_pers_ws = meta_audit.maybe_trigger_reactive_meta_audit(
                self.store,
                supervised={},
                health_anomalies=[{"kind": "bridge_ws_disconnected", "persistent": True}],
            )
            self.assertTrue(out_pers_ws["triggered"])
            self.assertTrue(out_pers_ws["p0_fast_lane"])


class TestNorn39AttentionFirewall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.store = TaskStore(self.root)
        self.mpath = self.root / DEFAULT_MISSIONS_FILE
        self.mpath.write_text(
            json.dumps({"config": {"enabled": True, "target_concurrency": 3}, "missions": [], "done_ids": []}),
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _init_git_repo_with_worktree(self, name: str, branch: str):
        import os
        import subprocess
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
        (repo / "file.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env)
        wt = self.root / f"wt-{name}"
        subprocess.run(["git", "worktree", "add", "-b", branch, str(wt), "main"], cwd=repo, check=True, capture_output=True, env=env)
        return repo, wt, env

    def test_is_routine_auto_mission_classification(self):
        from task.blocker_routing import is_routine_auto_mission

        self.assertTrue(is_routine_auto_mission({"id": "PATROL-APP-123", "priority": 60, "origin": "portfolio_patrol"}))
        self.assertTrue(is_routine_auto_mission({"id": "META-PATROL-1", "priority": 70}))
        self.assertTrue(is_routine_auto_mission({"id": "AUTO-1", "priority": 15, "auto_generated": True}))
        self.assertTrue(is_routine_auto_mission({"id": "POL-1", "priority": 35, "tags": ["policy_consolidation"]}))
        # Excluded: P0, priority < 15, or user-created
        self.assertFalse(is_routine_auto_mission({"id": "META-P0-1", "priority": 20, "severity": "P0", "auto_generated": True}))
        self.assertFalse(is_routine_auto_mission({"id": "PATROL-HIGH", "priority": 10, "origin": "portfolio_patrol"}))
        self.assertFalse(is_routine_auto_mission({"id": "USER-LOW", "priority": 50, "origin": "user"}))
        self.assertFalse(is_routine_auto_mission({"id": "NORN-39", "priority": 20}))

    def test_attention_firewall_idle_single_flight_and_repo_isolation(self):
        acct = AccountBudget(
            name="a1", running=True, auth_state="OK",
            active_leases=0, active_worker_leases=0, max_leases=5,
            current_pct=10.0, weekly_pct=10.0, usage_fresh=True,
        )
        pol = BudgetPolicy(target_concurrency=4, max_concurrency=4)
        user_active = mission_from_dict({
            "id": "USER-1", "priority": 10, "status": "IN_PROGRESS",
            "repo": "/tmp/repoA", "worktree": True,
        })
        auto_a1 = mission_from_dict({
            "id": "PATROL-A1", "priority": 60, "status": "PENDING",
            "repo": "/tmp/repoA", "worktree": True, "origin": "portfolio_patrol", "auto_generated": True,
        })
        auto_a2 = mission_from_dict({
            "id": "PATROL-A2", "priority": 65, "status": "PENDING",
            "repo": "/tmp/repoA", "worktree": True, "origin": "portfolio_patrol", "auto_generated": True,
        })
        auto_b1 = mission_from_dict({
            "id": "PATROL-B1", "priority": 60, "status": "PENDING",
            "repo": "/tmp/repoB", "worktree": True, "origin": "portfolio_patrol", "auto_generated": True,
        })

        # RepoA has active user task -> PATROL-A1/A2 blocked, PATROL-B1 on idle repoB dispatches
        plan1 = plan_dispatch([user_active, auto_a1, auto_a2, auto_b1], [acct], pol)
        self.assertEqual([d.mission_id for d in plan1.dispatches], ["PATROL-B1"])
        skip1 = {s.mission_id: s.reason for s in plan1.skipped}
        self.assertEqual(skip1.get("PATROL-A1"), "attention_firewall_repo_busy")
        self.assertEqual(skip1.get("PATROL-A2"), "attention_firewall_repo_busy")

        # RepoA idle (0 user tasks) -> at most 1 routine auto task dispatches on repoA, plus PATROL-B1 on repoB
        plan2 = plan_dispatch([auto_a1, auto_a2, auto_b1], [acct], pol)
        self.assertEqual([d.mission_id for d in plan2.dispatches], ["PATROL-A1", "PATROL-B1"])
        skip2 = {s.mission_id: s.reason for s in plan2.skipped}
        self.assertEqual(skip2.get("PATROL-A2"), "attention_firewall_single_flight")

        # If PATROL-A1 is VERIFY_PENDING on repoA, PATROL-A2 is still blocked by single-flight
        auto_a1_vp = mission_from_dict({
            "id": "PATROL-A1", "priority": 60, "status": "VERIFY_PENDING",
            "repo": "/tmp/repoA", "worktree": True, "origin": "portfolio_patrol", "auto_generated": True,
        })
        plan3 = plan_dispatch([auto_a1_vp, auto_a2], [acct], pol)
        self.assertEqual(plan3.dispatches, ())
        self.assertEqual({s.mission_id: s.reason for s in plan3.skipped}.get("PATROL-A2"), "attention_firewall_single_flight")

    def test_attention_firewall_silent_auto_drop_on_conflict_cleans_worktree_and_branch(self):
        import subprocess
        from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, cmd_mission, read_archived_missions_tail, read_done_ids

        repo, wt, env = self._init_git_repo_with_worktree("conflict_repo", "mission/patrol-drop")
        # Create conflicting commits on main and mission/patrol-drop
        (repo / "file.txt").write_text("main change\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "main edit"], cwd=repo, check=True, capture_output=True, env=env)

        (wt / "file.txt").write_text("patrol change\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.txt"], cwd=wt, check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "patrol edit"], cwd=wt, check=True, capture_output=True, env=env)

        doc = {
            "config": {"enabled": True, "target_concurrency": 2},
            "missions": [{
                "id": "PATROL-DROP", "priority": 60, "status": "VERIFY_PENDING",
                "repo": str(repo), "worktree_path": str(wt), "worktree_branch": "mission/patrol-drop",
                "origin": "portfolio_patrol", "auto_generated": True, "title": "Routine cleanup",
            }],
            "done_ids": [],
        }
        self.mpath.write_text(json.dumps(doc), encoding="utf-8")

        res = cmd_mission(self.store, "integrate", {"id": "PATROL-DROP", "notes": "critic ok"}, client_factory=mock.MagicMock())
        self.assertEqual(res["status"], "AUTO_DROPPED")
        self.assertFalse(wt.exists())

        branches = subprocess.run(["git", "branch", "--list", "mission/patrol-drop"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(branches, "")

        fresh = read_missions(self.mpath)
        self.assertEqual(fresh["missions"], [])
        self.assertNotIn("PATROL-DROP", read_done_ids(fresh))
        archived = read_archived_missions_tail(self.root / DEFAULT_MISSIONS_ARCHIVE_FILE)
        self.assertTrue(any(a.get("id") == "PATROL-DROP" and a.get("status") == "AUTO_DROPPED" for a in archived))

    def test_attention_firewall_silent_auto_drop_on_retry_critic_exhaustion_and_no_human_action(self):
        import subprocess
        from task.blocker_routing import collect_needs_human_action

        repo1, wt1, _ = self._init_git_repo_with_worktree("retry_repo", "mission/patrol-retry")
        cfg = dispatcher.DispatcherConfig(dry_run=True)
        m_retry = {
            "id": "PATROL-RETRY", "priority": 60, "status": "IN_PROGRESS",
            "repo": str(repo1), "worktree_path": str(wt1), "worktree_branch": "mission/patrol-retry",
            "origin": "portfolio_patrol", "auto_generated": True, "attempts": 3, "max_attempts": 3,
        }
        tr = dispatcher._transition_non_running_mission(self.store, m_retry, ("PATROL-RETRY", "t1", "RELEASED", "timeout"), cfg, mock.MagicMock())
        self.assertEqual(tr["to"], "AUTO_DROPPED")
        self.assertEqual(m_retry["status"], "AUTO_DROPPED")
        self.assertFalse(wt1.exists())
        br1 = subprocess.run(["git", "branch", "--list", "mission/patrol-retry"], cwd=repo1, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(br1, "")

        repo2, wt2, _ = self._init_git_repo_with_worktree("critic_repo", "mission/patrol-critic")
        m_critic = {
            "id": "PATROL-CRITIC", "priority": 60, "status": "VERIFY_PENDING",
            "repo": str(repo2), "worktree_path": str(wt2), "worktree_branch": "mission/patrol-critic",
            "origin": "portfolio_patrol", "auto_generated": True, "attempts": 1, "completed_at": "2026-12-28T00:00:00Z",
        }
        self.mpath.write_text(json.dumps({"config": {"enabled": True}, "missions": [m_critic], "done_ids": []}), encoding="utf-8")
        key = critic_fanout._critic_dedup_key(m_critic)
        halted = critic_fanout._halt_exhausted_verify_pending(self.root, {"PATROL-CRITIC": key})
        self.assertIn("PATROL-CRITIC", halted)
        self.assertFalse(wt2.exists())
        br2 = subprocess.run(["git", "branch", "--list", "mission/patrol-critic"], cwd=repo2, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(br2, "")
        self.assertEqual(read_missions(self.mpath)["missions"], [])

        # Human attention firewall: routine auto tasks NEVER surface in needs_human_action
        human_actions = collect_needs_human_action({
            "missions": [
                {"id": "PATROL-DROP", "priority": 60, "status": "NEEDS_MERGE", "origin": "portfolio_patrol", "repo": "/tmp/a"},
                {"id": "PATROL-HALT", "priority": 60, "status": "HALTED", "last_halt_reason": "needs_merge", "origin": "portfolio_patrol", "repo": "/tmp/a"},
                {"id": "PATROL-AD", "priority": 60, "status": "AUTO_DROPPED", "origin": "portfolio_patrol", "repo": "/tmp/a"},
                {"id": "USER-NM", "priority": 10, "status": "NEEDS_MERGE", "repo": "/tmp/b"},
            ]
        })
        targets = [a["target"] for a in human_actions]
        self.assertEqual(targets, ["USER-NM"])


if __name__ == "__main__":
    unittest.main()
