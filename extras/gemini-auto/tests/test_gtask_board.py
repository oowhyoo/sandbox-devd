import json
import pathlib
import tempfile
import unittest
from unittest import mock

from task.board import (
    _ascii_bar,
    _outcome_snippet,
    _project_name,
    _wait_reason,
    cmd_board,
    format_board_text,
)
from task.cli_ux import GTASK_CMD_ALIASES
from task.store import TaskStore


class GtaskBoardTest(unittest.TestCase):
    def test_ascii_bar_and_helpers(self):
        self.assertEqual(_ascii_bar(0), "[----------]")
        self.assertEqual(_ascii_bar(50), "[#####-----]")
        self.assertEqual(_ascii_bar(99), "[##########]")
        self.assertEqual(_ascii_bar(None), "[??????????]")
        self.assertEqual(_project_name("~/projects/sandbox-devd/extras/gemini-auto/"), "gemini-auto")
        self.assertEqual(_project_name("/home/ffmx_debian/projects/doudizhu-assist"), "doudizhu-assist")
        self.assertEqual(_project_name(""), "general")
        self.assertEqual(_outcome_snippet("  done\n  ok  "), "done ok")
        long_note = "word " * 30
        snip = _outcome_snippet(long_note, max_len=40)
        self.assertTrue(snip.endswith("..."))
        self.assertLessEqual(len(snip), 40)

    def test_wait_reason_priority(self):
        done = {"M1"}
        locks = {("gemini-auto", "task"): "M2"}
        self.assertEqual(_wait_reason({"depends_on": ["M0", "M1"]}, done, locks), "dep:M0")
        self.assertEqual(
            _wait_reason({"repo": "~/x/gemini-auto", "lock_scope": "task/", "depends_on": ["M1"]}, done, locks),
            "lock:M2",
        )
        self.assertEqual(
            _wait_reason({"attempts": 1, "verification_notes": "reopened"}, done, {}),
            "reopened(att=1)",
        )
        self.assertEqual(_wait_reason({"repo": "~/x/other"}, done, locks), "ready")

    def test_cmd_board_and_format_text_grouped(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missions_doc = {
                "done_ids": ["D1", "D2", "D3"],
                "missions": [
                    {
                        "id": "M-ACT",
                        "title": "Add board view",
                        "status": "IN_PROGRESS",
                        "priority": 10,
                        "repo": "/home/u/projects/gemini-auto",
                        "lock_scope": "task/",
                        "model": "helium",
                        "last_account": "pro01",
                        "last_model": "helium",
                        "last_task_id": "t_aaa111",
                    },
                    {
                        "id": "M-LOCK",
                        "title": "Refactor store",
                        "status": "PENDING",
                        "priority": 15,
                        "repo": "~/projects/gemini-auto",
                        "lock_scope": "task/",
                    },
                    {
                        "id": "M-DEP",
                        "title": "GPU retrain",
                        "status": "PENDING",
                        "priority": 12,
                        "repo": "/home/u/projects/doudizhu-assist",
                        "depends_on": ["M-MISSING"],
                    },
                ],
            }
            mpath = root / "missions.json"
            raw_before = json.dumps(missions_doc)
            mpath.write_text(raw_before, encoding="utf-8")

            archive_rows = [
                {"id": "D1", "status": "DONE", "repo": "/home/u/projects/doudizhu-assist", "title": "First", "notes": "Fixed latency tail"},
                {"id": "D2", "status": "DONE", "repo": "~/projects/gemini-auto", "title": "Second", "notes": "Trimmed patrol logs"},
                {"id": "D3", "status": "DONE", "repo": "~/projects/gemini-auto", "title": "Third", "notes": "Quota gated warm pool"},
            ]
            (root / "missions_archive.jsonl").write_text(
                "\n".join(json.dumps(r) for r in archive_rows) + "\n",
                encoding="utf-8",
            )

            fake_snap = {
                "generated_at": "2026-12-26T14:00:00Z",
                "sandboxes": [
                    {"name": "main", "running": False, "auth_state": "OK", "active_leases": 0, "free_slots": 5, "usage": {}, "quota": {}},
                    {
                        "name": "pro",
                        "running": True,
                        "auth_state": "OK",
                        "active_leases": 0,
                        "free_slots": 5,
                        "usage": {"current_pct": 99, "current_reset": "11:44 PM", "weekly_pct": 76},
                        "quota": {"cooldowns": []},
                    },
                    {
                        "name": "pro01",
                        "running": True,
                        "auth_state": "OK",
                        "active_leases": 2,
                        "free_slots": 3,
                        "usage": {"current_pct": 59, "current_reset": "2:06", "weekly_pct": 14},
                        "quota": {"cooldowns": []},
                    },
                ],
                "tasks": [
                    {"task_id": "t_aaa111", "is_generating": True, "turn_seq": 2, "lease_status": "RUNNING"},
                ],
            }
            store = TaskStore(root=root)
            with mock.patch("task.board.cmd_snapshot", return_value=fake_snap):
                board = cmd_board(store, recent=2)

            self.assertTrue(board["ok"])
            self.assertEqual([a["name"] for a in board["accounts"]], ["pro", "pro01"])
            self.assertEqual(board["stopped_accounts"], ["main"])
            self.assertEqual(board["summary"], {"active": 1, "queued": 2, "recent_done": 2, "done_total": 3})
            self.assertEqual(mpath.read_text(encoding="utf-8"), raw_before)

            ga = board["projects"]["gemini-auto"]
            self.assertEqual(ga["active"][0]["phase"], "gen t=2")
            self.assertEqual(ga["queued"][0]["wait_reason"], "lock:M-ACT")
            self.assertEqual([r["id"] for r in ga["recent_done"]], ["D3", "D2"])

            ddz = board["projects"]["doudizhu-assist"]
            self.assertEqual(ddz["queued"][0]["wait_reason"], "dep:M-MISSING")
            self.assertEqual(ddz["recent_done"], [])

            txt = format_board_text(board)
            self.assertIn("[##########] 99% 5h (11:44 PM) | wk 76%", txt)
            self.assertIn("slots 2/5 (3 free)", txt)
            self.assertIn("[gemini-auto]", txt)
            self.assertIn("[doudizhu-assist]", txt)
            self.assertIn("Add board view [IN_PROGRESS, gen t=2] pro01/helium (M-ACT)", txt)
            self.assertIn("Third (D3) — Quota gated warm pool", txt)

    def test_cli_aliases_registered(self):
        self.assertIn("b", GTASK_CMD_ALIASES)
        self.assertIn("dashboard", GTASK_CMD_ALIASES)


if __name__ == "__main__":
    unittest.main()
