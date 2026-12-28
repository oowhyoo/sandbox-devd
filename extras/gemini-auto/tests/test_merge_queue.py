import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task.mission import DEFAULT_MISSIONS_FILE, read_missions  # noqa: E402
from task.store import TaskStore  # noqa: E402


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo_dir: pathlib.Path) -> pathlib.Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Norn Test")
    _git(repo_dir, "config", "user.email", "norn@example.com")
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "chore: init")
    return repo_dir


def _add_branch_commit(repo_dir: pathlib.Path, branch: str, filename: str, content: str) -> str:
    _git(repo_dir, "checkout", "-b", branch, "main")
    (repo_dir / filename).write_text(content, encoding="utf-8")
    _git(repo_dir, "add", filename)
    _git(repo_dir, "commit", "-m", f"feat: add {filename}")
    sha = _git(repo_dir, "rev-parse", "HEAD")
    _git(repo_dir, "checkout", "main")
    return sha


def _write_missions(root: pathlib.Path, missions: list) -> pathlib.Path:
    mpath = root / DEFAULT_MISSIONS_FILE
    mpath.write_text(json.dumps({"version": 1, "missions": missions, "done_ids": []}, indent=2), encoding="utf-8")
    return mpath


class TestMergeQueueSlice1Tier0(unittest.TestCase):
    def test_tier0_drains_ready_and_needs_merge_in_priority_order(self):
        from task.merge_queue import MERGE_QUEUE_STATUSES, drain_merge_queue

        self.assertEqual(MERGE_QUEUE_STATUSES, frozenset({"READY_TO_MERGE", "NEEDS_MERGE"}))
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo = _init_git_repo(pathlib.Path(td) / "repo_a")
            _add_branch_commit(repo, "mission/m-p20", "b.txt", "from p20\n")
            _add_branch_commit(repo, "mission/m-p10", "a.txt", "from p10\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-P20",
                        "priority": 20,
                        "status": "READY_TO_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-p20",
                        "verified": True,
                        "verified_at": "2026-12-28T10:00:00Z",
                    },
                    {
                        "id": "M-P10",
                        "priority": 10,
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-p10",
                        "verified": True,
                        "verified_at": "2026-12-28T10:05:00Z",
                    },
                ],
            )
            with mock.patch("task.service.cmd_new") as mock_new:
                res = drain_merge_queue(store)
            self.assertEqual(res["integrated_ids"], ["M-P10", "M-P20"])
            self.assertEqual(res["dispatched_agents"], [])
            self.assertEqual(res["parked"], [])
            mock_new.assert_not_called()
            self.assertTrue((repo / "a.txt").is_file())
            self.assertTrue((repo / "b.txt").is_file())
            mdoc = read_missions(root / DEFAULT_MISSIONS_FILE)
            self.assertEqual(mdoc["missions"], [])
            self.assertIn("M-P10", mdoc["done_ids"])
            self.assertIn("M-P20", mdoc["done_ids"])

    def test_tier0_empty_or_disabled_returns_clean_summary(self):
        from task.merge_queue import drain_merge_queue

        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(root=pathlib.Path(td))
            res_empty = drain_merge_queue(store)
            self.assertEqual(res_empty["checked"], 0)
            self.assertEqual(res_empty["integrated_ids"], [])
            res_disabled = drain_merge_queue(store, opts={"enabled": False})
            self.assertEqual(res_disabled["checked"], 0)


