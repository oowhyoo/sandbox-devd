import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from task.anomalies import detect_policy_tainted, extract_blocked_command_signature
from task.dispatcher import DispatcherConfig, dispatch_once
from task.memory import PLAYBOOKS_FILE, memory_dir_path
from task.patrol import cmd_patrol
from task.policy_recovery import (
    CONSOLIDATION_WINDOW_SEC,
    POLICY_DENY_STATE_FILE,
    enqueue_consolidation_mission,
    record_policy_deny_hit,
)
from task.snapshot import SNAPSHOT_FILE
from task.store import write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root


def _init_git_repo(repo_dir: pathlib.Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


class PolicyRecoveryAndSnapshotTests(unittest.TestCase):
    def test_makefile_provides_clean_standard_targets(self):
        mk = (ROOT / "Makefile").read_text(encoding="utf-8")
        for target in ("test:", "check:", "sync-skills:", "snapshot:"):
            self.assertIn(target, mk)

    def test_detect_policy_tainted_and_signature_normalization(self):
        taint = detect_policy_tainted(
            "Hit POLICY_DECISION_DENY while running `devctl -C /tmp/wt-a -w -- ./ops/verify-harness.sh`. Circuit-breaking."
        )
        self.assertIsNotNone(taint)
        self.assertEqual(taint["reason"], "policy_decision_deny")
        self.assertEqual(taint["signature"], "./ops/verify-harness.sh")

        _, sig_b = extract_blocked_command_signature(
            "Blocked by POLICY_DECISION_DENY on `~/.local/bin/devctl -C /home/u/wt-b -- ./ops/verify-harness.sh`"
        )
        self.assertEqual(sig_b, "./ops/verify-harness.sh")

        cb = detect_policy_tainted(
            "Circuit-breaking after sandbox policy block on `python3 -m unittest discover -p test_*.py`; please start a fresh session."
        )
        self.assertIsNotNone(cb)
        self.assertEqual(cb["reason"], "policy_circuit_breaker")
        self.assertEqual(cb["signature"], "python3 -m unittest discover -p test_*.py")

        self.assertIsNone(
            detect_policy_tainted("Completed VNEXT-11 with 0 POLICY_DECISION_DENY and all unit tests PASS.")
        )
        self.assertIsNone(
            detect_policy_tainted("Implemented POLICY_TAINTED auto-recovery. Zero POLICY_DECISION_DENY in this run.")
        )

    def test_patrol_atomically_writes_snapshot_json_and_marks_policy_tainted(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 12, "weekly_pct": 20}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_SNAP", "priority": 10, "repo": "~/r1", "title": "Snapshot test", "status": "PENDING", "model": "helium"}
                    ],
                },
            )
            disp = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            tid = disp["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"
            state["leases"]["pro"][lid]["latest_response"] = (
                "Blocked by POLICY_DECISION_DENY on `./ops/verify-harness.sh`. Circuit-breaking."
            )

            patrol_res = cmd_patrol(store, opts={"supervise": False}, client_factory=factory)
            self.assertEqual(patrol_res["active_tasks"][0]["status"], "POLICY_TAINTED")

            snap_path = root / SNAPSHOT_FILE
            self.assertTrue(snap_path.is_file())
            snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
            self.assertTrue(snap_doc["ok"])
            self.assertEqual(snap_doc["summary"]["sandboxes_running"], 1)
            self.assertTrue(snap_doc["patrol"]["configured"])
            self.assertEqual(snap_doc["patrol"]["ts"], patrol_res["ts"])

    def test_policy_tainted_recycles_lease_preserves_worktree_and_retries_alternate_sandbox(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo_dir = root / "demo-repo"
            _init_git_repo(repo_dir)
            store, state, factory = _setup_sandbox_root(
                root,
                {
                    "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}},
                    "pro01": {"running": True, "usage": {"current_pct": 25, "weekly_pct": 30}},
                },
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True, "use_worktrees": True},
                    "missions": [
                        {
                            "id": "M_WT",
                            "priority": 10,
                            "repo": str(repo_dir),
                            "title": "Worktree preserving retry",
                            "status": "PENDING",
                            "model": "helium",
                            "worktree": True,
                        }
                    ],
                },
            )

            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(first["dispatched"]), 1)
            d1 = first["dispatched"][0]
            first_acct = d1["account"]
            first_tid = d1["task_id"]
            first_lid = store.get_task(first_tid)["lease_id"]
            wt_path = pathlib.Path(d1["worktree_path"])
            self.assertTrue(wt_path.is_dir())

            # Simulate worker progress in the isolated worktree before hitting POLICY_DECISION_DENY
            wip_file = wt_path / "wip_progress.txt"
            wip_file.write_text("uncommitted worker progress\n", encoding="utf-8")
            state["leases"][first_acct][first_lid]["status"] = "TURN_COMPLETED"
            state["leases"][first_acct][first_lid]["latest_response"] = (
                "Command blocked by POLICY_DECISION_DENY: `devctl -C " + str(wt_path) + " -- ./ops/verify-harness.sh`. "
                "Circuit-breaking; please run manually in a fresh session."
            )

            second = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)

            # Never treated as normal TURN_COMPLETED -> VERIFY_PENDING
            self.assertEqual(len(second["transitions"]), 1)
            tr = second["transitions"][0]
            self.assertEqual(tr["lease_status"], "POLICY_TAINTED")
            self.assertEqual(tr["to"], "PENDING")
            self.assertEqual(tr["blocked_signature"], "./ops/verify-harness.sh")

            # Tainted session lease released/rm'd
            self.assertEqual(store.get_task(first_tid)["status"], "RELEASED")
            self.assertNotIn(first_lid, state["leases"][first_acct])

            # Re-dispatched on fresh clean session preferring alternate healthy sandbox
            self.assertEqual(len(second["dispatched"]), 1)
            d2 = second["dispatched"][0]
            self.assertNotEqual(d2["task_id"], first_tid)
            self.assertNotEqual(d2["account"], first_acct)
            self.assertEqual(pathlib.Path(d2["worktree_path"]), wt_path)

            # Worktree progress preserved intact
            self.assertTrue(wip_file.is_file())
            self.assertEqual(wip_file.read_text(encoding="utf-8"), "uncommitted worker progress\n")

            # One-shot ephemeral avoidance hint injected into fresh prompt, then cleared from missions.json
            second_lid = store.get_task(d2["task_id"])["lease_id"]
            retry_prompt = state["leases"][d2["account"]][second_lid]["prompt"]
            self.assertIn("Ephemeral Retry Hint", retry_prompt)
            self.assertIn("./ops/verify-harness.sh", retry_prompt)

            missions_doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            m_card = next(m for m in missions_doc["missions"] if m["id"] == "M_WT")
            self.assertNotIn("ephemeral_avoid_hint", m_card)
            self.assertNotIn("avoid_account", m_card)

            # Zero permanent context pollution in playbooks.json
            pb_path = memory_dir_path(root) / PLAYBOOKS_FILE
            self.assertFalse(pb_path.is_file())

    def test_threshold_triggered_consolidation_mission_after_two_hits_in_24h(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": []})
            now = time.time()

            # Old hit (>24h before h1) should be pruned and not count
            record_policy_deny_hit(root, "./ops/verify-harness.sh", meta={"task_id": "t_old"}, now_ts=now - CONSOLIDATION_WINDOW_SEC - 300)

            # 1st hit within 24h: no consolidation yet
            h1 = record_policy_deny_hit(root, "./ops/verify-harness.sh", meta={"task_id": "t_001"}, now_ts=now - 120)
            self.assertEqual(h1["hits_24h"], 1)
            self.assertFalse(h1["threshold_reached"])
            self.assertIsNone(enqueue_consolidation_mission(root, h1, repo="~/repo"))

            # Duplicate observation of same task_id must NOT double-count
            h1_dup = record_policy_deny_hit(root, "./ops/verify-harness.sh", meta={"task_id": "t_001"}, now_ts=now - 60)
            self.assertEqual(h1_dup["hits_24h"], 1)
            self.assertFalse(h1_dup["threshold_reached"])

            # 2nd distinct hit within 24h: passively enqueues compact consolidation mission
            h2 = record_policy_deny_hit(root, "./ops/verify-harness.sh", meta={"task_id": "t_002"}, now_ts=now)
            self.assertEqual(h2["hits_24h"], 2)
            self.assertTrue(h2["threshold_reached"])
            card = enqueue_consolidation_mission(root, h2, repo="~/repo")
            self.assertIsNotNone(card)
            self.assertTrue(card["id"].startswith("POL-"))
            self.assertIn("Makefile", card["objective"])

            # 3rd hit must NOT duplicate consolidation mission
            h3 = record_policy_deny_hit(root, "./ops/verify-harness.sh", meta={"task_id": "t_003"}, now_ts=now + 10)
            self.assertTrue(h3["already_consolidated"])
            self.assertIsNone(enqueue_consolidation_mission(root, h3, repo="~/repo"))

            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            pol_cards = [m for m in doc["missions"] if m["id"].startswith("POL-")]
            self.assertEqual(len(pol_cards), 1)
            self.assertTrue((root / POLICY_DENY_STATE_FILE).is_file())


if __name__ == "__main__":
    unittest.main()
