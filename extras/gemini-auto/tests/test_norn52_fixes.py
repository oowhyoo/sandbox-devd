"""Regression tests for NORN-52: silent_friction SID/spool, quota TTL, feature-branch salvage."""

import json
import pathlib
import sys
import tempfile
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from swarm.git_ops import ensure_git_identity_env, run_git
from task.invariants import probe_worktree_verify_state
from task.quota import WINDOW_5H_SEC, QuotaStore
from task.reconciler import reconcile_orphan_missions
from task.silent_friction import (
    _is_spool_outbox_404_poll,
    collect_known_norn_sids,
    summarize_devd_audit,
)
from task.store import write_json_atomic


class SilentFrictionSidAndSpoolTest(unittest.TestCase):
    def test_collect_known_norn_sids_parses_16_hex_from_task_chat_url(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            write_json_atomic(root / "missions.json", {"missions": []})
            write_json_atomic(
                root / "tasks.json",
                {
                    "tasks": {
                        "t1": {
                            "task_id": "t1",
                            "status": "ACTIVE",
                            "chat_url": "https://gemini.google.com/app/be29348840439d99",
                        },
                        "t2": {
                            "task_id": "t2",
                            "status": "RELEASED",
                            "chat_url": "https://gemini.google.com/app/AA11BB22CC33DD44?hl=en",
                        },
                        "t3": {
                            "task_id": "t3",
                            "status": "ACTIVE",
                            "chat_url": "https://gemini.google.com/app/not-hex-session",
                        },
                        "t4": {
                            "task_id": "t4",
                            "status": "ACTIVE",
                            "sid": "c_norn_worker_aa11",
                        },
                    }
                },
            )
            sids = collect_known_norn_sids(root)
            self.assertEqual(
                sids,
                {"be29348840439d99", "aa11bb22cc33dd44", "norn_worker_aa11"},
            )

    def test_spool_outbox_poll_excludes_run_shell_and_run_argv_exit_1(self):
        rows = [
            {
                "op": "run-argv",
                "cmd_head": "test -f /home/u/.local/share/gemini-auto/spool/outbox/j1.json",
                "exit_code": 1,
            },
            {
                "op": "run-shell",
                "cmd_head": "stat /home/u/.local/share/gemini-auto/spool/outbox/j2.json",
                "exit_code": 1,
            },
            {
                "op": "run-argv",
                "cmd_head": "ls /home/u/.local/share/gemini-auto/spool/outbox/j3.json",
                "exit_code": 1,
            },
            # Must NOT be excluded: non-poll command, exit_code != 1, or non-spool path
            {
                "op": "run-argv",
                "cmd_head": "pytest /home/u/.local/share/gemini-auto/spool/outbox/test_x.py",
                "exit_code": 1,
            },
            {
                "op": "run-shell",
                "cmd_head": "test -f /home/u/.local/share/gemini-auto/spool/outbox/j4.json",
                "exit_code": 2,
            },
            {
                "op": "run-argv",
                "cmd_head": "test -f /home/u/project/missing.py",
                "exit_code": 1,
            },
        ]
        self.assertTrue(_is_spool_outbox_404_poll(rows[0]))
        self.assertTrue(_is_spool_outbox_404_poll(rows[1]))
        self.assertTrue(_is_spool_outbox_404_poll(rows[2]))
        self.assertFalse(_is_spool_outbox_404_poll(rows[3]))
        self.assertFalse(_is_spool_outbox_404_poll(rows[4]))
        self.assertFalse(_is_spool_outbox_404_poll(rows[5]))

        with tempfile.TemporaryDirectory() as td:
            audit_path = pathlib.Path(td) / "audit.jsonl"
            audit_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            parsed = summarize_devd_audit(audit_path)
            self.assertEqual(parsed["spool_poll_404_count"], 3)
            self.assertEqual(parsed["records_analyzed"], 3)
            self.assertEqual(parsed["nonzero_exits"], 3)

    def test_bare_filename_read_file_404_spool_outbox_polls_excluded(self):
        rows = [
            # Explicit cwd=spool/outbox with bare cmd_head
            {
                "op": "read_file",
                "cwd": "/home/u/.local/share/gemini-auto/spool/outbox",
                "cmd_head": "cwd-only-job.json",
                "http_status": 404,
                "exit_code": 1,
            },
            # spool/inbox write_file + single matching bare read_file 404
            {
                "op": "write_file",
                "cwd": "~/.local/share/gemini-auto/spool/inbox",
                "cmd_head": "overwrite inbox-job-1.json (120B)",
                "http_status": 200,
                "exit_code": 0,
            },
            {
                "op": "read_file",
                "cmd_head": "inbox-job-1.json",
                "http_status": 404,
                "exit_code": 1,
                "err": "file not found: inbox-job-1.json",
            },
            # spool/inbox push + matching bare read_file 404
            {
                "op": "push",
                "path": "/home/u/.local/share/gemini-auto/spool/inbox/push-job-2.json",
                "http_status": 200,
                "exit_code": 0,
            },
            {
                "op": "read_file",
                "cmd_head": "push-job-2.json",
                "http_status": 404,
                "exit_code": 1,
            },
            # >=3 repeated bare .json read_file 404s without inbox write_file
            {
                "op": "read_file",
                "cmd_head": "repeat-poll.json",
                "http_status": 404,
                "exit_code": 1,
            },
            {
                "op": "read_file",
                "cmd_head": "repeat-poll.json",
                "http_status": 404,
                "exit_code": 1,
            },
            {
                "op": "read_file",
                "cmd_head": "repeat-poll.json",
                "http_status": 404,
                "exit_code": 1,
            },
            # Genuine single missing-file read_file 404 must still count
            {
                "op": "read_file",
                "cmd_head": "package.json",
                "http_status": 404,
                "exit_code": 1,
                "err": "file not found: package.json",
            },
            # 2 repeated bare .json 404s (<3) without inbox match must still count
            {
                "op": "read_file",
                "cmd_head": "two-only.json",
                "http_status": 404,
                "exit_code": 1,
            },
            {
                "op": "read_file",
                "cmd_head": "two-only.json",
                "http_status": 404,
                "exit_code": 1,
            },
            # Non-bare path with slash must NOT match repeated bare rule even if >=3
            {
                "op": "read_file",
                "cmd_head": "src/missing.json",
                "http_status": 404,
                "exit_code": 1,
            },
            {
                "op": "read_file",
                "cmd_head": "src/missing.json",
                "http_status": 404,
                "exit_code": 1,
            },
            {
                "op": "read_file",
                "cmd_head": "src/missing.json",
                "http_status": 404,
                "exit_code": 1,
            },
        ]
        self.assertTrue(_is_spool_outbox_404_poll(rows[0]))
        self.assertFalse(_is_spool_outbox_404_poll(rows[8]))

        with tempfile.TemporaryDirectory() as td:
            audit_path = pathlib.Path(td) / "audit.jsonl"
            audit_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            parsed = summarize_devd_audit(audit_path)
            # Excluded: cwd-only (1) + inbox write_file match (1) + push match (1) + repeat-poll (3) = 6
            self.assertEqual(parsed["spool_poll_404_count"], 6)
            # Analyzed: write_file (1) + push (1) + package.json (1) + two-only (2) + src/missing (3) = 8
            self.assertEqual(parsed["records_analyzed"], 8)
            # Nonzero exits: package.json (1) + two-only (2) + src/missing (3) = 6
            self.assertEqual(parsed["nonzero_exits"], 6)


class QuotaMissionStartsTtlTest(unittest.TestCase):
    def test_prune_expires_stale_mission_starts_and_prevents_overlap_dilution(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            qstore = QuotaStore(root=root)
            now_ts = 1_800_000_000.0
            stale_ts = now_ts - WINDOW_5H_SEC - 60

            # Record zombie starts older than 5h
            qstore.record_mission_start(
                "NORN-DRIFT-PATROL",
                "pro",
                "neon",
                usage={"current_pct": 10.0, "weekly_pct": 20.0},
                now_ts=stale_ts,
            )
            qstore.record_mission_start(
                "XFLOW-TEST-02",
                "pro",
                "neon",
                usage={"current_pct": 12.0, "weekly_pct": 21.0},
                now_ts=stale_ts,
            )
            # Record a fresh mission start within 5h
            qstore.record_mission_start(
                "NORN-52",
                "pro",
                "neon",
                usage={"current_pct": 20.0, "weekly_pct": 30.0},
                now_ts=now_ts - 600,
            )

            loaded = qstore.load(now_ts=now_ts)
            self.assertEqual(list(loaded["mission_starts"].keys()), ["NORN-52"])

            rec = qstore.record_mission_done(
                "NORN-52",
                "pro",
                end_usage={"current_pct": 32.0, "weekly_pct": 33.0},
                opts={"now_ts": now_ts},
            )
            self.assertIsNotNone(rec)
            self.assertEqual(rec["overlap_ids"], [])
            self.assertAlmostEqual(rec["delta_5h_pct"], 12.0)
            self.assertAlmostEqual(rec["attributed_delta_5h_pct"], 12.0)


class FeatureBranchNeedsMergeSalvageTest(unittest.TestCase):
    def test_verified_dirty_worktree_on_feature_branch_salvages_when_reason_uncommitted(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            env = ensure_git_identity_env()
            run_git(repo, ["init", "-b", "main"], env=env)
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            run_git(repo, ["add", "README.md"], env=env)
            run_git(repo, ["commit", "-m", "init"], env=env)

            # Create a non-main feature branch that is already 1 commit ahead of main
            run_git(repo, ["checkout", "-b", "feat/xflow-base"], env=env)
            (repo / "base_feat.py").write_text("BASE = 1\n", encoding="utf-8")
            run_git(repo, ["add", "base_feat.py"], env=env)
            run_git(repo, ["commit", "-m", "feature base commit"], env=env)

            wt = tmp / "wt"
            run_git(repo, ["worktree", "add", "-b", "mission/xflow-test-02", str(wt), "feat/xflow-base"], env=env)
            (wt / "dirty.py").write_text("DIRTY = True\n", encoding="utf-8")

            mission = {
                "id": "XFLOW-TEST-02",
                "status": "NEEDS_MERGE",
                "verified": True,
                "priority": 10,
                "origin": "user",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/xflow-test-02",
                "integration": {
                    "status": "NEEDS_MERGE",
                    "commit_count": 0,
                    "reason": "worktree_uncommitted_changes",
                },
            }
            # Sanity check: relative to default "main", ahead_count is 1 (triggering the bug)
            pre_state = probe_worktree_verify_state(mission)
            self.assertEqual(pre_state["ahead_count"], 1)
            self.assertTrue(pre_state["dirty"])

            actions = reconcile_orphan_missions(
                [mission],
                active_leases={},
                worktree_probe=probe_worktree_verify_state,
                now_ts=1_800_000_000.0,
            )
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["action"], "salvage_commit_ready_for_merge")
            self.assertEqual(actions[0]["mission_id"], "XFLOW-TEST-02")
            self.assertTrue(mission["integration"]["salvaged"])
            self.assertTrue(mission["salvage_ready_for_merge"])


if __name__ == "__main__":
    unittest.main()
