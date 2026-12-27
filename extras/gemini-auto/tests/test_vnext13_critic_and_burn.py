import json
import pathlib
import tempfile
import unittest

from account_ctx import AccountContext, add_account
from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    WakeTrigger,
    compute_in_flight_burn,
    evaluate_wake_triggers,
    is_burning_lease,
)
from task.critic_fanout import filter_wakes_for_critics
from task.dispatcher import DISPATCHER_STATE_FILE, DispatcherConfig, dispatch_once
from task.patrol import _build_patrol_quota_view, _reclaim_control_and_audit_halted_leases
from task.quota import classify_account_leases
from task.store import TaskStore, write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root

ROOT = pathlib.Path(__file__).resolve().parent.parent


class VNext13CriticFanoutTest(unittest.TestCase):
    def test_parallel_cross_account_helium_critic_fanout_for_isolated_worktrees(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {
                    "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}},
                    "pro01": {"running": True, "usage": {"current_pct": 15, "weekly_pct": 20}},
                    "ultra": {"running": True, "usage": {"current_pct": 20, "weekly_pct": 25}},
                },
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "WT-1",
                            "priority": 10,
                            "repo": "~/repo-a",
                            "worktree_path": "/tmp/wt/wt-1",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                        {
                            "id": "WT-2",
                            "priority": 20,
                            "repo": "~/repo-a",
                            "worktree_path": "/tmp/wt/wt-2",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                        {
                            "id": "WT-3",
                            "priority": 30,
                            "repo": "~/repo-b",
                            "worktree_path": "/tmp/wt/wt-3",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                        {
                            "id": "WT-SKIP",
                            "priority": 40,
                            "repo": "~/repo-c",
                            "worktree_path": "/tmp/wt/wt-skip",
                            "status": "VERIFY_PENDING",
                            "critic_skip": True,
                            "attempts": 1,
                        },
                        {
                            "id": "SHARED-VP",
                            "priority": 50,
                            "repo": "~/repo-d",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                    ],
                },
            )

            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=3), client_factory=factory)
            critics = first["critics_dispatched"]
            self.assertEqual([c["mission_id"] for c in critics], ["WT-1", "WT-2", "WT-3"])
            self.assertTrue(all(c["triggered"] and not c["skipped"] for c in critics))
            self.assertTrue(all(c["model"] == "neon" and c["role"] == "critic" for c in critics))
            self.assertEqual({c["account"] for c in critics}, {"pro", "pro01", "ultra"})

            # Critic prompts point to each mission's isolated worktree_path
            for acct_leases in state["leases"].values():
                for lease in acct_leases.values():
                    if lease.get("title", "").startswith("GTask L2 Critic: WT-"):
                        self.assertIn("/tmp/wt/wt-", lease["prompt"])

            # Isolated worktrees do NOT duplicate into bundled neon ANTI_LAZINESS_VERIFICATION wake
            verify_wakes = [
                w for w in first["wakes_dispatched"]
                if w["trigger"] == WakeTrigger.ANTI_LAZINESS_VERIFICATION.value
            ]
            self.assertEqual(len(verify_wakes), 1)
            self.assertEqual(verify_wakes[0]["mission_ids"], ["SHARED-VP"])

            # Dispatcher state records critic count
            dstate = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate["last_critic_count"], 3)

            # Second tick deduplicates already-dispatched critics
            second = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=3), client_factory=factory)
            self.assertTrue(all(c["skipped"] and c["reason"] == "critic_already_dispatched" for c in second["critics_dispatched"]))

    def test_filter_wakes_for_critics_deduplicates_handled_worktrees(self):
        nodes = [
            MissionNode(id="WT-1", status="VERIFY_PENDING", worktree="/tmp/wt/wt-1"),
            MissionNode(id="NO-WT", status="VERIFY_PENDING", worktree=""),
        ]
        events = evaluate_wake_triggers(nodes, (), {})
        filtered = filter_wakes_for_critics(events, [{"mission_id": "WT-1", "skipped": False}])
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].trigger, WakeTrigger.ANTI_LAZINESS_VERIFICATION)
        self.assertEqual(filtered[0].mission_ids, ("NO-WT",))


