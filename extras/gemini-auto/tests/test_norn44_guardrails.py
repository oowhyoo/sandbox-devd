import pathlib
import tempfile
import unittest

import datetime
import json

from task.dispatcher import DispatcherConfig, _transition_non_running_mission
from task.memory import MemoryStore, retire_regressive_playbooks
from task.meta_efficacy import (
    FIRST_PASS_REGRESSION_DROP,
    _compute_efficacy_delta,
    evaluate_post_merge_efficacy,
    record_pre_merge_baseline,
)
from task.mission import DEFAULT_MAX_ATTEMPTS, cmd_mission
from task.store import TaskStore, write_json_atomic
from task.worker_prompt import (
    _build_worker_prompt,
    build_oversized_scope_hint,
    detect_oversized_scope,
)


class BoundedRetryCeilingTest(unittest.TestCase):
    def test_default_max_attempts_is_three_and_explicit_override_respected(self):
        self.assertEqual(DEFAULT_MAX_ATTEMPTS, 3)
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            res_default = cmd_mission(
                store,
                action="add",
                opts={"id": "CORE-01", "title": "Fix parser", "objective": "Fix task/a.py"},
            )
            self.assertEqual(res_default["mission"]["max_attempts"], 3)

            res_explicit = cmd_mission(
                store,
                action="add",
                opts={"id": "CORE-02", "title": "Custom cap", "max_attempts": 5},
            )
            self.assertEqual(res_explicit["mission"]["max_attempts"], 5)

    def test_exhausted_standard_mission_parks_with_failure_digest_and_no_silent_bump(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "CORE-EX-01",
                "status": "IN_PROGRESS",
                "priority": 5,
                "attempts": 3,
                "max_attempts": 3,
                "last_task_id": "t_99",
                "notes": "unittest failed on parser seam",
            }
            res = _transition_non_running_mission(
                store,
                mission,
                ("CORE-EX-01", "t_99", "FAILED", ""),
                DispatcherConfig(dry_run=True),
                lambda *_a, **_kw: None,
            )
            self.assertEqual(res["to"], "PARKED_NEEDS_DECISION")
            self.assertEqual(mission["status"], "PARKED_NEEDS_DECISION")
            self.assertEqual(mission["max_attempts"], 3)
            self.assertEqual(mission["last_halt_reason"], "max_attempts_exhausted:FAILED")
            self.assertEqual(mission["parked_reason"], "max_attempts_exhausted:FAILED")
            digest = str(mission.get("failure_digest") or "")
            self.assertTrue(digest)
            self.assertIn("CORE-EX-01", digest)
            self.assertIn("3/3", digest)
            self.assertIn("max_attempts_exhausted:FAILED", digest)
            self.assertEqual(res.get("failure_digest"), digest)

    def test_legacy_mission_without_max_attempts_defaults_to_three(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "CORE-LEGACY-01",
                "status": "IN_PROGRESS",
                "priority": 10,
                "attempts": 3,
                "last_task_id": "t_100",
            }
            res = _transition_non_running_mission(
                store,
                mission,
                ("CORE-LEGACY-01", "t_100", "RELEASED", ""),
                DispatcherConfig(dry_run=True),
                lambda *_a, **_kw: None,
            )
            self.assertEqual(res["to"], "PARKED_NEEDS_DECISION")
            self.assertEqual(mission["status"], "PARKED_NEEDS_DECISION")
            self.assertIn("3/3", str(mission.get("failure_digest") or ""))

    def test_exhausted_routine_auto_mission_still_auto_drops_per_norn39(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "PATROL-AUTO-01",
                "status": "IN_PROGRESS",
                "priority": 20,
                "origin": "portfolio_patrol",
                "auto_generated": True,
                "attempts": 3,
                "max_attempts": 3,
                "last_task_id": "t_101",
            }
            res = _transition_non_running_mission(
                store,
                mission,
                ("PATROL-AUTO-01", "t_101", "FAILED", ""),
                DispatcherConfig(dry_run=True),
                lambda *_a, **_kw: None,
            )
            self.assertEqual(res["to"], "AUTO_DROPPED")
            self.assertEqual(mission["status"], "AUTO_DROPPED")

    def test_non_exhausted_halted_mission_stays_halted_for_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(pathlib.Path(td))
            mission = {
                "id": "CORE-CAP-01",
                "status": "IN_PROGRESS",
                "priority": 5,
                "attempts": 1,
                "max_attempts": 3,
                "last_task_id": "t_102",
            }
            res = _transition_non_running_mission(
                store,
                mission,
                ("CORE-CAP-01", "t_102", "HALTED", "captcha_challenge"),
                DispatcherConfig(dry_run=True),
                lambda *_a, **_kw: None,
            )
            self.assertEqual(res["to"], "HALTED")
            self.assertEqual(mission["status"], "HALTED")
            self.assertEqual(mission["last_halt_reason"], "captcha_challenge")


