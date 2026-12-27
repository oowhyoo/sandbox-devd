import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from task.board import cmd_board, format_board_text
from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    WakeTrigger,
    evaluate_commander_wake_gate,
    mission_from_dict,
    plan_dispatch,
    resolve_ready_missions,
)
from task.dispatcher import detect_dispatcher_stale_anomaly
from task.meta_audit import _count_mission_demand, compute_system_efficiency_metrics
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, cmd_mission, read_missions
from task.schedule import compute_next_run_at, is_time_deferred, normalize_recur, normalize_run_at
from task.snapshot import cmd_snapshot, format_snapshot_text
from task.store import TaskStore


def _ts(iso_str: str) -> float:
    return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()


class ScheduleHelpersTest(unittest.TestCase):
    def test_run_at_normalization_and_validation(self):
        self.assertEqual(normalize_run_at("2026-12-28T09:00:00Z"), "2026-12-28T09:00:00Z")
        self.assertEqual(normalize_run_at("2026-12-28T09:00:00+00:00"), "2026-12-28T09:00:00Z")
        self.assertEqual(normalize_run_at("2026-12-28T09:00:00+08:00"), "2026-12-28T09:00:00+08:00")
        self.assertEqual(normalize_run_at(""), "")
        with self.assertRaises(ValueError):
            normalize_run_at("2026-12-28T09:00:00")
        with self.assertRaises(ValueError):
            normalize_run_at("not-a-timestamp")

    def test_is_time_deferred_boundaries(self):
        target = "2026-12-28T09:00:00Z"
        self.assertTrue(is_time_deferred(target, now_ts=_ts("2026-12-28T08:59:59Z")))
        self.assertFalse(is_time_deferred(target, now_ts=_ts("2026-12-28T09:00:00Z")))
        self.assertFalse(is_time_deferred(target, now_ts=_ts("2026-12-28T09:00:01Z")))
        self.assertFalse(is_time_deferred("", now_ts=_ts("2026-12-28T08:00:00Z")))

    def test_recur_normalization_and_next_occurrence(self):
        self.assertEqual(normalize_recur("daily@09:30"), "daily@09:30")
        self.assertEqual(normalize_recur("weekly@fri,mon@08:15"), "weekly@MON,FRI@08:15")
        self.assertEqual(normalize_recur("every:6H"), "every:6h")
        self.assertEqual(normalize_recur("every:2d"), "every:2d")
        for bad in ("daily@25:00", "weekly@FOO@09:00", "every:0h", "hourly"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_recur(bad)

        # daily preserves timezone offset and advances past anchor
        nxt_daily = compute_next_run_at(
            "daily@09:00",
            now_dt=datetime.datetime.fromisoformat("2026-12-27T09:05:00+08:00"),
            prev_run_at="2026-12-27T09:00:00+08:00",
        )
        self.assertEqual(nxt_daily, "2026-12-28T09:00:00+08:00")

        # early completion before prev_run_at still advances past prev_run_at
        nxt_early = compute_next_run_at(
            "daily@09:00",
            now_dt=datetime.datetime.fromisoformat("2026-12-27T08:30:00Z"),
            prev_run_at="2026-12-27T09:00:00Z",
        )
        self.assertEqual(nxt_early, "2026-12-28T09:00:00Z")

        # weekly@MON,FRI@09:00 from Sun 2026-12-27 -> Mon 2026-12-28
        nxt_mon = compute_next_run_at(
            "weekly@MON,FRI@09:00",
            now_dt=datetime.datetime.fromisoformat("2026-12-27T10:00:00Z"),
        )
        self.assertEqual(nxt_mon, "2026-12-28T09:00:00Z")

        # weekly@MON,FRI@09:00 from Mon 09:01 -> Fri 2027-01-01
        nxt_fri = compute_next_run_at(
            "weekly@MON,FRI@09:00",
            now_dt=datetime.datetime.fromisoformat("2026-12-28T09:01:00Z"),
        )
        self.assertEqual(nxt_fri, "2027-01-01T09:00:00Z")

        # every:6h and every:2d
        nxt_6h = compute_next_run_at(
            "every:6h",
            now_dt=datetime.datetime.fromisoformat("2026-12-27T12:00:00Z"),
        )
        self.assertEqual(nxt_6h, "2026-12-27T18:00:00Z")
        nxt_2d = compute_next_run_at(
            "every:2d",
            now_dt=datetime.datetime.fromisoformat("2026-12-27T12:00:00Z"),
        )
        self.assertEqual(nxt_2d, "2026-12-29T12:00:00Z")


class TimeGatedDagTest(unittest.TestCase):
    def test_future_run_at_deferred_without_deadlock_or_rfc_alert(self):
        future_node = mission_from_dict({
            "id": "SCHED-1",
            "priority": 10,
            "repo": "/tmp/repo-a",
            "status": "PENDING",
            "model": "helium",
            "run_at": "2026-12-28T09:00:00Z",
            "recur": "daily@09:00",
        })
        acct = AccountBudget(name="a1", running=True, auth_state="OK", current_pct=10.0, weekly_pct=10.0)
        eff = {"samples": 10, "demand_samples": 10, "demand_avg_concurrency": 0.0, "demand_idle_ratio": 1.0, "efficiency_alert": True}
        now_ts = _ts("2026-12-27T12:00:00Z")

        plan = plan_dispatch([future_node], [acct], BudgetPolicy(), efficiency=eff, now_ts=now_ts)
        self.assertEqual(plan.dispatches, ())
        self.assertEqual(len(plan.skipped), 1)
        self.assertEqual(plan.skipped[0].reason, "scheduled_wait")
        self.assertEqual(plan.skipped[0].next_refresh_at, "2026-12-28T09:00:00Z")
        # Waiting scheduled mission must NOT trigger DEADLOCK_EXCEPTION or PARADIGM_RFC_REFLECTION
        triggers = {w.trigger for w in plan.wake_events}
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, triggers)
        self.assertNotIn(WakeTrigger.PARADIGM_RFC_REFLECTION, triggers)

        cmd_triggers = evaluate_commander_wake_gate([future_node], {"now_ts": now_ts})
        self.assertNotIn("unhandled_halt_or_deadlock", cmd_triggers)

    def test_due_run_at_and_depends_on_dispatch(self):
        up_pending = mission_from_dict({"id": "UP", "status": "PENDING", "repo": "/tmp/r"})
        down = mission_from_dict({
            "id": "DOWN",
            "status": "PENDING",
            "repo": "/tmp/r",
            "depends_on": ["UP"],
            "run_at": "2026-12-28T09:00:00Z",
        })
        acct = AccountBudget(name="a1", running=True, auth_state="OK", current_pct=10.0, weekly_pct=10.0)

        # Due time, but upstream not done -> waiting_dependency
        ready1, skip1 = resolve_ready_missions([up_pending, down], now_ts=_ts("2026-12-28T09:05:00Z"))
        self.assertEqual([n.id for n in ready1], ["UP"])
        self.assertEqual({s.mission_id: s.reason for s in skip1}["DOWN"], "waiting_dependency")

        # Upstream done, but before run_at -> scheduled_wait
        up_done = mission_from_dict({"id": "UP", "status": "DONE", "repo": "/tmp/r"})
        ready2, skip2 = resolve_ready_missions([up_done, down], now_ts=_ts("2026-12-28T08:00:00Z"))
        self.assertEqual(ready2, [])
        self.assertEqual({s.mission_id: s.reason for s in skip2}["DOWN"], "scheduled_wait")

        # Upstream done AND now >= run_at -> dispatches
        plan = plan_dispatch([up_done, down], [acct], BudgetPolicy(), now_ts=_ts("2026-12-28T09:00:00Z"))
        self.assertEqual([d.mission_id for d in plan.dispatches], ["DOWN"])


