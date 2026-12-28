import os
import pathlib
import stat
import tempfile
import unittest

from swarm.git_ops import ensure_git_identity_env, run_git
from task.invariants import probe_worktree_verify_state
from task.reconciler import reconcile_orphan_missions


def _init_repo_with_worktree(tmp: pathlib.Path, branch: str = "mission/norn-49-test") -> tuple[pathlib.Path, pathlib.Path]:
    repo = tmp / "repo"
    repo.mkdir()
    env = ensure_git_identity_env()
    run_git(repo, ["init", "-b", "main"], env=env)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    run_git(repo, ["add", "README.md"], env=env)
    run_git(repo, ["commit", "-m", "init"], env=env)
    wt = tmp / "wt"
    run_git(repo, ["worktree", "add", "-b", branch, str(wt), "main"], env=env)
    return repo, wt


class TestNorn49ReconcilerSlice1(unittest.TestCase):
    def test_verified_zero_commit_needs_merge_salvages_via_normal_git_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/salvage-1")
            (wt / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
            mission = {
                "id": "PATROL-101",
                "status": "NEEDS_MERGE",
                "verified": True,
                "priority": 20,
                "origin": "patrol",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/salvage-1",
                "base_branch": "main",
                "integration": {"status": "NEEDS_MERGE", "commit_count": 0, "reason": "worktree_dirty"},
            }
            actions = reconcile_orphan_missions(
                [mission],
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=1_700_000_000.0,
            )
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["action"], "salvage_commit_ready_for_merge")
            self.assertEqual(actions[0]["mission_id"], "PATROL-101")
            st = probe_worktree_verify_state(mission)
            self.assertFalse(st["dirty"])
            self.assertEqual(st["ahead_count"], 1)
            self.assertEqual(mission["status"], "NEEDS_MERGE")
            self.assertTrue(mission["integration"]["salvaged"])

    def test_protected_harness_and_secret_paths_refuse_salvage(self):
        protected_cases = [
            "ops/harnesscheck.py",
            "ops/verify-harness.sh",
            "tests/test_harness_gates.py",
            ".env",
            "secrets/token.txt",
        ]
        for rel in protected_cases:
            with self.subTest(path=rel):
                with tempfile.TemporaryDirectory() as td:
                    repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/prot-1")
                    target = wt / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("tampered\n", encoding="utf-8")
                    mission = {
                        "id": "PATROL-PROT",
                        "status": "NEEDS_MERGE",
                        "verified": True,
                        "priority": 20,
                        "origin": "patrol",
                        "repo": str(repo),
                        "worktree_path": str(wt),
                        "worktree_branch": "mission/prot-1",
                        "base_branch": "main",
                        "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
                    }
                    actions = reconcile_orphan_missions(
                        [mission],
                        active_leases={},
                        worktree_probe=probe_worktree_verify_state,
                        now_ts=1_700_000_000.0,
                    )
                    self.assertEqual(len(actions), 1)
                    self.assertEqual(actions[0]["action"], "auto_dropped")
                    self.assertEqual(mission["status"], "AUTO_DROPPED")
                    self.assertIn("protected_paths", actions[0]["reason"])

    def test_pre_commit_hook_failure_is_honored_never_no_verify(self):
        with tempfile.TemporaryDirectory() as td:
            repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/hook-1")
            hook = repo / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/bin/sh\necho 'hook blocked' >&2\nexit 1\n", encoding="utf-8")
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            (wt / "good.py").write_text("x = 1\n", encoding="utf-8")
            mission = {
                "id": "PATROL-HOOK",
                "status": "NEEDS_MERGE",
                "verified": True,
                "priority": 25,
                "origin": "patrol",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/hook-1",
                "base_branch": "main",
                "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
            }
            actions = reconcile_orphan_missions(
                [mission],
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=1_700_000_000.0,
            )
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["action"], "auto_dropped")
            self.assertEqual(mission["status"], "AUTO_DROPPED")
            self.assertIn("commit_hook_failed", actions[0]["reason"])
            self.assertFalse(wt.exists())


    def test_unverified_zero_commit_routine_drops_and_core_requeues_bounded_by_max_attempts(self):
        with tempfile.TemporaryDirectory() as td:
            repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/unver-1")
            (wt / "wip.py").write_text("x = 1\n", encoding="utf-8")
            routine = {
                "id": "PATROL-UNVER",
                "status": "NEEDS_MERGE",
                "verified": False,
                "priority": 20,
                "origin": "patrol",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/unver-1",
                "base_branch": "main",
                "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
            }
            core_retryable = {
                "id": "NORN-999",
                "status": "NEEDS_MERGE",
                "verified": False,
                "priority": 5,
                "origin": "user",
                "attempts": 1,
                "max_attempts": 3,
                "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
            }
            core_exhausted = {
                "id": "NORN-998",
                "status": "NEEDS_MERGE",
                "verified": False,
                "priority": 5,
                "origin": "user",
                "attempts": 3,
                "max_attempts": 3,
                "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
            }
            actions = reconcile_orphan_missions(
                [routine, core_retryable, core_exhausted],
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=1_700_000_000.0,
            )
            by_id = {a["mission_id"]: a for a in actions}
            self.assertEqual(routine["status"], "AUTO_DROPPED")
            self.assertFalse(wt.exists())
            self.assertEqual(by_id["PATROL-UNVER"]["action"], "auto_dropped")
            self.assertEqual(core_retryable["status"], "PENDING")
            self.assertEqual(by_id["NORN-999"]["action"], "requeued_pending")
            self.assertEqual(core_exhausted["status"], "HALTED")
            self.assertEqual(by_id["NORN-998"]["action"], "halted_attempts_exhausted")


    def test_stranded_verify_pending_clears_stale_critic_lock_beyond_grace(self):
        now_ts = 1_700_000_600.0
        stranded = {
            "id": "NORN-VP-1",
            "status": "VERIFY_PENDING",
            "verified": False,
            "critic_already_dispatched": True,
            "critic_task_id": "t-dead-critic",
            "critic_dispatched_at": now_ts - 300,
        }
        in_grace = {
            "id": "NORN-VP-2",
            "status": "VERIFY_PENDING",
            "verified": False,
            "critic_already_dispatched": True,
            "critic_dispatched_at": now_ts - 60,
        }
        with_live_critic = {
            "id": "NORN-VP-3",
            "status": "VERIFY_PENDING",
            "verified": False,
            "critic_already_dispatched": True,
            "critic_task_id": "t-live-critic",
            "critic_dispatched_at": now_ts - 300,
        }
        leases = {
            "t-dead-critic": {"task_id": "t-dead-critic", "role": "critic", "status": "RELEASED"},
            "t-live-critic": {"task_id": "t-live-critic", "role": "critic", "status": "ACTIVE"},
        }
        actions = reconcile_orphan_missions(
            [stranded, in_grace, with_live_critic],
            active_leases=leases,
            worktree_probe=lambda m: {},
            now_ts=now_ts,
        )
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["mission_id"], "NORN-VP-1")
        self.assertEqual(actions[0]["action"], "cleared_stale_critic_lock")
        self.assertFalse(stranded.get("critic_already_dispatched"))
        self.assertTrue(in_grace.get("critic_already_dispatched"))
        self.assertTrue(with_live_critic.get("critic_already_dispatched"))

    def test_dead_lease_in_progress_reconciles_via_can_enter_verify(self):
        now_ts = 1_700_000_600.0
        with tempfile.TemporaryDirectory() as td:
            repo, wt_clean = _init_repo_with_worktree(pathlib.Path(td), "mission/ip-clean")
            env = ensure_git_identity_env()
            (wt_clean / "done.py").write_text("ok = True\n", encoding="utf-8")
            run_git(wt_clean, ["add", "done.py"], env=env)
            run_git(wt_clean, ["commit", "-m", "feat: done"], env=env)

            wt_dirty = pathlib.Path(td) / "wt_dirty"
            run_git(repo, ["worktree", "add", "-b", "mission/ip-dirty", str(wt_dirty), "main"], env=env)
            (wt_dirty / "wip.py").write_text("wip = 1\n", encoding="utf-8")

            m_ready = {
                "id": "NORN-IP-CLEAN",
                "status": "IN_PROGRESS",
                "last_task_id": "t-dead-1",
                "last_run_at": now_ts - 300,
                "repo": str(repo),
                "worktree_path": str(wt_clean),
                "worktree_branch": "mission/ip-clean",
                "base_branch": "main",
            }
            m_dirty = {
                "id": "NORN-IP-DIRTY",
                "status": "IN_PROGRESS",
                "last_task_id": "t-missing",
                "last_run_at": now_ts - 300,
                "attempts": 1,
                "max_attempts": 3,
                "repo": str(repo),
                "worktree_path": str(wt_dirty),
                "worktree_branch": "mission/ip-dirty",
                "base_branch": "main",
            }
            m_live = {
                "id": "NORN-IP-LIVE",
                "status": "IN_PROGRESS",
                "last_task_id": "t-live-worker",
                "last_run_at": now_ts - 300,
                "repo": str(repo),
                "worktree_path": str(wt_dirty),
                "worktree_branch": "mission/ip-dirty",
                "base_branch": "main",
            }
            m_grace = {
                "id": "NORN-IP-GRACE",
                "status": "IN_PROGRESS",
                "last_task_id": "t-just-started",
                "last_run_at": now_ts - 30,
                "repo": str(repo),
                "worktree_path": str(wt_dirty),
                "worktree_branch": "mission/ip-dirty",
                "base_branch": "main",
            }
            leases = {
                "t-dead-1": {"task_id": "t-dead-1", "status": "RELEASED", "released_at": now_ts - 250},
                "t-live-worker": {"task_id": "t-live-worker", "status": "ACTIVE"},
            }
            actions = reconcile_orphan_missions(
                [m_ready, m_dirty, m_live, m_grace],
                active_leases=leases,
                worktree_probe=probe_worktree_verify_state,
                now_ts=now_ts,
            )
            by_id = {a["mission_id"]: a for a in actions}
            self.assertEqual(set(by_id.keys()), {"NORN-IP-CLEAN", "NORN-IP-DIRTY"})
            self.assertEqual(m_ready["status"], "VERIFY_PENDING")
            self.assertEqual(by_id["NORN-IP-CLEAN"]["action"], "in_progress_to_verify_pending")
            self.assertEqual(m_dirty["status"], "PENDING")
            self.assertEqual(by_id["NORN-IP-DIRTY"]["action"], "in_progress_requeued_pending")
            self.assertEqual(m_live["status"], "IN_PROGRESS")
            self.assertEqual(m_grace["status"], "IN_PROGRESS")

    def test_second_pass_is_zero_op_idempotent_across_all_cases(self):
        now_ts = 1_700_000_600.0
        with tempfile.TemporaryDirectory() as td:
            repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/idem-1")
            (wt / "change.py").write_text("ok = 1\n", encoding="utf-8")
            missions = [
                {
                    "id": "PATROL-SALV",
                    "status": "NEEDS_MERGE",
                    "verified": True,
                    "priority": 20,
                    "origin": "patrol",
                    "repo": str(repo),
                    "worktree_path": str(wt),
                    "worktree_branch": "mission/idem-1",
                    "base_branch": "main",
                    "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
                },
                {
                    "id": "PATROL-DROP",
                    "status": "NEEDS_MERGE",
                    "verified": False,
                    "priority": 20,
                    "origin": "patrol",
                    "integration": {"status": "NEEDS_MERGE", "commit_count": 0},
                },
                {
                    "id": "NORN-VP-IDEM",
                    "status": "VERIFY_PENDING",
                    "verified": False,
                    "critic_already_dispatched": True,
                    "critic_dispatched_at": now_ts - 300,
                },
                {
                    "id": "NORN-IP-IDEM",
                    "status": "IN_PROGRESS",
                    "read_only": True,
                    "last_task_id": "t-gone",
                    "last_run_at": now_ts - 300,
                },
            ]
            first = reconcile_orphan_missions(
                missions,
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=now_ts,
            )
            self.assertEqual(len(first), 4)
            second = reconcile_orphan_missions(
                missions,
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=now_ts + 5.0,
            )
            self.assertEqual(second, [])


    def test_patrol_hook_salvages_verified_zero_commit_and_hands_to_integrator(self):
        import json
        from task.mission import DEFAULT_MISSIONS_FILE, read_missions
        from task.patrol import cmd_patrol
        from task.store import TaskStore

        class _FakeClient:
            def __init__(self, sock_path):
                self.sock_path = sock_path
            def list_leases(self):
                return 200, {"ok": True, "leases": []}
            def get_usage(self, **kwargs):
                return 200, {"ok": True, "usage": None}
            def wake_supervisor(self):
                return 200, {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            repo, wt = _init_repo_with_worktree(pathlib.Path(td), "mission/patrol-salv")
            (wt / "salvaged.py").write_text("OK = True\n", encoding="utf-8")
            mpath = root / DEFAULT_MISSIONS_FILE
            mpath.write_text(json.dumps({
                "version": 1,
                "missions": [{
                    "id": "PATROL-SALV-E2E",
                    "title": "Salvage test",
                    "status": "NEEDS_MERGE",
                    "verified": True,
                    "priority": 20,
                    "origin": "patrol",
                    "repo": str(repo),
                    "worktree_path": str(wt),
                    "worktree_branch": "mission/patrol-salv",
                    "base_branch": "main",
                    "integration": {"status": "NEEDS_MERGE", "commit_count": 0, "reason": "worktree_dirty"},
                }],
            }), encoding="utf-8")
            store = TaskStore(root=root)
            res1 = cmd_patrol(store, opts={"supervise": False}, client_factory=_FakeClient)
            reconciled = res1.get("orphan_reconciled") or []
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0]["action"], "salvage_commit_ready_for_merge")
            self.assertEqual(reconciled[0].get("integration_status"), "DONE")
            self.assertTrue((repo / "salvaged.py").is_file())
            doc = read_missions(mpath)
            done_items = [m for m in (doc.get("missions") or []) if m.get("id") == "PATROL-SALV-E2E"]
            if done_items:
                self.assertEqual(done_items[0]["status"], "DONE")
            res2 = cmd_patrol(store, opts={"supervise": False}, client_factory=_FakeClient)
            self.assertEqual(res2.get("orphan_reconciled"), [])

    def test_patrol_reconciler_clears_stale_meta_critic_history_lock_on_real_verify_pending(self):
        import json
        from task.critic import critic_dedup_key
        from task.meta_audit import META_STATE_FILE, _critic_dedup_hit
        from task.mission import DEFAULT_MISSIONS_FILE
        from task.reconciler import run_patrol_orphan_reconciler
        from task.store import TaskStore

        now_ts = 1_700_000_600.0
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            store.create_task({"task_id": "t-dead-critic", "role": "critic", "status": "RELEASED"})
            store.create_task({"task_id": "t-live-critic", "role": "critic", "status": "ACTIVE"})
            m_stale = {"id": "M-VP-STALE", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            m_grace = {"id": "M-VP-GRACE", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            m_live = {"id": "M-VP-LIVE", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            m_exhausted = {"id": "M-VP-EXH", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            k_stale = critic_dedup_key(m_stale, "verify_pending")
            k_grace = critic_dedup_key(m_grace, "verify_pending")
            k_live = critic_dedup_key(m_live, "verify_pending")
            k_exh = critic_dedup_key(m_exhausted, "verify_pending")
            (root / DEFAULT_MISSIONS_FILE).write_text(
                json.dumps({"version": 1, "missions": [m_stale, m_grace, m_live, m_exhausted]}),
                encoding="utf-8",
            )
            spath = root / META_STATE_FILE
            spath.write_text(
                json.dumps({
                    "critic_history": {
                        k_stale: {"task_id": "t-dead-critic", "ts": now_ts - 300, "reason": "verify_pending", "dispatches": 1},
                        k_grace: {"task_id": "t-dead-critic", "ts": now_ts - 60, "reason": "verify_pending", "dispatches": 1},
                        k_live: {"task_id": "t-live-critic", "ts": now_ts - 300, "reason": "verify_pending", "dispatches": 1},
                        k_exh: {"task_id": "t-dead-critic", "ts": now_ts - 300, "reason": "verify_pending", "dispatches": 3},
                    }
                }),
                encoding="utf-8",
            )
            actions = run_patrol_orphan_reconciler(store, [], lambda _s: None, now_ts=now_ts)
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["mission_id"], "M-VP-STALE")
            self.assertEqual(actions[0]["action"], "cleared_stale_critic_lock")
            self.assertEqual(actions[0]["stale_task_id"], "t-dead-critic")
            hist = json.loads(spath.read_text(encoding="utf-8")).get("critic_history", {})
            self.assertIn(k_stale, hist)
            self.assertEqual(hist[k_stale]["dispatches"], 1)
            self.assertEqual(hist[k_stale]["task_id"], "")
            self.assertEqual(hist[k_stale]["ts"], 0)
            self.assertIn(k_grace, hist)
            self.assertIn(k_live, hist)
            self.assertIn(k_exh, hist)
            self.assertIsNone(_critic_dedup_hit(spath, k_stale, False, now_ts=now_ts))
            actions_2 = run_patrol_orphan_reconciler(store, [], lambda _s: None, now_ts=now_ts + 5.0)
            self.assertEqual(actions_2, [])

    def test_build_active_leases_preserves_fresh_released_store_status_over_stale_patrol_tasks(self):
        import json
        from task.critic import critic_dedup_key
        from task.meta_audit import META_STATE_FILE
        from task.mission import DEFAULT_MISSIONS_FILE
        from task.reconciler import _build_active_leases, run_patrol_orphan_reconciler
        from task.store import TaskStore

        now_ts = 1_700_000_600.0
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            store.create_task({"task_id": "t-reclaimed-critic", "role": "critic", "status": "RELEASED"})
            store.create_task({"task_id": "t-reclaimed-worker", "role": "worker", "status": "RELEASED", "released_at": now_ts - 240})
            store.create_task({"task_id": "t-still-active", "role": "worker", "status": "ACTIVE"})
            stale_patrol_tasks = [
                {"task_id": "t-reclaimed-critic", "status": "ACTIVE"},
                {"task_id": "t-reclaimed-worker", "status": "ACTIVE"},
                {"task_id": "t-still-active", "status": "TURN_COMPLETED"},
            ]
            leases = _build_active_leases(store, stale_patrol_tasks)
            self.assertEqual(leases["t-reclaimed-critic"]["status"], "RELEASED")
            self.assertEqual(leases["t-reclaimed-worker"]["status"], "RELEASED")
            self.assertEqual(leases["t-still-active"]["status"], "TURN_COMPLETED")

            m_vp = {"id": "M-VP-RECLAIMED", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            m_ip = {"id": "M-IP-RECLAIMED", "status": "IN_PROGRESS", "read_only": True, "last_task_id": "t-reclaimed-worker", "last_run_at": now_ts - 300}
            k_vp = critic_dedup_key(m_vp, "verify_pending")
            (root / DEFAULT_MISSIONS_FILE).write_text(json.dumps({"version": 1, "missions": [m_vp, m_ip]}), encoding="utf-8")
            (root / META_STATE_FILE).write_text(
                json.dumps({"critic_history": {k_vp: {"task_id": "t-reclaimed-critic", "ts": now_ts - 300, "reason": "verify_pending", "dispatches": 1}}}),
                encoding="utf-8",
            )
            actions = run_patrol_orphan_reconciler(store, stale_patrol_tasks, lambda _s: None, now_ts=now_ts)
            by_id = {a["mission_id"]: a for a in actions}
            self.assertEqual(by_id["M-VP-RECLAIMED"]["action"], "cleared_stale_critic_lock")
            self.assertEqual(by_id["M-IP-RECLAIMED"]["action"], "in_progress_to_verify_pending")

    def test_stale_critic_lock_clears_preserve_dispatches_and_stop_at_max(self):
        import json
        from task.critic import CRITIC_MAX_DISPATCHES, critic_dedup_key
        from task.meta_audit import META_STATE_FILE, _critic_dedup_hit, _record_critic_dispatch
        from task.mission import DEFAULT_MISSIONS_FILE
        from task.reconciler import run_patrol_orphan_reconciler
        from task.store import TaskStore

        now_ts = 1_700_000_600.0
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            mission = {"id": "NORN-75", "status": "VERIFY_PENDING", "verified": False, "attempts": 1}
            dedup_key = critic_dedup_key(mission, "verify_pending")
            (root / DEFAULT_MISSIONS_FILE).write_text(
                json.dumps({"version": 1, "missions": [mission]}), encoding="utf-8"
            )
            spath = root / META_STATE_FILE
            for step in range(1, CRITIC_MAX_DISPATCHES + 1):
                tid = f"t-dead-critic-{step}"
                store.create_task({"task_id": tid, "role": "critic", "status": "RELEASED"})
                _record_critic_dispatch(spath, dedup_key, {"task_id": tid, "ts": now_ts - 300, "reason": "verify_pending"})
                hist = json.loads(spath.read_text(encoding="utf-8"))["critic_history"]
                self.assertEqual(hist[dedup_key]["dispatches"], step)
                actions = run_patrol_orphan_reconciler(store, [], lambda _s: None, now_ts=now_ts + step * 400)
                if step < CRITIC_MAX_DISPATCHES:
                    self.assertEqual(len(actions), 1)
                    self.assertEqual(actions[0]["action"], "cleared_stale_critic_lock")
                    hist = json.loads(spath.read_text(encoding="utf-8"))["critic_history"]
                    self.assertEqual(hist[dedup_key]["dispatches"], step)
                    self.assertEqual(hist[dedup_key]["task_id"], "")
                    self.assertEqual(hist[dedup_key]["ts"], 0)
                    self.assertIsNone(_critic_dedup_hit(spath, dedup_key, False, now_ts=now_ts + step * 400))
                else:
                    self.assertEqual(actions, [])
                    hit = _critic_dedup_hit(spath, dedup_key, False, now_ts=now_ts + step * 400, cooldown_sec=60)
                    self.assertIsNotNone(hit)
                    self.assertTrue(hit.get("exhausted"))
                    self.assertEqual(hit["dispatches"], CRITIC_MAX_DISPATCHES)


if __name__ == "__main__":
    unittest.main()
