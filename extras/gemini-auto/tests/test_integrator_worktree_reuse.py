import pathlib
import subprocess
import tempfile
import unittest

from task.integrator import _integrate_into_epic_branch


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: pathlib.Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "base.txt")
    _git(root, "commit", "-m", "init")


class TestIntegratorEpicWorktreeReuse(unittest.TestCase):
    def test_reuses_clean_secondary_worktree_holding_integration_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            _init_repo(repo)

            epic_branch = "epic/epic-test-01"
            epic_wt = base / "epic-wt"
            _git(repo, "worktree", "add", "-b", epic_branch, str(epic_wt), "main")

            ticket_branch = "mission/epic-test-01-01"
            ticket_wt = base / "ticket-wt"
            _git(repo, "worktree", "add", "-b", ticket_branch, str(ticket_wt), epic_branch)
            (ticket_wt / "feat.txt").write_text("hello\n", encoding="utf-8")
            _git(ticket_wt, "add", "feat.txt")
            _git(ticket_wt, "commit", "-m", "feat: add file")

            mission = {
                "id": "EPIC-TEST-01-01",
                "worktree_branch": ticket_branch,
                "worktree_path": str(ticket_wt),
            }
            res = _integrate_into_epic_branch(repo, str(repo), mission, epic_branch)
            self.assertEqual(res["status"], "INTEGRATED", msg=res)
            self.assertTrue((epic_wt / "feat.txt").is_file())
            self.assertEqual(_git(epic_wt, "status", "--porcelain"), "")

    def test_refuses_dirty_secondary_worktree_holding_integration_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            _init_repo(repo)

            epic_branch = "epic/epic-test-02"
            epic_wt = base / "epic-wt"
            _git(repo, "worktree", "add", "-b", epic_branch, str(epic_wt), "main")

            ticket_branch = "mission/epic-test-02-01"
            ticket_wt = base / "ticket-wt"
            _git(repo, "worktree", "add", "-b", ticket_branch, str(ticket_wt), epic_branch)
            (ticket_wt / "feat.txt").write_text("hello\n", encoding="utf-8")
            _git(ticket_wt, "add", "feat.txt")
            _git(ticket_wt, "commit", "-m", "feat: add file")

            (epic_wt / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

            mission = {
                "id": "EPIC-TEST-02-01",
                "worktree_branch": ticket_branch,
                "worktree_path": str(ticket_wt),
            }
            res = _integrate_into_epic_branch(repo, str(repo), mission, epic_branch)
            self.assertEqual(res["status"], "NEEDS_MERGE", msg=res)
            self.assertEqual(res["reason"], "epic_worktree_dirty")
            self.assertEqual(res["worktree"], str(epic_wt))


if __name__ == "__main__":
    unittest.main()
