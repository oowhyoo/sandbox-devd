"""Regression tests for NORN-37: transitive scheduled_wait & spool/outbox 404 poll separation."""

from datetime import datetime, timezone
import json
import pathlib
import tempfile
import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    WakeTrigger,
    _deadlock_mission_ids,
    _has_actionable_pending,
    evaluate_commander_wake_gate,
    mission_from_dict,
    plan_dispatch,
)
from task.meta_audit import summarize_devd_audit
from task.meta_efficacy import (
    EFFICACY_VERIFY_DELAY_SEC,
    capture_friction_snapshot,
    evaluate_post_merge_efficacy,
    record_pre_merge_baseline,
)
from task.store import write_json_atomic


def _ts(iso_str: str) -> float:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def _iso_at(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TransitiveScheduledWaitTest(unittest.TestCase):
    def test_chained_pending_behind_run_at_does_not_trigger_deadlock_or_rfc(self):
        n34 = mission_from_dict({
            "id": "NORN-34",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "run_at": "2026-12-28T09:00:00Z",
        })
        n35 = mission_from_dict({
            "id": "NORN-35",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "depends_on": ["NORN-34"],
        })
        n36 = mission_from_dict({
            "id": "NORN-36",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "depends_on": ["NORN-35"],
        })
        nodes = [n34, n35, n36]
        now_ts = _ts("2026-12-28T04:00:00Z")
        acct = AccountBudget(name="a1", running=True, auth_state="OK", current_pct=10.0, weekly_pct=10.0)
        eff = {
            "samples": 10,
            "demand_samples": 10,
            "demand_avg_concurrency": 0.0,
            "demand_idle_ratio": 1.0,
            "efficiency_alert": True,
        }

        self.assertFalse(_has_actionable_pending(nodes, {"NORN-34"}, set()))
        self.assertEqual(_deadlock_mission_ids(nodes, (), {}, stalled_queue=True, now_ts=now_ts), ())

        plan = plan_dispatch(nodes, [acct], BudgetPolicy(), efficiency=eff, now_ts=now_ts)
        self.assertEqual(plan.dispatches, ())
        triggers = {w.trigger for w in plan.wake_events}
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, triggers)
        self.assertNotIn(WakeTrigger.PARADIGM_RFC_REFLECTION, triggers)

        cmd_triggers = evaluate_commander_wake_gate(nodes, {"now_ts": now_ts})
        self.assertNotIn("unhandled_halt_or_deadlock", cmd_triggers)

        # Once run_at arrives, NORN-34 dispatches normally.
        due_plan = plan_dispatch(nodes, [acct], BudgetPolicy(), now_ts=_ts("2026-12-28T09:00:01Z"))
        self.assertEqual([d.mission_id for d in due_plan.dispatches], ["NORN-34"])

    def test_independent_stalled_mission_still_deadlocks_while_scheduled_chain_excluded(self):
        n34 = mission_from_dict({
            "id": "NORN-34",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "run_at": "2026-12-28T09:00:00Z",
        })
        n35 = mission_from_dict({
            "id": "NORN-35",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "depends_on": ["NORN-34"],
        })
        stalled = mission_from_dict({
            "id": "REAL-STALL",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "attempts": 3,
            "max_attempts": 3,
        })
        nodes = [n34, n35, stalled]
        now_ts = _ts("2026-12-28T04:00:00Z")

        self.assertTrue(_has_actionable_pending(nodes, {"NORN-34"}, set(), now_ts=now_ts))
        self.assertEqual(_deadlock_mission_ids(nodes, (), {}, stalled_queue=True, now_ts=now_ts), ("REAL-STALL",))

    def test_cycle_with_run_at_still_reports_deadlock(self):
        a = mission_from_dict({
            "id": "CYC-A",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "run_at": "2026-12-28T09:00:00Z",
            "depends_on": ["CYC-B"],
        })
        b = mission_from_dict({
            "id": "CYC-B",
            "status": "PENDING",
            "repo": "/tmp/repo",
            "depends_on": ["CYC-A"],
        })
        acct = AccountBudget(name="a1", running=True, auth_state="OK", current_pct=10.0, weekly_pct=10.0)
        plan = plan_dispatch([a, b], [acct], BudgetPolicy(), now_ts=_ts("2026-12-28T04:00:00Z"))
        deadlock_events = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
        self.assertEqual(len(deadlock_events), 1)
        self.assertEqual(deadlock_events[0].mission_ids, ("CYC-A", "CYC-B"))


