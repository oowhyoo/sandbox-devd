import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.ci_watch import CI_WATCH_STATE_FILE, poll_post_push_ci, read_ci_watch_state, record_pending_push
from task.integrator import DEFAULT_AUTO_PUSH_REPOS, integrate_verified_mission
from task.mission import read_missions
from task.patrol import cmd_patrol
from task.repo_guard import prepare_mission_worktree
from task.store import TaskStore


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo_with_origin(base: pathlib.Path, repo_name: str, set_upstream: bool = True) -> tuple:
    origin = base / f"{repo_name}.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo = base / repo_name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    if set_upstream:
        _git(repo, "push", "-u", "origin", "main")
    return repo, origin


class _FakeClient:
    def __init__(self, _sock):
        pass

    def list_leases(self):
        return 200, {"ok": True, "leases": []}

    def get_usage(self, **_kw):
        return 200, {"ok": True, "usage": {}}


class TestNorn29AutoPush(unittest.TestCase):
    def test_default_allowlist_contains_expected_repos(self):
        self.assertIn("sandbox-devd", DEFAULT_AUTO_PUSH_REPOS)
        self.assertIn("leigod-auto-pause", DEFAULT_AUTO_PUSH_REPOS)

    def test_allowlisted_repo_auto_pushes_and_records_pending_ci(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            root = base / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo, origin = _init_repo_with_origin(base, "sandbox-devd", set_upstream=False)

            wt = prepare_mission_worktree(str(repo), "N29-P1", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "feat.py").write_text("ok = True\n", encoding="utf-8")
            _git(wt_dir, "add", "feat.py")
            _git(wt_dir, "commit", "-m", "feat: add feat")

            mission = {
                "id": "N29-P1",
                "repo": str(repo),
                "worktree_branch": wt["branch"],
                "worktree_path": wt["worktree_path"],
            }
            res = integrate_verified_mission(mission, root=root)
            self.assertEqual(res["status"], "INTEGRATED")
            push = res.get("push") or {}
            self.assertEqual(push.get("status"), "PUSHED")
            local_head = _git(repo, "rev-parse", "HEAD")
            origin_head = _git(origin, "rev-parse", "refs/heads/main")
            self.assertEqual(origin_head, local_head)
            self.assertEqual(push.get("pushed_sha"), local_head)
            self.assertEqual(push.get("branch"), "main")
            self.assertEqual(push.get("ci_status"), "PENDING")
            self.assertTrue(push.get("pushed_at"))

            state = read_ci_watch_state(root)
            entries = state.get("entries") or []
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["pushed_sha"], local_head)
            self.assertEqual(entries[0]["branch"], "main")
            self.assertEqual(entries[0]["ci_status"], "PENDING")
            self.assertEqual(entries[0]["repo_name"], "sandbox-devd")
            self.assertTrue((root / CI_WATCH_STATE_FILE).is_file())

    def test_non_allowlisted_repo_skips_auto_push_and_config_override_works(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            root = base / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo, origin = _init_repo_with_origin(base, "other-repo", set_upstream=True)
            before_origin = _git(origin, "rev-parse", "refs/heads/main")

            wt = prepare_mission_worktree(str(repo), "N29-SKIP", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "feat.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt_dir, "add", "feat.py")
            _git(wt_dir, "commit", "-m", "feat: skip push")

            mission = {
                "id": "N29-SKIP",
                "repo": str(repo),
                "worktree_branch": wt["branch"],
                "worktree_path": wt["worktree_path"],
            }
            res = integrate_verified_mission(mission, root=root)
            self.assertEqual(res["status"], "INTEGRATED")
            push = res.get("push") or {}
            self.assertEqual(push.get("status"), "SKIPPED")
            self.assertEqual(push.get("reason"), "not_in_allowlist")
            self.assertEqual(_git(origin, "rev-parse", "refs/heads/main"), before_origin)
            self.assertEqual(read_ci_watch_state(root).get("entries"), [])

            # Opt-in via config.json enables auto-push for custom repo
            (root / "config.json").write_text(
                json.dumps({"version": 1, "auto_push_repos": ["other-repo"]}),
                encoding="utf-8",
            )
            wt2 = prepare_mission_worktree(str(repo), "N29-OPTIN", root / "worktrees")
            wt2_dir = pathlib.Path(wt2["worktree_path"])
            (wt2_dir / "feat2.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt2_dir, "add", "feat2.py")
            _git(wt2_dir, "commit", "-m", "feat: optin push")
            res2 = integrate_verified_mission(
                {"id": "N29-OPTIN", "repo": str(repo), "worktree_branch": wt2["branch"], "worktree_path": wt2["worktree_path"]},
                root=root,
            )
            self.assertEqual((res2.get("push") or {}).get("status"), "PUSHED")
            self.assertEqual(_git(origin, "rev-parse", "refs/heads/main"), _git(repo, "rev-parse", "HEAD"))

    def test_push_failure_records_anomaly_without_corrupting_local_branch(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            root = base / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo, origin = _init_repo_with_origin(base, "leigod-auto-pause", set_upstream=True)

            other = base / "other-clone"
            subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
            _git(other, "config", "user.email", "other@example.com")
            _git(other, "config", "user.name", "Other")
            (other / "remote_only.txt").write_text("remote\n", encoding="utf-8")
            _git(other, "add", "remote_only.txt")
            _git(other, "commit", "-m", "remote diverge")
            _git(other, "push", "origin", "main")
            origin_before = _git(origin, "rev-parse", "refs/heads/main")

            wt = prepare_mission_worktree(str(repo), "N29-FAIL", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "local_only.txt").write_text("local\n", encoding="utf-8")
            _git(wt_dir, "add", "local_only.txt")
            _git(wt_dir, "commit", "-m", "feat: local diverge")

            mission = {
                "id": "N29-FAIL",
                "repo": str(repo),
                "worktree_branch": wt["branch"],
                "worktree_path": wt["worktree_path"],
            }
            res = integrate_verified_mission(mission, root=root)
            self.assertEqual(res["status"], "INTEGRATED")
            local_head = _git(repo, "rev-parse", "HEAD")
            self.assertTrue((repo / "local_only.txt").is_file())
            self.assertEqual(_git(origin, "rev-parse", "refs/heads/main"), origin_before)
            self.assertNotEqual(local_head, origin_before)
            push = res.get("push") or {}
            self.assertEqual(push.get("status"), "FAILED")
            self.assertTrue(push.get("error"))

            state = read_ci_watch_state(root)
            anoms = state.get("push_anomalies") or []
            self.assertEqual(len(anoms), 1)
            self.assertEqual(anoms[0]["kind"], "push_failure")
            self.assertEqual(anoms[0]["repo_name"], "leigod-auto-pause")
            self.assertEqual(anoms[0]["sha"], local_head)


class TestNorn29CiWatch(unittest.TestCase):
    def test_ci_polling_pending_to_success_resets_failure_streak(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            store = TaskStore(root=root)
            record_pending_push(root, {
                "repo": "/tmp/sandbox-devd",
                "repo_name": "sandbox-devd",
                "mission_id": "N29-OK",
                "pushed_sha": "abc1234567890",
                "branch": "feat/gtask-control-plane",
                "pushed_at": "2026-12-27T13:00:00Z",
            })

            responses = [
                (0, json.dumps([{"databaseId": 101, "workflowName": "Harness", "status": "in_progress", "conclusion": "", "url": "https://example.com/101"}]), ""),
                (0, json.dumps([{"databaseId": 101, "workflowName": "Harness", "status": "completed", "conclusion": "success", "url": "https://example.com/101"}]), ""),
            ]

            def fake_runner(_cmd, _cwd):
                return responses.pop(0)

            r1 = poll_post_push_ci(store, opts={"gh_runner": fake_runner, "now_ts": 1798376500.0})
            self.assertEqual(r1["checked"], 1)
            self.assertEqual(r1["pending"], 1)
            self.assertEqual(r1["anomalies"], [])

            r2 = poll_post_push_ci(store, opts={"gh_runner": fake_runner, "now_ts": 1798376560.0})
            self.assertEqual(r2["succeeded"], 1)
            self.assertEqual(r2["anomalies"], [])
            state = read_ci_watch_state(root)
            self.assertEqual(state["entries"][0]["ci_status"], "SUCCESS")
            self.assertEqual(state["consecutive_failures"].get("sandbox-devd"), 0)

    def test_ci_failure_surfaces_patrol_anomaly_and_enqueues_deduplicated_fix_mission(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            (root / "config.json").write_text(json.dumps({"version": 1, "default_account": None}), encoding="utf-8")
            (root / "missions.json").write_text(
                json.dumps({"config": {"enabled": True}, "missions": [], "done_ids": []}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            record_pending_push(root, {
                "repo": "/tmp/sandbox-devd",
                "repo_name": "sandbox-devd",
                "mission_id": "N29-BAD",
                "pushed_sha": "deadbeef123456",
                "branch": "feat/gtask-control-plane",
                "pushed_at": "2026-12-27T13:00:00Z",
            })

            def fake_runner(cmd, _cwd):
                if "list" in cmd:
                    return 0, json.dumps([{
                        "databaseId": 202,
                        "workflowName": "Harness Guardrails",
                        "status": "completed",
                        "conclusion": "failure",
                        "url": "https://github.com/example/sandbox-devd/actions/runs/202",
                    }]), ""
                return 0, ("x" * 3000) + "\nFAIL: TestSomething broke\n", ""

            patrol1 = cmd_patrol(
                store,
                opts={"ci_watch_opts": {"gh_runner": fake_runner, "now_ts": 1798376500.0}},
                client_factory=_FakeClient,
            )
            ci_anoms = [a for a in patrol1["health_anomalies"] if a.get("kind") == "ci_failure"]
            self.assertEqual(len(ci_anoms), 1)
            anom = ci_anoms[0]
            self.assertEqual(anom["pushed_sha"], "deadbeef123456")
            self.assertIn("FAIL: TestSomething broke", anom["failed_log_excerpt"])
            self.assertLessEqual(len(anom["failed_log_excerpt"]), 2000)
            self.assertTrue(anom["fix_mission_id"])
            self.assertFalse(anom["escalated"])

            mdoc = read_missions(root / "missions.json")
            fix_missions = [m for m in mdoc["missions"] if m["id"] == anom["fix_mission_id"]]
            self.assertEqual(len(fix_missions), 1)

            # Second patrol tick does not duplicate the fix mission
            patrol2 = cmd_patrol(
                store,
                opts={"ci_watch_opts": {"gh_runner": fake_runner, "now_ts": 1798376560.0}},
                client_factory=_FakeClient,
            )
            mdoc2 = read_missions(root / "missions.json")
            self.assertEqual(len([m for m in mdoc2["missions"] if m["id"] == anom["fix_mission_id"]]), 1)
            status_doc = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertTrue(any(a.get("kind") == "ci_failure" for a in status_doc.get("health_anomalies") or []))
            self.assertEqual(patrol2["ci_watch"]["enqueued_fix_missions"], [])

    def test_repeated_ci_failures_escalate_to_needs_human_action(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            (root / "config.json").write_text(json.dumps({"version": 1, "default_account": None}), encoding="utf-8")
            (root / "missions.json").write_text(
                json.dumps({"config": {"enabled": True}, "missions": [], "done_ids": []}),
                encoding="utf-8",
            )
            store = TaskStore(root=root)

            def fail_runner(cmd, _cwd):
                if "list" in cmd:
                    return 0, json.dumps([{
                        "databaseId": 303,
                        "workflowName": "Harness",
                        "status": "completed",
                        "conclusion": "failure",
                        "url": "https://example.com/303",
                    }]), ""
                return 0, "FAIL: persistent failure\n", ""

            # Failure #1 -> enqueues fix mission, not escalated
            record_pending_push(root, {
                "repo": "/tmp/sandbox-devd",
                "repo_name": "sandbox-devd",
                "mission_id": "N29-F1",
                "pushed_sha": "1111111aaaaaaa",
                "branch": "feat/gtask-control-plane",
                "pushed_at": "2026-12-27T13:00:00Z",
            })
            p1 = cmd_patrol(
                store,
                opts={"ci_watch_opts": {"gh_runner": fail_runner, "max_auto_fix_attempts": 2, "now_ts": 1798376500.0}},
                client_factory=_FakeClient,
            )
            self.assertEqual(len(p1["ci_watch"]["enqueued_fix_missions"]), 1)
            self.assertFalse(any(h.get("blocker_type") == "CI_FAILURE_ESCALATED" for h in p1["needs_human_action"]))

            # Failure #2 -> escalates to needs_human_action, does NOT enqueue a second fix mission
            record_pending_push(root, {
                "repo": "/tmp/sandbox-devd",
                "repo_name": "sandbox-devd",
                "mission_id": "N29-F2",
                "pushed_sha": "2222222bbbbbbb",
                "branch": "feat/gtask-control-plane",
                "pushed_at": "2026-12-27T13:05:00Z",
            })
            p2 = cmd_patrol(
                store,
                opts={"ci_watch_opts": {"gh_runner": fail_runner, "max_auto_fix_attempts": 2, "now_ts": 1798376800.0}},
                client_factory=_FakeClient,
            )
            self.assertEqual(p2["ci_watch"]["enqueued_fix_missions"], [])
            esc = [h for h in p2["needs_human_action"] if h.get("blocker_type") == "CI_FAILURE_ESCALATED"]
            self.assertEqual(len(esc), 1)
            self.assertEqual(esc[0]["target"], "/tmp/sandbox-devd")

    def test_harness_yml_triggers_on_push_branches(self):
        repo_root = pathlib.Path(__file__).resolve().parents[3]
        wf = (repo_root / ".github" / "workflows" / "harness.yml").read_text(encoding="utf-8")
        self.assertIn("push:", wf)
        self.assertIn("main", wf)
        self.assertIn("feat/gtask-control-plane", wf)
        self.assertIn("github.event_name == 'push'", wf)


if __name__ == "__main__":
    unittest.main()
