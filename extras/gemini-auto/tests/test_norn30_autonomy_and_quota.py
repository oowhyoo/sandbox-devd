import datetime
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from account_ctx import add_account
from swarm.git_ops import run_git
from task.integrator import integrate_verified_mission
from task.mission import cmd_mission, read_missions
from task.patrol import cmd_patrol
from task.quota import is_5h_usage_reset, minutes_until_5h_reset
from task.repo_guard import prepare_mission_worktree
from task.router import build_account_budget, is_usage_fresh
from task.store import TaskStore, write_json_atomic


def _load_gtask_module():
    gtask_path = pathlib.Path(__file__).resolve().parent.parent / "gtask"
    loader = importlib.machinery.SourceFileLoader("gtask_cli_norn30", str(gtask_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    (repo / "ops").mkdir(exist_ok=True)
    (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


class _FakeClient:
    def __init__(self, state: dict):
        self._state = state

    def health(self):
        if not self._state.get("running"):
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE"}}
        return 200, {
            "ok": True,
            "auth_state": self._state.get("auth_state", "OK"),
            "active_leases": self._state.get("active_leases", 0),
            "ext_version": "4.0.28",
            "warm_pool": {"ready": True, "hits": 1, "misses": 0},
        }

    def list_leases(self):
        if not self._state.get("running"):
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE"}}
        return 200, {"ok": True, "leases": []}


class Norn30QuotaAndDormantWakeTest(unittest.TestCase):
    def test_minutes_until_5h_reset_anchors_to_fetched_at_and_never_rolls_24h(self):
        # Fetched at 10:00 AM, resets at 1:30 PM (+210 min). Checked at 2:00 PM (-30 min, NOT +1410 min!).
        fetched_dt = datetime.datetime(2026, 12, 27, 10, 0, 0)
        now_after_dt = datetime.datetime(2026, 12, 27, 14, 0, 0)
        usage = {
            "current_pct": 100.0,
            "current_reset": "Resets at 1:30 PM",
            "fetched_at": fetched_dt.timestamp(),
        }
        mins = minutes_until_5h_reset(usage, now_ts=now_after_dt.timestamp())
        self.assertIsNotNone(mins)
        self.assertAlmostEqual(mins, -30.0, places=1)
        self.assertTrue(is_5h_usage_reset(usage, now_ts=now_after_dt.timestamp()))

        # Legitimate midnight rollover: fetched at 10:00 PM, resets at 1:30 AM next day (+210 min).
        late_fetched = datetime.datetime(2026, 12, 27, 22, 0, 0)
        before_reset = datetime.datetime(2026, 12, 28, 0, 30, 0)
        after_reset = datetime.datetime(2026, 12, 28, 2, 0, 0)
        late_usage = {
            "current_pct": 92.0,
            "current_reset": "Resets at 1:30 AM",
            "fetched_at": late_fetched.timestamp(),
        }
        self.assertAlmostEqual(minutes_until_5h_reset(late_usage, now_ts=before_reset.timestamp()), 60.0, places=1)
        self.assertFalse(is_5h_usage_reset(late_usage, now_ts=before_reset.timestamp()))
        self.assertAlmostEqual(minutes_until_5h_reset(late_usage, now_ts=after_reset.timestamp()), -30.0, places=1)
        self.assertTrue(is_5h_usage_reset(late_usage, now_ts=after_reset.timestamp()))

        # Stale DOM scraped 30m after reset must not roll +24h past fetched_at + 5h
        stale_fetched = datetime.datetime(2026, 12, 27, 14, 0, 0)
        stale_usage = {
            "current_pct": 100.0,
            "current_reset": "Resets at 1:30 PM",
            "fetched_at": stale_fetched.timestamp(),
        }
        stale_mins = minutes_until_5h_reset(stale_usage, now_ts=stale_fetched.timestamp())
        self.assertLessEqual(stale_mins, 0.0)

    def test_expired_5h_usage_treated_as_reset_zero_pct_in_budget(self):
        fetched_dt = datetime.datetime(2026, 12, 27, 13, 20, 0)
        now_dt = datetime.datetime(2026, 12, 27, 13, 35, 0)
        usage = {
            "current_pct": 100.0,
            "weekly_pct": 40.0,
            "current_reset": "Resets at 1:30 PM",
            "fetched_at": fetched_dt.timestamp(),
        }
        self.assertFalse(is_usage_fresh(usage, now_ts=now_dt.timestamp()))
        budget = build_account_budget(
            {"name": "pro01", "running": True, "auth_state": "OK", "usage": usage, "active_leases": 0, "free_slots": 5},
            now_ts=now_dt.timestamp(),
        )
        self.assertEqual(budget.current_pct, 0.0)
        self.assertLessEqual(budget.mins_to_5h_reset, 0.0)

    def test_patrol_auto_wakes_dormant_ok_sandboxes_on_reset_or_demand_unless_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store = TaskStore(root=root)
            now_dt = datetime.datetime(2026, 12, 27, 14, 0, 0)
            fetched_dt = datetime.datetime(2026, 12, 27, 10, 0, 0)
            specs = {
                "pro_reset": {
                    "running": False,
                    "auth_state": "OK",
                    "usage": {"current_pct": 100.0, "current_reset": "Resets at 1:30 PM", "fetched_at": fetched_dt.timestamp()},
                },
                "pro_disabled": {
                    "running": False,
                    "auth_state": "OK",
                    "disabled": True,
                    "usage": {"current_pct": 100.0, "current_reset": "Resets at 1:30 PM", "fetched_at": fetched_dt.timestamp()},
                },
                "pro_auth_bad": {
                    "running": False,
                    "auth_state": "AUTH_REQUIRED",
                },
                "pro_demand": {
                    "running": False,
                    "auth_state": "OK",
                    "usage": {"current_pct": 20.0, "current_reset": "Resets at 4:30 PM", "fetched_at": now_dt.timestamp() - 60},
                },
            }
            by_sock = {}
            for name, cfg in specs.items():
                ctx = add_account(name, root=root)
                if cfg.get("disabled"):
                    meta = json.loads(ctx.meta_file.read_text(encoding="utf-8"))
                    meta["disabled"] = True
                    ctx.meta_file.write_text(json.dumps(meta), encoding="utf-8")
                st = {"running": cfg["running"], "auth_state": cfg["auth_state"], "leases": {}}
                if "usage" in cfg:
                    st["usage"] = cfg["usage"]
                write_json_atomic(ctx.status_file, st)
                by_sock[str(ctx.sock_path)] = cfg

            # Case 1: no runnable demand -> only pro_reset wakes (5h quota reset); pro_disabled, pro_auth_bad, pro_demand do not
            woken_cmds = []

            def fake_start_runner(acct_name: str):
                woken_cmds.append(acct_name)
                return True, f"started {acct_name}"

            pat1 = cmd_patrol(
                store,
                opts={"dormant_wake_opts": {"auto_wake": True, "now_ts": now_dt.timestamp(), "start_fn": fake_start_runner}},
                client_factory=lambda sock: _FakeClient(by_sock[str(sock)]),
            )
            self.assertEqual(woken_cmds, ["pro_reset"])
            self.assertEqual([w["account"] for w in pat1["dormant_woken"]], ["pro_reset"])
            self.assertEqual(pat1["dormant_woken"][0]["reason"], "quota_5h_reset")

            # Case 2: runnable demand exists -> both pro_reset and pro_demand wake; pro_disabled & pro_auth_bad still skipped
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{"id": "M1", "status": "PENDING", "title": "Need worker"}],
            })
            woken_cmds.clear()
            pat2 = cmd_patrol(
                store,
                opts={"dormant_wake_opts": {"auto_wake": True, "now_ts": now_dt.timestamp(), "start_fn": fake_start_runner}},
                client_factory=lambda sock: _FakeClient(by_sock[str(sock)]),
            )
            self.assertEqual(sorted(woken_cmds), ["pro_demand", "pro_reset"])


