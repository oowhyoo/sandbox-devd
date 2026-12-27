import json
import pathlib
import tempfile
import unittest

from task.dispatcher import DispatcherConfig, dispatch_once
from task.exception_wake import _build_prompt as build_exception_prompt
from task.exception_wake import wake_exception_handler
from task.meta_audit import CRITIC_AXES, build_critic_prompt, evaluate_critic_verdict, trigger_critic
from task.mission import DEFAULT_MISSIONS_FILE, _build_worker_prompt
from task.protocols import (
    DIAGNOSING_BUGS_PROTOCOL_BLOCK,
    DIAGNOSING_BUGS_PROTOCOL_NAME,
    TDD_PROTOCOL_BLOCK,
    TDD_PROTOCOL_NAME,
    build_critic_two_axis_rubric,
    build_worker_protocol_block,
    is_code_feature_or_bugfix_mission,
)
from task.store import TaskStore, write_json_atomic
from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


class TwoAxisCriticGatingTest(unittest.TestCase):
    def test_both_axes_required_for_pass(self):
        res = evaluate_critic_verdict({"passed": True}, {"passed": True})
        self.assertEqual(res["verdict"], "PASS")
        self.assertTrue(res["passed"])
        self.assertEqual(res["failed_axes"], [])
        self.assertEqual(res["reject_reasons"], {})
        self.assertIn("STANDARDS_AXIS=PASS", res["diagnostic"])
        self.assertIn("SPEC_AXIS=PASS", res["diagnostic"])

    def test_standards_failure_alone_rejects_with_standards_scoped_reason(self):
        res = evaluate_critic_verdict(
            {"passed": False, "reasons": ["cyclomatic complexity > 15 in task/router.py"]},
            {"passed": True},
        )
        self.assertEqual(res["verdict"], "REJECT")
        self.assertFalse(res["passed"])
        self.assertEqual(res["failed_axes"], ["standards"])
        self.assertEqual(res["reject_reasons"], {"standards": ["cyclomatic complexity > 15 in task/router.py"]})
        self.assertNotIn("spec", res["reject_reasons"])
        self.assertIn("STANDARDS_AXIS=FAIL", res["diagnostic"])
        self.assertIn("SPEC_AXIS=PASS", res["diagnostic"])

    def test_spec_failure_alone_rejects_with_spec_scoped_reason(self):
        res = evaluate_critic_verdict(
            {"passed": True},
            {"passed": False, "reasons": ["skipped retry edge case in done_criteria", "silent scope drift"]},
        )
        self.assertEqual(res["verdict"], "REJECT")
        self.assertFalse(res["passed"])
        self.assertEqual(res["failed_axes"], ["spec"])
        self.assertEqual(
            res["reject_reasons"],
            {"spec": ["skipped retry edge case in done_criteria", "silent scope drift"]},
        )
        self.assertNotIn("standards", res["reject_reasons"])
        self.assertIn("STANDARDS_AXIS=PASS", res["diagnostic"])
        self.assertIn("SPEC_AXIS=FAIL", res["diagnostic"])

    def test_both_axes_failing_reports_independent_reasons(self):
        res = evaluate_critic_verdict(
            {"passed": False, "reasons": ["duplicated helper across modules"]},
            {"passed": False, "reasons": ["missing CLI flag"]},
        )
        self.assertEqual(res["verdict"], "REJECT")
        self.assertEqual(res["failed_axes"], ["standards", "spec"])
        self.assertEqual(
            res["reject_reasons"],
            {
                "standards": ["duplicated helper across modules"],
                "spec": ["missing CLI flag"],
            },
        )

    def test_missing_axis_fails_closed_and_park_overrides(self):
        missing = evaluate_critic_verdict({"passed": True}, None)
        self.assertEqual(missing["verdict"], "REJECT")
        self.assertEqual(missing["failed_axes"], ["spec"])

        parked = evaluate_critic_verdict(
            {"passed": False, "reasons": ["lint error"]},
            {"passed": False, "reasons": ["ambiguous requirement"]},
            park_reason="contradictory done_criteria",
        )
        self.assertEqual(parked["verdict"], "PARK")
        self.assertFalse(parked["passed"])
        self.assertEqual(parked["park_reason"], "contradictory done_criteria")

    def test_critic_prompt_and_trigger_enforce_two_axis_worktree_verification(self):
        mission = {
            "id": "VNEXT-12",
            "status": "VERIFY_PENDING",
            "attempts": 1,
            "repo": "/repo/main",
            "worktree_path": "/worktrees/vnext-12",
            "worktree_branch": "mission/vnext-12",
            "last_task_id": "t_vnext12",
            "objective": "Upgrade L2 Critic to two-axis verification",
            "done_criteria": "Unit tests and harness gates PASS",
        }
        prompt = build_critic_prompt(mission, pathlib.Path("/tmp/state"), reason="verify_pending")
        self.assertIn("/worktrees/vnext-12", prompt)
        self.assertIn("branch=mission/vnext-12", prompt)
        self.assertIn("Objective: Upgrade L2 Critic to two-axis verification", prompt)
        self.assertIn("Done Criteria: Unit tests and harness gates PASS", prompt)
        self.assertIn("STANDARDS_AXIS", prompt)
        self.assertIn("SPEC_AXIS", prompt)
        self.assertIn("requires BOTH STANDARDS_AXIS=PASS and SPEC_AXIS=PASS", prompt)
        self.assertIn("structured axis-specific failure reasons", prompt)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            res = trigger_critic(store, mission, client_factory=cf)
            self.assertTrue(res["triggered"])
            self.assertEqual(res["axes"], list(CRITIC_AXES))
            self.assertIn("STANDARDS_AXIS", stubs["pro"].created[0][1])
            self.assertIn("SPEC_AXIS", stubs["pro"].created[0][1])

    def test_spec_axis_rubric_forbids_pass_on_skipped_or_deferred_criteria(self):
        rubric = build_critic_two_axis_rubric("NORN-35")
        lower = rubric.lower()
        self.assertIn("SPEC_AXIS", rubric)
        self.assertIn("forbidden from pass", lower)
        self.assertIn("done_criteria", rubric)
        self.assertIn("deferred to human review", lower)
        self.assertIn("~/tools/", rubric)
        self.assertIn("whitelisted installers", lower)
        self.assertIn("REJECT", rubric)
        self.assertIn("PARKED_NEEDS_DECISION", rubric)


