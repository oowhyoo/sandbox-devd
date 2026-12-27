import json
import pathlib
import tempfile
import unittest

from task.blocker_routing import collect_needs_human_action
from task.dispatcher import DispatcherConfig, dispatch_once
from task.patrol import cmd_patrol
from task.store import TaskStore, write_json_atomic
from task.vnc_ux import (
    DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS,
    is_challenge_halt_reason,
    recover_cleared_challenge_missions,
)


def _healthy_snap(name="ultra", active_leases=0, free_slots=5, cooldowns=None, vnc_url=None):
    return {
        "name": name,
        "running": True,
        "auth_state": "OK",
        "captcha_halt": False,
        "has_sorry_tab": False,
        "recent_halt_reason": "",
        "active_leases": active_leases,
        "free_slots": free_slots,
        "needs_human_action": False,
        "vnc_url": vnc_url,
        "quota": {"cooldowns": list(cooldowns or [])},
    }


def _challenged_snap(name="ultra", reason="captcha_challenge", auth_state="CAPTCHA_HALT", vnc_url="http://10.0.0.5:6081/vnc.html"):
    return {
        "name": name,
        "running": True,
        "auth_state": auth_state,
        "captcha_halt": "captcha" in reason,
        "has_sorry_tab": "captcha" in reason,
        "recent_halt_reason": reason,
        "active_leases": 0,
        "free_slots": 5,
        "needs_human_action": True,
        "vnc_url": vnc_url,
        "quota": {"cooldowns": []},
    }


