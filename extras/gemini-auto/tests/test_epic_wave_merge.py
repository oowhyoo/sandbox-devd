import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from task.epic import create_epic, materialize_epic_plan
from task.epic_progress import (
    MAX_PROGRESS_ENTRIES,
    append_progress_entry,
    build_epic_progress_tail,
    progress_log_path,
    read_progress_entries,
)
from task.integrator import integrate_verified_mission
from task.mission import (
    DEFAULT_MISSIONS_FILE,
    _build_worker_prompt,
    cmd_mission,
    guard_worker_repo,
    read_missions,
)
from task.repo_guard import ensure_epic_branch, inspect_repo_state, prepare_mission_worktree
from task.store import TaskStore


def _init_git_repo(repo: pathlib.Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "shared.py").write_text("VERSION = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "shared.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_file(wt: pathlib.Path, rel: str, content: str, msg: str) -> str:
    target = wt / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=str(wt), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(wt), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(wt), check=True, capture_output=True, text=True
    ).stdout.strip()


def _rev_parse(repo: pathlib.Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()


class TestEpicWaveMergeAndProgressHandoff(unittest.TestCase):
    def test_wave1_l2_pass_auto_merges_into_epic_and_wave2_sees_code_without_touching_main(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            main_sha = _init_git_repo(repo)
            # Dirty user WIP on main must never be touched or block epic wave merges
            (repo / "shared.py").write_text("VERSION = 999  # user WIP\n", encoding="utf-8")

            store = TaskStore(root=root)
            create_epic(store, {
                "id": "EPIC-W",
                "title": "Wave Merge E2E",
                "goal": "Validate multi-wave epic integration",
                "repo": str(repo),
                "model": "neon",
            })
            mat = materialize_epic_plan(store, "EPIC-W", {
                "notes": "Wave-1 defines contract; Wave-2 consumes it.",
                "missions": [
                    {
                        "id": "EPIC-W-01",
                        "title": "Define wave1 API",
                        "objective": "Add wave1_api.py",
                        "done_criteria": "python3 -m unittest",
                    },
                    {
                        "id": "EPIC-W-02",
                        "title": "Consume wave1 API",
                        "objective": "Import wave1_api in wave2_consumer.py",
                        "depends_on": ["EPIC-W-01"],
                        "done_criteria": "python3 -m unittest",
                    },
                ],
            })
            self.assertEqual(mat["created_count"], 2)
            # epic/epic-w created at main_sha without switching main
            self.assertEqual(_rev_parse(repo, "refs/heads/epic/epic-w"), main_sha)
            self.assertEqual(inspect_repo_state(str(repo))["branch"], "main")

            doc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m1 = next(m for m in doc["missions"] if m["id"] == "EPIC-W-01")
            skip1, wt1, _ = guard_worker_repo(doc, m1, root)
            self.assertIsNone(skip1)
            self.assertEqual(wt1["base_branch"], "epic/epic-w")
            wt1_dir = pathlib.Path(wt1["worktree_path"])
            _commit_file(wt1_dir, "wave1_api.py", "def greet():\n    return 'hello-wave1'\n", "feat: wave1 api")

            # Persist worktree coordinates and run L2 PASS (verified=True)
            m1["worktree_path"] = wt1["worktree_path"]
            m1["worktree_branch"] = wt1["branch"]
            m1["contracts"] = "greet() -> str in wave1_api.py"
            (root / DEFAULT_MISSIONS_FILE).write_text(
                __import__("json").dumps(doc, indent=2), encoding="utf-8"
            )
            res1 = cmd_mission(store, action="done", opts={"id": "EPIC-W-01", "verified": True, "notes": "L2 PASS wave1"})
            self.assertEqual(res1["status"], "DONE")
            self.assertEqual(res1["integration"]["status"], "INTEGRATED")
            self.assertEqual(res1["integration"]["integration_branch"], "epic/epic-w")
            self.assertEqual(res1["integration"]["method"], "fast_forward")
            self.assertFalse(wt1_dir.exists())

            # Main branch and user WIP completely untouched
            self.assertEqual(_rev_parse(repo, "refs/heads/main"), main_sha)
            self.assertFalse((repo / "wave1_api.py").exists())
            self.assertIn("user WIP", (repo / "shared.py").read_text(encoding="utf-8"))
            self.assertNotEqual(_rev_parse(repo, "refs/heads/epic/epic-w"), main_sha)

            # Wave-2 branches from updated epic/epic-w and sees Wave-1 code + bounded progress tail
            doc2 = read_missions(root / DEFAULT_MISSIONS_FILE)
            m2 = next(m for m in doc2["missions"] if m["id"] == "EPIC-W-02")
            skip2, wt2, _ = guard_worker_repo(doc2, m2, root)
            self.assertIsNone(skip2)
            self.assertEqual(wt2["base_branch"], "epic/epic-w")
            wt2_dir = pathlib.Path(wt2["worktree_path"])
            self.assertTrue((wt2_dir / "wave1_api.py").is_file())
            self.assertIn("hello-wave1", (wt2_dir / "wave1_api.py").read_text(encoding="utf-8"))

            prompt2 = _build_worker_prompt(m2, root, worktree=wt2)
            self.assertIn("[Epic Progress Tail:", prompt2)
            self.assertIn("EPIC-W-01", prompt2)
            self.assertIn("wave1_api.py", prompt2)
            self.assertIn("L2 PASS wave1", prompt2)

            # Wave-2 commits & auto-merges into epic/epic-w
            _commit_file(wt2_dir, "wave2_consumer.py", "from wave1_api import greet\nVAL = greet()\n", "feat: wave2")
            m2["worktree_path"] = wt2["worktree_path"]
            m2["worktree_branch"] = wt2["branch"]
            (root / DEFAULT_MISSIONS_FILE).write_text(
                __import__("json").dumps(doc2, indent=2), encoding="utf-8"
            )
            res2 = cmd_mission(store, action="done", opts={"id": "EPIC-W-02", "verified": True, "notes": "L2 PASS wave2"})
            self.assertEqual(res2["status"], "DONE")
            self.assertEqual(res2["integration"]["status"], "INTEGRATED")
            self.assertEqual(_rev_parse(repo, "refs/heads/main"), main_sha)
            self.assertFalse((repo / "wave2_consumer.py").exists())

            # Verify progress.jsonl & progress.md recorded both waves
            pfile = pathlib.Path(m2["progress_file"])
            entries = read_progress_entries(pfile)
            self.assertEqual([e["mission_id"] for e in entries], ["EPIC-W-01", "EPIC-W-02"])
            md_text = pfile.read_text(encoding="utf-8")
            self.assertIn("## Progress Log", md_text)
            self.assertIn("EPIC-W-01", md_text)
            self.assertIn("EPIC-W-02", md_text)

    def test_epic_merge_conflict_cleanly_aborts_and_requeues_with_context_then_caps(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True, exist_ok=True)
            repo = pathlib.Path(td) / "repo"
            main_sha = _init_git_repo(repo)
            store = TaskStore(root=root)

            ensure_epic_branch(str(repo), "epic/epic-c")
            wt1 = prepare_mission_worktree(str(repo), "EPIC-C-01", root / "worktrees", base_branch="epic/epic-c")
            wt2 = prepare_mission_worktree(str(repo), "EPIC-C-02", root / "worktrees", base_branch="epic/epic-c")
            _commit_file(pathlib.Path(wt1["worktree_path"]), "shared.py", "VERSION = 'from-c1'\n", "feat: c1")
            _commit_file(pathlib.Path(wt2["worktree_path"]), "shared.py", "VERSION = 'from-c2'\n", "feat: c2")

            pfile = str(root / "epics" / "epic-c" / "progress.md")
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "EPIC-C-01",
                        "status": "VERIFY_PENDING",
                        "repo": str(repo),
                        "title": "C1",
                        "epic_id": "EPIC-C",
                        "integration_branch": "epic/epic-c",
                        "progress_file": pfile,
                        "worktree_path": wt1["worktree_path"],
                        "worktree_branch": wt1["branch"],
                    },
                    {
                        "id": "EPIC-C-02",
                        "status": "VERIFY_PENDING",
                        "repo": str(repo),
                        "title": "C2",
                        "epic_id": "EPIC-C",
                        "integration_branch": "epic/epic-c",
                        "progress_file": pfile,
                        "worktree_path": wt2["worktree_path"],
                        "worktree_branch": wt2["branch"],
                    },
                ],
            }
            (root / DEFAULT_MISSIONS_FILE).write_text(__import__("json").dumps(missions_doc), encoding="utf-8")

            # C1 merges cleanly
            r1 = cmd_mission(store, action="done", opts={"id": "EPIC-C-01", "verified": True, "notes": "c1 ok"})
            self.assertEqual(r1["status"], "DONE")
            epic_sha_after_c1 = _rev_parse(repo, "refs/heads/epic/epic-c")

            # C2 conflicts -> cleanly aborted, requeued PENDING with conflict_context, epic & main untouched
            r2 = cmd_mission(store, action="done", opts={"id": "EPIC-C-02", "verified": True, "notes": "c2 try 1"})
            self.assertEqual(r2["status"], "PENDING")
            self.assertTrue(r2["integration"]["requeued"])
            self.assertEqual(r2["integration"]["reason"], "cherry_pick_conflict")
            self.assertIn("shared.py", r2["integration"]["conflicts"])
            self.assertEqual(_rev_parse(repo, "refs/heads/epic/epic-c"), epic_sha_after_c1)
            self.assertEqual(_rev_parse(repo, "refs/heads/main"), main_sha)

            # Requeued worker prompt includes explicit conflict context
            saved_c2 = next(m for m in read_missions(root / DEFAULT_MISSIONS_FILE)["missions"] if m["id"] == "EPIC-C-02")
            self.assertEqual(saved_c2["merge_conflict_retries"], 1)
            prompt_c2 = _build_worker_prompt(saved_c2, root)
            self.assertIn("Merge Conflict Retry #1", prompt_c2)
            self.assertIn("shared.py", prompt_c2)
            self.assertIn("epic/epic-c", prompt_c2)

            # Retry #2 still requeues, retry #3 hits cap and hands off to READY_TO_MERGE queue (ADR-011)
            r2_2 = cmd_mission(store, action="done", opts={"id": "EPIC-C-02", "verified": True, "notes": "c2 try 2"})
            self.assertEqual(r2_2["status"], "PENDING")
            r2_3 = cmd_mission(store, action="done", opts={"id": "EPIC-C-02", "verified": True, "notes": "c2 try 3"})
            self.assertEqual(r2_3["status"], "READY_TO_MERGE")

            # Guarded harness file touch on epic child -> immediately NEEDS_MERGE (never requeued)
            wt_h = prepare_mission_worktree(str(repo), "EPIC-C-HARN", root / "worktrees", base_branch="epic/epic-c")
            _commit_file(pathlib.Path(wt_h["worktree_path"]), "ops/verify-harness.sh", "#!/bin/sh\n", "chore: harness")
            h_res = integrate_verified_mission({
                "id": "EPIC-C-HARN",
                "repo": str(repo),
                "integration_branch": "epic/epic-c",
                "worktree_path": wt_h["worktree_path"],
                "worktree_branch": wt_h["branch"],
            })
            self.assertEqual(h_res["status"], "NEEDS_MERGE")
            self.assertEqual(h_res["reason"], "guarded_harness_files_touched")

    def test_progress_ledger_bounded_cap_and_concise_tail_injection(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            pfile = root / "epics" / "epic-b" / "progress.md"
            for idx in range(MAX_PROGRESS_ENTRIES + 12):
                append_progress_entry(pfile, {
                    "mission_id": f"EPIC-B-{idx:02d}",
                    "status": "DONE",
                    "integrated_sha": f"abc{idx:04d}",
                    "changed_files": [f"mod_{idx}.py"],
                    "summary": f"Completed step {idx} " + ("detail " * 25),
                    "contracts": f"iface_{idx}()",
                    "gotchas": f"watch_{idx}",
                })
            entries = read_progress_entries(pfile)
            self.assertEqual(len(entries), MAX_PROGRESS_ENTRIES)
            self.assertTrue(progress_log_path(pfile).is_file())
            self.assertEqual(entries[-1]["mission_id"], f"EPIC-B-{MAX_PROGRESS_ENTRIES + 11:02d}")

            mission = {"id": "EPIC-B-NEXT", "epic_id": "EPIC-B", "progress_file": str(pfile)}
            tail = build_epic_progress_tail(mission, root, max_entries=3, max_chars=360)
            self.assertTrue(tail.startswith("[Epic Progress Tail: "))
            self.assertTrue(tail.endswith("]"))
            self.assertLessEqual(len(tail), 360)
            self.assertIn(f"EPIC-B-{MAX_PROGRESS_ENTRIES + 9:02d}", tail)
            self.assertNotIn("EPIC-B-00", tail)

            # Non-epic mission gets empty tail
            self.assertEqual(build_epic_progress_tail({"id": "PLAIN-1"}, root), "")


if __name__ == "__main__":
    unittest.main()
