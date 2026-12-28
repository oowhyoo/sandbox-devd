"""Regression tests for NORN-67: gate concurrency_starvation on pending_demand and credit dispatched_count."""

import json
import pathlib
import tempfile
import unittest

from task.meta_audit import _partition_demand_samples, _row_running_count as meta_row_running_count
from task.patrol import _compact_patrol_log_entry
from task.sentinel import (
    _row_running_count,
    detect_concurrency_starvation,
    evaluate_l05_sentinel,
    filter_sentinel_after_supervision,
)


def _starvation_ctx(
    missions: list,
    runnable_demand: int,
    *,
    recent_rows=None,
    current_running: int = 0,
    repo_blocked=None,
) -> dict:
    return {
        "snaps": [{"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 0}],
        "acct_quota": {},
        "missions": missions,
        "runnable_demand": runnable_demand,
        "current_running": current_running,
        "recent_rows": recent_rows if recent_rows is not None else [
            {"runnable_demand": 2, "running": 0},
            {"runnable_demand": 2, "running": 0},
        ],
        "repo_blocked": repo_blocked or [],
    }


class Norn67ConcurrencyStarvationGateTests(unittest.TestCase):
    def test_zero_pending_with_in_progress_turn_completed_does_not_fire_starvation(self):
        missions = [
            {"id": "M-IP1", "status": "IN_PROGRESS", "repo": "/tmp/r1"},
            {"id": "M-IP2", "status": "IN_PROGRESS", "repo": "/tmp/r2"},
        ]
        tasks = [
            {"task_id": "t1", "status": "TURN_COMPLETED"},
            {"task_id": "t2", "status": "TURN_COMPLETED"},
        ]
        ctx = _starvation_ctx(missions, runnable_demand=2, current_running=0)
        ctx["tasks"] = tasks
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(pathlib.Path(td), ctx)
        self.assertEqual(res["effective_runnable_demand"], 2)
        self.assertEqual(res["effective_pending_demand"], 0)
        self.assertNotIn("concurrency_starvation", res["reasons"])
        self.assertFalse(res["triggered"])

    def test_prunes_starvation_when_demand_exhausted_without_worker_dispatch(self):
        # 2 IN_PROGRESS + 1 PENDING, PENDING is repo_blocked -> pending_demand exhausted to 0
        # even though remaining runnable_demand (3 - 1 = 2) is still >= SENTINEL_STARVATION_DEMAND.
        sentinel = {
            "triggered": True,
            "findings": [
                {"kind": "concurrency_starvation", "ticks": 3, "runnable_demand": 3, "running": 0},
            ],
            "reasons": ["concurrency_starvation"],
            "trigger_reason": "l05_sentinel:concurrency_starvation",
            "effective_runnable_demand": 3,
            "effective_pending_demand": 1,
        }
        supervised = {
            "dispatched": [],
            "repo_blocked": [{"mission_id": "M-BLK", "reason": "repo_unborn_head"}],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertNotIn("concurrency_starvation", filtered["reasons"])


class Norn67DispatchTickRunningCountTests(unittest.TestCase):
    def test_row_running_count_credits_dispatched_count_when_running_absent(self):
        row = {
            "runnable_demand": 2,
            "active_tasks": [{"status": "TURN_COMPLETED"}],
            "dispatched_count": 2,
        }
        self.assertEqual(_row_running_count(row), 2)
        self.assertEqual(meta_row_running_count(row), 2)

        row_mixed = {
            "runnable_demand": 3,
            "active_tasks": [{"status": "RUNNING"}, {"status": "DONE"}],
            "dispatched_count": 2,
        }
        self.assertEqual(_row_running_count(row_mixed), 3)
        self.assertEqual(meta_row_running_count(row_mixed), 3)

    def test_row_running_count_prefers_explicit_running_and_ignores_invalid_dispatched_count(self):
        self.assertEqual(_row_running_count({"running": 1, "dispatched_count": 2}), 1)
        self.assertEqual(_row_running_count({"active_tasks": [], "dispatched_count": True}), 0)
        self.assertEqual(_row_running_count({"active_tasks": [], "dispatched_count": -1}), 0)

    def test_dispatch_tick_prevents_false_starvation_and_credits_meta_audit(self):
        comp = _compact_patrol_log_entry({
            "ok": True,
            "ts": "2026-12-28T07:00:00Z",
            "runnable_demand": 2,
            "active_tasks": [],
            "supervised": {"dispatched": [{"mission_id": "M1"}, {"mission_id": "M2"}]},
        })
        self.assertEqual(comp["dispatched_count"], 2)
        self.assertIsNone(
            detect_concurrency_starvation([comp, comp], current_demand=2, current_running=0, min_ticks=3)
        )
        counts, demand_counts, _, _, _ = _partition_demand_samples([comp])
        self.assertEqual(counts, [2])
        self.assertEqual(demand_counts, [2])


if __name__ == "__main__":
    unittest.main()
