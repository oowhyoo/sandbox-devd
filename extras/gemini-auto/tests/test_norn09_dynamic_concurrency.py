import pathlib
import subprocess
import tempfile
import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MAX_WORKER_LEASES,
    MissionNode,
    compute_account_slot_limit,
    compute_pacing_state,
    derive_lock_key,
    locks_conflict,
    mission_from_dict,
    plan_dispatch,
)
from task.dispatcher import (
    DEFAULT_DISPATCH_STAGGER_SEC,
    DispatcherConfig,
    SAME_ACCOUNT_STAGGER_BONUS_SEC,
    dispatch_once,
)
from task.meta_audit import build_critic_prompt as meta_build_critic_prompt
from task.mission import (
    _build_worker_prompt,
    build_critic_prompt,
    build_harvester_prompt,
)
from task.portfolio_patrol import _build_patrol_mission_opts
from task.router import build_account_budget
from task.store import write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root as _setup_root


def _init_temp_git_repo(repo_dir: pathlib.Path) -> pathlib.Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


class DynamicSlotSizingTest(unittest.TestCase):
    def test_per_account_slot_tiers_and_challenge_cap(self):
        pol = BudgetPolicy()
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=15.0), pol), 5)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=42.0), pol), 4)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=55.0), pol), 3)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=70.0), pol), 2)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=75.0), pol), 1)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=88.0), pol), 1)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=10.0, recently_challenged=True), pol), 1)
        self.assertEqual(compute_account_slot_limit(AccountBudget(name="a", current_pct=96.0), pol), 0)

        snap = {
            "name": "pro",
            "running": True,
            "auth_state": "OK",
            "active_leases": 0,
            "free_slots": MAX_WORKER_LEASES,
            "usage": {"current_pct": 12.0},
            "quota": {"turns_5h": {"total": 1}, "cooldowns": [{"model": "helium", "reason": "captcha_challenge"}]},
        }
        acct = build_account_budget(snap)
        self.assertTrue(acct.recently_challenged)
        self.assertEqual(compute_account_slot_limit(acct, pol), 1)

    def test_three_healthy_accounts_scale_to_15_concurrent_slots(self):
        accounts = [
            AccountBudget(name="pro", current_pct=10.0, weekly_pct=15.0),
            AccountBudget(name="pro01", current_pct=12.0, weekly_pct=15.0),
            AccountBudget(name="pro02", current_pct=14.0, weekly_pct=15.0),
        ]
        pacing = compute_pacing_state(accounts)
        self.assertEqual(pacing.state, "normal")
        self.assertEqual(pacing.effective_concurrency, 15)
        self.assertEqual(pacing.target_concurrency, 15)

        missions = [
            MissionNode(id=f"M{i:02d}", priority=10 + i, repo=f"~/repo-{i}", model="helium")
            for i in range(18)
        ]
        plan = plan_dispatch(missions, accounts)
        self.assertEqual(len(plan.dispatches), 15)
        self.assertEqual(plan.projected_concurrency, 15)
        per_acct = {}
        for d in plan.dispatches:
            per_acct[d.account] = per_acct.get(d.account, 0) + 1
        self.assertEqual(per_acct, {"pro": 5, "pro01": 5, "pro02": 5})

    def test_mixed_fleet_enforces_per_account_limits(self):
        accounts = [
            AccountBudget(name="pro", current_pct=10.0, weekly_pct=10.0),
            AccountBudget(name="pro01", current_pct=55.0, weekly_pct=10.0),
            AccountBudget(name="pro02", current_pct=80.0, weekly_pct=10.0),
        ]
        pacing = compute_pacing_state(accounts)
        self.assertEqual(pacing.effective_concurrency, 9)
        self.assertEqual(dict(pacing.account_limits), {"pro": 5, "pro01": 3, "pro02": 1})

        missions = [
            MissionNode(id=f"M{i:02d}", priority=10 + i, repo=f"~/repo-{i}", model="helium")
            for i in range(12)
        ]
        plan = plan_dispatch(missions, accounts)
        self.assertEqual(len(plan.dispatches), 9)
        per_acct = {}
        for d in plan.dispatches:
            per_acct[d.account] = per_acct.get(d.account, 0) + 1
        self.assertEqual(per_acct, {"pro": 5, "pro01": 3, "pro02": 1})


