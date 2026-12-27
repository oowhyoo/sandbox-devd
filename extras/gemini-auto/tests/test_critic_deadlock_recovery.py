import json
import pathlib
import tempfile
import unittest

from task.meta_audit import META_STATE_FILE, _critic_dedup_hit, _record_critic_dispatch
from task.sentinel import detect_stalled_verify_pending, evaluate_l05_sentinel
from task.store import TaskStore


class CriticDeadlockRecoveryTests(unittest.TestCase):
    def test_released_critic_retries_after_cooldown_up_to_cap(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            rec = store.create_task({"task_id": "t_c1", "status": "ACTIVE", "role": "critic", "account": "pro"})
            spath = root / META_STATE_FILE
            _record_critic_dispatch(spath, "M-1:1:verify_pending", {"task_id": rec["task_id"], "ts": 1000})

            # While ACTIVE, dedup blocks even past cooldown
            self.assertIsNotNone(_critic_dedup_hit(spath, "M-1:1:verify_pending", False, now_ts=2000))

            # Once RELEASED, within 120s cooldown still blocks
            store.update_task("t_c1", lambda r: r.update({"status": "RELEASED"}))
            self.assertIsNotNone(_critic_dedup_hit(spath, "M-1:1:verify_pending", False, now_ts=1050))

            # Past 120s cooldown, retry is allowed
            self.assertIsNone(_critic_dedup_hit(spath, "M-1:1:verify_pending", False, now_ts=1200))

            # After 3 total dispatches, cap blocks further retries
            _record_critic_dispatch(spath, "M-1:1:verify_pending", {"task_id": "t_c1", "ts": 1200})
            _record_critic_dispatch(spath, "M-1:1:verify_pending", {"task_id": "t_c1", "ts": 1400})
            self.assertIsNotNone(_critic_dedup_hit(spath, "M-1:1:verify_pending", False, now_ts=2000))

    def test_sentinel_flags_stalled_verify_pending_without_active_critic(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / META_STATE_FILE).write_text(
                json.dumps({"critic_history": {"M-1:1:verify_pending": {"task_id": "t_dead", "ts": 1000}}}),
                encoding="utf-8",
            )
            missions = [{"id": "M-1", "status": "VERIFY_PENDING", "attempts": 1}]

            # Active critic -> no finding
            active_tasks = [{"task_id": "t_dead", "status": "ACTIVE"}]
            self.assertIsNone(detect_stalled_verify_pending(root, missions, active_tasks, now_ts=3000))

            # Released critic stalled >= 900s -> triggers L0.5 sentinel
            dead_tasks = [{"task_id": "t_dead", "status": "RELEASED"}]
            res = evaluate_l05_sentinel(
                root,
                ctx={"missions": missions, "tasks": dead_tasks, "recent_rows": [], "now_ts": 2500},
            )
            self.assertTrue(res["triggered"])
            self.assertEqual(res["trigger_reason"], "l05_sentinel:verify_pending_critic_deadlock")
            self.assertEqual(res["findings"][0]["mission_ids"], ["M-1"])

    def test_post_repair_completed_at_resets_critic_dedup_budget(self):
        from task.critic_fanout import _critic_dedup_key

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            store.create_task({"task_id": "t_c1", "status": "RELEASED", "role": "critic", "account": "pro"})
            spath = root / META_STATE_FILE

            pre_repair = {"id": "M-REP", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": "2026-12-27T01:00:00Z"}
            key1 = _critic_dedup_key(pre_repair)
            self.assertIn("2026-12-27T01:00:00Z", key1)
            for ts in (1000, 1200, 1400):
                _record_critic_dispatch(spath, key1, {"task_id": "t_c1", "ts": ts})
            hit = _critic_dedup_hit(spath, key1, False, now_ts=2000)
            self.assertIsNotNone(hit)
            self.assertTrue(hit.get("exhausted"))

            # Post-repair gtask mission done updates completed_at -> fresh dedup key and budget
            post_repair = {**pre_repair, "completed_at": "2026-12-27T02:00:00Z"}
            key2 = _critic_dedup_key(post_repair)
            self.assertNotEqual(key1, key2)
            self.assertIsNone(_critic_dedup_hit(spath, key2, False, now_ts=2000))

    def test_exhausted_critic_unhandled_in_wakes_halts_card_and_excludes_runnable_demand(self):
        from task.critic_fanout import _critic_dedup_key, dispatch_critic_fanout, filter_wakes_for_critics
        from task.dag_kernel import AccountBudget, MissionNode, WakeTrigger, evaluate_wake_triggers
        from task.dispatcher import DispatcherConfig
        from task.mission import read_missions
        from task.sentinel import is_mission_runnable_now

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            store.create_task({"task_id": "t_dead", "status": "RELEASED", "role": "critic", "account": "pro"})
            mission = {
                "id": "M-EXH",
                "status": "VERIFY_PENDING",
                "attempts": 1,
                "worktree_path": "/tmp/wt/m-exh",
                "completed_at": "2026-12-27T01:00:00Z",
            }
            (root / "missions.json").write_text(json.dumps({"missions": [mission]}), encoding="utf-8")
            spath = root / META_STATE_FILE
            key = _critic_dedup_key(mission)
            for ts in (1000, 1200, 1400):
                _record_critic_dispatch(spath, key, {"task_id": "t_dead", "ts": ts})

            accounts = [AccountBudget(name="pro", active_leases=0, max_leases=5)]
            critics_out = dispatch_critic_fanout(store, [mission], accounts, DispatcherConfig(target_concurrency=2))
            self.assertEqual(len(critics_out), 1)
            self.assertEqual(critics_out[0]["reason"], "critic_exhausted")
            self.assertTrue(critics_out[0].get("exhausted"))
            self.assertTrue(critics_out[0].get("halted"))

            # filter_wakes_for_critics must NOT swallow exhausted dead critics as handled
            nodes = [MissionNode(id="M-EXH", status="VERIFY_PENDING", worktree="/tmp/wt/m-exh")]
            wakes = evaluate_wake_triggers(nodes, (), {})
            filtered = filter_wakes_for_critics(wakes, critics_out, missions=[mission])
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0].trigger, WakeTrigger.ANTI_LAZINESS_VERIFICATION)
            self.assertEqual(filtered[0].mission_ids, ("M-EXH",))

            # Card transitioned to bounded HALTED / critic_exhausted and excluded from runnable_demand
            saved = read_missions(root / "missions.json")["missions"][0]
            self.assertEqual(saved["status"], "HALTED")
            self.assertEqual(saved["halt_reason"], "critic_exhausted")
            self.assertFalse(is_mission_runnable_now(saved, set()))
            self.assertFalse(is_mission_runnable_now({**mission, "halt_reason": "critic_exhausted"}, set()))

    def test_post_repair_clears_stale_last_halt_reason_and_restores_runnable_demand(self):
        from task.critic_fanout import _critic_dedup_key, dispatch_critic_fanout
        from task.dag_kernel import AccountBudget
        from task.dispatcher import DispatcherConfig, _transition_completed_mission
        from task.meta_audit import trigger_critic
        from task.mission import _apply_integration_outcome, read_missions
        from task.sentinel import is_mission_runnable_now

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            store.create_task({"task_id": "t_dead", "status": "RELEASED", "role": "critic", "account": "pro"})
            mission = {
                "id": "M-RECOVER",
                "status": "VERIFY_PENDING",
                "attempts": 1,
                "worktree_path": "/tmp/wt/m-recover",
                "worktree_branch": "mission/m-recover",
                "completed_at": "2026-12-27T01:00:00Z",
            }
            (root / "missions.json").write_text(json.dumps({"missions": [mission]}), encoding="utf-8")
            spath = root / META_STATE_FILE
            key = _critic_dedup_key(mission)
            for ts in (1000, 1200, 1400):
                _record_critic_dispatch(spath, key, {"task_id": "t_dead", "ts": ts})

            # trigger_critic aligns reason/exhausted with critic_fanout on exhausted prior
            direct = trigger_critic(store, dict(mission), opts={"now_ts": 2000})
            self.assertTrue(direct["skipped"])
            self.assertEqual(direct["reason"], "critic_exhausted")
            self.assertTrue(direct.get("exhausted"))

            # Fanout halts the exhausted card with critic_exhausted + halt_reason + last_halt_reason
            accounts = [AccountBudget(name="pro", active_leases=0, max_leases=5)]
            dispatch_critic_fanout(store, [mission], accounts, DispatcherConfig(target_concurrency=2))
            halted = read_missions(root / "missions.json")["missions"][0]
            self.assertEqual(halted["status"], "HALTED")
            self.assertEqual(halted["last_halt_reason"], "critic_exhausted")
            self.assertFalse(is_mission_runnable_now(halted, set()))

            # Post-repair _apply_integration_outcome clears stale critic_exhausted markers including last_halt_reason
            repaired_done = dict(halted)
            _apply_integration_outcome(repaired_done, "post-repair done", verified=False, now="2026-12-27T02:00:00Z", root=root)
            self.assertEqual(repaired_done["status"], "VERIFY_PENDING")
            self.assertNotIn("critic_exhausted", repaired_done)
            self.assertNotIn("halt_reason", repaired_done)
            self.assertNotIn("last_halt_reason", repaired_done)
            self.assertTrue(is_mission_runnable_now(repaired_done, set()))

            # Dispatcher TURN_COMPLETED transition also clears stale critic_exhausted markers
            repaired_turn = dict(halted)
            _transition_completed_mission(store, repaired_turn, "t_worker", DispatcherConfig(dry_run=True), lambda *a, **k: None)
            self.assertEqual(repaired_turn["status"], "VERIFY_PENDING")
            self.assertNotIn("last_halt_reason", repaired_turn)
            self.assertTrue(is_mission_runnable_now(repaired_turn, set()))


if __name__ == "__main__":
    unittest.main()
