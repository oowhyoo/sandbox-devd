import json
import pathlib
import subprocess
import tempfile
import unittest

from task.blocker_routing import (
    classify_human_authority_blocker,
    collect_needs_human_action,
    is_human_authority_blocker,
)
from task.critic import should_trigger_critic
from task.integrator import integrate_verified_mission
from task.memory import MemoryStore, build_prompt_memory_block
from task.mission import cmd_mission
from task.prompt_health import detect_playbook_conflict
from task.repo_guard import inspect_repo_state, prepare_mission_worktree
from task.store import TaskError, TaskStore, write_json_atomic
from task.worker_prompt import _build_worker_prompt


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


class TestNorn36CommitDeferredRetirement(unittest.TestCase):
    def test_repo_guard_never_sets_commit_deferred_on_merge_base_drift(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            (repo / "ops").mkdir()
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add harness"], cwd=str(repo), check=True, capture_output=True)

            subprocess.run(["git", "checkout", "-b", "feat/drift"], cwd=str(repo), check=True, capture_output=True)
            (repo / "ops" / "verify-harness.sh").write_text("#!/usr/bin/env bash\n# drift\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "ops/verify-harness.sh"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "drift"], cwd=str(repo), check=True, capture_output=True)

            st = inspect_repo_state(str(repo))
            self.assertFalse(st.get("commit_deferred"))

    def test_worker_prompt_never_injects_commit_deferred_even_with_legacy_flag(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            wt = {"target_path": "/tmp/wt/m1", "branch": "mission/m1", "worktree_path": "/tmp/wt/m1"}
            prompt = _build_worker_prompt(
                {"id": "M1", "title": "Test", "objective": "Do work", "done_criteria": "Pass"},
                root,
                worktree=wt,
                repo_state={"commit_deferred": True, "merge_base_ref": "origin/main"},
            )
            self.assertIn("[commit_contract:", prompt)
            self.assertNotIn("commit_deferred", prompt)

    def test_archived_commit_deferred_field_is_parsed_without_skipping_worktree_commit_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            wt = prepare_mission_worktree(str(repo), "N36-HIST", root / "worktrees")
            (pathlib.Path(wt["target_path"]) / "uncommitted.py").write_text("x = 1\n", encoding="utf-8")

            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{
                    "id": "N36-HIST",
                    "priority": 10,
                    "repo": str(repo),
                    "status": "IN_PROGRESS",
                    "commit_deferred": True,
                    "worktree_path": wt["target_path"],
                    "worktree_branch": wt["branch"],
                }],
            })
            with self.assertRaises(TaskError) as ctx:
                cmd_mission(store, action="done", opts={"id": "N36-HIST", "notes": "done"})
            self.assertEqual(ctx.exception.code, "ERR_WORKTREE_DIRTY")

    def test_commit_deferred_playbooks_are_always_suppressed(self):
        pb = {
            "id": "PB-03",
            "tags": ["git", "harness", "commit_deferred"],
            "title": "Legacy Harness Guard",
            "rule": "Under commit_deferred, leave verified changes ready for human commit.",
            "active": True,
            "hits": 5,
            "helped": 3,
        }
        conflict = detect_playbook_conflict(pb, "Fix harness", commit_contract_active=False)
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict["reason"], "commit_deferred_retired")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store = MemoryStore(root=root)
            store.playbooks_path.parent.mkdir(parents=True, exist_ok=True)
            store.playbooks_path.write_text(
                json.dumps({"version": 1, "updated_at": "", "playbooks": [pb]}),
                encoding="utf-8",
            )
            mem = build_prompt_memory_block(
                {"id": "M1", "repo": "~/repo", "tags": ["git", "harness"], "title": "Fix", "commit_contract_active": False},
                root=root,
                mark_hits=False,
            )
            self.assertNotIn("PB-03", mem["playbook_ids"])