class DemandAndRecurrenceTest(unittest.TestCase):
    def test_future_run_at_excluded_from_runnable_demand_and_stale_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "SCHED-FUTURE",
                        "status": "PENDING",
                        "repo": "/tmp/repo-x",
                        "run_at": "2099-01-01T00:00:00Z",
                        "recur": "daily@00:00",
                    }
                ],
                "done_ids": [],
            }
            (root / DEFAULT_MISSIONS_FILE).write_text(json.dumps(missions_doc), encoding="utf-8")
            now_ts = _ts("2026-12-27T12:00:00Z")
            # Write idle patrol history
            patrol_rows = [
                {"ts": "2026-12-27T11:30:00Z", "runnable_demand": 0, "active_tasks": []},
                {"ts": "2026-12-27T11:40:00Z", "runnable_demand": 0, "active_tasks": []},
                {"ts": "2026-12-27T11:50:00Z", "runnable_demand": 0, "active_tasks": []},
            ]
            (root / "patrol_log.jsonl").write_text(
                "\n".join(json.dumps(r) for r in patrol_rows) + "\n", encoding="utf-8"
            )

            _, _, demand_before = _count_mission_demand(root, now_ts=now_ts)
            self.assertEqual(demand_before, 0)
            metrics = compute_system_efficiency_metrics(root, now_ts=now_ts)
            self.assertEqual(metrics["runnable_demand"], 0)
            self.assertTrue(metrics["quiescent"])
            self.assertFalse(metrics["efficiency_alert"])
            self.assertIsNone(detect_dispatcher_stale_anomaly(root, now_ts=now_ts))

            # Once due, demand becomes 1
            _, _, demand_after = _count_mission_demand(root, now_ts=_ts("2099-01-01T00:00:01Z"))
            self.assertEqual(demand_after, 1)

    def test_recurring_mission_rearms_cleanly_on_done_without_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            add_res = cmd_mission(
                store,
                action="add",
                opts={
                    "id": "DAILY-AUDIT",
                    "priority": 20,
                    "repo": "/tmp/repo-a",
                    "model": "helium",
                    "title": "Daily audit",
                    "objective": "Run audit",
                    "done_criteria": "Pass",
                    "run_at": "2026-12-27T09:00:00Z",
                    "recur": "every:6h",
                },
            )
            self.assertTrue(add_res["ok"])
            self.assertEqual(add_res["mission"]["run_at"], "2026-12-27T09:00:00Z")
            self.assertEqual(add_res["mission"]["recur"], "every:6h")

            # Simulate execution metadata on card before DONE
            doc = read_missions(root / DEFAULT_MISSIONS_FILE)
            doc["missions"][0].update({
                "status": "VERIFY_PENDING",
                "attempts": 2,
                "last_task_id": "t_run1",
                "last_account": "a1",
                "needs_verification": True,
            })
            (root / DEFAULT_MISSIONS_FILE).write_text(json.dumps(doc), encoding="utf-8")

            done1 = cmd_mission(
                store,
                action="done",
                opts={"id": "DAILY-AUDIT", "notes": "Run 1 verified", "verified": True},
            )
            self.assertTrue(done1["ok"])
            self.assertTrue(done1.get("rearmed"))
            self.assertTrue(done1.get("next_run_at"))

            after1 = read_missions(root / DEFAULT_MISSIONS_FILE)
            self.assertEqual(len(after1["missions"]), 1)
            rearmed1 = after1["missions"][0]
            self.assertEqual(rearmed1["id"], "DAILY-AUDIT")
            self.assertEqual(rearmed1["status"], "PENDING")
            self.assertEqual(rearmed1["attempts"], 0)
            self.assertEqual(rearmed1["recur"], "every:6h")
            self.assertEqual(rearmed1["recur_runs"], 1)
            self.assertNotIn("last_task_id", rearmed1)
            self.assertNotIn("verified", rearmed1)
            self.assertNotIn("notes", rearmed1)
            self.assertNotIn("DAILY-AUDIT", after1["done_ids"])

            archive_lines = (root / DEFAULT_MISSIONS_ARCHIVE_FILE).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(archive_lines), 1)
            rec1 = json.loads(archive_lines[0])
            self.assertEqual(rec1["id"], "DAILY-AUDIT")
            self.assertEqual(rec1["status"], "DONE")
            self.assertEqual(rec1["notes"], "Run 1 verified")
            self.assertTrue(rec1["verified"])

            # Complete second run -> archives second row, still exactly 1 active card
            done2 = cmd_mission(
                store,
                action="done",
                opts={"id": "DAILY-AUDIT", "notes": "Run 2 verified", "verified": True},
            )
            self.assertTrue(done2.get("rearmed"))
            self.assertGreater(_ts(done2["next_run_at"]), _ts(done1["next_run_at"]))
            after2 = read_missions(root / DEFAULT_MISSIONS_FILE)
            self.assertEqual(len(after2["missions"]), 1)
            self.assertEqual(after2["missions"][0]["recur_runs"], 2)
            archive_lines2 = (root / DEFAULT_MISSIONS_ARCHIVE_FILE).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(archive_lines2), 2)