class OversizedScopeHintTest(unittest.TestCase):
    def test_oversized_mission_by_file_count_attaches_hint_on_add_and_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            obj = (
                "Update task/a.py, task/b.py, task/c.py, task/d.py, "
                "task/e.py, and task/f.py with new validation."
            )
            res = cmd_mission(
                store,
                action="add",
                opts={"id": "BIG-FILES-01", "title": "Six files", "objective": obj, "repo": str(root)},
            )
            card = res["mission"]
            scope = detect_oversized_scope(card)
            self.assertTrue(scope["oversized"])
            self.assertEqual(scope["file_count"], 6)
            hint = str(card.get("oversized_scope_hint") or "")
            self.assertIn("gtask mission promote BIG-FILES-01", hint)
            prompt = _build_worker_prompt(card, root)
            self.assertIn("gtask mission promote BIG-FILES-01", prompt)
            self.assertIn("80%-Horizon", prompt)

    def test_oversized_mission_by_module_count_injects_hint_in_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mission = {
                "id": "BIG-MODS-01",
                "title": "Cross-module refactor",
                "objective": "Modify task/mission.py, swarm/git_ops.py, and extension/background.js together.",
                "done_criteria": "All tests pass.",
                "repo": str(root),
            }
            scope = detect_oversized_scope(mission)
            self.assertTrue(scope["oversized"])
            self.assertGreaterEqual(scope["module_count"], 3)
            hint = build_oversized_scope_hint(mission)
            self.assertIn("gtask mission promote BIG-MODS-01", hint)
            prompt = _build_worker_prompt(mission, root)
            self.assertIn(hint, prompt)

    def test_small_mission_epic_child_and_read_only_skip_oversized_hint(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root)
            small = cmd_mission(
                store,
                action="add",
                opts={
                    "id": "SMALL-01",
                    "title": "Two files",
                    "objective": "Update task/mission.py and task/dispatcher.py",
                    "repo": str(root),
                },
            )["mission"]
            self.assertNotIn("oversized_scope_hint", small)
            self.assertNotIn("80%-Horizon", _build_worker_prompt(small, root))

            epic_child = cmd_mission(
                store,
                action="add",
                opts={
                    "id": "EPIC-CHILD-01",
                    "title": "Epic child",
                    "epic_id": "EPIC-01",
                    "objective": "Touch task/a.py, swarm/b.py, extension/c.js, app/d.py, ops/e.py, tests/f.py",
                    "repo": str(root),
                },
            )["mission"]
            self.assertNotIn("oversized_scope_hint", epic_child)
            self.assertNotIn("80%-Horizon", _build_worker_prompt(epic_child, root))

            ro = cmd_mission(
                store,
                action="add",
                opts={
                    "id": "RO-BIG-01",
                    "title": "Read only audit",
                    "read_only": True,
                    "objective": "Audit task/a.py, swarm/b.py, extension/c.js, app/d.py, ops/e.py, tests/f.py",
                    "repo": str(root),
                },
            )["mission"]
            self.assertNotIn("oversized_scope_hint", ro)

    def test_oversized_prompt_stays_within_950_fixed_overhead_without_bloat(self):
        from task.prompt_health import MAX_FIXED_OVERHEAD_CHARS, analyze_prompt_health

        self.assertEqual(MAX_FIXED_OVERHEAD_CHARS, 1000)
        root = pathlib.Path("~/.local/share/gemini-auto").expanduser()
        mission = {
            "id": "MM-AUDIT-01",
            "title": "Cross-module audit",
            "objective": "Modify task/mission.py, swarm/git_ops.py, and extension/background.js together.",
            "done_criteria": "All tests pass.",
            "repo": "/home/ffmx_debian/.local/share/gemini-auto/worktrees/sandbox-devd-mm-audit-01",
            "model": "helium",
        }
        for model, dirty_main in (("helium", False), ("neon", False), ("helium", True)):
            m = dict(mission, model=model)
            wt = {"target_path": m["repo"], "branch": "mission/mm-audit-01", "dirty_main_checkout": dirty_main}
            prompt = _build_worker_prompt(m, root, worktree=wt, repo_state={"dirty": dirty_main})
            self.assertIn("80%-Horizon", prompt)
            self.assertIn("[commit_contract:", prompt)
            self.assertIn("File-Spool", prompt)
            health = analyze_prompt_health(prompt, m, commit_contract_active=True)
            overhead = health["fixed_overhead_chars"]
            self.assertLessEqual(overhead, 950, f"{model}/dirty={dirty_main}: {overhead}")
            self.assertNotIn("prompt_bloat", health["alerts"])

    def test_negative_guardrail_clauses_excluded_from_oversized_detection(self):
        mission = {
            "id": "AR-NEG-01",
            "title": "Single test update",
            "objective": (
                "Update tests/test_worker.py to verify parsing. "
                "Do NOT modify task/mission.py, swarm/git_ops.py, or extension/background.js. "
                "Never edit app/bridge.py or ops/verify-harness.sh. "
                "Keep behavior intact without modifying docs/arch.md, config/a.json, and web/index.html; "
                "zero unintended edits outside tests/test_worker.py."
            ),
            "done_criteria": "tests/test_worker.py passes.",
        }
        scope = detect_oversized_scope(mission)
        self.assertFalse(scope["oversized"])
        self.assertEqual(scope["files"], ["tests/test_worker.py"])
        self.assertEqual(scope["module_count"], 1)
        self.assertEqual(build_oversized_scope_hint(mission), "")

    def test_narrow_lock_scope_suppresses_oversized_hint_only_for_concrete_small_paths(self):
        single_file_card = {
            "id": "AR-TEST-04",
            "title": "Add regression test",
            "lock_scope": "tests/test_ar04.py",
            "objective": "Inspect task/a.py, swarm/b.py, extension/c.js, app/d.py and assert behavior in tests/test_ar04.py.",
            "done_criteria": "Unit test passes.",
        }
        scope = detect_oversized_scope(single_file_card)
        self.assertFalse(scope["oversized"])
        self.assertEqual(scope["file_count"], 1)
        self.assertEqual(scope["module_count"], 1)
        self.assertEqual(scope["files"], ["tests/test_ar04.py"])

        two_file_card = dict(single_file_card, lock_scope="task/worker_prompt.py, tests/test_norn44_guardrails.py")
        scope_two = detect_oversized_scope(two_file_card)
        self.assertFalse(scope_two["oversized"])
        self.assertEqual(scope_two["file_count"], 2)
        self.assertEqual(scope_two["module_count"], 2)

        dir_scope_card = dict(single_file_card, lock_scope="tests/")
        self.assertTrue(detect_oversized_scope(dir_scope_card)["oversized"])

        wide_lock_scope_card = dict(
            single_file_card,
            lock_scope="task/a.py, swarm/b.py, extension/c.js",
        )
        self.assertTrue(detect_oversized_scope(wide_lock_scope_card)["oversized"])

    def test_repair_context_and_stale_persisted_hint_do_not_emit_promote_hint(self):
        root = pathlib.Path("~/.local/share/gemini-auto").expanduser()
        repair_card = {
            "id": "REPAIR-01",
            "title": "Fix integration failure",
            "objective": "Modify task/a.py, swarm/b.py, extension/c.js.",
            "oversized_scope_hint": "[80%-Horizon]: 3f/3m; eval `devctl -- gtask mission promote REPAIR-01` pre-edit.",
            "repair_context": {"round": 1, "max_rounds": 2, "instructions": "Fix failing test."},
        }
        prompt_repair = _build_worker_prompt(repair_card, root)
        self.assertNotIn("80%-Horizon", prompt_repair)
        self.assertNotIn("gtask mission promote REPAIR-01", prompt_repair)
        self.assertIn("Integration Repair Round 1/2", prompt_repair)

        legacy_stale = {
            "id": "AR-TEST-04",
            "title": "Legacy single-file card with stale hint",
            "lock_scope": "tests/test_ar04.py",
            "objective": "Inspect task/a.py, swarm/b.py, extension/c.js. Do NOT modify them.",
            "oversized_scope_hint": "[80%-Horizon]: 3f/3m; eval `devctl -- gtask mission promote AR-TEST-04` pre-edit.",
        }
        prompt_legacy = _build_worker_prompt(legacy_stale, root)
        self.assertNotIn("80%-Horizon", prompt_legacy)
        self.assertNotIn("gtask mission promote AR-TEST-04` pre-edit", prompt_legacy)