class TestNorn36AutoRevertAndBlockerRouting(unittest.TestCase):
    def test_integrator_auto_reverts_pure_verification_side_effects_and_integrates(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            for fname in ("uv.lock", "package-lock.json", "Cargo.lock"):
                (repo / fname).write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "uv.lock", "package-lock.json", "Cargo.lock"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add locks"], cwd=str(repo), check=True, capture_output=True)

            wt = prepare_mission_worktree(str(repo), "N36-SIDE", root / "worktrees")
            wt_dir = pathlib.Path(wt["target_path"])
            (wt_dir / "feature.py").write_text("def ok():\n    return True\n", encoding="utf-8")
            subprocess.run(["git", "add", "feature.py"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add feature"], cwd=str(wt_dir), check=True, capture_output=True)

            # Simulate verification side-effects left dirty in worktree
            (wt_dir / "uv.lock").write_text("v2-dirty\n", encoding="utf-8")
            (wt_dir / "package-lock.json").write_text("v2-dirty\n", encoding="utf-8")
            (wt_dir / "Cargo.lock").write_text("v2-dirty\n", encoding="utf-8")
            (wt_dir / ".coverage").write_text("cov\n", encoding="utf-8")

            mission = {
                "id": "N36-SIDE",
                "repo": str(repo),
                "worktree_path": str(wt_dir),
                "worktree_branch": wt["branch"],
            }
            res = integrate_verified_mission(mission, root=root, push_opts={"auto_push_repos": ()})
            self.assertEqual(res["status"], "INTEGRATED")
            self.assertIn("uv.lock", res.get("auto_reverted_side_effects") or [])
            self.assertIn(".coverage", res.get("auto_reverted_side_effects") or [])
            self.assertTrue((repo / "feature.py").is_file())
            self.assertEqual((repo / "uv.lock").read_text(encoding="utf-8"), "v1\n")

    def test_integrator_preserves_dirty_non_side_effect_or_committed_lock_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            (repo / "uv.lock").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "uv.lock"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add lock"], cwd=str(repo), check=True, capture_output=True)

            # Case A: dirty real code file alongside uv.lock -> must NOT auto-revert
            wt_a = prepare_mission_worktree(str(repo), "N36-REAL", root / "worktrees")
            wt_a_dir = pathlib.Path(wt_a["target_path"])
            (wt_a_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.py"], cwd=str(wt_a_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add a"], cwd=str(wt_a_dir), check=True, capture_output=True)
            (wt_a_dir / "uv.lock").write_text("dirty\n", encoding="utf-8")
            (wt_a_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            res_a = integrate_verified_mission(
                {"id": "N36-REAL", "repo": str(repo), "worktree_path": str(wt_a_dir), "worktree_branch": wt_a["branch"]},
                root=root,
                push_opts={"auto_push_repos": ()},
            )
            self.assertEqual(res_a["status"], "NEEDS_MERGE")
            self.assertEqual(res_a["reason"], "worktree_uncommitted_changes")
            self.assertEqual((wt_a_dir / "a.py").read_text(encoding="utf-8"), "x = 2\n")

            # Case B: uv.lock WAS modified in mission commits, then modified again -> must NOT auto-revert
            wt_b = prepare_mission_worktree(str(repo), "N36-LOCK-COMMIT", root / "worktrees")
            wt_b_dir = pathlib.Path(wt_b["target_path"])
            (wt_b_dir / "uv.lock").write_text("v2-committed\n", encoding="utf-8")
            subprocess.run(["git", "add", "uv.lock"], cwd=str(wt_b_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "update lock intentionally"], cwd=str(wt_b_dir), check=True, capture_output=True)
            (wt_b_dir / "uv.lock").write_text("v3-uncommitted\n", encoding="utf-8")
            res_b = integrate_verified_mission(
                {"id": "N36-LOCK-COMMIT", "repo": str(repo), "worktree_path": str(wt_b_dir), "worktree_branch": wt_b["branch"]},
                root=root,
                push_opts={"auto_push_repos": ()},
            )
            self.assertEqual(res_b["status"], "NEEDS_MERGE")
            self.assertEqual(res_b["reason"], "worktree_uncommitted_changes")
            self.assertEqual((wt_b_dir / "uv.lock").read_text(encoding="utf-8"), "v3-uncommitted\n")

    def test_blocker_routing_auto_handles_worktree_uncommitted_and_prefers_merge_reason(self):
        self.assertEqual(
            classify_human_authority_blocker("worktree_uncommitted_changes", status="NEEDS_MERGE"),
            "",
        )
        self.assertFalse(is_human_authority_blocker("worktree_uncommitted_changes", status="NEEDS_MERGE"))

        # Stale last_halt_reason must NOT override current NEEDS_MERGE technical merge_reason
        stale_auth_mission = {
            "id": "M-STALE",
            "status": "NEEDS_MERGE",
            "repo": "/tmp/repo",
            "last_halt_reason": "auth_required",
            "integration": {"status": "NEEDS_MERGE", "reason": "worktree_uncommitted_changes"},
        }
        actions = collect_needs_human_action({"missions": [stale_auth_mission]})
        self.assertEqual(actions, [])

        # Current NEEDS_MERGE human-authority merge_reason must override stale technical last_halt_reason
        stale_tech_mission = {
            "id": "M-GUARDED",
            "status": "NEEDS_MERGE",
            "repo": "/tmp/repo",
            "last_halt_reason": "repo_dirty",
            "integration": {"status": "NEEDS_MERGE", "reason": "guarded_harness_files_touched"},
        }
        actions2 = collect_needs_human_action({"missions": [stale_tech_mission]})
        self.assertEqual(len(actions2), 1)
        self.assertEqual(actions2[0]["blocker_type"], "NEEDS_MERGE")
        self.assertEqual(actions2[0]["details"]["reason"], "guarded_harness_files_touched")


class TestNorn36TieredCriticFastPath(unittest.TestCase):
    def _base_verified_mission(self, **overrides):
        m = {
            "id": "N36-FP",
            "status": "VERIFY_PENDING",
            "deterministic_checks_passed": True,
            "notes": "Implemented helper; unittest 12/12 PASS; ./ops/verify-harness.sh PASS.",
        }
        m.update(overrides)
        return m

    def test_fast_paths_tests_only_docs_only_and_small_single_module_diffs(self):
        # tests/-only (even >3 files and >150 lines)
        m_tests = self._base_verified_mission(
            changed_files=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"],
            changed_lines=220,
        )
        self.assertEqual(should_trigger_critic(m_tests), (False, "critic_fast_path"))

        # docs/-only
        m_docs = self._base_verified_mission(
            changed_files=["docs/guide.md", "docs/faq.md"],
            changed_lines=300,
        )
        self.assertEqual(should_trigger_critic(m_docs), (False, "critic_fast_path"))

        # <=3 files and <=150 lines in a single non-core module + test
        m_small = self._base_verified_mission(
            changed_files=["task/board.py", "tests/test_board.py"],
            changed_lines=150,
        )
        self.assertEqual(should_trigger_critic(m_small), (False, "critic_fast_path"))

        # Also works via note-based verification evidence without explicit boolean flag
        m_notes_only = {
            "id": "N36-NOTES",
            "status": "VERIFY_PENDING",
            "changed_files": ["task/board.py"],
            "changed_lines": 40,
            "notes": "Fixed formatting. pytest 8/8 passed; ./ops/verify-harness.sh PASS.",
        }
        self.assertEqual(should_trigger_critic(m_notes_only), (False, "critic_fast_path"))

    def test_keeps_full_llm_critic_for_core_guarded_cross_module_large_unverified_or_scope_drop(self):
        # Core control-plane files must keep full LLM Critic
        for core_path in (
            "task/dispatcher.py",
            "extras/gemini-auto/task/integrator.py",
            "task/patrol.py",
            "task/dag_kernel.py",
            "task/mission.py",
            "task/critic.py",
            "task/meta_audit.py",
        ):
            m = self._base_verified_mission(changed_files=[core_path], changed_lines=10)
            self.assertEqual(should_trigger_critic(m), (True, "verify_pending"), msg=core_path)

        # Guarded harness & agent-doc files must keep full LLM Critic
        for guarded_path in (
            "ops/verify-harness.sh",
            "ops/hooks/pre-commit",
            "AGENTS.md",
            "extras/gemini-auto/SKILL.md",
        ):
            m = self._base_verified_mission(changed_files=[guarded_path], changed_lines=5)
            self.assertEqual(should_trigger_critic(m), (True, "verify_pending"), msg=guarded_path)

        # Cross-module diff (even <=3 files and <=150 lines) must keep full LLM Critic
        m_cross = self._base_verified_mission(
            changed_files=["task/board.py", "swarm/git_ops.py"],
            changed_lines=20,
        )
        self.assertEqual(should_trigger_critic(m_cross), (True, "verify_pending"))

        # >3 files or >150 lines must keep full LLM Critic
        m_many = self._base_verified_mission(
            changed_files=["task/a.py", "task/b.py", "task/c.py", "task/d.py"],
            changed_lines=40,
        )
        self.assertEqual(should_trigger_critic(m_many), (True, "verify_pending"))
        m_large = self._base_verified_mission(
            changed_files=["task/board.py"],
            changed_lines=151,
        )
        self.assertEqual(should_trigger_critic(m_large), (True, "verify_pending"))

        # Missing deterministic test/harness pass evidence must keep full LLM Critic
        m_unverified = {
            "id": "N36-UNVER",
            "status": "VERIFY_PENDING",
            "changed_files": ["task/board.py"],
            "changed_lines": 10,
            "notes": "Implemented change.",
        }
        self.assertEqual(should_trigger_critic(m_unverified), (True, "verify_pending"))

        # Suspected silent_scope_drop phrase in notes must keep full LLM Critic
        m_drop = self._base_verified_mission(
            changed_files=["tests/test_a.py"],
            changed_lines=12,
            notes="unittest PASS; ./ops/verify-harness.sh PASS; skipped remaining integration tests as follow-up.",
        )
        self.assertEqual(should_trigger_critic(m_drop), (True, "verify_pending"))

    def test_fast_path_evaluates_real_git_worktree_diff_and_integrates_directly_on_done(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            repo = pathlib.Path(td) / "repo"
            _init_git_repo(repo)
            wt = prepare_mission_worktree(str(repo), "N36-DIRECT", root / "worktrees")
            wt_dir = pathlib.Path(wt["target_path"])
            (wt_dir / "docs").mkdir()
            (wt_dir / "docs" / "note.md").write_text("# Note\nClean doc update.\n", encoding="utf-8")
            subprocess.run(["git", "add", "docs/note.md"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "docs update"], cwd=str(wt_dir), check=True, capture_output=True)

            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True, "auto_push_repos": []},
                "missions": [{
                    "id": "N36-DIRECT",
                    "priority": 10,
                    "repo": str(repo),
                    "status": "IN_PROGRESS",
                    "worktree_path": str(wt_dir),
                    "worktree_branch": wt["branch"],
                }],
            })
            res = cmd_mission(
                store,
                action="done",
                opts={"id": "N36-DIRECT", "notes": "Updated docs; unittest 5/5 PASS; ./ops/verify-harness.sh PASS."},
            )
            self.assertEqual(res["status"], "DONE")
            self.assertEqual((res.get("integration") or {}).get("status"), "INTEGRATED")
            self.assertTrue((repo / "docs" / "note.md").is_file())


if __name__ == "__main__":
    unittest.main()
