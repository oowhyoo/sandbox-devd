import json
import os
import pathlib
import tempfile
import time
import unittest

from task.dispatcher import build_default_watch_dirs
from task.spool import (
    ensure_spool_dirs,
    process_spool_inbox,
    prune_spool_outbox,
    validate_spool_request,
)


class TestFileSpool(unittest.TestCase):
    def test_valid_request_executes_and_writes_outbox(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dirs = ensure_spool_dirs(root)
            req = {
                "id": "req_ok_1",
                "cwd": str(root),
                "argv": ["python3", "-c", "print('spool_hello')"],
                "timeout_sec": 15,
            }
            (dirs["inbox"] / "req_ok_1.json").write_text(json.dumps(req), encoding="utf-8")
            summary = process_spool_inbox(root, allowed_roots=[root])
            self.assertEqual(summary["count"], 1)
            self.assertEqual(summary["processed"][0]["status"], "ok")
            self.assertFalse((dirs["inbox"] / "req_ok_1.json").exists())
            self.assertFalse((dirs["running"] / "req_ok_1.json").exists())
            out = json.loads((dirs["outbox"] / "req_ok_1.json").read_text(encoding="utf-8"))
            self.assertEqual(out["exit_code"], 0)
            self.assertIn("spool_hello", out["stdout"])

    def test_rejects_disallowed_commands_and_dangerous_git_flags(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cases = [
                (["sudo", "ls"], "command_not_allowed:sudo"),
                (["bash", "-c", "echo hi"], "command_not_allowed:bash"),
                (["rm", "-rf", "/tmp/x"], "command_not_allowed:rm"),
                (["docker", "restart", "pro"], "command_not_allowed:docker"),
                (["/bin/echo", "hi"], "command_not_allowed:echo"),
                (["git", "commit", "--no-verify", "-m", "x"], "blocked_git_flag"),
                (["systemctl", "restart", "devd"], "systemctl_requires_user_scope"),
                (["systemctl", "--user", "restart", "devd"], "systemctl_readonly_only"),
            ]
            for argv, expected_err in cases:
                spec, err = validate_spool_request({"id": "r1", "cwd": str(root), "argv": argv}, "r1", allowed_roots=[root])
                self.assertIsNone(spec, f"expected rejection for {argv}")
                self.assertEqual(err, expected_err)

    def test_rejects_cwd_outside_allowed_roots_and_writes_rejected_outbox(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "allowed"
            root.mkdir()
            dirs = ensure_spool_dirs(root)
            req = {"id": "req_escape", "cwd": "/etc", "argv": ["ls"]}
            (dirs["inbox"] / "req_escape.json").write_text(json.dumps(req), encoding="utf-8")
            summary = process_spool_inbox(root, allowed_roots=[root])
            self.assertEqual(summary["processed"][0]["status"], "rejected")
            out = json.loads((dirs["outbox"] / "req_escape.json").read_text(encoding="utf-8"))
            self.assertEqual(out["error"], "cwd_outside_allowed_roots")

    def test_timeout_returns_exit_124(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dirs = ensure_spool_dirs(root)
            req = {
                "id": "req_slow",
                "cwd": str(root),
                "argv": ["python3", "-c", "import time; time.sleep(5)"],
                "timeout_sec": 1,
            }
            (dirs["inbox"] / "req_slow.json").write_text(json.dumps(req), encoding="utf-8")
            summary = process_spool_inbox(root, allowed_roots=[root])
            self.assertEqual(summary["processed"][0]["status"], "timeout")
            out = json.loads((dirs["outbox"] / "req_slow.json").read_text(encoding="utf-8"))
            self.assertEqual(out["exit_code"], 124)

    def test_prune_outbox_removes_expired_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dirs = ensure_spool_dirs(root)
            old_file = dirs["outbox"] / "old.json"
            new_file = dirs["outbox"] / "new.json"
            old_file.write_text("{}", encoding="utf-8")
            new_file.write_text("{}", encoding="utf-8")
            old_ts = time.time() - 90000
            os.utime(old_file, (old_ts, old_ts))
            removed = prune_spool_outbox(root, max_age_sec=86400)
            self.assertEqual(removed, 1)
            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())

    def test_default_watch_dirs_include_spool_inbox(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            watch_dirs = build_default_watch_dirs(root)
            self.assertIn(root / "spool" / "inbox", watch_dirs)


if __name__ == "__main__":
    unittest.main()