class NonRegressionEfficacyGuardTest(unittest.TestCase):
    def test_compute_efficacy_delta_flags_first_pass_rate_drop_ge_010(self):
        self.assertAlmostEqual(FIRST_PASS_REGRESSION_DROP, 0.10)
        pre = {"devd_error_rate": 0.05, "wake_count": 4, "demand_idle_ratio": 0.20, "first_pass_rate": 0.85}
        post_drop = {"devd_error_rate": 0.04, "wake_count": 3, "demand_idle_ratio": 0.15, "first_pass_rate": 0.75}
        delta, verdict = _compute_efficacy_delta(pre, post_drop)
        self.assertEqual(verdict, "REGRESSED")
        self.assertTrue(delta["regression_suspected"])
        self.assertAlmostEqual(delta["first_pass_rate_delta"], -0.10, places=4)

        post_minor = {"devd_error_rate": 0.04, "wake_count": 3, "demand_idle_ratio": 0.15, "first_pass_rate": 0.78}
        delta_ok, verdict_ok = _compute_efficacy_delta(pre, post_minor)
        self.assertEqual(verdict_ok, "IMPROVED")
        self.assertFalse(delta_ok["regression_suspected"])
        self.assertAlmostEqual(delta_ok["first_pass_rate_delta"], -0.07, places=4)

    def test_retire_regressive_playbooks_retires_only_newly_promoted_unpinned(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            t0 = 1_750_000_000.0
            old_iso = datetime.datetime.fromtimestamp(t0 - 864000, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            new_iso = datetime.datetime.fromtimestamp(t0 + 60, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            mem = MemoryStore(root=root)
            write_json_atomic(
                mem.playbooks_path,
                {
                    "version": 1,
                    "playbooks": [
                        {"id": "PB-OLD", "title": "Old", "rule": "old", "active": True, "created_at": old_iso},
                        {"id": "PB-PIN", "title": "Pin", "rule": "pin", "active": True, "pinned": True, "created_at": new_iso},
                        {"id": "PB-R01", "title": "New", "rule": "new", "active": True, "source": "reflexion:task_failure", "created_at": new_iso},
                    ],
                },
            )
            no_drop = retire_regressive_playbooks(root=root, pre_first_pass_rate=0.90, post_first_pass_rate=0.84, since_ts=t0)
            self.assertFalse(no_drop["regression_suspected"])
            self.assertEqual(no_drop["retired_ids"], [])

            dropped = retire_regressive_playbooks(root=root, pre_first_pass_rate=0.90, post_first_pass_rate=0.78, since_ts=t0)
            self.assertTrue(dropped["regression_suspected"])
            self.assertEqual(dropped["retired_ids"], ["PB-R01"])
            by_id = {pb["id"]: pb for pb in mem.load_playbooks()["playbooks"]}
            self.assertTrue(by_id["PB-OLD"]["active"])
            self.assertTrue(by_id["PB-PIN"]["active"])
            self.assertFalse(by_id["PB-R01"]["active"])
            self.assertTrue(by_id["PB-R01"].get("regression_suspected"))
            self.assertIn("regression_suspected", str(by_id["PB-R01"].get("pruned_reason") or ""))

    def test_evaluate_post_merge_efficacy_flags_rollback_and_retires_regressive_playbook(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            t0 = 1_750_000_000.0
            new_iso = datetime.datetime.fromtimestamp(t0 + 60, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            audit_path = root / "devd_audit.jsonl"
            audit_path.write_text("", encoding="utf-8")
            mem = MemoryStore(root=root)
            write_json_atomic(
                mem.playbooks_path,
                {
                    "version": 1,
                    "playbooks": [
                        {"id": "PB-R09", "title": "Bad rule", "rule": "bad", "active": True, "source": "reflexion:task_failure", "created_at": new_iso},
                    ],
                },
            )
            record_pre_merge_baseline(
                root,
                "NORN-99",
                integrated_sha="deadbeef",
                opts={
                    "now_ts": t0,
                    "devd_audit_path": audit_path,
                    "pre_merge": {
                        "ts": int(t0),
                        "devd_error_rate": 0.0,
                        "wake_count": 0,
                        "demand_idle_ratio": 0.0,
                        "first_pass_rate": 0.90,
                        "evaluated_missions": 5,
                    },
                },
            )
            # Post-merge missions yield first_pass_rate = 3/5 = 0.60 (drop 0.30 >= 0.10)
            missions = [
                {"id": f"USER-{i}", "status": "DONE", "verified": True, "attempts": 1 if i < 3 else 2, "priority": 5}
                for i in range(5)
            ]
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": missions, "done_ids": []})

            ev = evaluate_post_merge_efficacy(root, now_ts=t0 + 7205, devd_audit_path=audit_path)
            self.assertEqual(ev["regression_suspected_count"], 1)
            self.assertEqual(len(ev["evaluated"]), 1)
            self.assertEqual(ev["evaluated"][0]["verdict"], "REGRESSED")
            self.assertTrue(ev["evaluated"][0]["regression_suspected"])
            self.assertTrue(ev["evaluated"][0]["rollback_candidate"])
            self.assertEqual(len(ev["rollback_candidates"]), 1)
            self.assertEqual(ev["rollback_candidates"][0]["mission_id"], "NORN-99")
            self.assertEqual(ev["rollback_candidates"][0]["integrated_sha"], "deadbeef")
            self.assertEqual(ev["retired_playbooks"], ["PB-R09"])
            pb_doc = json.loads(mem.playbooks_path.read_text(encoding="utf-8"))
            self.assertFalse(pb_doc["playbooks"][0]["active"])
            self.assertTrue(pb_doc["playbooks"][0]["regression_suspected"])


if __name__ == "__main__":
    unittest.main()
