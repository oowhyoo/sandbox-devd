import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from task.mission import cmd_mission
from task.mission_promote import _build_epic_opts, promote_mission
from task.store import TaskStore
from task.worker_prompt import build_oversized_scope_hint, detect_oversized_scope


class Norn116OversizedScopeTest(unittest.TestCase):
    def test_verification_scripts_excluded_from_oversized_scope(self):
        mission = {
            "id": "NORN-116-FIX",
            "title": "Fix lease GC bug",
            "objective": (
                "Fix bug in task/lease_gc.py. "
                "Verify with ops/verify-harness.sh, ops/audit-drift.sh, "
                "scripts/check.sh, and tests/run-tests.sh."
            ),
            "done_criteria": "verify-harness.sh and check.sh pass.",
        }
        scope = detect_oversized_scope(mission)
        self.assertFalse(scope["oversized"])
        self.assertEqual(scope["files"], ["task/lease_gc.py"])
        self.assertEqual(scope["file_count"], 1)
        self.assertEqual(scope["module_count"], 1)
        self.assertEqual(build_oversized_scope_hint(mission), "")

    def test_suffix_duplicate_paths_deduplicated(self):
        mission = {
            "id": "NORN-116-DUP",
            "title": "Single file bugfix with relative and full paths",
            "objective": (
                "Update extras/gemini-auto/task/lease_gc.py to handle stale leases. "
                "In task/lease_gc.py, guard empty task IDs."
            ),
            "done_criteria": "tests/test_lease_gc.py and extras/gemini-auto/tests/test_lease_gc.py pass.",
        }
        scope = detect_oversized_scope(mission)
        self.assertFalse(scope["oversized"])
        self.assertEqual(
            scope["files"],
            [
                "extras/gemini-auto/task/lease_gc.py",
                "extras/gemini-auto/tests/test_lease_gc.py",
            ],
        )
        self.assertEqual(scope["file_count"], 2)
        self.assertEqual(scope["module_count"], 2)
        self.assertEqual(build_oversized_scope_hint(mission), "")

    def test_combined_suffix_dupes_and_verification_scripts_stay_non_oversized(self):
        mission = {
            "id": "NORN-116-COMBO",
            "title": "Bugfix with full/rel paths and ops scripts",
            "objective": (
                "Patch extras/gemini-auto/task/worker_prompt.py (task/worker_prompt.py) "
                "and verify via ops/verify-harness.sh, extras/repo/ops/smoke.sh, "
                "check.sh, and run-tests.sh."
            ),
            "done_criteria": "Unit test passes.",
        }
        scope = detect_oversized_scope(mission)
        self.assertFalse(scope["oversized"])
        self.assertEqual(scope["files"], ["extras/gemini-auto/task/worker_prompt.py"])
        self.assertEqual(scope["module_count"], 1)

    def test_distinct_basenames_not_falsely_deduplicated(self):
        mission = {
            "id": "NORN-116-DISTINCT",
            "title": "Distinct files across modules",
            "objective": (
                "Edit task/worker.py, swarm/worker.py, and extension/my_worker.py together."
            ),
            "done_criteria": "All pass.",
        }
        scope = detect_oversized_scope(mission)
        self.assertTrue(scope["oversized"])
        self.assertEqual(scope["file_count"], 3)
        self.assertEqual(scope["module_count"], 3)


class Norn116PromoteDefaultSpawnTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _add_mission(self, mid="M-116", model="neon"):
        return cmd_mission(
            self.store,
            action="add",
            opts={
                "id": mid,
                "priority": 20,
                "repo": str(self.repo),
                "model": model,
                "title": "Promote test",
                "objective": "Decompose complex work into an epic",
                "done_criteria": "All tests pass",
            },
        )

    def test_build_epic_opts_spawn_defaults_true_without_spec_file(self):
        target = {"id": "M-1", "title": "T", "objective": "O", "repo": "/r", "model": "neon"}
        self.assertTrue(_build_epic_opts(target, "EPIC-M-1", {}, [])["spawn"])
        self.assertFalse(_build_epic_opts(target, "EPIC-M-1", {"no_spawn": True}, [])["spawn"])
        self.assertFalse(_build_epic_opts(target, "EPIC-M-1", {"spec_file": "docs/specs/m1.md"}, [])["spawn"])
        self.assertTrue(_build_epic_opts(target, "EPIC-M-1", {"escalate": True}, [])["spawn"])
        self.assertFalse(_build_epic_opts(target, "EPIC-M-1", {"escalate": True, "no_spawn": True}, [])["spawn"])

    def test_promote_mission_spawns_initializer_by_default_when_no_spec_file(self):
        self._add_mission(mid="M-116-SPAWN", model="neon")
        spawned_calls = []

        def _fake_cmd_new(store, opts, client_factory=None):
            spawned_calls.append(dict(opts))
            return {
                "task_id": "t_init_116",
                "account": "ultra",
                "model": opts["model"],
                "chat_url": "https://gemini.google.com/app/init116",
            }

        with mock.patch("task.epic.cmd_new", side_effect=_fake_cmd_new):
            res = promote_mission(self.store, self.root / "missions.json", {"id": "M-116-SPAWN"})

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "PROMOTED")
        self.assertEqual(len(spawned_calls), 1)
        self.assertEqual(spawned_calls[0]["role"], "epic:initializer")
        self.assertEqual(res["epic"]["initializer_task_id"], "t_init_116")

    def test_promote_mission_respects_explicit_no_spawn(self):
        self._add_mission(mid="M-116-NOSPAWN", model="neon")
        with mock.patch("task.epic.cmd_new") as mock_new:
            res = promote_mission(
                self.store,
                self.root / "missions.json",
                {"id": "M-116-NOSPAWN", "no_spawn": True},
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "PROMOTED")
        mock_new.assert_not_called()
        self.assertIsNone(res.get("initializer"))


if __name__ == "__main__":
    unittest.main()
