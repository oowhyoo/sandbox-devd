import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.integrator import REPAIRABLE_INTEGRATION_REASONS, requeue_integration_repair
from task.primary_commit import _default_cmd_runner


class TestNorn65PrimaryCommitPathAndRequeue(unittest.TestCase):
    def test_default_cmd_runner_prepends_existing_venv_and_local_bin(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td).resolve()
            fake_home = base / "home"
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            git_root = base / "repo"
            (git_root / ".git").mkdir(parents=True)
            root_venv = git_root / ".venv" / "bin"
            root_venv.mkdir(parents=True)
            sub_cwd = git_root / "extras" / "pkg"
            sub_venv = sub_cwd / ".venv" / "bin"
            sub_venv.mkdir(parents=True)
            with patch.dict(os.environ, {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}, clear=False):
                proc = _default_cmd_runner([sys.executable, "-c", "import os; print(os.environ[\"PATH\"])"], sub_cwd, 10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip().split(os.pathsep), [str(sub_venv), str(root_venv), str(local_bin), "/usr/bin", "/bin"])

    def test_default_cmd_runner_finds_tool_and_deduplicates_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td).resolve()
            fake_home = base / "home"
            fake_home.mkdir()
            git_root = base / "repo"
            (git_root / ".git").mkdir(parents=True)
            venv_bin = git_root / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            tool = venv_bin / "fake_norn65_ruff"
            tool.write_text("#!/usr/bin/env bash\necho ok-from-venv\n", encoding="utf-8")
            tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
            with patch.dict(os.environ, {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}, clear=False):
                proc = _default_cmd_runner(["fake_norn65_ruff"], git_root, 10)
                p2 = _default_cmd_runner([sys.executable, "-c", "import os; print(os.environ[\"PATH\"])"], git_root, 10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ok-from-venv", proc.stdout)
            parts = p2.stdout.strip().split(os.pathsep)
            self.assertEqual(parts[0], str(venv_bin))
            self.assertEqual(parts.count(str(venv_bin)), 1)
            self.assertNotIn(str(fake_home / ".local" / "bin"), parts)

    def test_requeue_integration_repair_harness_boundaries(self):
        self.assertNotIn("primary_commit_harness_gate_failed", REPAIRABLE_INTEGRATION_REASONS)
        self.assertIn("harness_gate_failed", REPAIRABLE_INTEGRATION_REASONS)
        t_pc = {"id": "N65-PC", "status": "VERIFY_PENDING", "integration_branch": "main", "worktree_branch": "mission/n65-pc"}
        r_pc = {
            "status": "NEEDS_MERGE",
            "reason": "primary_commit_harness_gate_failed",
            "primary_commit": {"gates": [{"kind": "harness", "returncode": 127, "output_tail": "ruff: not found"}]},
        }
        self.assertFalse(requeue_integration_repair(t_pc, r_pc, "done", "2026-12-28T00:00:00Z"))
        self.assertNotIn("requeued", r_pc)
        self.assertEqual(r_pc["primary_commit"]["gates"][0]["output_tail"], "ruff: not found")

        t_wt = {"id": "N65-WT", "status": "VERIFY_PENDING", "integration_branch": "main", "worktree_branch": "mission/n65-wt"}
        r_wt = {"status": "NEEDS_MERGE", "reason": "harness_gate_failed", "error": "gate failed"}
        self.assertTrue(requeue_integration_repair(t_wt, r_wt, "retry", "2026-12-28T00:00:00Z"))
        self.assertEqual(t_wt["status"], "PENDING")


if __name__ == "__main__":
    unittest.main()
