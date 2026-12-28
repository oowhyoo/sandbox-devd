"""Regression tests for NORN-66: gate idle_expiring_quota on unassigned runnable PENDING demand."""

import pathlib
import tempfile
import unittest

from task.sentinel import evaluate_l05_sentinel, filter_sentinel_after_supervision


def _idle_ctx(missions: list, runnable_demand: int, *, repo_blocked=None, current_running: int = 1) -> dict:
    return {
        "snaps": [{"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 0}],
        "acct_quota": {
            "ultra": {"active_leases": 0, "mins_to_5h_reset": 25.0, "current_pct": 10.0, "tier_weight": 5.0},
        },
        "missions": missions,
        "runnable_demand": runnable_demand,
        "current_running": current_running,
        "recent_rows": [],
        "repo_blocked": repo_blocked or [],
    }


class Norn66IdleExpiringPendingDemandTests(unittest.TestCase):
    def test_prunes_idle_expiring_when_final_pending_dispatched_alongside_in_progress(self):
        # Reproduces L3 Run #59: 1 already IN_PROGRESS + 2 PENDING -> both PENDING dispatched.
        missions = [
            {"id": "M-IP", "status": "IN_PROGRESS", "repo": "/tmp/r0"},
            {"id": "M-P1", "status": "PENDING", "repo": "/tmp/r1"},
            {"id": "M-P2", "status": "PENDING", "repo": "/tmp/r2"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(pathlib.Path(td), _idle_ctx(missions, runnable_demand=3, current_running=1))
        self.assertEqual(res["effective_runnable_demand"], 3)
        self.assertEqual(res["effective_pending_demand"], 2)
        self.assertIn("idle_expiring_quota", res["reasons"])

        supervised = {
            "dispatched": [
                {"mission_id": "M-P1", "account": "pro", "model": "helium"},
                {"mission_id": "M-P2", "account": "pro2", "model": "helium"},
            ],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(res, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertNotIn("idle_expiring_quota", filtered["reasons"])

    def test_suppresses_idle_expiring_when_only_in_progress_missions_exist(self):
        missions = [
            {"id": "M-IP1", "status": "IN_PROGRESS", "repo": "/tmp/r1"},
            {"id": "M-IP2", "status": "IN_PROGRESS", "repo": "/tmp/r2"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(pathlib.Path(td), _idle_ctx(missions, runnable_demand=2, current_running=2))
        self.assertEqual(res["effective_runnable_demand"], 2)
        self.assertEqual(res["effective_pending_demand"], 0)
        self.assertFalse(res["triggered"])
        self.assertNotIn("idle_expiring_quota", res["reasons"])

    def test_suppresses_idle_expiring_when_all_pending_are_repo_blocked(self):
        missions = [
            {"id": "M-IP", "status": "IN_PROGRESS", "repo": "/tmp/r0"},
            {"id": "M-BLK", "status": "PENDING", "repo": "/tmp/r1"},
        ]
        blocked = [{"mission_id": "M-BLK", "reason": "repo_unborn_head"}]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                _idle_ctx(missions, runnable_demand=2, repo_blocked=blocked, current_running=1),
            )
        self.assertEqual(res["effective_runnable_demand"], 1)
        self.assertEqual(res["effective_pending_demand"], 0)
        self.assertFalse(res["triggered"])
        self.assertNotIn("idle_expiring_quota", res["reasons"])

    def test_keeps_idle_expiring_when_unassigned_pending_remains_after_dispatch(self):
        missions = [
            {"id": "M-IP", "status": "IN_PROGRESS", "repo": "/tmp/r0"},
            {"id": "M-P1", "status": "PENDING", "repo": "/tmp/r1"},
            {"id": "M-P2", "status": "PENDING", "repo": "/tmp/r2"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(pathlib.Path(td), _idle_ctx(missions, runnable_demand=3, current_running=1))
        self.assertIn("idle_expiring_quota", res["reasons"])

        supervised = {
            "dispatched": [{"mission_id": "M-P1", "account": "pro", "model": "helium"}],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(res, supervised)
        self.assertTrue(filtered["triggered"])
        self.assertIn("idle_expiring_quota", filtered["reasons"])


if __name__ == "__main__":
    unittest.main()
