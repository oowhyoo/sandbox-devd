import json
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.merge_queue import drain_merge_queue
from task.mission import cmd_mission, read_missions
from task.repo_guard import prepare_mission_worktree
from task.store import TaskStore, write_json_atomic


def _init_repo(repo: pathlib.Path, with_harness: bool = True, harness_rc: int = 0) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    if with_harness:
        (repo / "ops").mkdir(exist_ok=True)
        hp = repo / "ops" / "verify-harness.sh"
        hp.write_text(f"#!/usr/bin/env bash\nexit {harness_rc}\n", encoding="utf-8")
        hp.chmod(hp.stat().st_mode | stat.S_IXUSR)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: init"], cwd=str(repo), check=True, capture_output=True)


def _commit_file(wt_dir: pathlib.Path, rel: str, content: str, msg: str) -> None:
    p = wt_dir / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=str(wt_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(wt_dir), check=True, capture_output=True)


class TestMergeQueuePhase2Slice1Cutover(unittest.TestCase):
    def test_verified_queued_merge_emits_ready_to_merge_while_legacy_needs_merge_drains(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo, with_harness=True, harness_rc=1)
            store = TaskStore(root=root)

            # 1. Verified mission whose inline integration fails on dirty primary harness gate -> READY_TO_MERGE
            wt_new = prepare_mission_worktree(str(repo), "MQ2-NEW", root / "worktrees")
            _commit_file(pathlib.Path(wt_new["worktree_path"]), "new_feat.py", "NEW = 1\n", "feat: new")
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "MQ2-NEW",
                    "priority": 10,
                    "status": "VERIFY_PENDING",
                    "repo": str(repo),
                    "title": "New queued merge",
                    "worktree_path": wt_new["worktree_path"],
                    "worktree_branch": wt_new["branch"],
                }],
            })
            res = cmd_mission(store, action="done", opts={"id": "MQ2-NEW", "verified": True, "notes": "verified"})
            self.assertEqual(res["status"], "READY_TO_MERGE")
            saved = read_missions(root / "missions.json")["missions"][0]
            self.assertEqual(saved["status"], "READY_TO_MERGE")
            mq = saved.get("merge_queue") or {}
            self.assertEqual(mq.get("target_branch"), "main")
            self.assertEqual(mq.get("source_branch"), wt_new["branch"])
            self.assertEqual(mq.get("last_tier0_reason"), "primary_commit_harness_gate_failed")
            self.assertEqual(mq.get("attempts"), 0)

            # 2. Fix primary checkout + add a legacy NEEDS_MERGE mission; drain_merge_queue drains BOTH
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "fix: green primary"], cwd=str(repo), check=True, capture_output=True)

            wt_leg = prepare_mission_worktree(str(repo), "MQ2-LEGACY", root / "worktrees")
            _commit_file(pathlib.Path(wt_leg["worktree_path"]), "legacy_feat.py", "LEG = 1\n", "feat: legacy")
            doc = read_missions(root / "missions.json")
            doc["missions"].append({
                "id": "MQ2-LEGACY",
                "priority": 20,
                "status": "NEEDS_MERGE",
                "repo": str(repo),
                "title": "Legacy needs merge",
                "worktree_path": wt_leg["worktree_path"],
                "worktree_branch": wt_leg["branch"],
            })
            write_json_atomic(root / "missions.json", doc)

            summary = drain_merge_queue(store)
            self.assertEqual(summary["integrated_ids"], ["MQ2-NEW", "MQ2-LEGACY"])
            self.assertTrue((repo / "new_feat.py").is_file())
            self.assertTrue((repo / "legacy_feat.py").is_file())