class TestMergeQueueSlice2Redlines(unittest.TestCase):
    def test_classify_merge_redline_covers_all_four_redlines_and_allow_guarded(self):
        from task.merge_queue import classify_merge_redline

        self.assertEqual(classify_merge_redline({}, "secret_detected"), "secret_detected")
        self.assertEqual(classify_merge_redline({}, "primary_commit_plaintext_secret_detected"), "secret_detected")
        self.assertEqual(classify_merge_redline({}, "secret_or_env_file_detected"), "secret_detected")
        self.assertEqual(classify_merge_redline({"allow_guarded": False}, "guarded_harness_files_touched"), "guarded_harness_files_touched")
        self.assertEqual(classify_merge_redline({"allow_guarded": True}, "guarded_harness_files_touched"), "")
        self.assertEqual(classify_merge_redline({}, "primary_harness_tampered"), "primary_harness_tampered")
        self.assertEqual(classify_merge_redline({}, "branch_missing_and_unrecoverable"), "branch_missing_and_unrecoverable")
        self.assertEqual(
            classify_merge_redline({"worktree_path": "/nonexistent/wt"}, "branch_not_found", {"commit_count": 0}),
            "branch_missing_and_unrecoverable",
        )
        self.assertEqual(classify_merge_redline({}, "cherry_pick_conflict"), "")
        self.assertEqual(classify_merge_redline({}, "completely_unknown_failure_xyz"), "")

    def test_redline_gate_bypasses_tier1_and_parks_without_discarding_branch(self):
        from task.merge_queue import drain_merge_queue

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo = _init_git_repo(pathlib.Path(td) / "repo_red")
            _add_branch_commit(repo, "mission/m-sec", "s.txt", "data\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-SEC",
                        "priority": 10,
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-sec",
                        "worktree_path": str(pathlib.Path(td) / "wt_sec"),
                        "allow_guarded": False,
                    }
                ],
            )

            def fake_integrate(_store, _m, _cf):
                return {"status": "NEEDS_MERGE", "integration": {"status": "NEEDS_MERGE", "reason": "plaintext_secret_detected", "error": "Found API key"}}

            with mock.patch("task.service.cmd_new") as mock_new:
                res = drain_merge_queue(store, opts={"integrate_fn": fake_integrate})
            mock_new.assert_not_called()
            self.assertEqual(len(res["parked"]), 1)
            self.assertEqual(res["parked"][0]["id"], "M-SEC")
            self.assertEqual(res["parked"][0]["blocker_reason"], "merge_redline:secret_detected")
            mdoc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m = mdoc["missions"][0]
            self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")
            self.assertEqual(m["blocker_reason"], "merge_redline:secret_detected")
            self.assertEqual(m["worktree_branch"], "mission/m-sec")
            self.assertEqual(m["worktree_path"], str(pathlib.Path(td) / "wt_sec"))
            self.assertEqual(m["merge_queue"]["phase"], "PARKED")


