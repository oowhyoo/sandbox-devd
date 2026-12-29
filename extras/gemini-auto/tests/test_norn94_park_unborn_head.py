"""Regression tests for NORN-94: park human-authority repo_unborn_head PENDING missions."""

import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from task.blocker_routing import collect_needs_human_action, park_human_authority_repo_blocker
from task.dispatcher import DispatcherConfig, dispatch_once
from task.sentinel import _effective_runnable_demand
from task.store import TaskStore


def _init_unborn_repo(path: pathlib.Path) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    return path


class Norn94ParkUnbornHeadTests(unittest.TestCase):
    def test_helper_parks_pending_human_authority_blocker(self):
        item = {"id": "MAILWATCHER-TEST-CLI-01", "status": "PENDING", "repo": "/tmp/unborn"}
        transitions = []
        parked = park_human_authority_repo_blocker(
            item,
            {"mission_id": "MAILWATCHER-TEST-CLI-01", "reason": "repo_unborn_head"},
            now_iso="2026-12-29T16:00:00Z",
            transitions=transitions,
        )
        self.assertTrue(parked)
        self.assertEqual(
            transitions,
            [
                {
                    "mission_id": "MAILWATCHER-TEST-CLI-01",
                    "from": "PENDING",
                    "to": "PARKED_NEEDS_DECISION",
                    "reason": "repo_unborn_head",
                }
            ],
        )
        self.assertEqual(item["status"], "PARKED_NEEDS_DECISION")
        self.assertEqual(item["blocker_reason"], "repo_unborn_head")
        self.assertEqual(item["parked_at"], "2026-12-29T16:00:00Z")

    def test_helper_ignores_non_human_reasons_and_non_pending(self):
        for reason in ("repo_dirty", "repo_commit_blocked", "repo_branch_mismatch", "repo_worktree_failed"):
            item = {"id": "M1", "status": "PENDING"}
            self.assertFalse(park_human_authority_repo_blocker(item, {"reason": reason}, now_iso="2026-12-29T16:00:00Z"))
            self.assertEqual(item["status"], "PENDING")

        already = {"id": "M2", "status": "IN_PROGRESS"}
        self.assertFalse(park_human_authority_repo_blocker(already, {"reason": "repo_unborn_head"}, now_iso="2026-12-29T16:00:00Z"))
        self.assertEqual(already["status"], "IN_PROGRESS")

    def test_helper_dry_run_does_not_mutate(self):
        item = {"id": "M3", "status": "PENDING"}
        transitions = []
        self.assertTrue(
            park_human_authority_repo_blocker(item, {"reason": "repo_unborn_head"}, now_iso="2026-12-29T16:00:00Z", transitions=transitions, dry_run=True)
        )
        self.assertEqual(item["status"], "PENDING")
        self.assertEqual(transitions, [])

    def test_dispatch_once_parks_unborn_head_and_keeps_in_needs_human_action(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir()
            repo = _init_unborn_repo(pathlib.Path(td) / "unborn")
            mpath = root / "missions.json"
            mpath.write_text(
                json.dumps({
                    "config": {"enabled": True, "target_concurrency": 1, "use_worktrees": True},
                    "missions": [
                        {
                            "id": "MAILWATCHER-TEST-CLI-01",
                            "status": "PENDING",
                            "priority": 10,
                            "repo": str(repo),
                            "worktree": True,
                            "model": "helium",
                            "title": "Test unborn repo",
                        }
                    ],
                }),
                encoding="utf-8",
            )
            store = TaskStore(root=root)

            with mock.patch("task.dispatcher.list_account_snapshots", return_value=[]):
                dry_res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, max_concurrency=1, dry_run=True))
            self.assertEqual(dry_res["transitions"], [])
            dry_doc = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual(dry_doc["missions"][0]["status"], "PENDING")

            with mock.patch("task.dispatcher.list_account_snapshots", return_value=[]):
                res1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, max_concurrency=1))

            self.assertEqual(len(res1["transitions"]), 1)
            self.assertEqual(res1["transitions"][0]["to"], "PARKED_NEEDS_DECISION")
            self.assertEqual(res1["transitions"][0]["reason"], "repo_unborn_head")
            saved = json.loads(mpath.read_text(encoding="utf-8"))
            m = saved["missions"][0]
            self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")
            self.assertEqual(m["blocker_reason"], "repo_unborn_head")
            self.assertTrue(m.get("parked_at"))

            # No longer counted as runnable demand
            eff = _effective_runnable_demand(saved["missions"], [], 0)
            self.assertEqual(eff, 0)

            # Second tick leaves it parked and still surfaced in needs_human_action
            with mock.patch("task.dispatcher.list_account_snapshots", return_value=[]):
                res2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, max_concurrency=1))
            self.assertEqual(res2["transitions"], [])
            self.assertEqual(res2["repo_blocked"], [])
            parked_actions = [
                a for a in res2["needs_human_action"]
                if a.get("blocker_type") == "PARKED_NEEDS_DECISION" and a.get("target") == "MAILWATCHER-TEST-CLI-01"
            ]
            self.assertEqual(len(parked_actions), 1)
            self.assertEqual(parked_actions[0]["details"]["reason"], "repo_unborn_head")

            direct = collect_needs_human_action({"missions": saved["missions"]})
            self.assertTrue(
                any(
                    a["blocker_type"] == "PARKED_NEEDS_DECISION"
                    and a["target"] == "MAILWATCHER-TEST-CLI-01"
                    and a["details"]["reason"] == "repo_unborn_head"
                    for a in direct
                )
            )


if __name__ == "__main__":
    unittest.main()
