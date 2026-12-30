import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.diag_store import DIAG_FILENAME
from task.approval_health import detect_approval_queue_findings
from task.patrol import (
    SIDENAV_FAIL_ALERT_THRESHOLD,
    _check_sandbox_health,
    _collect_diag_health,
    _refresh_stale_flag_anomalies,
    cmd_patrol,
)
from task.store import TaskStore
from task.router import latest_ext_version
from task.sentinel import evaluate_l05_sentinel


def _write_diag_rows(state_dir: pathlib.Path, rows: list) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / DIAG_FILENAME
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _sidenav_row(epoch: float, url: str = "https://gemini.google.com/app/abc") -> dict:
    return {
        "kind": "sidenav_expand_failed",
        "severity": "warn",
        "epoch": epoch,
        "url": url,
        "reason": "no_menu_button",
    }


class TestPatrolSidenavFiltering(unittest.TestCase):
    def test_pre_restart_sidenav_expand_failed_rows_are_skipped(self):
        now_ts = 1766953500.0
        started_at = now_ts - 600.0
        rows = [_sidenav_row(started_at - 300.0 + i * 10.0) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD)]
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _write_diag_rows(state_dir, rows)
            anoms = _collect_diag_health("ultra", state_dir, now_ts, st_doc={"started_at": started_at})
            self.assertEqual([a for a in anoms if a["kind"] == "sidenav_expand_failed"], [])
            self.assertEqual(detect_approval_queue_findings(anoms), [])

    def test_post_restart_sidenav_expand_failed_rows_still_alert(self):
        now_ts = 1766953500.0
        started_at = now_ts - 600.0
        rows = [_sidenav_row(started_at + 30.0 + i * 10.0) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD)]
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _write_diag_rows(state_dir, rows)
            anoms = _collect_diag_health("ultra", state_dir, now_ts, st_doc={"started_at": started_at})
            hits = [a for a in anoms if a["kind"] == "sidenav_expand_failed"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["count"], SIDENAV_FAIL_ALERT_THRESHOLD)

    def test_mixed_pre_and_post_restart_rows_only_count_post_restart(self):
        now_ts = 1766953500.0
        started_at = now_ts - 600.0
        rows = (
            [_sidenav_row(started_at - 100.0 + i) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD)]
            + [_sidenav_row(started_at + 10.0 + i) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD - 1)]
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _write_diag_rows(state_dir, rows)
            anoms = _collect_diag_health("ultra", state_dir, now_ts, st_doc={"started_at": started_at})
            self.assertEqual([a for a in anoms if a["kind"] == "sidenav_expand_failed"], [])

    def test_ext_lagging_suppresses_sidenav_expand_failed_in_check_sandbox_health(self):
        now_ts = 1766953500.0
        started_at = now_ts - 600.0
        disk_ver = ".".join(str(p) for p in latest_ext_version([]))
        rows = [_sidenav_row(started_at + 60.0 + i * 5.0) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD + 2)]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "accounts" / "ultra" / "state"
            _write_diag_rows(state_dir, rows)
            status_path = state_dir / "status.json"
            status_path.write_text(
                json.dumps({
                    "running": True,
                    "ws_connected": True,
                    "ext_version": "4.0.33",
                    "started_at": started_at,
                    "tabs": [],
                }),
                encoding="utf-8",
            )
            fake_acct = type("Acct", (), {"name": "ultra", "state_dir": state_dir})()
            snaps = [{"name": "ultra", "running": True, "ext_version": "4.0.33"}]
            with (
                patch("task.patrol.list_accounts", return_value=[fake_acct]),
                patch("task.patrol.read_account_status", return_value=json.loads(status_path.read_text(encoding="utf-8"))),
                patch("task.patrol.latest_ext_version", return_value=tuple(int(p) for p in disk_ver.split("."))),
            ):
                anoms = _check_sandbox_health(root, snaps, now_ts=now_ts)
            self.assertEqual([a for a in anoms if a["kind"] == "sidenav_expand_failed"], [])
            sentinel = evaluate_l05_sentinel(
                root,
                {"snaps": snaps, "health_anomalies": anoms, "now_ts": now_ts, "missions": [], "tasks": []},
            )
            self.assertNotEqual(sentinel.get("trigger_reason"), "l05_sentinel:sidenav_expand_failed")

    def test_current_ext_post_restart_sidenav_expand_failed_still_triggers_sentinel(self):
        now_ts = 1766953500.0
        started_at = now_ts - 600.0
        disk_ver_tuple = latest_ext_version([])
        disk_ver = ".".join(str(p) for p in disk_ver_tuple)
        rows = [_sidenav_row(started_at + 60.0 + i * 5.0) for i in range(SIDENAV_FAIL_ALERT_THRESHOLD)]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "accounts" / "ultra" / "state"
            _write_diag_rows(state_dir, rows)
            st_doc = {
                "running": True,
                "ws_connected": True,
                "ext_version": disk_ver,
                "started_at": started_at,
                "tabs": [],
            }
            fake_acct = type("Acct", (), {"name": "ultra", "state_dir": state_dir})()
            snaps = [{"name": "ultra", "running": True, "ext_version": disk_ver}]
            with (
                patch("task.patrol.list_accounts", return_value=[fake_acct]),
                patch("task.patrol.read_account_status", return_value=st_doc),
            ):
                anoms = _check_sandbox_health(root, snaps, now_ts=now_ts)
            hits = [a for a in anoms if a["kind"] == "sidenav_expand_failed"]
            self.assertEqual(len(hits), 1)
            sentinel = evaluate_l05_sentinel(
                root,
                {"snaps": snaps, "health_anomalies": anoms, "now_ts": now_ts, "missions": [], "tasks": []},
            )
            self.assertEqual(sentinel.get("trigger_reason"), "l05_sentinel:sidenav_expand_failed")

    def test_missing_started_at_or_epoch_does_not_drop_rows(self):
        now_ts = 1766953500.0
        rows = [{"kind": "sidenav_expand_failed", "severity": "warn", "epoch": now_ts - 10.0, "reason": "no_menu_button"} for _ in range(SIDENAV_FAIL_ALERT_THRESHOLD)]
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _write_diag_rows(state_dir, rows)
            anoms = _collect_diag_health("ultra", state_dir, now_ts, st_doc={})
            self.assertEqual(len([a for a in anoms if a["kind"] == "sidenav_expand_failed"]), 1)


