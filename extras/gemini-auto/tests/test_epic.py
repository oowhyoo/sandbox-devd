import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from task.dag_kernel import MissionNode, mission_from_dict
from task.epic import (
    DEFAULT_EPICS_FILE,
    EPIC_STATE_DONE,
    EPIC_STATE_FINAL_VERIFY,
    EPIC_STATE_PARKED,
    EPIC_STATE_PLANNING,
    EPIC_STATE_RUNNING,
    build_initializer_prompt,
    cmd_epic,
    compute_epic_status,
    create_epic,
    default_integration_branch,
    materialize_epic_plan,
    read_epics,
    validate_epic_transition,
)
from task.integrator import _integrate_into_epic_branch
from task.mission import DEFAULT_MISSIONS_FILE, _build_worker_prompt, cmd_mission, read_missions
from task.store import TaskError, TaskStore


class EpicSchemaAndStateMachineTest(unittest.TestCase):
    def test_mission_node_epic_fields_default_and_from_dict(self):
        bare = MissionNode(id="M1")
        self.assertEqual(bare.epic_id, "")
        self.assertEqual(bare.integration_branch, "")
        self.assertEqual(bare.progress_file, "")

        node = mission_from_dict({
            "id": "EPIC-01-01",
            "priority": 25,
            "repo": "/tmp/demo",
            "model": "neon",
            "epic_id": "EPIC-01",
            "integration_branch": "epic/epic-01",
            "progress_file": "/tmp/epics/epic-01/progress.md",
        })
        self.assertEqual(node.epic_id, "EPIC-01")
        self.assertEqual(node.integration_branch, "epic/epic-01")
        self.assertEqual(node.progress_file, "/tmp/epics/epic-01/progress.md")

    def test_state_machine_transitions(self):
        self.assertTrue(validate_epic_transition(EPIC_STATE_PLANNING, EPIC_STATE_RUNNING))
        self.assertTrue(validate_epic_transition(EPIC_STATE_PLANNING, EPIC_STATE_PARKED))
        self.assertFalse(validate_epic_transition(EPIC_STATE_PLANNING, EPIC_STATE_DONE))
        self.assertFalse(validate_epic_transition(EPIC_STATE_PLANNING, EPIC_STATE_FINAL_VERIFY))

        self.assertTrue(validate_epic_transition(EPIC_STATE_RUNNING, EPIC_STATE_FINAL_VERIFY))
        self.assertTrue(validate_epic_transition(EPIC_STATE_RUNNING, EPIC_STATE_PARKED))
        self.assertTrue(validate_epic_transition(EPIC_STATE_RUNNING, EPIC_STATE_PLANNING))
        self.assertFalse(validate_epic_transition(EPIC_STATE_RUNNING, EPIC_STATE_DONE))

        self.assertTrue(validate_epic_transition(EPIC_STATE_FINAL_VERIFY, EPIC_STATE_DONE))
        self.assertTrue(validate_epic_transition(EPIC_STATE_FINAL_VERIFY, EPIC_STATE_RUNNING))
        self.assertTrue(validate_epic_transition(EPIC_STATE_FINAL_VERIFY, EPIC_STATE_PARKED))

        self.assertFalse(validate_epic_transition(EPIC_STATE_DONE, EPIC_STATE_RUNNING))
        self.assertTrue(validate_epic_transition(EPIC_STATE_PARKED, EPIC_STATE_RUNNING))
        self.assertTrue(validate_epic_transition(EPIC_STATE_PARKED, EPIC_STATE_PLANNING))

    def test_mission_add_persists_epic_fields_and_worker_prompt_includes_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            res = cmd_mission(store, action="add", opts={
                "id": "E1-01",
                "title": "Build core schema",
                "repo": "/tmp/repo",
                "model": "helium",
                "done_criteria": "python3 -m unittest tests.test_epic",
                "epic_id": "E1",
                "integration_branch": "epic/e1",
                "progress_file": str(root / "epics" / "e1" / "progress.md"),
            })
            self.assertTrue(res["ok"])
            saved = read_missions(root / DEFAULT_MISSIONS_FILE)["missions"][0]
            self.assertEqual(saved["epic_id"], "E1")
            self.assertEqual(saved["integration_branch"], "epic/e1")
            self.assertTrue(saved["progress_file"].endswith("progress.md"))

            prompt = _build_worker_prompt(saved, root)
            self.assertIn("Epic Context:", prompt)
            self.assertIn("epic=E1", prompt)
            self.assertIn("branch=epic/e1", prompt)
            self.assertIn("progress=", prompt)