class CliAndVisibilityTest(unittest.TestCase):
    def _run_gtask(self, root: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, GAUTO_ROOT=str(root))
        return subprocess.run(
            [sys.executable, str(ROOT / "gtask"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_cli_add_ls_board_and_snapshot_visibility(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Invalid --run-at rejected cleanly with exit code 2
            bad_run = self._run_gtask(
                root, "mission", "add", "--id", "BAD-1", "--title", "Bad", "--run-at", "2026-12-28T09:00:00", "--json"
            )
            self.assertEqual(bad_run.returncode, 2)

            # Invalid --recur rejected cleanly with exit code 2
            bad_rec = self._run_gtask(
                root, "mission", "add", "--id", "BAD-2", "--title", "Bad", "--recur", "hourly", "--json"
            )
            self.assertEqual(bad_rec.returncode, 2)

            # Valid add with --run-at and --recur
            ok_add = self._run_gtask(
                root,
                "mission",
                "add",
                "--id",
                "SCHED-CLI",
                "--priority",
                "15",
                "--repo",
                "/tmp/my-proj",
                "--model",
                "helium",
                "--title",
                "Scheduled nightly check",
                "--run-at",
                "2099-05-01T02:00:00Z",
                "--recur",
                "weekly@mon,fri@02:00",
                "--json",
            )
            self.assertEqual(ok_add.returncode, 0, msg=ok_add.stderr)
            added = json.loads(ok_add.stdout)
            self.assertEqual(added["mission"]["run_at"], "2099-05-01T02:00:00Z")
            self.assertEqual(added["mission"]["recur"], "weekly@MON,FRI@02:00")

            # gtask mission ls text displays run_at and recur
            ls_proc = self._run_gtask(root, "mission", "ls")
            self.assertEqual(ls_proc.returncode, 0, msg=ls_proc.stderr)
            self.assertIn("run_at=2099-05-01T02:00:00Z", ls_proc.stdout)
            self.assertIn("recur=weekly@MON,FRI@02:00", ls_proc.stdout)

            # board & snapshot surface scheduled run_at
            store = TaskStore(root=root)
            board = cmd_board(store)
            queued = board["projects"]["my-proj"]["queued"][0]
            self.assertEqual(queued["wait_reason"], "scheduled:2099-05-01T02:00:00Z")
            self.assertEqual(queued["run_at"], "2099-05-01T02:00:00Z")
            self.assertIn("scheduled:2099-05-01T02:00:00Z", format_board_text(board))

            snap = cmd_snapshot(store)
            self.assertEqual(snap["missions"]["scheduled_deferred"], 1)
            self.assertEqual(snap["missions"]["scheduled"][0]["run_at"], "2099-05-01T02:00:00Z")
            self.assertTrue(snap["missions"]["scheduled"][0]["time_deferred"])
            self.assertEqual(snap["missions"]["next_pending"][0]["run_at"], "2099-05-01T02:00:00Z")
            self.assertIn("SCHEDULED_WAIT=1", format_snapshot_text(snap))


if __name__ == "__main__":
    unittest.main()