class VNext13ZeroPhantomBurnTest(unittest.TestCase):
    def test_is_burning_lease_and_classify_exclude_turn_completed(self):
        self.assertTrue(is_burning_lease({"status": "ACTIVE", "lease_status": "RUNNING"}))
        self.assertTrue(is_burning_lease({"status": "ACTIVE"}))
        self.assertFalse(is_burning_lease({"status": "ACTIVE", "lease_status": "TURN_COMPLETED"}))
        self.assertFalse(is_burning_lease({"status": "TURN_COMPLETED"}))
        self.assertFalse(is_burning_lease({"status": "COMPLETED"}))

        tasks = [
            {"task_id": "t_run", "status": "ACTIVE", "account": "pro", "model": "neon", "role": "worker"},
            {"task_id": "t_done_stored", "status": "ACTIVE", "lease_status": "TURN_COMPLETED", "account": "pro", "model": "neon", "role": "worker"},
            {"task_id": "t_done_live", "status": "ACTIVE", "account": "pro", "model": "helium", "role": "critic"},
        ]
        classified = classify_account_leases(tasks, live_statuses={"t_done_live": "TURN_COMPLETED"})
        self.assertEqual(classified["pro"]["worker_models"], ("neon",))
        self.assertEqual(classified["pro"]["control_models"], ())
        self.assertEqual(classified["pro"]["all_models"], ("neon",))

        acct = AccountBudget(name="pro", current_pct=20.0, in_flight_models=classified["pro"]["all_models"])
        self.assertEqual(compute_in_flight_burn(acct, BudgetPolicy()), 12.0)

    def test_patrol_quota_view_excludes_turn_completed_leases_and_reclaims_critic(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 25, "weekly_pct": 30}}},
            )
            worker_rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_w1",
                "model": "neon",
                "role": "worker",
                "status": "ACTIVE",
            })
            critic_rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_c1",
                "model": "helium",
                "role": "critic",
                "status": "ACTIVE",
                "turn_seq": 1,
                "turn_completed_at": "2020-01-01T00:00:00Z",
                "last_activity_at": "2020-01-01T00:00:00Z",
            })
            pro_leases = state["leases"].setdefault("pro", {})
            pro_leases["ls_w1"] = {"lease_id": "ls_w1", "status": "TURN_COMPLETED", "turn_seq": 2}
            pro_leases["ls_c1"] = {"lease_id": "ls_c1", "status": "TURN_COMPLETED", "turn_seq": 1}

            snaps = [{
                "name": "pro",
                "running": True,
                "auth_state": "OK",
                "active_leases": 2,
                "free_slots": 3,
                "usage": {"current_pct": 25.0, "weekly_pct": 30.0},
                "quota": {"turns_5h": {"total": 4}, "cooldowns": []},
            }]
            active_tasks = [
                {"task_id": worker_rec["task_id"], "account": "pro", "model": "neon", "status": "TURN_COMPLETED"},
                {"task_id": critic_rec["task_id"], "account": "pro", "model": "helium", "status": "TURN_COMPLETED"},
            ]
            by_name, _, _ = _build_patrol_quota_view(root, snaps, active_tasks=active_tasks)
            self.assertEqual(by_name["pro"]["in_flight_burn_pct"], 0.0)
            self.assertEqual(by_name["pro"]["worker_in_flight_burn_pct"], 0.0)
            self.assertEqual(by_name["pro"]["control_in_flight_burn_pct"], 0.0)
            self.assertEqual(by_name["pro"]["projected_5h_pct"], 25.0)

            # store.reconcile_account persists lease_status="TURN_COMPLETED"
            store.reconcile_account("pro", {"ls_w1", "ls_c1"}, live_meta={"ls_w1": {"status": "TURN_COMPLETED", "turn_seq": 2}})
            self.assertEqual(store.get_task(worker_rec["task_id"])["lease_status"], "TURN_COMPLETED")

            # patrol reclaims completed critic lease
            reclaimed, anomalies = _reclaim_control_and_audit_halted_leases(store, active_tasks, set(), factory)
            self.assertIn(critic_rec["task_id"], reclaimed)
            self.assertEqual(anomalies, [])


class VNext13SystemdAndDocsTest(unittest.TestCase):
    def test_systemd_dispatcher_service_template_and_control_plane_doc(self):
        svc = (ROOT / "ops" / "systemd" / "gtask-dispatcher.service").read_text(encoding="utf-8")
        self.assertIn("Type=simple", svc)
        self.assertIn("gtask dispatch run", svc)
        self.assertIn("Restart=on-failure", svc)
        self.assertIn("WantedBy=default.target", svc)

        doc = (ROOT / "skill" / "norn" / "references" / "control-plane.md").read_text(encoding="utf-8")
        self.assertNotIn("gtask-dispatcher.service", doc)
        self.assertIn("gtask-patrol.timer", doc)
        self.assertIn("gtask-patrol.service", doc)
        self.assertIn("gtask-spool.path", doc)
        self.assertIn("gtask-spool.service", doc)


if __name__ == "__main__":
    unittest.main()
