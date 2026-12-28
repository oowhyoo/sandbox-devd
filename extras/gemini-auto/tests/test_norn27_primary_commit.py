import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.blocker_routing import collect_needs_human_action
from task.integrator import integrate_verified_mission
from task.mission import cmd_mission, read_missions
from task.primary_commit import (
    build_conventional_commit_message,
    commit_primary_checkout,
    find_guarded_files,
    find_secret_files,
    handle_repo_cli,
    prune_resolved_dirty_anomalies,
    reconcile_needs_merge_missions,
    scan_lines_for_secrets,
)
from task.repo_guard import inspect_repo_state, prepare_mission_worktree
from task.store import TaskStore


def _init_repo(repo: pathlib.Path, with_harness: bool = True, harness_rc: int = 0) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\nimport app\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertGreaterEqual(app.VALUE, 1)\n",
        encoding="utf-8",
    )
    if with_harness:
        (repo / "ops").mkdir(exist_ok=True)
        hpath = repo / "ops" / "verify-harness.sh"
        hpath.write_text(f"#!/usr/bin/env bash\nexit {harness_rc}\n", encoding="utf-8")
        hpath.chmod(hpath.stat().st_mode | stat.S_IXUSR)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: init"], cwd=str(repo), check=True, capture_output=True)


