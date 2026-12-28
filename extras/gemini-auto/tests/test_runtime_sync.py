import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.integrator import integrate_verified_mission
from task.repo_guard import prepare_mission_worktree
from task.runtime_sync import (
    MINDMIRROR_NVM_BIN,
    RUNTIME_SYNC_WHITELIST,
    maybe_sync_local_runtime,
)


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> types.SimpleNamespace:
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(base: pathlib.Path, repo_name: str) -> pathlib.Path:
    repo = base / repo_name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "init")
    return repo


class TestRuntimeSync(unittest.TestCase):
    def test_whitelist_contains_expected_local_preview_repos(self):
        self.assertIn("/home/ffmx_debian/projects/mindmirror-platform", RUNTIME_SYNC_WHITELIST)
        self.assertIn("/home/ffmx_debian/projects/home-hub", RUNTIME_SYNC_WHITELIST)
        self.assertIn("/home/ffmx_debian/projects/img-sorter", RUNTIME_SYNC_WHITELIST)

    def test_whitelist_miss_skips_cleanly(self):
        calls = []
        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/unknown-repo"),
            "/home/ffmx_debian/projects/unknown-repo",
            {"id": "M-1"},
            ["src/main.py"],
            opts={
                "runner": lambda *a, **kw: calls.append(("run", a)),
                "prober": lambda *a, **kw: calls.append(("probe", a)),
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SKIPPED")
        self.assertEqual(res["reason"], "not_whitelisted")
        self.assertEqual(calls, [])

    def test_docs_and_tests_only_changes_skip_cleanly(self):
        calls = []
        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/mindmirror-platform"),
            "/home/ffmx_debian/projects/mindmirror-platform",
            {"id": "M-2"},
            ["docs/README.md", "tests/test_api.py", "AGENTS.md"],
            opts={
                "runner": lambda *a, **kw: calls.append(("run", a)),
                "prober": lambda *a, **kw: calls.append(("probe", a)),
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SKIPPED")
        self.assertEqual(res["reason"], "no_trigger_paths")
        self.assertEqual(calls, [])

    def test_kill_switch_env_skips_cleanly(self):
        calls = []
        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/home-hub"),
            "/home/ffmx_debian/projects/home-hub",
            {"id": "M-3"},
            ["src/server.py"],
            opts={
                "runner": lambda *a, **kw: calls.append(("run", a)),
                "prober": lambda *a, **kw: calls.append(("probe", a)),
                "env": {"NORN_DISABLE_RUNTIME_SYNC": "1"},
            },
        )
        self.assertEqual(res["status"], "SKIPPED")
        self.assertEqual(res["reason"], "disabled_by_env")
        self.assertEqual(calls, [])

    def test_inactive_service_skips_without_cold_starting(self):
        calls = []

        def fake_runner(cmd, cwd, env, timeout):
            calls.append(cmd)
            return _proc(returncode=3, stdout="inactive\n")

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/mindmirror-platform"),
            "/home/ffmx_debian/projects/mindmirror-platform",
            {"id": "M-4"},
            ["frontend/src/App.tsx", "src/main.py"],
            opts={
                "runner": fake_runner,
                "prober": lambda url, timeout: 200,
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SKIPPED")
        self.assertEqual(res["reason"], "service_not_active")
        self.assertEqual(calls, [["systemctl", "--user", "is-active", "mindmirror-dev.service"]])

    def test_mindmirror_frontend_and_src_builds_restarts_and_probes_with_retry(self):
        run_calls = []
        probe_calls = []
        probe_responses = [OSError("connection refused"), 502, 302]

        def fake_runner(cmd, cwd, env, timeout):
            run_calls.append((cmd, str(cwd), env.get("PATH", ""), timeout))
            if cmd[:3] == ["systemctl", "--user", "is-active"]:
                return _proc(0, "active\n")
            return _proc(0, "ok\n")

        def fake_prober(url, timeout):
            probe_calls.append(url)
            nxt = probe_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/mindmirror-platform"),
            "/home/ffmx_debian/projects/mindmirror-platform",
            {"id": "M-5"},
            ["frontend/src/index.tsx", "src/api.py"],
            opts={
                "runner": fake_runner,
                "prober": fake_prober,
                "sleep": lambda _s: None,
                "env": {"PATH": "/usr/bin:/bin"},
            },
        )
        self.assertEqual(res["status"], "SYNCED")
        self.assertTrue(res["built"])
        self.assertTrue(res["restarted"])
        self.assertEqual(res["probe_status"], 302)
        self.assertEqual(res["probe_url"], "http://127.0.0.1:8000/admin/preview")
        self.assertEqual(len(run_calls), 3)
        self.assertEqual(run_calls[0][0], ["systemctl", "--user", "is-active", "mindmirror-dev.service"])
        self.assertEqual(run_calls[1][0], ["pnpm", "--dir", "frontend", "build"])
        self.assertTrue(run_calls[1][2].startswith(MINDMIRROR_NVM_BIN))
        self.assertEqual(run_calls[1][3], 180)
        self.assertEqual(run_calls[2][0], ["systemctl", "--user", "restart", "mindmirror-dev.service"])
        self.assertEqual(run_calls[2][3], 20)
        self.assertEqual(probe_calls, ["http://127.0.0.1:8000/admin/preview"] * 3)

    def test_mindmirror_src_only_skips_build_and_restarts_and_probes(self):
        run_calls = []

        def fake_runner(cmd, cwd, env, timeout):
            run_calls.append(cmd)
            if cmd[:3] == ["systemctl", "--user", "is-active"]:
                return _proc(0, "active\n")
            return _proc(0, "ok\n")

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/mindmirror-platform"),
            "/home/ffmx_debian/projects/mindmirror-platform",
            {"id": "M-6"},
            ["src/routes.py"],
            opts={
                "runner": fake_runner,
                "prober": lambda url, timeout: 200,
                "sleep": lambda _s: None,
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SYNCED")
        self.assertFalse(res["built"])
        self.assertTrue(res["restarted"])
        self.assertEqual(res["probe_status"], 200)
        self.assertEqual(
            run_calls,
            [
                ["systemctl", "--user", "is-active", "mindmirror-dev.service"],
                ["systemctl", "--user", "restart", "mindmirror-dev.service"],
            ],
        )

    def test_home_hub_sync_restarts_and_probes_200(self):
        run_calls = []
        probe_urls = []

        def fake_runner(cmd, cwd, env, timeout):
            run_calls.append(cmd)
            return _proc(0, "active\n" if "is-active" in cmd else "")

        def fake_prober(url, timeout):
            probe_urls.append(url)
            return 200

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/home-hub"),
            "/home/ffmx_debian/projects/home-hub",
            {"id": "M-7"},
            ["templates/index.html"],
            opts={
                "runner": fake_runner,
                "prober": fake_prober,
                "sleep": lambda _s: None,
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SYNCED")
        self.assertFalse(res["built"])
        self.assertTrue(res["restarted"])
        self.assertEqual(res["unit"], "home-hub.service")
        self.assertEqual(probe_urls, ["http://127.0.0.1:8090/api/snapshot"])
        self.assertEqual(
            run_calls,
            [
                ["systemctl", "--user", "is-active", "home-hub.service"],
                ["systemctl", "--user", "restart", "home-hub.service"],
            ],
        )

    def test_img_sorter_sync_restarts_and_probes_200_or_302(self):
        run_calls = []
        probe_urls = []

        def fake_runner(cmd, cwd, env, timeout):
            run_calls.append(cmd)
            return _proc(0, "active\n" if "is-active" in cmd else "")

        def fake_prober(url, timeout):
            probe_urls.append(url)
            return 302

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/img-sorter"),
            "/home/ffmx_debian/projects/img-sorter",
            {"id": "M-8"},
            ["web/app.js"],
            opts={
                "runner": fake_runner,
                "prober": fake_prober,
                "sleep": lambda _s: None,
                "env": {},
            },
        )
        self.assertEqual(res["status"], "SYNCED")
        self.assertEqual(res["unit"], "img-sorter-web.service")
        self.assertEqual(res["probe_status"], 302)
        self.assertEqual(probe_urls, ["http://127.0.0.1:8095/"])
        self.assertEqual(
            run_calls,
            [
                ["systemctl", "--user", "is-active", "img-sorter-web.service"],
                ["systemctl", "--user", "restart", "img-sorter-web.service"],
            ],
        )

    def test_build_failure_returns_structured_failed_without_restart(self):
        run_calls = []

        def fake_runner(cmd, cwd, env, timeout):
            run_calls.append(cmd)
            if "is-active" in cmd:
                return _proc(0, "active\n")
            return _proc(1, "", "vite build error")

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/mindmirror-platform"),
            "/home/ffmx_debian/projects/mindmirror-platform",
            {"id": "M-9"},
            ["frontend/src/App.tsx"],
            opts={
                "runner": fake_runner,
                "prober": lambda url, timeout: self.fail("prober should not be called"),
                "env": {},
            },
        )
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(res["step"], "build")
        self.assertIn("vite build error", res["error"])
        self.assertEqual(len(run_calls), 2)

    def test_restart_failure_returns_structured_failed_without_probe(self):
        def fake_runner(cmd, cwd, env, timeout):
            if "is-active" in cmd:
                return _proc(0, "active\n")
            return _proc(1, "", "systemd restart failed")

        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/home-hub"),
            "/home/ffmx_debian/projects/home-hub",
            {"id": "M-10"},
            ["home_hub/routes.py"],
            opts={
                "runner": fake_runner,
                "prober": lambda url, timeout: self.fail("prober should not be called"),
                "env": {},
            },
        )
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(res["step"], "restart")
        self.assertIn("systemd restart failed", res["error"])

    def test_probe_failure_returns_structured_failed(self):
        def fake_runner(cmd, cwd, env, timeout):
            return _proc(0, "active\n" if "is-active" in cmd else "")

        ticks = iter([0.0, 4.0, 8.0, 11.0])
        res = maybe_sync_local_runtime(
            pathlib.Path("/home/ffmx_debian/projects/home-hub"),
            "/home/ffmx_debian/projects/home-hub",
            {"id": "M-11"},
            ["static/app.css"],
            opts={
                "runner": fake_runner,
                "prober": lambda url, timeout: 302,  # home-hub accepts only 200
                "sleep": lambda _s: None,
                "clock": lambda: next(ticks, 12.0),
                "env": {},
            },
        )
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(res["step"], "probe")
        self.assertIn("302", res["error"])

    def test_integrator_wires_runtime_sync_on_primary_merge_without_reverting_on_failure(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            root = base / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = _init_repo(base, "demo-preview")
            wt = prepare_mission_worktree(str(repo), "SYNC-1", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
            _git(wt_dir, "add", "src/app.py")
            _git(wt_dir, "commit", "-m", "feat: update app")
            wt_head = _git(wt_dir, "rev-parse", "HEAD")

            mission = {
                "id": "SYNC-1",
                "repo": str(repo),
                "worktree_branch": wt["branch"],
                "worktree_path": wt["worktree_path"],
            }
            fake_sync = {"status": "FAILED", "step": "probe", "error": "http 503"}
            with mock.patch("task.integrator.maybe_sync_local_runtime", return_value=fake_sync) as m_sync:
                res = integrate_verified_mission(mission, root=root, push_opts={"auto_push_repos": ()})

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["runtime_sync"], fake_sync)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), wt_head)
            m_sync.assert_called_once()
            args, _kwargs = m_sync.call_args
            self.assertEqual(args[0].resolve(), repo.resolve())
            self.assertIn("src/app.py", args[3])

    def test_integrator_wires_runtime_sync_on_primary_commit_retry_path(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            root = base / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = _init_repo(base, "demo-preview-retry")
            wt = prepare_mission_worktree(str(repo), "SYNC-2", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "src" / "feature.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt_dir, "add", "src/feature.py")
            _git(wt_dir, "commit", "-m", "feat: add feature")

            # Make primary checkout dirty on a non-colliding file to trigger _retry_after_primary_commit
            (repo / "notes.txt").write_text("wip\n", encoding="utf-8")
            _git(repo, "add", "notes.txt")

            mission = {
                "id": "SYNC-2",
                "repo": str(repo),
                "worktree_branch": wt["branch"],
                "worktree_path": wt["worktree_path"],
            }
            fake_sync = {"status": "SYNCED", "unit": "demo.service", "probe_status": 200}
            with mock.patch("task.integrator.maybe_sync_local_runtime", return_value=fake_sync) as m_sync:
                res = integrate_verified_mission(
                    mission,
                    auto_commit_primary=True,
                    root=root,
                    push_opts={"auto_push_repos": ()},
                )

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["runtime_sync"], fake_sync)
            m_sync.assert_called_once()
            args, _kwargs = m_sync.call_args
            self.assertIn("src/feature.py", args[3])


if __name__ == "__main__":
    unittest.main()
