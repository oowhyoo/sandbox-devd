"""Regression tests for NORN-57: sentinel idle_expiring_quota demand gating and unborn-HEAD worktree guard."""

import pathlib
import subprocess
import tempfile
import unittest

from task.blocker_routing import classify_human_authority_blocker, collect_needs_human_action
from task.mission import check_worker_repo_readonly, guard_worker_repo
from task.sentinel import evaluate_l05_sentinel


def _idle_expiring_ctx(runnable_demand: int, missions=None, repo_blocked=None) -> dict:
    ctx = {
        "snaps": [{"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 0}],
        "acct_quota": {"ultra": {"active_leases": 0, "mins_to_5h_reset": 45.0, "current_pct": 10.0}},
        "recent_rows": [],
        "runnable_demand": runnable_demand,
        "current_running": 0,
    }
    if missions is not None:
        ctx["missions"] = missions
    if repo_blocked is not None:
        ctx["repo_blocked"] = repo_blocked
    return ctx


class Norn57SentinelDemandGatingTests(unittest.TestCase):
    def test_idle_expiring_quota_suppressed_when_demand_zero(self):
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(pathlib.Path(td), _idle_expiring_ctx(runnable_demand=0, missions=[]))
            self.assertNotIn("idle_expiring_quota", res["reasons"])
            self.assertFalse(res["triggered"])

    def test_idle_expiring_quota_suppressed_when_all_runnable_missions_repo_blocked(self):
        missions = [
            {"id": "M1", "status": "PENDING", "repo": "/tmp/r1"},
            {"id": "M2", "status": "PENDING", "repo": "/tmp/r2"},
        ]
        blocked = [
            {"mission_id": "M1", "reason": "repo_unborn_head", "repo": "/tmp/r1"},
            {"mission_id": "M2", "reason": "repo_commit_blocked", "repo": "/tmp/r2"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                _idle_expiring_ctx(runnable_demand=2, missions=missions, repo_blocked=blocked),
            )
            self.assertNotIn("idle_expiring_quota", res["reasons"])
            self.assertFalse(res["triggered"])

    def test_idle_expiring_quota_fires_when_unblocked_demand_remains(self):
        missions = [
            {"id": "M1", "status": "PENDING", "repo": "/tmp/r1"},
            {"id": "M2", "status": "PENDING", "repo": "/tmp/r2"},
        ]
        blocked = [{"mission_id": "M1", "reason": "repo_unborn_head", "repo": "/tmp/r1"}]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                _idle_expiring_ctx(runnable_demand=2, missions=missions, repo_blocked=blocked),
            )
            self.assertIn("idle_expiring_quota", res["reasons"])
            self.assertTrue(res["triggered"])

    def test_repo_blocked_non_runnable_id_does_not_suppress_runnable_mission(self):
        missions = [{"id": "M1", "status": "PENDING", "repo": "/tmp/r1"}]
        blocked = [{"mission_id": "M99", "reason": "repo_dirty", "repo": "/tmp/r99"}]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                _idle_expiring_ctx(runnable_demand=1, missions=missions, repo_blocked=blocked),
            )
            self.assertIn("idle_expiring_quota", res["reasons"])
            self.assertTrue(res["triggered"])


class Norn57UnbornHeadGuardTests(unittest.TestCase):
    def _init_unborn_repo(self, path: pathlib.Path) -> pathlib.Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
        return path

    def test_check_and_guard_return_repo_unborn_head_for_worktree_mission(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            repo = self._init_unborn_repo(pathlib.Path(td) / "unborn")
            doc = {"config": {"use_worktree": True}, "missions": []}
            mission = {"id": "N57-U1", "repo": str(repo), "worktree": True}

            skip_ro, state_ro = check_worker_repo_readonly(doc, mission)
            self.assertTrue(state_ro["is_git"])
            self.assertFalse(state_ro["head_sha"])
            self.assertIsNotNone(skip_ro)
            self.assertTrue(skip_ro["skipped"])
            self.assertEqual(skip_ro["reason"], "repo_unborn_head")

            skip_gw, wt, _ = guard_worker_repo(doc, mission, root)
            self.assertIsNone(wt)
            self.assertIsNotNone(skip_gw)
            self.assertEqual(skip_gw["reason"], "repo_unborn_head")

    def test_repo_unborn_head_is_eligible_for_needs_human_action(self):
        self.assertTrue(bool(classify_human_authority_blocker("repo_unborn_head")))
        actions = collect_needs_human_action({
            "repo_blocked": [{"mission_id": "N57-U1", "reason": "repo_unborn_head", "repo": "/tmp/unborn"}],
        })
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["target"], "/tmp/unborn")


if __name__ == "__main__":
    unittest.main()
