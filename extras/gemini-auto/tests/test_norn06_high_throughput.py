import datetime
import json
import pathlib
import subprocess
import tempfile
import time
import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    WakeTrigger,
    compute_pacing_state,
    evaluate_wake_triggers,
    is_expiring_5h_elastic,
    plan_dispatch,
)
from task.dispatcher import DispatcherConfig, dispatch_once
from task.meta_audit import CRITIC_ROLE, select_critic_model, trigger_critic
from task.patrol import cmd_patrol
from task.portfolio_patrol import HARVESTER_ROLE, find_expiring_idle_accounts, maybe_wake_quota_harvester
from task.repo_guard import inspect_repo_state, should_use_worktree
from task.store import write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root


def _init_git_repo(repo_dir: pathlib.Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-b", "main"],
        ["config", "user.name", "Tester"],
        ["config", "user.email", "tester@example.com"],
    ):
        subprocess.run(["git", *args], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


class TestWorktreeAndReadOnlyDirtyExemption(unittest.TestCase):
    def test_readonly_and_worktree_exempt_while_shared_mutation_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            (repo / "README.md").write_text("dirty uncommitted user edits\n", encoding="utf-8")

            st = inspect_repo_state(str(repo))
            self.assertTrue(st["dirty"])
            self.assertTrue(should_use_worktree(st, {}, {"id": "WT-1", "worktree": True}))
            self.assertFalse(should_use_worktree(st, {}, {"id": "RO-1", "read_only": True}))
            self.assertFalse(should_use_worktree(st, {}, {"id": "MUT-1", "worktree": False}))

            store, state, factory = _setup_sandbox_root(root, {
                "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
                "pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
            })
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {"id": "RO-1", "priority": 10, "status": "PENDING", "repo": str(repo), "model": "helium", "read_only": True, "title": "Read-only audit"},
                    {"id": "WT-1", "priority": 20, "status": "PENDING", "repo": str(repo), "model": "neon", "worktree": True, "title": "Isolated worktree fix"},
                    {"id": "MUT-1", "priority": 30, "status": "PENDING", "repo": str(repo), "model": "neon", "worktree": False, "title": "Shared checkout mutation"},
                ],
            })

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=3, max_concurrency=3), client_factory=factory)
            dispatched_by_id = {d["mission_id"]: d for d in res["dispatched"]}
            self.assertEqual(set(dispatched_by_id.keys()), {"RO-1", "WT-1"})
            self.assertTrue(dispatched_by_id["RO-1"].get("dirty_main_checkout"))
            self.assertTrue(dispatched_by_id["WT-1"].get("dirty_main_checkout"))
            self.assertTrue(pathlib.Path(dispatched_by_id["WT-1"]["worktree_path"]).is_dir())
            self.assertEqual([(b["mission_id"], b["reason"]) for b in res["repo_blocked"]], [("MUT-1", "repo_dirty")])

            # Main checkout uncommitted content remains completely untouched
            self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "dirty uncommitted user edits\n")
            self.assertTrue(all("dirty_main_checkout" in c["prompt"] for c in state["spawned"]))


class TestParallelCriticFanOut(unittest.TestCase):
    def test_one_to_one_critic_fanout_model_routing_and_per_mission_cooldown(self):
        nodes = [
            MissionNode(id="DOC-1", priority=10, status="VERIFY_PENDING", read_only=True),
            MissionNode(id="CODE-1", priority=20, status="VERIFY_PENDING", lock_scope="task/dispatcher.py"),
            MissionNode(id="CODE-2", priority=30, status="VERIFY_PENDING", lock_scope="task/dag_kernel.py"),
        ]
        wakes = evaluate_wake_triggers(nodes, (), {})
        critics = [w for w in wakes if w.trigger == WakeTrigger.ANTI_LAZINESS_VERIFICATION]
        self.assertEqual([(c.mission_ids, c.recommended_model) for c in critics], [
            (("DOC-1",), "helium"),
            (("CODE-1",), "neon"),
            (("CODE-2",), "neon"),
        ])
        self.assertEqual(select_critic_model({"id": "M1", "read_only": True}), "helium")
        self.assertEqual(select_critic_model({"id": "M2", "lock_scope": "docs/guide.md"}), "helium")
        self.assertEqual(select_critic_model({"id": "M3", "lock_scope": "task/dispatcher.py"}), "neon")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_sandbox_root(root, {
                "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
                "pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
                "pro02": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
            })
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {"id": "DOC-1", "priority": 10, "status": "VERIFY_PENDING", "read_only": True, "repo": "~/r1"},
                    {"id": "CODE-1", "priority": 20, "status": "VERIFY_PENDING", "lock_scope": "task/a.py", "repo": "~/r2"},
                ],
            })

            first = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300), client_factory=factory)
            first_critics = {c["mission_id"]: c for c in first["critics_dispatched"]}
            first_wakes = {w["mission_ids"][0]: w for w in first["wakes_dispatched"]}
            self.assertEqual(set(first_critics.keys()), {"DOC-1"})
            self.assertEqual(set(first_wakes.keys()), {"CODE-1"})
            self.assertEqual(first_critics["DOC-1"]["model"], "helium")
            self.assertEqual(first_wakes["CODE-1"]["model"], "neon")
            self.assertEqual(first_critics["DOC-1"]["role"], CRITIC_ROLE)
            # Concurrent 1:1 critics spread across distinct idle accounts
            self.assertNotEqual(first_critics["DOC-1"]["account"], first_wakes["CODE-1"]["account"])

            # Add CODE-2 while DOC-1 & CODE-1 are in per-mission cooldown: CODE-2 still fires immediately
            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            doc["missions"].append({"id": "CODE-2", "priority": 30, "status": "VERIFY_PENDING", "lock_scope": "task/b.py", "repo": "~/r3"})
            write_json_atomic(root / "missions.json", doc)

            second = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300), client_factory=factory)
            critics_by_mid = {c["mission_id"]: c for c in second["critics_dispatched"]}
            by_mid = {w["mission_ids"][0]: w for w in second["wakes_dispatched"]}
            self.assertTrue(critics_by_mid["DOC-1"]["skipped"])
            self.assertTrue(by_mid["CODE-1"]["skipped"])
            self.assertFalse(by_mid["CODE-2"].get("skipped", False))
            self.assertEqual(by_mid["CODE-2"]["model"], "neon")

            # Patrol auto-reclaims completed critic leases once past the >=180s grace window
            for acct_leases in state["leases"].values():
                for lease in acct_leases.values():
                    lease["status"] = "TURN_COMPLETED"
                    lease["turn_completed_at"] = "2020-01-01T00:00:00Z"
            for rec in store.list_tasks():
                store.update_task(rec["task_id"], lambda item: item.update({"turn_seq": 1, "turn_completed_at": "2020-01-01T00:00:00Z", "last_activity_at": "2020-01-01T00:00:00Z"}))
            patrol = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            self.assertEqual(len(patrol["control_reclaimed_ids"]), 3)

            # trigger_critic supports per-mission cooldown expiry
            t1 = trigger_critic(store, {"id": "X1", "status": "VERIFY_PENDING", "attempts": 1}, opts={"now_ts": 1000, "cooldown_sec": 60, "auto_model": True}, client_factory=factory)
            self.assertTrue(t1["triggered"])
            self.assertEqual(t1["model"], "neon")
            t2 = trigger_critic(store, {"id": "X1", "status": "VERIFY_PENDING", "attempts": 1}, opts={"now_ts": 1030, "cooldown_sec": 60}, client_factory=factory)
            self.assertTrue(t2["skipped"])
            t3 = trigger_critic(store, {"id": "X1", "status": "VERIFY_PENDING", "attempts": 1}, opts={"now_ts": 1070, "cooldown_sec": 60}, client_factory=factory)
            self.assertTrue(t3["triggered"])


