import json
import pathlib
import tempfile
import unittest

from account_ctx import AccountContext
from task.patrol import cmd_patrol, cmd_quota
from task.quota import QuotaStore, detect_quota_signal
from task.router import select_target_with_quota
from task.service import cmd_new
from task.store import TaskError, TaskStore


class _FakeClient:
    def __init__(self, state_map):
        self._state_map = state_map

    def __call__(self, sock_path):
        name = pathlib.Path(sock_path).parent.parent.name
        return self._state_map[name]


class _AcctStub:
    def __init__(self, name, auth_state="OK", leases=None, response="All good"):
        self.name = name
        self.auth_state = auth_state
        self.leases = dict(leases or {})
        self.response = response
        self.created = []
        self.sent = []
        self.released = []

    def health(self):
        if self.auth_state == "CAPTCHA_HALT":
            return 503, {"ok": False, "error": {"code": "ERR_CAPTCHA_HALT", "message": "captcha"}}
        return 200, {"ok": True, "auth_state": self.auth_state, "active_leases": len(self.leases)}

    def wake_supervisor(self):
        self.wakes = getattr(self, "wakes", 0) + 1
        return 200, {"ok": True}

    def get_usage(self, force=False, max_age_sec=60):
        return 200, {
            "ok": True,
            "usage": {
                "plan": "PRO",
                "current_pct": 18,
                "current_reset": "Resets at 1:44 PM",
                "weekly_pct": 65,
            },
        }

    def list_leases(self):
        return 200, {"ok": True, "leases": list(self.leases.values())}

    def create_lease(self, model, prompt, title="", request_id="", idle_timeout_sec=7200, files=None):
        lid = f"ls_{self.name}_{len(self.created) + 1}"
        rec = {
            "lease_id": lid,
            "chat_url": f"https://gemini.google.com/app/{lid}",
            "desired_title": title,
            "title": title,
            "model": model,
            "status": "TURN_COMPLETED",
            "turn_seq": 1,
            "approvals": 0,
            "latest_response": self.response,
        }
        self.leases[lid] = rec
        self.created.append((model, prompt, title))
        return 200, dict(rec, ok=True)

    def get_lease(self, lid):
        rec = self.leases.get(lid)
        if not rec:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND"}}
        return 200, {"ok": True, "lease": rec}

    def send_turn(self, lid, prompt, model=None, interrupt=False, title="", request_id="", files=None):
        rec = self.leases[lid]
        rec["turn_seq"] = int(rec.get("turn_seq") or 1) + 1
        if model:
            rec["model"] = model
        self.sent.append((lid, prompt, model))
        return 200, {"ok": True, "turn_seq": rec["turn_seq"], "model": rec["model"], "desired_title": title or rec.get("title", "")}

    def release_lease(self, lid):
        self.leases.pop(lid, None)
        self.released.append(lid)
        return 200, {"ok": True}


def _setup_accounts(root: pathlib.Path, names=("pro", "pro01")):
    cfg = {"default_account": names[0], "accounts": {}}
    for idx, name in enumerate(names):
        acct_dir = root / "accounts" / name
        state_dir = acct_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (acct_dir / "account.json").write_text(json.dumps({"name": name, "vnc_port": 6081 + idx}), encoding="utf-8")
        (state_dir / "status.json").write_text(json.dumps({"running": True, "auth_state": "OK"}), encoding="utf-8")
        cfg["accounts"][name] = {"vnc_port": 6081 + idx}
    (root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


class TestGtaskQuotaAndPatrol(unittest.TestCase):
    def test_detect_quota_signal(self):
        self.assertTrue(detect_quota_signal("You have reached your usage limit for Neon. Try again in 2 hours."))
        self.assertTrue(detect_quota_signal("当前模型已达限额，请稍后再试"))
        self.assertEqual(detect_quota_signal("All 23 unit tests passed cleanly."), "")

    def test_quota_cooldown_and_fallback_routing(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            qstore = QuotaStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            qstore.mark_cooldown("pro", "neon", minutes=45, reason="quota_5h")
            ctx, chosen = select_target_with_quota(root=root, opts={"auto": True, "model": "neon"}, client_factory=cf)
            self.assertEqual(ctx.name, "pro01")
            self.assertEqual(chosen, "neon")

            qstore.mark_cooldown("pro01", "neon", minutes=45, reason="quota_5h")
            with self.assertRaises(TaskError):
                select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "fallback": False}, client_factory=cf)

            ctx2, chosen2 = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "fallback": True}, client_factory=cf)
            self.assertEqual(chosen2, "helium")
            self.assertIn(ctx2.name, ("pro", "pro01"))

    def test_reuse_active_session_by_title(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            first = cmd_new(store, {"auto": True, "model": "helium", "title": "Nightly Patrol", "prompt": "turn 1"}, client_factory=cf)
            second = cmd_new(store, {"auto": True, "model": "helium", "title": "Nightly Patrol", "reuse": True, "prompt": "turn 2"}, client_factory=cf)
            self.assertTrue(second.get("reused"))
            self.assertEqual(second["task_id"], first["task_id"])
            self.assertEqual(len(stubs[first["account"]].created), 1)
            self.assertEqual(len(stubs[first["account"]].sent), 1)

    def test_patrol_detects_captcha_and_quota_and_supervises(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {
                "pro": _AcctStub("pro", auth_state="CAPTCHA_HALT"),
                "pro01": _AcctStub("pro01", auth_state="OK", response="You have reached your limit."),
            }
            cf = _FakeClient(stubs)

            cmd_new(store, {"account": "pro01", "model": "neon", "title": "Heavy Job", "prompt": "go"}, client_factory=cf)
            (root / "patrol_queue.json").write_text(
                json.dumps({"enabled": True, "max_runs": 2, "min_interval_sec": 60, "model": "helium", "title": "Supervisor", "prompt": "check health"}),
                encoding="utf-8",
            )
            res = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["sandbox_alerts"]), 1)
            self.assertEqual(res["sandbox_alerts"][0]["account"], "pro")
            self.assertEqual(len(res["quota_alerts"]), 1)
            self.assertTrue(res["supervised"]["ok"])
            self.assertEqual(res["supervised"]["account"], "pro01")
            self.assertTrue((root / "patrol_status.json").is_file())
            self.assertTrue((root / "patrol_log.jsonl").is_file())

            qres = cmd_quota(store, action="status")
            self.assertTrue(qres["accounts"]["pro"]["cooldowns"])
            self.assertTrue(qres["accounts"]["pro01"]["cooldowns"])

    def test_patrol_proactive_ttl_renewal_and_quota_refresh(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            now = time.time()
            # pro is in guard mode with only 300s of TTL left (<= 1200s margin) -> proactive renew!
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "mode": "guard", "ttl_sec": 7200, "started_at": now - 6900}),
                encoding="utf-8",
            )
            # pro01 is in standby due to idle_timeout -> must be woken!
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "mode": "standby", "stop_reason": "idle_timeout"}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            reasons = {w["account"]: w["prev_reason"] for w in res["guards_woken"]}
            self.assertEqual(reasons.get("pro"), "ttl_renew")
            self.assertEqual(reasons.get("pro01"), "idle_timeout")
            self.assertEqual(stubs["pro"].wakes, 1)
            self.assertEqual(stubs["pro01"].wakes, 1)

            qres = cmd_quota(store, action="status", opts={"refresh": True}, client_factory=cf)
            self.assertEqual(qres["accounts"]["pro"]["chrome_usage"]["current_pct"], 18)


if __name__ == "__main__":
    unittest.main()
