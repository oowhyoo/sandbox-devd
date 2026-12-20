import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))


def _load_gauto_module():
    loader = importlib.machinery.SourceFileLoader("gauto_cli_acct", str(REPO_DIR / "gauto"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestAccountContextAndCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name) / "gauto-root"
        self.env_patch = mock.patch.dict(os.environ, {"GAUTO_ROOT": str(self.root)}, clear=False)
        self.env_patch.start()
        os.environ.pop("GAUTO_ACCOUNT", None)

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_ac1_add_isolation_ports_and_default(self):
        import account_ctx

        alpha = account_ctx.add_account("alpha", root=self.root, note="primary")
        beta = account_ctx.add_account("beta", root=self.root, note="secondary")

        self.assertEqual(alpha.name, "alpha")
        self.assertEqual(beta.name, "beta")
        self.assertEqual(alpha.vnc_port, 6080)
        self.assertEqual(beta.vnc_port, 6081)
        self.assertEqual(alpha.container_name, "gemini-auto-alpha")
        self.assertEqual(beta.container_name, "gemini-auto-beta")
        self.assertNotEqual(alpha.account_dir, beta.account_dir)

        for ctx in (alpha, beta):
            self.assertTrue(ctx.meta_file.is_file())
            for sub in ("profile", "state", "home", "history", "swarms"):
                self.assertTrue((ctx.account_dir / sub).is_dir())
            meta = json.loads(ctx.meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta["name"], ctx.name)
            self.assertEqual(meta["vnc_port"], ctx.vnc_port)
            self.assertTrue(meta["created_at"])

        cfg = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg, {"version": 1, "default_account": "alpha"})

    def test_invalid_name_duplicate_and_port_conflict_rejected_cleanly(self):
        import account_ctx

        for bad in ("", "../escape", "Alpha!", "-leading", "a" * 33, "has space"):
            with self.assertRaises(account_ctx.AccountError):
                account_ctx.add_account(bad, root=self.root)
        self.assertFalse((self.root / "accounts").exists())

        account_ctx.add_account("alpha", root=self.root, port=6090)
        with self.assertRaises(account_ctx.AccountError) as dup_cm:
            account_ctx.add_account("alpha", root=self.root)
        self.assertIn("alpha", str(dup_cm.exception))

        with self.assertRaises(account_ctx.AccountError) as port_cm:
            account_ctx.add_account("beta", root=self.root, port=6090)
        self.assertIn("alpha", str(port_cm.exception))
        self.assertFalse((self.root / "accounts" / "beta").exists())

    def test_ac2_resolution_precedence_and_errors(self):
        import account_ctx

        with self.assertRaises(account_ctx.AccountError) as empty_cm:
            account_ctx.resolve_account(root=self.root, env={})
        self.assertIn("ERR_NO_ACCOUNT", str(empty_cm.exception))

        account_ctx.add_account("alpha", root=self.root)
        account_ctx.add_account("beta", root=self.root)
        account_ctx.add_account("gamma", root=self.root)

        self.assertEqual(
            account_ctx.resolve_account(explicit="gamma", root=self.root, env={"GAUTO_ACCOUNT": "beta"}).name,
            "gamma",
        )
        self.assertEqual(
            account_ctx.resolve_account(explicit=None, root=self.root, env={"GAUTO_ACCOUNT": "beta"}).name,
            "beta",
        )
        self.assertEqual(
            account_ctx.resolve_account(explicit=None, root=self.root, env={}).name,
            "alpha",
        )

        with self.assertRaises(account_ctx.AccountError) as unk_cm:
            account_ctx.resolve_account(explicit="nope", root=self.root, env={})
        msg = str(unk_cm.exception)
        self.assertIn("alpha", msg)
        self.assertIn("beta", msg)
        self.assertIn("gamma", msg)

    def test_ac3_cli_add_ls_and_non_destructive_use(self):
        gauto = _load_gauto_module()
        docker_calls = []

        def fake_run_cmd(cmd, check=True, capture=False):
            docker_calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                if "gemini-auto-alpha" in cmd:
                    return mock.Mock(returncode=0, stdout="running\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_run_cmd):
            buf = io.StringIO()
            with redirect_stdout(buf):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "ls", "--json"]))
            self.assertEqual(json.loads(buf.getvalue()), [])

            buf_empty = io.StringIO()
            with redirect_stdout(buf_empty):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "ls"]))
            self.assertIn("gauto account add", buf_empty.getvalue())

            with redirect_stdout(io.StringIO()):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "add", "alpha", "--no-login"]))
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "add", "beta", "--no-login", "--note", "work"]))

            alpha_status = self.root / "accounts" / "alpha" / "state" / "status.json"
            alpha_status.write_text(
                json.dumps({
                    "mode": "guard",
                    "auth_state": "OK",
                    "signed_in_account": "Alice Example",
                    "tabs": [{"role": "LEASED", "state": "WORKING"}, {"role": "HUB", "state": "WATCHING"}],
                }),
                encoding="utf-8",
            )

            docker_calls.clear()
            with redirect_stdout(io.StringIO()):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "use", "beta"]))
            self.assertFalse(any(c[:2] in (["docker", "stop"], ["docker", "pause"]) for c in docker_calls))
            cfg = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["default_account"], "beta")

            buf_ls = io.StringIO()
            with redirect_stdout(buf_ls):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "ls", "--json"]))
            rows = json.loads(buf_ls.getvalue())
            self.assertEqual([r["name"] for r in rows], ["alpha", "beta"])
            by_name = {r["name"]: r for r in rows}
            self.assertFalse(by_name["alpha"]["default"])
            self.assertTrue(by_name["beta"]["default"])
            self.assertEqual(by_name["alpha"]["container_state"], "running")
            self.assertEqual(by_name["alpha"]["active_leases"], 1)
            self.assertEqual(by_name["alpha"]["signed_in_account"], "Alice Example")
            self.assertEqual(by_name["beta"]["container_state"], "stopped")
            self.assertIsNone(by_name["beta"]["signed_in_account"])

            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "ls"]))
            self.assertIn("* beta", buf_txt.getvalue())
            self.assertIn("Alice Example", buf_txt.getvalue())

    def test_ac6_cli_rm_guardrails_and_default_reassignment(self):
        gauto = _load_gauto_module()
        state_map = {"gemini-auto-alpha": "running", "gemini-auto-beta": "exited"}
        docker_calls = []

        def fake_run_cmd(cmd, check=True, capture=False):
            docker_calls.append(list(cmd))
            if cmd[:2] == ["docker", "inspect"]:
                name = cmd[-1]
                st = state_map.get(name, "")
                if st:
                    return mock.Mock(returncode=0, stdout=f"{st}\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="No such object")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(gauto, "run_cmd", side_effect=fake_run_cmd):
            with redirect_stdout(io.StringIO()):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "add", "alpha", "--no-login"]))
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "add", "beta", "--no-login"]))

            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "rm", "alpha"]))
            self.assertNotEqual(cm.exception.code, 0)
            self.assertTrue((self.root / "accounts" / "alpha").exists())

            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "rm", "alpha", "--yes"]))
            self.assertNotEqual(cm.exception.code, 0)
            self.assertTrue((self.root / "accounts" / "alpha").exists())

            state_map["gemini-auto-alpha"] = "exited"
            alpha_status = self.root / "accounts" / "alpha" / "state" / "status.json"
            alpha_status.write_text(json.dumps({"active_leases": 2}), encoding="utf-8")
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "rm", "alpha", "--yes"]))
            self.assertNotEqual(cm.exception.code, 0)
            self.assertTrue((self.root / "accounts" / "alpha").exists())

            alpha_status.write_text(json.dumps({"active_leases": 0}), encoding="utf-8")
            docker_calls.clear()
            with redirect_stdout(io.StringIO()):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "rm", "alpha", "--yes"]))
            self.assertFalse((self.root / "accounts" / "alpha").exists())
            self.assertIn(["docker", "rm", "-f", "gemini-auto-alpha"], docker_calls)
            cfg = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["default_account"], "beta")

            with redirect_stdout(io.StringIO()):
                gauto.cmd_account(gauto.build_parser().parse_args(["account", "rm", "beta", "--yes"]))
            cfg = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
            self.assertIsNone(cfg["default_account"])


if __name__ == "__main__":
    unittest.main()
