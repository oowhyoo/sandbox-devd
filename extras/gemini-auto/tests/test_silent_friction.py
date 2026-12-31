import json
import pathlib
import tempfile
import unittest

from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE
from task.silent_friction import (
    detect_silent_scope_drops,
    sample_recent_done_tasks,
)


def _write_archive(root: pathlib.Path, archived: list, active: list = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / DEFAULT_MISSIONS_FILE).write_text(
        json.dumps({"version": 1, "missions": active or [], "done_ids": []}),
        encoding="utf-8",
    )
    if archived:
        lines = [json.dumps(item, ensure_ascii=False) for item in archived]
        (root / DEFAULT_MISSIONS_ARCHIVE_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")


class SilentFrictionReadOnlyScopeDropTest(unittest.TestCase):
    def test_read_only_audit_with_absent_optional_tool_does_not_flag(self):
        archived = [
            {
                "id": "QH-SVRCFG-LANHUB-HYGIENE-1230",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T10:00:00Z",
                "notes": (
                    "Read-only hygiene/test audit completed. "
                    "bash -n passed for all 7 shell scripts (shellcheck not installed). "
                    "Key findings: broken docs/lan-hub.md ref in docs/baseline.md:72."
                ),
            },
            {
                "id": "AUDIT-ZH-1",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T10:05:00Z",
                "notes": "只读审计完成，已输出全部问题行号（宿主机未安装 shellcheck）。",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["mission_ids"], [])
            report = sample_recent_done_tasks(root, opts={"audit_records": []})
            self.assertEqual(report["silent_scope_drop_count"], 0)
            self.assertFalse(report["silent_friction_alert"])

    def test_read_only_audit_with_deferral_or_block_still_flags(self):
        archived = [
            {
                "id": "AUDIT-DEFER-EN",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T11:00:00Z",
                "notes": "Audit complete; shellcheck not installed, deferred to human.",
            },
            {
                "id": "AUDIT-BLOCK-ZH",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T11:05:00Z",
                "notes": "宿主机未安装 shellcheck，检查被钩子拦截。",
            },
            {
                "id": "AUDIT-SKIP-EN",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T11:10:00Z",
                "notes": "Audit done; shellcheck not installed so lint suite skipped.",
            },
            {
                "id": "AUDIT-CROSS-FIELD",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T11:15:00Z",
                "notes": "bash -n passed (shellcheck not installed).",
                "verification_notes": "Needs manual review before closing.",
            },
            {
                "id": "AUDIT-AXIS-FAIL",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-30T11:20:00Z",
                "notes": "shellcheck not installed.",
                "verification_notes": "SPEC_AXIS: FAIL",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(
                res["mission_ids"],
                [
                    "AUDIT-AXIS-FAIL",
                    "AUDIT-CROSS-FIELD",
                    "AUDIT-SKIP-EN",
                    "AUDIT-BLOCK-ZH",
                    "AUDIT-DEFER-EN",
                ],
            )
            by_id = {s["mission_id"]: s["matched_patterns"] for s in res["samples"]}
            self.assertIn("not_installed_en", by_id["AUDIT-DEFER-EN"])
            self.assertIn("deferred_to_human_en", by_id["AUDIT-DEFER-EN"])
            self.assertIn("missing_tool_zh", by_id["AUDIT-BLOCK-ZH"])
            self.assertIn("hook_blocked_zh", by_id["AUDIT-BLOCK-ZH"])
            self.assertIn("not_installed_en", by_id["AUDIT-SKIP-EN"])
            self.assertIn("skipped_en", by_id["AUDIT-SKIP-EN"])
            self.assertIn("not_installed_en", by_id["AUDIT-CROSS-FIELD"])
            self.assertIn("manual_review_en", by_id["AUDIT-CROSS-FIELD"])
            self.assertIn("not_installed_en", by_id["AUDIT-AXIS-FAIL"])

    def test_non_read_only_missions_still_flag_missing_tool_and_not_installed(self):
        archived = [
            {
                "id": "IMPL-EN",
                "status": "DONE",
                "read_only": False,
                "completed_at": "2026-12-30T12:00:00Z",
                "notes": "Updated script (shellcheck not installed).",
            },
            {
                "id": "IMPL-OMITTED",
                "status": "DONE",
                "completed_at": "2026-12-30T12:05:00Z",
                "notes": "脚本修改完成（未安装 shellcheck）。",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["mission_ids"], ["IMPL-OMITTED", "IMPL-EN"])
            by_id = {s["mission_id"]: s["matched_patterns"] for s in res["samples"]}
            self.assertEqual(by_id["IMPL-EN"], ["not_installed_en"])
            self.assertEqual(by_id["IMPL-OMITTED"], ["missing_tool_zh"])

    def test_read_only_audit_with_policy_block_skip_does_not_flag(self):
        archived = [
            {
                "id": "QH-EC-CLI-CORE-AUDIT-1231E",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T10:00:00Z",
                "notes": "Read-only audit completed. uv run pytest was skipped due to policy block.",
            },
            {
                "id": "AUDIT-POLICY-DENY-EN",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T10:05:00Z",
                "notes": "Read-only audit completed; pytest skipped due to POLICY_DECISION_DENY.",
            },
            {
                "id": "AUDIT-POLICY-BLOCKED-EN",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T10:10:00Z",
                "notes": "Audit done. Test suite was skipped (policy-blocked in sandbox).",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["mission_ids"], [])
            report = sample_recent_done_tasks(root, opts={"audit_records": []})
            self.assertEqual(report["silent_scope_drop_count"], 0)
            self.assertFalse(report["silent_friction_alert"])

    def test_read_only_policy_block_skip_with_axis_fail_or_other_drop_still_flags(self):
        archived = [
            {
                "id": "AUDIT-POLICY-AXIS-FAIL",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T11:00:00Z",
                "notes": "uv run pytest was skipped due to policy block.",
                "verification_notes": "SPEC_AXIS: FAIL",
            },
            {
                "id": "AUDIT-POLICY-DEFER",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T11:05:00Z",
                "notes": "uv run pytest was skipped due to policy block; deferred to human.",
            },
            {
                "id": "AUDIT-POLICY-CROSS-FIELD-FAIL",
                "status": "DONE",
                "read_only": True,
                "completed_at": "2026-12-31T11:10:00Z",
                "notes": "uv run pytest was skipped due to policy block.",
                "verification_notes": "Needs manual review before closing.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(
                res["mission_ids"],
                [
                    "AUDIT-POLICY-CROSS-FIELD-FAIL",
                    "AUDIT-POLICY-DEFER",
                    "AUDIT-POLICY-AXIS-FAIL",
                ],
            )
            by_id = {s["mission_id"]: s["matched_patterns"] for s in res["samples"]}
            self.assertIn("skipped_en", by_id["AUDIT-POLICY-AXIS-FAIL"])
            self.assertEqual(by_id["AUDIT-POLICY-DEFER"], ["deferred_to_human_en"])
            self.assertEqual(by_id["AUDIT-POLICY-CROSS-FIELD-FAIL"], ["manual_review_en"])

    def test_non_read_only_missions_still_flag_policy_block_skip(self):
        archived = [
            {
                "id": "IMPL-POLICY-FALSE",
                "status": "DONE",
                "read_only": False,
                "completed_at": "2026-12-31T12:00:00Z",
                "notes": "uv run pytest was skipped due to policy block.",
            },
            {
                "id": "IMPL-POLICY-OMITTED",
                "status": "DONE",
                "completed_at": "2026-12-31T12:05:00Z",
                "notes": "pytest skipped due to POLICY_DECISION_DENY.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_archive(root, archived)
            res = detect_silent_scope_drops(root)
            self.assertEqual(res["mission_ids"], ["IMPL-POLICY-OMITTED", "IMPL-POLICY-FALSE"])
            by_id = {s["mission_id"]: s["matched_patterns"] for s in res["samples"]}
            self.assertEqual(by_id["IMPL-POLICY-FALSE"], ["skipped_en"])
            self.assertEqual(by_id["IMPL-POLICY-OMITTED"], ["skipped_en"])


if __name__ == "__main__":
    unittest.main()
