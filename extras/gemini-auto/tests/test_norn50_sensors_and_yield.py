import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from types import SimpleNamespace

from app import diag_store
from task.anomalies import _find_halt_anomaly, compute_routine_pool_yield
from task.meta_efficacy import (
    EFFICACY_VERIFY_DELAY_SEC,
    MAX_SELF_INFRA_ENQUEUED_PER_2H,
    capture_friction_snapshot,
    enqueue_or_enrich_infra_finding,
    evaluate_post_merge_efficacy,
    record_pre_merge_baseline,
)
from task.patrol import cmd_patrol
from task.portfolio_patrol import maybe_wake_quota_harvester, run_portfolio_patrol
from task.silent_friction import collect_known_norn_sids, summarize_devd_audit
from task.store import TaskStore, write_json_atomic


def _write_archive(root: pathlib.Path, rows: list) -> None:
    (root / "missions_archive.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


class RoutinePoolYieldGuardTest(unittest.TestCase):
    def test_yield_computation_respects_priority_window_min_samples_and_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Below min_samples (4 routine outcomes, plus P5 user outcomes that must be ignored)
            rows = [
                {"id": "USER-1", "priority": 5, "status": "AUTO_DROPPED"},
                {"id": "USER-2", "priority": 10, "status": "AUTO_DROPPED"},
                {"id": "PATROL-1", "priority": 60, "status": "DONE"},
                {"id": "PATROL-2", "priority": 60, "status": "AUTO_DROPPED"},
                {"id": "PATROL-3", "priority": 60, "status": "AUTO_DROPPED"},
                {"id": "PATROL-4", "priority": 15, "status": "AUTO_DROPPED"},
            ]
            _write_archive(root, rows)
            low_sample = compute_routine_pool_yield(root)
            self.assertEqual(low_sample["window"], 10)
            self.assertEqual(low_sample["sample_count"], 4)
            self.assertEqual(low_sample["merged"], 1)
            self.assertEqual(low_sample["auto_dropped"], 3)
            self.assertAlmostEqual(low_sample["yield_ratio"], 0.25)
            self.assertFalse(low_sample["alert"])

            # 5th routine outcome drops -> sample_count=5, yield=0.20 < 0.60 -> alert=True
            rows.append({"id": "PATROL-5", "priority": 20, "status": "AUTO_DROPPED"})
            _write_archive(root, rows)
            degraded = compute_routine_pool_yield(root)
            self.assertEqual(degraded["sample_count"], 5)
            self.assertEqual(degraded["merged"], 1)
            self.assertEqual(degraded["auto_dropped"], 4)
            self.assertAlmostEqual(degraded["yield_ratio"], 0.2)
            self.assertTrue(degraded["alert"])

            # Rolling window=10 recovery: append 6 DONE outcomes -> last 10 have 6 DONE, 4 AUTO_DROPPED (0.60 >= 0.60)
            for idx in range(6, 12):
                rows.append({"id": f"PATROL-{idx}", "priority": 60, "status": "DONE"})
            _write_archive(root, rows)
            recovered = compute_routine_pool_yield(root)
            self.assertEqual(recovered["sample_count"], 10)
            self.assertEqual(recovered["merged"], 6)
            self.assertEqual(recovered["auto_dropped"], 4)
            self.assertAlmostEqual(recovered["yield_ratio"], 0.6)
            self.assertFalse(recovered["alert"])

    def test_portfolio_patrol_and_harvester_pause_when_routine_yield_degraded(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {"missions": []})
            rows = [
                {"id": f"PATROL-{i}", "priority": 60, "status": "DONE" if i < 2 else "AUTO_DROPPED"}
                for i in range(6)
            ]
            _write_archive(root, rows)
            now_ts = 1_800_000_000.0
            snaps = [
                {
                    "name": "pro",
                    "running": True,
                    "auth_state": "OK",
                    "free_slots": 2,
                    "usage": {
                        "current_pct": 10.0,
                        "weekly_pct": 20.0,
                        "current_reset_ts": now_ts + 1800,
                    },
                }
            ]
            enqueued_calls = []
            res = run_portfolio_patrol(
                store,
                snaps,
                opts={"now_ts": now_ts, "projects_root": str(root)},
                enqueue_fn=lambda o: enqueued_calls.append(o) or {"id": o["id"]},
            )
            self.assertFalse(res["triggered"])
            self.assertEqual(res["status"], "ROUTINE_YIELD_PAUSED")
            self.assertTrue(res["routine_pool_yield"]["alert"])
            self.assertEqual(enqueued_calls, [])

            harv = maybe_wake_quota_harvester(
                store,
                snaps,
                opts={"now_ts": now_ts, "has_runnable": False, "dry_run": True},
            )
            self.assertIsNotNone(harv)
            self.assertFalse(harv["triggered"])
            self.assertTrue(harv["skipped"])
            self.assertEqual(harv["reason"], "routine_yield_degraded")

    def test_cmd_patrol_surfaces_routine_pool_yield_and_emits_anomaly(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {"missions": []})
            rows = [
                {"id": f"PATROL-{i}", "priority": 60, "status": "DONE" if i == 0 else "AUTO_DROPPED"}
                for i in range(5)
            ]
            _write_archive(root, rows)

            class _DummyClient:
                def __init__(self, _sock):
                    pass

            with mock.patch("task.patrol.list_account_snapshots", return_value=[]):
                entry = cmd_patrol(store, opts={"supervise": False}, client_factory=_DummyClient)

            self.assertIn("routine_pool_yield", entry)
            self.assertTrue(entry["routine_pool_yield"]["alert"])
            self.assertAlmostEqual(entry["routine_pool_yield"]["yield_ratio"], 0.2)
            kinds = [a.get("kind") for a in entry["health_anomalies"]]
            self.assertIn("routine_yield_degraded", kinds)

            persisted = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["routine_pool_yield"], entry["routine_pool_yield"])


