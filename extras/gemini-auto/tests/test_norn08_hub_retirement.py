import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import account_ctx
import gauto_ops

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))
import bridge


class Norn08HubRetirementTest(unittest.TestCase):
    def test_account_ctx_passive_guard_defaults_false_and_persists_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            worker = account_ctx.add_account("worker-a", root=root)
            self.assertFalse(worker.passive_guard)

            guard = account_ctx.add_account("guard-a", root=root, passive_guard=True)
            self.assertTrue(guard.passive_guard)

            reloaded_worker = account_ctx.resolve_account("worker-a", root=root)
            reloaded_guard = account_ctx.resolve_account("guard-a", root=root)
            self.assertFalse(reloaded_worker.passive_guard)
            self.assertTrue(reloaded_guard.passive_guard)

    def test_gauto_ops_control_propagates_passive_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ctx = account_ctx.AccountContext(
                name="worker-b",
                root=root,
                vnc_port=6081,
                passive_guard=False,
            )
            ctx.state_dir.mkdir(parents=True, exist_ok=True)
            gauto_ops.write_control(ctx, {"mode": "guard", "max_tabs": 4, "passive_guard": False})
            saved = gauto_ops.read_saved_control(ctx)
            self.assertFalse(saved["passive_guard"])

            gauto_ops.write_control(ctx, {"mode": "guard", "max_tabs": 4, "passive_guard": True})
            saved2 = gauto_ops.read_saved_control(ctx)
            self.assertTrue(saved2["passive_guard"])

    def test_bridge_propagates_passive_guard_and_sidebar_hot(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            status_file = state_dir / "status.json"
            control_file = state_dir / "control.json"
            control_file.write_text(
                json.dumps({"mode": "guard", "passive_guard": True}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GAUTO_PASSIVE_GUARD": "0"}, clear=False):
                cfg = bridge.BridgeConfig(state_dir=state_dir, ws_token="test-token")
                srv = bridge.ExtensionBridge(cfg)
                self.assertTrue(srv.passive_guard)
                frame = srv._mode_frame()
                self.assertTrue(frame["passive_guard"])

                srv._apply_status_push({
                    "auth_state": "OK",
                    "signed_in_account": "Piggyback User",
                    "passive_guard": True,
                    "sidebar_hot": [{"url": "https://gemini.google.com/app/abc1234567890", "priority": 2}],
                    "tabs": [
                        {
                            "url": "https://gemini.google.com/app/abc1234567890",
                            "role": "LEASED",
                            "is_hub": False,
                            "state": "WATCHING",
                            "captcha_challenge": False,
                        }
                    ],
                })
                srv.write_status()
                written = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertTrue(written["passive_guard"])
                self.assertEqual(written["signed_in_account"], "Piggyback User")
                self.assertEqual(len(written["sidebar_hot"]), 1)
                self.assertEqual(written["tabs"][0]["role"], "LEASED")
                self.assertFalse(written["tabs"][0]["is_hub"])


if __name__ == "__main__":
    unittest.main()
