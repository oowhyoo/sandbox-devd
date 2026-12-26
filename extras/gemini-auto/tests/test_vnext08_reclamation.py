import datetime
import json
import pathlib
import tempfile
import unittest

from account_ctx import add_account
from task.dispatcher import DispatcherConfig, dispatch_once
from task.lifecycle import cmd_prune
from task.patrol import cmd_patrol
from task.quota import QuotaStore
from task.service import cmd_ls, cmd_new, cmd_read, cmd_send
from task.store import TaskStore, utc_now_iso, write_json_atomic


def _iso_ago(seconds: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _FakeLeaseClient:
    def __init__(self, state: dict, acct_name: str):
        self._state = state
        self._acct = acct_name

    def _leases(self) -> dict:
        return self._state["leases"].setdefault(self._acct, {})

    def health(self):
        return 200, {
            "ok": True,
            "auth_state": "OK",
            "active_leases": len(self._leases()),
            "ext_version": "4.2.0",
        }

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model, prompt, title="", request_id="", idle_timeout_sec=7200, files=None):
        _ = (prompt, request_id, files)
        self._state["seq"] += 1
        seq = self._state["seq"]
        lid = f"lease_{self._acct}_{seq}"
        url = f"https://gemini.google.com/app/chat_{lid}"
        now = utc_now_iso()
        self._leases()[lid] = {
            "lease_id": lid,
            "chat_url": url,
            "title": title or f"Chat {lid}",
            "model": model,
            "status": "RUNNING",
            "turn_seq": 1,
            "approvals": 0,
            "is_generating": True,
            "has_pending_card": False,
            "active_streams": 1,
            "last_activity_at": now,
            "idle_timeout_sec": int(idle_timeout_sec or 7200),
            "latest_response": "",
        }
        return 201, {"ok": True, "lease_id": lid, "chat_url": url, "model": model, "desired_title": title}

    def list_leases(self):
        return 200, {"ok": True, "leases": [dict(v) for v in self._leases().values()]}

    def get_lease(self, lease_id):
        lease = self._leases().get(lease_id)
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        if self._state.get("simulate_legacy_get_lease_bump"):
            lease["last_activity_at"] = utc_now_iso()
        return 200, {"ok": True, "lease": dict(lease)}

    def send_turn(self, lease_id, prompt, model=None, interrupt=False, title="", request_id="", files=None):
        _ = (prompt, interrupt, request_id, files)
        lease = self._leases().get(lease_id)
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        lease["turn_seq"] = int(lease.get("turn_seq") or 1) + 1
        lease["status"] = "RUNNING"
        lease["is_generating"] = True
        lease["active_streams"] = 1
        lease["last_activity_at"] = utc_now_iso()
        if model:
            lease["model"] = model
        if title:
            lease["title"] = title
        return 200, {"ok": True, "lease_id": lease_id, "chat_url": lease["chat_url"], "turn_seq": lease["turn_seq"], "model": lease["model"]}

    def release_lease(self, lease_id):
        lease = self._leases().pop(lease_id, None)
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        return 200, {"ok": True, "lease_id": lease_id, "chat_url": lease.get("chat_url", "")}


def _setup_fleet(root: pathlib.Path, accounts_cfg: dict) -> tuple:
    state = {"seq": 0, "leases": {}, "simulate_legacy_get_lease_bump": False}
    sock_to_acct = {}
    for name, cfg in accounts_cfg.items():
        ctx = add_account(name, root=root)
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            ctx.status_file,
            {
                "running": bool(cfg.get("running", True)),
                "auth_state": str(cfg.get("auth_state") or "OK"),
                "mode": "guard",
                "ext_version": "4.2.0",
                "usage": cfg.get("usage"),
            },
        )
        sock_to_acct[str(ctx.sock_path)] = name
        state["leases"][name] = {}

    def _factory(sock_path):
        return _FakeLeaseClient(state, sock_to_acct[str(sock_path)])

    return TaskStore(root=root), state, _factory


