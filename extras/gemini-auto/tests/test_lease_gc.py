import datetime
import json
import pathlib
import tempfile
import time
import unittest

from account_ctx import add_account
from task.dispatcher import DispatcherConfig, dispatch_once, reconcile_running_missions
from task.lease_gc import BLANK_TAB_ZOMBIE_SEC, DEFAULT_LEASE_GRACE_SEC, reconcile_live_leases
from task.mission import cmd_mission
from task.patrol import cmd_patrol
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


class LeaseGCInvariantTest(unittest.TestCase):
    def test_reconcile_running_missions_releases_halted_and_failed_leases(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            t_halt = cmd_new(store, {"account": "pro", "model": "neon", "title": "M_HALT", "role": "worker", "prompt": "a"}, client_factory=factory)
            t_fail = cmd_new(store, {"account": "pro", "model": "neon", "title": "M_FAIL", "role": "worker", "prompt": "b"}, client_factory=factory)
            t_done = cmd_new(store, {"account": "pro", "model": "neon", "title": "M_DONE", "role": "worker", "prompt": "c"}, client_factory=factory)
            state["leases"]["pro"][t_halt["lease_id"]]["status"] = "HALTED"
            state["leases"]["pro"][t_halt["lease_id"]]["halt_reason"] = "CAPTCHA_HALT"
            state["leases"]["pro"][t_fail["lease_id"]]["status"] = "FAILED"
            doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M_HALT", "status": "IN_PROGRESS", "attempts": 1, "max_attempts": 3, "last_task_id": t_halt["task_id"]},
                    {"id": "M_FAIL", "status": "IN_PROGRESS", "attempts": 2, "max_attempts": 2, "last_task_id": t_fail["task_id"]},
                    {"id": "M_DONE", "status": "DONE", "attempts": 1, "last_task_id": t_done["task_id"]},
                ],
            }
            # dry_run must not release any leases
            reconcile_running_missions(store, json.loads(json.dumps(doc)), DispatcherConfig(dry_run=True), client_factory=factory)
            self.assertEqual(len(state["leases"]["pro"]), 3)

            transitions = reconcile_running_missions(store, doc, DispatcherConfig(dry_run=False), client_factory=factory)
            self.assertEqual(len(transitions), 3)
            self.assertEqual(state["leases"]["pro"], {})
            self.assertEqual(store.get_task(t_halt["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_fail["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_done["task_id"])["status"], "RELEASED")

    def test_mission_done_releases_browser_lease_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            t_work = cmd_new(store, {"account": "pro", "model": "neon", "title": "Mission NORN-11", "role": "worker", "prompt": "work"}, client_factory=factory)
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "NORN-11", "status": "IN_PROGRESS", "last_task_id": t_work["task_id"], "title": "Lease GC"},
                        {"id": "NORN-12", "status": "PENDING", "title": "No task"},
                    ],
                },
            )
            res = cmd_mission(store, action="done", opts={"id": "NORN-11", "notes": "verified"}, client_factory=factory)
            self.assertTrue(res["ok"])
            self.assertTrue(res["lease_released"])
            self.assertEqual(res["released_task_id"], t_work["task_id"])
            self.assertEqual(state["leases"]["pro"], {})
            self.assertEqual(store.get_task(t_work["task_id"])["status"], "RELEASED")

            res_no_task = cmd_mission(store, action="done", opts={"id": "NORN-12", "notes": "manual"}, client_factory=factory)
            self.assertTrue(res_no_task["ok"])
            self.assertFalse(res_no_task["lease_released"])

    def test_reconcile_live_leases_reaps_orphans_and_terminal_while_preserving_active_and_grace(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            old_iso = _iso_offset(180, now_ts)
            fresh_iso = _iso_offset(15, now_ts)

            # Active IN_PROGRESS mission worker (old, must be preserved)
            t_active_worker = cmd_new(store, {"account": "pro", "model": "neon", "title": "Active Worker", "role": "worker", "prompt": "w"}, client_factory=factory)
            store.update_task(t_active_worker["task_id"], lambda item: item.__setitem__("created_at", old_iso))
            state["leases"]["pro"][t_active_worker["lease_id"]]["created_at"] = old_iso

            # Active brain/control task (old, must be preserved)
            t_brain = cmd_new(store, {"account": "pro", "model": "helium", "title": "Brain", "role": "brain:anti_laziness_verification", "prompt": "b"}, client_factory=factory)
            store.update_task(t_brain["task_id"], lambda item: item.__setitem__("created_at", old_iso))
            state["leases"]["pro"][t_brain["lease_id"]]["created_at"] = old_iso

            # Old HALTED task with live lease -> must be reaped
            t_halted = cmd_new(store, {"account": "pro", "model": "neon", "title": "Halted", "role": "worker", "prompt": "h"}, client_factory=factory)
            store.update_task(t_halted["task_id"], lambda item: item.update({"status": "HALTED", "created_at": old_iso}))
            state["leases"]["pro"][t_halted["lease_id"]]["created_at"] = old_iso

            # Old DONE mission task with live lease -> must be reaped
            t_done_m = cmd_new(store, {"account": "pro", "model": "neon", "title": "Done Mission", "role": "worker", "prompt": "d"}, client_factory=factory)
            store.update_task(t_done_m["task_id"], lambda item: item.__setitem__("created_at", old_iso))
            state["leases"]["pro"][t_done_m["lease_id"]]["created_at"] = old_iso

            # Untracked orphan LEASED tab (old -> reaped)
            state["leases"]["pro"]["lease_orphan_old"] = {
                "lease_id": "lease_orphan_old",
                "status": "RUNNING",
                "created_at": old_iso,
                "last_activity_at": old_iso,
            }

            # Brand-new untracked LEASED tab inside 60s creation grace window -> protected
            state["leases"]["pro"]["lease_brand_new"] = {
                "lease_id": "lease_brand_new",
                "status": "RUNNING",
                "created_at": fresh_iso,
                "last_activity_at": fresh_iso,
            }

            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M_RUN", "status": "IN_PROGRESS", "last_task_id": t_active_worker["task_id"]},
                    {"id": "M_DONE", "status": "DONE", "last_task_id": t_done_m["task_id"]},
                ],
            }
            write_json_atomic(root / "missions.json", missions_doc)

            gc = reconcile_live_leases(
                store,
                client_factory=factory,
                missions_doc=missions_doc,
                grace_sec=DEFAULT_LEASE_GRACE_SEC,
                now_ts=now_ts,
            )
            reaped_lids = set(gc["reaped_lease_ids"])
            self.assertEqual(reaped_lids, {t_halted["lease_id"], t_done_m["lease_id"], "lease_orphan_old"})
            self.assertEqual([g["lease_id"] for g in gc["grace_skipped"]], ["lease_brand_new"])
            # Only active worker, active brain, and brand-new grace-protected tab remain
            remaining = set(state["leases"]["pro"].keys())
            self.assertEqual(remaining, {t_active_worker["lease_id"], t_brain["lease_id"], "lease_brand_new"})
            self.assertEqual(store.get_task(t_halted["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_done_m["task_id"])["status"], "RELEASED")

            # Once grace window expires (> 60s later), brand-new untracked tab is reaped too
            gc2 = reconcile_live_leases(
                store,
                client_factory=factory,
                missions_doc=missions_doc,
                grace_sec=DEFAULT_LEASE_GRACE_SEC,
                now_ts=now_ts + 90.0,
            )
            self.assertEqual(gc2["reaped_lease_ids"], ["lease_brand_new"])
            self.assertEqual(set(state["leases"]["pro"].keys()), {t_active_worker["lease_id"], t_brain["lease_id"]})

    def test_dispatcher_and_patrol_reap_orphans_and_halted_missions_in_same_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            old_iso = _iso_offset(300, time.time())

            # Seed an old orphan LEASED tab not in tasks.json
            state["leases"].setdefault("pro", {})["lease_zombie_1"] = {
                "lease_id": "lease_zombie_1",
                "status": "RUNNING",
                "last_activity_at": old_iso,
            }
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_NEXT", "priority": 10, "status": "PENDING", "repo": "~/non-git-repo", "model": "neon", "title": "Next work"},
                    ],
                },
            )
            disp = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertIn("lease_zombie_1", disp["lease_gc"]["reaped_lease_ids"])
            self.assertNotIn("lease_zombie_1", state["leases"]["pro"])
            self.assertEqual(len(disp["dispatched"]), 1)
            # Invariant: active_leases == running_workers (1) + running_brains (0)
            self.assertEqual(len(state["leases"]["pro"]), 1)

            # Now seed an old orphan tab + a HALTED mission task and run cmd_patrol
            t_mhalt = cmd_new(store, {"account": "pro", "model": "neon", "title": "M_HALT_PATROL", "role": "worker", "prompt": "p"}, client_factory=factory)
            store.update_task(t_mhalt["task_id"], lambda item: item.update({"status": "HALTED", "halt_reason": "TAB_CLOSED"}))
            state["leases"]["pro"]["lease_zombie_2"] = {
                "lease_id": "lease_zombie_2",
                "status": "RUNNING",
                "last_activity_at": old_iso,
            }
            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            doc["missions"].append({"id": "M_HALT_PATROL", "status": "HALTED", "last_task_id": t_mhalt["task_id"]})
            write_json_atomic(root / "missions.json", doc)

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=factory)
            self.assertIn("lease_zombie_2", pat["lease_gc"]["reaped_lease_ids"])
            self.assertNotIn("lease_zombie_2", state["leases"]["pro"])
            self.assertNotIn(t_mhalt["lease_id"], state["leases"]["pro"])
            self.assertEqual(store.get_task(t_mhalt["task_id"])["status"], "RELEASED")
            # Active M_NEXT worker remains untouched
            self.assertEqual(len(state["leases"]["pro"]), 1)

    def test_blank_tab_zombie_prefers_live_url_over_stale_task_chat_url(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            old_iso = _iso_offset(BLANK_TAB_ZOMBIE_SEC + 60, now_ts)
            young_iso = _iso_offset(BLANK_TAB_ZOMBIE_SEC / 2, now_ts)
            stale_url = "https://gemini.google.com/app/0123456789abcdef"

            # Live lease.url is blank /app while task_rec.chat_url has canonical /app/<sid>, idle >= 600s -> reaped
            stale_idle_iso = _iso_offset(650, now_ts)
            t_live_url = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_VP1", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_live_url["task_id"], lambda item: item.update({"created_at": stale_idle_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_live_url["lease_id"]].update({"status": "RUNNING", "url": "https://gemini.google.com/app", "chat_url": stale_url, "created_at": stale_idle_iso, "last_activity_at": stale_idle_iso})

            # Live lease.chat_url is blank /app (no lease.url) while task_rec.chat_url has canonical /app/<sid>, idle >= 600s -> reaped
            t_live_chat = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_VP2", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_live_chat["task_id"], lambda item: item.update({"created_at": stale_idle_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_live_chat["lease_id"]].update({"status": "STARTING", "chat_url": "https://gemini.google.com/app", "created_at": stale_idle_iso, "last_activity_at": stale_idle_iso})

            # Both live fields empty -> falls back to task_rec.chat_url (valid /app/<sid>) -> preserved
            t_fallback = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_VP3", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_fallback["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_fallback["lease_id"]].update({"status": "RUNNING", "url": "", "chat_url": "", "created_at": old_iso})

            # Blank /app tab younger than BLANK_TAB_ZOMBIE_SEC -> preserved
            t_young = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_VP4", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_young["task_id"], lambda item: item.update({"created_at": young_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_young["lease_id"]].update({"status": "RUNNING", "url": "https://gemini.google.com/app", "chat_url": stale_url, "created_at": young_iso})

            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M_VP1", "status": "VERIFY_PENDING"},
                    {"id": "M_VP2", "status": "VERIFY_PENDING"},
                    {"id": "M_VP3", "status": "VERIFY_PENDING"},
                    {"id": "M_VP4", "status": "VERIFY_PENDING"},
                ],
            }
            write_json_atomic(root / "missions.json", missions_doc)
            gc = reconcile_live_leases(store, client_factory=factory, missions_doc=missions_doc, now_ts=now_ts)
            reasons = {r["lease_id"]: r["reason"] for r in gc["reaped"]}
            self.assertEqual(
                reasons,
                {
                    t_live_url["lease_id"]: "zombie_blank_tab_running",
                    t_live_chat["lease_id"]: "zombie_blank_tab_starting",
                },
            )
            self.assertEqual(set(state["leases"]["pro"].keys()), {t_fallback["lease_id"], t_young["lease_id"]})

    def test_reconcile_live_leases_reaps_orphaned_critic_leases_for_non_verify_pending_missions(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            old_iso = _iso_offset(180, now_ts)
            valid_url = "https://gemini.google.com/app/abcdef0123456789"

            # Critic matched via meta_audit_state critic_history (title renamed) for DONE mission -> reaped
            t_done = cmd_new(store, {"account": "pro", "model": "helium", "title": "Renamed Chat", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_done["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": valid_url}))
            state["leases"]["pro"][t_done["lease_id"]].update({"url": valid_url, "created_at": old_iso})

            # Critic matched via requested_title for NEEDS_MERGE mission -> reaped
            t_merge = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_MERGE", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_merge["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": valid_url}))
            state["leases"]["pro"][t_merge["lease_id"]].update({"url": valid_url, "created_at": old_iso})

            # Critic matched via requested_title for IN_PROGRESS (non-VERIFY_PENDING) mission -> reaped
            t_prog = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_PROG", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_prog["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": valid_url}))
            state["leases"]["pro"][t_prog["lease_id"]].update({"url": valid_url, "created_at": old_iso})

            # Active critic for VERIFY_PENDING mission with valid session URL -> preserved
            t_vp = cmd_new(store, {"account": "pro", "model": "helium", "title": "GTask L2 Critic: M_VP", "role": "critic", "prompt": "c"}, client_factory=factory)
            store.update_task(t_vp["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": valid_url}))
            state["leases"]["pro"][t_vp["lease_id"]].update({"url": valid_url, "created_at": old_iso})

            write_json_atomic(
                root / "meta_audit_state.json",
                {
                    "critic_history": {
                        "LEIGOD-TEST-03:1:verify_pending": {"task_id": t_done["task_id"], "ts": int(now_ts - 180)},
                        "M_VP:1:verify_pending": {"task_id": t_vp["task_id"], "ts": int(now_ts - 180)},
                    }
                },
            )
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "LEIGOD-TEST-03", "status": "DONE"},
                    {"id": "M_MERGE", "status": "NEEDS_MERGE"},
                    {"id": "M_PROG", "status": "IN_PROGRESS"},
                    {"id": "M_VP", "status": "VERIFY_PENDING"},
                ],
            }
            write_json_atomic(root / "missions.json", missions_doc)
            gc = reconcile_live_leases(store, client_factory=factory, missions_doc=missions_doc, now_ts=now_ts)
            reasons = {r["lease_id"]: r["reason"] for r in gc["reaped"]}
            self.assertEqual(
                reasons,
                {
                    t_done["lease_id"]: "critic_mission_done",
                    t_merge["lease_id"]: "critic_mission_needs_merge",
                    t_prog["lease_id"]: "critic_mission_in_progress",
                },
            )
            self.assertEqual(set(state["leases"]["pro"].keys()), {t_vp["lease_id"]})

    def test_blank_tab_zombie_crosschecks_status_json_tab_url_over_stale_chat_url(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            old_iso = _iso_offset(BLANK_TAB_ZOMBIE_SEC + 60, now_ts)
            young_iso = _iso_offset(BLANK_TAB_ZOMBIE_SEC / 2, now_ts)
            stale_url = "https://gemini.google.com/app/0123456789abcdef"

            # Non-generating RUNNING lease whose status.json tab bounced to bare /app and idle >= 600s -> reaped
            stale_idle_iso = _iso_offset(650, now_ts)
            t_bounced_app = cmd_new(store, {"account": "pro", "model": "neon", "title": "Bounced App", "role": "quota_harvester", "prompt": "p"}, client_factory=factory)
            store.update_task(t_bounced_app["task_id"], lambda item: item.update({"created_at": stale_idle_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_bounced_app["lease_id"]].update({
                "status": "RUNNING",
                "url": "",
                "chat_url": stale_url,
                "is_generating": False,
                "active_streams": 0,
                "created_at": stale_idle_iso,
                "last_activity_at": stale_idle_iso,
            })

            # Non-generating STARTING lease whose status.json tab bounced to bare root / and idle >= 600s -> reaped
            t_bounced_root = cmd_new(store, {"account": "pro", "model": "neon", "title": "Bounced Root", "role": "quota_harvester", "prompt": "p"}, client_factory=factory)
            store.update_task(t_bounced_root["task_id"], lambda item: item.update({"created_at": stale_idle_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_bounced_root["lease_id"]].update({
                "status": "STARTING",
                "url": stale_url,
                "chat_url": stale_url,
                "is_generating": False,
                "active_streams": 0,
                "created_at": stale_idle_iso,
                "last_activity_at": stale_idle_iso,
            })

            # Generating lease whose status.json tab is bare /app -> preserved
            t_generating = cmd_new(store, {"account": "pro", "model": "neon", "title": "Generating", "role": "quota_harvester", "prompt": "p"}, client_factory=factory)
            store.update_task(t_generating["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_generating["lease_id"]].update({
                "status": "RUNNING",
                "url": stale_url,
                "chat_url": stale_url,
                "is_generating": True,
                "active_streams": 1,
                "created_at": old_iso,
            })

            # Young non-generating lease whose status.json tab bounced to bare /app -> preserved
            t_young = cmd_new(store, {"account": "pro", "model": "neon", "title": "Young", "role": "quota_harvester", "prompt": "p"}, client_factory=factory)
            store.update_task(t_young["task_id"], lambda item: item.update({"created_at": young_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_young["lease_id"]].update({
                "status": "RUNNING",
                "url": stale_url,
                "chat_url": stale_url,
                "is_generating": False,
                "active_streams": 0,
                "created_at": young_iso,
            })

            # Old lease whose status.json tab still has valid /app/<16hex> -> preserved
            t_valid = cmd_new(store, {"account": "pro", "model": "neon", "title": "Valid", "role": "quota_harvester", "prompt": "p"}, client_factory=factory)
            store.update_task(t_valid["task_id"], lambda item: item.update({"created_at": old_iso, "chat_url": stale_url}))
            state["leases"]["pro"][t_valid["lease_id"]].update({
                "status": "RUNNING",
                "url": stale_url,
                "chat_url": stale_url,
                "is_generating": False,
                "active_streams": 0,
                "created_at": old_iso,
            })

            status_file = root / "accounts" / "pro" / "state" / "status.json"
            write_json_atomic(
                status_file,
                {
                    "running": True,
                    "auth_state": "OK",
                    "ws_connected": True,
                    "tabs": [
                        {"role": "LEASED", "lease_id": t_bounced_app["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_bounced_root["lease_id"], "url": "https://gemini.google.com/"},
                        {"role": "LEASED", "lease_id": t_generating["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_young["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_valid["lease_id"], "url": stale_url},
                    ],
                },
            )

            gc = reconcile_live_leases(store, client_factory=factory, missions_doc={"config": {"enabled": True}, "missions": []}, now_ts=now_ts)
            reasons = {r["lease_id"]: r["reason"] for r in gc["reaped"]}
            self.assertEqual(
                reasons,
                {
                    t_bounced_app["lease_id"]: "zombie_blank_tab_running",
                    t_bounced_root["lease_id"]: "zombie_blank_tab_starting",
                },
            )
            self.assertEqual(
                set(state["leases"]["pro"].keys()),
                {t_generating["lease_id"], t_young["lease_id"], t_valid["lease_id"]},
            )


    def test_drifted_canonical_chat_not_reaped_at_120s_and_respects_activity_signals(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_root(root)
            now_ts = time.time()
            iso_180 = _iso_offset(180, now_ts)
            iso_250 = _iso_offset(250, now_ts)
            iso_310 = _iso_offset(310, now_ts)
            iso_650 = _iso_offset(650, now_ts)

            def _mk(title, sid, *, created, last_act, status="RUNNING", idle_sec=7200, lease_url="https://gemini.google.com/app", chat_url=None, task_url=None):
                cu = f"https://gemini.google.com/app/{sid}" if sid else "https://gemini.google.com/app"
                t = cmd_new(store, {"account": "pro", "model": "neon", "title": title, "role": "quota_harvester", "prompt": "p", "idle_sec": idle_sec}, client_factory=factory)
                store.update_task(t["task_id"], lambda r: r.update({"created_at": created, "chat_url": task_url if task_url is not None else cu, "idle_timeout_sec": idle_sec}))
                state["leases"]["pro"][t["lease_id"]].update({
                    "status": status,
                    "url": lease_url,
                    "chat_url": chat_url if chat_url is not None else cu,
                    "is_generating": False,
                    "active_streams": 0,
                    "created_at": created,
                    "last_activity_at": last_act,
                    "idle_timeout_sec": idle_sec,
                })
                return t

            # 1. Truly blank never-submitted tab at created_ts+180s -> REAP (120s threshold)
            t_true_blank = _mk("TrueBlank", "", created=iso_180, last_act=iso_180)
            # 2. Canonical chat drifted to bare /app at created_ts+180s (idle 180s < 600s) -> KEEP
            t_transient = _mk("TransientDrift", "1111111111111111", created=iso_180, last_act=iso_180)
            # 3. Canonical chat drifted to bare /app, idle 650s >= min(7200, 600) -> REAP
            t_idle_zombie = _mk("IdleZombie", "2222222222222222", created=iso_650, last_act=iso_650)
            # 4. Canonical chat drifted to bare /app, idle 650s, sidebar_hot progress_activity -> KEEP
            t_hot_prog = _mk("HotProgress", "3333333333333333", created=iso_650, last_act=iso_650)
            # 5. Canonical chat drifted to bare /app, idle 650s, sidebar_hot flag -> KEEP
            t_hot_flag = _mk("HotFlag", "4444444444444444", created=iso_650, last_act=iso_650)
            # 6. Canonical chat drifted to bare /app, idle 650s, dom_state THINKING -> KEEP
            t_thinking = _mk("DomThinking", "5555555555555555", created=iso_650, last_act=iso_650)
            # 7. Canonical chat drifted to bare /app, idle 650s, dom_state TOOL_RUNNING -> KEEP
            t_tool = _mk("DomTool", "6666666666666666", created=iso_650, last_act=iso_650)
            # 8. Shorter idle_timeout_sec=300: idle 250s -> KEEP, idle 310s -> REAP
            t_short_keep = _mk("ShortKeep", "7777777777777777", created=iso_650, last_act=iso_250, idle_sec=300)
            t_short_reap = _mk("ShortReap", "8888888888888888", created=iso_650, last_act=iso_310, idle_sec=300)

            write_json_atomic(
                root / "accounts" / "pro" / "state" / "status.json",
                {
                    "running": True,
                    "auth_state": "OK",
                    "ws_connected": True,
                    "sidebar_hot": [
                        {"chat_id": "3333333333333333", "icons": ["progress_activity"], "priority": 1},
                        {"chat_id": "4444444444444444", "icons": ["flag"], "priority": 2},
                    ],
                    "tabs": [
                        {"role": "LEASED", "lease_id": t_true_blank["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_transient["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_idle_zombie["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_hot_prog["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_hot_flag["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_thinking["lease_id"], "url": "https://gemini.google.com/app", "dom_state": "THINKING"},
                        {"role": "LEASED", "lease_id": t_tool["lease_id"], "url": "https://gemini.google.com/app", "dom_state": "TOOL_RUNNING"},
                        {"role": "LEASED", "lease_id": t_short_keep["lease_id"], "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "lease_id": t_short_reap["lease_id"], "url": "https://gemini.google.com/app"},
                    ],
                },
            )

            gc = reconcile_live_leases(store, client_factory=factory, missions_doc={"config": {"enabled": True}, "missions": []}, now_ts=now_ts)
            self.assertEqual(
                set(gc["reaped_lease_ids"]),
                {t_true_blank["lease_id"], t_idle_zombie["lease_id"], t_short_reap["lease_id"]},
            )
            self.assertEqual(
                set(state["leases"]["pro"].keys()),
                {
                    t_transient["lease_id"],
                    t_hot_prog["lease_id"],
                    t_hot_flag["lease_id"],
                    t_thinking["lease_id"],
                    t_tool["lease_id"],
                    t_short_keep["lease_id"],
                },
            )


if __name__ == "__main__":
    unittest.main()