class ChallengeMissionRecoveryTests(unittest.TestCase):
    def test_recovers_stale_captcha_missions_and_preserves_auth_and_crash_halts(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            store.create_task({"task_id": "t_cap1", "account": "ultra", "status": "RELEASED", "halt_reason": "CAPTCHA_HALT"})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "BA-TEST-01",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_cap1",
                        "last_halt_reason": "CAPTCHA_HALT",
                        "attempts": 1,
                        "max_attempts": 3,
                    },
                    {
                        "id": "XFLOW-TEST-01",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_missing",
                        "last_halt_reason": "captcha_challenge",
                        "attempts": 3,
                        "max_attempts": 3,
                    },
                    {
                        "id": "AUTH-01",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_missing_auth",
                        "last_halt_reason": "AUTH_REQUIRED",
                    },
                    {
                        "id": "CRASH-01",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_missing2",
                        "last_halt_reason": "tool_crash",
                    },
                ],
            })

            self.assertTrue(is_challenge_halt_reason("CAPTCHA_HALT"))
            self.assertTrue(is_challenge_halt_reason("captcha_challenge"))
            self.assertFalse(is_challenge_halt_reason("AUTH_REQUIRED"))
            self.assertFalse(is_challenge_halt_reason("tool_crash"))

            recovered = recover_cleared_challenge_missions(store, [_healthy_snap("ultra")])
            self.assertEqual([r["mission_id"] for r in recovered], ["BA-TEST-01", "XFLOW-TEST-01"])

            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in doc["missions"]}

            m1 = by_id["BA-TEST-01"]
            self.assertEqual(m1["status"], "PENDING")
            self.assertNotIn("last_halt_reason", m1)
            self.assertEqual(m1["captcha_recovery_attempts"], 1)
            self.assertIn("Auto-recovered", m1.get("notes", ""))

            m2 = by_id["XFLOW-TEST-01"]
            self.assertEqual(m2["status"], "PENDING")
            self.assertNotIn("last_halt_reason", m2)
            self.assertEqual(m2["captcha_recovery_attempts"], 1)
            self.assertLess(m2["attempts"], m2["max_attempts"], "Recovered mission at max_attempts must remain dispatchable")

            self.assertEqual(by_id["AUTH-01"]["status"], "HALTED")
            self.assertEqual(by_id["AUTH-01"]["last_halt_reason"], "AUTH_REQUIRED")
            self.assertEqual(by_id["CRASH-01"]["status"], "HALTED")
            self.assertEqual(by_id["CRASH-01"]["last_halt_reason"], "tool_crash")

    def test_active_challenge_and_live_halted_lease_remain_strictly_halted(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            store.create_task({"task_id": "t_still_halted", "account": "ultra", "status": "HALTED", "halt_reason": "CAPTCHA_HALT"})
            store.create_task({"task_id": "t_released", "account": "ultra", "status": "RELEASED", "halt_reason": "CAPTCHA_HALT"})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "M-LIVE-LEASE",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_still_halted",
                        "last_halt_reason": "CAPTCHA_HALT",
                    },
                    {
                        "id": "M-ACTIVE-CHAL",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_released",
                        "last_halt_reason": "captcha_challenge",
                    },
                ],
            })

            # Case 1: Account still actively challenged, no other healthy account -> zero recovery
            r1 = recover_cleared_challenge_missions(store, [_challenged_snap("ultra")])
            self.assertEqual(r1, [])

            # Case 2: Account has live vnc_url surfaced -> still treated as not clear
            r2 = recover_cleared_challenge_missions(store, [_healthy_snap("ultra", vnc_url="http://10.0.0.5:6081/vnc.html")])
            self.assertEqual(r2, [])

            # Case 3: Account healthy, but M-LIVE-LEASE still has HALTED task lease -> only M-ACTIVE-CHAL recovers
            r3 = recover_cleared_challenge_missions(store, [_healthy_snap("ultra")])
            self.assertEqual([r["mission_id"] for r in r3], ["M-ACTIVE-CHAL"])
            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in doc["missions"]}
            self.assertEqual(by_id["M-LIVE-LEASE"]["status"], "HALTED")
            self.assertEqual(by_id["M-ACTIVE-CHAL"]["status"], "PENDING")

    def test_failover_to_other_healthy_account_respects_capacity_and_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "M-FAILOVER",
                        "status": "HALTED",
                        "model": "neon",
                        "last_account": "ultra",
                        "last_halt_reason": "CAPTCHA_HALT",
                    }
                ],
            })

            # Other account full (free_slots=0) -> stays HALTED
            r_full = recover_cleared_challenge_missions(store, [_challenged_snap("ultra"), _healthy_snap("pro", active_leases=5, free_slots=0)])
            self.assertEqual(r_full, [])

            # Other account in model cooldown -> stays HALTED
            r_cd = recover_cleared_challenge_missions(
                store,
                [_challenged_snap("ultra"), _healthy_snap("pro", cooldowns=[{"model": "neon", "reason": "quota_5h"}])],
            )
            self.assertEqual(r_cd, [])

            # Other account healthy with capacity after cooldown -> recovers
            r_ok = recover_cleared_challenge_missions(store, [_challenged_snap("ultra"), _healthy_snap("pro", active_leases=1, free_slots=4)])
            self.assertEqual(len(r_ok), 1)
            self.assertEqual(r_ok[0]["mission_id"], "M-FAILOVER")
            self.assertEqual(r_ok[0]["account"], "pro")
            self.assertEqual(r_ok[0]["via"], "healthy_failover_available")

    def test_retry_cap_enforcement_prevents_infinite_captcha_loops(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "M-LOOP",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_halt_reason": "CAPTCHA_HALT",
                        "captcha_recovery_attempts": DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS,
                    }
                ],
            })
            recovered = recover_cleared_challenge_missions(store, [_healthy_snap("ultra")])
            self.assertEqual(recovered, [])
            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["missions"][0]["status"], "HALTED")
            self.assertEqual(doc["missions"][0]["last_halt_reason"], "CAPTCHA_HALT")

    def test_blocker_routing_excludes_captcha_and_drops_recovered_auth_missions(self):
        actions = collect_needs_human_action({
            "missions": [
                {"id": "M-REC-1", "status": "PENDING", "last_halt_reason": "AUTH_REQUIRED"},
                {"id": "M-REC-2", "status": "IN_PROGRESS", "last_halt_reason": "AUTH_REQUIRED"},
                {"id": "M-REC-3", "status": "DONE", "last_halt_reason": "AUTH_REQUIRED"},
                {"id": "M-CAP-HALTED", "status": "HALTED", "last_halt_reason": "CAPTCHA_HALT"},
                {"id": "M-AUTH-HALTED", "status": "HALTED", "last_halt_reason": "AUTH_REQUIRED"},
            ]
        })
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["blocker_type"], "AUTH_REQUIRED")
        self.assertEqual(actions[0]["target"], "M-AUTH-HALTED")

    def test_patrol_recovers_stale_halted_missions_and_drops_them_from_needs_human_action(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            acct_dir = root / "accounts" / "ultra"
            (acct_dir / "state").mkdir(parents=True, exist_ok=True)
            (acct_dir / "account.json").write_text(json.dumps({"name": "ultra", "vnc_port": 6081}), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({
                "default_account": "ultra",
                "accounts": {"ultra": {"vnc_port": 6081}},
            }), encoding="utf-8")
            (acct_dir / "state" / "status.json").write_text(json.dumps({
                "running": True,
                "mode": "guard",
                "stop_reason": None,
                "auth_state": "OK",
                "captcha_halt": False,
                "active_leases": 0,
                "tabs": [{"role": "HUB", "url": "https://gemini.google.com/app", "state": "WATCHING"}],
            }), encoding="utf-8")

            store = TaskStore(root=root)
            store.create_task({"task_id": "t_old", "account": "ultra", "status": "RELEASED", "halt_reason": "CAPTCHA_HALT"})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "BA-TEST-01",
                        "status": "HALTED",
                        "last_account": "ultra",
                        "last_task_id": "t_old",
                        "last_halt_reason": "CAPTCHA_HALT",
                    }
                ],
            })

            class _OkClient:
                def health(self):
                    return 200, {"ok": True, "auth_state": "OK", "active_leases": 0}

                def list_leases(self):
                    return 200, {"ok": True, "leases": []}

                def get_usage(self, force=False, max_age_sec=300):
                    return 200, {"ok": True, "usage": {"current_pct": 10}}

                def wake_supervisor(self):
                    return 200, {"ok": True}

            res = cmd_patrol(
                store,
                opts={"vnc_opts": {"vnc_toggle_fn": lambda _c, _on: None, "lan_ip_fn": lambda: "10.0.0.5"}},
                client_factory=lambda _s: _OkClient(),
            )
            self.assertEqual(res["needs_human_action"], [])
            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["missions"][0]["status"], "PENDING")
            self.assertEqual(doc["missions"][0]["captcha_recovery_attempts"], 1)

    def test_dispatcher_recovers_and_dispatches_stale_captcha_mission_once_account_healthy(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            acct_dir = root / "accounts" / "ultra"
            (acct_dir / "state").mkdir(parents=True, exist_ok=True)
            (acct_dir / "account.json").write_text(json.dumps({"name": "ultra", "vnc_port": 6081}), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({
                "default_account": "ultra",
                "accounts": {"ultra": {"vnc_port": 6081}},
            }), encoding="utf-8")

            store = TaskStore(root=root)
            store.create_task({"task_id": "t_old", "account": "ultra", "status": "RELEASED", "halt_reason": "CAPTCHA_HALT"})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True, "target_concurrency": 1},
                "missions": [
                    {
                        "id": "XFLOW-TEST-01",
                        "priority": 10,
                        "status": "HALTED",
                        "model": "helium",
                        "title": "Recover after captcha",
                        "last_account": "ultra",
                        "last_task_id": "t_old",
                        "last_halt_reason": "CAPTCHA_HALT",
                    }
                ],
            })

            live = {"healthy": False, "created": []}

            class _Client:
                def health(self):
                    if live["healthy"]:
                        return 200, {"ok": True, "auth_state": "OK", "active_leases": 0}
                    return 503, {"ok": False, "error": {"code": "ERR_CAPTCHA_HALT"}}

                def list_leases(self):
                    return 200, {"ok": True, "leases": []}

                def create_lease(self, prompt, model="helium", idle_timeout_sec=7200, title="", request_id="", files=None):
                    live["created"].append(title)
                    return 201, {"ok": True, "lease_id": "l_rec_1", "chat_url": "https://gemini.google.com/app/rec1", "status": "RUNNING"}

                def wake_supervisor(self):
                    return 200, {"ok": True}

            # Phase 1: Active CAPTCHA -> stays HALTED, zero dispatch, NOT classified as human_authority_blocker
            (acct_dir / "state" / "status.json").write_text(json.dumps({
                "running": True,
                "mode": "standby",
                "stop_reason": "captcha_challenge",
                "auth_state": "CAPTCHA_HALT",
                "captcha_halt": True,
                "active_leases": 0,
                "tabs": [{"role": "HUB", "url": "https://www.google.com/sorry/index", "state": "CAPTCHA_HALT"}],
            }), encoding="utf-8")
            r1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, max_concurrency=1), client_factory=lambda _s: _Client())
            self.assertEqual(r1["dispatched"], [])
            self.assertFalse(any(h.get("blocker_type") == "CAPTCHA_HALT" for h in r1["needs_human_action"]))
            self.assertEqual(json.loads((root / "missions.json").read_text(encoding="utf-8"))["missions"][0]["status"], "HALTED")
            # Patrol still opens noVNC and surfaces live vnc_url while CAPTCHA is active
            vnc_toggles = []
            pat_active = cmd_patrol(
                store,
                opts={"vnc_opts": {"vnc_toggle_fn": lambda c, on: vnc_toggles.append((c, on)), "lan_ip_fn": lambda: "10.0.0.5"}},
                client_factory=lambda _s: _Client(),
            )
            self.assertEqual(vnc_toggles, [("gemini-auto-ultra", True)])
            self.assertTrue(any(h.get("vnc_url") for h in pat_active["needs_human_action"]))

            # Phase 2: Account returns healthy -> recovers to PENDING, dispatches in same tick, clears needs_human_action
            live["healthy"] = True
            (acct_dir / "state" / "status.json").write_text(json.dumps({
                "running": True,
                "mode": "guard",
                "stop_reason": None,
                "auth_state": "OK",
                "captcha_halt": False,
                "active_leases": 0,
                "tabs": [{"role": "HUB", "url": "https://gemini.google.com/app", "state": "WATCHING"}],
            }), encoding="utf-8")
            r2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, max_concurrency=1), client_factory=lambda _s: _Client())
            self.assertEqual(len(r2["dispatched"]), 1)
            self.assertEqual(r2["dispatched"][0]["mission_id"], "XFLOW-TEST-01")
            self.assertEqual(r2["needs_human_action"], [])
            doc2 = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            self.assertEqual(doc2["missions"][0]["status"], "IN_PROGRESS")
            self.assertEqual(doc2["missions"][0]["captcha_recovery_attempts"], 1)


if __name__ == "__main__":
    unittest.main()
