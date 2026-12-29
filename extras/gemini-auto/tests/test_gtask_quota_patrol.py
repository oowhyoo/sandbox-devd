import json
import pathlib
import tempfile
import unittest

import datetime
import subprocess
import time

from account_ctx import AccountContext
from task.mission import run_mission_tick
from task.patrol import cmd_patrol, cmd_quota
from task.quota import QuotaStore, detect_quota_signal
from task.repo_guard import cleanup_clean_worktree, inspect_repo_state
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
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True, "target_concurrency": 2},
                    "missions": [{"id": "M01", "priority": 10, "status": "PENDING", "model": "helium", "title": "Health follow-up"}],
                }),
                encoding="utf-8",
            )
            res = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["sandbox_alerts"]), 1)
            self.assertEqual(res["sandbox_alerts"][0]["account"], "pro")
            self.assertEqual(len(res["quota_alerts"]), 1)
            self.assertTrue(res["supervised"]["ok"])
            self.assertEqual(res["supervised"]["scheduling_llm_turns"], 0)
            self.assertEqual(res["supervised"]["dispatched"][0]["account"], "pro01")
            self.assertTrue((root / "patrol_status.json").is_file())
            self.assertTrue((root / "patrol_log.jsonl").is_file())

            qres = cmd_quota(store, action="status")
            self.assertFalse(qres["accounts"]["pro"]["cooldowns"], "CAPTCHA_HALT must be live-gated, not placed in 30m cooldown")
            self.assertTrue(qres["accounts"]["pro01"]["cooldowns"])

    def test_patrol_skips_guard_ttl_keepalive_wakes_standby_and_refreshes_quota(self):
        import time
        import task.patrol as patrol_mod

        self.assertFalse(hasattr(patrol_mod, "GUARD_RENEW_MARGIN_SEC"))
        self.assertFalse(hasattr(patrol_mod, "_expiring_soon"))
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            now = time.time()
            # pro is in guard mode -> patrol must NOT send proactive TTL-renewal wake RPCs
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "mode": "guard", "ttl_sec": 7200, "started_at": now - 6900}),
                encoding="utf-8",
            )
            # pro01 is in standby due to idle_timeout -> still recovered by patrol
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "mode": "standby", "stop_reason": "idle_timeout"}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            reasons = {w["account"]: w["prev_reason"] for w in res["guards_woken"]}
            self.assertNotIn("pro", reasons)
            self.assertEqual(reasons.get("pro01"), "idle_timeout")
            self.assertEqual(getattr(stubs["pro"], "wakes", 0), 0)
            self.assertEqual(stubs["pro01"].wakes, 1)

            qres = cmd_quota(store, action="status", opts={"refresh": True}, client_factory=cf)
            self.assertEqual(qres["accounts"]["pro"]["chrome_usage"]["current_pct"], 18)

    def test_patrol_detects_sandbox_health_anomalies(self):
        import time
        from app.diag_store import append_diag

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            now = time.time()
            pro_state = root / "accounts" / "pro" / "state"
            (pro_state / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "mode": "guard",
                    "ws_connected": True,
                    "tabs": [
                        {"role": "HUB", "url": "https://gemini.google.com/app"},
                        {"role": "PASSIVE", "url": "https://gemini.google.com/app"},
                    ],
                }),
                encoding="utf-8",
            )
            append_diag(pro_state, "reload_budget_exhausted", severity="warn", fields={"reason": "max_reloads_per_hour"}, now=now - 120)
            append_diag(pro_state, "bridge_ws_disconnected", severity="warn", fields={"reason": "eof"}, now=now - 60)
            append_diag(pro_state, "bridge_ws_disconnected", severity="warn", fields={"reason": "stopping"}, now=now - 30)
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            by_kind = {(a["account"], a["kind"]): a["count"] for a in res["health_anomalies"]}
            self.assertEqual(by_kind.get(("pro", "orphan_passive_app_tab")), 1)
            self.assertEqual(by_kind.get(("pro", "reload_budget_exhausted")), 1)
            self.assertEqual(by_kind.get(("pro", "ws_disconnect")), 1)

    def test_mission_tick_converges_on_dag_dispatcher_with_file_lock(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "target_concurrency": 2},
                "missions": [
                    {"id": "M01", "priority": 10, "status": "PENDING", "repo": "~/repo-a", "model": "helium", "title": "Fix A", "attempts": 0},
                    {"id": "M02", "priority": 20, "status": "PENDING", "repo": "~/repo-b", "model": "helium", "title": "Fix B", "attempts": 0},
                ],
            }), encoding="utf-8")

            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertTrue(out["ok"])
            self.assertEqual(out["scheduling_llm_turns"], 0)
            self.assertEqual({d["mission_id"] for d in out["dispatched"]}, {"M01", "M02"})
            self.assertTrue((root / ".missions.lock").is_file())
            saved = json.loads(mpath.read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in saved["missions"]}
            self.assertEqual(by_id["M01"]["status"], "IN_PROGRESS")
            self.assertEqual(by_id["M02"]["status"], "IN_PROGRESS")

    def test_patrol_reclaims_completed_leases_for_terminal_missions(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            pro = _AcctStub("pro")
            cf = _FakeClient({"pro": pro, "pro01": _AcctStub("pro01")})
            t_done = cmd_new(store, {"account": "pro", "model": "neon", "title": "M01 done", "prompt": "a"}, client_factory=cf)
            t_parked = cmd_new(store, {"account": "pro", "model": "neon", "title": "M02 parked", "prompt": "b"}, client_factory=cf)
            t_active = cmd_new(store, {"account": "pro", "model": "neon", "title": "M03 active", "prompt": "c"}, client_factory=cf)
            t_running = cmd_new(store, {"account": "pro", "model": "neon", "title": "M04 still running", "prompt": "d"}, client_factory=cf)
            pro.leases[t_running["lease_id"]]["status"] = "RUNNING"
            (root / "missions.json").write_text(json.dumps({
                "config": {"enabled": False},
                "missions": [
                    {"id": "M01", "status": "DONE", "last_task_id": t_done["task_id"]},
                    {"id": "M02", "status": "PARKED_NEEDS_DECISION", "last_task_id": t_parked["task_id"]},
                    {"id": "M03", "status": "IN_PROGRESS", "last_task_id": t_active["task_id"]},
                    {"id": "M04", "status": "DONE", "last_task_id": t_running["task_id"]},
                ],
            }), encoding="utf-8")
            res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(set(res["mission_reclaimed_ids"]), {t_done["task_id"], t_parked["task_id"]})
            self.assertIn(t_done["lease_id"], pro.released)
            self.assertIn(t_parked["lease_id"], pro.released)
            self.assertNotIn(t_active["lease_id"], pro.released)
            self.assertNotIn(t_running["lease_id"], pro.released)

    def test_router_ranks_by_chrome_usage_and_soft_thresholds(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            def _set_usage(name, cur, wk):
                p = root / "accounts" / name / "state" / "status.json"
                p.write_text(json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": cur, "weekly_pct": wk}}), encoding="utf-8")

            # Equal leases -> prefer lower Chrome usage
            _set_usage("pro", 60, 40)
            _set_usage("pro01", 15, 10)
            ctx, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon"}, client_factory=cf)
            self.assertEqual(ctx.name, "pro01")

            # pro has 0 leases but >=85% 5h usage -> avoid in favor of pro01 with 1 lease and 25% usage
            stubs["pro01"].leases["ls_busy"] = {"lease_id": "ls_busy", "status": "RUNNING"}
            _set_usage("pro", 88, 20)
            _set_usage("pro01", 25, 30)
            ctx2, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon"}, client_factory=cf)
            self.assertEqual(ctx2.name, "pro01")

            # pro has >=90% weekly usage -> avoid in favor of pro01
            _set_usage("pro", 10, 92)
            _set_usage("pro01", 30, 50)
            ctx3, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon"}, client_factory=cf)
            self.assertEqual(ctx3.name, "pro01")

            # Soft fallback: when ALL sandboxes exceed soft thresholds, still succeeds and picks least loaded/used
            stubs["pro01"].leases.clear()
            _set_usage("pro", 95, 95)
            _set_usage("pro01", 86, 40)
            ctx4, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon"}, client_factory=cf)
            self.assertEqual(ctx4.name, "pro01")

    def _init_temp_git_repo(self, repo_dir: pathlib.Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "Tester"],
            ["config", "user.email", "tester@example.com"],
        ):
            subprocess.run(["git", *args], cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)

    def test_mission_repo_guard_blocks_dirty_tree_and_branch_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            self._init_temp_git_repo(repo)
            _setup_accounts(root)
            store = TaskStore(root=root)
            pro = _AcctStub("pro")
            cf = _FakeClient({"pro": pro, "pro01": _AcctStub("pro01")})

            (repo / "README.md").write_text("dirty staged\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)

            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "use_worktrees": False, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [{"id": "M10", "priority": 10, "status": "PENDING", "repo": str(repo), "model": "neon", "title": "Guard test"}],
            }), encoding="utf-8")

            out_dirty = run_mission_tick(store, force=True, client_factory=cf)
            self.assertEqual(out_dirty.get("dispatched"), [])
            self.assertEqual(out_dirty.get("reason"), "repo_dirty")
            self.assertEqual(out_dirty["repo_blocked"][0]["mission_id"], "M10")
            self.assertEqual(pro.created, [])

            subprocess.run(["git", "commit", "-m", "clean"], cwd=str(repo), check=True, capture_output=True)
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["expected_branch"] = "feat/other"
            mpath.write_text(json.dumps(doc), encoding="utf-8")

            out_branch = run_mission_tick(store, force=True, client_factory=cf)
            self.assertEqual(out_branch.get("dispatched"), [])
            self.assertEqual(out_branch.get("reason"), "repo_branch_mismatch")
            self.assertEqual(out_branch["repo_blocked"][0]["branch"], "main")
            self.assertEqual(out_branch["repo_blocked"][0]["expected_branch"], "feat/other")

            doc["missions"][0].pop("expected_branch")
            mpath.write_text(json.dumps(doc), encoding="utf-8")
            out_ok = run_mission_tick(store, force=True, client_factory=cf)
            self.assertTrue(out_ok.get("ok"))
            self.assertEqual(out_ok["dispatched"][0]["mission_id"], "M10")

    def test_mission_repo_guard_blocks_harness_drift_and_patrol_surfaces_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            self._init_temp_git_repo(repo)
            (repo / "ops").mkdir()
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add harness"], cwd=str(repo), check=True, capture_output=True)

            subprocess.run(["git", "checkout", "-b", "feat/control-plane"], cwd=str(repo), check=True, capture_output=True)
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# drift\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore(harness): drift"], cwd=str(repo), check=True, capture_output=True)

            st = inspect_repo_state(str(repo))
            self.assertTrue(st["commit_blocked"])
            self.assertEqual(st["commit_block_reason"], "harness_guardrail_merge_base_drift")
            self.assertEqual(st["merge_base_ref"], "main")
            self.assertEqual(st["harness_drift_files"], ["ops/verify-harness.sh"])

            _setup_accounts(root)
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            (root / "missions.json").write_text(json.dumps({
                "config": {"enabled": True, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [{"id": "M11", "priority": 10, "status": "PENDING", "repo": str(repo), "model": "neon", "title": "Blocked repo"}],
            }), encoding="utf-8")

            self.assertFalse(st["commit_deferred"])
            self.assertFalse(st["harness_working_tree_modified"])
            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertTrue(out.get("ok"))
            self.assertFalse(out["dispatched"][0].get("commit_deferred"))
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# tamper\nexit 0\n", encoding="utf-8")
            (root / "missions.json").write_text(json.dumps({
                "config": {"enabled": True, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [{"id": "M12", "priority": 10, "status": "PENDING", "repo": str(repo), "model": "neon", "title": "Tampered repo"}],
            }), encoding="utf-8")
            blocked = run_mission_tick(store, force=True, client_factory=cf)
            self.assertEqual(blocked.get("dispatched"), [])
            self.assertEqual(blocked.get("reason"), "repo_harness_tampered")
            self.assertEqual(blocked["repo_blocked"][0]["mission_id"], "M12")

            patrol = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            saved = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            kinds = [a["kind"] for a in saved["health_anomalies"]]
            self.assertIn("repo_commit_blocked_harness_drift", kinds)
            self.assertEqual(len(patrol["repo_health"]), 1)
            self.assertTrue(patrol["repo_health"][0]["commit_blocked"])
            self.assertEqual(patrol["repo_health"][0]["harness_drift_files"], ["ops/verify-harness.sh"])

    def test_mission_worktree_isolation_and_clean_terminal_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            self._init_temp_git_repo(repo)
            sub = repo / "extras" / "gemini-auto"
            sub.mkdir(parents=True)
            (sub / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "extras/gemini-auto/app.py"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add sub"], cwd=str(repo), check=True, capture_output=True)

            # Dirty staged edit in primary checkout should not block worktree-isolated mission
            (sub / "app.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "extras/gemini-auto/app.py"], cwd=str(repo), check=True, capture_output=True)

            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "use_worktrees": True, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [{"id": "M12", "priority": 10, "status": "PENDING", "repo": str(sub), "model": "neon", "title": "Isolated wt"}],
            }), encoding="utf-8")

            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertTrue(out.get("ok"))
            d0 = out["dispatched"][0]
            wt_path = pathlib.Path(d0["worktree_path"])
            self.assertTrue(wt_path.is_dir())
            self.assertEqual(d0["worktree_branch"], "mission/m12")
            dispatched_prompt = stubs[d0["account"]].created[0][1]
            self.assertIn(str((wt_path / "extras" / "gemini-auto").resolve()), dispatched_prompt)
            # Primary checkout staged file untouched
            self.assertEqual(inspect_repo_state(str(repo))["staged_count"], 1)

            # Dirty worktree must NOT be deleted by cleanup_clean_worktree
            (wt_path / "extras" / "gemini-auto" / "app.py").write_text("x = 99\n", encoding="utf-8")
            self.assertFalse(cleanup_clean_worktree(str(sub), str(wt_path)))
            self.assertTrue(wt_path.exists())

            # Once clean and mission DONE, patrol prunes the worktree automatically
            subprocess.run(["git", "checkout", "--", "extras/gemini-auto/app.py"], cwd=str(wt_path), check=True, capture_output=True)
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["status"] = "DONE"
            mpath.write_text(json.dumps(doc), encoding="utf-8")
            patrol = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertIn("M12", patrol["worktrees_cleaned"])
            self.assertFalse(wt_path.exists())

    def test_mission_repo_guard_blocks_concurrent_running_mission_on_same_repo(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            self._init_temp_git_repo(repo)
            _setup_accounts(root)
            store = TaskStore(root=root)
            pro = _AcctStub("pro")
            cf = _FakeClient({"pro": pro, "pro01": _AcctStub("pro01")})
            active = cmd_new(store, {"account": "pro", "model": "neon", "title": "Mission M20", "prompt": "go"}, client_factory=cf)
            pro.leases[active["lease_id"]]["status"] = "RUNNING"
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [
                    {"id": "M19", "priority": 5, "status": "PENDING", "repo": str(repo), "model": "neon", "title": "Ready", "shared_checkout": True},
                    {"id": "M20", "priority": 10, "status": "IN_PROGRESS", "repo": str(repo), "model": "neon", "title": "Running", "last_task_id": active["task_id"], "shared_checkout": True},
                ],
            }), encoding="utf-8")

            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertEqual(out.get("dispatched"), [])
            skipped = out["plan"]["skipped"]
            self.assertEqual(skipped[0]["mission_id"], "M19")
            self.assertEqual(skipped[0]["reason"], "lock_conflict")

    def test_mission_queue_falls_back_past_repo_blocked_and_surfaces_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            blocked_repo = pathlib.Path(td) / "blocked_repo"
            dirty_repo = pathlib.Path(td) / "dirty_repo"
            self._init_temp_git_repo(blocked_repo)
            (blocked_repo / "ops").mkdir()
            (blocked_repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(blocked_repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add harness"], cwd=str(blocked_repo), check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "feat/drift"], cwd=str(blocked_repo), check=True, capture_output=True)
            (blocked_repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# active tamper\nexit 0\n", encoding="utf-8")

            self._init_temp_git_repo(dirty_repo)
            (dirty_repo / "README.md").write_text("dirty\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(dirty_repo), check=True, capture_output=True)

            _setup_accounts(root)
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "use_worktrees": False, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [
                    {"id": "M01e", "priority": 14, "status": "PENDING", "repo": str(blocked_repo), "model": "neon", "title": "Drift blocked"},
                    {"id": "M03", "priority": 30, "status": "PENDING", "repo": str(dirty_repo), "model": "neon", "title": "Dirty blocked"},
                    {"id": "M05", "priority": 50, "status": "PENDING", "repo": str(pathlib.Path(td) / "nongit"), "model": "helium", "title": "Unblocked host audit"},
                ],
            }), encoding="utf-8")

            patrol = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            sup = patrol["supervised"]
            self.assertTrue(sup.get("ok"))
            self.assertEqual(sup["dispatched"][0]["mission_id"], "M05")
            skipped = sup.get("skipped_blocked") or []
            self.assertEqual([(s["mission_id"], s["reason"]) for s in skipped], [
                ("M01e", "repo_harness_tampered"),
                ("M03", "repo_dirty"),
            ])
            saved_patrol = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved_patrol["supervised"]["skipped_blocked"]), 2)
            saved_missions = json.loads(mpath.read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in saved_missions["missions"]}
            self.assertEqual(by_id["M01e"]["status"], "PENDING")
            self.assertEqual(by_id["M03"]["status"], "PENDING")
            self.assertEqual(by_id["M05"]["status"], "IN_PROGRESS")

    def test_mission_queue_returns_all_missions_repo_blocked_when_none_can_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo_a = pathlib.Path(td) / "repo_a"
            repo_b = pathlib.Path(td) / "repo_b"
            self._init_temp_git_repo(repo_a)
            self._init_temp_git_repo(repo_b)
            for repo in (repo_a, repo_b):
                (repo / "README.md").write_text("dirty\n", encoding="utf-8")
                subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)

            _setup_accounts(root)
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "use_worktrees": False, "observer_every_n_ticks": 9, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [
                    {"id": "M03", "priority": 30, "status": "PENDING", "repo": str(repo_a), "model": "neon", "title": "Dirty A"},
                    {"id": "M04", "priority": 40, "status": "PENDING", "repo": str(repo_b), "model": "helium", "title": "Dirty B"},
                ],
            }), encoding="utf-8")

            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertEqual(out.get("dispatched"), [])
            self.assertEqual(out.get("reason"), "all_missions_repo_blocked")
            self.assertEqual([(s["mission_id"], s["reason"]) for s in out["skipped_blocked"]], [
                ("M03", "repo_dirty"),
                ("M04", "repo_dirty"),
            ])

    def test_meta_audit_efficiency_metrics_and_paradigm_alert(self):
        from task.meta_audit import _build_meta_prompt, compute_system_efficiency_metrics
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows = [
                {"ts": now_iso, "runnable_demand": 1, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 5}]},
                {"ts": now_iso, "runnable_demand": 1, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 6}]},
                {"ts": now_iso, "runnable_demand": 1, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 6}]},
            ]
            (root / "patrol_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            (root / "missions.json").write_text(json.dumps({"missions": [{"id": "M1", "status": "DONE"}, {"id": "M2", "status": "PENDING"}]}), encoding="utf-8")
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["samples"], 3)
            self.assertLess(metrics["avg_concurrency"], 1.5)
            self.assertGreater(metrics["idle_ratio"], 0.25)
            self.assertTrue(metrics["efficiency_alert"])
            prompt = _build_meta_prompt(root, 1, metrics=metrics)
            self.assertIn("efficiency_alert=True", prompt)
            self.assertNotIn("PARADIGM-QUESTIONING MANDATE", prompt)
            self.assertIn("gtask snapshot --json", prompt)
            self.assertIn("never P5-P15", prompt)

    def test_meta_audit_drained_queue_suppresses_false_positive_alert(self):
        from task.meta_audit import _build_meta_prompt, compute_system_efficiency_metrics
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows = [
                {"ts": now_iso, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}, {"task_id": "t_2", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 10}]},
                {"ts": now_iso, "runnable_demand": 0, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 10}]},
                {"ts": now_iso, "runnable_demand": 0, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 10}]},
                {"ts": now_iso, "runnable_demand": 0, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 10}]},
            ]
            (root / "patrol_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            done_36 = [{"id": f"M{i}", "status": "DONE"} for i in range(1, 37)]
            (root / "missions.json").write_text(json.dumps({"missions": done_36}), encoding="utf-8")
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["done_missions"], 36)
            self.assertEqual(metrics["total_missions"], 36)
            self.assertEqual(metrics["runnable_demand"], 0)
            self.assertTrue(metrics["quiescent"])
            self.assertEqual(metrics["demand_idle_ratio"], 0.0)
            self.assertGreater(metrics["drained_idle_ratio"], 0.25)
            self.assertGreater(metrics["idle_ratio"], 0.25)
            self.assertFalse(metrics["efficiency_alert"])
            prompt = _build_meta_prompt(root, 12, metrics=metrics)
            self.assertIn("efficiency_alert=False", prompt)
            self.assertIn("quiescent=True", prompt)
            self.assertIn("demand_idle_ratio=0.0", prompt)

    def test_meta_audit_mixed_demand_samples_isolate_drained_idle(self):
        from task.meta_audit import compute_system_efficiency_metrics
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows = [
                {"ts": now_iso, "runnable_demand": 0, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 5}]},
                {"ts": now_iso, "runnable_demand": 0, "active_tasks": [], "accounts": [{"name": "pro", "turns_5h": 5}]},
                {"ts": now_iso, "runnable_demand": 3, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}, {"task_id": "t_2", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 6}]},
                {"ts": now_iso, "runnable_demand": 3, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}, {"task_id": "t_2", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 7}]},
                {"ts": now_iso, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}, {"task_id": "t_2", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 8}]},
            ]
            (root / "patrol_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            (root / "missions.json").write_text(json.dumps({"missions": [{"id": "M1", "status": "PENDING"}, {"id": "M2", "status": "IN_PROGRESS"}]}), encoding="utf-8")
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["demand_samples"], 3)
            self.assertEqual(metrics["drained_samples"], 2)
            self.assertEqual(metrics["demand_idle_ratio"], 0.0)
            self.assertEqual(metrics["drained_idle_ratio"], 0.4)
            self.assertEqual(metrics["demand_avg_concurrency"], 2.0)
            self.assertFalse(metrics["efficiency_alert"])

    def test_stateless_exception_wake_models_cooldown_and_prompt(self):
        from task.exception_wake import DISPATCHER_STATE_FILE, EXCEPTION_WAKE_ROLE, select_wake_model, wake_exception_handler

        self.assertEqual(select_wake_model(["bridge_ws_disconnected"]), "helium")
        self.assertEqual(select_wake_model(["auth_required_detected"]), "helium")
        self.assertEqual(select_wake_model(["deadlock"]), "neon")
        self.assertEqual(select_wake_model(["paradigm_rfc_reflection"]), "neon")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            # 1. Default helium wake on P0 anomaly, prompt uses devctl -- gtask snapshot --json
            w1 = wake_exception_handler(store, ["bridge_ws_disconnected"], opts={"now_ts": 1000, "cooldown_sec": 600}, client_factory=cf)
            self.assertTrue(w1["ok"])
            self.assertEqual(w1["action"], "spawned")
            self.assertEqual(w1["model"], "helium")
            rec1 = store.get_task(w1["task_id"])
            self.assertEqual(rec1["role"], EXCEPTION_WAKE_ROLE)
            sent_prompt = stubs[rec1["account"]].created[0][1]
            self.assertIn("devctl -- gtask snapshot --json", sent_prompt)

            # Cooldown persisted in dispatcher_state.json blocks immediate re-wake
            dstate = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate["exception_wake"]["total_wakes"], 1)
            self.assertEqual(dstate["exception_wake"]["last_model"], "helium")
            w2 = wake_exception_handler(store, ["bridge_ws_disconnected"], opts={"now_ts": 1100, "cooldown_sec": 600}, client_factory=cf)
            self.assertTrue(w2["skipped"])
            self.assertEqual(w2["reason"], "cooldown_active")

            # 2. Deadlock trigger after cooldown escalates to neon
            w3 = wake_exception_handler(store, ["deadlock"], opts={"now_ts": 1700, "cooldown_sec": 600}, client_factory=cf)
            self.assertTrue(w3["ok"])
            self.assertEqual(w3["model"], "neon")
            dstate2 = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate2["exception_wake"]["total_wakes"], 2)

    def test_patrol_reclaims_meta_oneshot_superseded_control_and_surfaces_orphaned_halted(self):
        from task.exception_wake import EXCEPTION_WAKE_ROLE, EXCEPTION_WAKE_TITLE
        from task.meta_audit import META_STATE_FILE, META_TITLE

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            # 1. One-shot meta_audit_state.json lease (TURN_COMPLETED) -> auto-reclaimed
            meta_done = cmd_new(store, {"account": "pro", "model": "helium", "title": META_TITLE, "role": "meta_audit", "prompt": "audit"}, client_factory=cf)
            (root / META_STATE_FILE).write_text(json.dumps({"enabled": True, "last_task_id": meta_done["task_id"]}), encoding="utf-8")

            # 2. One-shot ADR-009 semantic brain wake & exception wake (TURN_COMPLETED) -> auto-reclaimed
            brain_done = cmd_new(store, {"account": "pro", "model": "neon", "title": "GTask Brain (anti_laziness_verification)", "role": "brain:anti_laziness_verification", "prompt": "verify"}, client_factory=cf)
            exc_done = cmd_new(store, {"account": "pro01", "model": "helium", "title": EXCEPTION_WAKE_TITLE, "role": EXCEPTION_WAKE_ROLE, "prompt": "triage"}, client_factory=cf)
            for rec_done in (meta_done, brain_done):
                store.update_task(rec_done["task_id"], lambda item: item.update({"turn_seq": 1, "turn_completed_at": "2020-01-01T00:00:00Z", "last_activity_at": "2020-01-01T00:00:00Z"}))
            (root / "missions.json").write_text(json.dumps({"config": {"enabled": False}, "missions": []}), encoding="utf-8")

            # 3. Superseded HALTED Brain/Meta/ExceptionWake with live Chrome leases -> auto-reclaimed
            brain_halted = cmd_new(store, {"account": "pro", "model": "neon", "title": "GTask Brain (deadlock_exception)", "role": "brain:deadlock_exception", "prompt": "halted brain"}, client_factory=cf)
            meta_halted = cmd_new(store, {"account": "pro", "model": "helium", "title": META_TITLE, "role": "meta_audit", "prompt": "halted meta"}, client_factory=cf)
            exc_halted = cmd_new(store, {"account": "pro01", "model": "helium", "title": EXCEPTION_WAKE_TITLE, "role": EXCEPTION_WAKE_ROLE, "prompt": "halted exc"}, client_factory=cf)
            for rec_h in (brain_halted, meta_halted, exc_halted):
                store.update_task(rec_h["task_id"], lambda item: item.update({"status": "HALTED", "halt_reason": "CAPTCHA_HALT"}))

            # 4. Remaining HALTED worker with live Chrome lease -> surfaced as orphaned_halted_lease
            worker_halted = cmd_new(store, {"account": "pro01", "model": "neon", "title": "Mission M99", "role": "worker", "prompt": "work"}, client_factory=cf)
            store.update_task(worker_halted["task_id"], lambda item: item.update({"status": "HALTED", "halt_reason": "CAPTCHA_HALT"}))

            # 5. HALTED worker whose Chrome lease is already gone -> NOT surfaced
            worker_gone = store.create_task({
                "account": "pro01",
                "lease_id": "ls_already_gone",
                "chat_url": "https://gemini.google.com/app/gone",
                "title": "Gone Worker",
                "requested_title": "Gone Worker",
                "role": "worker",
                "model": "neon",
                "status": "HALTED",
                "halt_reason": "TAB_CLOSED",
                "steer_count": 0,
                "max_steers": 5,
                "idle_timeout_sec": 7200,
            })

            res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            reclaimed = set(res["reclaimed_ids"])
            expected_reclaimed = {
                meta_done["task_id"],
                brain_done["task_id"],
                exc_done["task_id"],
                brain_halted["task_id"],
                meta_halted["task_id"],
                exc_halted["task_id"],
            }
            self.assertTrue(expected_reclaimed.issubset(reclaimed), f"Missing reclaimed IDs: {expected_reclaimed - reclaimed}")
            self.assertNotIn(worker_halted["task_id"], reclaimed)
            self.assertNotIn(worker_gone["task_id"], reclaimed)

            # Verify patrol_status.json surfaces remaining HALTED-with-live-lease as orphaned_halted_lease
            saved_status = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            orphans = [a for a in saved_status["health_anomalies"] if a.get("kind") == "orphaned_halted_lease"]
            self.assertEqual(len(orphans), 1)
            self.assertEqual(orphans[0]["task_id"], worker_halted["task_id"])
            self.assertEqual(orphans[0]["lease_id"], worker_halted["lease_id"])
            self.assertEqual(orphans[0]["account"], "pro01")
            self.assertEqual(orphans[0]["halt_reason"], "CAPTCHA_HALT")

    def test_patrol_log_compacts_drift_arrays_writes_atomically_and_cleans_stale_tmp(self):
        import os
        import time
        from task.patrol import _append_patrol_log

        drift = [".claude/settings.json", ".github/workflows/harness.yml", "ops/verify-harness.sh"]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            stale = root / "tmpwnny3ufi"
            stale.write_text("", encoding="utf-8")
            old_ts = time.time() - 7200
            os.utime(stale, (old_ts, old_ts))
            fresh = root / "tmpfresh123"
            fresh.write_text("active", encoding="utf-8")

            entry = {
                "ok": True,
                "ts": "2026-12-26T05:00:00Z",
                "runnable_demand": 1,
                "reclaimed_count": 0,
                "accounts": [{"name": "pro", "turns_5h": 12, "extra": "x" * 200}],
                "active_tasks": [{"task_id": "t_1", "status": "RUNNING", "title": "y" * 200}],
                "mission_roi": {"completed": 43, "by_mission": {f"M{i}": {"delta_5h_pct": 1.0} for i in range(40)}},
                "repo_health": [{"repo": "/r/gemini-auto", "harness_drift_files": list(drift)}],
                "health_anomalies": [
                    {"account": "host", "kind": "repo_commit_blocked_harness_drift", "repo": "/r", "drift_files": list(drift), "count": 3},
                ],
                "supervised": {
                    "skipped": True,
                    "reason": "all_missions_repo_blocked",
                    "skipped_blocked": [
                        {"mission_id": "M1", "repo": "/r", "reason": "repo_commit_blocked", "harness_drift_files": list(drift)},
                    ],
                },
            }
            _append_patrol_log(root, entry)

            self.assertTrue((root / ".patrol.lock").is_file())
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())

            log_line = (root / "patrol_log.jsonl").read_text(encoding="utf-8").strip()
            self.assertLess(len(log_line.encode("utf-8")), 400)
            logged = json.loads(log_line)
            self.assertNotIn("mission_roi", logged)
            self.assertNotIn("harness_drift_files", logged["repo_health"][0])
            self.assertEqual(logged["repo_health"][0]["harness_drift_count"], 3)
            self.assertEqual(logged["anomaly_count"], 1)
            self.assertEqual(logged["accounts"], [{"name": "pro", "turns_5h": 12}])
            self.assertEqual(logged["active_tasks"], [{"status": "RUNNING"}])

            # patrol_status.json preserves full original entry
            status = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["repo_health"][0]["harness_drift_files"], drift)
            self.assertEqual(status["mission_roi"]["completed"], 43)

    def test_meta_audit_writer_uses_file_lock_and_patrol_queue_is_retired(self):
        import task.patrol as patrol_mod
        from task.meta_audit import META_STATE_FILE, cmd_meta_audit, maybe_trigger_reactive_meta_audit

        self.assertFalse(hasattr(patrol_mod, "_run_supervisor_if_due"))
        self.assertFalse(hasattr(patrol_mod, "DEFAULT_SUPERVISOR_TITLE"))
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            # Stray legacy patrol_queue.json must be ignored by converged patrol --supervise
            (root / "patrol_queue.json").write_text(
                json.dumps({"enabled": True, "max_runs": 3, "runs_completed": 0, "min_interval_sec": 0, "prompt": "legacy"}),
                encoding="utf-8",
            )
            pat = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertIsNone(pat["supervised"])
            self.assertEqual(stubs["pro"].created, [])
            self.assertEqual(stubs["pro01"].created, [])

            mstate = root / META_STATE_FILE
            mstate.write_text(json.dumps({"enabled": True, "max_runs": 5, "runs_completed": 1, "min_interval_sec": 0, "reactive_cooldown_sec": 0, "last_run_ts": 0, "last_reactive_ts": 0}), encoding="utf-8")
            out = maybe_trigger_reactive_meta_audit(
                store,
                {"skipped": True, "reason": "all_missions_repo_blocked"},
                [],
                client_factory=cf,
            )
            self.assertTrue(out.get("ok"))
            self.assertTrue((root / ".meta_audit.lock").is_file())
            saved_meta = json.loads(mstate.read_text(encoding="utf-8"))
            self.assertEqual(saved_meta["runs_completed"], 2)
            self.assertEqual(saved_meta["last_reactive_trigger"], "supervised_all_missions_repo_blocked")

            res = cmd_meta_audit(store, force=True, client_factory=cf)
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("run"), 3)
            self.assertIn("memory", res)
            self.assertEqual(json.loads(mstate.read_text(encoding="utf-8"))["runs_completed"], 3)

    def test_patrol_detects_ext_version_drift_and_clears_when_aligned(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16"}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.15"}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})

            from unittest.mock import patch

            with patch("task.router.read_disk_ext_version", return_value=()):
                res = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
                drifts = [a for a in res["health_anomalies"] if a.get("kind") == "ext_version_drift"]
                self.assertEqual(len(drifts), 1)
                self.assertEqual(drifts[0]["latest_version"], "4.0.16")
                self.assertEqual(drifts[0]["lagging_accounts"], ["pro01"])
                self.assertEqual(drifts[0]["versions"], {"pro": "4.0.16", "pro01": "4.0.15"})
                acct_vers = {a["name"]: a["ext_version"] for a in res["accounts"]}
                self.assertEqual(acct_vers, {"pro": "4.0.16", "pro01": "4.0.15"})

                # Mixed telemetry (pro01 missing ext_version) also flags pro01 as unknown lagging
                (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                    json.dumps({"running": True, "auth_state": "OK"}),
                    encoding="utf-8",
                )
                res_unk = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
                drifts_unk = [a for a in res_unk["health_anomalies"] if a.get("kind") == "ext_version_drift"]
                self.assertEqual(len(drifts_unk), 1)
                self.assertEqual(drifts_unk[0]["lagging_accounts"], ["pro01"])
                self.assertEqual(drifts_unk[0]["versions"]["pro01"], "unknown")

                # Aligned versions clear drift
                (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                    json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16"}),
                    encoding="utf-8",
                )
                res_ok = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
                self.assertFalse([a for a in res_ok["health_anomalies"] if a.get("kind") == "ext_version_drift"])

    def test_router_reset_window_aware_weekly_and_ext_lag_preference(self):
        from task.quota import hours_until_weekly_reset, is_weekly_reset_imminent

        now_ts = datetime.datetime(2026, 12, 26, 13, 50, 0).timestamp()
        pro_usage = {"current_pct": 0, "weekly_pct": 66, "weekly_reset": "Resets Dec 26 at 10:44 PM"}
        pro01_usage = {"current_pct": 0, "weekly_pct": 3, "weekly_reset": "重置时间：1月2日7:06"}
        self.assertTrue(is_weekly_reset_imminent(pro_usage, now_ts=now_ts))
        self.assertFalse(is_weekly_reset_imminent(pro01_usage, now_ts=now_ts))
        self.assertAlmostEqual(hours_until_weekly_reset(pro_usage, now_ts=now_ts), 8.9, places=1)
        self.assertGreater(hours_until_weekly_reset(pro01_usage, now_ts=now_ts), 150.0)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            # pro has higher weekly_pct (66%) but imminent reset (<24h) -> must NOT be penalized vs pro01 (3%, resets Jan 2)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16", "usage": pro_usage}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16", "usage": pro01_usage}),
                encoding="utf-8",
            )
            ctx, chosen = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "fallback": True, "now_ts": now_ts}, client_factory=cf)
            self.assertEqual(ctx.name, "pro")
            self.assertEqual(chosen, "neon")

            # Even at 92% weekly with imminent reset, pro is not soft-threshold penalized
            hot_imminent = {"current_pct": 5, "weekly_pct": 92, "weekly_reset": "Resets Dec 26 at 10:44 PM"}
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16", "usage": hot_imminent}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16", "usage": {"current_pct": 5, "weekly_pct": 20, "weekly_reset": "重置时间：1月2日7:06"}}),
                encoding="utf-8",
            )
            ctx2, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "now_ts": now_ts}, client_factory=cf)
            self.assertEqual(ctx2.name, "pro")

            # Comparable usage -> prefer sandbox running latest ext_version (pro01 4.0.16 beats pro 4.0.15)
            same_usage = {"current_pct": 10, "weekly_pct": 10, "weekly_reset": "重置时间：1月2日7:06"}
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.15", "usage": same_usage}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ext_version": "4.0.16", "usage": same_usage}),
                encoding="utf-8",
            )
            ctx3, _ = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "now_ts": now_ts}, client_factory=cf)
            self.assertEqual(ctx3.name, "pro01")

    def test_adr010_no_downshift_5h_reset_routing_and_explicit_override(self):
        from task.quota import minutes_until_5h_reset, should_downshift_model

        now_ts = datetime.datetime(2026, 12, 26, 13, 50, 0).timestamp()
        # ADR-010: quota-driven silent model downshift is disabled across all thresholds
        self.assertEqual(should_downshift_model({"current_pct": 60, "weekly_pct": 10}, "neon", now_ts=now_ts), ("neon", ""))
        self.assertEqual(should_downshift_model({"current_pct": 20, "weekly_pct": 82, "weekly_reset": "重置时间：1月2日7:06"}, "neon", now_ts=now_ts), ("neon", ""))
        self.assertAlmostEqual(minutes_until_5h_reset({"current_reset": "Resets at 2:30 PM"}, now_ts=now_ts), 40.0, places=1)
        self.assertAlmostEqual(minutes_until_5h_reset({"current_reset": "重置时间：14:20"}, now_ts=now_ts), 30.0, places=1)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            hot_5h = {"current_pct": 65, "current_reset": "Resets at 6:00 PM", "weekly_pct": 20, "weekly_reset": "重置时间：1月2日7:06"}
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": hot_5h}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": hot_5h}),
                encoding="utf-8",
            )
            _, chosen = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "fallback": True, "now_ts": now_ts}, client_factory=cf)
            self.assertEqual(chosen, "neon")

            # Router prefers expiring 5h window when safe headroom exists
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 40, "current_reset": "Resets at 2:25 PM", "weekly_pct": 20}}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 15, "current_reset": "重置时间：18:00", "weekly_pct": 20}}),
                encoding="utf-8",
            )
            ctx_5h, m_5h = select_target_with_quota(root=root, opts={"auto": True, "model": "neon", "now_ts": now_ts}, client_factory=cf)
            self.assertEqual((ctx_5h.name, m_5h), ("pro", "neon"))

            # Explicit -a account override is preserved even when account is over hard 5h ceiling
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 98, "current_reset": "Resets at 2:25 PM", "weekly_pct": 99}}),
                encoding="utf-8",
            )
            ctx_exp, m_exp = select_target_with_quota(root=root, opts={"account": "pro", "auto": False, "model": "neon", "now_ts": now_ts}, client_factory=cf)
            self.assertEqual((ctx_exp.name, m_exp), ("pro", "neon"))

    def test_router_fallback_prefers_cool_helium_over_downshifted_hot_sandbox(self):
        now_ts = datetime.datetime(2026, 12, 26, 16, 15, 0).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            QuotaStore(root=root).mark_cooldown("pro01", "neon", minutes=5)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 98, "weekly_pct": 71}}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 1, "weekly_pct": 6}}),
                encoding="utf-8",
            )
            ctx, chosen = select_target_with_quota(
                root=root,
                opts={"auto": True, "model": "neon", "fallback": True, "now_ts": now_ts},
                client_factory=cf,
            )
            self.assertEqual(ctx.name, "pro01")
            self.assertEqual(chosen, "helium")

    def test_mission_quota_delta_roi_accounting_on_completion(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 12, "weekly_pct": 40}}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 50, "weekly_pct": 50}}),
                encoding="utf-8",
            )
            mpath = root / "missions.json"
            mpath.write_text(json.dumps({
                "config": {"enabled": True, "min_worker_interval_sec": 1, "observer_every_n_ticks": 5, "ticks_completed": 1, "last_tick_ts": 0},
                "missions": [{"id": "M99", "priority": 10, "status": "PENDING", "model": "helium", "title": "Quota ROI Test", "attempts": 0}],
            }), encoding="utf-8")
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            out = run_mission_tick(store, force=True, client_factory=cf)
            self.assertTrue(out.get("ok"))
            d0 = out["dispatched"][0]
            self.assertEqual(d0["account"], "pro")
            self.assertEqual(d0["quota_start"]["start_5h_pct"], 12.0)
            self.assertEqual(d0["quota_start"]["start_weekly_pct"], 40.0)

            # Simulate mission completion with quota burn: 5h 12->27 (+15), weekly 40->44 (+4)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "usage": {"current_pct": 27, "weekly_pct": 44}}),
                encoding="utf-8",
            )
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["status"] = "DONE"
            mpath.write_text(json.dumps(doc), encoding="utf-8")

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            roi = pat["mission_roi"]
            self.assertEqual(roi["completed"], 1)
            self.assertEqual(roi["avg_delta_5h_pct"], 15.0)
            self.assertEqual(roi["avg_delta_weekly_pct"], 4.0)
            self.assertEqual(roi["recent"][-1]["mission_id"], "M99")

            # Idempotent on second patrol tick
            pat2 = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(pat2["mission_roi"]["completed"], 1)

            # Window-reset-crossed case records reset_crossed_5h=True and delta=None
            qstore = QuotaStore(root=root)
            qstore.record_mission_start("M100", "pro", "helium", {"current_pct": 40, "weekly_pct": 44})
            rec_reset = qstore.record_mission_done("M100", "pro", {"current_pct": 5, "weekly_pct": 46}, {"attempt": 1})
            self.assertIsNone(rec_reset["delta_5h_pct"])
            self.assertTrue(rec_reset["reset_crossed_5h"])
            self.assertEqual(rec_reset["delta_weekly_pct"], 2.0)

    def test_patrol_detects_dead_stream_stall_and_flags_stuck_worker_tabs(self):
        from task.anomalies import detect_dead_stream_stall_anomalies, parse_remote_thinking_idle_sec

        self.assertEqual(parse_remote_thinking_idle_sec("REMOTE_THINKING (idle 300s/120s)"), 300)
        self.assertEqual(parse_remote_thinking_idle_sec("REMOTE_THINKING (idle 425s)"), 425)
        self.assertIsNone(parse_remote_thinking_idle_sec("STREAMING (450s)"))
        self.assertIsNone(parse_remote_thinking_idle_sec("IDLE"))

        boundary = detect_dead_stream_stall_anomalies(
            "pro",
            {
                "tabs": [
                    {"role": "LEASE", "lease_id": "ls_ok1", "state": "REMOTE_THINKING (idle 299s/120s)", "active_streams": 0},
                    {"role": "LEASE", "lease_id": "ls_ok2", "state": "REMOTE_THINKING (idle 450s/120s)", "active_streams": 1},
                    {"role": "LEASE", "lease_id": "ls_ok3", "state": "STREAMING (500s)", "active_streams": 0},
                    {"role": "LEASE", "lease_id": "ls_hit", "state": "REMOTE_THINKING (idle 300s/120s)", "active_streams": 0},
                ]
            },
        )
        self.assertEqual([a["lease_id"] for a in boundary], ["ls_hit"])
        self.assertEqual(boundary[0]["idle_sec"], 300)
        self.assertTrue(boundary[0]["stuck_worker"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            worker = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M99", "role": "worker", "prompt": "work"},
                client_factory=cf,
            )
            w_rec = store.get_task(worker["task_id"])
            stubs["pro"].leases[w_rec["lease_id"]]["status"] = "THINKING"
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "ws_connected": True,
                    "tabs": [
                        {
                            "role": "LEASE",
                            "lease_id": w_rec["lease_id"],
                            "url": w_rec["chat_url"],
                            "title": "Mission M99",
                            "state": "REMOTE_THINKING (idle 340s/120s)",
                            "active_streams": 0,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": "ls_untracked_worker",
                            "url": "https://gemini.google.com/app/untracked",
                            "title": "Ad-hoc Worker",
                            "state": "REMOTE_THINKING (idle 315s/120s)",
                            "active_streams": 0,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": "ls_healthy_stream",
                            "url": "https://gemini.google.com/app/healthy",
                            "title": "Streaming Worker",
                            "state": "REMOTE_THINKING (idle 400s/120s)",
                            "active_streams": 1,
                        },
                    ],
                }),
                encoding="utf-8",
            )
            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            stalls = [a for a in pat["health_anomalies"] if a.get("kind") == "dead_stream_stall"]
            self.assertEqual(len(stalls), 2)
            by_lid = {a["lease_id"]: a for a in stalls}
            self.assertIn(w_rec["lease_id"], by_lid)
            self.assertEqual(by_lid[w_rec["lease_id"]]["task_id"], worker["task_id"])
            self.assertEqual(by_lid[w_rec["lease_id"]]["task_role"], "worker")
            self.assertTrue(by_lid[w_rec["lease_id"]]["stuck_worker"])
            self.assertIn("ls_untracked_worker", by_lid)
            self.assertTrue(by_lid["ls_untracked_worker"]["stuck_worker"])
            self.assertEqual(len(pat["stuck_worker_tabs"]), 2)
            saved = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved["stuck_worker_tabs"]), 2)

    def test_dead_stream_stall_excludes_critic_and_control_roles_from_stuck_worker_wake(self):
        from task.anomalies import detect_dead_stream_stall_anomalies
        from task.exception_wake import collect_exception_triggers

        idx = {
            "by_lease": {
                ("ultra", "ls_critic"): {"task_id": "t_critic", "role": "critic"},
                ("ultra", "ls_epic_critic"): {"task_id": "t_epic_critic", "role": "epic:critic"},
                ("ultra", "ls_worker"): {"task_id": "t_worker", "role": "worker"},
            },
            "by_url": {},
        }
        anoms = detect_dead_stream_stall_anomalies(
            "ultra",
            {
                "tabs": [
                    {"role": "LEASED", "lease_id": "ls_critic", "state": "REMOTE_THINKING (idle 714s/120s)", "active_streams": 0},
                    {"role": "LEASED", "lease_id": "ls_epic_critic", "state": "REMOTE_THINKING (idle 720s/120s)", "active_streams": 0},
                    {"role": "LEASED", "lease_id": "ls_worker", "state": "REMOTE_THINKING (idle 714s/120s)", "active_streams": 0},
                ]
            },
            task_index=idx,
        )
        by_lid = {a["lease_id"]: a for a in anoms}
        self.assertFalse(by_lid["ls_critic"]["stuck_worker"])
        self.assertFalse(by_lid["ls_epic_critic"]["stuck_worker"])
        self.assertTrue(by_lid["ls_worker"]["stuck_worker"])
        self.assertEqual(collect_exception_triggers([by_lid["ls_critic"], by_lid["ls_epic_critic"]]), [])
        self.assertEqual(collect_exception_triggers([by_lid["ls_worker"]]), ["stuck_worker_dead_stream_stall"])

    def test_dead_stream_stall_excludes_released_unleased_history_tabs(self):
        from task.anomalies import _index_task_record, detect_dead_stream_stall_anomalies
        from task.exception_wake import collect_exception_triggers

        by_lease, by_url = {}, {}
        _index_task_record(
            {
                "task_id": "t_rel_hist",
                "account": "pro",
                "lease_id": "ls_rel_hist",
                "chat_url": "https://gemini.google.com/app/relhist",
                "role": "worker",
                "status": "RELEASED",
            },
            by_lease,
            by_url,
        )
        _index_task_record(
            {
                "task_id": "t_rel_leased",
                "account": "pro",
                "lease_id": "ls_rel_leased",
                "chat_url": "https://gemini.google.com/app/relleased",
                "role": "worker",
                "status": "RELEASED",
            },
            by_lease,
            by_url,
        )
        _index_task_record(
            {
                "task_id": "t_active_nol",
                "account": "pro",
                "lease_id": "ls_active_nol",
                "chat_url": "https://gemini.google.com/app/activenol",
                "role": "worker",
                "status": "ACTIVE",
            },
            by_lease,
            by_url,
        )
        _index_task_record(
            {
                "task_id": "t_rel_passive",
                "account": "pro",
                "lease_id": "ls_rel_passive",
                "chat_url": "https://gemini.google.com/app/relpassive",
                "role": "worker",
                "status": "RELEASED",
            },
            by_lease,
            by_url,
        )
        _index_task_record(
            {
                "task_id": "t_active_passive",
                "account": "pro",
                "lease_id": "ls_active_passive",
                "chat_url": "https://gemini.google.com/app/activepassive",
                "role": "worker",
                "status": "ACTIVE",
            },
            by_lease,
            by_url,
        )
        anoms = detect_dead_stream_stall_anomalies(
            "pro",
            {
                "tabs": [
                    {"role": "HISTORY", "lease_id": "", "url": "https://gemini.google.com/app/relhist", "state": "REMOTE_THINKING (idle 1756s/120s)", "active_streams": 0},
                    {"role": "HISTORY", "lease_id": "", "url": "https://gemini.google.com/app/activenol", "state": "REMOTE_THINKING (idle 796s/120s)", "active_streams": 0},
                    {"role": "PASSIVE", "lease_id": "", "url": "https://gemini.google.com/app/relpassive", "state": "REMOTE_THINKING (idle 796s/120s)", "active_streams": 0},
                    {"role": "PASSIVE", "lease_id": "", "url": "https://gemini.google.com/app/activepassive", "state": "REMOTE_THINKING (idle 796s/120s)", "active_streams": 0},
                    {"role": "LEASED", "lease_id": "ls_rel_leased", "url": "https://gemini.google.com/app/relleased", "state": "REMOTE_THINKING (idle 796s/120s)", "active_streams": 0},
                ]
            },
            task_index={"by_lease": by_lease, "by_url": by_url},
        )
        by_url_out = {a["url"]: a for a in anoms}
        self.assertNotIn("https://gemini.google.com/app/relhist", by_url_out)
        self.assertNotIn("https://gemini.google.com/app/activenol", by_url_out)
        self.assertNotIn("https://gemini.google.com/app/relpassive", by_url_out)
        self.assertTrue(by_url_out["https://gemini.google.com/app/activepassive"]["stuck_worker"])
        self.assertTrue(by_url_out["https://gemini.google.com/app/relleased"]["stuck_worker"])
        self.assertEqual(collect_exception_triggers(anoms), ["stuck_worker_dead_stream_stall"])

    def test_patrol_reclaims_terminal_missions_stuck_in_dead_stream_stall(self):
        from task.patrol import _safe_reclaim_terminal_mission_task

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            t_done = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M_DONE", "role": "worker", "prompt": "done"},
                client_factory=cf,
            )
            t_parked = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M_PARKED", "role": "worker", "prompt": "parked"},
                client_factory=cf,
            )
            t_active = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M_ACTIVE", "role": "worker", "prompt": "active"},
                client_factory=cf,
            )
            t_stream = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M_STREAM", "role": "worker", "prompt": "stream"},
                client_factory=cf,
            )
            t_race = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission M_RACE", "role": "worker", "prompt": "race"},
                client_factory=cf,
            )

            recs = {tid: store.get_task(tid) for tid in (t_done["task_id"], t_parked["task_id"], t_active["task_id"], t_stream["task_id"], t_race["task_id"])}
            for rec in recs.values():
                stubs["pro"].leases[rec["lease_id"]]["status"] = "THINKING"

            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_DONE", "priority": 10, "status": "DONE", "last_task_id": t_done["task_id"]},
                        {"id": "M_PARKED", "priority": 20, "status": "PARKED_NEEDS_DECISION", "last_task_id": t_parked["task_id"]},
                        {"id": "M_ACTIVE", "priority": 30, "status": "IN_PROGRESS", "last_task_id": t_active["task_id"]},
                        {"id": "M_STREAM", "priority": 40, "status": "DONE", "last_task_id": t_stream["task_id"]},
                        {"id": "M_RACE", "priority": 50, "status": "DONE", "last_task_id": t_race["task_id"]},
                    ],
                }),
                encoding="utf-8",
            )

            status_path = root / "accounts" / "pro" / "state" / "status.json"
            status_path.write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "ws_connected": True,
                    "tabs": [
                        {
                            "role": "LEASE",
                            "lease_id": recs[t_done["task_id"]]["lease_id"],
                            "url": recs[t_done["task_id"]]["chat_url"],
                            "title": "Mission M_DONE",
                            "state": "REMOTE_THINKING (idle 340s/120s)",
                            "active_streams": 0,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": recs[t_parked["task_id"]]["lease_id"],
                            "url": recs[t_parked["task_id"]]["chat_url"],
                            "title": "Mission M_PARKED",
                            "state": "REMOTE_THINKING (idle 305s/120s)",
                            "active_streams": 0,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": recs[t_active["task_id"]]["lease_id"],
                            "url": recs[t_active["task_id"]]["chat_url"],
                            "title": "Mission M_ACTIVE",
                            "state": "REMOTE_THINKING (idle 400s/120s)",
                            "active_streams": 0,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": recs[t_stream["task_id"]]["lease_id"],
                            "url": recs[t_stream["task_id"]]["chat_url"],
                            "title": "Mission M_STREAM",
                            "state": "REMOTE_THINKING (idle 450s/120s)",
                            "active_streams": 1,
                        },
                        {
                            "role": "LEASE",
                            "lease_id": recs[t_race["task_id"]]["lease_id"],
                            "url": recs[t_race["task_id"]]["chat_url"],
                            "title": "Mission M_RACE",
                            "state": "REMOTE_THINKING (idle 299s/120s)",
                            "active_streams": 0,
                        },
                    ],
                }),
                encoding="utf-8",
            )

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(
                set(pat["mission_reclaimed_ids"]),
                {t_done["task_id"], t_parked["task_id"]},
            )
            self.assertIn(recs[t_done["task_id"]]["lease_id"], stubs["pro"].released)
            self.assertIn(recs[t_parked["task_id"]]["lease_id"], stubs["pro"].released)
            self.assertEqual(store.get_task(t_done["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_parked["task_id"])["status"], "RELEASED")
            self.assertNotIn(recs[t_active["task_id"]]["lease_id"], stubs["pro"].released)
            self.assertNotIn(recs[t_stream["task_id"]]["lease_id"], stubs["pro"].released)
            self.assertNotIn(recs[t_race["task_id"]]["lease_id"], stubs["pro"].released)
            # Re-read safety guard rejects a task whose live tab is no longer stalled
            self.assertFalse(_safe_reclaim_terminal_mission_task(store, t_race["task_id"], cf))
            self.assertFalse(_safe_reclaim_terminal_mission_task(store, t_stream["task_id"], cf))

    def test_patrol_reclaims_archived_missions_and_reconciles_roi(self):
        from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, read_archived_missions_tail, write_missions_compacted

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "ws_connected": True, "usage": {"current_pct": 25, "weekly_pct": 50}}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            qstore = QuotaStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            t_done_stall = cmd_new(
                store,
                {"account": "pro", "model": "helium", "title": "Mission VNEXT-01", "role": "worker", "prompt": "stall"},
                client_factory=cf,
            )
            t_done_completed = cmd_new(
                store,
                {"account": "pro", "model": "neon", "title": "Mission DDZ-05", "role": "worker", "prompt": "done"},
                client_factory=cf,
            )
            t_parked_arch = cmd_new(
                store,
                {"account": "pro01", "model": "neon", "title": "Mission P-ARCH", "role": "worker", "prompt": "parked"},
                client_factory=cf,
            )
            t_active = cmd_new(
                store,
                {"account": "pro01", "model": "helium", "title": "Mission M_LIVE", "role": "worker", "prompt": "live"},
                client_factory=cf,
            )

            r_stall = store.get_task(t_done_stall["task_id"])
            r_comp = store.get_task(t_done_completed["task_id"])
            r_park = store.get_task(t_parked_arch["task_id"])
            r_live = store.get_task(t_active["task_id"])

            stubs["pro"].leases[r_stall["lease_id"]]["status"] = "THINKING"
            stubs["pro"].leases[r_comp["lease_id"]]["status"] = "TURN_COMPLETED"
            stubs["pro01"].leases[r_park["lease_id"]]["status"] = "TURN_COMPLETED"
            stubs["pro01"].leases[r_live["lease_id"]]["status"] = "TURN_COMPLETED"

            qstore.record_mission_start("VNEXT-01", "pro", "helium", {"current_pct": 10, "weekly_pct": 48})
            qstore.record_mission_start("DDZ-05", "pro", "neon", {"current_pct": 15, "weekly_pct": 49})

            mpath = root / "missions.json"
            doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "VNEXT-01", "priority": 10, "status": "DONE", "model": "helium", "attempts": 1, "last_task_id": t_done_stall["task_id"]},
                    {"id": "DDZ-05", "priority": 12, "status": "DONE", "model": "neon", "attempts": 1, "last_task_id": t_done_completed["task_id"]},
                    {"id": "M_LIVE", "priority": 20, "status": "IN_PROGRESS", "model": "helium", "attempts": 1, "last_task_id": t_active["task_id"]},
                ],
                "done_ids": [],
            }
            archived_count = write_missions_compacted(mpath, doc)
            self.assertEqual(archived_count, 2)
            # Also append an archived PARKED_NEEDS_DECISION line plus a corrupt line
            arch_path = root / DEFAULT_MISSIONS_ARCHIVE_FILE
            with open(arch_path, "a", encoding="utf-8") as fh:
                fh.write("not-valid-json\n")
                fh.write(json.dumps({"id": "P-ARCH", "status": "PARKED_NEEDS_DECISION", "last_task_id": t_parked_arch["task_id"]}) + "\n")

            # Bounded tail check (max_bytes forces truncation of leading partial line)
            tail = read_archived_missions_tail(arch_path, max_lines=2, max_bytes=120)
            self.assertEqual([r["id"] for r in tail], ["P-ARCH"])

            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "ws_connected": True,
                    "usage": {"current_pct": 25, "weekly_pct": 50},
                    "tabs": [
                        {
                            "role": "LEASE",
                            "lease_id": r_stall["lease_id"],
                            "url": r_stall["chat_url"],
                            "title": "Mission VNEXT-01",
                            "state": "REMOTE_THINKING (idle 3455s/120s)",
                            "active_streams": 0,
                        },
                    ],
                }),
                encoding="utf-8",
            )

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(
                set(pat["mission_reclaimed_ids"]),
                {t_done_stall["task_id"], t_done_completed["task_id"], t_parked_arch["task_id"]},
            )
            self.assertEqual(store.get_task(t_done_stall["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_done_completed["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_parked_arch["task_id"])["status"], "RELEASED")
            self.assertEqual(store.get_task(t_active["task_id"])["status"], "ACTIVE")

            # ROI reconciled for archived DONE missions and cleared from mission_starts
            self.assertEqual(pat["mission_roi"]["completed"], 2)
            self.assertEqual(qstore.load().get("mission_starts"), {})
            # Second patrol tick is idempotent
            pat2 = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(pat2["mission_roi"]["completed"], 2)

    def test_patrol_dispatcher_stale_vs_healthy_and_lock_idempotency(self):
        from task.dispatcher import (
            DISPATCHER_LOCK_FILE,
            DISPATCHER_STATE_FILE,
            detect_dispatcher_stale_anomaly,
            dispatch_once,
        )
        from task.store import _FileLock

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            now = time.time()
            stale_iso = datetime.datetime.fromtimestamp(now - 600, datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            fresh_iso = datetime.datetime.fromtimestamp(now - 30, datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

            # Case 1: Stale dispatcher with runnable PENDING mission -> emits dispatcher_stale in patrol_status.json
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_RUN", "priority": 10, "status": "PENDING", "model": "helium", "title": "Ready"},
                        {"id": "M_WAIT", "priority": 20, "status": "PENDING", "depends_on": ["M_RUN"], "title": "Waiting"},
                    ],
                }),
                encoding="utf-8",
            )
            (root / DISPATCHER_STATE_FILE).write_text(json.dumps({"updated_at": stale_iso, "total_cycles": 10}), encoding="utf-8")
            pat_stale = cmd_patrol(store, opts={"idle": "2h", "supervise": False}, client_factory=cf)
            stale_hits = [a for a in pat_stale["health_anomalies"] if a.get("kind") == "dispatcher_stale"]
            self.assertEqual(len(stale_hits), 1)
            self.assertEqual(stale_hits[0]["runnable_count"], 1)
            self.assertEqual(stale_hits[0]["runnable_mission_ids"], ["M_RUN"])
            self.assertGreaterEqual(stale_hits[0]["stale_sec"], 590)
            saved_status = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertTrue(any(a.get("kind") == "dispatcher_stale" for a in saved_status["health_anomalies"]))

            # Case 2: Missing dispatcher_state.json with runnable PENDING mission -> emits dispatcher_stale (stale_sec == -1)
            (root / DISPATCHER_STATE_FILE).unlink()
            missing_hit = detect_dispatcher_stale_anomaly(root, now_ts=now)
            self.assertIsNotNone(missing_hit)
            self.assertEqual(missing_hit["stale_sec"], -1)

            # Case 3: Healthy (fresh) dispatcher_state.json -> no dispatcher_stale anomaly
            (root / DISPATCHER_STATE_FILE).write_text(json.dumps({"updated_at": fresh_iso, "total_cycles": 11}), encoding="utf-8")
            pat_fresh = cmd_patrol(store, opts={"idle": "2h", "supervise": False}, client_factory=cf)
            self.assertFalse(any(a.get("kind") == "dispatcher_stale" for a in pat_fresh["health_anomalies"]))

            # Case 4: Stale dispatcher with NO runnable PENDING missions (only IN_PROGRESS / waiting) -> no anomaly
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_RUN", "priority": 10, "status": "IN_PROGRESS"},
                        {"id": "M_WAIT", "priority": 20, "status": "PENDING", "depends_on": ["M_RUN"]},
                    ],
                }),
                encoding="utf-8",
            )
            (root / DISPATCHER_STATE_FILE).write_text(json.dumps({"updated_at": stale_iso, "total_cycles": 11}), encoding="utf-8")
            self.assertIsNone(detect_dispatcher_stale_anomaly(root, now_ts=now))

            # Case 5: Non-blocking lock prevents duplicate concurrent dispatches
            with _FileLock(root / DISPATCHER_LOCK_FILE):
                busy = dispatch_once(store, client_factory=cf)
                self.assertTrue(busy["ok"])
                self.assertTrue(busy["skipped"])
                self.assertEqual(busy["reason"], "dispatcher_busy")
                self.assertEqual(busy["dispatched"], [])

    def test_patrol_supervise_wakes_stateless_exception_handler_only_on_hard_p0(self):
        from app.diag_store import append_diag

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            (root / "missions.json").write_text(json.dumps({"config": {"enabled": False}, "missions": []}), encoding="utf-8")

            # Healthy patrol -> zero exception wake spawned
            pat_ok = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertIsNone(pat_ok["exception_wake"])

            # Hard P0 anomaly (reload_budget_exhausted on pro) -> spawns stateless helium exception wake
            pro_state = root / "accounts" / "pro" / "state"
            append_diag(pro_state, "reload_budget_exhausted", severity="warn", fields={"reason": "max_reloads_per_hour"}, now=time.time() - 60)
            pat_err = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            ew = pat_err["exception_wake"]
            self.assertIsNotNone(ew)
            self.assertTrue(ew["ok"])
            self.assertEqual(ew["action"], "spawned")
            self.assertEqual(ew["model"], "helium")
            self.assertIn("reload_budget_exhausted", ew["triggers"])

    def test_upgraded_verify_harness_unblocks_local_commits_despite_branch_history(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            self._init_temp_git_repo(repo)
            (repo / "ops").mkdir()
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# GITHUB_ACTIONS scoped\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add harness"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "feat/v2-harness"], cwd=str(repo), check=True, capture_output=True)
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# GITHUB_ACTIONS upgraded\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "upgrade harness"], cwd=str(repo), check=True, capture_output=True)

            st_clean = inspect_repo_state(str(repo))
            self.assertFalse(st_clean["commit_blocked"])
            self.assertFalse(st_clean["commit_deferred"])
            self.assertEqual(st_clean["harness_drift_files"], [])

            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# GITHUB_ACTIONS tampered\nexit 0\n", encoding="utf-8")
            st_tampered = inspect_repo_state(str(repo))
            self.assertTrue(st_tampered["commit_blocked"])
            self.assertEqual(st_tampered["commit_block_reason"], "harness_working_tree_tampered")

    def test_patrol_supervise_rotates_stalled_in_progress_mission_and_wakes_on_exhaustion(self):
        from task.service import cmd_new
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)
            spawned = cmd_new(store, {"account": "pro01", "model": "neon", "title": "Stuck Mission", "prompt": "work"}, client_factory=cf)
            tid = spawned["task_id"]
            lid = store.get_task(tid)["lease_id"]
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(json.dumps({
                "running": True, "auth_state": "OK", "active_leases": 1,
                "usage": {"current_pct": 100, "weekly_pct": 16},
                "tabs": [{"url": "https://gemini.google.com/app/stuck001", "role": "LEASED", "lease_id": lid, "state": "REMOTE_THINKING (idle 450s/120s)", "active_streams": 0}],
            }), encoding="utf-8")
            (root / "accounts" / "pro" / "state" / "status.json").write_text(json.dumps({
                "running": True, "auth_state": "OK", "active_leases": 0, "usage": {"current_pct": 0, "weekly_pct": 0}, "tabs": [],
            }), encoding="utf-8")
            (root / "missions.json").write_text(json.dumps({
                "config": {"enabled": True},
                "missions": [{"id": "M-STUCK", "priority": 10, "status": "IN_PROGRESS", "model": "neon", "title": "Stuck Mission", "attempts": 1, "last_task_id": tid, "last_account": "pro01"}],
            }), encoding="utf-8")

            pat = cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=cf)
            self.assertIn(tid, pat["reclaimed_ids"])
            self.assertIsNone(pat["exception_wake"])
            mdoc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            m_after = mdoc["missions"][0]
            self.assertEqual(m_after["stall_rotations"], 1)
            self.assertEqual(m_after["last_account"], "pro")
            self.assertEqual(m_after["status"], "IN_PROGRESS")

    def test_patrol_and_dispatch_surface_parity_readiness_and_idle_gate(self):
        from task.dispatcher import cmd_dispatch
        from task.parity import PARITY_STATE_FILE, run_idle_parity_gate
        from task.router import latest_ext_version

        latest_ver = ".".join(str(p) for p in latest_ext_version([]))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            (root / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            # pro: missing ext_version & warm_pool, active_leases=0; pro01: latest ext & warm_pool.ready=True
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({"running": True, "auth_state": "OK", "active_leases": 0}),
                encoding="utf-8",
            )
            (root / "accounts" / "pro01" / "state" / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": latest_ver,
                    "active_leases": 0,
                    "warm_pool": {"ready": True, "hits": 2, "misses": 0},
                }),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            pro_stub = _AcctStub("pro")
            pro01_stub = _AcctStub("pro01")
            cf = _FakeClient({"pro": pro_stub, "pro01": pro01_stub})

            # 1. Patrol status surfaces readiness flags/reasons & parity runbook without restarting by default
            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            by_acct = {a["name"]: a for a in pat["accounts"]}
            self.assertFalse(by_acct["pro"]["parity_ready"])
            self.assertTrue(by_acct["pro"]["ext_lagging"])
            self.assertFalse(by_acct["pro"]["warm_pool_present"])
            self.assertIn("ext_version_missing", by_acct["pro"]["readiness_reason"])
            self.assertIn("warm_pool_missing", by_acct["pro"]["readiness_reason"])
            self.assertTrue(by_acct["pro01"]["parity_ready"])
            self.assertFalse(by_acct["pro01"]["ext_lagging"])
            self.assertTrue(by_acct["pro01"]["warm_pool_ready"])
            self.assertEqual(by_acct["pro01"]["readiness_reason"], "ok")
            self.assertEqual(pat["parity"]["runbook_commands"], ["gauto restart -a pro"])
            self.assertEqual(pat["parity"]["triggered"], [])

            # 2. Dispatch status --json surfaces the same readiness fields
            dsp = cmd_dispatch(store, action="status", client_factory=cf)
            dsp_by_acct = {a["name"]: a for a in dsp["accounts"]}
            self.assertFalse(dsp_by_acct["pro"]["parity_ready"])
            self.assertIn("warm_pool_missing", dsp_by_acct["pro"]["readiness_reason"])
            self.assertTrue(dsp_by_acct["pro01"]["parity_ready"])
            self.assertEqual(dsp_by_acct["pro01"]["readiness_reason"], "ok")

            # 3. PB-04: active_leases > 0 strictly blocks parity reload trigger
            restarts = []

            def fake_restart(acct_name):
                restarts.append(acct_name)
                return True, "restarted"

            snaps_busy = [
                {"name": "pro", "running": True, "auth_state": "OK", "ext_version": "", "active_leases": 2, "warm_pool": None},
                {"name": "pro01", "running": True, "auth_state": "OK", "ext_version": latest_ver, "active_leases": 0, "warm_pool": {"ready": True}},
            ]
            gate_busy = run_idle_parity_gate(
                root, snaps_busy, opts={"auto_reload": True, "self_account": "pro01", "restart_fn": fake_restart, "now_ts": 1000}
            )
            self.assertEqual(restarts, [])
            self.assertEqual(gate_busy["candidates"], [])
            self.assertEqual(gate_busy["deferred"][0]["action"], "deferred_active_leases")

            # 4. PB-04: self-container strictly blocks parity reload trigger even when active_leases == 0
            snaps_idle = [
                {"name": "pro", "running": True, "auth_state": "OK", "ext_version": "", "active_leases": 0, "warm_pool": None},
                {"name": "pro01", "running": True, "auth_state": "OK", "ext_version": latest_ver, "active_leases": 0, "warm_pool": {"ready": True}},
            ]
            gate_self = run_idle_parity_gate(
                root, snaps_idle, opts={"auto_reload": True, "self_account": "pro", "restart_fn": fake_restart, "now_ts": 1000}
            )
            self.assertEqual(restarts, [])
            self.assertEqual(gate_self["deferred"][0]["action"], "deferred_self_container")

            # 5. Idle alternate lagging sandbox triggers restart once, then respects cooldown
            gate_go = run_idle_parity_gate(
                root, snaps_idle, opts={"auto_reload": True, "self_account": "pro01", "restart_fn": fake_restart, "now_ts": 2000}
            )
            self.assertEqual(restarts, ["pro"])
            self.assertEqual(len(gate_go["triggered"]), 1)
            self.assertTrue((root / PARITY_STATE_FILE).is_file())

            gate_cd = run_idle_parity_gate(
                root, snaps_idle, opts={"auto_reload": True, "self_account": "pro01", "restart_fn": fake_restart, "now_ts": 2500}
            )
            self.assertEqual(restarts, ["pro"])
            self.assertEqual(gate_cd["deferred"][0]["action"], "deferred_cooldown")


    def test_record_mission_roi_overlap_normalization_and_distortion_flags(self):
        from task.quota import estimate_model_5h_costs, record_mission_roi

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            qstore = QuotaStore(root=root)

            # 1. Two overlapping missions on 'pro' (staggered window: total account delta 10% -> 34% = 24.0%)
            qstore.record_mission_start("OV-1", "pro", "helium", {"current_pct": 10.0, "weekly_pct": 40.0}, now_ts=1000)
            qstore.record_mission_start("OV-2", "pro", "helium", {"current_pct": 18.0, "weekly_pct": 42.0}, now_ts=1150)
            qstore.record_mission_roi("OV-1", "pro", {"current_pct": 26.0, "weekly_pct": 44.0}, {"attempt": 1, "now_ts": 1300})
            record_mission_roi(root, "OV-2", "pro", {"current_pct": 34.0, "weekly_pct": 46.0}, {"attempt": 1, "now_ts": 1450})

            rows = qstore.load(now_ts=1500)["mission_roi"]
            by_id = {r["mission_id"]: r for r in rows}
            acct_delta = 34.0 - 10.0
            attr_sum = by_id["OV-1"]["attributed_delta_5h_pct"] + by_id["OV-2"]["attributed_delta_5h_pct"]
            # Sum of attributed deltas matches true account delta within +-5%
            self.assertAlmostEqual(attr_sum, acct_delta, delta=acct_delta * 0.05)
            self.assertFalse(by_id["OV-1"]["saturated_100pct"])
            self.assertFalse(by_id["OV-1"]["cache_stale"])

            # 2. Saturated 100% -> 100% mission tagged saturated_100pct=True, cache_stale=False
            qstore.record_mission_start("SAT-1", "pro01", "neon", {"current_pct": 100.0, "weekly_pct": 60.0}, now_ts=2000)
            rec_sat = qstore.record_mission_roi("SAT-1", "pro01", {"current_pct": 100.0, "weekly_pct": 60.0}, {"attempt": 1, "now_ts": 2200})
            self.assertTrue(rec_sat["saturated_100pct"])
            self.assertFalse(rec_sat["cache_stale"])

            # 3. Cache-stale 16% -> 16% and missing end_usage tagged cache_stale=True
            qstore.record_mission_start("STALE-1", "pro01", "neon", {"current_pct": 16.0, "weekly_pct": 50.0}, now_ts=3000)
            rec_stale = qstore.record_mission_roi("STALE-1", "pro01", {"current_pct": 16.0, "weekly_pct": 50.0}, {"attempt": 1, "now_ts": 3100})
            self.assertFalse(rec_stale["saturated_100pct"])
            self.assertTrue(rec_stale["cache_stale"])
            self.assertIsNone(rec_stale["attributed_delta_5h_pct"])

            qstore.record_mission_start("NULL-1", "pro01", "neon", {"current_pct": 20.0, "weekly_pct": 50.0}, now_ts=4000)
            rec_null = qstore.record_mission_roi("NULL-1", "pro01", None, {"attempt": 1, "now_ts": 4100})
            self.assertTrue(rec_null["cache_stale"])
            self.assertIsNone(rec_null["attributed_delta_5h_pct"])

            # 4. Cost estimation uses attributed_delta_5h_pct and excludes saturated/cache_stale rows
            costs = estimate_model_5h_costs(qstore.load(now_ts=4200)["mission_roi"])
            self.assertEqual(costs["helium"], 12.0)
            self.assertEqual(costs["neon"], 12.0)  # unchanged default; saturated/stale rows ignored

    def test_reload_budget_exhausted_scoped_to_active_paused_tab(self):
        from app.diag_store import append_diag

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _setup_accounts(root)
            now = time.time()
            pro_state = root / "accounts" / "pro" / "state"
            stale_url = "https://gemini.google.com/app/closed1111111111"
            recovered_url = "https://gemini.google.com/app/recov22222222222"
            paused_url = "https://gemini.google.com/app/pause33333333333"
            append_diag(pro_state, "reload_budget_exhausted", severity="warn", fields={"url": stale_url, "reason": "max_reloads_per_hour"}, now=now - 120)
            append_diag(pro_state, "reload_budget_exhausted", severity="warn", fields={"url": recovered_url, "reason": "max_reloads_per_hour"}, now=now - 100)
            append_diag(pro_state, "reload_budget_exhausted", severity="warn", fields={"url": paused_url, "reason": "max_reloads_per_hour"}, now=now - 80)

            # 1. Closed tab and recovered tab must NOT replay reload_budget_exhausted
            (pro_state / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "mode": "guard",
                    "ws_connected": True,
                    "tabs": [
                        {"role": "HUB", "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "url": recovered_url, "state": "IDLE"},
                    ],
                }),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            cf = _FakeClient({"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")})
            res_clear = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            by_kind_clear = {(a["account"], a["kind"]): a["count"] for a in res_clear["health_anomalies"]}
            self.assertNotIn(("pro", "reload_budget_exhausted"), by_kind_clear)

            # 2. Active tab still in RELOAD_BUDGET_PAUSED must still be reported
            (pro_state / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "auth_state": "OK",
                    "mode": "guard",
                    "ws_connected": True,
                    "tabs": [
                        {"role": "HUB", "url": "https://gemini.google.com/app"},
                        {"role": "LEASED", "url": paused_url, "state": "RELOAD_BUDGET_PAUSED"},
                    ],
                }),
                encoding="utf-8",
            )
            res_active = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            by_kind_active = {(a["account"], a["kind"]): a["count"] for a in res_active["health_anomalies"]}
            self.assertEqual(by_kind_active.get(("pro", "reload_budget_exhausted")), 1)


if __name__ == "__main__":
    unittest.main()