class DevdAuditSensorIsolationTest(unittest.TestCase):
    def test_summarize_devd_audit_isolates_norn_sids_from_external_user_tabs(self):
        with tempfile.TemporaryDirectory() as td:
            audit_path = pathlib.Path(td) / "audit.jsonl"
            rows = [
                {"sid": "c_norn1111", "op": "run-argv", "cmd_head": "git status", "exit_code": 0},
                {"sid": "norn1111", "op": "run-argv", "cmd_head": "pytest", "exit_code": 0},
                {"sid": "c_norn2222", "op": "edit_file", "cmd_head": "a.py", "exit_code": 1},
                {"sid": "c_user_tab_999", "op": "read_file", "cmd_head": "missing.py", "http_status": 404, "exit_code": 1},
                {"sid": "c_user_tab_999", "op": "run-argv", "cmd_head": "ls /nope", "exit_code": 2},
                {"op": "run-argv", "cmd_head": "interactive-no-sid", "exit_code": 1},
            ]
            audit_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            parsed = summarize_devd_audit(audit_path, norn_sids={"norn1111", "c_norn2222"})
            self.assertEqual(parsed["records_analyzed"], 3)
            self.assertEqual(parsed["nonzero_exits"], 1)
            self.assertEqual(parsed["edit_failures"], 1)
            self.assertAlmostEqual(parsed["devd_error_rate"], round(1 / 3, 4))
            self.assertEqual(parsed["external_nonzero_exits"], 3)
            self.assertEqual(parsed["external_records"], 3)

    def test_capture_friction_snapshot_and_efficacy_ignore_passive_user_tab_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            t0 = 1_800_000_000.0
            write_json_atomic(root / "missions.json", {"missions": []})
            write_json_atomic(
                root / "tasks.json",
                {
                    "tasks": {
                        "t1": {"task_id": "t1", "status": "ACTIVE", "sid": "c_norn_worker_aa11"},
                    }
                },
            )
            self.assertEqual(collect_known_norn_sids(root), {"norn_worker_aa11"})
            audit_path = root / "audit.jsonl"
            norn_ok = {"sid": "norn_worker_aa11", "op": "run-argv", "cmd_head": "git status", "exit_code": 0}
            user_err = {"sid": "user_interactive_bb22", "op": "read_file", "cmd_head": "nope.txt", "http_status": 404, "exit_code": 1}
            audit_path.write_text("\n".join(json.dumps(r) for r in [norn_ok, norn_ok]) + "\n", encoding="utf-8")
            record_pre_merge_baseline(root, "NORN-50", integrated_sha="abc123", opts={"now_ts": t0, "devd_audit_path": audit_path})

            t2 = t0 + EFFICACY_VERIFY_DELAY_SEC
            audit_path.write_text(
                "\n".join(json.dumps(r) for r in [norn_ok, norn_ok] + [user_err] * 20) + "\n",
                encoding="utf-8",
            )
            snap = capture_friction_snapshot(root, now_ts=t2, devd_audit_path=audit_path)
            self.assertEqual(snap["devd_error_rate"], 0.0)
            self.assertEqual(snap["devd_records_analyzed"], 2)
            self.assertEqual(snap["devd_external_nonzero_exits"], 20)

            ev = evaluate_post_merge_efficacy(root, now_ts=t2, devd_audit_path=audit_path)
            self.assertEqual(ev["regressed_count"], 0)
            self.assertEqual(ev["evaluated"][0]["verdict"], "NEUTRAL")


