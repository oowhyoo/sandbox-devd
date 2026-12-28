import datetime
import json
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from account_ctx import add_account
from task.lease_gc import DEFAULT_LEASE_GRACE_SEC, reconcile_live_leases
from task.meta_audit import META_STATE_FILE
from task.patrol import cmd_patrol
from task.sentinel import detect_stalled_verify_pending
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
            "ext_version": "4.2.0",
        }

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model, prompt, *, title="", request_id="", idle_timeout_sec=None, files=None):
        self.state["seq"] += 1
        lid = f"lease_{self.acct}_{self.state['seq']}"
        now_iso = _iso_offset(0, time.time())
        rec = {
            "lease_id": lid,
            "account": self.acct,
            "model": model,
            "title": title,
            "prompt": prompt,
            "status": "RUNNING",
            "chat_url": f"https://gemini.google.com/app/{self.state['seq']:016x}",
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
    for name in accounts:
        ctx = add_account(name, root=tmp)
        write_json_atomic(
            ctx.status_file,
            {"running": True, "auth_state": "OK", "ws_connected": True, "leases": [], "usage": {"current_pct": 10, "weekly_pct": 15}},
        )

    def _factory(sock_path):
        return _FakeClient(sock_path, state)

    return TaskStore(root=tmp), state, _factory


class Norn53FixesTest(unittest.TestCase):
    def test_lease_gc_reaps_blank_tab_zombies_and_preserves_healthy(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            old_iso = _iso_offset(650, now_ts)
            fresh_iso = _iso_offset(120, now_ts)
            real_url = "https://gemini.google.com/app/0123456789abcdef"

            # 1. Critic stuck STARTING on blank /app for >=600s -> REAP
            t_start_z = cmd_new(store, {"account": "pro", "model": "neon", "title": "Critic Z1", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_start_z["task_id"], lambda r: r.update({"created_at": old_iso, "chat_url": "https://gemini.google.com/app"}))
            state["leases"]["pro"][t_start_z["lease_id"]].update({"status": "STARTING", "chat_url": "https://gemini.google.com/app", "created_at": old_iso, "is_generating": False})

            # 2. sync_skills stuck RUNNING on blank /app for >=600s -> REAP
            t_run_z = cmd_new(store, {"account": "pro", "model": "neon", "title": "Sync Z2", "role": "sync_skills", "prompt": "s"}, client_factory=factory)
            store.update_task(t_run_z["task_id"], lambda r: r.update({"created_at": old_iso, "chat_url": "https://gemini.google.com/app"}))
            state["leases"]["pro"][t_run_z["lease_id"]].update({"status": "RUNNING", "chat_url": "https://gemini.google.com/app", "created_at": old_iso, "is_generating": False})

            # 3. Blank tab STARTING <600s old -> KEEP
            t_fresh_blank = cmd_new(store, {"account": "pro", "model": "neon", "title": "Critic Fresh", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_fresh_blank["task_id"], lambda r: r.update({"created_at": fresh_iso, "chat_url": "https://gemini.google.com/app"}))
            state["leases"]["pro"][t_fresh_blank["lease_id"]].update({"status": "STARTING", "chat_url": "https://gemini.google.com/app", "created_at": fresh_iso, "is_generating": False})

            # 4. Old RUNNING with real /app/<16-hex-sid> -> KEEP
            t_real_sid = cmd_new(store, {"account": "pro", "model": "neon", "title": "Critic Real", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_real_sid["task_id"], lambda r: r.update({"created_at": old_iso, "chat_url": real_url}))
            state["leases"]["pro"][t_real_sid["lease_id"]].update({"status": "RUNNING", "chat_url": real_url, "created_at": old_iso, "is_generating": False})

            # 5. Old RUNNING on blank /app but actively generating -> KEEP
            t_gen = cmd_new(store, {"account": "pro", "model": "neon", "title": "Critic Gen", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_gen["task_id"], lambda r: r.update({"created_at": old_iso, "chat_url": "https://gemini.google.com/app"}))
            state["leases"]["pro"][t_gen["lease_id"]].update({"status": "RUNNING", "chat_url": "https://gemini.google.com/app", "created_at": old_iso, "is_generating": True})

            gc = reconcile_live_leases(store, client_factory=factory, missions_doc={"missions": []}, grace_sec=DEFAULT_LEASE_GRACE_SEC, now_ts=now_ts)
            reaped_tids = set(gc["reaped_task_ids"])
            self.assertEqual(reaped_tids, {t_start_z["task_id"], t_run_z["task_id"]})
            self.assertEqual(store.get_task(t_start_z["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_run_z["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_fresh_blank["task_id"])["status"], "ACTIVE")
            self.assertEqual(store.get_task(t_real_sid["task_id"])["status"], "ACTIVE")
            self.assertEqual(store.get_task(t_gen["task_id"])["status"], "ACTIVE")

    def test_sentinel_detect_stalled_verify_pending_live_statuses(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            now_ts = 5000.0
            fresh_iso = _iso_offset(100, now_ts)
            old_iso = _iso_offset(900, now_ts)
            real_url = "https://gemini.google.com/app/abcdef0123456789"
            (root / META_STATE_FILE).write_text(
                json.dumps({"critic_history": {"M-1:1:verify_pending": {"task_id": "t_c1", "ts": 1000}}}),
                encoding="utf-8",
            )
            missions = [{"id": "M-1", "status": "VERIFY_PENDING", "attempts": 1}]

            # RUNNING with real /app/<16-hex-sid> -> active (no deadlock)
            self.assertIsNone(detect_stalled_verify_pending(root, missions, [{"task_id": "t_c1", "status": "RUNNING", "chat_url": real_url, "created_at": old_iso}], now_ts=now_ts))

            # SETTLING with age <600s -> active (no deadlock)
            self.assertIsNone(detect_stalled_verify_pending(root, missions, [{"task_id": "t_c1", "lease_status": "SETTLING", "status": "ACTIVE", "chat_url": "https://gemini.google.com/app", "created_at": fresh_iso}], now_ts=now_ts))

            # Blank-tab STARTING zombie -> NOT active (deadlock flagged)
            hit_starting = detect_stalled_verify_pending(root, missions, [{"task_id": "t_c1", "lease_status": "STARTING", "status": "ACTIVE", "chat_url": "https://gemini.google.com/app", "created_at": old_iso}], now_ts=now_ts)
            self.assertIsNotNone(hit_starting)
            self.assertEqual(hit_starting["mission_ids"], ["M-1"])

            # Blank-tab RUNNING >=600s -> NOT active (deadlock flagged)
            hit_old_blank = detect_stalled_verify_pending(root, missions, [{"task_id": "t_c1", "status": "RUNNING", "chat_url": "https://gemini.google.com/app", "created_at": old_iso}], now_ts=now_ts)
            self.assertIsNotNone(hit_old_blank)
            self.assertEqual(hit_old_blank["mission_ids"], ["M-1"])

            # ACTIVE task with TURN_COMPLETED lease_status -> NOT active (deadlock flagged)
            hit_done = detect_stalled_verify_pending(root, missions, [{"task_id": "t_c1", "status": "ACTIVE", "lease_status": "TURN_COMPLETED", "chat_url": real_url}], now_ts=now_ts)
            self.assertIsNotNone(hit_done)
            self.assertEqual(hit_done["mission_ids"], ["M-1"])

    def test_patrol_checks_dispatcher_stale_after_supervision(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_root(root)
            write_json_atomic(root / "dispatcher_state.json", {"updated_at": _iso_offset(3600, time.time())})
            write_json_atomic(
                root / "missions.json",
                {"config": {"enabled": True}, "missions": [{"id": "M-1", "status": "PENDING", "title": "Pending work"}]},
            )

            def _fake_tick(s, client_factory=None, force=False):
                write_json_atomic(s.root / "dispatcher_state.json", {"updated_at": _iso_offset(0, time.time())})
                return {"ok": True, "dispatched": [], "critics_dispatched": []}

            with mock.patch("task.patrol.run_mission_tick", side_effect=_fake_tick):
                pat = cmd_patrol(store, opts={"supervise": True, "idle": "2h"}, client_factory=factory)

            stale_hits = [a for a in pat["health_anomalies"] if a.get("kind") == "dispatcher_stale"]
            self.assertEqual(stale_hits, [])


if __name__ == "__main__":
    unittest.main()