class EpicInitializerAndMaterializationTest(unittest.TestCase):
    def test_create_epic_persists_and_writes_progress_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            res = create_epic(store, {
                "id": "NORN-EPIC-01",
                "title": "Epic Harness Phase 1",
                "goal": "Design and build the Epic harness initializer and schema",
                "repo": "/tmp/demo-repo",
                "model": "neon",
                "priority": 20,
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["epic"]["status"], EPIC_STATE_PLANNING)
            self.assertEqual(res["epic"]["integration_branch"], default_integration_branch("NORN-EPIC-01"))
            self.assertEqual(res["epic"]["integration_branch"], "epic/norn-epic-01")
            self.assertIn("Read-Only Initializer Planning Pass", res["initializer_prompt"])
            self.assertIn("do NOT edit repo source files", res["initializer_prompt"])

            epics_doc = read_epics(root / DEFAULT_EPICS_FILE)
            self.assertEqual(len(epics_doc["epics"]), 1)
            self.assertEqual(epics_doc["epics"][0]["id"], "NORN-EPIC-01")

            pfile = pathlib.Path(res["progress_file"])
            self.assertTrue(pfile.is_file())
            ledger = pfile.read_text(encoding="utf-8")
            self.assertIn("Epic Progress: NORN-EPIC-01", ledger)
            self.assertIn("epic/norn-epic-01", ledger)

            with self.assertRaises(TaskError) as ctx:
                create_epic(store, {"id": "NORN-EPIC-01", "title": "Dup"})
            self.assertEqual(ctx.exception.code, "ERR_DUPLICATE_EPIC")

    def test_create_epic_with_spawn_launches_readonly_initializer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            fake_new = mock.Mock(return_value={
                "task_id": "t_init01",
                "account": "pro",
                "model": "neon",
                "chat_url": "https://gemini.google.com/app/abc123",
            })
            with mock.patch("task.epic.cmd_new", fake_new):
                res = create_epic(store, {
                    "id": "EPIC-INIT",
                    "title": "Spawned Initializer",
                    "goal": "Decompose goal into verified DAG",
                    "repo": "/tmp/demo-repo",
                    "spawn": True,
                })
            self.assertEqual(res["initializer"]["task_id"], "t_init01")
            self.assertEqual(res["epic"]["initializer_task_id"], "t_init01")
            called_opts = fake_new.call_args.args[1]
            self.assertEqual(called_opts["role"], "epic:initializer")
            self.assertIn("Read-Only Initializer Planning Pass", called_opts["prompt"])
            saved = read_epics(root / DEFAULT_EPICS_FILE)["epics"][0]
            self.assertEqual(saved["initializer_task_id"], "t_init01")

    def test_materialize_epic_plan_happy_path_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            create_epic(store, {
                "id": "EPIC-42",
                "title": "Multi-wave Feature",
                "goal": "Deliver multi-wave feature safely on epic/epic-42",
                "repo": "/tmp/demo-repo",
                "model": "neon",
                "priority": 25,
            })
            plan = {
                "notes": "Wave 1 builds schema; Wave 2 wires integrator.",
                "missions": [
                    {
                        "id": "EPIC-42-02",
                        "title": "Wire wave integrator",
                        "objective": "Integrate verified branches into epic/epic-42",
                        "depends_on": ["EPIC-42-01"],
                        "lock_scope": "task/integrator",
                        "done_criteria": "python3 -m unittest tests.test_epic passes",
                    },
                    {
                        "id": "EPIC-42-01",
                        "title": "Add Epic schema",
                        "objective": "Add schema fields",
                        "depends_on": [],
                        "lock_scope": "task/epic",
                        "model": "helium",
                        "done_criteria": "python3 -m unittest tests.test_dag_kernel passes",
                    },
                ],
            }
            mat = materialize_epic_plan(store, "EPIC-42", plan)
            self.assertTrue(mat["ok"])
            self.assertEqual(mat["created_count"], 2)
            # Topological order puts dependency first
            self.assertEqual(mat["created_mission_ids"], ["EPIC-42-01", "EPIC-42-02"])
            self.assertEqual(mat["epic"]["status"], EPIC_STATE_RUNNING)

            mdoc = read_missions(root / DEFAULT_MISSIONS_FILE)
            by_id = {m["id"]: m for m in mdoc["missions"]}
            self.assertEqual(by_id["EPIC-42-01"]["epic_id"], "EPIC-42")
            self.assertEqual(by_id["EPIC-42-01"]["integration_branch"], "epic/epic-42")
            self.assertTrue(by_id["EPIC-42-01"]["worktree"])
            self.assertEqual(by_id["EPIC-42-02"]["depends_on"], ["EPIC-42-01"])
            self.assertEqual(by_id["EPIC-42-02"]["model"], "neon")

            ledger = pathlib.Path(mat["progress_file"]).read_text(encoding="utf-8")
            self.assertIn("EPIC-42-01", ledger)
            self.assertIn("EPIC-42-02", ledger)
            self.assertIn("Wave 1 builds schema", ledger)

            # Mark both missions DONE (archiving them into done_ids) and verify recommended_state -> FINAL_VERIFY
            cmd_mission(store, action="done", opts={"id": "EPIC-42-01", "notes": "done 1", "verified": True})
            st_mid = cmd_epic(store, action="status", opts={"id": "EPIC-42"})
            self.assertEqual(st_mid["counts"]["done"], 1)
            self.assertEqual(st_mid["counts"]["pending"], 1)
            self.assertEqual(st_mid["progress_pct"], 50.0)
            self.assertEqual(st_mid["recommended_state"], EPIC_STATE_RUNNING)

            cmd_mission(store, action="done", opts={"id": "EPIC-42-02", "notes": "done 2", "verified": True})
            st_end = cmd_epic(store, action="status", opts={"id": "EPIC-42"})
            self.assertEqual(st_end["counts"]["done"], 2)
            self.assertEqual(st_end["progress_pct"], 100.0)
            self.assertEqual(st_end["recommended_state"], EPIC_STATE_FINAL_VERIFY)

    def test_materialize_rejects_cycles_missing_deps_and_missing_done_criteria(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = TaskStore(root=root)
            create_epic(store, {"id": "EPIC-BAD", "title": "Validation tests", "repo": "/tmp/r"})

            with self.assertRaises(TaskError) as c_cyc:
                materialize_epic_plan(store, "EPIC-BAD", {
                    "missions": [
                        {"id": "A", "title": "A", "depends_on": ["B"], "done_criteria": "pytest"},
                        {"id": "B", "title": "B", "depends_on": ["A"], "done_criteria": "pytest"},
                    ],
                })
            self.assertEqual(c_cyc.exception.code, "ERR_DAG_CYCLE")

            with self.assertRaises(TaskError) as c_miss:
                materialize_epic_plan(store, "EPIC-BAD", {
                    "missions": [
                        {"id": "A", "title": "A", "depends_on": ["NOPE"], "done_criteria": "pytest"},
                    ],
                })
            self.assertEqual(c_miss.exception.code, "ERR_DAG_MISSING_DEP")

            with self.assertRaises(TaskError) as c_crit:
                materialize_epic_plan(store, "EPIC-BAD", {
                    "missions": [
                        {"id": "A", "title": "A", "depends_on": []},
                    ],
                })
            self.assertEqual(c_crit.exception.code, "ERR_INVALID_PLAN")

    def test_compute_epic_status_recommends_parked_when_all_remaining_blocked(self):
        epic = {"id": "E-BLK", "status": EPIC_STATE_RUNNING, "child_mission_ids": ["M1", "M2"]}
        missions = [
            {"id": "M1", "status": "DONE", "epic_id": "E-BLK"},
            {"id": "M2", "status": "NEEDS_MERGE", "epic_id": "E-BLK"},
        ]
        st = compute_epic_status(epic, missions, [])
        self.assertEqual(st["counts"]["blocked"], 1)
        self.assertEqual(st["recommended_state"], EPIC_STATE_PARKED)


class EpicCliTest(unittest.TestCase):
    def _run_gtask(self, root: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "GAUTO_ROOT": str(root)}
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "gtask"), *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_gtask_epic_add_ls_status_materialize_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "notes": "CLI test plan",
                "missions": [
                    {
                        "id": "CLI-E1-01",
                        "title": "Step 1",
                        "objective": "Do step 1",
                        "done_criteria": "python3 -m unittest tests.test_epic",
                    },
                    {
                        "id": "CLI-E1-02",
                        "title": "Step 2",
                        "objective": "Do step 2",
                        "depends_on": ["CLI-E1-01"],
                        "done_criteria": "python3 -m unittest tests.test_harness_gates",
                    },
                ],
            }), encoding="utf-8")

            p_add = self._run_gtask(
                root, "epic", "add",
                "--id", "CLI-E1",
                "--title", "CLI Epic",
                "--repo", "/tmp/demo",
                "--goal", "Verify CLI end-to-end",
                "--plan-file", str(plan_path),
                "--json",
            )
            self.assertEqual(p_add.returncode, 0, msg=p_add.stderr + p_add.stdout)
            add_doc = json.loads(p_add.stdout)
            self.assertTrue(add_doc["ok"])
            self.assertEqual(add_doc["epic"]["status"], EPIC_STATE_RUNNING)
            self.assertEqual(add_doc["materialized"]["created_count"], 2)

            p_ls = self._run_gtask(root, "epic", "ls", "--json")
            self.assertEqual(p_ls.returncode, 0, msg=p_ls.stderr)
            ls_doc = json.loads(p_ls.stdout)
            self.assertEqual(ls_doc["count"], 1)
            self.assertEqual(ls_doc["epics"][0]["id"], "CLI-E1")

            p_st = self._run_gtask(root, "epic", "status", "CLI-E1", "--json")
            self.assertEqual(p_st.returncode, 0, msg=p_st.stderr)
            st_doc = json.loads(p_st.stdout)
            self.assertEqual(st_doc["id"], "CLI-E1")
            self.assertEqual(st_doc["counts"]["total"], 2)
            self.assertEqual(len(st_doc["children"]), 2)

            p_bad = self._run_gtask(root, "epic", "show", "--json")
            self.assertEqual(p_bad.returncode, 2)
            bad_doc = json.loads(p_bad.stdout)
            self.assertIn("gtask epic status", bad_doc["error"]["message"])


