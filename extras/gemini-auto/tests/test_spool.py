import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task.dispatcher import build_default_watch_dirs
from task.spool import ensure_spool_dirs, process_spool_inbox, prune_spool_outbox, validate_spool_request


class TestFileSpool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _drop(self, name: str, payload: dict) -> pathlib.Path:
        dirs = ensure_spool_dirs(self.root)
        path = dirs["inbox"] / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_executes_default_trusted_commands_and_writes_outbox(self):
        src = self.work / "a.txt"
        dst = self.work / "b.txt"
        src.write_text("hello spool", encoding="utf-8")
        self._drop(
            "req_cp",
            {"id": "req_cp", "cwd": str(self.work), "argv": ["cp", str(src), str(dst)]},
        )
        res = process_spool_inbox(self.root)
        self.assertEqual(res["count"], 1)
        out_path = ensure_spool_dirs(self.root)["outbox"] / "req_cp.json"
        doc = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "ok")
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual(dst.read_text(encoding="utf-8"), "hello spool")
        self.assertEqual(list(ensure_spool_dirs(self.root)["running"].glob("*")), [])

    def test_blocks_privilege_escalation_by_default(self):
        for cmd in ("sudo", "su", "doas", "pkexec", "/usr/bin/sudo"):
            spec, err = validate_spool_request(
                {"id": "priv1", "cwd": str(self.work), "argv": [cmd, "id"]},
                "priv1",
            )
            self.assertIsNone(spec)
            self.assertTrue(err.startswith("privilege_command_blocked:"), f"cmd={cmd}, err={err}")

    def test_selective_sudo_exemption_hook(self):
        spec, err = validate_spool_request(
            {"id": "sudo_ok", "cwd": str(self.work), "argv": ["sudo", "-n", "systemctl", "status", "caddy"]},
            "sudo_ok",
            allowed_sudo_prefixes=(("systemctl", "status"),),
        )
        self.assertIsNone(err)
        self.assertEqual(spec["id"], "sudo_ok")

    def test_rejects_missing_cwd(self):
        missing = self.work / "does_not_exist"
        self._drop(
            "req_bad_cwd",
            {"id": "req_bad_cwd", "cwd": str(missing), "argv": ["ls"]},
        )
        process_spool_inbox(self.root)
        doc = json.loads((ensure_spool_dirs(self.root)["outbox"] / "req_bad_cwd.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "rejected")
        self.assertEqual(doc["error"], "cwd_not_found")

    def test_timeout_returns_124(self):
        self._drop(
            "req_to",
            {"id": "req_to", "cwd": str(self.work), "argv": ["python3", "-c", "import time; time.sleep(3)"], "timeout_sec": 1},
        )
        process_spool_inbox(self.root)
        doc = json.loads((ensure_spool_dirs(self.root)["outbox"] / "req_to.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "timeout")
        self.assertEqual(doc["exit_code"], 124)

    def test_prune_old_outbox_entries(self):
        out_dir = ensure_spool_dirs(self.root)["outbox"]
        old_file = out_dir / "old.json"
        new_file = out_dir / "new.json"
        old_file.write_text("x" * 100, encoding="utf-8")
        new_file.write_text("y" * 100, encoding="utf-8")
        now = 10_000_000.0
        os.utime(old_file, (now - 31 * 86400, now - 31 * 86400))
        os.utime(new_file, (now - 10, now - 10))
        # Under size threshold: keep even 31-day-old file
        self.assertEqual(prune_spool_outbox(self.root, max_total_bytes=1024, now_ts=now), 0)
        self.assertTrue(old_file.exists())
        # Over size threshold: prune only files older than 30 days
        self.assertEqual(prune_spool_outbox(self.root, max_total_bytes=120, now_ts=now), 1)
        self.assertFalse(old_file.exists())
        self.assertTrue(new_file.exists())

    def test_default_watch_dirs_include_spool_inbox(self):
        watch_dirs = build_default_watch_dirs(self.root)
        self.assertIn(ensure_spool_dirs(self.root)["inbox"], watch_dirs)


    def test_parallel_batch_steps_execute_concurrently_and_preserve_order(self):
        import time as _time
        self._drop(
            "req_batch",
            {
                "id": "req_batch",
                "cwd": str(self.work),
                "parallel": True,
                "steps": [
                    ["python3", "-c", "import time; time.sleep(0.25); print('one')"],
                    ["python3", "-c", "import time; time.sleep(0.25); print('two')"],
                    ["python3", "-c", "import time; time.sleep(0.25); print('three')"],
                ],
            },
        )
        t0 = _time.monotonic()
        res = process_spool_inbox(self.root)
        elapsed = _time.monotonic() - t0
        self.assertEqual(res["count"], 1)
        doc = json.loads((ensure_spool_dirs(self.root)["outbox"] / "req_batch.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "ok")
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual([r["stdout"].strip() for r in doc["results"]], ["one", "two", "three"])
        self.assertLess(elapsed, 0.70)

    def test_batch_steps_reject_privilege_escalation(self):
        spec, err = validate_spool_request(
            {"id": "bad_batch", "cwd": str(self.work), "steps": [["ls"], ["sudo", "id"]]},
            "bad_batch",
        )
        self.assertIsNone(spec)
        self.assertEqual(err, "privilege_command_blocked:sudo")

if __name__ == "__main__":
    unittest.main()
