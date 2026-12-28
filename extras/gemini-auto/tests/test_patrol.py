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
from task.patrol import SIDENAV_FAIL_ALERT_THRESHOLD, _check_sandbox_health, _collect_diag_health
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


if __name__ == "__main__":
    unittest.main()
