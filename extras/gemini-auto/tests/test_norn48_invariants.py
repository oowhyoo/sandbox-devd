import datetime
import json
import pathlib
import tempfile
import unittest

from task.invariants import can_reclaim_lease, load_recent_devd_sid_ts
from task.lifecycle import _is_idle_completed, cmd_prune
from task.patrol import _reclaim_completed_control_leases
from task.reclamation import safe_reclaim_completed_task
from tests.test_dispatcher import _setup_sandbox_root


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TestCanReclaimLeasePredicateAndParity(unittest.TestCase):
    def test_host_devd_activity_vetoes_transient_turn_completed_across_roles(self):
        now_ts = 1_800_000_000.0
        old_iso = _iso_from_ts(now_ts - 600)
        lease = {
            "status": "TURN_COMPLETED",
            "turn_completed_at": old_iso,
            "is_generating": False,
            "has_pending_card": False,
            "active_streams": 0,
        }
        for role in ("worker", "critic", "meta_audit", "brain", "quota_harvester"):
            task = {"role": role, "sid": "abc12345def", "turn_completed_at": old_iso}
            # Recent host devd activity (30s ago < 180s grace) MUST veto reclamation
            ok, reason = can_reclaim_lease(
                role, lease, task, now_ts=now_ts, recent_devd_sid_ts={"abc12345def": now_ts - 30}, grace_sec=180
            )
            self.assertFalse(ok, f"role={role} should be vetoed by recent devd activity")
            self.assertEqual(reason, "recent_devd_activity")

            # Stale host devd activity (240s ago >= 180s grace) MUST allow reclamation
            ok_stale, reason_stale = can_reclaim_lease(
                role, lease, task, now_ts=now_ts, recent_devd_sid_ts={"abc12345def": now_ts - 240}, grace_sec=180
            )
            self.assertTrue(ok_stale, f"role={role} should allow reclaim after grace")
            self.assertEqual(reason_stale, "ok")

    def test_control_grace_and_safety_guards(self):
        now_ts = 1_800_000_000.0
        fresh_iso = _iso_from_ts(now_ts - 45)
        old_iso = _iso_from_ts(now_ts - 300)

        # Control role inside 180s grace window -> refused
        ok, reason = can_reclaim_lease(
            "critic",
            {"status": "TURN_COMPLETED", "turn_completed_at": fresh_iso},
            {"role": "critic"},
            now_ts=now_ts,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "control_reclaim_grace")

        # POLICY_TAINTED bypasses control inter-tool grace when no recent devd activity
        ok_pt, reason_pt = can_reclaim_lease(
            "critic",
            {"status": "POLICY_TAINTED", "turn_completed_at": fresh_iso},
            {"role": "critic"},
            now_ts=now_ts,
        )
        self.assertTrue(ok_pt)
        self.assertEqual(reason_pt, "ok")

        # Protected / generating / pending card / active_streams / non-reclaimable status
        self.assertEqual(
            can_reclaim_lease("worker", {"status": "TURN_COMPLETED", "turn_completed_at": old_iso}, {"keep_warm": True}, now_ts=now_ts),
            (False, "protected"),
        )
        self.assertEqual(
            can_reclaim_lease("worker", {"status": "TURN_COMPLETED", "is_generating": True}, {}, now_ts=now_ts),
            (False, "is_generating"),
        )
        self.assertEqual(
            can_reclaim_lease("worker", {"status": "TURN_COMPLETED", "has_pending_card": True}, {}, now_ts=now_ts),
            (False, "has_pending_card"),
        )
        self.assertEqual(
            can_reclaim_lease("worker", {"status": "TURN_COMPLETED", "active_streams": 1}, {}, now_ts=now_ts),
            (False, "active_streams"),
        )
        ok_run, reason_run = can_reclaim_lease("worker", {"status": "RUNNING"}, {}, now_ts=now_ts)
        self.assertFalse(ok_run)
        self.assertIn("RUNNING", reason_run)

    def test_load_recent_devd_sid_ts_ignores_client_timing_and_parses_latest(self):
        now_ts = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            audit = pathlib.Path(td) / "audit.jsonl"
            rows = [
                {"ts": _iso_from_ts(now_ts - 100), "sid": "AABB1122", "op": "exec"},
                {"ts": _iso_from_ts(now_ts - 20), "sid": "aabb1122", "op": "read_file"},
                {"ts": _iso_from_ts(now_ts - 5), "sid": "aabb1122", "record_kind": "client_timing"},
                {"ts": _iso_from_ts(now_ts - 5000), "sid": "old99999", "op": "exec"},
            ]
            audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            got = load_recent_devd_sid_ts(audit, now_ts=now_ts, window_sec=600)
            self.assertIn("aabb1122", got)
            self.assertAlmostEqual(got["aabb1122"], now_ts - 20, delta=1.0)
            self.assertNotIn("old99999", got)

    def test_cross_caller_parity_devd_veto_across_prune_reclamation_and_patrol(self):
        now_ts = 1_800_000_000.0
        old_iso = _iso_from_ts(now_ts - 900)
        sid = "feedface1234"
        recent_devd = {sid: now_ts - 25}

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            rec = store.create_task({
                "account": "pro01",
                "lease_id": "ls_devd_veto",
                "model": "neon",
                "role": "critic",
                "sid": sid,
                "auto_release": True,
                "status": "ACTIVE",
                "turn_completed_at": old_iso,
                "last_activity_at": old_iso,
            })
            tid = rec["task_id"]
            lease = {
                "lease_id": "ls_devd_veto",
                "status": "TURN_COMPLETED",
                "turn_completed_at": old_iso,
                "is_generating": False,
                "has_pending_card": False,
                "active_streams": 0,
            }
            state["leases"].setdefault("pro01", {})["ls_devd_veto"] = dict(lease)

            # 1. lifecycle._is_idle_completed & cmd_prune
            self.assertFalse(_is_idle_completed(lease, rec, 0, now_ts, recent_devd_sid_ts=recent_devd))
            prune_res = cmd_prune(store, client_factory=factory, now_ts=now_ts, recent_devd_sid_ts=recent_devd)
            self.assertEqual(prune_res["reclaimed_ids"], [])

            # 2. reclamation.safe_reclaim_completed_task
            self.assertFalse(safe_reclaim_completed_task(store, tid, factory, now_ts=now_ts, recent_devd_sid_ts=recent_devd))

            # 3. patrol._reclaim_completed_control_leases
            ctx = {
                "tracked": {},
                "current": {},
                "done": set(),
                "live_status": {tid: "TURN_COMPLETED"},
                "in_progress_workers": set(),
                "now_ts": now_ts,
                "recent_devd_sid_ts": recent_devd,
            }
            self.assertEqual(_reclaim_completed_control_leases(store, store.list_tasks(), ctx, factory), [])

            # Once devd activity ages past grace_sec, all callers agree it IS reclaimable
            stale_devd = {sid: now_ts - 300}
            self.assertTrue(_is_idle_completed(lease, rec, 0, now_ts, recent_devd_sid_ts=stale_devd))
            ctx["recent_devd_sid_ts"] = stale_devd
            self.assertEqual(_reclaim_completed_control_leases(store, store.list_tasks(), ctx, factory), [tid])


