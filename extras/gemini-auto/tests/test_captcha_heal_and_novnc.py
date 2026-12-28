import asyncio
import json
import os
import pathlib
import stat
import sys
import tempfile
import time
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "app") not in sys.path:
    sys.path.insert(0, str(_ROOT / "app"))

import gauto_ops
from bridge import BridgeConfig, ExtensionBridge


class _FakeProc:
    def __init__(self, rc=0, stdout=""):
        self.returncode = rc
        self.stdout = stdout


class TestBridgeAndOpsAutoNoVnc(unittest.TestCase):
    def test_bridge_auto_enables_novnc_on_captcha_standby_and_disables_on_auto_resume(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            vnc_calls = []
            cfg = BridgeConfig(
                state_dir=state_dir,
                sock_path=state_dir / "sup.sock",
                vnc_toggle_fn=lambda enable: vnc_calls.append(bool(enable)),
            )
            bridge = ExtensionBridge(cfg=cfg)

            async def fake_send(_doc):
                return True

            bridge._send_ws_json = fake_send

            async def run_flow():
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": True,
                        "tabs": [{"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"}],
                    },
                }, 1)
                self.assertEqual(bridge.mode, "standby")
                self.assertEqual(bridge.standby_reason, "captcha_challenge")
                self.assertEqual(vnc_calls, [True])
                st1 = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertTrue(st1.get("vnc_auto_enabled"))

                # Recovery to healthy /app auto-resumes guard and closes noVNC
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": False,
                        "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}],
                    },
                }, 1)
                self.assertEqual(bridge.mode, "guard")
                self.assertEqual(vnc_calls, [True, False])
                st2 = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertFalse(st2.get("vnc_auto_enabled"))

            asyncio.run(run_flow())
            events = [json.loads(line)["kind"] for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertIn("vnc_auto_enabled", events)
            self.assertIn("vnc_auto_disabled", events)

    def test_bridge_auto_enables_novnc_on_auth_required_and_disables_on_guard_switch(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            vnc_calls = []
            cfg = BridgeConfig(
                state_dir=state_dir,
                sock_path=state_dir / "sup.sock",
                vnc_toggle_fn=lambda enable: vnc_calls.append(bool(enable)),
            )
            bridge = ExtensionBridge(cfg=cfg)

            async def fake_send(_doc):
                return True

            bridge._send_ws_json = fake_send

            async def run_flow():
                await bridge._enter_standby("auth_required")
                self.assertEqual(vnc_calls, [True])
                # Switch back to guard via control.json
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "control.json").write_text(
                    json.dumps({"mode": "guard", "ttl_sec": 0, "idle_sec": 0, "max_tabs": 6, "started_at": time.time()}),
                    encoding="utf-8",
                )
                changed = bridge._check_control_file(time.time(), push=True)
                self.assertTrue(changed)
                self.assertEqual(bridge.mode, "guard")
                self.assertEqual(vnc_calls, [True, False])

                # Re-enter auth_required standby, then wake via RPC
                await bridge._enter_standby("auth_required")
                self.assertEqual(vnc_calls, [True, False, True])
                bridge.ws_ready.set()
                bridge.summary["auth_state"] = "OK"
                bridge.summary["captcha_halt"] = False
                woke = await bridge._require_ws_and_env(wake=True)
                self.assertTrue(woke)
                self.assertEqual(bridge.mode, "guard")
                self.assertEqual(vnc_calls, [True, False, True, False])

            asyncio.run(run_flow())

    def test_bridge_does_not_enable_novnc_on_ttl_or_idle_standby(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            vnc_calls = []
            cfg = BridgeConfig(
                state_dir=state_dir,
                sock_path=state_dir / "sup.sock",
                vnc_toggle_fn=lambda enable: vnc_calls.append(bool(enable)),
            )
            bridge = ExtensionBridge(cfg=cfg)

            async def fake_send(_doc):
                return True

            bridge._send_ws_json = fake_send

            async def run_flow():
                await bridge._enter_standby("ttl_expired")
                await bridge._enter_standby("idle_timeout")

            asyncio.run(run_flow())
            self.assertEqual(vnc_calls, [])

    def test_bridge_executes_vnc_ctl_script_start_and_stop(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_dir = root / "state"
            log_file = root / "vnc_actions.log"
            fake_ctl = root / "vnc-ctl.sh"
            fake_ctl.write_text(f"#!/usr/bin/env bash\necho \"$1\" >> \"{log_file}\"\n", encoding="utf-8")
            os.chmod(fake_ctl, os.stat(fake_ctl).st_mode | stat.S_IXUSR)

            cfg = BridgeConfig(
                state_dir=state_dir,
                sock_path=state_dir / "sup.sock",
                vnc_ctl_path=fake_ctl,
            )
            bridge = ExtensionBridge(cfg=cfg)

            async def fake_send(_doc):
                return True

            bridge._send_ws_json = fake_send

            async def run_flow():
                await bridge._enter_standby("captcha_challenge")
                bridge._apply_status_push({
                    "auth_state": "OK",
                    "captcha_halt": False,
                    "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}],
                })
                await bridge._auto_resume_guard()

            asyncio.run(run_flow())
            lines = log_file.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(lines, ["start", "stop"])

    def test_gauto_ops_sync_standby_vnc_toggles_container(self):
        cmds = []

        def fake_runner(cmd, check=True, capture=False):
            cmds.append(list(cmd))
            return _FakeProc(0, "")

        r1 = gauto_ops.sync_standby_vnc(
            "gemini-auto-pro",
            {"mode": "standby", "stop_reason": "captcha_challenge"},
            runner=fake_runner,
        )
        self.assertIs(r1, True)
        self.assertEqual(cmds[-1], ["docker", "exec", "gemini-auto-pro", "/opt/gauto/vnc-ctl.sh", "start"])

        r2 = gauto_ops.sync_standby_vnc(
            "gemini-auto-pro",
            {"mode": "standby", "stop_reason": "auth_required"},
            runner=fake_runner,
        )
        self.assertIs(r2, True)
        self.assertEqual(cmds[-1], ["docker", "exec", "gemini-auto-pro", "/opt/gauto/vnc-ctl.sh", "start"])

        r3 = gauto_ops.sync_standby_vnc(
            "gemini-auto-pro",
            {"mode": "guard", "stop_reason": None, "needs_human_action": False},
            prev_mode="standby",
            runner=fake_runner,
        )
        self.assertIs(r3, False)
        self.assertEqual(cmds[-1], ["docker", "exec", "gemini-auto-pro", "/opt/gauto/vnc-ctl.sh", "stop"])

        before = len(cmds)
        r4 = gauto_ops.sync_standby_vnc(
            "gemini-auto-pro",
            {"mode": "standby", "stop_reason": "ttl_expired"},
            runner=fake_runner,
        )
        self.assertIsNone(r4)
        self.assertEqual(len(cmds), before)


if __name__ == "__main__":
    unittest.main()