class EpicWorktreeIntegrationTest(unittest.TestCase):
    def _git(self, cwd: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def _init_repo(self, root: pathlib.Path) -> None:
        self._git(root, "init", "-b", "main")
        self._git(root, "config", "user.name", "Test")
        self._git(root, "config", "user.email", "test@example.com")
        (root / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(root, "add", "base.txt")
        self._git(root, "commit", "-m", "init")

    def test_reuses_clean_existing_epic_worktree_without_removing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._init_repo(repo)

            epic_branch = "epic/norn-72-clean"
            epic_wt = base / "epic-wt"
            self._git(repo, "worktree", "add", "-b", epic_branch, str(epic_wt), "main")

            child_branch = "mission/norn-72-child-1"
            child_wt = base / "child-wt"
            self._git(repo, "worktree", "add", "-b", child_branch, str(child_wt), epic_branch)
            (child_wt / "feature.txt").write_text("child change\n", encoding="utf-8")
            self._git(child_wt, "add", "feature.txt")
            self._git(child_wt, "commit", "-m", "feat: add feature")

            mission = {
                "id": "NORN-72-01",
                "worktree_branch": child_branch,
                "worktree_path": str(child_wt),
            }
            res = _integrate_into_epic_branch(repo, str(repo), mission, epic_branch)
            self.assertEqual(res["status"], "INTEGRATED", msg=res)
            self.assertTrue(epic_wt.is_dir())
            self.assertEqual((epic_wt / "feature.txt").read_text(encoding="utf-8"), "child change\n")
            self.assertEqual(self._git(epic_wt, "status", "--porcelain"), "")

    def test_rejects_dirty_existing_epic_worktree_with_epic_worktree_dirty(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._init_repo(repo)

            epic_branch = "epic/norn-72-dirty"
            epic_wt = base / "epic-wt"
            self._git(repo, "worktree", "add", "-b", epic_branch, str(epic_wt), "main")
            (epic_wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")

            child_branch = "mission/norn-72-child-2"
            child_wt = base / "child-wt"
            self._git(repo, "worktree", "add", "-b", child_branch, str(child_wt), epic_branch)
            (child_wt / "feature.txt").write_text("child change\n", encoding="utf-8")
            self._git(child_wt, "add", "feature.txt")
            self._git(child_wt, "commit", "-m", "feat: add feature")

            mission = {
                "id": "NORN-72-02",
                "worktree_branch": child_branch,
                "worktree_path": str(child_wt),
            }
            res = _integrate_into_epic_branch(repo, str(repo), mission, epic_branch)
            self.assertEqual(res["status"], "NEEDS_MERGE", msg=res)
            self.assertEqual(res["reason"], "epic_worktree_dirty")
            self.assertEqual(res["worktree"], str(epic_wt))
            self.assertTrue(epic_wt.is_dir())
            self.assertTrue((epic_wt / "wip.txt").is_file())

    def test_preserves_ephemeral_worktree_when_epic_branch_not_checked_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self._init_repo(repo)

            epic_branch = "epic/norn-72-ephemeral"
            self._git(repo, "branch", epic_branch, "main")

            child_branch = "mission/norn-72-child-3"
            child_wt = base / "child-wt"
            self._git(repo, "worktree", "add", "-b", child_branch, str(child_wt), epic_branch)
            (child_wt / "ephemeral.txt").write_text("ephemeral change\n", encoding="utf-8")
            self._git(child_wt, "add", "ephemeral.txt")
            self._git(child_wt, "commit", "-m", "feat: ephemeral test")

            mission = {
                "id": "NORN-72-03",
                "worktree_branch": child_branch,
                "worktree_path": str(child_wt),
            }
            res = _integrate_into_epic_branch(repo, str(repo), mission, epic_branch)
            self.assertEqual(res["status"], "INTEGRATED", msg=res)
            self.assertEqual(self._git(repo, "show", f"{epic_branch}:ephemeral.txt"), "ephemeral change")
            wt_list = self._git(repo, "worktree", "list", "--porcelain")
            self.assertNotIn("norn-epic-int-", wt_list)


if __name__ == "__main__":
    unittest.main()