class ProtectedWarnErrorDiagnosticsTest(unittest.TestCase):
    def test_info_burst_rotation_never_evicts_warn_or_error_diagnostics(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now = 1_800_000_000.0
            diag_store.append_diag(
                state_dir,
                "reload_budget_exhausted",
                severity="warn",
                fields={"url": "https://gemini.google.com/app/chat1234", "reason": "max_reloads_per_hour"},
                now=now - 180,
            )
            diag_store.append_diag(
                state_dir,
                "bridge_ws_disconnected",
                severity="error",
                fields={"reason": "eof"},
                now=now - 120,
            )
            # Flood diagnostics.jsonl with high-frequency info events and rotate to a small byte cap
            for i in range(60):
                diag_store.append_diag(
                    state_dir,
                    "sidebar_signal_changed",
                    severity="info",
                    fields={"reason": f"tick_{i}", "snippet": "x" * 140},
                    now=now - 60 + i * 0.5,
                )
            diag_file = state_dir / diag_store.DIAG_FILENAME
            diag_store.compact_diag_file(diag_file, now=now, retention_sec=7 * 86400, target_bytes=2048)

            # Confirm info burst evicted warn/error from the primary diagnostics.jsonl
            primary_text = diag_file.read_text(encoding="utf-8")
            self.assertNotIn("reload_budget_exhausted", primary_text)
            self.assertNotIn("bridge_ws_disconnected", primary_text)

            # Protected warn/error alerts must still be returned by query_logs (deduplicated)
            err_rows = diag_store.query_logs(state_dir, diag_store.LogQuery(errors_only=True, since_sec=3600, limit=50), now=now)
            kinds = [r["kind"] for r in err_rows]
            self.assertEqual(kinds, ["reload_budget_exhausted", "bridge_ws_disconnected"])

    def test_find_halt_anomaly_survives_info_flood_via_protected_alerts_log(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now = 1_800_000_000.0
            chat_url = "https://gemini.google.com/app/chat9876"
            diag_store.append_diag(
                state_dir,
                "auth_required",
                severity="error",
                fields={"url": chat_url, "reason": "login_redirect"},
                now=now - 300,
            )
            for i in range(250):
                diag_store.append_diag(
                    state_dir,
                    "sidebar_signal_changed",
                    severity="info",
                    fields={"url": chat_url, "reason": f"burst_{i}"},
                    now=now - 250 + i,
                )
            ctx = SimpleNamespace(
                state_dir=state_dir,
                events_file=state_dir / diag_store.EVENTS_FILENAME,
                status_file=state_dir / "status.json",
            )
            hit = _find_halt_anomaly(ctx, chat_url)
            self.assertEqual(hit.get("kind"), "auth_required")


class L3SelfInfraThrottleTest(unittest.TestCase):
    def test_non_p0_self_infra_capped_at_2_per_2h_with_open_card_enrichment_and_p0_exempt(self):
        self.assertEqual(MAX_SELF_INFRA_ENQUEUED_PER_2H, 2)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            t0 = 1_800_000_000.0
            mpath = root / "missions.json"
            write_json_atomic(mpath, {"missions": []})

            # 1st non-P0 self-infra card enqueues
            r1 = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "NORN-101",
                    "priority": 25,
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "title": "Isolate devd audit sensors",
                    "objective": "Scope devd audit error rate to Norn sids",
                },
                now_iso="2026-12-27T10:00:00Z",
                now_ts=t0,
            )
            self.assertEqual(r1["action"], "enqueued")
            # Move NORN-101 to IN_PROGRESS so NORN-102 does not dedup into it as PENDING
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["status"] = "IN_PROGRESS"
            write_json_atomic(mpath, doc)

            # 2nd non-P0 self-infra card enqueues within 2h
            r2 = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "NORN-102",
                    "priority": 25,
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "title": "Protect warn diagnostics ring",
                    "objective": "Keep reload_budget_exhausted alerts out of info rotation",
                },
                now_iso="2026-12-27T10:20:00Z",
                now_ts=t0 + 1200,
            )
            self.assertEqual(r2["action"], "enqueued")
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            for m in doc["missions"]:
                if m["id"] == "NORN-102":
                    m["status"] = "VERIFY_PENDING"
            write_json_atomic(mpath, doc)

            # 3rd non-P0 self-infra card within 2h -> throttled, enriches most relevant open NORN-* card
            r3 = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "NORN-103",
                    "priority": 30,
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "title": "Extra devd audit noise observed",
                    "objective": "Additional interactive tab 404 spike in devd audit",
                    "evidence": "Observed 42 external tab 404s in devd audit",
                },
                now_iso="2026-12-27T10:40:00Z",
                now_ts=t0 + 2400,
            )
            self.assertTrue(r3["ok"])
            self.assertTrue(r3["enriched"])
            self.assertTrue(r3["capped"])
            self.assertEqual(r3["action"], "enriched")
            self.assertEqual(r3["enriched_mission_id"], "NORN-101")
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual([m["id"] for m in doc["missions"]], ["NORN-101", "NORN-102"])
            n101 = next(m for m in doc["missions"] if m["id"] == "NORN-101")
            self.assertIn("42 external tab 404s", n101["l3_evidence"][0]["note"])

            # Whitelisted severity="P0" remains exempt from the 2h throttle
            rp0 = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "NORN-P0-99",
                    "severity": "P0",
                    "p0_signal": "verify_pending_critic_deadlock",
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "title": "Unblock critic deadlock",
                    "objective": "Recover stalled VERIFY_PENDING critic",
                },
                now_iso="2026-12-27T10:45:00Z",
                now_ts=t0 + 2700,
            )
            self.assertEqual(rp0["action"], "enqueued")
            self.assertEqual(rp0["mission"]["severity"], "P0")

            # After 2h window expires (>7200s after t0 + 1200), a new non-P0 card can enqueue again
            r4 = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "NORN-104",
                    "priority": 25,
                    "repo": "/tmp/sandbox-devd/extras/gemini-auto",
                    "title": "Post-window telemetry check",
                    "objective": "Fresh non-P0 finding after 2h window",
                },
                now_iso="2026-12-27T12:30:00Z",
                now_ts=t0 + 9000,
            )
            self.assertEqual(r4["action"], "enqueued")
            self.assertEqual(r4["id"], "NORN-104")


if __name__ == "__main__":
    unittest.main()