def _stale_flag_row(epoch: float, chat_id: str) -> dict:
    return {
        "kind": "stale_flag_orphaned_card",
        "severity": "warn",
        "epoch": epoch,
        "chat_id": chat_id,
    }


def _seed_stale_flag_store(root: pathlib.Path, state_dir: pathlib.Path, now_ts: float, tasks: list, hot_cids: list, leased_cids: list):
    store = TaskStore(root=root)
    for t in tasks:
        store.create_task(t)
    _write_diag_rows(state_dir, [_stale_flag_row(now_ts - 30.0, cid) for cid in hot_cids])
    st_doc = {
        "running": True,
        "ws_connected": True,
        "ext_version": ".".join(str(p) for p in latest_ext_version([])),
        "started_at": now_ts - 600.0,
        "sidebar_hot": [{"chat_id": cid, "priority": 2} for cid in hot_cids],
        "tabs": [{"role": "LEASED", "url": f"https://gemini.google.com/app/{cid}"} for cid in leased_cids],
    }
    fake_acct = type("Acct", (), {"name": "ultra", "state_dir": state_dir, "sock_path": root / "u.sock"})()
    return store, fake_acct, st_doc


class TestPatrolStaleFlagReeval(unittest.TestCase):
    def test_same_cycle_turn_completed_prunes_stale_flag_and_skips_l3_wake(self):
        import time
        now_ts = time.time()
        cid = "448303aaaabbbb22"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "accounts" / "ultra" / "state"
            initial_tasks = [{
                "task_id": "t_448303",
                "account": "ultra",
                "status": "ACTIVE",
                "lease_status": "RUNNING",
                "is_generating": True,
                "chat_url": f"https://gemini.google.com/app/{cid}",
            }]
            store, fake_acct, st_doc = _seed_stale_flag_store(root, state_dir, now_ts, initial_tasks, [cid], [cid])
            snaps = [{
                "name": "ultra",
                "running": True,
                "auth_state": "OK",
                "ext_version": st_doc["ext_version"],
                "active_leases": 0,
                "free_slots": 5,
                "max_leases": 5,
                "mode": "guard",
                "quota": {},
            }]

            def _fake_inspect(s, _qstore, _cf):
                def _mark_done(rec):
                    rec["lease_status"] = "TURN_COMPLETED"
                    rec["is_generating"] = False
                updated = s.update_task("t_448303", _mark_done)
                return [updated], []

            with (
                patch("task.patrol.list_accounts", return_value=[fake_acct]),
                patch("task.patrol.list_account_snapshots", return_value=snaps),
                patch("task.patrol.read_account_status", return_value=st_doc),
                patch("task.patrol._inspect_active_tasks", side_effect=_fake_inspect),
                patch("task.patrol.cmd_prune", return_value={"reclaimed_ids": []}),
                patch("task.patrol.reconcile_live_leases", return_value={"reaped_task_ids": [], "reaped": []}),
                patch("task.patrol.wake_exception_handler") as mock_wake,
            ):
                entry = cmd_patrol(store, opts={"supervise": True}, client_factory=lambda *a, **k: object())
            self.assertEqual([a for a in entry["health_anomalies"] if a.get("kind") == "stale_flag_orphaned_card"], [])
            mock_wake.assert_not_called()

    def test_same_cycle_reclaimed_task_prunes_stale_flag_even_with_stale_tab(self):
        now_ts = 1766953500.0
        cid = "reclaim11112222"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "accounts" / "ultra" / "state"
            tasks = [{
                "task_id": "t_rec001",
                "account": "ultra",
                "status": "RELEASED",
                "lease_status": "RUNNING",
                "is_generating": False,
                "chat_url": f"https://gemini.google.com/app/{cid}",
            }]
            store, fake_acct, st_doc = _seed_stale_flag_store(root, state_dir, now_ts, tasks, [cid], [cid])
            anoms = [{"account": "ultra", "kind": "stale_flag_orphaned_card", "count": 1, "window_sec": 3600}]
            with (
                patch("task.patrol.list_accounts", return_value=[fake_acct]),
                patch("task.patrol.read_account_status", return_value=st_doc),
            ):
                _refresh_stale_flag_anomalies(store, anoms, reclaimed_ids={"t_rec001"}, now_ts=now_ts)
            self.assertEqual(anoms, [])

    def test_active_non_completed_flagged_task_still_surfaces_with_updated_count(self):
        now_ts = 1766953500.0
        cid_done = "doneaaaa11112222"
        cid_run = "runnbbbb11112222"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "accounts" / "ultra" / "state"
            tasks = [
                {
                    "task_id": "t_done",
                    "account": "ultra",
                    "status": "ACTIVE",
                    "lease_status": "TURN_COMPLETED",
                    "is_generating": False,
                    "chat_url": f"https://gemini.google.com/app/{cid_done}",
                },
                {
                    "task_id": "t_run",
                    "account": "ultra",
                    "status": "ACTIVE",
                    "lease_status": "RUNNING",
                    "is_generating": True,
                    "chat_url": f"https://gemini.google.com/app/{cid_run}",
                },
            ]
            store, fake_acct, st_doc = _seed_stale_flag_store(
                root, state_dir, now_ts, tasks, [cid_done, cid_run], [cid_done, cid_run],
            )
            anoms = [
                {"account": "ultra", "kind": "stale_flag_orphaned_card", "count": 2, "window_sec": 3600},
                {"account": "ultra", "kind": "ws_disconnected", "count": 1, "window_sec": 0},
            ]
            with (
                patch("task.patrol.list_accounts", return_value=[fake_acct]),
                patch("task.patrol.read_account_status", return_value=st_doc),
            ):
                _refresh_stale_flag_anomalies(store, anoms, reclaimed_ids=set(), now_ts=now_ts)
            stale = [a for a in anoms if a["kind"] == "stale_flag_orphaned_card"]
            self.assertEqual(len(stale), 1)
            self.assertEqual(stale[0]["count"], 1)
            self.assertEqual(len([a for a in anoms if a["kind"] == "ws_disconnected"]), 1)


if __name__ == "__main__":
    unittest.main()