class TestCanEnterVerifyPredicateAndParity(unittest.TestCase):
    def test_can_enter_verify_table(self):
        from task.invariants import can_enter_verify

        self.assertEqual(can_enter_verify({"id": "R1", "read_only": True}, {"ahead_count": 0, "dirty": True}), (True, "read_only"))
        self.assertEqual(can_enter_verify({"id": "C1"}, {"ahead_count": 1, "dirty": False}), (True, "ok"))
        self.assertEqual(can_enter_verify({"id": "C2"}, {"ahead_count": 0, "dirty": False}), (False, "zero_commits_ahead"))
        self.assertEqual(can_enter_verify({"id": "C3"}, {"ahead_count": 2, "dirty": True}), (False, "worktree_dirty"))
        self.assertEqual(can_enter_verify({"id": "C4"}, {"ahead_count": 0, "dirty": True}), (False, "worktree_dirty_and_zero_commits"))
        self.assertEqual(can_enter_verify({"id": "C5"}, {"has_worktree": False}), (True, "no_worktree"))

    def test_cross_caller_parity_mission_done_and_dispatcher_verify_entry(self):
        import subprocess
        from task.dispatcher import DispatcherConfig, _transition_completed_mission
        from task.mission import DEFAULT_MISSIONS_FILE, _cmd_mission_done, write_missions_compacted
        from task.store import TaskError

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            repo.mkdir()
            git = lambda cwd, *args: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.email", "test@example.com")
            git(repo, "config", "user.name", "Test")
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "init")

            wt = root / "wt-m1"
            git(repo, "worktree", "add", "-b", "mission/m1", str(wt), "main")

            store, _, factory = _setup_sandbox_root(root, {"pro01": {"running": True}})
            mpath = root / DEFAULT_MISSIONS_FILE
            base_mission = {
                "id": "M1",
                "title": "Code task",
                "status": "IN_PROGRESS",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/m1",
                "base_branch": "main",
            }
            write_missions_compacted(mpath, {"missions": [dict(base_mission)]})
            cfg = DispatcherConfig(dry_run=True, auto_release_completed=False)

            # Case A: Clean 0-commit worktree -> BOTH mission done and dispatcher reject VERIFY_PENDING
            with self.assertRaises(TaskError) as ctx_zero:
                _cmd_mission_done(store, mpath, {"id": "M1", "notes": "done", "verified": False}, client_factory=factory)
            self.assertEqual(ctx_zero.exception.code, "ERR_ZERO_COMMITS")

            m_disp = dict(base_mission)
            tr_zero = _transition_completed_mission(store, m_disp, "t1", cfg, factory)
            self.assertEqual(tr_zero["to"], "PENDING")
            self.assertEqual(tr_zero["reason"], "zero_commits_ahead")

            # Case B: Dirty worktree with 0 commits -> BOTH reject
            (wt / "app.py").write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(TaskError) as ctx_dirty:
                _cmd_mission_done(store, mpath, {"id": "M1", "notes": "done", "verified": False}, client_factory=factory)
            self.assertEqual(ctx_dirty.exception.code, "ERR_WORKTREE_DIRTY")

            m_disp_dirty = dict(base_mission)
            tr_dirty = _transition_completed_mission(store, m_disp_dirty, "t1", cfg, factory)
            self.assertEqual(tr_dirty["to"], "PENDING")
            self.assertEqual(tr_dirty["reason"], "worktree_dirty_and_zero_commits")

            # Case C: Committed & clean -> BOTH allow VERIFY_PENDING
            git(wt, "add", "app.py")
            git(wt, "commit", "-m", "feat: add app")
            m_disp_ok = dict(base_mission)
            tr_ok = _transition_completed_mission(store, m_disp_ok, "t1", cfg, factory)
            self.assertEqual(tr_ok["to"], "VERIFY_PENDING")

            res_done = _cmd_mission_done(store, mpath, {"id": "M1", "notes": "committed", "verified": False}, client_factory=factory)
            self.assertIn(res_done["status"], ("VERIFY_PENDING", "DONE"))