class TestMergeQueueSlice3Tier1Funnel(unittest.TestCase):
    def test_tier1_escalates_unknown_non_redline_error_without_whitelist(self):
        from task.merge_queue import drain_merge_queue

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo = _init_git_repo(pathlib.Path(td) / "repo_unk")
            _add_branch_commit(repo, "mission/m-unk", "u.txt", "u\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-UNK",
                        "priority": 10,
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-unk",
                        "worktree_path": str(pathlib.Path(td) / "wt_unk"),
                    }
                ],
            )

            def fake_integrate(_store, _m, _cf):
                return {
                    "status": "NEEDS_MERGE",
                    "integration": {
                        "status": "NEEDS_MERGE",
                        "reason": "synthetic_weird_git_failure_999",
                        "error": "fatal: weird synthetic conflict in foo.py",
                    },
                }

            fake_new = mock.MagicMock(return_value={"task_id": "t_mq_01", "account": "ultra", "model": "neon"})
            with mock.patch("task.service.cmd_new", fake_new):
                res = drain_merge_queue(store, opts={"integrate_fn": fake_integrate})
            self.assertEqual(len(res["dispatched_agents"]), 1)
            self.assertEqual(res["dispatched_agents"][0]["task_id"], "t_mq_01")
            self.assertEqual(res["parked"], [])
            call_opts = fake_new.call_args[0][1]
            self.assertEqual(call_opts["role"], "merge_agent")
            self.assertEqual(call_opts["model"], "neon")
            self.assertIn("synthetic_weird_git_failure_999", call_opts["prompt"])
            self.assertIn("M-UNK", call_opts["prompt"])
            mdoc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m = mdoc["missions"][0]
            self.assertEqual(m["status"], "NEEDS_MERGE")
            self.assertEqual(m["merge_queue"]["attempts"], 1)
            self.assertEqual(m["merge_queue"]["agent_task_id"], "t_mq_01")
            self.assertEqual(m["merge_queue"]["phase"], "TIER1_AGENT_ACTIVE")
            self.assertTrue(m["merge_queue"]["last_fingerprint"])

    def test_tier1_single_flight_skips_active_agent_and_reconciles_on_completion(self):
        from task.merge_queue import drain_merge_queue

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            store.create_task({"task_id": "t_mq_live", "status": "ACTIVE", "role": "merge_agent", "title": "Merge Queue: repo_sf:main"})
            repo = _init_git_repo(pathlib.Path(td) / "repo_sf")
            _add_branch_commit(repo, "mission/m-sf", "sf.txt", "sf\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-SF",
                        "priority": 10,
                        "status": "READY_TO_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-sf",
                        "merge_queue": {
                            "target_branch": "main",
                            "source_branch": "mission/m-sf",
                            "phase": "TIER1_AGENT_ACTIVE",
                            "attempts": 1,
                            "max_attempts": 2,
                            "agent_task_id": "t_mq_live",
                        },
                    }
                ],
            )
            integrate_calls = []

            def fake_integrate(_store, _m, _cf):
                integrate_calls.append(1)
                return {"status": "DONE", "integration": {"status": "INTEGRATED"}}

            with mock.patch("task.service.cmd_new") as mock_new:
                r_active = drain_merge_queue(store, opts={"integrate_fn": fake_integrate})
            self.assertEqual(len(r_active["active_agents"]), 1)
            self.assertEqual(integrate_calls, [])
            mock_new.assert_not_called()

            # Once merge_agent completes (RELEASED), next tick immediately re-runs Tier 0 -> DONE
            store.update_task("t_mq_live", lambda t: t.__setitem__("status", "RELEASED"))
            with mock.patch("task.service.cmd_new") as mock_new:
                r_done = drain_merge_queue(store, opts={"integrate_fn": fake_integrate})
            self.assertEqual(r_done["integrated_ids"], ["M-SF"])
            self.assertEqual(len(integrate_calls), 1)
            mock_new.assert_not_called()

    def test_tier1_cooldown_and_exhaustion_to_parked_needs_decision(self):
        from task.merge_queue import drain_merge_queue

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo = _init_git_repo(pathlib.Path(td) / "repo_exh")
            _add_branch_commit(repo, "mission/m-exh", "e.txt", "e\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-EXH",
                        "priority": 10,
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_branch": "mission/m-exh",
                        "worktree_path": str(pathlib.Path(td) / "wt_exh"),
                    }
                ],
            )

            def always_fail(_store, _m, _cf):
                return {"status": "NEEDS_MERGE", "integration": {"status": "NEEDS_MERGE", "reason": "cherry_pick_conflict", "error": "CONFLICT in a.py"}}

            # Attempt 1 dispatched
            fake_new = mock.MagicMock(side_effect=[{"task_id": "t_mq_1"}, {"task_id": "t_mq_2"}])
            with mock.patch("task.service.cmd_new", fake_new):
                r1 = drain_merge_queue(store, opts={"integrate_fn": always_fail, "cooldown_sec": 300})
            self.assertEqual(len(r1["dispatched_agents"]), 1)

            # Agent 1 finished, but same fingerprint within cooldown -> deferred
            with mock.patch("task.service.cmd_new", fake_new):
                r_cd = drain_merge_queue(store, opts={"integrate_fn": always_fail, "cooldown_sec": 300})
            self.assertEqual(len(r_cd["skipped_cooldown"]), 1)
            self.assertEqual(len(r_cd["dispatched_agents"]), 0)

            # Cooldown expired -> Attempt 2 dispatched
            with mock.patch("task.service.cmd_new", fake_new):
                r2 = drain_merge_queue(store, opts={"integrate_fn": always_fail, "cooldown_sec": 0})
            self.assertEqual(len(r2["dispatched_agents"]), 1)
            self.assertEqual(r2["dispatched_agents"][0]["task_id"], "t_mq_2")

            # Agent 2 finished and Tier 0 still fails -> attempts==2 >= max_attempts -> PARKED_NEEDS_DECISION
            with mock.patch("task.service.cmd_new", fake_new):
                r3 = drain_merge_queue(store, opts={"integrate_fn": always_fail, "cooldown_sec": 0})
            self.assertEqual(len(r3["parked"]), 1)
            self.assertEqual(r3["parked"][0]["blocker_reason"], "merge_queue_exhausted:cherry_pick_conflict")
            mdoc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m = mdoc["missions"][0]
            self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")
            self.assertEqual(m["blocker_reason"], "merge_queue_exhausted:cherry_pick_conflict")
            self.assertEqual(m["worktree_branch"], "mission/m-exh")
            self.assertEqual(m["worktree_path"], str(pathlib.Path(td) / "wt_exh"))