def _mark_completed(state: dict, acct: str, lid: str) -> None:
    state["leases"][acct][lid].update({
        "status": "TURN_COMPLETED",
        "is_generating": False,
        "has_pending_card": False,
        "active_streams": 0,
        "latest_response": "Done.",
    })


class VNext08ReclamationTests(unittest.TestCase):
    def test_superseded_attempt_tracked_and_released_on_retry_and_patrol(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_fleet(
                root,
                {
                    "pro01": {"usage": {"current_pct": 10, "weekly_pct": 15}},
                    "pro02": {"usage": {"current_pct": 20, "weekly_pct": 15}},
                },
            )
            mpath = root / "missions.json"
            write_json_atomic(
                mpath,
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M-RETRY", "priority": 10, "repo": "~/r1", "title": "Retryable", "status": "PENDING", "model": "helium"},
                    ],
                },
            )
            r1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            t1 = r1["dispatched"][0]["task_id"]
            a1 = r1["dispatched"][0]["account"]
            l1 = store.get_task(t1)["lease_id"]
            u1 = store.get_task(t1)["chat_url"]
            _mark_completed(state, a1, l1)

            # Re-queue mission as PENDING to simulate retry onto another sandbox
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["status"] = "PENDING"
            write_json_atomic(mpath, doc)

            r2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            t2 = r2["dispatched"][0]["task_id"]
            self.assertNotEqual(t1, t2)
            # t1 was TURN_COMPLETED so it must be released quietly on retry while preserving chat_url
            self.assertEqual(store.get_task(t1)["status"], "RELEASED")
            self.assertEqual(store.get_task(t1)["chat_url"], u1)
            self.assertNotIn(l1, state["leases"][a1])
            doc2 = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual(doc2["missions"][0]["attempt_task_ids"], [t1, t2])

            # Now test retry while prior attempt t2 is STILL RUNNING -> kept until finished, then reclaimed by patrol
            a2 = r2["dispatched"][0]["account"]
            l2 = store.get_task(t2)["lease_id"]
            doc2["missions"][0]["status"] = "PENDING"
            write_json_atomic(mpath, doc2)
            r3 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            t3 = r3["dispatched"][0]["task_id"]
            self.assertIn(l2, state["leases"][a2])
            self.assertEqual(store.get_task(t2)["status"], "ACTIVE")

            # Once t2 transitions to HALTED, patrol reclaims superseded t2 while keeping t3 running
            state["leases"][a2][l2].update({"status": "HALTED", "is_generating": False, "active_streams": 0})
            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            self.assertIn(t2, pat["mission_reclaimed_ids"])
            self.assertNotIn(l2, state["leases"][a2])
            self.assertEqual(store.get_task(t2)["status"], "RELEASED")
            self.assertEqual(store.get_task(t3)["status"], "ACTIVE")

    def test_read_and_ls_do_not_reset_turn_completed_idle_timer(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_fleet(root, {"pro01": {"usage": {"current_pct": 10, "weekly_pct": 10}}})
            state["simulate_legacy_get_lease_bump"] = True
            created = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Interactive task"}, client_factory=factory)
            tid, lid = created["task_id"], created["lease_id"]
            _mark_completed(state, "pro01", lid)

            snap1 = cmd_read(store, tid, client_factory=factory)
            self.assertTrue(snap1["turn_completed_at"])
            old_completed = _iso_ago(3 * 3600)
            old_activity = _iso_ago(4 * 3600)
            store.update_task(tid, lambda item: item.update({"turn_completed_at": old_completed, "last_activity_at": old_activity}))

            # Repeated passive reads & ls must NOT advance turn_completed_at or last_activity_at
            cmd_read(store, tid, client_factory=factory)
            cmd_ls(store, client_factory=factory)
            rec = store.get_task(tid)
            self.assertEqual(rec["turn_completed_at"], old_completed)
            self.assertEqual(rec["last_activity_at"], old_activity)

            # Even though fake extension bumped lease.last_activity_at to now, prune anchors to turn_completed_at
            pruned = cmd_prune(store, idle_spec="2h", client_factory=factory)
            self.assertIn(tid, pruned["reclaimed_ids"])
            self.assertEqual(store.get_task(tid)["status"], "RELEASED")

            # Verify cmd_send clears turn_completed_at on a new follow-up turn
            c2 = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Follow-up test"}, client_factory=factory)
            _mark_completed(state, "pro01", c2["lease_id"])
            cmd_read(store, c2["task_id"], client_factory=factory)
            self.assertTrue(store.get_task(c2["task_id"]).get("turn_completed_at"))
            cmd_send(store, c2["task_id"], {"message": "Next turn"}, client_factory=factory)
            self.assertEqual(store.get_task(c2["task_id"]).get("turn_completed_at"), "")

    def test_saturated_sandbox_proactive_reclamation_and_protections(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_fleet(
                root,
                {
                    "pro01": {"usage": {"current_pct": 96, "weekly_pct": 40}},
                    "pro02": {"usage": {"current_pct": 25, "weekly_pct": 20}},
                    "pro03": {"usage": {"current_pct": 30, "weekly_pct": 20}},
                },
            )
            QuotaStore(root=root).mark_cooldown("pro03", "neon", minutes=45, reason="quota_5h")

            t_sat = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Sat normal"}, client_factory=factory)
            t_pin = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Sat pinned", "keep_warm": True}, client_factory=factory)
            t_card = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Sat card"}, client_factory=factory)
            t_stream = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Sat stream"}, client_factory=factory)
            t_ok = cmd_new(store, {"account": "pro02", "model": "neon", "prompt": "Healthy user"}, client_factory=factory)
            t_cd_neon = cmd_new(store, {"account": "pro03", "model": "neon", "prompt": "Cooldown neon"}, client_factory=factory)
            t_cd_he = cmd_new(store, {"account": "pro03", "model": "helium", "prompt": "Cooldown helium"}, client_factory=factory)

            for rec in (t_sat, t_pin, t_card, t_stream, t_ok, t_cd_neon, t_cd_he):
                _mark_completed(state, rec["account"], rec["lease_id"])
            state["leases"]["pro01"][t_card["lease_id"]]["has_pending_card"] = True
            state["leases"]["pro01"][t_stream["lease_id"]]["active_streams"] = 1

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            sat_ids = set(pat["saturated_reclaimed_ids"])
            self.assertEqual(sat_ids, {t_sat["task_id"], t_cd_neon["task_id"]})
            self.assertEqual(store.get_task(t_sat["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_sat["task_id"])["chat_url"], t_sat["chat_url"])
            # Protected, busy, non-saturated, and non-cooled-down-model leases must stay ACTIVE
            for kept in (t_pin, t_card, t_stream, t_ok, t_cd_he):
                self.assertEqual(store.get_task(kept["task_id"])["status"], "ACTIVE", kept["task_id"])

    def test_explicit_auto_release_vs_interactive_and_autonomous_roles(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_fleet(root, {"pro01": {"usage": {"current_pct": 15, "weekly_pct": 10}}})
            t_auto = cmd_new(store, {"account": "pro01", "model": "helium", "prompt": "One-shot", "auto_release": True}, client_factory=factory)
            t_user = cmd_new(store, {"account": "pro01", "model": "neon", "prompt": "Interactive"}, client_factory=factory)
            t_obs = cmd_new(store, {"account": "pro01", "model": "helium", "prompt": "Obs", "role": "observer"}, client_factory=factory)
            for rec in (t_auto, t_user, t_obs):
                _mark_completed(state, "pro01", rec["lease_id"])

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            reclaimed = set(pat["reclaimed_ids"])
            self.assertIn(t_auto["task_id"], reclaimed)
            self.assertIn(t_obs["task_id"], reclaimed)
            self.assertNotIn(t_user["task_id"], reclaimed)
            self.assertEqual(store.get_task(t_user["task_id"])["status"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
