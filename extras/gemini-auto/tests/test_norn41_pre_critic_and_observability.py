import json
import pathlib
import subprocess
import tempfile
import unittest

from task.dispatcher import DispatcherConfig, reconcile_running_missions
from task.sentinel import detect_repeated_zero_commit_reopens
from task.store import TaskStore


class _FakeCompletedClient:
    def __init__(self, latest_response: str = "Implemented changes."):
        self.latest_response = latest_response
        self.released = []

    def __call__(self, *_args, **_kwargs):
        return self

    def get_lease(self, lease_id: str):
        return 200, {
            "ok": True,
            "lease": {
                "lease_id": lease_id,
                "status": "TURN_COMPLETED",
                "halt_reason": "",
                "latest_response": self.latest_response,
                "turn_count": 1,
                "updated_at": 1000,
            },
        }

    def release_lease(self, lease_id: str):
        self.released.append(lease_id)
        return 200, {"ok": True, "lease_id": lease_id}


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_worktree(tmp: pathlib.Path, branch: str = "mission/m-test") -> tuple:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    wt = tmp / "wt"
    _git(repo, "worktree", "add", "-b", branch, str(wt), "main")
    return repo, wt


class TestNorn41PreCriticGateAndSentinel(unittest.TestCase):
    def _make_store_with_task(self, root: pathlib.Path, task_id: str = "t-worker") -> TaskStore:
        (root / "accounts" / "pro").mkdir(parents=True, exist_ok=True)
        (root / "accounts" / "pro" / "account.json").write_text(
            json.dumps({"name": "pro", "vnc_port": 6081}), encoding="utf-8"
        )
        (root / "config.json").write_text(
            json.dumps({"default_account": "pro", "accounts": {"pro": {"vnc_port": 6081}}}),
            encoding="utf-8",
        )
        store = TaskStore(root=root)
        store.create_task({
            "task_id": task_id,
            "lease_id": f"lease-{task_id}",
            "status": "RUNNING",
            "account": "pro",
            "role": "worker",
            "created_at": "2020-01-01T00:00:00Z",
            "turn_completed_at": "2020-01-01T00:00:00Z",
        })
        return store

    def test_turn_completed_zero_commit_worktree_requeues_to_pending_without_critic(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo, wt = _init_repo_with_worktree(tmp, "mission/m-zero")
            store = self._make_store_with_task(tmp / "state", "t-zero")
            mission = {
                "id": "M-ZERO",
                "status": "IN_PROGRESS",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/m-zero",
                "base_branch": "main",
                "last_task_id": "t-zero",
                "attempts": 1,
                "max_attempts": 3,
            }
            doc = {"missions": [mission]}
            client = _FakeCompletedClient()
            cfg = DispatcherConfig(dry_run=False, auto_release_completed=True)

            transitions = reconcile_running_missions(store, doc, cfg, client_factory=client)

            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0]["to"], "PENDING")
            self.assertEqual(mission["status"], "PENDING")
            self.assertFalse(mission.get("needs_verification"))
            self.assertIn("commit", str(mission.get("notes") or "").lower())
            self.assertEqual(mission.get("zero_commit_reopens"), 1)
            self.assertIn("lease-t-zero", client.released)

    def test_turn_completed_dirty_worktree_requeues_to_pending_even_with_commit(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo, wt = _init_repo_with_worktree(tmp, "mission/m-dirty")
            (wt / "feature.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt, "add", "feature.py")
            _git(wt, "commit", "-m", "feat: add feature")
            (wt / "feature.py").write_text("x = 2\n", encoding="utf-8")

            store = self._make_store_with_task(tmp / "state", "t-dirty")
            mission = {
                "id": "M-DIRTY",
                "status": "IN_PROGRESS",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/m-dirty",
                "base_branch": "main",
                "last_task_id": "t-dirty",
                "attempts": 1,
                "max_attempts": 3,
            }
            doc = {"missions": [mission]}
            client = _FakeCompletedClient()
            cfg = DispatcherConfig(dry_run=False, auto_release_completed=True)

            transitions = reconcile_running_missions(store, doc, cfg, client_factory=client)

            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0]["to"], "PENDING")
            self.assertEqual(mission["status"], "PENDING")
            self.assertFalse(mission.get("needs_verification"))
            self.assertIn("uncommitted", str(mission.get("notes") or "").lower())

    def test_turn_completed_clean_committed_worktree_transitions_to_verify_pending(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo, wt = _init_repo_with_worktree(tmp, "mission/m-clean")
            (wt / "feature.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt, "add", "feature.py")
            _git(wt, "commit", "-m", "feat: committed work")

            store = self._make_store_with_task(tmp / "state", "t-clean")
            mission = {
                "id": "M-CLEAN",
                "status": "IN_PROGRESS",
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/m-clean",
                "base_branch": "main",
                "last_task_id": "t-clean",
                "attempts": 1,
                "max_attempts": 3,
            }
            doc = {"missions": [mission]}
            client = _FakeCompletedClient()
            cfg = DispatcherConfig(dry_run=False, auto_release_completed=True)

            transitions = reconcile_running_missions(store, doc, cfg, client_factory=client)

            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0]["to"], "VERIFY_PENDING")
            self.assertEqual(mission["status"], "VERIFY_PENDING")
            self.assertTrue(mission.get("needs_verification"))

    def test_turn_completed_read_only_mission_bypasses_zero_commit_gate(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo, wt = _init_repo_with_worktree(tmp, "mission/m-ro")
            store = self._make_store_with_task(tmp / "state", "t-ro")
            mission = {
                "id": "M-RO",
                "status": "IN_PROGRESS",
                "read_only": True,
                "repo": str(repo),
                "worktree_path": str(wt),
                "worktree_branch": "mission/m-ro",
                "base_branch": "main",
                "last_task_id": "t-ro",
                "attempts": 1,
                "max_attempts": 3,
            }
            doc = {"missions": [mission]}
            client = _FakeCompletedClient()
            cfg = DispatcherConfig(dry_run=False, auto_release_completed=True)

            transitions = reconcile_running_missions(store, doc, cfg, client_factory=client)

            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0]["to"], "VERIFY_PENDING")
            self.assertEqual(mission["status"], "VERIFY_PENDING")

    def test_detect_repeated_zero_commit_reopens_ignores_archived_done_missions(self):
        missions = [
            {
                "id": "M-DONE-1",
                "status": "DONE",
                "attempts": 3,
                "reopen_count": 2,
                "zero_commit_reopens": 2,
                "verification_notes": "Reopened earlier for 0-commit worktree; later fixed and merged.",
            },
            {
                "id": "M-DONE-2",
                "status": "done",
                "attempts": 2,
                "reopen_reason": "0-commit diff",
            },
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(missions, threshold=2))

        active_missions = missions + [
            {
                "id": "M-ACT-1",
                "status": "PENDING",
                "attempts": 2,
                "zero_commit_reopens": 1,
            },
            {
                "id": "M-ACT-2",
                "status": "IN_PROGRESS",
                "attempts": 2,
                "reopen_reason": "zero-commit worktree",
            },
        ]
        self.assertIsNone(detect_repeated_zero_commit_reopens(active_missions, threshold=2))

        active_missions.append({
            "id": "M-ACT-3",
            "status": "PENDING",
            "attempts": 2,
            "zero_commit_reopens": 1,
        })
        finding = detect_repeated_zero_commit_reopens(active_missions, threshold=2)
        self.assertIsNotNone(finding)
        self.assertEqual(finding["kind"], "repeated_zero_commit_reopens")
        self.assertEqual(finding["count"], 3)
        self.assertEqual(finding["mission_ids"], ["M-ACT-1", "M-ACT-2", "M-ACT-3"])


