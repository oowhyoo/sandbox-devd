import json
import pathlib
import tempfile
import threading
import time
import unittest

from history.store import HistoryStore
from task.sentinel import (
    _effective_runnable_demand,
    evaluate_l05_sentinel,
    is_mission_runnable_now,
)
from task.service import DEFAULT_EXPORT_LOCK_WAIT_SEC, cmd_export
from task.store import TaskError, TaskStore, parse_iso_ts


class _FakeHistoryClient:
    def __init__(self, payload: dict, fail_if_called: bool = False):
        self._payload = payload
        self._fail_if_called = fail_if_called
        self.calls = 0

    def export_chat(self, chat_id: str, timeout_ms: int = 15000, scroll_timeout_ms: int = 360000):
        self.calls += 1
        if self._fail_if_called:
            raise AssertionError(f"export_chat should not have been called for {chat_id}")
        return 200, self._payload


class TestNorn45SentinelVerifyPendingSplitScale(unittest.TestCase):
    def test_verify_pending_does_not_inflate_worker_concurrency_starvation(self):
        recent_rows = [
            {"runnable_demand": 2, "running": 1},
            {"runnable_demand": 2, "running": 1},
        ]
        missions = [
            {"id": "M-RUN", "status": "IN_PROGRESS", "repo": "~/r1"},
            {"id": "M-VP1", "status": "VERIFY_PENDING", "repo": "~/r2", "completed_at": "2026-12-27T20:00:00Z"},
            {"id": "M-VP2", "status": "VERIFY_PENDING", "repo": "~/r3", "completed_at": "2026-12-27T20:00:00Z"},
        ]
        # VERIFY_PENDING remains runnable for dormant-wake / Critic demand semantics
        self.assertTrue(is_mission_runnable_now(missions[1], set()))

        # Worker concurrency_starvation demand must exclude VERIFY_PENDING -> eff == 1
        self.assertEqual(_effective_runnable_demand(missions, [], raw_demand=3), 1)

        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                ctx={
                    "missions": missions,
                    "recent_rows": recent_rows,
                    "runnable_demand": 3,
                    "current_running": 1,
                    "now_ts": parse_iso_ts("2026-12-27T20:05:00Z"),
                },
            )
            self.assertNotIn("concurrency_starvation", res["reasons"])
            self.assertFalse(res["triggered"])

            # Once VERIFY_PENDING stalls >=15m, detect_stalled_verify_pending owns it (not concurrency_starvation)
            res_stalled = evaluate_l05_sentinel(
                pathlib.Path(td),
                ctx={
                    "missions": missions,
                    "recent_rows": recent_rows,
                    "runnable_demand": 3,
                    "current_running": 1,
                    "now_ts": parse_iso_ts("2026-12-27T20:20:00Z"),
                },
            )
            self.assertNotIn("concurrency_starvation", res_stalled["reasons"])
            self.assertEqual(res_stalled["reasons"], ["verify_pending_critic_deadlock"])

    def test_genuine_worker_starvation_with_ready_pending_still_triggers(self):
        recent_rows = [
            {"runnable_demand": 2, "running": 1},
            {"runnable_demand": 2, "running": 1},
        ]
        missions_two_pending = [
            {"id": "M-P1", "status": "PENDING", "repo": "~/r1"},
            {"id": "M-P2", "status": "PENDING", "repo": "~/r2"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                ctx={
                    "missions": missions_two_pending,
                    "recent_rows": recent_rows,
                    "runnable_demand": 2,
                    "current_running": 1,
                },
            )
            self.assertTrue(res["triggered"])
            self.assertIn("concurrency_starvation", res["reasons"])
            self.assertEqual(res["trigger_reason"], "l05_sentinel:concurrency_starvation")

        # 1 IN_PROGRESS + 1 ready PENDING with running=1 is also genuine worker starvation
        missions_mixed = [
            {"id": "M-RUN", "status": "IN_PROGRESS", "repo": "~/r1"},
            {"id": "M-P1", "status": "PENDING", "repo": "~/r2"},
            {"id": "M-VP1", "status": "VERIFY_PENDING", "repo": "~/r3"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res_mixed = evaluate_l05_sentinel(
                pathlib.Path(td),
                ctx={
                    "missions": missions_mixed,
                    "recent_rows": recent_rows,
                    "runnable_demand": 3,
                    "current_running": 1,
                },
            )
            self.assertTrue(res_mixed["triggered"])
            self.assertIn("concurrency_starvation", res_mixed["reasons"])


class TestNorn45GtaskExportHistoryLock(unittest.TestCase):
    def _seed_account(self, root: pathlib.Path, name: str = "pro") -> None:
        (root / "accounts" / name / "state").mkdir(parents=True, exist_ok=True)
        (root / "accounts" / name / "account.json").write_text(
            json.dumps({"name": name, "vnc_port": 6081}), encoding="utf-8"
        )
        (root / "config.json").write_text(
            json.dumps({"default_account": name, "accounts": {name: {"vnc_port": 6081}}}),
            encoding="utf-8",
        )

    def test_gtask_export_skips_already_exported_chat_before_acquiring_lock(self):
        self.assertEqual(DEFAULT_EXPORT_LOCK_WAIT_SEC, 15.0)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            cid = "abcdef0123456789"
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_001",
                "chat_url": f"https://gemini.google.com/app/{cid}",
                "status": "ACTIVE",
            })
            hstore = HistoryStore(root / "accounts" / "pro" / "history")
            hstore.save_exported_chat({
                "chat_id": cid,
                "title": "Already exported",
                "turns": [{"turn_index": 0, "role": "user", "markdown": "hi"}],
                "complete": True,
            })

            fake_client = _FakeHistoryClient({}, fail_if_called=True)
            with hstore.lock():
                res = cmd_export(
                    store,
                    rec["task_id"],
                    opts={"delay_range": "0,0", "lock_wait_sec": 0.2},
                    history_client_factory=lambda *a: fake_client,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["skipped"], [cid])
            self.assertEqual(res["exported"], [])
            self.assertEqual(res["failed"], [])
            self.assertEqual(res["exported_files"], [str(hstore.chat_paths(cid)[1])])
            self.assertEqual(fake_client.calls, 0)

    def test_gtask_export_waits_boundedly_on_history_lock_contention(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            cid = "1122334455667788"
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_002",
                "chat_url": f"https://gemini.google.com/app/{cid}",
                "status": "ACTIVE",
            })
            hstore = HistoryStore(root / "accounts" / "pro" / "history")
            payload = {
                "ok": True,
                "chat": {
                    "chat_id": cid,
                    "title": "Concurrent export",
                    "turns": [{"turn_index": 0, "role": "user", "markdown": "hello"}],
                    "complete": True,
                },
            }

            acquired = threading.Event()

            def _hold_lock():
                with hstore.lock():
                    acquired.set()
                    time.sleep(0.25)

            holder = threading.Thread(target=_hold_lock)
            holder.start()
            self.assertTrue(acquired.wait(timeout=2.0))
            t0 = time.monotonic()
            res = cmd_export(
                store,
                rec["task_id"],
                opts={"delay_range": "0,0", "lock_wait_sec": 2.0},
                history_client_factory=lambda *a: _FakeHistoryClient(payload),
            )
            dt = time.monotonic() - t0
            holder.join(timeout=2.0)

            self.assertTrue(res["ok"])
            self.assertEqual(res["exported"], [cid])
            self.assertEqual(res["failed"], [])
            self.assertEqual(res["exported_files"], [str(hstore.chat_paths(cid)[1])])
            self.assertGreaterEqual(dt, 0.15)

    def test_gtask_export_raises_locked_after_bounded_wait_and_force_does_not_skip(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            cid = "9988776655443322"
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_003",
                "chat_url": f"https://gemini.google.com/app/{cid}",
                "status": "ACTIVE",
            })
            hstore = HistoryStore(root / "accounts" / "pro" / "history")
            hstore.save_exported_chat({
                "chat_id": cid,
                "title": "Existing chat",
                "turns": [{"turn_index": 0, "role": "user", "markdown": "hi"}],
                "complete": True,
            })

            with hstore.lock():
                t0 = time.monotonic()
                with self.assertRaises(TaskError) as ctx:
                    cmd_export(
                        store,
                        rec["task_id"],
                        opts={"delay_range": "0,0", "force": True, "lock_wait_sec": 0.2},
                        history_client_factory=lambda *a: _FakeHistoryClient({}, fail_if_called=True),
                    )
                dt = time.monotonic() - t0
            self.assertEqual(ctx.exception.code, "ERR_HISTORY_LOCKED")
            self.assertGreaterEqual(dt, 0.15)
            self.assertLess(dt, 1.5)


if __name__ == "__main__":
    unittest.main()
