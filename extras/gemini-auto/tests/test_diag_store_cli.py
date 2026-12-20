import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO_DIR), str(REPO_DIR / "app")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import account_ctx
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
        self.root = pathlib.Path(self.tmp.name) / "gauto-root"
        self.env_patch = mock.patch.dict(os.environ, {"GAUTO_ROOT": str(self.root)}, clear=False)
        self.env_patch.start()
        os.environ.pop("GAUTO_ACCOUNT", None)
        self.ctx = account_ctx.add_account("alpha", root=self.root)
        self.state_dir = self.ctx.state_dir

    def tearDown(self):
        self.env_patch.stop()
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
            json.dumps({"ts": "2026-12-15T04:00:00+0800", "epoch": now - 4000, "kind": "auto_approved", "url": "https://gemini.google.com/app/chatA111", "title": "测试会话A"}),
            "{corrupt json line",
            json.dumps({"ts": "2026-12-15T04:50:00+0800", "epoch": now - 600, "kind": "entered_standby", "reason": "auth_required"}),
        ]
        ev_file.write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
        diag_store.append_diag(
            self.state_dir,
            "sidebar_signal_changed",
            severity="info",
            fields={"url": "https://gemini.google.com/app/chatA111", "title": "测试会话A", "rank": 1, "icons": ["flag"], "priority": 2},
            now=now - 300,
        )
        diag_store.append_diag(
            self.state_dir,
            "card_click_exhausted",
            severity="error",
            fields={"url": "https://gemini.google.com/app/chatA111", "title": "测试会话A", "reason": "cdp_failed"},
            now=now - 100,
        )
        chat_rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(chat="测试会话", limit=20), now=now)
        self.assertEqual([r["kind"] for r in chat_rows], ["auto_approved", "sidebar_signal_changed", "card_click_exhausted"])
        err_rows = diag_store.query_logs(self.state_dir, diag_store.LogQuery(errors_only=True, since_sec=1800, limit=20), now=now)
        self.assertEqual([r["kind"] for r in err_rows], ["entered_standby", "card_click_exhausted"])

    def test_gauto_cli_logs_status_and_stats_isolation(self):
        gauto = _load_gauto_module()
        now = time.time()
        ev_file = self.ctx.events_file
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
        st_file = self.ctx.status_file
        st_file.write_text(
            json.dumps({
                "mode": "guard",
                "auth_state": "OK",
                "signed_in_account": "Alice Example",
                "tabs": [{
                    "url": "https://gemini.google.com/app",
                    "title": "Google Gemini",
                    "role": "HUB",
                    "is_hub": True,
                    "state": "WATCHING",
                    "sample_age_s": 1,
                    "last_delta_s": 14,
                    "hub_refresh_s": 42,
                    "sidebar_total": 20,
                    "sidebar_hot": [],
                }],
            }),
            encoding="utf-8",
        )

        def fake_inspect(cmd, check=True, capture=False):
            if cmd[:2] == ["docker", "inspect"] and "gemini-auto-alpha" in cmd:
                if "{{.State.Status}}|{{.State.StartedAt}}" in cmd:
                    return mock.Mock(returncode=0, stdout="running|2026-12-15T00:00:00Z\n", stderr="")
                if "gauto.dockerfile_sha" in cmd[3]:
                    return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
                if "gauto.browser_signin" in cmd[3]:
                    return mock.Mock(returncode=0, stdout="0\n", stderr="")
            if cmd[:2] == ["docker", "inspect"] and "gauto.dockerfile_sha" in cmd[3]:
                return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_inspect):
            buf_logs = io.StringIO()
            args_logs = gauto.build_parser().parse_args(["logs", "-a", "alpha", "--errors", "--since", "1h", "--json"])
            with redirect_stdout(buf_logs):
                gauto.cmd_logs(args_logs)
            parsed_logs = json.loads(buf_logs.getvalue())
            self.assertEqual(len(parsed_logs), 1)
            self.assertEqual(parsed_logs[0]["kind"], "auth_required_detected")

            buf_status = io.StringIO()
            args_status = gauto.build_parser().parse_args(["status", "-a", "alpha"])
            with redirect_stdout(buf_status):
                gauto.cmd_status(args_status)
            self.assertIn("Recent Anomalies (last 24h):", buf_status.getvalue())
            self.assertIn("auth_required_detected", buf_status.getvalue())
            self.assertIn("delta=14s", buf_status.getvalue())
            self.assertIn("refresh=42s", buf_status.getvalue())
            self.assertIn("Alice Example", buf_status.getvalue())

            buf_stats = io.StringIO()
            args_stats = gauto.build_parser().parse_args(["stats", "-a", "alpha", "--json"])
            with redirect_stdout(buf_stats):
                gauto.cmd_stats(args_stats)
            stats_rows = json.loads(buf_stats.getvalue())
            self.assertEqual(len(stats_rows), 1)
            self.assertEqual(stats_rows[0]["clicks"], 1)

    def test_gauto_shot_atomic_write_json_and_stopped_guard(self):
        gauto = _load_gauto_module()
        fake_png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 1280, 800, 8, 2, 0, 0, 0)
            + b"\x00\x00\x00\x00"
        )
        default_out = self.state_dir / "latest_screen.png"

        def fake_stopped(cmd, check=True, capture=False):
            return mock.Mock(returncode=0, stdout="exited|\n", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_stopped):
            args_stopped = gauto.build_parser().parse_args(["shot", "-a", "alpha", "--json"])
            buf_err = io.StringIO()
            with redirect_stdout(buf_err), self.assertRaises(SystemExit) as cm:
                gauto.cmd_shot(args_stopped)
            self.assertEqual(cm.exception.code, 1)
            err_doc = json.loads(buf_err.getvalue())
            self.assertFalse(err_doc["ok"])
            self.assertFalse(default_out.exists())

        def fake_running(cmd, check=True, capture=False):
            return mock.Mock(returncode=0, stdout="running|2026-12-15T00:00:00Z\n", stderr="")

        fake_proc = mock.Mock(returncode=0, stdout=fake_png, stderr=b"")
        with mock.patch.object(gauto, "run_cmd", side_effect=fake_running), \
             mock.patch.object(gauto.subprocess, "run", return_value=fake_proc) as mock_sub:
            args_def = gauto.build_parser().parse_args(["shot", "-a", "alpha", "--json"])
            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                gauto.cmd_shot(args_def)
            doc = json.loads(buf_ok.getvalue())
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["path"], str(default_out))
            self.assertEqual((doc["width"], doc["height"]), (1280, 800))
            self.assertEqual(default_out.read_bytes(), fake_png)
            self.assertIn("gemini-auto-alpha", mock_sub.call_args[0][0])

            custom_out = self.state_dir / "sub" / "custom.png"
            args_out = gauto.build_parser().parse_args(["shot", "-a", "alpha", "--out", str(custom_out)])
            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                gauto.cmd_shot(args_out)
            self.assertEqual(custom_out.read_bytes(), fake_png)
            self.assertIn("1280x800", buf_txt.getvalue())

    def test_gauto_build_online_first_hotswap_and_old_image_gc(self):
        gauto = _load_gauto_module()
        ctrl_file = self.ctx.control_file
        ctrl_file.write_text(
            json.dumps({"mode": "guard", "ttl_sec": 36000, "idle_sec": 0, "max_tabs": 6, "started_at": 100.0}),
            encoding="utf-8",
        )
        call_order = []

        def fail_on_build(cmd, check=True, capture=False):
            call_order.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"] and "gemini-auto-alpha" in cmd:
                return mock.Mock(returncode=0, stdout="running|2026-12-15T00:00:00Z\n", stderr="")
            if cmd[:2] == ["docker", "image"]:
                return mock.Mock(returncode=0, stdout="sha256:old111\n", stderr="")
            if cmd[:2] == ["docker", "build"]:
                raise subprocess.CalledProcessError(1, cmd)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fail_on_build):
            with self.assertRaises(subprocess.CalledProcessError):
                gauto.cmd_build(None)
        self.assertFalse(any(c[:2] in (["docker", "stop"], ["docker", "rm"]) for c in call_order))

        call_order.clear()
        inspect_ids = iter(["sha256:old111\n", "sha256:new222\n"])
        state_alpha = {"removed": False}

        def succeed_hotswap(cmd, check=True, capture=False):
            call_order.append(list(cmd))
            if cmd[:4] == ["docker", "image", "inspect", "-f"]:
                return mock.Mock(returncode=0, stdout=next(inspect_ids), stderr="")
            if cmd[:3] == ["docker", "image", "inspect"]:
                return mock.Mock(returncode=0, stdout="ok\n", stderr="")
            if cmd[:2] == ["docker", "inspect"] and "gemini-auto-alpha" in cmd:
                if "gauto.dockerfile_sha" in cmd[3]:
                    return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
                if state_alpha["removed"]:
                    return mock.Mock(returncode=1, stdout="", stderr="No such object")
                return mock.Mock(returncode=0, stdout="running|2026-12-15T00:00:00Z\n", stderr="")
            if cmd[:2] == ["docker", "inspect"] and "gauto.dockerfile_sha" in cmd[3]:
                return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
            if cmd[:2] == ["docker", "rm"]:
                state_alpha["removed"] = True
                return mock.Mock(returncode=0, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        self.ctx.sock_path.write_text("", encoding="utf-8")
        with mock.patch.object(gauto, "run_cmd", side_effect=succeed_hotswap):
            gauto.cmd_build(None)
        saved_ctrl = json.loads(ctrl_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_ctrl["started_at"], 100.0, "Hot-swap must preserve original started_at TTL anchor")

        verbs = [c[:2] for c in call_order]
        build_idx = verbs.index(["docker", "build"])
        stop_idx = verbs.index(["docker", "stop"])
        run_idx = verbs.index(["docker", "run"])
        rmi_idx = verbs.index(["docker", "rmi"])
        self.assertLess(build_idx, stop_idx, "docker build must run before stopping running container")
        self.assertLess(stop_idx, run_idx, "new container must start after old container stops")
        self.assertIn(["docker", "rmi", "sha256:old111"], call_order)
        self.assertGreater(rmi_idx, stop_idx)

        call_order.clear()
        inspect_ids_stopped = iter(["sha256:old222\n", "sha256:new333\n"])

        def succeed_stopped(cmd, check=True, capture=False):
            call_order.append(list(cmd))
            if cmd[:3] == ["docker", "image", "inspect"]:
                return mock.Mock(returncode=0, stdout=next(inspect_ids_stopped), stderr="")
            if cmd[:2] == ["docker", "inspect"]:
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=succeed_stopped):
            gauto.cmd_build(None)
        self.assertFalse(any(c[:2] == ["docker", "run"] for c in call_order))
        self.assertIn(["docker", "rmi", "sha256:old222"], call_order)
        build_cmd = next(c for c in call_order if c[:2] == ["docker", "build"])
        self.assertIn("gauto.browser_signin=0", build_cmd)

    def test_browser_signin_label_skips_docker_exec_and_precommit_hook(self):
        gauto = _load_gauto_module()
        df_txt = (REPO_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('gauto.browser_signin="0"', df_txt)

        want_sha = gauto.dockerfile_sha()
        seen_cmds = []

        def fake_labeled_inspect(cmd, check=True, capture=False):
            seen_cmds.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                fmt = cmd[3]
                if "gauto.dockerfile_sha" in fmt:
                    return mock.Mock(returncode=0, stdout=f"{want_sha}\n", stderr="")
                if "gauto.browser_signin" in fmt:
                    return mock.Mock(returncode=0, stdout="0\n", stderr="")
            raise AssertionError(f"Unexpected command when label present: {cmd}")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_labeled_inspect):
            health = gauto.read_image_health(self.ctx, {"status": "running"})
        self.assertEqual(health["browser_signin_policy"], 0)
        self.assertFalse(health["image_stale"])
        self.assertFalse(any(c[:2] == ["docker", "exec"] for c in seen_cmds))

        fallback_cmds = []

        def fake_unlabeled(cmd, check=True, capture=False):
            fallback_cmds.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                fmt = cmd[3]
                if "gauto.dockerfile_sha" in fmt:
                    return mock.Mock(returncode=0, stdout=f"{want_sha}\n", stderr="")
                return mock.Mock(returncode=0, stdout="<no value>\n", stderr="")
            if cmd[:2] == ["docker", "exec"]:
                return mock.Mock(returncode=0, stdout='{"BrowserSignin": 0}\n', stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_unlabeled):
            health_fb = gauto.read_image_health(self.ctx, {"status": "running"})
        self.assertEqual(health_fb["browser_signin_policy"], 0)
        self.assertTrue(any(c[:2] == ["docker", "exec"] for c in fallback_cmds))

        hook_src = REPO_DIR / "ops" / "pre-commit"
        self.assertTrue(hook_src.is_file(), f"Expected tracked hook script at {hook_src}")
        repo_tmp = self.state_dir / "hook_repo"
        (repo_tmp / "extras" / "gemini-auto" / "ops").mkdir(parents=True)
        (repo_tmp / "ops").mkdir(parents=True)
        log_file = repo_tmp / "ran.log"
        sub_gate = repo_tmp / "extras" / "gemini-auto" / "ops" / "verify-harness.sh"
        root_gate = repo_tmp / "ops" / "verify-harness.sh"
        sub_gate.write_text(f"#!/usr/bin/env bash\necho sub >> {log_file}\n", encoding="utf-8")
        root_gate.write_text(f"#!/usr/bin/env bash\necho root >> {log_file}\n", encoding="utf-8")
        sub_gate.chmod(0o755)
        root_gate.chmod(0o755)
        subprocess.run(["git", "init", "-q"], cwd=str(repo_tmp), check=True)
        (repo_tmp / "extras" / "gemini-auto" / "a.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "add", "extras/gemini-auto/a.txt"], cwd=str(repo_tmp), check=True)
        subprocess.run(["bash", str(hook_src)], cwd=str(repo_tmp), check=True)
        self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["sub"])

        log_file.unlink()
        (repo_tmp / "root.txt").write_text("2\n", encoding="utf-8")
        subprocess.run(["git", "add", "root.txt"], cwd=str(repo_tmp), check=True)
        subprocess.run(["bash", str(hook_src)], cwd=str(repo_tmp), check=True)
        self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["sub", "root"])


if __name__ == "__main__":
    unittest.main()
