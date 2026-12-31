import datetime
import json
import pathlib
import tempfile
import unittest

from task.reports import (
    DEFAULT_META_AUDIT_ARCHIVE_FILE,
    DEFAULT_META_AUDIT_FILE,
    meta_audit_report_path,
    rotate_meta_audit_report,
)
from unittest import mock

from task.lease_gc import reconcile_live_leases
from task.patrol import cmd_patrol
from task.store import (
    DEFAULT_TASKS_ARCHIVE_FILE,
    DEFAULT_TERMINAL_KEEP,
    DEFAULT_TERMINAL_MAX_KEEP,
    TaskStore,
)


def _iso_days_ago(days: float, base_ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(base_ts - days * 86400, tz=datetime.timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TestNornSlim01(unittest.TestCase):
    def test_compact_tasks_preserves_active_and_recent_terminal(self):
        base_ts = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            tasks = {}
            # 3 active tasks that are very old (must NEVER be archived)
            for i in range(3):
                ts = _iso_days_ago(30 + i, base_ts)
                tid = f"t_active_{i}"
                tasks[tid] = {"task_id": tid, "status": "ACTIVE", "created_at": ts, "updated_at": ts}
            # 205 old terminal tasks (> 7 days old) -> 200 kept, 5 archived
            for i in range(DEFAULT_TERMINAL_KEEP + 5):
                ts = _iso_days_ago(10 + i * 0.01, base_ts)
                tid = f"t_old_done_{i:03d}"
                tasks[tid] = {"task_id": tid, "status": "DONE", "created_at": ts, "updated_at": ts}
            # 10 young terminal tasks (<= 7 days old) -> all kept even beyond 200
            for i in range(10):
                ts = _iso_days_ago(1 + i * 0.1, base_ts)
                tid = f"t_young_rel_{i:02d}"
                tasks[tid] = {"task_id": tid, "status": "RELEASED", "created_at": ts, "updated_at": ts}

            store.tasks_path.write_text(json.dumps({"version": 1, "tasks": tasks}), encoding="utf-8")

            res1 = store.compact_tasks(now_ts=base_ts)
            self.assertEqual(res1["archived_count"], 15)
            after1 = store.load()["tasks"]
            self.assertEqual(len(after1), 3 + DEFAULT_TERMINAL_KEEP)
            for i in range(3):
                self.assertIn(f"t_active_{i}", after1)
            for i in range(10):
                self.assertIn(f"t_young_rel_{i:02d}", after1)

            archive_path = root / DEFAULT_TASKS_ARCHIVE_FILE
            self.assertTrue(archive_path.exists())
            archived_lines = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(archived_lines), 15)

            # Idempotency: running again archives nothing and does not duplicate archive rows
            res2 = store.compact_tasks(now_ts=base_ts)
            self.assertEqual(res2["archived_count"], 0)
            archived_lines2 = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(archived_lines2), 15)

    def test_rotate_meta_audit_report_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rpath = meta_audit_report_path(root)
            rpath.parent.mkdir(parents=True, exist_ok=True)
            header = "# Meta-System Audit Log\n\n"
            sections = [
                f"## Run #{i} — 2026-12-20T00:00Z (`trigger=test`)\n" + ("- bullet line padding " * 25 + "\n") * 8
                for i in range(1, 31)
            ]
            rpath.write_text(header + "\n".join(sections), encoding="utf-8")
            self.assertGreater(rpath.stat().st_size, 128 * 1024)

            res1 = rotate_meta_audit_report(root, max_bytes=128 * 1024, keep_runs=20)
            self.assertTrue(res1["rotated"])
            self.assertEqual(res1["archived_runs"], 10)
            self.assertEqual(res1["kept_runs"], 20)

            kept_text = rpath.read_text(encoding="utf-8")
            self.assertTrue(kept_text.startswith("# Meta-System Audit Log"))
            self.assertIn("## Run #11", kept_text)
            self.assertIn("## Run #30", kept_text)
            self.assertNotIn("## Run #10 ", kept_text)

            apath = rpath.with_name(DEFAULT_META_AUDIT_ARCHIVE_FILE)
            self.assertTrue(apath.exists())
            arch_text = apath.read_text(encoding="utf-8")
            self.assertIn("## Run #1 ", arch_text)
            self.assertIn("## Run #10 ", arch_text)
            self.assertNotIn("## Run #11 ", arch_text)

            # Idempotency: second call is a no-op
            res2 = rotate_meta_audit_report(root, max_bytes=128 * 1024, keep_runs=20)
            self.assertFalse(res2["rotated"])
            self.assertEqual(res2["archived_runs"], 0)
            self.assertEqual(apath.read_text(encoding="utf-8"), arch_text)

    def test_compact_tasks_hard_caps_terminal_entries_regardless_of_age(self):
        base_ts = 1_800_000_000.0
        self.assertEqual(DEFAULT_TERMINAL_MAX_KEEP, 500)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            tasks = {}
            for i in range(3):
                ts = _iso_days_ago(60 + i, base_ts)
                tid = f"t_active_{i}"
                tasks[tid] = {"task_id": tid, "status": "ACTIVE", "created_at": ts, "updated_at": ts}
            excess = 50
            for i in range(DEFAULT_TERMINAL_MAX_KEEP + excess):
                ts = _iso_days_ago(0.001 * (i + 1), base_ts)
                tid = f"t_rel_{i:04d}"
                tasks[tid] = {"task_id": tid, "status": "RELEASED", "created_at": ts, "updated_at": ts}
            store.tasks_path.write_text(json.dumps({"version": 1, "tasks": tasks}), encoding="utf-8")

            res1 = store.compact_tasks(now_ts=base_ts)
            self.assertEqual(res1["archived_count"], excess)
            after1 = store.load()["tasks"]
            self.assertEqual(len(after1), 3 + DEFAULT_TERMINAL_MAX_KEEP)
            for i in range(3):
                self.assertIn(f"t_active_{i}", after1)
            for i in range(DEFAULT_TERMINAL_MAX_KEEP):
                self.assertIn(f"t_rel_{i:04d}", after1)
            for i in range(DEFAULT_TERMINAL_MAX_KEEP, DEFAULT_TERMINAL_MAX_KEEP + excess):
                self.assertNotIn(f"t_rel_{i:04d}", after1)

            archive_path = root / DEFAULT_TASKS_ARCHIVE_FILE
            archived_lines = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(archived_lines), excess)

            res2 = store.compact_tasks(now_ts=base_ts)
            self.assertEqual(res2["archived_count"], 0)

    def test_patrol_runs_compaction_and_rotation_at_most_once_per_cycle(self):
        import contextlib

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)

            def _nested_supervision(st, cfg, state, client_factory):
                reconcile_live_leases(st, client_factory=client_factory)
                return None, None, None, None, None, None, state[6]

            patches = [
                mock.patch("task.patrol.list_account_snapshots", return_value=[]),
                mock.patch("task.lease_gc.list_accounts", return_value=[]),
                mock.patch("task.patrol.reconcile_challenge_vnc", return_value={"by_account": {}, "needs_human_action": False, "actions": []}),
                mock.patch("task.patrol._check_sandbox_health", return_value=[]),
                mock.patch("task.patrol._check_mission_repos", return_value=([], [])),
                mock.patch("task.patrol.poll_post_push_ci", return_value={"anomalies": []}),
                mock.patch("task.patrol._refresh_guards_and_usage", return_value=[]),
                mock.patch("task.patrol.cmd_prune", return_value={"reclaimed_ids": []}),
                mock.patch("task.patrol._cleanup_terminal_worktrees", return_value=[]),
                mock.patch("task.patrol.run_memory_maintenance", return_value={"prune": {"pruned_ids": []}}),
                mock.patch("task.patrol.get_memory_summary", return_value={}),
                mock.patch("task.patrol.process_spool_inbox", return_value={}),
                mock.patch("task.patrol.run_patrol_orphan_reconciler", return_value={}),
                mock.patch("task.patrol.run_idle_parity_gate", return_value={}),
                mock.patch("task.patrol.auto_sync_idle_sandboxes", return_value={}),
                mock.patch("task.patrol.wake_dormant_sandboxes", return_value=[]),
                mock.patch("task.patrol.write_snapshot_file"),
                mock.patch("task.patrol._run_patrol_supervision", side_effect=_nested_supervision),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                spy_compact = stack.enter_context(mock.patch.object(store, "compact_tasks", wraps=store.compact_tasks))
                spy_rotate = stack.enter_context(mock.patch("task.lease_gc.rotate_meta_audit_report", wraps=rotate_meta_audit_report))
                cmd_patrol(store, opts={"supervise": True}, client_factory=mock.MagicMock())
                self.assertEqual(spy_compact.call_count, 1)
                self.assertEqual(spy_rotate.call_count, 1)

                # Standalone reconcile_live_leases() outside patrol still runs compaction/rotation
                reconcile_live_leases(store, client_factory=mock.MagicMock())
                self.assertEqual(spy_compact.call_count, 2)
                self.assertEqual(spy_rotate.call_count, 2)


if __name__ == "__main__":
    unittest.main()
