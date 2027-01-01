import pathlib
import tempfile
import time
import unittest

from task.mission import DEFAULT_MISSIONS_FILE
from task.patrol import _reconcile_completed_mission_roi
from task.quota import QuotaStore
from task.snapshot import _compact_quota
from task.store import write_json_atomic


class QuotaPruneInactiveMissionStartsTest(unittest.TestCase):
    def test_prune_removes_inactive_and_missing_and_preserves_active(self):
        with tempfile.TemporaryDirectory() as td:
            qstore = QuotaStore(root=pathlib.Path(td))
            now_ts = 1_800_000_000.0
            for mid in ("TOT-REFACTOR-04", "TOT-REFACTOR-05", "HALTED-1", "DONE-1", "MISSING-1", "ACTIVE-1", "VERIFY-1"):
                qstore.record_mission_start(mid, "pro", "neon", usage={"current_pct": 10.0, "weekly_pct": 20.0}, now_ts=now_ts - 60)

            removed = qstore.prune_inactive_mission_starts({"ACTIVE-1", "VERIFY-1"})
            self.assertEqual(set(removed), {"TOT-REFACTOR-04", "TOT-REFACTOR-05", "HALTED-1", "DONE-1", "MISSING-1"})
            self.assertEqual(set(qstore.load(now_ts=now_ts)["mission_starts"].keys()), {"ACTIVE-1", "VERIFY-1"})

    def test_prune_does_not_write_when_nothing_removed(self):
        with tempfile.TemporaryDirectory() as td:
            qstore = QuotaStore(root=pathlib.Path(td))
            now_ts = 1_800_000_000.0
            qstore.record_mission_start("ACTIVE-1", "pro", "neon", usage={"current_pct": 10.0, "weekly_pct": 20.0}, now_ts=now_ts - 60)
            before_mtime = qstore.path.stat().st_mtime_ns

            removed = qstore.prune_inactive_mission_starts({"ACTIVE-1"})
            self.assertEqual(removed, [])
            self.assertEqual(qstore.path.stat().st_mtime_ns, before_mtime)

    def test_reconcile_roi_prunes_paused_before_attribution_and_keeps_inflight(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            qstore = QuotaStore(root=root)
            now_ts = time.time()
            start_usage = {"current_pct": 20.0, "weekly_pct": 30.0}
            for mid in (
                "TOT-REFACTOR-04",
                "TOT-REFACTOR-05",
                "PENDING-1",
                "HALTED-1",
                "MISSING-1",
                "NORN-74",
                "NORN-80",
                "NORN-81",
                "NORN-82",
                "NORN-83",
            ):
                qstore.record_mission_start(mid, "pro", "neon", usage=start_usage, now_ts=now_ts - 600)

            write_json_atomic(
                root / DEFAULT_MISSIONS_FILE,
                {
                    "missions": [
                        {"id": "TOT-REFACTOR-04", "status": "PAUSED"},
                        {"id": "TOT-REFACTOR-05", "status": "PAUSED"},
                        {"id": "PENDING-1", "status": "PENDING"},
                        {"id": "HALTED-1", "status": "HALTED"},
                        {"id": "NORN-74", "status": "DONE", "model": "neon", "attempts": 1},
                        {"id": "NORN-80", "status": "IN_PROGRESS"},
                        {"id": "NORN-81", "status": "VERIFY_PENDING"},
                        {"id": "NORN-82", "status": "READY_TO_MERGE"},
                        {"id": "NORN-83", "status": "NEEDS_MERGE"},
                    ]
                },
            )
            snaps = [{"name": "pro", "usage": {"current_pct": 30.0, "weekly_pct": 35.0}}]

            recorded = _reconcile_completed_mission_roi(root, snaps, qstore)
            self.assertEqual(len(recorded), 1)
            rec = recorded[0]
            self.assertEqual(rec["mission_id"], "NORN-74")
            self.assertEqual(set(rec["overlap_ids"]), {"NORN-80", "NORN-81", "NORN-82", "NORN-83"})
            self.assertAlmostEqual(rec["delta_5h_pct"], 10.0)
            self.assertAlmostEqual(rec["attributed_delta_5h_pct"], 2.0)

            remaining = set(qstore.load()["mission_starts"].keys())
            self.assertEqual(remaining, {"NORN-80", "NORN-81", "NORN-82", "NORN-83"})


class SummarizeMissionRoiTest(unittest.TestCase):
    def test_excludes_cache_stale_rows_and_reports_valid_count(self):
        with tempfile.TemporaryDirectory() as td:
            qstore = QuotaStore(root=pathlib.Path(td))
            now_ts = 1_800_000_000.0
            qstore.record_mission_start("VALID-1", "pro", "neon", usage={"current_pct": 10.0, "weekly_pct": 20.0}, now_ts=now_ts - 600)
            qstore.record_mission_done("VALID-1", "pro", end_usage={"current_pct": 14.0, "weekly_pct": 21.0}, opts={"attempt": 1, "now_ts": now_ts - 300})
            qstore.record_mission_start("VALID-2", "pro", "neon", usage={"current_pct": 20.0, "weekly_pct": 22.0}, now_ts=now_ts - 290)
            qstore.record_mission_done("VALID-2", "pro", end_usage={"current_pct": 26.0, "weekly_pct": 25.0}, opts={"attempt": 1, "now_ts": now_ts - 200})

            for i in range(4):
                mid = f"STALE-{i}"
                qstore.record_mission_start(mid, "pro", "neon", usage={"current_pct": 30.0, "weekly_pct": 30.0}, now_ts=now_ts - 190 + i * 20)
                qstore.record_mission_done(mid, "pro", end_usage={"current_pct": 30.0, "weekly_pct": 30.0}, opts={"attempt": 1, "now_ts": now_ts - 180 + i * 20})

            summary = qstore.summarize_mission_roi("pro", now_ts=now_ts)
            self.assertEqual(summary["completed"], 6)
            self.assertEqual(summary["valid_count"], 2)
            self.assertEqual(summary["cache_stale_count"], 4)
            self.assertAlmostEqual(summary["avg_delta_5h_pct"], 5.0)
            self.assertAlmostEqual(summary["avg_attributed_delta_5h_pct"], 5.0)
            self.assertAlmostEqual(summary["avg_delta_weekly_pct"], 2.0)
            self.assertAlmostEqual(summary["total_delta_5h_pct"], 10.0)
            self.assertAlmostEqual(summary["total_delta_weekly_pct"], 4.0)

            compact = _compact_quota({"mission_roi": summary})
            self.assertEqual(
                compact["mission_roi"],
                {
                    "completed": 6,
                    "valid_count": 2,
                    "avg_delta_5h_pct": 5.0,
                    "avg_attributed_delta_5h_pct": 5.0,
                    "avg_delta_weekly_pct": 2.0,
                    "cache_stale_count": 4,
                },
            )

    def test_all_cache_stale_returns_none_averages_and_zero_valid_count(self):
        with tempfile.TemporaryDirectory() as td:
            qstore = QuotaStore(root=pathlib.Path(td))
            now_ts = 1_800_000_000.0
            qstore.record_mission_start("STALE-1", "pro", "neon", usage={"current_pct": 15.0, "weekly_pct": 40.0}, now_ts=now_ts - 120)
            qstore.record_mission_done("STALE-1", "pro", end_usage={"current_pct": 15.0, "weekly_pct": 40.0}, opts={"attempt": 1, "now_ts": now_ts - 60})

            summary = qstore.summarize_mission_roi("pro", now_ts=now_ts)
            self.assertEqual(summary["completed"], 1)
            self.assertEqual(summary["valid_count"], 0)
            self.assertEqual(summary["cache_stale_count"], 1)
            self.assertIsNone(summary["avg_delta_5h_pct"])
            self.assertIsNone(summary["avg_attributed_delta_5h_pct"])
            self.assertIsNone(summary["avg_delta_weekly_pct"])
            self.assertEqual(summary["total_delta_5h_pct"], 0.0)
            self.assertEqual(summary["total_delta_weekly_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