class SpoolPoll404AuditSeparationTest(unittest.TestCase):
    def test_summarize_devd_audit_separates_spool_outbox_404_polls(self):
        with tempfile.TemporaryDirectory() as td:
            audit_path = pathlib.Path(td) / "audit.jsonl"
            rows = [
                {"record_kind": "client_timing", "dur_ms": 5},
                {
                    "op": "read_file",
                    "cmd_head": "/home/ffmx_debian/.local/share/gemini-auto/spool/outbox/job1.json",
                    "http_status": 404,
                    "exit_code": 1,
                    "err": "file not found: /home/ffmx_debian/.local/share/gemini-auto/spool/outbox/job1.json",
                },
                {
                    "op": "read_file",
                    "cmd_head": "/home/ffmx_debian/.local/share/gemini-auto/spool/outbox/job1.json",
                    "http_status": 200,
                    "exit_code": 0,
                },
                {
                    "op": "read_file",
                    "cmd_head": "/home/ffmx_debian/.local/share/gemini-auto/spool/outbox/job2.json",
                    "http_status": 403,
                    "exit_code": 1,
                    "err": "permission denied",
                },
                {
                    "op": "read_file",
                    "cmd_head": "/home/ffmx_debian/project/missing.py",
                    "http_status": 404,
                    "exit_code": 1,
                    "err": "file not found: /home/ffmx_debian/project/missing.py",
                },
                {"op": "edit_file", "cmd_head": "foo.py", "http_status": 400, "exit_code": 1},
            ]
            audit_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            parsed = summarize_devd_audit(audit_path)
            self.assertEqual(parsed["excluded_client_timing"], 1)
            self.assertEqual(parsed["spool_poll_404_count"], 1)
            self.assertEqual(parsed["records_analyzed"], 4)
            self.assertEqual(parsed["nonzero_exits"], 3)
            self.assertEqual(parsed["edit_failures"], 1)

    def test_efficacy_2h_ignores_spool_outbox_404_noise_and_preserves_real_regressions(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            t0 = 1_760_000_000.0
            audit_path = root / "audit.jsonl"
            write_json_atomic(root / "missions.json", {"missions": []})
            patrol_rows = [
                {"ts": _iso_at(t0 - 120), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]},
                {"ts": _iso_at(t0 - 60), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]},
            ]
            (root / "patrol_log.jsonl").write_text("\n".join(json.dumps(r) for r in patrol_rows) + "\n", encoding="utf-8")

            ok_rec = {"op": "run-argv", "cmd_head": "git status", "http_status": 200, "exit_code": 0}
            poll_404 = {
                "op": "read_file",
                "cmd_head": "/home/ffmx_debian/.local/share/gemini-auto/spool/outbox/norn31.json",
                "http_status": 404,
                "exit_code": 1,
                "err": "file not found: /home/ffmx_debian/.local/share/gemini-auto/spool/outbox/norn31.json",
            }
            audit_path.write_text("\n".join(json.dumps(r) for r in [ok_rec, ok_rec]) + "\n", encoding="utf-8")
            record_pre_merge_baseline(root, "NORN-31", integrated_sha="aaa111", opts={"now_ts": t0, "devd_audit_path": audit_path})

            # Post-merge: 175 tight-loop spool/outbox 404 polls + 2 clean records must stay NEUTRAL (0.0 error rate)
            t2 = t0 + EFFICACY_VERIFY_DELAY_SEC
            noisy_rows = [ok_rec, ok_rec] + [poll_404] * 175
            audit_path.write_text("\n".join(json.dumps(r) for r in noisy_rows) + "\n", encoding="utf-8")
            snap = capture_friction_snapshot(root, now_ts=t2, devd_audit_path=audit_path)
            self.assertEqual(snap["devd_error_rate"], 0.0)
            self.assertEqual(snap["devd_records_analyzed"], 2)
            self.assertEqual(snap["devd_spool_poll_404_count"], 175)

            ev = evaluate_post_merge_efficacy(root, now_ts=t2, devd_audit_path=audit_path)
            self.assertEqual(ev["regressed_count"], 0)
            self.assertEqual(ev["evaluated"][0]["verdict"], "NEUTRAL")

            # Real regression alongside 175 spool/outbox 404 polls must NOT be diluted
            real_fail = {"op": "run-argv", "cmd_head": "pytest", "http_status": 200, "exit_code": 1}
            audit_path.write_text("\n".join(json.dumps(r) for r in [ok_rec, real_fail] + [poll_404] * 175) + "\n", encoding="utf-8")
            snap_reg = capture_friction_snapshot(root, now_ts=t2 + 60, devd_audit_path=audit_path)
            self.assertEqual(snap_reg["devd_error_rate"], 0.5)
            self.assertEqual(snap_reg["devd_records_analyzed"], 2)
            self.assertEqual(snap_reg["devd_spool_poll_404_count"], 175)


class SpoolFallbackSkillDocTest(unittest.TestCase):
    def test_spool_fallback_documents_polling_backoff(self):
        doc_path = pathlib.Path(__file__).resolve().parents[3] / "skill" / "facets" / "spool-fallback.md"
        text = doc_path.read_text(encoding="utf-8")
        self.assertIn("sleep 2", text)
        self.assertIn("devctl job start", text)


if __name__ == "__main__":
    unittest.main()
