import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.dag_kernel import (
    AccountBudget,
    WakeTrigger,
    mission_from_dict,
    plan_dispatch,
    resolve_ready_missions,
)
from task.integrator import integrate_verified_mission, requeue_integration_repair


def _healthy_account(name: str = "acct-1") -> AccountBudget:
    return AccountBudget(
        name=name,
        running=True,
        auth_state="OK",
        current_pct=10.0,
        weekly_pct=10.0,
        usage_fresh=True,
        active_leases=0,
        max_leases=2,
    )


class TestIntegratorRepairRequeue(unittest.TestCase):
    def test_conflict_requeue_at_max_attempts_bumps_budget_and_is_dispatchable(self):
        target = {
            "id": "NORN-SUBMIT-VERIFY-01",
            "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd",
            "model": "neon",
            "attempts": 3,
            "max_attempts": 3,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-submit-verify-01",
            "worktree_path": "/tmp/wt-norn-submit-verify-01",
        }
        int_res = {
            "status": "NEEDS_MERGE",
            "reason": "cherry_pick_conflict",
            "conflicts": ["task/integrator.py"],
            "primary_head": "abc123456789",
            "error": "CONFLICT (content): Merge conflict in task/integrator.py",
        }

        requeued = requeue_integration_repair(target, int_res, "done", "2026-12-28T12:00:00Z")

        self.assertTrue(requeued)
        self.assertEqual(target["status"], "PENDING")
        self.assertEqual(target["max_attempts"], 4)
        self.assertEqual(target["integration_repair_rounds"], 1)

        node = mission_from_dict(target)
        ready, skipped = resolve_ready_missions([node])
        self.assertEqual([n.id for n in ready], ["NORN-SUBMIT-VERIFY-01"])
        self.assertEqual(skipped, [])

        plan = plan_dispatch([node], [_healthy_account()])
        self.assertEqual([d.mission_id for d in plan.dispatches], ["NORN-SUBMIT-VERIFY-01"])
        self.assertNotIn("attempts_exhausted", {s.reason for s in plan.skipped})
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})

    def test_harness_gate_requeue_at_max_attempts_bumps_and_preserves_higher_max(self):
        exhausted = {
            "id": "NORN-74-HARNESS",
            "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd",
            "model": "neon",
            "attempts": 2,
            "max_attempts": 2,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-74-harness",
            "worktree_path": "/tmp/wt-norn-74-harness",
        }
        int_res = {"status": "NEEDS_MERGE", "reason": "harness_gate_failed", "error": "gate failed"}

        self.assertTrue(requeue_integration_repair(exhausted, int_res, "retry", "2026-12-28T12:00:00Z"))
        self.assertEqual(exhausted["max_attempts"], 3)

        plan = plan_dispatch([mission_from_dict(exhausted)], [_healthy_account()])
        self.assertEqual([d.mission_id for d in plan.dispatches], ["NORN-74-HARNESS"])
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})

        plenty_budget = {
            "id": "NORN-74-BUDGET",
            "status": "VERIFY_PENDING",
            "attempts": 1,
            "max_attempts": 5,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-74-budget",
        }
        res_budget = {"status": "NEEDS_MERGE", "reason": "fast_forward_failed", "error": "ff failed"}
        self.assertTrue(requeue_integration_repair(plenty_budget, res_budget, "", "2026-12-28T12:00:00Z"))
        self.assertEqual(plenty_budget["max_attempts"], 5)


