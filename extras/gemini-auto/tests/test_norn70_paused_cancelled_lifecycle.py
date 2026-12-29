"""Regression tests for NORN-70: PAUSED/CANCELLED exclusions in sentinel, reclamation, and epic."""

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task.epic import (
    DEFAULT_EPICS_FILE,
    EPIC_STATE_PLANNING,
    create_epic,
    materialize_epic_plan,
    read_epics,
)
from task.mission import DEFAULT_MISSIONS_FILE, write_missions_compacted
from task.reclamation import (
    TERMINAL_MISSION_STATUSES,
    _mission_reclaim_targets,
    collect_reclaimable_mission_task_ids,
)
from task.sentinel import (
    detect_repeated_policy_tainted,
    detect_repeated_zero_commit_reopens,
)
from task.store import TaskError, TaskStore, write_json_atomic


class TestSentinelInactiveExclusions(unittest.TestCase):
    def test_zero_commit_reopens_excludes_paused_cancelled_dropped_parked(self):
        missions = [
            {
                "id": "TOT-REFACTOR-05",
                "status": "PAUSED",
                "zero_commit_reopens": 2,
            },
            {
                "id": "M-CANCEL",
                "status": "CANCELLED",
                "zero_commit_reopens": 2,
            },
            {
                "id": "M-DROP",
                "status": "AUTO_DROPPED",
                "zero_commit_reopens": 2,
            },
            {
                "id": "M-PARK",
                "status": "PARKED_NEEDS_DECISION",
                "zero_commit_reopens": 2,
            },
            {
                "id": "M-ACTIVE",
                "status": "IN_PROGRESS",
                "zero_commit_reopens": 1,
            },
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(missions, threshold=2))

        missions.append({"id": "M-ACTIVE-2", "status": "PENDING", "zero_commit_reopens": 1})
        self.assertIsNone(detect_repeated_zero_commit_reopens(missions, threshold=2))

        missions.append({"id": "M-ACTIVE-3", "status": "PENDING", "zero_commit_reopens": 1})
        hit = detect_repeated_zero_commit_reopens(missions, threshold=2)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "repeated_zero_commit_reopens")
        self.assertEqual(hit["count"], 3)
        self.assertEqual(hit["mission_ids"], ["M-ACTIVE", "M-ACTIVE-2", "M-ACTIVE-3"])

    def test_policy_tainted_excludes_paused_cancelled_dropped_parked(self):
        missions = [
            {"id": "M-PAUSED", "status": "PAUSED", "halt_reason": "POLICY_TAINTED"},
            {"id": "M-CANCEL", "status": "CANCELLED", "halt_reason": "POLICY_TAINTED"},
            {"id": "M-DROP", "status": "AUTO_DROPPED", "halt_reason": "POLICY_TAINTED"},
            {"id": "M-PARK", "status": "PARKED_NEEDS_DECISION", "halt_reason": "POLICY_TAINTED"},
            {"id": "M-ACTIVE", "status": "IN_PROGRESS", "halt_reason": "POLICY_TAINTED"},
        ]
        self.assertIsNone(detect_repeated_policy_tainted(missions, threshold=2))

        missions.append({"id": "M-ACTIVE-2", "status": "PENDING", "notes": "POLICY_TAINTED"})
        hit = detect_repeated_policy_tainted(missions, threshold=2)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "repeated_policy_tainted")
        self.assertEqual(hit["count"], 2)
        self.assertEqual(hit["ids"], ["M-ACTIVE", "M-ACTIVE-2"])


class TestReclamationPausedCancelled(unittest.TestCase):
    def test_terminal_mission_statuses_includes_paused_and_cancelled(self):
        self.assertIn("PAUSED", TERMINAL_MISSION_STATUSES)
        self.assertIn("CANCELLED", TERMINAL_MISSION_STATUSES)

    def test_mission_reclaim_targets_and_collect_include_paused_cancelled_last_task_id(self):
        paused = {"id": "M-P", "status": "PAUSED", "last_task_id": "t_p2", "attempt_task_ids": ["t_p1", "t_p2"]}
        cancelled = {"id": "M-C", "status": "CANCELLED", "last_task_id": "t_c1", "attempt_task_ids": ["t_c1"]}
        active = {"id": "M-A", "status": "IN_PROGRESS", "last_task_id": "t_a2", "attempt_task_ids": ["t_a1", "t_a2"]}

        self.assertEqual(_mission_reclaim_targets(paused), ["t_p1", "t_p2"])
        self.assertEqual(_mission_reclaim_targets(cancelled), ["t_c1"])
        self.assertEqual(_mission_reclaim_targets(active), ["t_a1"])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            write_missions_compacted(root / DEFAULT_MISSIONS_FILE, {"missions": [paused, cancelled, active]})
            terminal_ids, superseded_ids = collect_reclaimable_mission_task_ids(root)
            self.assertEqual(terminal_ids, {"t_p1", "t_p2", "t_c1"})
            self.assertEqual(superseded_ids, {"t_a1"})


class TestEpicMaterializeInactiveGuard(unittest.TestCase):
    def _setup_epic(self, tmp: str, epic_id: str, epic_status: str, source_mid: str = "", source_status: str = ""):
        root = pathlib.Path(tmp)
        store = TaskStore(root)
        opts = {
            "id": epic_id,
            "title": "Test Epic",
            "goal": "Test objective",
        }
        if source_mid:
            opts["source_mission_id"] = source_mid
        create_epic(store, opts)
        epath = root / DEFAULT_EPICS_FILE
        doc = read_epics(epath)
        for ep in doc.get("epics") or []:
            if ep.get("id") == epic_id:
                ep["status"] = epic_status
        write_json_atomic(epath, doc)
        if source_mid:
            write_missions_compacted(
                root / DEFAULT_MISSIONS_FILE,
                {"missions": [{"id": source_mid, "status": source_status, "title": "Source"}]},
            )
        return store

    def _minimal_plan(self, epic_id: str) -> dict:
        return {
            "notes": "Test plan",
            "missions": [
                {
                    "id": f"{epic_id}-01",
                    "title": "Child 1",
                    "objective": "Do child 1",
                    "depends_on": [],
                }
            ],
        }

    def test_materialize_rejects_inactive_epic_status(self):
        for st in ("PAUSED", "CANCELLED", "DONE", "HALTED"):
            with self.subTest(epic_status=st), tempfile.TemporaryDirectory() as tmp:
                store = self._setup_epic(tmp, "EPIC-INACT", st)
                with self.assertRaises(TaskError) as ctx:
                    materialize_epic_plan(store, "EPIC-INACT", self._minimal_plan("EPIC-INACT"))
                self.assertEqual(ctx.exception.code, "ERR_EPIC_INACTIVE")

    def test_materialize_rejects_inactive_source_mission_status(self):
        for st in ("PAUSED", "CANCELLED", "DONE", "HALTED"):
            with self.subTest(source_status=st), tempfile.TemporaryDirectory() as tmp:
                store = self._setup_epic(
                    tmp,
                    "EPIC-SRC",
                    EPIC_STATE_PLANNING,
                    source_mid="SRC-01",
                    source_status=st,
                )
                with self.assertRaises(TaskError) as ctx:
                    materialize_epic_plan(store, "EPIC-SRC", self._minimal_plan("EPIC-SRC"))
                self.assertEqual(ctx.exception.code, "ERR_EPIC_INACTIVE")


if __name__ == "__main__":
    unittest.main()