class StaggeringAndWorktreeParallelismTest(unittest.TestCase):
    def test_transparent_multi_slot_staggering_in_dispatcher(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _, factory = _setup_root(
                root,
                {
                    "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
                    "pro01": {"running": True, "usage": {"current_pct": 12, "weekly_pct": 10}},
                },
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "S1", "priority": 10, "repo": "~/r1", "status": "PENDING", "model": "helium"},
                        {"id": "S2", "priority": 11, "repo": "~/r2", "status": "PENDING", "model": "helium"},
                        {"id": "S3", "priority": 12, "repo": "~/r3", "status": "PENDING", "model": "helium"},
                    ],
                },
            )
            sleeps = []
            dry_res = dispatch_once(store, cfg=DispatcherConfig(dry_run=True), client_factory=factory, sleep_fn=sleeps.append)
            self.assertEqual(len(dry_res["dispatched"]), 3)
            self.assertEqual(sleeps, [])

            res = dispatch_once(store, cfg=DispatcherConfig(), client_factory=factory, sleep_fn=sleeps.append)
            self.assertEqual(len(res["dispatched"]), 3)
            self.assertEqual(len(sleeps), 2)
            lo, hi = DEFAULT_DISPATCH_STAGGER_SEC
            self.assertTrue(lo <= sleeps[0] <= hi)
            self.assertTrue((lo + SAME_ACCOUNT_STAGGER_BONUS_SEC) <= sleeps[1] <= (hi + SAME_ACCOUNT_STAGGER_BONUS_SEC))

    def test_isolated_worktrees_run_concurrently_while_merge_steps_serialize(self):
        wt_a = mission_from_dict({"id": "DEV-A", "repo": "~/repo", "lock_scope": "task/", "worktree": True})
        wt_b = mission_from_dict({"id": "DEV-B", "repo": "~/repo", "lock_scope": "task/", "worktree": True})
        self.assertFalse(locks_conflict(derive_lock_key(wt_a), derive_lock_key(wt_b)))

        merge_a = mission_from_dict({"id": "MRG-A", "repo": "~/repo", "lock_scope": "task/", "worktree": True, "merge_step": True})
        merge_b = mission_from_dict({"id": "MRG-B", "repo": "~/repo", "lock_scope": "task/dag_kernel.py", "phase": "merge"})
        merge_disjoint = mission_from_dict({"id": "MRG-C", "repo": "~/repo", "lock_scope": "docs/", "merge_step": True})
        self.assertTrue(locks_conflict(derive_lock_key(merge_a), derive_lock_key(merge_b)))
        self.assertFalse(locks_conflict(derive_lock_key(merge_a), derive_lock_key(merge_disjoint)))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = _init_temp_git_repo(pathlib.Path(td) / "demo-repo")
            store, _, factory = _setup_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "W1", "priority": 10, "repo": str(repo), "lock_scope": "task/", "status": "PENDING", "model": "helium"},
                        {"id": "W2", "priority": 11, "repo": str(repo), "lock_scope": "task/", "status": "PENDING", "model": "helium"},
                        {"id": "M1", "priority": 12, "repo": str(repo), "lock_scope": "task/", "merge_step": True, "status": "PENDING", "model": "helium"},
                        {"id": "M2", "priority": 13, "repo": str(repo), "lock_scope": "task/", "merge_step": True, "status": "PENDING", "model": "helium"},
                    ],
                },
            )
            res = dispatch_once(store, cfg=DispatcherConfig(dispatch_stagger_sec=(0.0, 0.0)), client_factory=factory)
            dispatched_ids = [d["mission_id"] for d in res["dispatched"]]
            self.assertEqual(dispatched_ids, ["W1", "W2", "M1"])
            self.assertNotEqual(res["dispatched"][0]["worktree_path"], res["dispatched"][1]["worktree_path"])
            skip_map = {s["mission_id"]: s["reason"] for s in res["plan"]["skipped"]}
            self.assertEqual(skip_map["M2"], "lock_conflict")


class PromptSubagentFanoutTest(unittest.TestCase):
    def test_worker_critic_and_harvester_prompts_instruct_invoke_subagent(self):
        root = pathlib.Path("/tmp")
        mission = {
            "id": "NORN-09",
            "title": "Dynamic Concurrency",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "objective": "Scale slots dynamically",
            "done_criteria": "All tests pass",
            "last_task_id": "t_123456",
        }
        worker_p = _build_worker_prompt(mission, root)
        critic_p = build_critic_prompt(mission, root)
        meta_critic_p = meta_build_critic_prompt(mission, root)
        harvester_p = build_harvester_prompt(
            {"signal_id": "sig:abc123", "summary": "Refactor scheduler and tests"},
            "scheduled",
            "ops/verify-harness.sh",
        )
        patrol_opts = _build_patrol_mission_opts(
            {"signal_id": "sig:abc123", "repo_name": "gemini-auto", "repo": "~/repo", "summary": "Audit modules"},
            "scheduled",
        )
        self.assertEqual(critic_p, meta_critic_p)
        self.assertNotIn("invoke_subagent", worker_p)
        for prompt in (critic_p, harvester_p, patrol_opts["objective"]):
            self.assertIn("invoke_subagent", prompt)
            self.assertIn(">=2", prompt)


if __name__ == "__main__":
    unittest.main()
