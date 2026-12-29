"""Regression tests for NORN-96: reopen_task_id/reopen_at attribution and repeated_zero_commit_reopens threshold."""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from task.sentinel import detect_repeated_zero_commit_reopens
from task.store import TaskStore
from task.trace_bundle import _extract_critic_reject, write_raw_failure_trace_bundle
from task.verify_policy import _apply_pre_critic_requeue, gate_zero_commit_worktree_turn


class _DummyCfg:
    dry_run = True
    auto_release_completed = False


class TestNorn96ReopenTraceAttribution(unittest.TestCase):
    def test_apply_pre_critic_requeue_records_reopen_task_id_and_reopen_at(self):
        mission = {"id": "NORN-96-A", "status": "IN_PROGRESS", "last_task_id": "t_prior"}
        _apply_pre_critic_requeue(
            mission,
            "worktree_dirty_and_zero_commits",
            "Commit required on mission/norn-96-a",
            zero_commits=True,
            task_id="t_reopen_1",
        )
        self.assertEqual(mission["status"], "PENDING")
        self.assertEqual(mission["reopen_task_id"], "t_reopen_1")
        self.assertTrue(str(mission.get("reopen_at") or "").endswith("Z"))
        self.assertEqual(mission["zero_commit_reopens"], 1)

    def test_gate_zero_commit_worktree_turn_persists_reopen_task_id_and_reopen_at(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "NORN-96-B",
                "status": "IN_PROGRESS",
                "worktree_branch": "mission/norn-96-b",
                "last_task_id": "t_old",
            }
            wt_state = {"dirty": False, "ahead": 0, "base_ref": "main"}
            with mock.patch("task.invariants.probe_worktree_verify_state", return_value=wt_state), mock.patch(
                "task.invariants.can_enter_verify", return_value=(False, "zero_commits")
            ):
                res = gate_zero_commit_worktree_turn(store, mission, "t_gate_99", _DummyCfg(), lambda: None)

            self.assertIsNotNone(res)
            self.assertEqual(res["to"], "PENDING")
            self.assertEqual(mission["reopen_task_id"], "t_gate_99")
            self.assertTrue(str(mission.get("reopen_at") or "").endswith("Z"))
            self.assertEqual(mission["zero_commit_reopens"], 1)

    def test_extract_critic_reject_prefers_reopen_fields_over_last_task_and_run_at(self):
        mission = {
            "id": "NORN-94",
            "status": "IN_PROGRESS",
            "last_task_id": "t_new_running",
            "last_run_at": "2026-12-29T16:30:00Z",
            "updated_at": "2026-12-29T16:30:05Z",
            "reopen_task_id": "t_3cefcb",
            "reopen_at": "2026-12-29T16:22:04Z",
            "reopen_reason": "zero_commits",
        }
        trace = _extract_critic_reject(mission, "2026-12-29T16:30:05Z")
        self.assertIsNotNone(trace)
        self.assertEqual(trace["task_id"], "t_3cefcb")
        self.assertEqual(trace["ts"], "2026-12-29T16:22:04Z")

    def test_write_raw_failure_trace_bundle_uses_reopen_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missions = [
                {
                    "id": "NORN-EVO-05",
                    "status": "IN_PROGRESS",
                    "last_task_id": "t_redispatched",
                    "last_run_at": "2026-12-29T16:35:00Z",
                    "updated_at": "2026-12-29T16:35:00Z",
                    "reopen_task_id": "t_1320de",
                    "reopen_at": "2026-12-29T16:22:04Z",
                    "reopen_reason": "zero_commits",
                }
            ]
            (root / "missions.json").write_text(json.dumps({"missions": missions}), encoding="utf-8")
            write_raw_failure_trace_bundle(root, devd_audit_path=root / "missing.jsonl")
            doc = json.loads((root / "audits" / "latest_raw_traces.json").read_text(encoding="utf-8"))
            self.assertEqual(len(doc["traces"]), 1)
            self.assertEqual(doc["traces"][0]["task_id"], "t_1320de")
            self.assertEqual(doc["traces"][0]["ts"], "2026-12-29T16:22:04Z")

    def test_extract_critic_reject_falls_back_when_reopen_fields_absent(self):
        mission = {
            "id": "M-LEGACY",
            "status": "PENDING",
            "last_task_id": "t_legacy",
            "reopen_reason": "L2 Critic REJECT: missing field",
        }
        trace = _extract_critic_reject(mission, "2026-12-27T10:05:00Z")
        self.assertIsNotNone(trace)
        self.assertEqual(trace["task_id"], "t_legacy")
        self.assertEqual(trace["ts"], "2026-12-27T10:05:00Z")


class TestNorn96RepeatedZeroCommitThreshold(unittest.TestCase):
    def test_two_distinct_first_attempt_missions_do_not_trigger(self):
        missions = [
            {"id": "NORN-EVO-05", "status": "IN_PROGRESS", "zero_commit_reopens": 1},
            {"id": "NORN-94", "status": "IN_PROGRESS", "zero_commit_reopens": 1},
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(missions))

    def test_single_mission_with_two_reopens_triggers(self):
        missions = [
            {"id": "NORN-94", "status": "PENDING", "zero_commit_reopens": 2},
        ]
        hit = detect_repeated_zero_commit_reopens(missions)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "repeated_zero_commit_reopens")
        self.assertEqual(hit["count"], 2)
        self.assertEqual(hit["mission_ids"], ["NORN-94"])

    def test_three_distinct_missions_with_one_reopen_each_trigger(self):
        missions = [
            {"id": "M1", "status": "IN_PROGRESS", "zero_commit_reopens": 1},
            {"id": "M2", "status": "PENDING", "zero_commit_reopens": 1},
            {"id": "M3", "status": "IN_PROGRESS", "zero_commit_reopens": 1},
        ]
        hit = detect_repeated_zero_commit_reopens(missions)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "repeated_zero_commit_reopens")
        self.assertEqual(hit["count"], 3)
        self.assertEqual(hit["mission_ids"], ["M1", "M2", "M3"])


if __name__ == "__main__":
    unittest.main()
