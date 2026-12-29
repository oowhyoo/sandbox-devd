import json
import pathlib
import tempfile
import unittest
from unittest import mock

from task.exception_wake import (
    DISPATCHER_STATE_FILE,
    REPO_HARNESS_TAMPERED_STREAK_KEY,
    suppress_unconfirmed_harness_tampered,
    update_repo_harness_tampered_streak,
)
from task.meta_audit import META_STATE_FILE
from task.patrol import _run_patrol_supervision
from task.store import TaskStore
from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


def _enable_meta_audit(root: pathlib.Path) -> None:
    (root / META_STATE_FILE).write_text(
        json.dumps({
            "enabled": True,
            "max_runs": 10,
            "runs_completed": 0,
            "min_interval_sec": 0,
            "reactive_cooldown_sec": 0,
            "last_run_ts": 0,
            "last_reactive_ts": 0,
        }),
        encoding="utf-8",
    )


def _read_streak(root: pathlib.Path) -> int:
    path = root / DISPATCHER_STATE_FILE
    if not path.is_file():
        return -1
    doc = json.loads(path.read_text(encoding="utf-8"))
    return int(doc.get(REPO_HARNESS_TAMPERED_STREAK_KEY, 0))


class TestRepoHarnessTamperedPersistence(unittest.TestCase):
    def _run_supervision(self, store, cf, supervised, wake_anoms=None):
        anoms = list(wake_anoms or [])
        state = (anoms, [], {}, {"state": "NORMAL"}, [], [], {"triggered": False})
        with mock.patch("task.patrol.run_mission_tick", return_value=supervised), \
             mock.patch("task.merge_queue.drain_merge_queue", return_value={"committed_repos": []}), \
             mock.patch("task.epic_gate.reconcile_epics_final_gate", return_value=None), \
             mock.patch("task.meta_efficacy.has_ready_p0_mission", return_value=False):
            return _run_patrol_supervision(store, {"supervise": True}, state, cf)

    def test_tick1_suppressed_tick2_fires_and_clear_resets(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root, names=("pro", "pro01"))
            _enable_meta_audit(root)
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            tampered_sup = {
                "ok": True,
                "dispatched": [],
                "skipped": True,
                "reason": "repo_harness_tampered",
                "skipped_blocked": [{"id": "NORN-91", "reason": "repo_harness_tampered"}],
            }

            # Tick 1: supervised still reports repo_harness_tampered (worker dispatch skipped),
            # but exception_wake and reactive L3 MUST be suppressed.
            sup1, ew1, rm1, *_ = self._run_supervision(store, cf, tampered_sup)
            self.assertEqual(sup1["reason"], "repo_harness_tampered")
            self.assertIsNone(ew1)
            self.assertIsNone(rm1)
            self.assertEqual(_read_streak(root), 1)

            # Tick 2 (consecutive): streak reaches 2 -> both exception_wake and reactive L3 fire.
            sup2, ew2, rm2, *_ = self._run_supervision(store, cf, tampered_sup)
            self.assertEqual(sup2["reason"], "repo_harness_tampered")
            self.assertIsNotNone(ew2)
            self.assertEqual(ew2.get("action"), "spawned")
            self.assertIsNotNone(rm2)
            self.assertTrue(rm2.get("triggered"))
            self.assertEqual(_read_streak(root), 2)

            # Clear tick: streak resets to 0.
            clear_sup = {"ok": True, "dispatched": [], "skipped": False, "reason": ""}
            _, ew3, rm3, *_ = self._run_supervision(store, cf, clear_sup)
            self.assertIsNone(ew3)
            self.assertIsNone(rm3)
            self.assertEqual(_read_streak(root), 0)

            # Subsequent transient tick 1 is suppressed again (streak back to 1).
            _, ew4, rm4, *_ = self._run_supervision(store, cf, tampered_sup)
            self.assertIsNone(ew4)
            self.assertIsNone(rm4)
            self.assertEqual(_read_streak(root), 1)

    def test_all_missions_repo_blocked_only_tampered_suppressed_on_tick1(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root, names=("pro",))
            _enable_meta_audit(root)
            sup = {
                "ok": True,
                "dispatched": [],
                "reason": "all_missions_repo_blocked",
                "skipped_blocked": [
                    {"id": "M1", "reason": "repo_harness_tampered"},
                    {"id": "M2", "reason": "repo_harness_tampered"},
                ],
            }
            confirmed1, streak1 = update_repo_harness_tampered_streak(root, [], sup)
            self.assertFalse(confirmed1)
            self.assertEqual(streak1, 1)
            _, eff_sup1 = suppress_unconfirmed_harness_tampered([], sup, confirmed1)
            self.assertEqual(eff_sup1["reason"], "")
            self.assertEqual(eff_sup1["suppressed_reason"], "repo_harness_tampered")

            confirmed2, streak2 = update_repo_harness_tampered_streak(root, [], sup)
            self.assertTrue(confirmed2)
            self.assertEqual(streak2, 2)
            _, eff_sup2 = suppress_unconfirmed_harness_tampered([], sup, confirmed2)
            self.assertEqual(eff_sup2["reason"], "all_missions_repo_blocked")


if __name__ == "__main__":
    unittest.main()