class OnDemandProtocolInjectionTest(unittest.TestCase):
    def test_non_code_doc_audit_and_first_attempt_missions_stay_free_of_bloat(self):
        clean_missions = [
            {"id": "DOC-1", "task_type": "doc", "title": "Update README", "attempts": 1},
            {"id": "AUDIT-1", "task_type": "audit", "title": "Audit patrol telemetry", "attempts": 1},
            {"id": "RO-1", "read_only": True, "title": "Fix bug analysis", "task_type": "bugfix", "attempts": 1},
            {"id": "M-10", "title": "Follow-up notes", "objective": "Summarize milestone", "attempts": 0},
            {"id": "RFC-2", "tags": ["rfc", "docs"], "title": "Draft RFC", "attempts": 1},
        ]
        for mission in clean_missions:
            with self.subTest(mission_id=mission["id"]):
                self.assertFalse(is_code_feature_or_bugfix_mission(mission))
                block = build_worker_protocol_block(mission)
                self.assertEqual(block["protocols"], [])
                self.assertEqual(block["text"], "")
                prompt = _build_worker_prompt(mission, pathlib.Path("/tmp/state"))
                self.assertNotIn("[Protocol: tdd]", prompt)
                self.assertNotIn("[Protocol: diagnosing-bugs]", prompt)

    def test_protocol_blocks_stay_within_120_char_budget(self):
        self.assertLessEqual(len(TDD_PROTOCOL_BLOCK), 120)
        self.assertLessEqual(len(DIAGNOSING_BUGS_PROTOCOL_BLOCK), 120)

    def test_feature_missions_inject_tdd_unless_objective_already_mentions_tdd_or_red_green(self):
        feature_missions = [
            {"id": "FEAT-1", "task_type": "feature", "title": "Add token bucket", "attempts": 1},
            {"id": "M-21", "title": "Implement parser module", "attempts": 0},
        ]
        for mission in feature_missions:
            with self.subTest(mission_id=mission["id"]):
                block = build_worker_protocol_block(mission)
                self.assertEqual(block["protocols"], [TDD_PROTOCOL_NAME])
                prompt = _build_worker_prompt(mission, pathlib.Path("/tmp/state"))
                self.assertIn("[Protocol: tdd]", prompt)
                self.assertNotIn("[Protocol: diagnosing-bugs]", prompt)

        for obj in ("Implement parser using TDD vertical slices.", "Add token bucket with red-green tests."):
            with self.subTest(objective=obj):
                mission = {"id": "FEAT-TDD", "task_type": "feature", "title": "Add feature", "objective": obj}
                block = build_worker_protocol_block(mission)
                self.assertEqual(block["protocols"], [])
                self.assertNotIn("[Protocol: tdd]", _build_worker_prompt(mission, pathlib.Path("/tmp/state")))

    def test_diagnosing_bugs_triggers_on_bugfix_repair_or_l2_reject_not_blind_attempt(self):
        blind_doc_retry = {"id": "DOC-2", "task_type": "doc", "title": "Update docs", "attempts": 2}
        self.assertEqual(build_worker_protocol_block(blind_doc_retry)["protocols"], [])

        blind_feat_retry = {"id": "FEAT-2", "task_type": "feature", "title": "Add exporter", "attempts": 3}
        self.assertEqual(build_worker_protocol_block(blind_feat_retry)["protocols"], [TDD_PROTOCOL_NAME])

        bug_missions = [
            {"id": "BUG-2", "task_type": "bugfix", "title": "Fix lock leak", "attempts": 1},
            {"id": "M-20", "tags": ["fix"], "title": "Handle edge case", "attempts": 1},
        ]
        for mission in bug_missions:
            with self.subTest(mission_id=mission["id"]):
                block = build_worker_protocol_block(mission)
                self.assertEqual(block["protocols"], [TDD_PROTOCOL_NAME, DIAGNOSING_BUGS_PROTOCOL_NAME])

        diagnose_only = {"id": "DIAG-1", "task_type": "diagnose", "title": "Diagnose latency spike", "attempts": 1}
        self.assertEqual(build_worker_protocol_block(diagnose_only)["protocols"], [DIAGNOSING_BUGS_PROTOCOL_NAME])

        repair_doc = {
            "id": "DOC-REPAIR",
            "task_type": "doc",
            "title": "Update docs",
            "attempts": 2,
            "repair_context": {"round": 1, "max_rounds": 2, "instructions": "Rebase conflict."},
        }
        self.assertEqual(build_worker_protocol_block(repair_doc)["protocols"], [DIAGNOSING_BUGS_PROTOCOL_NAME])

        l2_reject_doc = {
            "id": "DOC-REJECT",
            "task_type": "doc",
            "title": "Update docs",
            "attempts": 2,
            "last_verdict": "REJECT",
        }
        self.assertEqual(build_worker_protocol_block(l2_reject_doc)["protocols"], [DIAGNOSING_BUGS_PROTOCOL_NAME])

        l2_reject_notes = {
            "id": "AUDIT-REJECT",
            "task_type": "audit",
            "title": "Audit ledger",
            "attempts": 2,
            "notes": "L2 REJECT: SPEC_AXIS=FAIL missing edge case",
        }
        self.assertEqual(build_worker_protocol_block(l2_reject_notes)["protocols"], [DIAGNOSING_BUGS_PROTOCOL_NAME])

    def test_dispatcher_selectively_injects_protocols_across_first_attempt_and_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro", "pro01"))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
            cf = _FakeClient(stubs)

            missions = [
                {
                    "id": "DOC-1",
                    "priority": 10,
                    "status": "PENDING",
                    "model": "helium",
                    "task_type": "doc",
                    "repo": str(root / "repo-doc"),
                    "title": "Update handbook",
                    "attempts": 1,
                },
                {
                    "id": "FEAT-1",
                    "priority": 11,
                    "status": "PENDING",
                    "model": "helium",
                    "task_type": "feature",
                    "repo": str(root / "repo-feat"),
                    "title": "Add streaming parser",
                    "attempts": 0,
                },
                {
                    "id": "AUDIT-REJECT",
                    "priority": 12,
                    "status": "PENDING",
                    "model": "helium",
                    "task_type": "audit",
                    "repo": str(root / "repo-audit"),
                    "title": "Verify audit ledger",
                    "attempts": 1,
                    "last_verdict": "REJECT",
                },
            ]
            write_json_atomic(root / DEFAULT_MISSIONS_FILE, {"config": {"enabled": True}, "missions": missions})
            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=3, max_concurrency=3), client_factory=cf)
            by_mid = {d["mission_id"]: d for d in res["dispatched"]}
            self.assertEqual(by_mid["DOC-1"]["injected_protocols"], [])
            self.assertEqual(by_mid["FEAT-1"]["injected_protocols"], [TDD_PROTOCOL_NAME])
            self.assertEqual(by_mid["AUDIT-REJECT"]["injected_protocols"], [DIAGNOSING_BUGS_PROTOCOL_NAME])

            all_prompts = [row[1] for stub in stubs.values() for row in stub.created]
            doc_prompt = next(p for p in all_prompts if "Execute Mission DOC-1:" in p)
            feat_prompt = next(p for p in all_prompts if "Execute Mission FEAT-1:" in p)
            reject_prompt = next(p for p in all_prompts if "Execute Mission AUDIT-REJECT:" in p)

            self.assertNotIn("[Protocol: tdd]", doc_prompt)
            self.assertNotIn("[Protocol: diagnosing-bugs]", doc_prompt)

            self.assertIn("[Protocol: tdd]", feat_prompt)
            self.assertNotIn("[Protocol: diagnosing-bugs]", feat_prompt)

            self.assertNotIn("[Protocol: tdd]", reject_prompt)
            self.assertIn("[Protocol: diagnosing-bugs]", reject_prompt)

    def test_exception_wake_injects_diagnosing_bugs_on_p0_only(self):
        p0_prompt = build_exception_prompt(["bridge_ws_disconnected"], {"account": "pro"})
        self.assertIn("[Protocol: diagnosing-bugs]", p0_prompt)
        self.assertNotIn("[Protocol: tdd]", p0_prompt)

        rfc_prompt = build_exception_prompt(["paradigm_rfc_reflection"], {})
        self.assertNotIn("[Protocol: diagnosing-bugs]", rfc_prompt)
        self.assertNotIn("[Protocol: tdd]", rfc_prompt)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            wake = wake_exception_handler(store, ["repo_harness_tampered"], opts={"now_ts": 5000}, client_factory=cf)
            self.assertTrue(wake["ok"])
            self.assertEqual(wake["action"], "spawned")
            sent_prompt = stubs["pro"].created[0][1]
            self.assertIn("[Protocol: diagnosing-bugs]", sent_prompt)
            self.assertNotIn("[Protocol: tdd]", sent_prompt)


if __name__ == "__main__":
    unittest.main()