class Norn30AllowGuardedAndAutonomousRepairTest(unittest.TestCase):
    def test_gtask_mission_add_allow_guarded_cli_and_integrator_env(self):
        gtask_mod = _load_gtask_module()
        parser = gtask_mod.build_parser()
        args = parser.parse_args([
            "mission", "add", "--id", "M-GUARD", "--title", "Authorized harness edit",
            "--repo", "/tmp/demo", "--allow-guarded",
        ])
        self.assertTrue(args.allow_guarded)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            added = cmd_mission(store, action="add", opts={
                "id": "M-GUARD", "title": "Authorized harness edit", "repo": str(repo), "allow_guarded": True,
            })
            self.assertTrue(added["mission"].get("allow_guarded"))

            # Fast-forward path with allow_guarded=True sets ALLOW_HARNESS_CONFIG_EDIT=1
            wt_ff = prepare_mission_worktree(str(repo), "M-GUARD-FF", root / "worktrees")
            wt_ff_dir = pathlib.Path(wt_ff["worktree_path"])
            (wt_ff_dir / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# ff-updated\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(wt_ff_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore: ff harness"], cwd=str(wt_ff_dir), check=True, capture_output=True)

            seen_envs = []
            real_run_git = run_git

            def spy_run_git(cwd, git_args, env=None, check=True):
                if git_args and git_args[0] in ("cherry-pick", "merge"):
                    seen_envs.append(dict(env or {}))
                return real_run_git(cwd, git_args, env=env, check=check)

            with patch("task.integrator.run_git", side_effect=spy_run_git):
                ff_res = integrate_verified_mission({
                    "id": "M-GUARD-FF", "repo": str(repo), "allow_guarded": True,
                    "worktree_path": wt_ff["worktree_path"], "worktree_branch": wt_ff["branch"],
                })
            self.assertEqual(ff_res["status"], "INTEGRATED")
            self.assertEqual(ff_res["method"], "fast_forward")
            self.assertTrue(any(e.get("ALLOW_HARNESS_CONFIG_EDIT") == "1" for e in seen_envs))

            # Cherry-pick path: blocked without allow_guarded, succeeds with allow_guarded=True
            wt = prepare_mission_worktree(str(repo), "M-GUARD", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# updated\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore: update harness"], cwd=str(wt_dir), check=True, capture_output=True)

            (repo / "other.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "other.py"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: other"], cwd=str(repo), check=True, capture_output=True)

            blocked = integrate_verified_mission({
                "id": "M-NO-GUARD", "repo": str(repo),
                "worktree_path": wt["worktree_path"], "worktree_branch": wt["branch"],
            })
            self.assertEqual(blocked["status"], "NEEDS_MERGE")
            self.assertEqual(blocked["reason"], "guarded_harness_files_touched")

            seen_envs.clear()
            with patch("task.integrator.run_git", side_effect=spy_run_git):
                integrated = integrate_verified_mission({
                    "id": "M-GUARD", "repo": str(repo), "allow_guarded": True,
                    "worktree_path": wt["worktree_path"], "worktree_branch": wt["branch"],
                })
            self.assertEqual(integrated["status"], "INTEGRATED")
            self.assertEqual(integrated["method"], "cherry_pick")
            self.assertTrue(any(e.get("ALLOW_HARNESS_CONFIG_EDIT") == "1" for e in seen_envs))
            self.assertIn("# updated", (repo / "ops" / "verify-harness.sh").read_text(encoding="utf-8"))

    def test_auto_commit_primary_default_true_and_requeue_on_conflict_and_harness_fail(self):
        import subprocess
        from task.blocker_routing import collect_needs_human_action
        from task.mission import cmd_mission, read_missions
        from task.repo_guard import prepare_mission_worktree
        from task.worker_prompt import _build_worker_prompt

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            # 1. Dirty primary checkout is auto-committed by default on verified mission done
            wt1 = prepare_mission_worktree(str(repo), "N30-DIRTY", root / "worktrees")
            wt1_dir = pathlib.Path(wt1["worktree_path"])
            (wt1_dir / "feat.py").write_text("OK = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "feat.py"], cwd=str(wt1_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: add feat"], cwd=str(wt1_dir), check=True, capture_output=True)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "N30-DIRTY",
                    "status": "VERIFY_PENDING",
                    "repo": str(repo),
                    "title": "Auto commit dirty primary",
                    "worktree_path": wt1["worktree_path"],
                    "worktree_branch": wt1["branch"],
                }],
            })
            res1 = cmd_mission(store, action="done", opts={"id": "N30-DIRTY", "verified": True, "notes": "ok"})
            self.assertEqual(res1["status"], "DONE")
            self.assertEqual(res1["integration"]["status"], "INTEGRATED")
            self.assertEqual(res1["integration"]["primary_commit"]["status"], "COMMITTED")

            # 2. Cherry-pick conflict transitions back to PENDING with rebase instructions until budget exhausted
            wt2 = prepare_mission_worktree(str(repo), "N30-CONF", root / "worktrees")
            wt2_dir = pathlib.Path(wt2["worktree_path"])
            (wt2_dir / "app.py").write_text("VALUE = 100\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt2_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: branch edit"], cwd=str(wt2_dir), check=True, capture_output=True)
            (repo / "app.py").write_text("VALUE = 200\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: main edit"], cwd=str(repo), check=True, capture_output=True)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "N30-CONF",
                    "status": "VERIFY_PENDING",
                    "repo": str(repo),
                    "title": "Conflict auto-repair",
                    "worktree_path": wt2["worktree_path"],
                    "worktree_branch": wt2["branch"],
                }],
            })
            r_c1 = cmd_mission(store, action="done", opts={"id": "N30-CONF", "verified": True, "notes": "try 1"})
            self.assertEqual(r_c1["status"], "PENDING")
            self.assertTrue(r_c1["integration"].get("requeued"))
            saved_c1 = read_missions(root / "missions.json")["missions"][0]
            prompt_c1 = _build_worker_prompt(saved_c1, root)
            self.assertIn("rebase", prompt_c1.lower())
            self.assertIn("app.py", prompt_c1)
            self.assertEqual(collect_needs_human_action({"missions": [saved_c1]}), [])

            # Retry #2 still requeues; Retry #3 exhausts repair budget -> NEEDS_MERGE & needs_human_action
            r_c2 = cmd_mission(store, action="done", opts={"id": "N30-CONF", "verified": True, "notes": "try 2"})
            self.assertEqual(r_c2["status"], "PENDING")
            r_c3 = cmd_mission(store, action="done", opts={"id": "N30-CONF", "verified": True, "notes": "try 3"})
            self.assertEqual(r_c3["status"], "NEEDS_MERGE")
            saved_c3 = read_missions(root / "missions.json")["missions"][0]
            nha_c3 = collect_needs_human_action({"missions": [saved_c3]})
            self.assertEqual(len(nha_c3), 1)
            self.assertEqual(nha_c3[0]["blocker_type"], "NEEDS_MERGE")

            # 3. Harness gate failure on dirty primary checkout routes directly to NEEDS_MERGE (NORN-65)
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\necho gate-boom >&2\nexit 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "test: failing harness"], cwd=str(repo), check=True, capture_output=True)
            wt3 = prepare_mission_worktree(str(repo), "N30-HARN", root / "worktrees")
            wt3_dir = pathlib.Path(wt3["worktree_path"])
            (wt3_dir / "feat3.py").write_text("Z = 3\n", encoding="utf-8")
            subprocess.run(["git", "add", "feat3.py"], cwd=str(wt3_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: feat3"], cwd=str(wt3_dir), check=True, capture_output=True)
            (repo / "app.py").write_text("VALUE = 300\n", encoding="utf-8")
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "N30-HARN",
                    "status": "VERIFY_PENDING",
                    "repo": str(repo),
                    "title": "Harness repair",
                    "worktree_path": wt3["worktree_path"],
                    "worktree_branch": wt3["branch"],
                }],
            })
            r_h1 = cmd_mission(store, action="done", opts={"id": "N30-HARN", "verified": True, "notes": "try 1"})
            self.assertEqual(r_h1["status"], "NEEDS_MERGE")
            self.assertFalse(r_h1["integration"].get("requeued"))
            self.assertEqual(r_h1["integration"].get("reason"), "primary_commit_harness_gate_failed")
            gates = (r_h1["integration"].get("primary_commit") or {}).get("gates") or []
            self.assertIn("gate-boom", (gates[-1].get("output_tail") if gates else ""))

    def test_needs_human_action_strict_boundaries(self):
        from task.blocker_routing import classify_human_authority_blocker, collect_needs_human_action

        # Technical blockers must NOT classify as human-authority
        for tech in ("repo_dirty", "repo_dirty_working_tree", "primary_checkout_dirty", "cherry_pick_conflict", "harness_gate_failed", "primary_commit_harness_gate_failed"):
            self.assertEqual(classify_human_authority_blocker(tech), "", f"{tech} should not be human-authority")
        self.assertEqual(classify_human_authority_blocker("cherry_pick_conflict", status="NEEDS_MERGE"), "")
        self.assertEqual(classify_human_authority_blocker("harness_gate_failed", status="NEEDS_MERGE"), "")

        # Unprefixed and primary_commit_-prefixed human-authority reasons MUST classify without status="NEEDS_MERGE"
        for human_reason in (
            "guarded_harness_files_touched",
            "primary_commit_guarded_harness_files_modified",
            "secret_or_env_file_detected",
            "plaintext_secret_detected",
            "primary_commit_secret_or_env_file_detected",
            "primary_commit_plaintext_secret_detected",
            "repair_budget_exhausted",
        ):
            self.assertEqual(
                classify_human_authority_blocker(human_reason),
                "NEEDS_MERGE",
                f"{human_reason} should classify as NEEDS_MERGE without status",
            )

        # True human-only boundaries MUST surface in needs_human_action
        actions = collect_needs_human_action({
            "sandboxes": [
                {"name": "pro", "running": True, "auth_state": "CAPTCHA_HALT", "vnc_port": 6080},
                {"name": "pro01", "running": True, "auth_state": "AUTH_REQUIRED", "vnc_port": 6081},
            ],
            "health_anomalies": [
                {"kind": "repo_dirty_working_tree", "repo": "/tmp/r1"},
            ],
            "repo_blocked": [
                {"reason": "repo_dirty", "repo": "/tmp/r1", "mission_id": "M1"},
            ],
            "missions": [
                {"id": "M-GUARD", "status": "NEEDS_MERGE", "integration": {"reason": "guarded_harness_files_touched"}},
                {"id": "M-SECRET", "status": "NEEDS_MERGE", "integration": {"reason": "primary_commit_secret_or_env_file_detected"}},
                {"id": "M-EXHAUST", "status": "NEEDS_MERGE", "merge_conflict_retries": 2, "integration": {"reason": "cherry_pick_conflict", "repair_budget_exhausted": True}},
                {"id": "M-TECH", "status": "NEEDS_MERGE", "merge_conflict_retries": 0, "integration": {"reason": "cherry_pick_conflict"}},
            ],
        })
        got = {(a["blocker_type"], a["target"]) for a in actions}
        self.assertNotIn(("CAPTCHA_HALT", "pro"), got)
        self.assertIn(("AUTH_REQUIRED", "pro01"), got)
        self.assertIn(("NEEDS_MERGE", "M-GUARD"), got)
        self.assertIn(("NEEDS_MERGE", "M-SECRET"), got)
        self.assertIn(("NEEDS_MERGE", "M-EXHAUST"), got)
        self.assertNotIn(("NEEDS_MERGE", "M-TECH"), got)
        self.assertFalse(any(a["blocker_type"] == "repo_dirty" for a in actions))


if __name__ == "__main__":
    unittest.main()
