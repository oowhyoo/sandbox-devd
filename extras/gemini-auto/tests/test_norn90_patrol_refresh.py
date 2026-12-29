import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task.patrol import _append_patrol_log
from task.patrol_leases import refresh_recovered_patrol_accounts


class _FakeCtx:
    def __init__(self, name: str, root: pathlib.Path):
        self.name = name
        self.root = root
        self.sock_path = root / f"{name}.sock"
        self.vnc_port = 6080


class TestNorn90PatrolAccountRefresh(unittest.TestCase):
    def test_transiently_restarting_non_dormant_account_is_refreshed_before_status_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ctx_a = _FakeCtx("worker_a", root)
            ctx_d = _FakeCtx("dormant_b", root)
            ctx_r = _FakeCtx("running_c", root)
            probed = []

            def fake_inspect(ctx, client_factory=None):
                probed.append(ctx.name)
                return {
                    "name": ctx.name,
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.40",
                    "active_leases": 2,
                    "free_slots": 3,
                    "warm_pool": {"ready": True, "hits": 1, "misses": 0},
                }

            entry = {
                "ok": True,
                "ts": "2026-12-28T23:00:00Z",
                "accounts": [
                    {
                        "name": "worker_a",
                        "running": False,
                        "dormant": False,
                        "auth_state": "UNKNOWN",
                        "readiness_reason": "offline",
                        "parity_ready": False,
                        "active_leases": 2,
                        "free_slots": 0,
                    },
                    {
                        "name": "dormant_b",
                        "running": False,
                        "dormant": True,
                        "auth_state": "OK",
                        "readiness_reason": "dormant",
                        "parity_ready": False,
                        "active_leases": 0,
                        "free_slots": 0,
                    },
                    {
                        "name": "running_c",
                        "running": True,
                        "dormant": False,
                        "auth_state": "OK",
                        "readiness_reason": "ok",
                        "parity_ready": True,
                        "active_leases": 1,
                        "free_slots": 4,
                    },
                ],
            }
            with patch("task.patrol_leases.list_accounts", return_value=[ctx_a, ctx_d, ctx_r]):
                recovered = refresh_recovered_patrol_accounts(
                    root, entry, client_factory=lambda _s: None, inspect_fn=fake_inspect,
                )
            _append_patrol_log(root, entry)
            written = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            by_name = {a["name"]: a for a in written["accounts"]}

            self.assertEqual(recovered, ["worker_a"])
            self.assertEqual(probed, ["worker_a"])
            self.assertTrue(by_name["worker_a"]["running"])
            self.assertFalse(by_name["worker_a"]["dormant"])
            self.assertEqual(by_name["worker_a"]["auth_state"], "OK")
            self.assertEqual(by_name["worker_a"]["readiness_reason"], "ok")
            self.assertTrue(by_name["worker_a"]["parity_ready"])
            self.assertEqual(by_name["worker_a"]["free_slots"], 3)
            self.assertFalse(by_name["dormant_b"]["running"])
            self.assertTrue(by_name["dormant_b"]["dormant"])
            self.assertEqual(by_name["dormant_b"]["readiness_reason"], "dormant")
            self.assertTrue(by_name["running_c"]["running"])

    def test_genuinely_stopped_non_dormant_account_stays_running_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ctx_s = _FakeCtx("stopped_a", root)

            def fake_inspect(ctx, client_factory=None):
                return {
                    "name": ctx.name,
                    "running": False,
                    "auth_state": "UNKNOWN",
                    "active_leases": 1,
                    "free_slots": 0,
                }

            entry = {
                "ok": True,
                "ts": "2026-12-28T23:00:00Z",
                "accounts": [
                    {
                        "name": "stopped_a",
                        "running": False,
                        "dormant": False,
                        "auth_state": "UNKNOWN",
                        "readiness_reason": "offline",
                        "parity_ready": False,
                        "active_leases": 1,
                        "free_slots": 0,
                    },
                ],
            }
            with patch("task.patrol_leases.list_accounts", return_value=[ctx_s]):
                recovered = refresh_recovered_patrol_accounts(
                    root, entry, client_factory=lambda _s: None, inspect_fn=fake_inspect,
                )
            _append_patrol_log(root, entry)
            written = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            row = written["accounts"][0]

            self.assertEqual(recovered, [])
            self.assertFalse(row["running"])
            self.assertEqual(row["readiness_reason"], "offline")


if __name__ == "__main__":
    unittest.main()
