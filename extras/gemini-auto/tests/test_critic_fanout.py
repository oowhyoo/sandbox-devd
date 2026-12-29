import json
import pathlib
import tempfile
import unittest

from task.critic_fanout import (
    _critic_dedup_key,
    dispatch_critic_fanout,
    filter_wakes_for_critics,
    is_isolated_verify_pending,
    plan_critic_fanout,
)
from task.dag_kernel import AccountBudget, MissionNode, WakeTrigger, evaluate_wake_triggers
from task.dispatcher import DispatcherConfig
from task.meta_audit import META_STATE_FILE, _record_critic_dispatch
from task.mission import read_missions
from task.store import write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root


class CriticFanoutReadOnlyTests(unittest.TestCase):
    def test_is_isolated_verify_pending_accepts_read_only_without_worktree(self):
        ro_vp = {
            "id": "NORN-DRIFT-PATROL",
            "status": "VERIFY_PENDING",
            "read_only": True,
            "attempts": 1,
        }
        self.assertTrue(is_isolated_verify_pending(ro_vp))

        # Non-read_only without worktree must still be rejected
        non_ro_vp = {
            "id": "SHARED-VP",
            "status": "VERIFY_PENDING",
            "read_only": False,
            "attempts": 1,
        }
        self.assertFalse(is_isolated_verify_pending(non_ro_vp))

        # Non-VERIFY_PENDING read_only mission must be rejected
        self.assertFalse(is_isolated_verify_pending({**ro_vp, "status": "PENDING"}))

        # critic_skip=True read_only mission must be rejected
        self.assertFalse(is_isolated_verify_pending({**ro_vp, "critic_skip": True}))

    def test_read_only_verify_pending_dispatches_fanout_and_filters_wake(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            mission = {
                "id": "NORN-DRIFT-PATROL",
                "status": "VERIFY_PENDING",
                "read_only": True,
                "attempts": 1,
                "completed_at": "2026-12-28T01:00:00Z",
            }
            write_json_atomic(root / "missions.json", {"missions": [mission]})

            accounts = [AccountBudget(name="pro", active_leases=0, max_leases=5)]
            planned = plan_critic_fanout([mission], accounts)
            self.assertEqual(len(planned), 1)
            self.assertFalse(planned[0]["skipped"])
            self.assertEqual(planned[0]["mission_id"], "NORN-DRIFT-PATROL")
            self.assertEqual(planned[0]["worktree_path"], "")
            self.assertEqual(planned[0]["model"], "helium")

            out = dispatch_critic_fanout(
                store,
                [mission],
                accounts,
                DispatcherConfig(target_concurrency=2),
                client_factory=factory,
            )
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["triggered"])
            self.assertFalse(out[0]["skipped"])
            self.assertEqual(out[0]["mission_id"], "NORN-DRIFT-PATROL")

            # critic_history recorded under dedup key
            state_doc = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertIn(_critic_dedup_key(mission), state_doc.get("critic_history", {}))

            # ANTI_LAZINESS_VERIFICATION wake is swallowed as handled
            nodes = [MissionNode(id="NORN-DRIFT-PATROL", status="VERIFY_PENDING", read_only=True)]
            wakes = evaluate_wake_triggers(nodes, (), {})
            filtered = filter_wakes_for_critics(wakes, out, missions=[mission])
            self.assertEqual(filtered, [])

    def test_read_only_verify_pending_retries_after_dead_critic_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            store.create_task({"task_id": "t_dead_1", "status": "RELEASED", "role": "critic", "account": "pro"})
            mission = {
                "id": "NORN-DRIFT-PATROL",
                "status": "VERIFY_PENDING",
                "read_only": True,
                "attempts": 1,
                "completed_at": "2026-12-28T01:00:00Z",
            }
            write_json_atomic(root / "missions.json", {"missions": [mission]})
            spath = root / META_STATE_FILE
            _record_critic_dispatch(spath, _critic_dedup_key(mission), {"task_id": "t_dead_1", "ts": 1000})

            accounts = [AccountBudget(name="pro", active_leases=0, max_leases=5)]
            out = dispatch_critic_fanout(
                store,
                [mission],
                accounts,
                DispatcherConfig(target_concurrency=2),
                client_factory=factory,
            )
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["triggered"])
            self.assertFalse(out[0]["skipped"])
            self.assertNotEqual(out[0]["task_id"], "t_dead_1")

    def test_read_only_verify_pending_exhausts_and_halts_after_cap(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            store.create_task({"task_id": "t_dead", "status": "RELEASED", "role": "critic", "account": "pro"})
            mission = {
                "id": "NORN-DRIFT-PATROL",
                "status": "VERIFY_PENDING",
                "read_only": True,
                "attempts": 1,
                "completed_at": "2026-12-28T01:00:00Z",
            }
            write_json_atomic(root / "missions.json", {"missions": [mission]})
            spath = root / META_STATE_FILE
            key = _critic_dedup_key(mission)
            for ts in (1000, 1200, 1400):
                _record_critic_dispatch(spath, key, {"task_id": "t_dead", "ts": ts})

            accounts = [AccountBudget(name="pro", active_leases=0, max_leases=5)]
            out = dispatch_critic_fanout(
                store,
                [mission],
                accounts,
                DispatcherConfig(target_concurrency=2),
                client_factory=factory,
            )
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["skipped"])
            self.assertEqual(out[0]["reason"], "critic_exhausted")
            self.assertTrue(out[0].get("exhausted"))
            self.assertTrue(out[0].get("halted"))

            saved = read_missions(root / "missions.json")["missions"][0]
            self.assertEqual(saved["status"], "HALTED")
            self.assertEqual(saved["halt_reason"], "critic_exhausted")

            nodes = [MissionNode(id="NORN-DRIFT-PATROL", status="VERIFY_PENDING", read_only=True)]
            wakes = evaluate_wake_triggers(nodes, (), {})
            filtered = filter_wakes_for_critics(wakes, out, missions=[mission])
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0].trigger, WakeTrigger.ANTI_LAZINESS_VERIFICATION)
            self.assertEqual(filtered[0].mission_ids, ("NORN-DRIFT-PATROL",))


if __name__ == "__main__":
    unittest.main()
