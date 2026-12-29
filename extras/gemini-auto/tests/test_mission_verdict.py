import importlib.machinery
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from task.mission import DEFAULT_MISSIONS_FILE, cmd_mission, read_missions
from task.protocols import build_critic_two_axis_rubric
from task.store import TaskError, TaskStore, write_json_atomic


def _load_gtask():
    repo_dir = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("gtask_verdict_test", str(repo_dir / "gtask"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_missions(root: pathlib.Path, missions: list) -> pathlib.Path:
    mpath = root / DEFAULT_MISSIONS_FILE
    write_json_atomic(
        mpath,
        {"config": {"enabled": True, "target_concurrency": 1}, "missions": missions, "done_ids": []},
    )
    return mpath


class MissionVerdictTest(unittest.TestCase):
    def test_reject_transitions_verify_pending_to_pending_clears_critic_exhausted_and_appends_notes(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mpath = _write_missions(root, [
                {
                    "id": "NORN-X1",
                    "status": "VERIFY_PENDING",
                    "needs_verification": True,
                    "critic_exhausted": True,
                    "halt_reason": "critic_exhausted",
                    "last_halt_reason": "critic_exhausted",
                    "notes": "worker note",
                    "title": "Sample mission",
                }
            ])
            store = TaskStore(root=root)
            res = cmd_mission(
                store,
                action="reject",
                opts={"id": "NORN-X1", "notes": "SPEC_AXIS=FAIL missing edge case"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "reject")
            self.assertEqual(res["status"], "PENDING")
            self.assertFalse(res["needs_verification"])

            doc = read_missions(mpath)
            card = doc["missions"][0]
            self.assertEqual(card["status"], "PENDING")
            self.assertFalse(card["needs_verification"])
            self.assertNotIn("critic_exhausted", card)
            self.assertNotIn("halt_reason", card)
            self.assertNotIn("last_halt_reason", card)
            self.assertIn("worker note", card["notes"])
            self.assertIn("SPEC_AXIS=FAIL missing edge case", card["notes"])

    def test_park_transitions_verify_pending_to_parked_and_appends_notes(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mpath = _write_missions(root, [
                {
                    "id": "NORN-X2",
                    "status": "VERIFY_PENDING",
                    "needs_verification": True,
                    "notes": "initial note",
                    "title": "Ambiguous mission",
                }
            ])
            store = TaskStore(root=root)
            res = cmd_mission(
                store,
                action="park",
                opts={"id": "NORN-X2", "notes": "needs human auth decision"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "park")
            self.assertEqual(res["status"], "PARKED_NEEDS_DECISION")

            doc = read_missions(mpath)
            card = doc["missions"][0]
            self.assertEqual(card["status"], "PARKED_NEEDS_DECISION")
            self.assertFalse(card["needs_verification"])
            self.assertIn("initial note", card["notes"])
            self.assertIn("needs human auth decision", card["notes"])

    def test_reject_and_park_require_verify_pending_and_existing_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_missions(root, [{"id": "NORN-P1", "status": "PENDING", "title": "Not ready"}])
            store = TaskStore(root=root)
            for act in ("reject", "park"):
                with self.subTest(action=act, case="invalid_state"):
                    with self.assertRaises(TaskError) as ctx:
                        cmd_mission(store, action=act, opts={"id": "NORN-P1", "notes": "bad"})
                    self.assertEqual(ctx.exception.code, "ERR_INVALID_TRANSITION")
                with self.subTest(action=act, case="unknown_id"):
                    with self.assertRaises(TaskError) as ctx:
                        cmd_mission(store, action=act, opts={"id": "NOPE", "notes": "bad"})
                    self.assertEqual(ctx.exception.code, "ERR_UNKNOWN_MISSION")
                with self.subTest(action=act, case="missing_id"):
                    with self.assertRaises(TaskError) as ctx:
                        cmd_mission(store, action=act, opts={"notes": "bad"})
                    self.assertEqual(ctx.exception.code, "ERR_INVALID_ARGS")

    def test_cli_mission_reject_and_park_emit_json_and_text(self):
        gtask = _load_gtask()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_missions(root, [
                {"id": "M-REJ", "status": "VERIFY_PENDING", "needs_verification": True, "critic_exhausted": True, "notes": "w1"},
                {"id": "M-PRK", "status": "VERIFY_PENDING", "needs_verification": True, "notes": "w2"},
            ])
            fake_store = TaskStore(root=root)
            with patch.object(gtask, "TaskStore", return_value=fake_store):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = gtask.main(["mission", "reject", "M-REJ", "--notes", "fix tests", "--json"])
                self.assertEqual(rc, 0)
                rej = json.loads(buf.getvalue())
                self.assertEqual(rej["action"], "reject")
                self.assertEqual(rej["status"], "PENDING")

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = gtask.main(["mission", "park", "M-PRK", "--notes", "human decision"])
                self.assertEqual(rc2, 0)
                self.assertIn("PARKED_NEEDS_DECISION", buf2.getvalue())

    def test_critic_rubric_emits_exact_reject_and_park_cli_commands(self):
        rubric = build_critic_two_axis_rubric("NORN-88")
        self.assertIn("devctl -- gtask mission done NORN-88 --verified --notes \"...\"", rubric)
        self.assertIn("devctl -- gtask mission reject NORN-88 --notes \"...\"", rubric)
        self.assertIn("devctl -- gtask mission park NORN-88 --notes \"...\"", rubric)


if __name__ == "__main__":
    unittest.main()