class TestClassifyPipelineProgressAndParity(unittest.TestCase):
    def test_classify_pipeline_progress_transitive_wait_and_split_scale(self):
        from task.dag_kernel import mission_from_dict
        from task.invariants import classify_pipeline_progress

        now_ts = 1_800_000_000.0
        future_iso = _iso_from_ts(now_ts + 3600)
        raw_missions = [
            {"id": "W1", "status": "IN_PROGRESS", "repo": "~/r1"},
            {"id": "V1", "status": "VERIFY_PENDING", "repo": "~/r2"},
            {"id": "V2", "status": "VERIFY_PENDING", "repo": "~/r3"},
            {"id": "P1", "status": "PENDING", "repo": "~/r4"},
            {"id": "P2", "status": "PENDING", "depends_on": ["W1"], "repo": "~/r5"},
            {"id": "S1", "status": "PENDING", "run_at": future_iso, "repo": "~/r6"},
            {"id": "S2", "status": "PENDING", "depends_on": ["S1"], "repo": "~/r7"},
            {"id": "S3", "status": "PENDING", "depends_on": ["S2"], "repo": "~/r8"},
        ]
        res_dict = classify_pipeline_progress(raw_missions, now_ts=now_ts)
        res_nodes = classify_pipeline_progress([mission_from_dict(m) for m in raw_missions], now_ts=now_ts)

        for res in (res_dict, res_nodes):
            self.assertEqual(res["active_workers"], ["W1"])
            self.assertEqual(res["active_verifications"], ["V1", "V2"])
            self.assertEqual(res["ready_pending"], ["P1"])
            self.assertEqual(res["scheduled_wait"], ["S1", "S2", "S3"])
            self.assertEqual(res["active_progress_count"], 3)
            self.assertEqual(res["worker_demand_count"], 2)

    def test_cross_caller_parity_dag_kernel_and_sentinel(self):
        from task.dag_kernel import _has_unhandled_halt_or_deadlock, _is_queue_stalled, mission_from_dict
        from task.sentinel import _effective_runnable_demand, detect_concurrency_starvation, is_mission_runnable_now

        now_ts = 1_800_000_000.0
        future_iso = _iso_from_ts(now_ts + 3600)
        raw = [
            {"id": "V1", "status": "VERIFY_PENDING", "repo": "~/r1"},
            {"id": "P_WAIT", "status": "PENDING", "depends_on": ["V1"], "repo": "~/r2"},
            {"id": "S1", "status": "PENDING", "run_at": future_iso, "repo": "~/r3"},
            {"id": "S2", "status": "PENDING", "depends_on": ["S1"], "repo": "~/r4"},
        ]
        nodes = [mission_from_dict(m) for m in raw]

        # dag_kernel: VERIFY_PENDING counts as active progress -> not stalled, no deadlock
        self.assertFalse(_is_queue_stalled(nodes, [], [], active_count=0, now_ts=now_ts))
        self.assertFalse(_has_unhandled_halt_or_deadlock(nodes, {"now_ts": now_ts}, active=0, pending=3))

        # sentinel: VERIFY_PENDING and transitive scheduled_wait do NOT inflate worker starvation
        self.assertTrue(is_mission_runnable_now(raw[0], set(), now_ts=now_ts))
        self.assertFalse(is_mission_runnable_now(raw[2], set(), now_ts=now_ts))
        eff = _effective_runnable_demand(raw, [], raw_demand=4, now_ts=now_ts)
        self.assertEqual(eff, 0)
        self.assertIsNone(detect_concurrency_starvation([{"runnable_demand": 2, "running": 0}], eff, 0, min_ticks=2))

    def test_classify_pipeline_progress_expands_human_blocked_transitively(self):
        from task.dag_kernel import WakeTrigger, _deadlock_mission_ids, mission_from_dict, plan_dispatch
        from task.invariants import classify_pipeline_progress

        now_ts = 1_800_000_000.0
        raw_missions = [
            {"id": "MM-FACTORY-REGISTRY-01", "status": "PARKED_NEEDS_DECISION", "halt_reason": "NEEDS_MERGE", "repo": "~/r1"},
            {"id": "MM-SCALE-01", "status": "PENDING", "depends_on": ["MM-FACTORY-REGISTRY-01"], "repo": "~/r1"},
            {"id": "MM-SCALE-02", "status": "PENDING", "depends_on": ["MM-SCALE-01"], "repo": "~/r1"},
            {"id": "MM-SCALE-03", "status": "PENDING", "depends_on": ["MM-SCALE-02"], "repo": "~/r1"},
            {"id": "AUTH-ROOT", "status": "HALTED", "halt_reason": "AUTH_REQUIRED", "repo": "~/r2"},
            {"id": "AUTH-CHILD", "status": "PENDING", "depends_on": ["AUTH-ROOT"], "repo": "~/r2"},
            {"id": "CI-ROOT", "status": "HALTED", "halt_reason": "CI_FAILURE_ESCALATED", "repo": "~/r3"},
            {"id": "CI-CHILD", "status": "PENDING", "depends_on": ["CI-ROOT"], "repo": "~/r3"},
            {"id": "CI-GRANDCHILD", "status": "PENDING", "depends_on": ["CI-CHILD"], "repo": "~/r3"},
            {"id": "REAL-STALL", "status": "PENDING", "depends_on": ["MISSING-DEP"], "repo": "~/r4"},
        ]
        res = classify_pipeline_progress(raw_missions, now_ts=now_ts)
        expected_blocked = [
            "AUTH-CHILD", "AUTH-ROOT", "CI-CHILD", "CI-GRANDCHILD", "CI-ROOT",
            "MM-FACTORY-REGISTRY-01", "MM-SCALE-01", "MM-SCALE-02", "MM-SCALE-03",
        ]
        self.assertEqual(res["human_blocked"], expected_blocked)
        self.assertEqual(res["actionable_pending"], ["REAL-STALL"])

        nodes = [mission_from_dict(m) for m in raw_missions]
        self.assertEqual(
            _deadlock_mission_ids(nodes, (), {}, stalled_queue=True, now_ts=now_ts),
            ("REAL-STALL",),
        )
        # Without REAL-STALL, queue is entirely human-blocked -> no DEADLOCK_EXCEPTION wake.
        only_blocked = [m for m in nodes if m.id != "REAL-STALL"]
        self.assertEqual(_deadlock_mission_ids(only_blocked, (), {}, stalled_queue=True, now_ts=now_ts), ())
        plan = plan_dispatch(only_blocked, [], now_ts=now_ts)
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})
