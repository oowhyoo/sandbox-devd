import tempfile
import unittest
from pathlib import Path
from unittest import mock

from task import service
from task.store import TaskError, TaskStore


class M01dReuseErrorHandlingTest(unittest.TestCase):
    def _make_store_with_active_task(self, tmp_dir: str) -> tuple:
        root = Path(tmp_dir)
        store = TaskStore(root=root)
        rec = store.create_task(
            {
                "account": "main",
                "lease_id": "ls_existing",
                "chat_url": "https://gemini.google.com/app/abc123",
                "title": "Daily Audit",
                "requested_title": "Daily Audit",
                "role": "observer",
                "model": "neon",
                "status": "ACTIVE",
                "steer_count": 0,
                "max_steers": 5,
                "idle_timeout_sec": 7200,
            }
        )
        return store, rec

    def test_transient_ipc_errors_reraise_instead_of_spawning_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, _rec = self._make_store_with_active_task(tmp)
            opts = {"reuse": True, "account": "main", "role": "observer", "prompt": "hi", "model": "neon"}
            for code in ("ERR_SUPERVISOR_UNREACHABLE", "ERR_SUPERVISOR_OFFLINE", "ERR_LEASE_SEND_FAILED", "ERR_AUTH_REQUIRED"):
                with self.subTest(code=code):
                    err = TaskError(code, f"boom {code}", 1)
                    with mock.patch.object(service, "cmd_send", side_effect=err):
                        with self.assertRaises(TaskError) as ctx:
                            service._try_reuse_session(store, opts, "Daily Audit", client_factory=lambda _: None)
                    self.assertEqual(ctx.exception.code, code)

    def test_missing_or_exhausted_lease_errors_fall_back_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, _rec = self._make_store_with_active_task(tmp)
            opts = {"reuse": True, "account": "main", "role": "observer", "prompt": "hi", "model": "neon"}
            for code in ("ERR_LEASE_NOT_FOUND", "ERR_STEER_BUDGET_EXCEEDED", "ERR_UNKNOWN_TASK"):
                with self.subTest(code=code):
                    err = TaskError(code, f"gone {code}", 1)
                    with mock.patch.object(service, "cmd_send", side_effect=err):
                        out = service._try_reuse_session(store, opts, "Daily Audit", client_factory=lambda _: None)
                    self.assertEqual(out, {})

    def test_service_reexports_lifecycle_commands(self):
        for name in ("cmd_ls", "cmd_wait", "cmd_prune"):
            self.assertTrue(callable(getattr(service, name)), f"task.service.{name} must be callable")


if __name__ == "__main__":
    unittest.main()