class TestNorn41PromptHealthFalsePositives(unittest.TestCase):
    def test_objective_and_done_criteria_commit_deferred_text_excluded_from_rendered_conflict(self):
        from task.prompt_health import analyze_prompt_health

        mission = {
            "id": "NORN-36",
            "title": "Retire legacy commit_deferred contract branch",
            "objective": "Remove legacy [commit_deferred: human-commit] branch from worker prompt assembly.",
            "done_criteria": "Verify [commit_deferred: is no longer emitted when worktree is active.",
        }
        obj = mission["objective"]
        done = mission["done_criteria"]
        prompt = (
            "Execute Mission NORN-36: Retire legacy commit_deferred contract branch\n"
            "Target: /tmp/wt/norn-36 [worktree: mission/norn-36]\n\n"
            f"Objective: {obj}\n\n"
            f"Done Criteria: {done}\n\n"
            "Contract:\n"
            "- [commit_contract: commit verified changes on mission/norn-36 (keep hooks; no --no-verify)]."
        )
        health = analyze_prompt_health(prompt, mission, commit_contract_active=True)
        self.assertEqual(health["instruction_conflict_hits"], 0)
        self.assertNotIn("instruction_conflict", health["alerts"])

        # Real conflict when [commit_deferred: is actually rendered in Contract outside objective/done_criteria
        real_conflict_prompt = prompt + "\n- [commit_deferred: leave edits for human commit]."
        bad = analyze_prompt_health(real_conflict_prompt, mission, commit_contract_active=True)
        self.assertGreaterEqual(bad["instruction_conflict_hits"], 1)
        self.assertIn("instruction_conflict", bad["alerts"])

    def test_prompt_bloat_does_not_fire_on_rich_objective_within_fixed_overhead_and_ratio(self):
        from task.prompt_health import (
            MAX_BOILERPLATE_RATIO,
            MAX_FIXED_OVERHEAD_CHARS,
            PROMPT_BLOAT_CHARS,
            analyze_prompt_health,
            record_prompt_health_dispatch,
            summarize_prompt_health,
        )

        rich_objective = "Implement detailed invariant checks for module seam telemetry. " * 32
        rich_done = "All targeted regression suites and harness gates pass cleanly. " * 14
        mission = {
            "id": "M-RICH",
            "title": "Rich objective mission",
            "objective": rich_objective.strip(),
            "done_criteria": rich_done.strip(),
        }
        obj = mission["objective"]
        done = mission["done_criteria"]
        prompt = (
            "Execute Mission M-RICH: Rich objective mission\n"
            "Target: /tmp/wt/m-rich [worktree: mission/m-rich]\n\n"
            f"Objective: {obj}\n\n"
            f"Done Criteria: {done}\n\n"
            "Contract:\n"
            "- [commit_contract: commit verified changes on mission/m-rich (keep hooks; no --no-verify)]."
        )
        health = analyze_prompt_health(prompt, mission, commit_contract_active=True)
        self.assertGreater(health["prompt_chars"], PROMPT_BLOAT_CHARS)
        self.assertLessEqual(health["fixed_overhead_chars"], MAX_FIXED_OVERHEAD_CHARS)
        self.assertLessEqual(health["boilerplate_ratio"], MAX_BOILERPLATE_RATIO)
        self.assertNotIn("prompt_bloat", health["alerts"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            record_prompt_health_dispatch(root, mission, prompt, commit_contract_active=True)
            summary = summarize_prompt_health(root)
            self.assertNotIn("prompt_bloat", summary["alert_reasons"])
            self.assertFalse(summary["prompt_health_alert"])

        # Long prompt (>2400) with low fixed_overhead but excessive boilerplate_ratio (>0.75) MUST alert
        tiny_mission = {
            "id": "M-PLAYBOOK-BLOAT",
            "title": "Tiny task",
            "objective": "Fix typo.",
            "done_criteria": "Tests pass.",
        }
        huge_playbooks = "Playbooks:\n[Memory Top-1] PB-99 (Huge): " + ("rule text " * 250)
        bloated_ratio_prompt = (
            "Execute Mission M-PLAYBOOK-BLOAT: Tiny task\n\n"
            "Objective: Fix typo.\n\n"
            "Done Criteria: Tests pass.\n\n"
            "Contract:\n- Keep hooks.\n\n"
            + huge_playbooks
        )
        ratio_health = analyze_prompt_health(bloated_ratio_prompt, tiny_mission, commit_contract_active=True)
        self.assertGreater(ratio_health["prompt_chars"], PROMPT_BLOAT_CHARS)
        self.assertLessEqual(ratio_health["fixed_overhead_chars"], MAX_FIXED_OVERHEAD_CHARS)
        self.assertGreater(ratio_health["boilerplate_ratio"], MAX_BOILERPLATE_RATIO)
        self.assertIn("prompt_bloat", ratio_health["alerts"])


class TestNorn41SilentScopeDropGuard(unittest.TestCase):
    def _write_archive(self, root: pathlib.Path, archived: list) -> None:
        from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE

        root.mkdir(parents=True, exist_ok=True)
        (root / DEFAULT_MISSIONS_FILE).write_text(
            json.dumps({"version": 1, "missions": [], "done_ids": []}),
            encoding="utf-8",
        )
        lines = [json.dumps(item, ensure_ascii=False) for item in archived]
        (root / DEFAULT_MISSIONS_ARCHIVE_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_skipped_en_ignores_clean_spec_axis_pass_feature_descriptions(self):
        from task.silent_friction import detect_silent_scope_drops, find_scope_drop_signals

        self.assertEqual(
            find_scope_drop_signals("SPEC_AXIS: PASS — PB-03 skipped during recall under commit_contract_active."),
            [],
        )
        archived = [
            {
                "id": "NORN-33",
                "status": "DONE",
                "completed_at": "2026-12-27T08:00:00Z",
                "notes": "Implemented PB-03 skipped during recall under commit_contract_active; all tests PASS.",
                "verification_notes": (
                    "SPEC_AXIS: PASS — verified PB-03 skipped during recall and check skipped when read_only=True; "
                    "STANDARDS_AXIS: PASS; ./ops/verify-harness.sh PASS."
                ),
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["mission_ids"], [])

    def test_skipped_en_still_catches_real_skipped_checks(self):
        from task.silent_friction import detect_silent_scope_drops, find_scope_drop_signals

        self.assertIn("skipped_en", find_scope_drop_signals("e2e suite skipped because playwright is not installed"))
        self.assertIn("skipped_en", find_scope_drop_signals("cargo test skipped"))
        self.assertIn("skipped_en", find_scope_drop_signals("2 tests skipped"))
        self.assertEqual(find_scope_drop_signals("All 42 unit tests passed (0 skipped)."), [])

        archived = [
            {
                "id": "APP-99",
                "status": "DONE",
                "completed_at": "2026-12-27T09:00:00Z",
                "notes": "Patched handler; integration checks skipped due to missing docker.",
                "verification_notes": "SPEC_AXIS: PASS — looked fine.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["mission_ids"], ["APP-99"])
            self.assertIn("skipped_en", res["samples"][0]["matched_patterns"])


if __name__ == "__main__":
    unittest.main()
