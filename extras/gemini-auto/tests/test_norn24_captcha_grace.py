import asyncio
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "app") not in sys.path:
    sys.path.insert(0, str(_ROOT / "app"))

from bridge import BridgeConfig, ExtensionBridge
from task.patrol import cmd_patrol
from task.store import TaskStore
from task.vnc_ux import (
    DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS,
    has_active_sorry_tab,
    is_account_challenged,
    is_account_live_healthy,
    recover_cleared_challenge_missions,
)


class _HealthyClient:
    def health(self):
        return 200, {"ok": True, "auth_state": "OK", "active_leases": 0}

    def list_leases(self):
        return 200, {"ok": True, "leases": []}

    def get_usage(self, force=False, max_age_sec=300):
        return 200, {"ok": True, "usage": {"current_pct": 10}}

    def wake_supervisor(self):
        return 200, {"ok": True}


class Norn24CaptchaGraceTest(unittest.TestCase):
    def test_bridge_set_mode_includes_captcha_grace_sec_and_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GAUTO_CAPTCHA_GRACE_SEC", None)
                cfg = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
                self.assertEqual(cfg.captcha_grace_sec, 20.0)
                bridge = ExtensionBridge(cfg=cfg)
                self.assertEqual(bridge._mode_frame()["captcha_grace_sec"], 20.0)

            with patch.dict(os.environ, {"GAUTO_CAPTCHA_GRACE_SEC": "35"}, clear=False):
                cfg2 = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
                self.assertEqual(cfg2.captcha_grace_sec, 35.0)
                bridge2 = ExtensionBridge(cfg=cfg2)
                self.assertEqual(bridge2._mode_frame()["captcha_grace_sec"], 35.0)

            with patch.dict(os.environ, {"GAUTO_CAPTCHA_GRACE_SEC": "0"}, clear=False):
                cfg3 = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
                self.assertEqual(cfg3.captcha_grace_sec, 0.0)
                bridge3 = ExtensionBridge(cfg=cfg3)
                self.assertEqual(bridge3._mode_frame()["captcha_grace_sec"], 0.0)

            for bad_val in ("", "   ", "not-a-number", "nan", "inf"):
                with patch.dict(os.environ, {"GAUTO_CAPTCHA_GRACE_SEC": bad_val}, clear=False):
                    cfg_bad = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
                    self.assertEqual(cfg_bad.captcha_grace_sec, 20.0)

            with patch.dict(os.environ, {"GAUTO_CAPTCHA_GRACE_SEC": "-5"}, clear=False):
                cfg_neg = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
                self.assertEqual(cfg_neg.captcha_grace_sec, 0.0)

    def test_bridge_auto_resume_guard_skips_captcha_pending_tabs(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            cfg = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
            bridge = ExtensionBridge(cfg=cfg)
            bridge.mode = "standby"
            bridge.standby_reason = "captcha_challenge"
            bridge.summary["auth_state"] = "OK"
            bridge.summary["captcha_halt"] = False
            bridge.summary["tabs"] = [
                {"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_PENDING"},
            ]
            self.assertTrue(bridge._can_auto_resume_guard())

            bridge.summary["tabs"] = [
                {"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"},
            ]
            self.assertFalse(bridge._can_auto_resume_guard())

    def test_bridge_does_not_halt_or_flag_human_action_during_captcha_pending(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            cfg = BridgeConfig(state_dir=state_dir, sock_path=state_dir / "sup.sock")
            bridge = ExtensionBridge(cfg=cfg)
            sent_frames = []

            async def fake_send(doc):
                sent_frames.append(doc)
                return True

            bridge._send_ws_json = fake_send

            async def run_flow():
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": False,
                        "tabs": [
                            {"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_PENDING", "captcha_challenge": False},
                        ],
                    },
                }, 1)
                st_pending = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(st_pending["mode"], "guard")
                self.assertIsNone(st_pending["stop_reason"])
                self.assertFalse(st_pending["needs_human_action"])

                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": True,
                        "tabs": [
                            {"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT", "captcha_challenge": True},
                        ],
                    },
                }, 1)
                st_halt = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(st_halt["mode"], "standby")
                self.assertEqual(st_halt["stop_reason"], "captcha_challenge")
                self.assertTrue(st_halt["needs_human_action"])

            asyncio.run(run_flow())

    def test_vnc_ux_ignores_captcha_pending_and_flags_captcha_halt(self):
        pending_sorry = {
            "running": True,
            "auth_state": "OK",
            "captcha_halt": False,
            "tabs": [
                {"url": "https://www.google.com/sorry/index?continue=https://gemini.google.com/app", "state": "CAPTCHA_PENDING"},
            ],
        }
        pending_recaptcha = {
            "running": True,
            "auth_state": "OK",
            "captcha_halt": False,
            "tabs": [
                {"url": "https://www.google.com/recaptcha/api2/anchor", "state": "CAPTCHA_PENDING"},
            ],
        }
        self.assertFalse(has_active_sorry_tab(pending_sorry))
        self.assertFalse(has_active_sorry_tab(pending_recaptcha))
        self.assertEqual(is_account_challenged(pending_sorry), (False, ""))
        self.assertEqual(is_account_challenged(pending_recaptcha), (False, ""))
        self.assertTrue(is_account_live_healthy(pending_sorry))

        confirmed_halt = {
            "running": True,
            "auth_state": "OK",
            "captcha_halt": True,
            "tabs": [
                {"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"},
            ],
        }
        self.assertTrue(has_active_sorry_tab(confirmed_halt))
        self.assertEqual(is_account_challenged(confirmed_halt), (True, "captcha_challenge"))
        self.assertFalse(is_account_live_healthy(confirmed_halt))

    def test_recover_cleared_challenge_missions_respects_retry_cap_and_captcha_pending(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            mpath = root / "missions.json"
            doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M-CAP-OK", "status": "HALTED", "last_halt_reason": "captcha_challenge", "attempts": 1, "max_attempts": 3, "last_account": "pro", "avoid_account": "pro"},
                    {"id": "M-CAP-HALT", "status": "HALTED", "last_halt_reason": "CAPTCHA_HALT", "attempts": 0, "max_attempts": 3, "last_account": "pro"},
                    {"id": "M-CAP-CAPPED", "status": "HALTED", "last_halt_reason": "captcha_challenge", "captcha_recovery_attempts": DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS, "last_account": "pro"},
                    {"id": "M-AUTH", "status": "HALTED", "last_halt_reason": "auth_required", "attempts": 1, "max_attempts": 3, "last_account": "pro"},
                    {"id": "M-STILL-BAD", "status": "HALTED", "last_halt_reason": "captcha_challenge", "attempts": 1, "max_attempts": 3, "account": "ultra", "last_account": "ultra"},
                ],
            }
            mpath.write_text(json.dumps(doc), encoding="utf-8")
            snaps = [
                {"name": "pro", "running": True, "auth_state": "OK", "captcha_halt": False, "tabs": [{"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_PENDING"}]},
                {"name": "ultra", "running": True, "auth_state": "OK", "captcha_halt": True, "tabs": [{"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"}]},
            ]
            recovered = recover_cleared_challenge_missions(store, snaps)
            self.assertEqual([r["mission_id"] for r in recovered], ["M-CAP-OK", "M-CAP-HALT"])

            updated = {m["id"]: m for m in json.loads(mpath.read_text(encoding="utf-8"))["missions"]}
            self.assertEqual(updated["M-CAP-OK"]["status"], "PENDING")
            self.assertNotIn("last_halt_reason", updated["M-CAP-OK"])
            self.assertNotIn("avoid_account", updated["M-CAP-OK"])
            self.assertEqual(updated["M-CAP-OK"]["captcha_recovery_attempts"], 1)
            self.assertEqual(updated["M-CAP-HALT"]["status"], "PENDING")
            self.assertEqual(updated["M-CAP-CAPPED"]["status"], "HALTED")
            self.assertEqual(updated["M-AUTH"]["status"], "HALTED")
            self.assertEqual(updated["M-STILL-BAD"]["status"], "HALTED")

    def test_patrol_auto_recovers_transient_captcha_halted_mission(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            acct_dir = root / "accounts" / "pro"
            state_dir = acct_dir / "state"
            state_dir.mkdir(parents=True)
            (acct_dir / "account.json").write_text(json.dumps({"name": "pro", "vnc_port": 6081}), encoding="utf-8")
            (state_dir / "status.json").write_text(json.dumps({
                "running": True,
                "mode": "guard",
                "auth_state": "OK",
                "captcha_halt": False,
                "ws_connected": True,
                "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}],
            }), encoding="utf-8")
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "version": 1,
                "missions": [
                    {"id": "M-TRANSIENT", "status": "HALTED", "last_halt_reason": "captcha_challenge", "attempts": 1, "max_attempts": 3, "last_account": "pro"},
                ],
            }), encoding="utf-8")

            store = TaskStore(root=root)
            res = cmd_patrol(
                store,
                opts={"supervise": False, "vnc_opts": {"vnc_runner": lambda *a, **k: (0, "", "")}},
                client_factory=lambda _sock: _HealthyClient(),
            )

            self.assertEqual(res.get("captcha_missions_recovered"), ["M-TRANSIENT"])
            saved = json.loads(mpath.read_text(encoding="utf-8"))["missions"][0]
            self.assertEqual(saved["status"], "PENDING")


if __name__ == "__main__":
    unittest.main()
