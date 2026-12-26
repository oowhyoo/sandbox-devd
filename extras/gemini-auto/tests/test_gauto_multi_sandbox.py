import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))


def _load_gauto_module():
    loader = importlib.machinery.SourceFileLoader("gauto_cli_multi", str(REPO_DIR / "gauto"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestGautoMultiSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name) / "gauto-root"
        self.env_patch = mock.patch.dict(os.environ, {"GAUTO_ROOT": str(self.root)}, clear=False)
        self.env_patch.start()
        os.environ.pop("GAUTO_ACCOUNT", None)

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_no_legacy_singleton_globals_in_gauto(self):
        gauto = _load_gauto_module()
        for legacy in (
            "CONTAINER_NAME",
            "DATA_DIR",
            "PROFILE_DIR",
            "STATE_DIR",
            "HOME_DIR",
            "STATUS_FILE",
            "CONTROL_FILE",
            "EVENTS_FILE",
        ):
            self.assertFalse(hasattr(gauto, legacy), f"Legacy singleton global {legacy} must be removed")

    def test_ac4_status_overview_empty_and_multi_vs_single_detail(self):
        import account_ctx

        gauto = _load_gauto_module()
        with mock.patch.object(gauto, "run_cmd", return_value=mock.Mock(returncode=1, stdout="", stderr="")):
            buf_empty = io.StringIO()
            with redirect_stdout(buf_empty):
                gauto.cmd_status(gauto.build_parser().parse_args(["status"]))
            self.assertIn("gauto account add", buf_empty.getvalue())

            buf_empty_json = io.StringIO()
            with redirect_stdout(buf_empty_json):
                gauto.cmd_status(gauto.build_parser().parse_args(["status", "--json"]))
            self.assertEqual(json.loads(buf_empty_json.getvalue()), [])

        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)
        alpha.status_file.write_text(
            json.dumps({
                "mode": "guard",
                "auth_state": "OK",
                "signed_in_account": "Alice Alpha",
                "tabs": [{"role": "LEASED", "state": "WORKING"}],
            }),
            encoding="utf-8",
        )
        beta.status_file.write_text(
            json.dumps({
                "mode": "login",
                "auth_state": "AUTH_REQUIRED",
                "signed_in_account": None,
                "tabs": [],
            }),
            encoding="utf-8",
        )

        def fake_run(cmd, check=True, capture=False):
            if cmd[:2] == ["docker", "inspect"]:
                if "gemini-auto-alpha" in cmd:
                    if "{{.State.Status}}|{{.State.StartedAt}}" in cmd:
                        return mock.Mock(returncode=0, stdout="running|2026-12-15T00:00:00Z\n", stderr="")
                    if "{{.State.Status}}" in cmd:
                        return mock.Mock(returncode=0, stdout="running\n", stderr="")
                    if "gauto.dockerfile_sha" in cmd[3]:
                        return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
                    if "gauto.browser_signin" in cmd[3]:
                        return mock.Mock(returncode=0, stdout="0\n", stderr="")
                if "gauto.dockerfile_sha" in cmd[3]:
                    return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_run):
            buf_ov = io.StringIO()
            with redirect_stdout(buf_ov):
                gauto.cmd_status(gauto.build_parser().parse_args(["status"]))
            out_ov = buf_ov.getvalue()
            self.assertIn("alpha", out_ov)
            self.assertIn("beta", out_ov)
            self.assertIn("Alice Alpha", out_ov)
            self.assertIn("6080", out_ov)
            self.assertIn("6081", out_ov)

            buf_ov_json = io.StringIO()
            with redirect_stdout(buf_ov_json):
                gauto.cmd_status(gauto.build_parser().parse_args(["status", "--json"]))
            rows = json.loads(buf_ov_json.getvalue())
            self.assertEqual([r["name"] for r in rows], ["alpha", "beta"])
            self.assertEqual(rows[0]["signed_in_account"], "Alice Alpha")
            self.assertIsNone(rows[1]["signed_in_account"])

            buf_det = io.StringIO()
            with redirect_stdout(buf_det):
                gauto.cmd_status(gauto.build_parser().parse_args(["status", "-a", "alpha"]))
            out_det = buf_det.getvalue()
            self.assertIn("Account   : alpha", out_det)
            self.assertIn("Alice Alpha", out_det)
            self.assertIn("Counters  :", out_det)
            self.assertIn("Tabs (", out_det)

    def test_ac5_batch_start_stop_reload_mutually_exclusive_and_partial_failure(self):
        import account_ctx

        gauto = _load_gauto_module()
        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)

        calls = []
        with mock.patch.object(gauto, "run_cmd", side_effect=lambda c, check=True, capture=False: calls.append(list(c)) or mock.Mock(returncode=0, stdout="", stderr="")):
            for verb in ("start", "stop", "reload"):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    getattr(gauto, f"cmd_{verb}")(gauto.build_parser().parse_args([verb, "-a", "alpha", "--all"]))
                self.assertNotEqual(cm.exception.code, 0)
            self.assertEqual(calls, [])

        states = {"gemini-auto-alpha": "running", "gemini-auto-beta": "running"}

        def fake_stop_partial(cmd, check=True, capture=False):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                name = cmd[-1]
                st = states.get(name, "")
                return mock.Mock(returncode=0 if st else 1, stdout=f"{st}|t\n" if st else "", stderr="")
            if cmd[:2] == ["docker", "pause"] and cmd[-1] == "gemini-auto-alpha":
                raise subprocess.CalledProcessError(1, cmd, stderr="pause failed")
            return mock.Mock(returncode=0, stdout="", stderr="")

        calls.clear()
        with mock.patch.object(gauto, "run_cmd", side_effect=fake_stop_partial):
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err), self.assertRaises(SystemExit) as cm:
                gauto.cmd_stop(gauto.build_parser().parse_args(["stop", "--all"]))
            self.assertNotEqual(cm.exception.code, 0)
        self.assertIn(["docker", "pause", "gemini-auto-beta"], calls)
        self.assertIn("alpha", buf_err.getvalue())

        calls.clear()
        want_mounts = f"{(REPO_DIR / 'app').resolve()}|{(REPO_DIR / 'extension').resolve()}"

        def fake_start_all(cmd, check=True, capture=False):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "image"]:
                return mock.Mock(returncode=0, stdout="ok\n", stderr="")
            if cmd[:2] == ["docker", "inspect"]:
                if "gauto.dockerfile_sha" in cmd[3]:
                    return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
                if "/opt/gauto" in cmd[3]:
                    return mock.Mock(returncode=0, stdout=f"{want_mounts}\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_start_all), \
             mock.patch.object(gauto.time, "sleep", return_value=None):
            with redirect_stdout(io.StringIO()):
                gauto.cmd_start(gauto.build_parser().parse_args(["start", "--all"]))
        run_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_cmds), 2)
        self.assertIn("gemini-auto-alpha", run_cmds[0])
        self.assertIn(f"{alpha.account_dir}:/data", run_cmds[0])
        self.assertIn("6080:6080", run_cmds[0])
        self.assertIn("gemini-auto-beta", run_cmds[1])
        self.assertIn(f"{beta.account_dir}:/data", run_cmds[1])
        self.assertIn("6081:6080", run_cmds[1])

    @staticmethod
    def _fake_multi_build(gauto, calls, img_ids, removed, cmd, check=True, capture=False):
        calls.append(list(cmd))
        if cmd[:4] == ["docker", "image", "inspect", "-f"]:
            return mock.Mock(returncode=0, stdout=next(img_ids), stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return mock.Mock(returncode=0, stdout="ok\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            target = cmd[-1]
            if "gauto.dockerfile_sha" in cmd[3]:
                return mock.Mock(returncode=0, stdout=f"{gauto.dockerfile_sha()}\n", stderr="")
            if target in ("gemini-auto-alpha", "gemini-auto-beta") and target not in removed:
                return mock.Mock(returncode=0, stdout="running|t\n", stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="No such object")
        if cmd[:2] == ["docker", "rm"]:
            removed.add(cmd[-1])
        return mock.Mock(returncode=0, stdout="", stderr="")

    def test_ac5_build_hotswaps_multiple_running_sandboxes_preserving_mode(self):
        import account_ctx

        gauto = _load_gauto_module()
        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)
        gamma = account_ctx.add_account("gamma", root=self.root)
        alpha.control_file.write_text(json.dumps({"mode": "guard", "ttl_sec": 3600, "idle_sec": 60, "max_tabs": 5, "started_at": 111.0}), encoding="utf-8")
        beta.control_file.write_text(json.dumps({"mode": "login", "ttl_sec": 0, "idle_sec": 0, "max_tabs": 6, "started_at": 222.0}), encoding="utf-8")
        alpha.sock_path.write_text("", encoding="utf-8")
        beta.sock_path.write_text("", encoding="utf-8")

        removed = set()
        calls = []
        img_ids = iter(["sha256:oldA\n", "sha256:newB\n"])
        with mock.patch.object(gauto, "run_cmd", side_effect=lambda *a, **kw: self._fake_multi_build(gauto, calls, img_ids, removed, *a, **kw)):
            with redirect_stdout(io.StringIO()):
                gauto.cmd_build(None)

        run_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_cmds), 2)
        self.assertTrue(any("gemini-auto-alpha" in c and "6080:6080" in c for c in run_cmds))
        self.assertTrue(any("gemini-auto-beta" in c and "6081:6080" in c for c in run_cmds))
        self.assertFalse(any(gamma.container_name in c for c in run_cmds))
        self.assertEqual(json.loads(alpha.control_file.read_text(encoding="utf-8"))["mode"], "guard")
        self.assertEqual(json.loads(alpha.control_file.read_text(encoding="utf-8"))["started_at"], 111.0)
        self.assertEqual(json.loads(beta.control_file.read_text(encoding="utf-8"))["mode"], "login")
        self.assertTrue(any(c[:4] == ["docker", "exec", "gemini-auto-beta", "/opt/gauto/vnc-ctl.sh"] and c[-1] == "start" for c in calls))

    def test_port_conflict_rejected_on_start_and_login_and_account_add_launches_login(self):
        import account_ctx

        gauto = _load_gauto_module()
        account_ctx.add_account("alpha", root=self.root, port=6080)
        account_ctx.add_account("beta", root=self.root, port=6081)

        calls = []
        with mock.patch.object(gauto, "run_cmd", side_effect=lambda c, check=True, capture=False: calls.append(list(c)) or mock.Mock(returncode=0, stdout="", stderr="")):
            for cmd_args in (["start", "-a", "beta", "--port", "6080"], ["login", "-a", "beta", "--port", "6080"]):
                buf_err = io.StringIO()
                with redirect_stderr(buf_err), self.assertRaises(SystemExit) as cm:
                    getattr(gauto, f"cmd_{cmd_args[0]}")(gauto.build_parser().parse_args(cmd_args))
                self.assertNotEqual(cm.exception.code, 0)
                self.assertIn("alpha", buf_err.getvalue())
            self.assertEqual(calls, [])

        with mock.patch.object(gauto, "run_cmd", side_effect=lambda c, check=True, capture=False: calls.append(list(c)) or mock.Mock(returncode=0, stdout="", stderr="")), \
             mock.patch.object(gauto.time, "sleep", return_value=None):
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "add", "gamma"]))
        run_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_cmds), 1)
        self.assertIn("gemini-auto-gamma", run_cmds[0])
        self.assertIn("6082:6080", run_cmds[0])
        self.assertIn("6082/vnc.html", buf_out.getvalue())

    def test_reload_all_continues_on_partial_failure(self):
        import account_ctx

        gauto = _load_gauto_module()
        account_ctx.add_account("alpha", root=self.root)
        account_ctx.add_account("beta", root=self.root)

        calls = []

        def fake_reload(cmd, check=True, capture=False):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                if "gemini-auto-alpha" in cmd or "gemini-auto-beta" in cmd:
                    return mock.Mock(returncode=0, stdout="running|t\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="")
            if cmd[:2] == ["docker", "exec"] and cmd[2] == "gemini-auto-alpha":
                raise RuntimeError("exec boom")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_reload), \
             mock.patch.object(gauto.time, "sleep", return_value=None), \
             mock.patch.object(gauto.time, "time", side_effect=[0.0, 10.0, 20.0, 30.0]):
            buf_err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(buf_err), self.assertRaises(SystemExit) as cm:
                gauto.cmd_reload(gauto.build_parser().parse_args(["reload", "--all"]))
            self.assertNotEqual(cm.exception.code, 0)
        self.assertTrue(any(c[:3] == ["docker", "exec", "gemini-auto-beta"] for c in calls))
        self.assertIn("alpha", buf_err.getvalue())


    def test_distinct_hostname_and_mac_address_per_account(self):
        import account_ctx
        import gauto_ops

        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)
        calls = []

        def fake_run(cmd, check=True, capture=False):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto_ops, "dockerfile_sha", return_value=""):
            gauto_ops.ensure_container_running(alpha, runner=fake_run)
            gauto_ops.ensure_container_running(beta, runner=fake_run)

        run_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_cmds), 2)
        h_alpha = run_cmds[0][run_cmds[0].index("--hostname") + 1]
        h_beta = run_cmds[1][run_cmds[1].index("--hostname") + 1]
        m_alpha = run_cmds[0][run_cmds[0].index("--mac-address") + 1]
        m_beta = run_cmds[1][run_cmds[1].index("--mac-address") + 1]
        self.assertEqual(h_alpha, "gemini-auto-alpha")
        self.assertEqual(h_beta, "gemini-auto-beta")
        self.assertNotEqual(h_alpha, h_beta)
        self.assertRegex(m_alpha, r"^02:42:ac:11:[0-9a-f]{2}:[0-9a-f]{2}$")
        self.assertRegex(m_beta, r"^02:42:ac:11:[0-9a-f]{2}:[0-9a-f]{2}$")
        self.assertNotEqual(m_alpha, m_beta)
        self.assertNotIn(m_alpha[-5:], ("00:00", "ff:ff"))
        self.assertNotIn(m_beta[-5:], ("00:00", "ff:ff"))



    def test_restart_stop_down_alias_and_help_renders(self):
        import account_ctx
        gauto = _load_gauto_module()

        parser = gauto.build_parser()
        help_text = parser.format_help()
        self.assertIn("restart", help_text)
        self.assertIn("--down", help_text)

        args_down = parser.parse_args(["stop", "--down", "-a", "alpha"])
        self.assertTrue(args_down.kill)

        account_ctx.add_account("alpha", root=self.root)
        docker_calls = []

        def fake_run(cmd, check=False, capture=False, env=None):
            docker_calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                return mock.Mock(returncode=0, stdout="running|img123\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_run), redirect_stdout(io.StringIO()):
            gauto.cmd_restart(parser.parse_args(["restart", "-a", "alpha"]))

        self.assertIn(["docker", "restart", "gemini-auto-alpha"], docker_calls)

    def test_norn05_unless_stopped_and_persistent_guard_defaults(self):
        import account_ctx
        import gauto_ops

        gauto = _load_gauto_module()
        parser = gauto.build_parser()
        args = parser.parse_args(["start", "-a", "alpha"])
        self.assertEqual(args.ttl, 0)
        self.assertEqual(args.idle, 0)

        alpha = account_ctx.add_account("alpha", root=self.root)
        saved = gauto_ops.read_saved_control(alpha)
        self.assertEqual((saved["mode"], saved["ttl_sec"], saved["idle_sec"]), ("guard", 0, 0))

        calls = []

        def fake_run(cmd, check=True, capture=False):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto_ops, "dockerfile_sha", return_value=""):
            gauto_ops.ensure_container_running(alpha, runner=fake_run)

        run_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_cmds), 1)
        self.assertIn("--restart=unless-stopped", run_cmds[0])


if __name__ == "__main__":
    unittest.main()
