import asyncio
import json
import pathlib
import sys
import tempfile
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT / "app") not in sys.path:
    sys.path.insert(0, str(_ROOT / "app"))

import account_ctx
import gauto_ops
from bridge import BridgeConfig, ExtensionBridge
from task.patrol import cmd_patrol
from task.snapshot import cmd_snapshot, format_snapshot_text
from task.store import TaskStore
from task.vnc_ux import (
    VNC_AUTO_STOP_GRACE_SEC,
    build_vnc_url,
    describe_human_action,
    is_account_challenged,
    read_vnc_ux_state,
    reconcile_challenge_vnc,
)


class _FakeClient:
    def __init__(self, health_doc, usage_calls):
        self._health_doc = health_doc
        self._usage_calls = usage_calls

    def health(self):
        return self._health_doc

    def list_leases(self):
        return 200, {"ok": True, "leases": []}

    def get_usage(self, force=False, max_age_sec=300):
        self._usage_calls.append({"force": force, "max_age_sec": max_age_sec})
        return 200, {"ok": True, "usage": {"current_pct": 12}}

    def wake_supervisor(self):
        return 200, {"ok": True}


class Norn07ChallengeUxTest(unittest.TestCase):
    def test_bridge_auto_resumes_guard_after_captcha_and_auth_recovery(self):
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
                # 1) Captcha halt enters standby with stop_reason=captcha_challenge and needs_human_action=True
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": True,
                        "tabs": [{"url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"}],
                    },
                }, 1)
                st1 = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(st1["mode"], "standby")
                self.assertEqual(st1["stop_reason"], "captcha_challenge")
                self.assertTrue(st1["needs_human_action"])
                self.assertEqual(sent_frames[-1]["stop_reason"], "captcha_challenge")

                # 2) Still has /sorry tab -> must NOT auto-resume even if captcha_halt flag flickers
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": False,
                        "tabs": [{"url": "https://www.google.com/sorry/index", "state": "WATCHING"}],
                    },
                }, 1)
                self.assertEqual(bridge.mode, "standby")
                self.assertEqual(bridge.standby_reason, "captcha_challenge")

                # 3) All tabs leave /sorry and auth_state == OK -> auto-resumes guard
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": False,
                        "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}],
                    },
                }, 1)
                st2 = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(st2["mode"], "guard")
                self.assertIsNone(st2["stop_reason"])
                self.assertFalse(st2["needs_human_action"])
                self.assertEqual(sent_frames[-1]["mode"], "guard")
                self.assertIsNone(sent_frames[-1]["stop_reason"])

                # 4) auth_required standby -> AUTO_RESUME_GUARD after auth_state==OK
                await bridge._enter_standby("auth_required")
                self.assertEqual(bridge.mode, "standby")
                self.assertEqual(bridge.standby_reason, "auth_required")
                bridge._apply_status_push({"auth_state": "OK", "captcha_halt": False, "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}]})
                await bridge._handle_ws_message({"type": "AUTO_RESUME_GUARD", "prev_reason": "auth_required"}, 1)
                self.assertEqual(bridge.mode, "guard")
                self.assertIsNone(bridge.standby_reason)

                # 5) Non-challenge standby (ttl_expired) must NOT auto-resume
                await bridge._enter_standby("ttl_expired")
                await bridge._handle_ws_message({
                    "type": "STATUS_PUSH",
                    "summary": {
                        "auth_state": "OK",
                        "captcha_halt": False,
                        "tabs": [{"url": "https://gemini.google.com/app", "state": "WATCHING"}],
                    },
                }, 1)
                self.assertEqual(bridge.mode, "standby")
                self.assertEqual(bridge.standby_reason, "ttl_expired")

            asyncio.run(run_flow())

    def test_vnc_ux_auto_starts_records_lan_url_and_auto_stops_after_30s(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            toggle_calls = []

            def fake_toggle(container, enable):
                toggle_calls.append((container, enable))

            lan_fn = lambda: ["192.168.1.50"]
            challenged_snap = [{
                "name": "alpha",
                "container_name": "gemini-auto-alpha",
                "vnc_port": 6081,
                "running": True,
                "auth_state": "CAPTCHA_HALT",
                "recent_halt_reason": "captcha_challenge",
            }]
            expected_url = "http://192.168.1.50:6081/vnc.html?autoconnect=1&resize=scale"
            self.assertEqual(build_vnc_url(6081, lan_ip_fn=lan_fn), expected_url)

            # T=1000: challenged -> starts noVNC once and records LAN vnc_url + needs_human_action
            r1 = reconcile_challenge_vnc(root, challenged_snap, opts={"now_ts": 1000.0, "vnc_toggle_fn": fake_toggle, "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True)])
            self.assertEqual(len(r1["needs_human_action"]), 1)
            self.assertEqual(r1["needs_human_action"][0]["vnc_url"], expected_url)
            self.assertEqual(r1["actions"][0]["action"], "vnc_started")

            # T=1010: still challenged -> idempotent (no duplicate start)
            r2 = reconcile_challenge_vnc(root, challenged_snap, opts={"now_ts": 1010.0, "vnc_toggle_fn": fake_toggle, "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True)])
            self.assertEqual(r2["actions"], [])

            recovered_snap = [{
                "name": "alpha",
                "container_name": "gemini-auto-alpha",
                "vnc_port": 6081,
                "running": True,
                "auth_state": "OK",
                "recent_halt_reason": "",
            }]

            # T=1020: first tick recovered -> starts 30s grace timer, does not stop yet
            r3 = reconcile_challenge_vnc(root, recovered_snap, opts={"now_ts": 1020.0, "vnc_toggle_fn": fake_toggle, "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True)])
            self.assertEqual(r3["needs_human_action"], [])
            self.assertEqual(r3["actions"], [])

            # T=1049: 29s elapsed (< 30s) -> still keeps noVNC open
            reconcile_challenge_vnc(root, recovered_snap, opts={"now_ts": 1049.0, "vnc_toggle_fn": fake_toggle, "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True)])

            # T=1050: 30s elapsed (>= VNC_AUTO_STOP_GRACE_SEC) -> auto-stops noVNC
            r5 = reconcile_challenge_vnc(root, recovered_snap, opts={"now_ts": 1020.0 + VNC_AUTO_STOP_GRACE_SEC, "vnc_toggle_fn": fake_toggle, "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True), ("gemini-auto-alpha", False)])
            self.assertEqual(r5["actions"][0]["action"], "vnc_stopped")
            self.assertFalse(read_vnc_ux_state(root)["accounts"]["alpha"]["vnc_active"])

    def test_rechallenge_during_grace_resets_auto_stop_timer(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            toggle_calls = []
            lan_fn = lambda: ["10.0.0.9"]
            chal = [{"name": "beta", "vnc_port": 6082, "running": True, "auth_state": "AUTH_REQUIRED", "recent_halt_reason": "auth_required"}]
            ok = [{"name": "beta", "vnc_port": 6082, "running": True, "auth_state": "OK", "recent_halt_reason": ""}]

            reconcile_challenge_vnc(root, chal, opts={"now_ts": 100.0, "vnc_toggle_fn": lambda c, e: toggle_calls.append((c, e)), "lan_ip_fn": lan_fn})
            reconcile_challenge_vnc(root, ok, opts={"now_ts": 110.0, "vnc_toggle_fn": lambda c, e: toggle_calls.append((c, e)), "lan_ip_fn": lan_fn})
            # Re-challenged at t=125 -> clears recovered_at, no stop
            reconcile_challenge_vnc(root, chal, opts={"now_ts": 125.0, "vnc_toggle_fn": lambda c, e: toggle_calls.append((c, e)), "lan_ip_fn": lan_fn})
            self.assertEqual(toggle_calls, [("gemini-auto-beta", True)])
            self.assertIsNone(read_vnc_ux_state(root)["accounts"]["beta"]["recovered_at"])

    def test_patrol_snapshot_and_gauto_status_surface_vnc_url_and_pause_usage_probe(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            acct_dir = root / "accounts" / "alpha"
            (acct_dir / "state").mkdir(parents=True, exist_ok=True)
            (acct_dir / "account.json").write_text(json.dumps({"name": "alpha", "vnc_port": 6081}), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({"default_account": "alpha", "accounts": {"alpha": {"vnc_port": 6081}}}), encoding="utf-8")
            (acct_dir / "state" / "status.json").write_text(json.dumps({
                "running": True,
                "mode": "standby",
                "stop_reason": "captcha_challenge",
                "auth_state": "OK",
                "needs_human_action": True,
                "active_leases": 0,
                "tabs": [{"role": "HUB", "url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT", "title": "Sorry"}],
            }), encoding="utf-8")

            toggle_calls = []
            usage_calls = []
            store = TaskStore(root=root)

            def client_factory(_sock):
                return _FakeClient((503, {"ok": False, "error": {"code": "ERR_CAPTCHA_HALT"}}), usage_calls)

            res = cmd_patrol(
                store,
                opts={
                    "vnc_opts": {
                        "now_ts": 5000.0,
                        "vnc_toggle_fn": lambda c, e: toggle_calls.append((c, e)),
                        "lan_ip_fn": lambda: ["192.168.8.88"],
                    }
                },
                client_factory=client_factory,
            )
            expected_url = "http://192.168.8.88:6081/vnc.html?autoconnect=1&resize=scale"
            self.assertEqual(toggle_calls, [("gemini-auto-alpha", True)])
            self.assertEqual(usage_calls, [], "Challenged sandbox must skip usage probes during patrol")
            self.assertEqual(res["needs_human_action"][0]["vnc_url"], expected_url)
            self.assertEqual(res["accounts"][0]["needs_human_action"], True)
            self.assertEqual(res["accounts"][0]["vnc_url"], expected_url)
            self.assertEqual(res["sandbox_alerts"][0]["vnc_url"], expected_url)

            # Snapshot surfaces needs_human_action and LAN vnc_url
            snap = cmd_snapshot(store, refresh_usage=True, client_factory=client_factory)
            self.assertEqual(usage_calls, [], "Challenged sandbox must skip usage probes during snapshot")
            self.assertEqual(snap["summary"]["needs_human_action"], 1)
            self.assertEqual(snap["needs_human_action"][0]["vnc_url"], expected_url)
            self.assertTrue(snap["sandboxes"][0]["needs_human_action"])
            self.assertEqual(snap["sandboxes"][0]["vnc_url"], expected_url)
            snap_txt = format_snapshot_text(snap)
            self.assertIn(f"NEEDS_HUMAN_ACTION: {expected_url}", snap_txt)

            # gauto_ops.account_row & format_account_row surface needs_human_action + LAN vnc_url
            ctx = account_ctx.load_account("alpha", root=root)
            row = gauto_ops.account_row(ctx, "alpha", runner=lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "running\n"})())
            self.assertTrue(row["needs_human_action"])
            self.assertEqual(row["vnc_url"], expected_url)
            self.assertIn(f"VNC: {expected_url}", gauto_ops.format_account_row(row))
            self.assertTrue(is_account_challenged({"stop_reason": "auth_required"})[0])
            self.assertEqual(describe_human_action("alpha", 6081, {"auth_state": "OK"})["needs_human_action"], False)


if __name__ == "__main__":
    unittest.main()
