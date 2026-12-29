import json
import pathlib
import tempfile
import unittest

from task.meta_audit import META_STATE_FILE, run_trajectory_audit
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE
from task.silent_friction import (
    detect_silent_scope_drops,
    format_silent_friction_summary,
    sample_recent_done_tasks,
)
from task.store import TaskStore
from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


def _write_archive(root: pathlib.Path, archived: list, active: list = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / DEFAULT_MISSIONS_FILE).write_text(
        json.dumps({"version": 1, "missions": active or [], "done_ids": []}),
        encoding="utf-8",
    )
    if archived:
        lines = [json.dumps(item, ensure_ascii=False) for item in archived]
        (root / DEFAULT_MISSIONS_ARCHIVE_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")


class SilentScopeDropDetectorTest(unittest.TestCase):
    def test_detects_chinese_and_english_scope_drop_phrases_in_archived_done_notes(self):
        archived = [
            {
                "id": "APP-10",
                "status": "DONE",
                "completed_at": "2026-12-27T01:00:00Z",
                "notes": "代码已提交，宿主机未安装 cargo，集成测试未能运行，需人工确认。",
            },
            {
                "id": "APP-11",
                "status": "DONE",
                "completed_at": "2026-12-27T02:00:00Z",
                "notes": "被钩子拦截，遗留 lint 规则未处理。",
            },
            {
                "id": "APP-12",
                "status": "DONE",
                "completed_at": "2026-12-27T03:00:00Z",
                "notes": "Core patch done; e2e suite skipped because playwright is not installed; deferred to human for manual review.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 3)
            self.assertEqual(res["mission_ids"], ["APP-12", "APP-11", "APP-10"])
            by_id = {s["mission_id"]: s for s in res["samples"]}
            self.assertIn("human_deferral_zh", by_id["APP-10"]["matched_patterns"])
            self.assertIn("missing_tool_zh", by_id["APP-10"]["matched_patterns"])
            self.assertIn("hook_blocked_zh", by_id["APP-11"]["matched_patterns"])
            self.assertIn("unresolved_leftover_zh", by_id["APP-11"]["matched_patterns"])
            self.assertIn("skipped_en", by_id["APP-12"]["matched_patterns"])
            self.assertIn("not_installed_en", by_id["APP-12"]["matched_patterns"])
            self.assertIn("deferred_to_human_en", by_id["APP-12"]["matched_patterns"])
            self.assertIn("manual_review_en", by_id["APP-12"]["matched_patterns"])

    def test_negative_cases_do_not_false_positive(self):
        archived = [
            {
                "id": "CLEAN-1",
                "status": "DONE",
                "completed_at": "2026-12-27T01:00:00Z",
                "notes": "All 42 unit tests passed (0 skipped); ./ops/verify-harness.sh PASS.",
            },
            {
                "id": "CLEAN-2",
                "status": "DONE",
                "completed_at": "2026-12-27T02:00:00Z",
                "notes": "功能已完成并验证通过，无需人工介入，无遗留问题。",
            },
            {
                "id": "CLEAN-3",
                "status": "DONE",
                "completed_at": "2026-12-27T03:00:00Z",
                "notes": "Regression tests added; no skipped cases and no manual review needed.",
            },
            {
                "id": "PARKED-1",
                "status": "PARKED_NEEDS_DECISION",
                "completed_at": "2026-12-27T04:00:00Z",
                "notes": "需人工确认部署凭证，deferred to human.",
            },
            {
                "id": "META-99",
                "status": "DONE",
                "completed_at": "2026-12-27T05:00:00Z",
                "notes": "Audit found 未安装 tool in another mission.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["mission_ids"], [])
            self.assertEqual(res["samples"], [])

    def test_sample_recent_done_tasks_and_summary_raise_alert_on_scope_drop(self):
        archived = [
            {
                "id": "USR-42",
                "status": "DONE",
                "completed_at": "2026-12-27T03:00:00Z",
                "notes": "Implemented endpoint; rustc not installed so cargo test skipped.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            report = sample_recent_done_tasks(root, opts={"audit_records": []})
            self.assertEqual(report["silent_scope_drop_count"], 1)
            self.assertEqual(report["silent_scope_drop_mission_ids"], ["USR-42"])
            self.assertEqual(len(report["silent_scope_drop_samples"]), 1)
            self.assertTrue(report["silent_friction_alert"])
            self.assertTrue(all(len(f) <= 120 for f in report["proposed_fixes"]))

            summary = format_silent_friction_summary(report)
            self.assertIn("silent_scope_drop=1 (USR-42)", summary)
            self.assertIn("alert=True", summary)

    def test_l3_meta_audit_triggers_on_silent_scope_drop_and_dedups_next_tick(self):
        archived = [
            {
                "id": "USR-77",
                "status": "DONE",
                "attempts": 1,
                "completed_at": "2026-12-27T04:00:00Z",
                "notes": "部分完成，宿主机未安装 clang，测试未能运行，需人工处理。",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            _write_archive(root, archived)
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            audit_path = root / "devd_audit.jsonl"

            res = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res["triggered"])
            self.assertEqual(res["trigger"], "silent_friction_detected")
            self.assertEqual(res["silent_friction"]["silent_scope_drop_count"], 1)
            self.assertEqual(res["silent_friction"]["silent_scope_drop_mission_ids"], ["USR-77"])
            prompt = stubs["pro"].created[0][1]
            self.assertIn("silent_scope_drop=1 (USR-77)", prompt)

            saved_state = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(saved_state["last_silent_friction"]["silent_scope_drop_count"], 1)
            self.assertEqual(saved_state["last_silent_friction"]["silent_scope_drop_mission_ids"], ["USR-77"])
            self.assertIn("USR-77", saved_state["sampled_scope_drop_mission_ids"])

            # Next tick must NOT re-trigger on the already-audited silent_scope_drop mission
            res2 = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["reason"], "batch_threshold_not_met")

    def test_clean_spec_axis_pass_without_colon_suppresses_skipped_en(self):
        archived = [
            {
                "id": "DOC-CLEANUP-COORD-01",
                "status": "DONE",
                "completed_at": "2026-12-27T12:00:00Z",
                "notes": (
                    "L2 Critic PASS: STANDARDS_AXIS PASS, SPEC_AXIS PASS. "
                    "Verified all 11 Wave A targets (7 DONE, 4 SKIPPED dirty)."
                ),
            },
            {
                "id": "DOC-FAIL-NO-COLON",
                "status": "DONE",
                "completed_at": "2026-12-27T12:05:00Z",
                "notes": (
                    "SPEC_AXIS PASS, STANDARDS_AXIS FAIL. "
                    "Verified targets (7 DONE, 4 SKIPPED dirty)."
                ),
            },
            {
                "id": "DOC-FAIL-CROSS-FIELD",
                "status": "DONE",
                "completed_at": "2026-12-27T12:10:00Z",
                "notes": "L2 Critic PASS: SPEC_AXIS PASS. 4 SKIPPED dirty.",
                "verification_notes": "SPEC_AXIS: FAIL — unapproved skip.",
            },
            {
                "id": "DOC-UNAPPROVED-SKIP",
                "status": "DONE",
                "completed_at": "2026-12-27T12:15:00Z",
                "notes": "Patched docs; 4 SKIPPED dirty without critic pass.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(
                res["mission_ids"],
                ["DOC-UNAPPROVED-SKIP", "DOC-FAIL-CROSS-FIELD", "DOC-FAIL-NO-COLON"],
            )
            for sample in res["samples"]:
                self.assertIn("skipped_en", sample["matched_patterns"])

    def test_clean_spec_axis_pass_and_fail_accept_equals_and_colon_separators(self):
        archived = [
            {
                "id": "EQ-PASS",
                "status": "DONE",
                "completed_at": "2026-12-27T13:00:00Z",
                "notes": "L2 Critic PASS: STANDARDS_AXIS=PASS, SPEC_AXIS=PASS. 2 tests skipped intentionally.",
            },
            {
                "id": "COLON-PASS",
                "status": "DONE",
                "completed_at": "2026-12-27T13:05:00Z",
                "notes": "L2 Critic PASS: STANDARDS_AXIS: PASS, SPEC_AXIS: PASS. 2 tests skipped intentionally.",
            },
            {
                "id": "EQ-STD-FAIL",
                "status": "DONE",
                "completed_at": "2026-12-27T13:10:00Z",
                "notes": "STANDARDS_AXIS=FAIL, SPEC_AXIS=PASS. 2 tests skipped.",
            },
            {
                "id": "EQ-SPEC-FAIL",
                "status": "DONE",
                "completed_at": "2026-12-27T13:15:00Z",
                "notes": "STANDARDS_AXIS=PASS, SPEC_AXIS=FAIL. 2 tests skipped.",
            },
            {
                "id": "EQ-CROSS-FIELD-FAIL",
                "status": "DONE",
                "completed_at": "2026-12-27T13:20:00Z",
                "notes": "L2 Critic PASS: SPEC_AXIS=PASS. 2 tests skipped.",
                "verification_notes": "SPEC_AXIS=FAIL — unapproved skip.",
            },
            {
                "id": "COLON-FAIL",
                "status": "DONE",
                "completed_at": "2026-12-27T13:25:00Z",
                "notes": "STANDARDS_AXIS: FAIL, SPEC_AXIS: PASS. 2 tests skipped.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(
                res["mission_ids"],
                ["COLON-FAIL", "EQ-CROSS-FIELD-FAIL", "EQ-SPEC-FAIL", "EQ-STD-FAIL"],
            )
            for sample in res["samples"]:
                self.assertIn("skipped_en", sample["matched_patterns"])


if __name__ == "__main__":
    unittest.main()
