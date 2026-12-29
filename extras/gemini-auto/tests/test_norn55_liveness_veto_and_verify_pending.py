"""Regression tests for NORN-55: DOM/devd liveness vetoes and VERIFY_PENDING exclusion."""

import pathlib
import tempfile
import unittest
from unittest.mock import patch

from task.dispatcher import DispatcherConfig, _transition_completed_mission
from task.reclamation import WORKER_ACTIVE_WORKTREE_GRACE_SEC, worker_turn_completed_grace_reason
from task.sentinel import detect_repeated_zero_commit_reopens
from task.store import TaskStore


class TestNorn55LivenessVetoes(unittest.TestCase):
    def _stale_snap(self, **extra):
        snap = {
            "status": "TURN_COMPLETED",
            "turn_completed_at": "2026-01-01T00:00:00+00:00",
            "latest_response": "Done.",
            "turn_seq": 3,
        }
        snap.update(extra)
        return snap

    def _now_past_grace(self):
        # 2026-01-01T00:00:00Z = 1767225600.0
        return 1767225600.0 + WORKER_ACTIVE_WORKTREE_GRACE_SEC + 120.0

    def test_dom_liveness_signals_veto_turn_completed(self):
        now_ts = self._now_past_grace()
        cases = [
            {"is_generating": True},
            {"has_pending_card": True},
            {"active_streams": 1},
            {"dom_state": "THINKING"},
            {"dom_state": "tool_running"},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                reason = worker_turn_completed_grace_reason(
                    {},
                    self._stale_snap(**extra),
                    {},
                    now_ts=now_ts,
                    recent_devd_sids={},
                )
                self.assertTrue(reason, f"Expected grace veto for {extra}")

    def test_recent_devd_sid_activity_vetoes_via_chat_url(self):
        now_ts = self._now_past_grace()
        sid = "abcdef0123456789"
        snap = self._stale_snap(chat_url=f"https://gemini.google.com/app/{sid}")
        reason = worker_turn_completed_grace_reason(
            {},
            snap,
            {},
            now_ts=now_ts,
            recent_devd_sids={sid: now_ts - 60.0},
        )
        self.assertTrue(reason)

    def test_stale_devd_sid_activity_does_not_veto(self):
        now_ts = self._now_past_grace()
        sid = "abcdef0123456789"
        snap = self._stale_snap(chat_url=f"https://gemini.google.com/app/{sid}")
        reason = worker_turn_completed_grace_reason(
            {},
            snap,
            {},
            now_ts=now_ts,
            recent_devd_sids={sid: now_ts - WORKER_ACTIVE_WORKTREE_GRACE_SEC - 5.0},
        )
        self.assertEqual(reason, "")

    def test_explicit_recent_devd_sids_avoids_file_read(self):
        now_ts = self._now_past_grace()
        sid = "abcdef0123456789"
        snap = self._stale_snap(chat_url=f"https://gemini.google.com/app/{sid}")
        with patch("task.reclamation.load_recent_devd_sid_ts") as mock_load:
            reason = worker_turn_completed_grace_reason(
                {},
                snap,
                {},
                now_ts=now_ts,
                recent_devd_sids={},
            )
        self.assertEqual(reason, "")
        mock_load.assert_not_called()

    def test_loads_recent_devd_sids_when_not_passed(self):
        now_ts = self._now_past_grace()
        sid = "abcdef0123456789"
        snap = self._stale_snap(chat_url=f"https://gemini.google.com/app/{sid}")
        with patch("task.reclamation.load_recent_devd_sid_ts", return_value={sid: now_ts - 30.0}) as mock_load:
            reason = worker_turn_completed_grace_reason({}, snap, {}, now_ts=now_ts)
        self.assertTrue(reason)
        mock_load.assert_called_once()
        self.assertEqual(mock_load.call_args.kwargs.get("window_sec"), WORKER_ACTIVE_WORKTREE_GRACE_SEC)


class TestNorn55VerifyPendingExclusion(unittest.TestCase):
    def test_detect_repeated_zero_commit_reopens_excludes_verify_pending(self):
        missions = [
            {
                "id": "NORN-54",
                "status": "VERIFY_PENDING",
                "attempts": 2,
                "reopen_count": 1,
                "zero_commit_reopens": 2,
                "reopen_reason": "worktree_dirty_and_zero_commits",
            },
            {
                "id": "DOC-CLEANUP-COORD-02",
                "status": "verify_pending",
                "attempts": 3,
                "zero_commit_reopens": 1,
            },
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(missions, threshold=2))

        with_active = missions + [
            {"id": "M-OPEN-1", "status": "PENDING", "zero_commit_reopens": 1},
            {"id": "M-OPEN-2", "status": "IN_PROGRESS", "zero_commit_reopens": 1},
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(with_active, threshold=2))

        with_active.append({"id": "M-OPEN-3", "status": "PENDING", "zero_commit_reopens": 1})
        finding = detect_repeated_zero_commit_reopens(with_active, threshold=2)
        self.assertIsNotNone(finding)
        self.assertEqual(finding["kind"], "repeated_zero_commit_reopens")
        self.assertEqual(finding["count"], 3)
        self.assertEqual(finding["mission_ids"], ["M-OPEN-1", "M-OPEN-2", "M-OPEN-3"])

    def test_transition_completed_mission_resets_zero_commit_reopens(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "NORN-55-TEST",
                "status": "IN_PROGRESS",
                "read_only": True,
                "zero_commit_reopens": 2,
                "reopen_count": 2,
            }
            cfg = DispatcherConfig(dry_run=True, auto_release_completed=False)
            res = _transition_completed_mission(store, mission, "t_test", cfg, lambda *a, **k: None)
            self.assertEqual(res["to"], "VERIFY_PENDING")
            self.assertEqual(mission["status"], "VERIFY_PENDING")
            self.assertEqual(mission["zero_commit_reopens"], 0)