class TestElasticConcurrencyAndQuotaHarvester(unittest.TestCase):
    def test_expiring_5h_lifts_concurrency_cap_and_prioritizes_routing(self):
        pol = BudgetPolicy(target_concurrency=2, max_concurrency=2)
        exp_acct = AccountBudget(name="pro", current_pct=30.0, mins_to_5h_reset=45.0, weekly_pct=20.0)
        far_acct = AccountBudget(name="pro01", current_pct=10.0, mins_to_5h_reset=220.0, weekly_pct=10.0)
        high_acct = AccountBudget(name="pro02", current_pct=55.0, mins_to_5h_reset=45.0, weekly_pct=10.0)

        self.assertTrue(is_expiring_5h_elastic(exp_acct, pol))
        self.assertFalse(is_expiring_5h_elastic(far_acct, pol))
        self.assertFalse(is_expiring_5h_elastic(high_acct, pol))

        pacing = compute_pacing_state([exp_acct, far_acct], pol)
        self.assertEqual(pacing.state, "elastic_burn")
        self.assertEqual(pacing.effective_concurrency, 3)

        missions = [
            MissionNode(id="M1", priority=10, repo="~/r1", model="neon"),
            MissionNode(id="M2", priority=20, repo="~/r2", model="neon"),
            MissionNode(id="M3", priority=30, repo="~/r3", model="neon"),
        ]
        plan = plan_dispatch(missions, [far_acct, exp_acct], policy=pol)
        self.assertEqual(len(plan.dispatches), 3)
        self.assertEqual(plan.dispatches[0].account, "pro")
        self.assertEqual(plan.dispatches[0].reason, "expiring_5h_window")

    def test_idle_expiring_5h_wakes_readonly_quota_harvester(self):
        now_ts = time.time()
        reset_dt = datetime.datetime.fromtimestamp(now_ts + 40 * 60).astimezone()
        reset_str = f"Resets at {reset_dt.strftime('%I:%M %p').lstrip('0')}"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_sandbox_root(root, {
                "pro": {"running": True, "usage": {"current_pct": 25.0, "weekly_pct": 30.0, "current_reset": reset_str}},
                "pro01": {"running": True, "usage": {"current_pct": 10.0, "weekly_pct": 15.0}},
            })
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": []})

            first = dispatch_once(store, cfg=DispatcherConfig(), client_factory=factory)
            harvester = first.get("quota_harvester")
            self.assertIsNotNone(harvester)
            self.assertTrue(harvester["triggered"])
            self.assertEqual(harvester["account"], "pro")
            self.assertEqual(harvester["model"], "helium")
            self.assertEqual(harvester["role"], HARVESTER_ROLE)
            self.assertIn("2-3 zero-conflict", state["spawned"][0]["prompt"])
            self.assertIn("READ-ONLY", state["spawned"][0]["prompt"])

            # Second immediate call respects harvester cooldown
            second = dispatch_once(store, cfg=DispatcherConfig(), client_factory=factory)
            self.assertTrue(second["quota_harvester"]["skipped"])
            self.assertEqual(second["quota_harvester"]["reason"], "harvester_cooldown")

            # Suppressed when runnable work exists
            snaps = [{"name": "pro", "running": True, "auth_state": "OK", "free_slots": 3, "usage": {"current_pct": 25.0, "current_reset": reset_str}}]
            self.assertEqual(len(find_expiring_idle_accounts(snaps, now_ts=now_ts)), 1)
            self.assertIsNone(maybe_wake_quota_harvester(store, snaps, opts={"has_runnable": True, "now_ts": now_ts}, client_factory=factory))


if __name__ == "__main__":
    unittest.main()