class TestNorn27PrimaryCommit(unittest.TestCase):
    def test_pure_guards_and_commit_message(self):
        self.assertEqual(
            find_guarded_files(["ops/verify-harness.sh", "extras/gemini-auto/ops/verify-harness.sh", "task/a.py"]),
            ["extras/gemini-auto/ops/verify-harness.sh", "ops/verify-harness.sh"],
        )
        self.assertEqual(
            find_secret_files([".env", ".env.prod", ".env.example", "secrets/key.txt", "tls.pem", "app.py"]),
            [".env", ".env.prod", "secrets/key.txt", "tls.pem"],
        )
        findings = scan_lines_for_secrets(["AWS_KEY = 'AKIAIOSFODNN7EXAMPLE'", "API_KEY = 'placeholder_value_1234'"])
        self.assertEqual([f["kind"] for f in findings], ["aws_access_key"])
        msg = build_conventional_commit_message(["tests/test_a.py", "tests/test_b.py"])
        self.assertTrue(msg.startswith("test(tests): auto-commit primary checkout changes (2 files)"))

    def test_clean_auto_commit_and_needs_merge_unblock(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo)
            store = TaskStore(root=root)

            wt = prepare_mission_worktree(str(repo), "N27-OK", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "feature.py").write_text("FEAT = True\n", encoding="utf-8")
            subprocess.run(["git", "add", "feature.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: add feature"], cwd=str(wt_dir), check=True, capture_output=True)

            # Dirty primary checkout on unrelated tracked file
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [{
                        "id": "N27-OK",
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "title": "Unblock test",
                        "worktree_path": wt["worktree_path"],
                        "worktree_branch": wt["branch"],
                        "integration": {"status": "NEEDS_MERGE", "reason": "primary_checkout_dirty", "branch": wt["branch"]},
                    }],
                }),
                encoding="utf-8",
            )

            # Patrol/reconcile auto-commits primary checkout and retries integration -> DONE
            rec = reconcile_needs_merge_missions(store)
            self.assertEqual(rec["integrated_ids"], ["N27-OK"])
            self.assertEqual(len(rec["committed_repos"]), 1)
            self.assertFalse(inspect_repo_state(str(repo))["dirty"])
            self.assertTrue((repo / "feature.py").is_file())
            self.assertIn("VALUE = 2", (repo / "app.py").read_text(encoding="utf-8"))
            self.assertFalse(wt_dir.exists())

            # Resolved anomaly pruning clears stale repo_dirty_working_tree
            anoms = [{"kind": "repo_dirty_working_tree", "repo": str(repo)}, {"kind": "other", "repo": str(repo)}]
            prune_resolved_dirty_anomalies(anoms, rec["committed_repos"])
            self.assertEqual([a["kind"] for a in anoms], ["other"])

            # Needs-human-action list is now empty
            mdoc = read_missions(root / "missions.json") or {}
            nha = collect_needs_human_action({"missions": mdoc.get("missions") or [], "health_anomalies": anoms})
            self.assertEqual(nha, [])

    def test_integrator_opt_in_auto_commit_primary(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo)
            wt = prepare_mission_worktree(str(repo), "N27-DIRECT", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "mod.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "mod.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: mod"], cwd=str(wt_dir), check=True, capture_output=True)

            (repo / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
            mission = {"id": "N27-DIRECT", "repo": str(repo), "worktree_path": wt["worktree_path"], "worktree_branch": wt["branch"]}
            res = integrate_verified_mission(mission, auto_commit_primary=True)
            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["primary_commit"]["status"], "COMMITTED")
            self.assertTrue((repo / "mod.py").is_file())

    def test_halt_on_test_failure_and_harness_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo)
            store = TaskStore(root=root)

            # Break unit test in dirty primary checkout
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            res = commit_primary_checkout(str(repo))
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "HALTED")
            self.assertEqual(res["reason"], "test_suite_failed")
            self.assertTrue(inspect_repo_state(str(repo))["dirty"])

            # Failing harness gate
            repo2 = pathlib.Path(td) / "repo2"
            _init_repo(repo2, with_harness=True, harness_rc=2)
            (repo2 / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            res2 = commit_primary_checkout(str(repo2))
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["reason"], "harness_gate_failed")
            self.assertTrue(inspect_repo_state(str(repo2))["dirty"])

            # Verify patrol reconcile dispatches merge_agent + single-flight/cooldown skips duplicate run
            wt = prepare_mission_worktree(str(repo), "N27-FAIL", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "feat_fail.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "feat_fail.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: fail branch"], cwd=str(wt_dir), check=True, capture_output=True)
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [{
                        "id": "N27-FAIL",
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_path": wt["worktree_path"],
                        "worktree_branch": wt["branch"],
                        "integration": {"status": "NEEDS_MERGE", "reason": "primary_checkout_dirty"},
                    }],
                }),
                encoding="utf-8",
            )
            with patch("task.service.cmd_new", return_value={"ok": True, "task_id": "t_mq_fail"}) as m_new:
                r1 = reconcile_needs_merge_missions(store)
                self.assertEqual(len(r1["dispatched_agents"]), 1)
                self.assertEqual(r1["dispatched_agents"][0]["reason"], "primary_commit_test_suite_failed")
                r2 = reconcile_needs_merge_missions(store)
                self.assertTrue(r2["active_agents"] or r2["skipped_cooldown"])
            m_new.assert_called_once()

    def test_halt_on_guarded_harness_file_and_secrets_and_git_hook(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Guarded harness file modified
            repo_g = pathlib.Path(td) / "repo_g"
            _init_repo(repo_g)
            (repo_g / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# tampered\nexit 0\n", encoding="utf-8")
            res_g = commit_primary_checkout(str(repo_g))
            self.assertEqual(res_g["status"], "HALTED")
            self.assertEqual(res_g["reason"], "guarded_harness_files_modified")

            # 2. .env secret file rejection
            repo_e = pathlib.Path(td) / "repo_e"
            _init_repo(repo_e)
            (repo_e / "app.py").write_text("VALUE = 9\n", encoding="utf-8")
            (repo_e / ".env").write_text("DB_PASSWORD=supersecretvalue123\n", encoding="utf-8")
            res_e = commit_primary_checkout(str(repo_e))
            self.assertEqual(res_e["status"], "HALTED")
            self.assertEqual(res_e["reason"], "secret_or_env_file_detected")

            # 3. Plaintext secret in tracked diff rejection
            repo_s = pathlib.Path(td) / "repo_s"
            _init_repo(repo_s)
            (repo_s / "app.py").write_text("VALUE = 9\nAWS = 'AKIAIOSFODNN7EXAMPLE'\n", encoding="utf-8")
            res_s = commit_primary_checkout(str(repo_s))
            self.assertEqual(res_s["status"], "HALTED")
            self.assertEqual(res_s["reason"], "plaintext_secret_detected")

            # 4. Pre-commit git hook is ALWAYS enforced (never --no-verify)
            repo_h = pathlib.Path(td) / "repo_h"
            _init_repo(repo_h)
            hook = repo_h / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/usr/bin/env bash\necho 'hook blocked' >&2\nexit 1\n", encoding="utf-8")
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            (repo_h / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
            res_h = commit_primary_checkout(str(repo_h))
            self.assertEqual(res_h["status"], "HALTED")
            self.assertEqual(res_h["reason"], "git_commit_hook_failed")
            self.assertIn("hook blocked", res_h.get("error", ""))

    def test_merge_conflict_escalates_and_cli_and_split_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo)
            store = TaskStore(root=root)

            wt = prepare_mission_worktree(str(repo), "N27-CONF", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "app.py").write_text("VALUE = 100\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: value 100"], cwd=str(wt_dir), check=True, capture_output=True)

            # Conflicting edit in primary checkout
            (repo / "app.py").write_text("VALUE = 200\n", encoding="utf-8")
            res = integrate_verified_mission(
                {"id": "N27-CONF", "repo": str(repo), "worktree_path": wt["worktree_path"], "worktree_branch": wt["branch"]},
                auto_commit_primary=True,
            )
            self.assertEqual(res["status"], "NEEDS_MERGE")
            self.assertEqual(res["reason"], "cherry_pick_conflict")
            self.assertEqual(res["primary_commit"]["status"], "COMMITTED")

            # Oversized diff halts in pure Tier 0 (delegated to MergeQueueController Tier 1)
            (repo / "app.py").write_text("VALUE = 201\n", encoding="utf-8")
            with patch("task.service.cmd_new", return_value={"ok": True, "task_id": "t_split_1"}) as m_new:
                split_res = commit_primary_checkout(str(repo), opts={"max_files": 0, "max_lines": 1, "store": store, "allow_split_dispatch": True})
            self.assertEqual(split_res["status"], "HALTED")
            self.assertEqual(split_res["reason"], "diff_too_large_for_auto_commit")
            m_new.assert_not_called()

            # CLI `gtask repo commit <repo>` smoke test
            repo_str = str(repo)

            class _Args:
                repo = repo_str
                message = "chore(repo): manual cli commit"
                include_untracked = False
                dry_run = False
                allow_split = False
                integrate = False
                test_cmd = ""
                harness_cmd = ""
                json = True

            doc, summary, rc = handle_repo_cli(_Args(), store=store)
            self.assertEqual(rc, 0)
            self.assertEqual(doc["status"], "COMMITTED")
            self.assertIn("COMMITTED", summary)

    def test_hook_failure_rolls_back_staging_split_suppresses_human_action_and_pytest_detect(self):
        from task.patrol import _control_role_of_task, _is_superseded_control, _should_reclaim_completed_control
        from task.primary_commit import _detect_verification_gates

        with tempfile.TemporaryDirectory() as td:
            # 1. Pre-commit hook failure must restore prior unstaged state (PB-03)
            repo_h = pathlib.Path(td) / "repo_hook"
            _init_repo(repo_h)
            hook = repo_h / ".git" / "hooks" / "pre-commit"
            hook.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            (repo_h / "app.py").write_text("VALUE = 11\n", encoding="utf-8")
            res_h = commit_primary_checkout(str(repo_h))
            self.assertEqual(res_h["status"], "HALTED")
            self.assertEqual(res_h["reason"], "git_commit_hook_failed")
            st_after = inspect_repo_state(str(repo_h))
            self.assertEqual(st_after["staged_files"], [])
            self.assertIn("app.py", st_after["unstaged_files"])

            # 2. DISPATCHED_SPLIT suppresses needs_human_action; HALTED surfaces exact reason
            split_mission = {
                "id": "M-SPLIT",
                "status": "NEEDS_MERGE",
                "repo": str(repo_h),
                "integration": {
                    "status": "NEEDS_MERGE",
                    "reason": "primary_checkout_dirty",
                    "primary_commit": {"status": "DISPATCHED_SPLIT", "reason": "diff_requires_split", "task_id": "t_split_9"},
                },
            }
            self.assertEqual(collect_needs_human_action({"missions": [split_mission]}), [])
            halted_mission = {
                "id": "M-HALT",
                "status": "NEEDS_MERGE",
                "repo": str(repo_h),
                "integration": {
                    "status": "NEEDS_MERGE",
                    "reason": "primary_checkout_dirty",
                    "primary_commit": {"status": "HALTED", "reason": "test_suite_failed"},
                    "primary_commit_halt_reason": "test_suite_failed",
                },
            }
            nha = collect_needs_human_action({"missions": [halted_mission]})
            self.assertEqual(len(nha), 1)
            self.assertEqual(nha[0]["details"]["reason"], "test_suite_failed")

            # 3. Pytest auto-detection when pyproject.toml configures [tool.pytest
            repo_pt = pathlib.Path(td) / "repo_pytest"
            _init_repo(repo_pt, with_harness=False)
            (repo_pt / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n", encoding="utf-8")
            gates = _detect_verification_gates(repo_pt, repo_pt, {})
            self.assertTrue(any(kind == "test" and "pytest" in cmd for kind, _, cmd in gates))

            # 4. commit_worker recognized as control role for lease reclamation
            rec = {"task_id": "t_cw1", "role": "commit_worker", "auto_release": True}
            role = _control_role_of_task(rec, {})
            self.assertEqual(role, "commit_worker")
            self.assertTrue(_is_superseded_control(role, "t_cw1", {}))
            self.assertTrue(_should_reclaim_completed_control(role, rec, {}))


    def test_gate_failure_dispatches_commit_worker_with_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            _init_repo(repo, with_harness=True, harness_rc=2)
            store = TaskStore(root=root)
            (repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            wt = prepare_mission_worktree(str(repo), "N27-GATE", root / "worktrees")
            wt_dir = pathlib.Path(wt["worktree_path"])
            (wt_dir / "feat_gate.py").write_text("G = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "feat_gate.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: gate branch"], cwd=str(wt_dir), check=True, capture_output=True)
            (root / "missions.json").write_text(
                json.dumps({
                    "config": {"enabled": True},
                    "missions": [{
                        "id": "N27-GATE",
                        "status": "NEEDS_MERGE",
                        "repo": str(repo),
                        "worktree_path": wt["worktree_path"],
                        "worktree_branch": wt["branch"],
                        "integration": {"status": "NEEDS_MERGE", "reason": "primary_commit_harness_gate_failed"},
                    }],
                }),
                encoding="utf-8",
            )
            with patch("task.service.cmd_new", return_value={"ok": True, "task_id": "t_cw_gate"}) as m_new:
                r1 = reconcile_needs_merge_missions(store)
                r2 = reconcile_needs_merge_missions(store)
            m_new.assert_called_once()
            spec = m_new.call_args.args[1]
            self.assertEqual(spec["role"], "merge_agent")
            self.assertIn("N27-GATE", spec["prompt"])
            self.assertEqual(len(r1["dispatched_agents"]), 1)
            self.assertTrue(r2["active_agents"] or r2["skipped_cooldown"])


if __name__ == "__main__":
    unittest.main()
