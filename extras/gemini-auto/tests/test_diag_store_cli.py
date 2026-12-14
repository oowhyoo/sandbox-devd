import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))
import diag_store


def _load_gauto_module():
    loader = importlib.machinery.SourceFileLoader("gauto_cli", str(REPO_DIR / "gauto"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestDiagStoreAndCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_sanitize_and_isolation(self):
        now = 1_700_000_000.0
        diag_store.append_diag(
            self.state_dir,
            "card_skipped",
            severity="warn",
            fields={
                "url": "https://gemini.google.com/app/abc12345",
                "title": "X" * 90,
                "snippet": "S" * 240,
                "cookie": "secret=1",
                "token": "tok_hidden",
                "reason": "button_not_visible",
            },
            now=now,
        )
        self.assertFalse((self.state_dir / "events.jsonl").exists())
        rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(limit=10), now=now + 1)
        self.assertEqual(len(rows), 1)
        rec = rows[0]
        self.assertEqual(rec["chat_id"], "abc12345")
        self.assertEqual(len(rec["title"]), 60)
        self.assertEqual(len(rec["snippet"]), 160)
        self.assertNotIn("cookie", rec)
        self.assertNotIn("token", rec)

    def test_retention_pruning_and_byte_cap(self):
        now = 1_700_000_000.0
        diag_file = self.state_dir / diag_store.DIAG_FILENAME
        diag_store.append_diag(self.state_dir, "old_diag", severity="warn", fields={"reason": "stale"}, now=now - 8 * 86400)
        for i in range(40):
            diag_store.append_diag(self.state_dir, "fresh_diag", severity="warn", fields={"reason": f"r{i}", "snippet": "a" * 150}, now=now - 60 + i)
        diag_store.compact_diag_file(diag_file, now=now, retention_sec=7 * 86400, target_bytes=2048)
        rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(limit=100), now=now)
        kinds = [r["kind"] for r in rows]
        self.assertNotIn("old_diag", kinds)
        self.assertIn("fresh_diag", kinds)
        self.assertLessEqual(diag_file.stat().st_size, 2048)

    def test_merged_query_filters_and_corrupt_line_resilience(self):
        now = 1_700_000_000.0
        ev_file = self.state_dir / diag_store.EVENTS_FILENAME
        ev_lines = [
            json.dumps({"ts": "2026-12-15T04:00:00+0800", "epoch": now - 4000, "kind": "auto_approved", "url": "https://gemini.google.com/app/chatA111", "title": "雷神插件"}),
            "{corrupt json line",
            json.dumps({"ts": "2026-12-15T04:50:00+0800", "epoch": now - 600, "kind": "entered_standby", "reason": "auth_required"}),
        ]
        ev_file.write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
        diag_store.append_diag(
            self.state_dir,
            "sidebar_signal_changed",
            severity="info",
            fields={"url": "https://gemini.google.com/app/chatA111", "title": "雷神插件", "rank": 1, "icons": ["flag"], "priority": 2},
            now=now - 300,
        )
        diag_store.append_diag(
            self.state_dir,
            "card_click_exhausted",
            severity="error",
            fields={"url": "https://gemini.google.com/app/chatA111", "title": "雷神插件", "reason": "cdp_failed"},
            now=now - 100,
        )
        chat_rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(chat="雷神", limit=20), now=now)
        self.assertEqual([r["kind"] for r in chat_rows], ["auto_approved", "sidebar_signal_changed", "card_click_exhausted"])
        err_rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(errors_only=True, since_sec=1800, limit=20), now=now)
        self.assertEqual([r["kind"] for r in err_rows], ["entered_standby", "card_click_exhausted"])

    def test_gauto_cli_logs_status_and_stats_isolation(self):
        gauto = _load_gauto_module()
        now = time.time()
        ev_file = self.state_dir / "events.jsonl"
        ev_file.write_text(
            json.dumps({"ts": "2026-12-15T04:50:00+0800", "epoch": now - 120, "kind": "auto_approved", "url": "https://gemini.google.com/app/chatB222", "title": "Chat B", "button": "允许", "latency_ms": 50}) + "\n",
            encoding="utf-8",
        )
        diag_store.append_diag(
            self.state_dir,
            "auth_required_detected",
            severity="error",
            fields={"url": "https://accounts.google.com/ServiceLogin", "title": "Sign in", "reason": "url_accounts_google"},
            now=now - 60,
        )
        st_file = self.state_dir / "status.json"
        st_file.write_text(json.dumps({"mode": "guard", "auth_state": "OK", "tabs": []}), encoding="utf-8")

        with mock.patch.object(gauto, "STATE_DIR", self.state_dir), \
             mock.patch.object(gauto, "EVENTS_FILE", ev_file), \
             mock.patch.object(gauto, "STATUS_FILE", st_file), \
             mock.patch.object(gauto, "container_info", return_value={"status": "running"}):
            buf_logs = io.StringIO()
            args_logs = gauto.build_parser().parse_args(["logs", "--errors", "--since", "1h", "--json"])
            with redirect_stdout(buf_logs):
                gauto.cmd_logs(args_logs)
            parsed_logs = json.loads(buf_logs.getvalue())
            self.assertEqual(len(parsed_logs), 1)
            self.assertEqual(parsed_logs[0]["kind"], "auth_required_detected")

            buf_status = io.StringIO()
            args_status = gauto.build_parser().parse_args(["status"])
            with redirect_stdout(buf_status):
                gauto.cmd_status(args_status)
            self.assertIn("Recent Anomalies (last 24h):", buf_status.getvalue())
            self.assertIn("auth_required_detected", buf_status.getvalue())

            buf_stats = io.StringIO()
            args_stats = gauto.build_parser().parse_args(["stats", "--json"])
            with redirect_stdout(buf_stats):
                gauto.cmd_stats(args_stats)
            stats_rows = json.loads(buf_stats.getvalue())
            self.assertEqual(len(stats_rows), 1)
            self.assertEqual(stats_rows[0]["clicks"], 1)


if __name__ == "__main__":
    unittest.main()
