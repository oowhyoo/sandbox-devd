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


if __name__ == "__main__":
    unittest.main()
