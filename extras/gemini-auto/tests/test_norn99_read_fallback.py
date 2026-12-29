import pathlib
import sys
import tempfile
import unittest

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from account_ctx import add_account
from task.service import cmd_read
from task.store import TaskError, TaskStore


class _StubClient:
    def __init__(self, status_code: int, payload: dict, calls: list):
        self._status_code = status_code
        self._payload = payload
        self._calls = calls

    def get_lease(self, lease_id: str):
        self._calls.append(lease_id)
        return self._status_code, self._payload


class TestReadFallback(unittest.TestCase):
    def _setup(self, tmp: str):
        root = pathlib.Path(tmp)
        ctx = add_account("alpha", root=root)
        store = TaskStore(root=root)
        return root, ctx, store

    def test_released_task_without_transcript_skips_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, store = self._setup(td)
            rec = store.create_task(
                {
                    "account": "alpha",
                    "lease_id": "lease_rel_1",
                    "chat_url": "https://gemini.google.com/app/chat_rel_1",
                    "title": "Released Worker",
                    "model": "neon",
                    "status": "RELEASED",
                    "turn_seq": 3,
                }
            )
            calls = []
            res = cmd_read(
                store,
                rec["task_id"],
                client_factory=lambda _sock: _StubClient(500, {}, calls),
            )
            self.assertEqual(calls, [])
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "RELEASED")
            self.assertTrue(res["lease_released"])
            self.assertEqual(res["latest_response"], "")
            self.assertFalse(res["truncated"])
            self.assertEqual(res["exported_chat_path"], "")
            self.assertEqual(res["turn_seq"], 3)

    def test_released_task_with_exported_transcript_preview_and_full(self):
        with tempfile.TemporaryDirectory() as td:
            _, ctx, store = self._setup(td)
            chat_id = "chat_exp_42"
            chats_dir = ctx.history_dir / "chats"
            chats_dir.mkdir(parents=True, exist_ok=True)
            body = "A" * 60 + "TAIL"
            chat_file = chats_dir / f"{chat_id}.md"
            chat_file.write_text(body, encoding="utf-8")

            rec = store.create_task(
                {
                    "account": "alpha",
                    "lease_id": "lease_rel_2",
                    "chat_url": f"https://gemini.google.com/app/{chat_id}",
                    "title": "Exported Worker",
                    "model": "helium",
                    "status": "RELEASED",
                }
            )
            calls = []
            preview = cmd_read(
                store,
                rec["task_id"],
                full=False,
                max_chars=25,
                client_factory=lambda _sock: _StubClient(500, {}, calls),
            )
            self.assertEqual(calls, [])
            self.assertTrue(preview["ok"])
            self.assertTrue(preview["lease_released"])
            self.assertEqual(preview["latest_response"], body[:25])
            self.assertTrue(preview["truncated"])
            self.assertEqual(preview["exported_chat_path"], str(chat_file))

            full = cmd_read(
                store,
                rec["task_id"],
                full=True,
                max_chars=25,
                client_factory=lambda _sock: _StubClient(500, {}, calls),
            )
            self.assertEqual(full["latest_response"], body)
            self.assertFalse(full["truncated"])

    def test_active_task_404_marks_released_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            _, ctx, store = self._setup(td)
            chat_id = "chat_404_99"
            chats_dir = ctx.history_dir / "chats"
            chats_dir.mkdir(parents=True, exist_ok=True)
            (chats_dir / f"{chat_id}.md").write_text("saved reply", encoding="utf-8")

            rec = store.create_task(
                {
                    "account": "alpha",
                    "lease_id": "lease_404",
                    "chat_url": f"https://gemini.google.com/app/{chat_id}",
                    "title": "Vanished Worker",
                    "model": "neon",
                    "status": "ACTIVE",
                }
            )
            calls = []
            res = cmd_read(
                store,
                rec["task_id"],
                client_factory=lambda _sock: _StubClient(
                    404,
                    {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "gone"}},
                    calls,
                ),
            )
            self.assertEqual(calls, ["lease_404"])
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "RELEASED")
            self.assertTrue(res["lease_released"])
            self.assertEqual(res["latest_response"], "saved reply")
            self.assertEqual(store.get_task(rec["task_id"])["status"], "RELEASED")

    def test_unknown_task_id_still_raises(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, store = self._setup(td)
            with self.assertRaises(TaskError) as cm:
                cmd_read(store, "t_missing", client_factory=lambda _sock: _StubClient(200, {"ok": True}, []))
            self.assertEqual(cm.exception.code, "ERR_UNKNOWN_TASK")

    def test_non_404_bridge_error_still_raises(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, store = self._setup(td)
            rec = store.create_task(
                {
                    "account": "alpha",
                    "lease_id": "lease_500",
                    "chat_url": "https://gemini.google.com/app/chat_500",
                    "title": "Broken Bridge",
                    "model": "neon",
                    "status": "ACTIVE",
                }
            )
            calls = []
            with self.assertRaises(TaskError) as cm:
                cmd_read(
                    store,
                    rec["task_id"],
                    client_factory=lambda _sock: _StubClient(
                        500,
                        {"ok": False, "error": {"code": "ERR_BRIDGE_DOWN", "message": "boom"}},
                        calls,
                    ),
                )
            self.assertEqual(cm.exception.code, "ERR_BRIDGE_DOWN")
            self.assertEqual(store.get_task(rec["task_id"])["status"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
