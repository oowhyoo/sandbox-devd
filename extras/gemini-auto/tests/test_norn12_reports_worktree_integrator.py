import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.integrator import integrate_verified_mission, touches_guarded_harness_files
from task.mission import (
    _build_worker_prompt,
    check_worker_repo_readonly,
    cmd_mission,
    guard_worker_repo,
    read_missions,
)
from task.repo_guard import inspect_repo_state, prepare_mission_worktree, should_use_worktree
from task.reports import append_mission_report, mission_report_path
from task.store import TaskStore


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("line1 = 1\nline2 = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


class TestNorn12ReportsWorktreeIntegrator(unittest.TestCase):
    def test_out_of_tree_mission_reports_never_dirty_git(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            mission = {"id": "N12-R1", "title": "Report test", "repo": str(repo), "status": "PENDING"}
            prompt = _build_worker_prompt(mission, root)
            self.assertNotIn("gtask-bootstrap-report.md", prompt)
            self.assertIn(str(mission_report_path(root)), prompt)

            (root / "missions.json").write_text(
                json.dumps({"config": {"enabled": True}, "missions": [mission]}),
                encoding="utf-8",
            )
            res = cmd_mission(store, action="done", opts={"id": "N12-R1", "notes": "verified clean"})
            self.assertTrue(res["ok"])
            rpath = pathlib.Path(res["report_path"])
            self.assertEqual(rpath, mission_report_path(root))
            self.assertTrue(rpath.is_file())
            text = rpath.read_text(encoding="utf-8")
            self.assertIn("N12-R1", text)
            self.assertIn("verified clean", text)
            # Append a second entry to verify append-only ledger behavior
            append_mission_report(root, {"id": "N12-R2", "status": "DONE", "title": "Second"}, notes="second entry")
            text2 = rpath.read_text(encoding="utf-8")
            self.assertIn("N12-R1", text2)
            self.assertIn("N12-R2", text2)
            # Git repo remains completely clean
            self.assertFalse(inspect_repo_state(str(repo))["dirty"])

    def test_worktree_missions_exempt_from_primary_repo_dirty_while_direct_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            # Create unrelated staged + unstaged WIP in primary checkout
            (repo / "app.py").write_text("line1 = 999\nline2 = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
            (repo / "wip.txt").write_text("unsaved wip\n", encoding="utf-8")

            doc = {"config": {"enabled": True}, "missions": []}
            wt_mission = {"id": "N12-WT1", "repo": str(repo), "status": "PENDING"}
            state = inspect_repo_state(str(repo))
            self.assertTrue(state["dirty"])
            self.assertTrue(should_use_worktree(state, doc["config"], wt_mission))

            skip_ro, _ = check_worker_repo_readonly(doc, wt_mission)
            self.assertIsNone(skip_ro)
            skip_gw, wt_info, _ = guard_worker_repo(doc, wt_mission, root)
            self.assertIsNone(skip_gw)
            self.assertIsNotNone(wt_info)
            self.assertEqual(wt_info["branch"], "mission/n12-wt1")
            self.assertTrue(pathlib.Path(wt_info["worktree_path"]).is_dir())
            # Primary checkout WIP untouched
            self.assertEqual(inspect_repo_state(str(repo))["staged_count"], 1)

            # Direct primary-checkout missions (worktree=False / "false" / use_worktrees=False) are STILL blocked
            direct_bool = {"id": "N12-DIR1", "repo": str(repo), "worktree": False}
            skip_d1, _ = check_worker_repo_readonly(doc, direct_bool)
            self.assertIsNotNone(skip_d1)
            self.assertEqual(skip_d1["reason"], "repo_dirty")

            direct_str = {"id": "N12-DIR2", "repo": str(repo), "worktree": "false"}
            skip_d2, _ = check_worker_repo_readonly(doc, direct_str)
            self.assertIsNotNone(skip_d2)
            self.assertEqual(skip_d2["reason"], "repo_dirty")

    def test_integrator_clean_fast_forward_and_cherry_pick_auto_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            # 1. Clean fast-forward path
            wt1 = prepare_mission_worktree(str(repo), "N12-FF", root / "worktrees")
            wt1_dir = pathlib.Path(wt1["worktree_path"])
            (wt1_dir / "feature_ff.py").write_text("ff = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "feature_ff.py"], cwd=str(wt1_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: ff"], cwd=str(wt1_dir), check=True, capture_output=True)

            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [{
                        "id": "N12-FF",
                        "status": "VERIFY_PENDING",
                        "repo": str(repo),
                        "title": "FF mission",
                        "worktree_path": wt1["worktree_path"],
                        "worktree_branch": wt1["branch"],
                    }],
                }),
                encoding="utf-8",
            )
            res_ff = cmd_mission(store, action="done", opts={"id": "N12-FF", "verified": True, "notes": "L2 PASS"})
            self.assertEqual(res_ff["status"], "DONE")
            self.assertEqual(res_ff["integration"]["status"], "INTEGRATED")
            self.assertEqual(res_ff["integration"]["method"], "fast_forward")
            self.assertTrue((repo / "feature_ff.py").is_file())
            self.assertFalse(wt1_dir.exists())

            # 2. Clean cherry-pick path (primary advances on unrelated file)
            wt2 = prepare_mission_worktree(str(repo), "N12-CP", root / "worktrees")
            wt2_dir = pathlib.Path(wt2["worktree_path"])
            (wt2_dir / "feature_cp.py").write_text("cp = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "feature_cp.py"], cwd=str(wt2_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: cp"], cwd=str(wt2_dir), check=True, capture_output=True)

            (repo / "unrelated.txt").write_text("mainline progress\n", encoding="utf-8")
            subprocess.run(["git", "add", "unrelated.txt"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore: unrelated"], cwd=str(repo), check=True, capture_output=True)

            int_cp = integrate_verified_mission({
                "id": "N12-CP",
                "repo": str(repo),
                "worktree_path": wt2["worktree_path"],
                "worktree_branch": wt2["branch"],
            })
            self.assertEqual(int_cp["status"], "INTEGRATED")
            self.assertEqual(int_cp["method"], "cherry_pick")
            self.assertTrue((repo / "feature_cp.py").is_file())
            self.assertTrue((repo / "unrelated.txt").is_file())
            self.assertFalse(wt2_dir.exists())

    def test_integrator_marks_needs_merge_on_dirty_wip_conflict_or_harness_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            # Case A: Guarded harness file touched -> NEEDS_MERGE
            self.assertEqual(touches_guarded_harness_files(["ops/verify-harness.sh", "task/a.py"]), ["ops/verify-harness.sh"])
            wt_h = prepare_mission_worktree(str(repo), "N12-HARN", root / "worktrees")
            wt_h_dir = pathlib.Path(wt_h["worktree_path"])
            (wt_h_dir / "ops").mkdir(exist_ok=True)
            (wt_h_dir / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(wt_h_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore: harness"], cwd=str(wt_h_dir), check=True, capture_output=True)
            res_h = integrate_verified_mission({
                "id": "N12-HARN",
                "repo": str(repo),
                "worktree_path": wt_h["worktree_path"],
                "worktree_branch": wt_h["branch"],
            })
            self.assertEqual(res_h["status"], "NEEDS_MERGE")
            self.assertEqual(res_h["reason"], "guarded_harness_files_touched")
            self.assertEqual(res_h["branch"], "mission/n12-harn")
            self.assertIn("ops/verify-harness.sh", res_h["diff_summary"])

            # Case B: Primary checkout dirty WIP -> NEEDS_MERGE, then integrate after clean
            wt_w = prepare_mission_worktree(str(repo), "N12-WIP", root / "worktrees")
            wt_w_dir = pathlib.Path(wt_w["worktree_path"])
            (wt_w_dir / "new_mod.py").write_text("ok = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "new_mod.py"], cwd=str(wt_w_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: new_mod"], cwd=str(wt_w_dir), check=True, capture_output=True)

            (repo / "app.py").write_text("line1 = 42\nline2 = 2\n", encoding="utf-8")
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [{
                        "id": "N12-WIP",
                        "status": "VERIFY_PENDING",
                        "repo": str(repo),
                        "title": "WIP conflict test",
                        "worktree_path": wt_w["worktree_path"],
                        "worktree_branch": wt_w["branch"],
                    }],
                }),
                encoding="utf-8",
            )
            # When auto_commit_primary is explicitly disabled, dirty primary WIP returns NEEDS_MERGE
            res_opt_out = integrate_verified_mission(
                {
                    "id": "N12-WIP",
                    "repo": str(repo),
                    "worktree_path": wt_w["worktree_path"],
                    "worktree_branch": wt_w["branch"],
                },
                auto_commit_primary=False,
            )
            self.assertEqual(res_opt_out["status"], "NEEDS_MERGE")
            self.assertEqual(res_opt_out["reason"], "primary_checkout_dirty")
            self.assertEqual(res_opt_out["branch"], "mission/n12-wip")
            self.assertIn("new_mod.py", res_opt_out["diff_summary"])
            self.assertIn("line1 = 42", (repo / "app.py").read_text(encoding="utf-8"))

            # By default (NORN-30: auto_commit_primary=True), verified done auto-commits clean WIP and integrates -> DONE
            res_w = cmd_mission(store, action="done", opts={"id": "N12-WIP", "verified": True, "notes": "verified"})
            self.assertEqual(res_w["status"], "DONE")
            self.assertEqual(res_w["integration"]["status"], "INTEGRATED")
            self.assertEqual(res_w["integration"]["primary_commit"]["status"], "COMMITTED")
            self.assertIn("line1 = 42", (repo / "app.py").read_text(encoding="utf-8"))
            self.assertTrue((repo / "new_mod.py").is_file())

            # Case C: Cherry-pick content conflict -> abort cleanly & mark NEEDS_MERGE
            wt_c = prepare_mission_worktree(str(repo), "N12-CONF", root / "worktrees")
            wt_c_dir = pathlib.Path(wt_c["worktree_path"])
            (wt_c_dir / "app.py").write_text("line1 = 100\nline2 = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt_c_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: branch edit"], cwd=str(wt_c_dir), check=True, capture_output=True)

            (repo / "app.py").write_text("line1 = 200\nline2 = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: main edit"], cwd=str(repo), check=True, capture_output=True)

            res_c = integrate_verified_mission({
                "id": "N12-CONF",
                "repo": str(repo),
                "worktree_path": wt_c["worktree_path"],
                "worktree_branch": wt_c["branch"],
            })
            self.assertEqual(res_c["status"], "NEEDS_MERGE")
            self.assertEqual(res_c["reason"], "cherry_pick_conflict")
            self.assertEqual(res_c["branch"], "mission/n12-conf")
            self.assertIn("app.py", res_c["conflicts"])
            self.assertIn("app.py", res_c["diff_summary"])
            # Primary checkout left completely clean at mainline commit
            self.assertFalse(inspect_repo_state(str(repo))["dirty"])
            self.assertIn("line1 = 200", (repo / "app.py").read_text(encoding="utf-8"))



    def test_worker_prompt_commit_contract_and_dirty_worktree_done_gate(self):
        from task.mission import _build_worker_prompt
        from task.store import TaskError, write_json_atomic

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            wt = prepare_mission_worktree(str(repo), "N12-GATE", root / "worktrees")

            prompt_wt = _build_worker_prompt({"id": "N12-GATE", "title": "T", "repo": str(repo)}, root, worktree=wt, repo_state={"commit_deferred": False})
            self.assertIn("commit_contract", prompt_wt)
            self.assertIn(wt["branch"], prompt_wt)

            prompt_def = _build_worker_prompt({"id": "N12-GATE", "title": "T", "repo": str(repo)}, root, worktree=wt, repo_state={"commit_deferred": True})
            self.assertNotIn("commit_contract", prompt_def)
            self.assertIn("commit_deferred", prompt_def)

            # Dirty worktree blocks worker (unverified) mission done
            (pathlib.Path(wt["target_path"]) / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "N12-GATE", "priority": 10, "repo": str(repo), "status": "IN_PROGRESS",
                    "worktree_path": wt["target_path"], "worktree_branch": wt["branch"],
                }],
            })
            with self.assertRaises(TaskError) as ctx:
                cmd_mission(store, action="done", opts={"id": "N12-GATE", "notes": "forgot to commit"})
            self.assertEqual(ctx.exception.code, "ERR_WORKTREE_DIRTY")

            # After committing inside worktree, worker mission done routes to VERIFY_PENDING (not DONE)
            subprocess.run(["git", "add", "uncommitted.txt"], cwd=wt["target_path"], check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: commit before done"], cwd=wt["target_path"], check=True, capture_output=True)
            res = cmd_mission(store, action="done", opts={"id": "N12-GATE", "notes": "committed cleanly"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "VERIFY_PENDING")
            self.assertTrue(res.get("needs_verification"))
            self.assertEqual(res["archived_count"], 0)
            self.assertNotIn("rearmed", res)

    def test_unverified_worktree_done_routes_to_verify_pending_then_critic_auto_integrates(self):
        from account_ctx import add_account
        from task.store import write_json_atomic

        released_leases = []

        class _FakeClient:
            def __init__(self, _sock):
                pass

            def release_lease(self, lease_id):
                released_leases.append(lease_id)
                return 200, {"ok": True, "released": True}

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            add_account("pro", root=root)
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            store = TaskStore(root=root)

            # Seed an active worker task lease for N16-LIFE
            t_rec = store.create_task({
                "account": "pro",
                "model": "helium",
                "title": "Mission N16-LIFE",
                "role": "worker",
                "lease_id": "lease-n16-1",
                "status": "RUNNING",
            })

            wt = prepare_mission_worktree(str(repo), "N16-LIFE", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "norn16_feature.py").write_text("value = 16\n", encoding="utf-8")
            subprocess.run(["git", "add", "norn16_feature.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: norn16"], cwd=str(wt_dir), check=True, capture_output=True)

            # Also seed a read_only mission with worktree_branch and a non-worktree mission
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "N16-LIFE",
                        "priority": 10,
                        "status": "IN_PROGRESS",
                        "repo": str(repo),
                        "title": "Worktree lifecycle",
                        "worktree_path": wt["worktree_path"],
                        "worktree_branch": wt["branch"],
                        "last_task_id": t_rec["task_id"],
                    },
                    {
                        "id": "N16-RO",
                        "priority": 20,
                        "status": "IN_PROGRESS",
                        "repo": str(repo),
                        "title": "Read-only worktree",
                        "read_only": True,
                        "worktree_branch": "mission/n16-ro",
                    },
                    {
                        "id": "N16-NOWT",
                        "priority": 30,
                        "status": "IN_PROGRESS",
                        "repo": str(repo),
                        "title": "Non-worktree mission",
                    },
                ],
                "done_ids": [],
            })

            # Step 1: Unverified worker done on worktree mission -> VERIFY_PENDING (not archived, lease released)
            res_w = cmd_mission(
                store,
                action="done",
                opts={"id": "N16-LIFE", "notes": "worker tests pass"},
                client_factory=_FakeClient,
            )
            self.assertTrue(res_w["ok"])
            self.assertEqual(res_w["status"], "VERIFY_PENDING")
            self.assertFalse(res_w["verified"])
            self.assertTrue(res_w.get("needs_verification"))
            self.assertEqual(res_w["archived_count"], 0)
            self.assertEqual(res_w["done_ids_count"], 0)
            self.assertTrue(res_w["lease_released"])
            self.assertEqual(res_w["released_task_id"], t_rec["task_id"])
            self.assertNotIn("rearmed", res_w)
            self.assertNotIn("integration", res_w)
            self.assertEqual(store.get_task(t_rec["task_id"])["status"], "RELEASED")
            self.assertEqual(released_leases, ["lease-n16-1"])
            # Feature NOT merged to primary yet, worktree still exists for Critic inspection
            self.assertFalse((repo / "norn16_feature.py").exists())
            self.assertTrue(wt_dir.is_dir())

            saved_mid = read_missions(root / "missions.json")
            card = next(m for m in saved_mid["missions"] if m["id"] == "N16-LIFE")
            self.assertEqual(card["status"], "VERIFY_PENDING")
            self.assertTrue(card["needs_verification"])
            self.assertEqual(card["notes"], "worker tests pass")
            self.assertNotIn("N16-LIFE", saved_mid.get("done_ids") or [])

            # Step 2: L2 Critic calls --verified done -> invokes integrator, merges to main, archives to done_ids
            res_c = cmd_mission(
                store,
                action="done",
                opts={"id": "N16-LIFE", "verified": True, "notes": "L2 Critic PASS"},
                client_factory=_FakeClient,
            )
            self.assertTrue(res_c["ok"])
            self.assertEqual(res_c["status"], "DONE")
            self.assertTrue(res_c["verified"])
            self.assertFalse(res_c.get("needs_verification", False))
            self.assertEqual(res_c["archived_count"], 1)
            self.assertEqual(res_c["integration"]["status"], "INTEGRATED")
            self.assertEqual(res_c["integration"]["method"], "fast_forward")
            self.assertTrue((repo / "norn16_feature.py").is_file())
            self.assertFalse(wt_dir.exists())

            saved_after = read_missions(root / "missions.json")
            self.assertIn("N16-LIFE", saved_after.get("done_ids") or [])
            self.assertFalse(any(m["id"] == "N16-LIFE" for m in saved_after["missions"]))

            # Step 3: Read-only mission archives directly; non-read-only non-worktree mission routes through VERIFY_PENDING (NORN-19)
            res_ro = cmd_mission(store, action="done", opts={"id": "N16-RO", "notes": "audit done"})
            self.assertEqual(res_ro["status"], "DONE")
            self.assertEqual(res_ro["archived_count"], 1)

            res_nowt = cmd_mission(store, action="done", opts={"id": "N16-NOWT", "notes": "worker done"})
            self.assertEqual(res_nowt["status"], "VERIFY_PENDING")
            self.assertTrue(res_nowt.get("needs_verification"))
            self.assertEqual(res_nowt["archived_count"], 0)
            res_nowt_v = cmd_mission(store, action="done", opts={"id": "N16-NOWT", "verified": True, "notes": "critic pass"})
            self.assertEqual(res_nowt_v["status"], "DONE")
            self.assertEqual(res_nowt_v["archived_count"], 1)


if __name__ == "__main__":
    unittest.main()