class TestMergeQueueSlice4ConcurrencyAndPatrol(unittest.TestCase):
    def test_per_target_lock_serializes_same_target_and_parallelizes_distinct_targets(self):
        import fcntl
        import os
        from task.merge_queue import drain_merge_queue, target_lock_path

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo_a = _init_git_repo(pathlib.Path(td) / "repo_a")
            repo_b = _init_git_repo(pathlib.Path(td) / "repo_b")
            _add_branch_commit(repo_a, "mission/m-a-main", "am.txt", "am\n")
            _add_branch_commit(repo_a, "mission/m-a-epic", "ae.txt", "ae\n")
            _add_branch_commit(repo_b, "mission/m-b-main", "bm.txt", "bm\n")
            _write_missions(
                root,
                [
                    {
                        "id": "M-A-MAIN",
                        "priority": 10,
                        "status": "NEEDS_MERGE",
                        "repo": str(repo_a),
                        "worktree_branch": "mission/m-a-main",
                    },
                    {
                        "id": "M-A-EPIC",
                        "priority": 10,
                        "status": "READY_TO_MERGE",
                        "repo": str(repo_a),
                        "integration_branch": "epic/e1",
                        "worktree_branch": "mission/m-a-epic",
                    },
                    {
                        "id": "M-B-MAIN",
                        "priority": 10,
                        "status": "READY_TO_MERGE",
                        "repo": str(repo_b),
                        "worktree_branch": "mission/m-b-main",
                    },
                ],
            )

            # Hold exclusive lock on (repo_a, main)
            lpath = target_lock_path(root, str(repo_a.resolve()), "main")
            lpath.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lpath), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen_ids = []

            def fake_integrate(_store, m, _cf):
                seen_ids.append(m["id"])
                return {"status": "DONE", "integration": {"status": "INTEGRATED"}}

            try:
                res = drain_merge_queue(store, opts={"integrate_fn": fake_integrate})
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            self.assertEqual(len(res["skipped_locked"]), 1)
            self.assertEqual(res["skipped_locked"][0]["target_branch"], "main")
            self.assertNotIn("M-A-MAIN", seen_ids)
            self.assertIn("M-A-EPIC", res["integrated_ids"])
            self.assertIn("M-B-MAIN", res["integrated_ids"])

    def test_patrol_supervision_routes_through_drain_merge_queue(self):
        from task import patrol

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            store = TaskStore(root=root)
            repo = _init_git_repo(pathlib.Path(td) / "repo_p")
            health_anomalies = [{"kind": "repo_dirty_working_tree", "repo": str(repo)}]
            state = (health_anomalies, [], {}, {}, [], [], {"triggered": False})
            fake_drain = mock.MagicMock(
                return_value={
                    "checked": 1,
                    "queued": 1,
                    "committed_repos": [str(repo)],
                    "integrated_ids": ["M-1"],
                    "dispatched_agents": [],
                    "active_agents": [],
                    "parked": [],
                    "skipped_cooldown": [],
                    "skipped_locked": [],
                }
            )
            with mock.patch("task.merge_queue.drain_merge_queue", fake_drain), \
                 mock.patch("task.patrol.prepare_supervision_anomalies", return_value=([], [])), \
                 mock.patch("task.patrol.run_mission_tick", return_value={"ok": True, "dispatched": []}), \
                 mock.patch("task.patrol.filter_sentinel_after_supervision", side_effect=lambda s, _sup: s), \
                 mock.patch("task.epic_gate.reconcile_epics_final_gate", return_value=None), \
                 mock.patch("task.patrol.collect_exception_triggers", return_value=[]), \
                 mock.patch("task.patrol.run_escalation_ladder", return_value=(None, None)), \
                 mock.patch("task.meta_efficacy.has_ready_p0_mission", return_value=False):
                out = patrol._run_patrol_supervision(store, {"supervise": True}, state, mock.MagicMock())
            fake_drain.assert_called_once()
            self.assertEqual(out[5]["integrated_ids"], ["M-1"])
            self.assertEqual(health_anomalies, [])


if __name__ == "__main__":
    unittest.main()
