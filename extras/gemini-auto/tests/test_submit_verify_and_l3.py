import datetime
import pathlib
import tempfile
import time
import unittest

from account_ctx import add_account
from app.diag_store import LogQuery, append_diag, query_logs
from task.lease_gc import BLANK_TAB_ZOMBIE_SEC, DEFAULT_LEASE_GRACE_SEC, reconcile_live_leases
from task.service import cmd_new
from task.store import TaskStore, write_json_atomic


def _iso_offset(seconds_ago: float, base_ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(base_ts - seconds_ago, tz=datetime.timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _FakeClient:
    def __init__(self, sock_path, state: dict):
        self.sock_path = pathlib.Path(sock_path)
        self.acct = self.sock_path.parent.parent.name
        self.state = state

    def health(self):
        return 200, {
            "ok": True,
            "auth_state": "OK",
            "active_leases": len(self.state["leases"].get(self.acct, {})),
            "ext_version": "4.0.32",
        }

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model, prompt, *, title="", request_id="", idle_timeout_sec=None, files=None):
        self.state["seq"] += 1
        seq = self.state["seq"]
        lid = f"lease_{self.acct}_{seq}"
        now_iso = _iso_offset(0, time.time())
        rec = {
            "lease_id": lid,
            "account": self.acct,
            "model": model,
            "title": title,
            "prompt": prompt,
            "status": "RUNNING",
            "chat_url": f"https://gemini.google.com/app/{seq:016x}",
            "turn_seq": 1,
            "created_at": now_iso,
            "last_activity_at": now_iso,
        }
        self.state["leases"].setdefault(self.acct, {})[lid] = rec
        return 200, {"ok": True, "lease_id": lid, "chat_url": rec["chat_url"], "desired_title": title, "model": model}

    def get_lease(self, lease_id):
        rec = self.state["leases"].get(self.acct, {}).get(lease_id)
        if not rec:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND"}}
        return 200, {"ok": True, "lease": dict(rec)}

    def list_leases(self):
        return 200, {"ok": True, "leases": list(self.state["leases"].get(self.acct, {}).values())}

    def release_lease(self, lease_id):
        removed = self.state["leases"].get(self.acct, {}).pop(lease_id, None)
        self.state["released"].append((self.acct, lease_id))
        if removed is None:
            return 404, {"ok": False}
        return 200, {"ok": True, "released": True}


def _setup_root(tmp: pathlib.Path, accounts=("pro",)) -> tuple:
    state = {"seq": 0, "leases": {}, "released": []}
    ctxs = {}
    for name in accounts:
        ctx = add_account(name, root=tmp)
        ctxs[name] = ctx
        write_json_atomic(
            ctx.status_file,
            {"running": True, "auth_state": "OK", "ws_connected": True, "leases": [], "usage": {"current_pct": 10, "weekly_pct": 15}},
        )

    def _factory(sock_path):
        return _FakeClient(sock_path, state)

    return TaskStore(root=tmp), state, _factory, ctxs


class TestBlankTabZombieGc120s(unittest.TestCase):
    def test_blank_tab_zombie_sec_is_120_and_catches_google_abuse_urls(self):
        self.assertEqual(BLANK_TAB_ZOMBIE_SEC, 120.0)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory, ctxs = _setup_root(root)
            now_ts = 1_700_000_000.0
            stale_130s = _iso_offset(130, now_ts)
            young_90s = _iso_offset(90, now_ts)

            # 1. Bare /app?google_abuse=... aged 130s (>=120s) -> REAP & emit zombie diag
            t_abuse = cmd_new(store, {"account": "pro", "model": "neon", "title": "Abuse Zombie", "role": "critic", "prompt": "c"}, client_factory=factory)
            abuse_url = "https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_EXEMPTION%3DID%3D0123456789abcdef&next=/app/0123456789abcdef"
            store.update_task(t_abuse["task_id"], lambda r: r.update({"created_at": stale_130s, "chat_url": abuse_url}))
            state["leases"]["pro"][t_abuse["lease_id"]].update({"status": "STARTING", "url": abuse_url, "chat_url": abuse_url, "created_at": stale_130s, "is_generating": False})

            # 2. Bare /app aged 90s (<120s) -> KEEP
            t_young = cmd_new(store, {"account": "pro", "model": "neon", "title": "Young Blank", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_young["task_id"], lambda r: r.update({"created_at": young_90s, "chat_url": "https://gemini.google.com/app"}))
            state["leases"]["pro"][t_young["lease_id"]].update({"status": "STARTING", "url": "https://gemini.google.com/app", "chat_url": "https://gemini.google.com/app", "created_at": young_90s, "is_generating": False})

            gc = reconcile_live_leases(store, client_factory=factory, missions_doc={"missions": []}, grace_sec=DEFAULT_LEASE_GRACE_SEC, now_ts=now_ts)
            self.assertEqual(gc["reaped_task_ids"], [t_abuse["task_id"]])
            self.assertEqual(gc["reaped"][0]["reason"], "zombie_blank_tab_starting")
            self.assertEqual(store.get_task(t_young["task_id"])["status"], "ACTIVE")

            diags = query_logs(ctxs["pro"].state_dir, LogQuery(since_sec=3600, limit=50), now=now_ts)
            self.assertTrue(any(d.get("kind") == "zombie_blank_tab_starting" for d in diags))


class TestL3RepeatedSubmitUnconfirmedSentinel(unittest.TestCase):
    def test_detect_repeated_submit_unconfirmed_threshold_and_window(self):
        from task.meta_audit import _sentinel_reactive_trigger
        from task.patrol import cmd_patrol
        from task.sentinel import detect_repeated_submit_unconfirmed, evaluate_l05_sentinel

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory, ctxs = _setup_root(root, accounts=("pro", "ultra"))
            now_ts = time.time()

            # Old events (>1h ago) must be ignored
            for i in range(4):
                append_diag(ctxs["pro"].state_dir, "submit_not_confirmed", "warn", {"lease_id": f"old_{i}"}, now=now_ts - 4000 - i)
            self.assertIsNone(detect_repeated_submit_unconfirmed(root, now_ts=now_ts))

            # Only 2 recent events (<3) -> no alert
            append_diag(ctxs["pro"].state_dir, "submit_not_confirmed", "warn", {"lease_id": "ls_1"}, now=now_ts - 300)
            append_diag(ctxs["ultra"].state_dir, "zombie_blank_tab_starting", "warn", {"lease_id": "ls_2"}, now=now_ts - 200)
            self.assertIsNone(detect_repeated_submit_unconfirmed(root, now_ts=now_ts))

            # 3rd recent event (>=3 within 1h) -> triggers structured alert
            append_diag(ctxs["pro"].state_dir, "zombie_blank_tab_running", "warn", {"lease_id": "ls_3"}, now=now_ts - 100)
            alert = detect_repeated_submit_unconfirmed(root, now_ts=now_ts)
            self.assertIsNotNone(alert)
            self.assertEqual(alert["kind"], "repeated_submit_unconfirmed")
            self.assertEqual(alert["count"], 3)
            self.assertEqual(alert["submit_not_confirmed_count"], 1)
            self.assertEqual(alert["zombie_blank_tab_count"], 2)
            self.assertEqual(alert["accounts"], ["pro", "ultra"])
            self.assertEqual(alert["window_sec"], 3600)

            # Wired into evaluate_l05_sentinel -> L3 reactive trigger
            sres = evaluate_l05_sentinel(root, {"now_ts": now_ts, "missions": [], "tasks": [], "health_anomalies": []})
            self.assertTrue(sres["triggered"])
            self.assertIn("repeated_submit_unconfirmed", sres["reasons"])
            self.assertEqual(_sentinel_reactive_trigger({}, sres), "l05_sentinel:repeated_submit_unconfirmed")

            # Wired end-to-end into cmd_patrol
            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            self.assertTrue(pat["sentinel"]["triggered"])
            self.assertIn("repeated_submit_unconfirmed", pat["sentinel"]["reasons"])


if __name__ == "__main__":
    unittest.main()