class TestMergeQueuePhase2Slice2Alignment(unittest.TestCase):
    def test_blocker_routing_treats_ready_to_merge_as_active_and_parked_as_human(self):
        from task.blocker_routing import classify_human_authority_blocker, collect_needs_human_action

        self.assertEqual(classify_human_authority_blocker("", status="READY_TO_MERGE"), "")
        self.assertEqual(classify_human_authority_blocker("unknown_git_error", status="READY_TO_MERGE"), "")
        self.assertEqual(classify_human_authority_blocker("merge_queue_exhausted:cherry_pick_conflict", status="PARKED_NEEDS_DECISION"), "PARKED_NEEDS_DECISION")

        actions = collect_needs_human_action({
            "missions": [
                {
                    "id": "M-RTM",
                    "status": "READY_TO_MERGE",
                    "repo": "/tmp/r1",
                    "merge_queue": {"attempts": 0, "max_attempts": 2, "phase": "TIER0", "last_tier0_reason": "ephemeral_worktree_failed"},
                },
                {
                    "id": "M-LEG-ACTIVE",
                    "status": "NEEDS_MERGE",
                    "repo": "/tmp/r1",
                    "integration": {"reason": "ephemeral_worktree_failed"},
                    "merge_queue": {"attempts": 1, "max_attempts": 2, "phase": "TIER1_AGENT_ACTIVE"},
                },
                {
                    "id": "M-PARKED-MQ",
                    "status": "PARKED_NEEDS_DECISION",
                    "repo": "/tmp/r1",
                    "blocker_reason": "merge_queue_exhausted:cherry_pick_conflict",
                },
            ],
        })
        got = {(a["blocker_type"], a["target"]) for a in actions}
        self.assertNotIn(("NEEDS_MERGE", "M-RTM"), got)
        self.assertNotIn(("NEEDS_MERGE", "M-LEG-ACTIVE"), got)
        self.assertIn(("PARKED_NEEDS_DECISION", "M-PARKED-MQ"), got)

    def test_dag_kernel_and_invariants_treat_ready_to_merge_as_active_non_deadlock(self):
        from task.dag_kernel import AccountBudget, MissionNode, WakeTrigger, evaluate_commander_wake_gate, plan_dispatch
        from task.invariants import classify_pipeline_progress

        nodes = [
            MissionNode(id="M1", status="READY_TO_MERGE", repo="/tmp/r1"),
            MissionNode(id="M2", status="PENDING", repo="/tmp/r1", depends_on=("M1",)),
        ]
        progress = classify_pipeline_progress(nodes)
        self.assertEqual(progress["active_merges"], ["M1"])
        self.assertEqual(progress["active_progress_count"], 1)
        self.assertEqual(progress["human_blocked"], [])

        accts = [AccountBudget(name="pro", running=True, auth_state="OK", max_leases=3)]
        plan = plan_dispatch(nodes, accts)
        self.assertFalse(any(w.trigger == WakeTrigger.DEADLOCK_EXCEPTION for w in plan.wake_events))
        self.assertTrue(any(s.mission_id == "M2" and s.reason == "waiting_dependency" for s in plan.skipped))
        self.assertEqual(evaluate_commander_wake_gate(nodes), ())
        self.assertEqual(evaluate_commander_wake_gate([nodes[0]]), ())

    def test_board_renders_ready_to_merge_as_active_pipeline_stage(self):
        from task.board import _group_projects, format_board_text

        missions = [{
            "id": "MQ-BOARD-1",
            "title": "Merge queue active mission",
            "status": "READY_TO_MERGE",
            "repo": "/tmp/demo-repo",
            "model": "neon",
            "merge_queue": {"phase": "TIER1_AGENT_ACTIVE", "attempts": 1, "max_attempts": 2},
        }]
        projects = _group_projects(missions, [], set(), {})
        self.assertIn("demo-repo", projects)
        active = projects["demo-repo"]["active"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["status"], "READY_TO_MERGE")
        self.assertIn("tier1_agent_active", active[0]["phase"].lower())
        rendered = format_board_text({"accounts": [], "stopped_accounts": [], "projects": projects})
        self.assertIn("READY_TO_MERGE", rendered)


class TestMergeQueuePhase2Slice3EpicWorktreeRelease(unittest.TestCase):
    def test_materialize_epic_plan_cleans_clean_initializer_worktree_and_preserves_dirty(self):
        from task.epic import create_epic, materialize_epic_plan

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo)
            store = TaskStore(root=root)

            # 1. Clean initializer worktree holding epic/<slug> is auto-cleaned on PLANNING -> RUNNING
            create_epic(store, {"id": "E-WT-CLEAN", "title": "Clean Init WT", "repo": str(repo)})
            init_wt = pathlib.Path(td) / "wt_init_clean"
            subprocess.run(["git", "worktree", "add", "-b", "epic/e-wt-clean", str(init_wt)], cwd=str(repo), check=True, capture_output=True)
            self.assertTrue(init_wt.is_dir())

            plan = {
                "notes": "plan ready",
                "missions": [{
                    "id": "E-WT-CLEAN-01",
                    "title": "Slice 1",
                    "objective": "Do slice 1",
                    "done_criteria": "Tests pass",
                }],
            }
            res = materialize_epic_plan(store, "E-WT-CLEAN", plan)
            self.assertTrue(res.get("initializer_worktree_cleaned"))
            self.assertFalse(init_wt.exists())

            # 2. Dirty initializer worktree is preserved untouched (never discards uncommitted WIP)
            create_epic(store, {"id": "E-WT-DIRTY", "title": "Dirty Init WT", "repo": str(repo)})
            dirty_wt = pathlib.Path(td) / "wt_init_dirty"
            subprocess.run(["git", "worktree", "add", "-b", "epic/e-wt-dirty", str(dirty_wt)], cwd=str(repo), check=True, capture_output=True)
            (dirty_wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")

            plan2 = {
                "notes": "plan 2 ready",
                "missions": [{
                    "id": "E-WT-DIRTY-01",
                    "title": "Slice 1",
                    "objective": "Do slice 1",
                    "done_criteria": "Tests pass",
                }],
            }
            res2 = materialize_epic_plan(store, "E-WT-DIRTY", plan2)
            self.assertFalse(res2.get("initializer_worktree_cleaned"))
            self.assertTrue(dirty_wt.is_dir())
            self.assertTrue((dirty_wt / "wip.txt").is_file())


class TestMergeQueuePhase2Slice4PrimaryCommitCleanup(unittest.TestCase):
    def test_primary_commit_is_pure_tier0_without_ad_hoc_commit_worker_dispatch(self):
        from unittest.mock import patch
        import task.primary_commit as pc

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo, with_harness=True, harness_rc=1)
            store = TaskStore(root=root)

            (repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
            with patch("task.service.cmd_new") as m_new:
                res_big = pc.commit_primary_checkout(str(repo), opts={"max_files": 0, "max_lines": 1, "store": store})
                res_gate = pc.commit_primary_checkout(str(repo), opts={"store": store})
            m_new.assert_not_called()
            self.assertEqual(res_big["status"], "HALTED")
            self.assertEqual(res_big["reason"], "diff_too_large_for_auto_commit")
            self.assertEqual(res_gate["status"], "HALTED")
            self.assertEqual(res_gate["reason"], "harness_gate_failed")

        for removed in ("_maybe_dispatch_split_worker", "_maybe_dispatch_gate_repair_worker", "_collect_blocked_needs_merge_by_repo"):
            self.assertFalse(hasattr(pc, removed), f"Superseded helper {removed} should be removed")
        self.assertLess(pathlib.Path(pc.__file__).stat().st_size, 28000)


if __name__ == "__main__":
    unittest.main()