class TestIntegratorExtManifestAutoBump(unittest.TestCase):
    _MANIFEST_REL = "extras/gemini-auto/extension/manifest.json"
    _BG_REL = "extras/gemini-auto/extension/background.js"
    _README_REL = "extras/gemini-auto/extension/README.md"

    def _git(self, repo: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def _write(self, repo: pathlib.Path, rel: str, content: str) -> None:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _init_repo(self, tmp: str) -> pathlib.Path:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir()
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.name", "test-user")
        self._git(repo, "config", "user.email", "test@example.com")
        self._write(repo, self._MANIFEST_REL, json.dumps({"name": "ext", "version": "4.0.36"}, indent=2) + "\n")
        self._write(repo, self._BG_REL, "console.log('v1');\n")
        self._write(repo, self._README_REL, "# Extension\n")
        self._write(repo, "other.txt", "base\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "chore: initial base")
        return repo

    def _read_manifest_version(self, repo: pathlib.Path) -> str:
        return json.loads((repo / self._MANIFEST_REL).read_text(encoding="utf-8"))["version"]

    def test_cherry_pick_auto_bumps_manifest_when_runtime_file_changes_without_version_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(tmp)
            self._git(repo, "checkout", "-b", "mission/norn-76")
            self._write(repo, self._BG_REL, "console.log('v2');\n")
            self._git(repo, "add", self._BG_REL)
            self._git(repo, "commit", "-m", "fix(norn-76): update background.js")

            self._git(repo, "checkout", "main")
            self._write(repo, "other.txt", "parallel main commit\n")
            self._git(repo, "add", "other.txt")
            self._git(repo, "commit", "-m", "chore: advance main")

            res = integrate_verified_mission(
                {"id": "NORN-76", "repo": str(repo), "worktree_branch": "mission/norn-76"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["method"], "cherry_pick")
            self.assertEqual(self._read_manifest_version(repo), "4.0.37")
            self.assertEqual(res.get("ext_version_bumped"), {"from": "4.0.36", "to": "4.0.37"})

    def test_cherry_pick_skips_bump_when_manifest_already_advanced(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(tmp)
            self._git(repo, "checkout", "-b", "mission/norn-77")
            self._write(repo, self._BG_REL, "console.log('v2');\n")
            self._write(repo, self._MANIFEST_REL, json.dumps({"name": "ext", "version": "4.0.37"}, indent=2) + "\n")
            self._git(repo, "add", self._BG_REL, self._MANIFEST_REL)
            self._git(repo, "commit", "-m", "fix(norn-77): update bg and bump")

            self._git(repo, "checkout", "main")
            self._write(repo, "other.txt", "parallel main commit\n")
            self._git(repo, "add", "other.txt")
            self._git(repo, "commit", "-m", "chore: advance main")

            res = integrate_verified_mission(
                {"id": "NORN-77", "repo": str(repo), "worktree_branch": "mission/norn-77"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["method"], "cherry_pick")
            self.assertEqual(self._read_manifest_version(repo), "4.0.37")
            self.assertNotIn("ext_version_bumped", res)

    def test_cherry_pick_skips_bump_when_only_readme_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(tmp)
            self._git(repo, "checkout", "-b", "mission/norn-doc")
            self._write(repo, self._README_REL, "# Extension updated\n")
            self._git(repo, "add", self._README_REL)
            self._git(repo, "commit", "-m", "docs: update extension readme")

            self._git(repo, "checkout", "main")
            self._write(repo, "other.txt", "parallel main commit\n")
            self._git(repo, "add", "other.txt")
            self._git(repo, "commit", "-m", "chore: advance main")

            res = integrate_verified_mission(
                {"id": "NORN-DOC", "repo": str(repo), "worktree_branch": "mission/norn-doc"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["method"], "cherry_pick")
            self.assertEqual(self._read_manifest_version(repo), "4.0.36")
            self.assertNotIn("ext_version_bumped", res)


class TestIntegratorPostCherryPickHarness(unittest.TestCase):
    def _git(self, repo: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def _write(self, repo: pathlib.Path, rel: str, content: str) -> None:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _init_diverged_repo(self, tmp: str, harness_rel: str, harness_code: str) -> tuple:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir()
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.name", "test-user")
        self._git(repo, "config", "user.email", "test@example.com")
        self._write(repo, harness_rel, harness_code)
        self._write(repo, "patrol.py", "base\n")
        self._write(repo, "other.txt", "base\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "chore: initial base")

        self._git(repo, "checkout", "-b", "mission/norn-86")
        self._write(repo, "patrol.py", "base\nmission_line\n")
        self._git(repo, "add", "patrol.py")
        self._git(repo, "commit", "-m", "feat(norn-86): update patrol")

        self._git(repo, "checkout", "main")
        self._write(repo, "other.txt", "parallel main commit\n")
        self._git(repo, "add", "other.txt")
        self._git(repo, "commit", "-m", "chore: advance main")
        primary_head = self._git(repo, "rev-parse", "HEAD")
        return repo, primary_head

    def test_cherry_pick_harness_failure_resets_head_and_requeues(self):
        harness_code = (
            "import sys\n"
            "sys.stderr.write(\"patrol.py: 38668 B > cap 38500 B\\n\")\n"
            "sys.exit(1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, primary_head = self._init_diverged_repo(
                tmp, "extras/gemini-auto/ops/harnesscheck.py", harness_code
            )
            res = integrate_verified_mission(
                {"id": "NORN-86-FAIL", "repo": str(repo), "worktree_branch": "mission/norn-86"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "NEEDS_MERGE")
            self.assertEqual(res["reason"], "cherry_pick_harness_failed")
            self.assertEqual(res["primary_head"], primary_head[:12])
            self.assertIn("38668 B > cap 38500 B", res["error"])
            self.assertEqual(self._git(repo, "rev-parse", "HEAD"), primary_head)

            target = {
                "id": "NORN-86-FAIL",
                "status": "VERIFY_PENDING",
                "repo": str(repo),
                "attempts": 1,
                "max_attempts": 3,
                "integration_branch": "main",
                "worktree_branch": "mission/norn-86",
            }
            self.assertTrue(requeue_integration_repair(target, res, "retry", "2026-12-28T12:00:00Z"))
            self.assertEqual(target["status"], "PENDING")
            self.assertEqual(target["repair_context"]["kind"], "harness_gate")
            self.assertEqual(target["repair_context"]["primary_head"], primary_head[:12])

    def test_cherry_pick_harness_root_ops_failure_resets_head(self):
        harness_code = (
            "import sys\n"
            "sys.stdout.write(\"root harness violation\\n\")\n"
            "sys.exit(1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, primary_head = self._init_diverged_repo(
                tmp, "ops/harnesscheck.py", harness_code
            )
            res = integrate_verified_mission(
                {"id": "NORN-86-ROOT", "repo": str(repo), "worktree_branch": "mission/norn-86"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "NEEDS_MERGE")
            self.assertEqual(res["reason"], "cherry_pick_harness_failed")
            self.assertEqual(res["primary_head"], primary_head[:12])
            self.assertIn("root harness violation", res["error"])
            self.assertEqual(self._git(repo, "rev-parse", "HEAD"), primary_head)

    def test_cherry_pick_harness_pass_completes_integration(self):
        harness_code = "import sys\nsys.exit(0)\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, primary_head = self._init_diverged_repo(
                tmp, "extras/gemini-auto/ops/harnesscheck.py", harness_code
            )
            res = integrate_verified_mission(
                {"id": "NORN-86-PASS", "repo": str(repo), "worktree_branch": "mission/norn-86"},
                auto_commit_primary=False,
                push_opts={"auto_push_repos": []},
            )

            self.assertEqual(res["status"], "INTEGRATED")
            self.assertEqual(res["method"], "cherry_pick")
            self.assertNotEqual(self._git(repo, "rev-parse", "HEAD"), primary_head)


if __name__ == "__main__":
    unittest.main()
