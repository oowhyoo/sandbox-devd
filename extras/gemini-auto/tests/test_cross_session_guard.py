import pathlib
import tempfile
import unittest
from unittest import mock

from task.service import _try_reuse_session
from task.store import TaskError, TaskStore, merge_chat_url


class CrossSessionGuardTest(unittest.TestCase):
    def test_merge_chat_url_keeps_established_canonical_immutable(self):
        orig = "https://gemini.google.com/app/64c8a9d01bac9c2f"
        hijacked = "https://gemini.google.com/app/a642c47b6c156782"
        bare = "https://gemini.google.com/app"
        self.assertEqual(merge_chat_url(orig, hijacked), orig)
        self.assertEqual(merge_chat_url(orig, bare), orig)
        self.assertEqual(merge_chat_url(bare, orig), orig)
        self.assertEqual(merge_chat_url("", hijacked), hijacked)

    def test_try_reuse_session_releases_drifted_lease_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(root=pathlib.Path(td))
            rec = store.create_task({
                "account": "ultra",
                "lease_id": "ls_drifted",
                "chat_url": "https://gemini.google.com/app/64c8a9d01bac9c2f",
                "requested_title": "GTask L3 Trajectory Miner",
                "title": "GTask L3 Trajectory Miner",
                "role": "meta_audit",
                "status": "ACTIVE",
                "steer_count": 0,
                "max_steers": 5,
            })
            released = []
            with mock.patch("task.service.cmd_send", side_effect=TaskError("ERR_LEASE_URL_MISMATCH", "drifted")), \
                 mock.patch("task.lease_gc.release_task_lease_quietly", side_effect=lambda s, tid, cf: released.append(tid)):
                out = _try_reuse_session(
                    store,
                    {"reuse": True, "account": "ultra", "role": "meta_audit", "prompt": "audit", "model": "neon"},
                    "GTask L3 Trajectory Miner",
                    client_factory=object,
                )
            self.assertEqual(out, {})
            self.assertEqual(released, [rec["task_id"]])


if __name__ == "__main__":
    unittest.main()
