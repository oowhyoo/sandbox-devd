import datetime
import json
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

from account_ctx import add_account
from task.anomalies import _find_halt_anomaly
from task.service import cmd_read
from task.store import TaskStore


def _iso_from_epoch(ep: float) -> str:
    return (
        datetime.datetime.fromtimestamp(ep, tz=datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class _StubLeaseClient:
    def __init__(self, lease: dict):
        self._lease = lease

    def get_lease(self, lease_id: str):
        return 200, {"ok": True, "lease": dict(self._lease, lease_id=lease_id)}


class TestSandboxHaltAnomalyStaleness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = pathlib.Path(self._tmp.name)
        self.ctx = SimpleNamespace(
            state_dir=self.state_dir,
            events_file=self.state_dir / "events.jsonl",
            status_file=self.state_dir / "status.json",
        )
        self.chat_url = "https://gemini.google.com/app/24928a82f56c6764"
        self.lease = {"status": "RUNNING", "has_pending_card": False, "is_generating": True, "active_streams": 1}

    def tearDown(self):
        self._tmp.cleanup()

    def _write_jsonl(self, path: pathlib.Path, rows: list) -> None:
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def _write_status(self, doc: dict) -> None:
        self.ctx.status_file.write_text(json.dumps(doc), encoding="utf-8")

    def test_stale_captcha_breaker_halt_in_events_tail_ignored_on_recovered_guard(self):
        # Historical captcha_breaker_halt in <200 line tail before guard recovery and task creation
        self._write_jsonl(
            self.ctx.events_file,
            [
                {"kind": "captcha_breaker_halt", "epoch": 1798247000.0, "ts": _iso_from_epoch(1798247000.0)},
                {"kind": "entered_standby", "reason": "captcha_challenge", "epoch": 1798247000.1},
                {"kind": "config_reloaded", "mode": "guard", "epoch": 1798248000.0},
            ],
        )
        self._write_status({
            "mode": "guard",
            "running": True,
            "stop_reason": None,
            "auth_state": "OK",
            "started_at": 1798248000.0,
        })
        hit = _find_halt_anomaly(
            self.ctx,
            self.chat_url,
            lease=self.lease,
            task_created_at=_iso_from_epoch(1798248100.0),
        )
        self.assertEqual(hit, {})
        # Also ignored when task_created_at is omitted, because event predates status.json guard started_at
        self.assertEqual(_find_halt_anomaly(self.ctx, self.chat_url, lease=self.lease), {})

    def test_stale_pre_task_auth_required_in_diagnostics_ignored_on_healthy_guard(self):
        self._write_jsonl(
            self.state_dir / "diagnostics.jsonl",
            [
                {"kind": "auth_required", "epoch": 1798248050.0, "ts": _iso_from_epoch(1798248050.0)},
            ],
        )
        self._write_status({
            "mode": "guard",
            "running": True,
            "stop_reason": None,
            "auth_state": "OK",
            "started_at": 1798248000.0,
        })
        # Event happened after guard started, but BEFORE task was created at 1798248100.0
        hit = _find_halt_anomaly(
            self.ctx,
            self.chat_url,
            lease=self.lease,
            task_created_at=_iso_from_epoch(1798248100.0),
        )
        self.assertEqual(hit, {})

    def test_genuine_active_captcha_challenge_after_task_and_recovery_still_detected(self):
        self._write_jsonl(
            self.ctx.events_file,
            [
                {"kind": "config_reloaded", "mode": "guard", "epoch": 1798248000.0},
                {"kind": "captcha_challenge", "epoch": 1798248200.0, "ts": _iso_from_epoch(1798248200.0)},
            ],
        )
        self._write_status({
            "mode": "guard",
            "running": True,
            "stop_reason": None,
            "auth_state": "OK",
            "started_at": 1798248000.0,
        })
        hit = _find_halt_anomaly(
            self.ctx,
            self.chat_url,
            lease=self.lease,
            task_created_at=_iso_from_epoch(1798248100.0),
        )
        self.assertEqual(hit.get("kind"), "captcha_challenge")
        self.assertEqual(hit.get("reason"), "captcha_challenge")

    def test_genuine_active_halt_reflected_in_status_json_always_detected(self):
        self._write_jsonl(
            self.ctx.events_file,
            [
                {"kind": "captcha_breaker_halt", "epoch": 1798247900.0, "ts": _iso_from_epoch(1798247900.0)},
            ],
        )
        self._write_status({
            "mode": "standby",
            "running": True,
            "stop_reason": "captcha_challenge",
            "auth_state": "OK",
            "started_at": 1798247000.0,
        })
        hit = _find_halt_anomaly(
            self.ctx,
            self.chat_url,
            lease=self.lease,
            task_created_at=_iso_from_epoch(1798248100.0),
        )
        self.assertEqual(hit.get("kind"), "captcha_challenge")

    def test_genuine_auth_required_in_status_json_during_guard_grace_detected(self):
        self._write_jsonl(
            self.ctx.events_file,
            [
                {"kind": "auth_required", "epoch": 1798247995.0, "ts": _iso_from_epoch(1798247995.0)},
            ],
        )
        self._write_status({
            "mode": "guard",
            "running": True,
            "stop_reason": None,
            "auth_state": "AUTH_REQUIRED",
            "started_at": 1798248000.0,
        })
        hit = _find_halt_anomaly(
            self.ctx,
            self.chat_url,
            lease=self.lease,
            task_created_at=_iso_from_epoch(1798248100.0),
        )
        self.assertEqual(hit.get("kind"), "auth_required")

    def test_cmd_read_passes_task_created_at_and_ignores_stale_captcha_halt(self):
        with tempfile.TemporaryDirectory() as root_tmp:
            root = pathlib.Path(root_tmp)
            acct = add_account("pro", root=root)
            acct.events_file.write_text(
                json.dumps({"kind": "captcha_breaker_halt", "epoch": 1798247000.0}) + "\n",
                encoding="utf-8",
            )
            acct.status_file.write_text(
                json.dumps({
                    "mode": "guard",
                    "running": True,
                    "stop_reason": None,
                    "auth_state": "OK",
                    "started_at": 1798248000.0,
                }),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_recover",
                "chat_url": self.chat_url,
                "status": "ACTIVE",
                "created_at": _iso_from_epoch(1798248100.0),
            })
            lease = {"status": "RUNNING", "chat_url": self.chat_url, "latest_response": "ok", "turn_seq": 1}
            res = cmd_read(store, rec["task_id"], client_factory=lambda _sock: _StubLeaseClient(lease))
            self.assertEqual(res["status"], "RUNNING")
            self.assertEqual(res["halt_reason"], "")
            self.assertIsNone(res["anomaly"])


if __name__ == "__main__":
    unittest.main()
