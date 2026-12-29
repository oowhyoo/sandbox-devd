import json
import pathlib
import tempfile
import time
import unittest

from account_ctx import AccountContext
from task.anomalies import detect_policy_tainted, extract_blocked_command_signature
from task.dag_kernel import BudgetPolicy, compute_account_slot_limit
from task.meta_audit import _build_meta_prompt, _inspect_mission_demand
from task.meta_efficacy import (
    EFFICACY_ERR_DEADBAND,
    EFFICACY_IDLE_DEADBAND,
    _compute_efficacy_delta,
    is_self_infra_mission,
)
from task.mission import _record_merge_efficacy_baseline
from task.policy_recovery import POLICY_DENY_STATE_FILE, record_policy_deny_hit
from task.quota import QuotaStore
from task.router import build_account_budget, inspect_account
from task.sentinel import (
    _effective_runnable_demand,
    detect_repeated_policy_tainted,
    evaluate_l05_sentinel,
    is_mission_runnable_now,
)
from task.store import write_json_atomic


class _HealthyStubClient:
    def __init__(self, active_leases: int = 0):
        self._active_leases = active_leases

    def __call__(self, sock_path):
        return self

    def health(self):
        return 200, {"ok": True, "auth_state": "OK", "active_leases": self._active_leases, "ext_version": "4.0.28"}


class TestNorn22RunnableDemandAndPolicyTaint(unittest.TestCase):
    def test_unified_runnable_demand_checks_both_depends_on_and_run_at(self):
        now_ts = 1_800_000_000.0
        future_iso = "2027-01-20T00:00:00+00:00"
        past_iso = "2026-01-01T00:00:00+00:00"
        missions = [
            {"id": "M_DEP_BLOCKED", "status": "PENDING", "repo": "~/r1", "depends_on": ["UNFINISHED"]},
            {"id": "M_TIME_DEFERRED", "status": "PENDING", "repo": "~/r2", "run_at": future_iso},
            {"id": "M_RUNNABLE", "status": "PENDING", "repo": "~/r3", "depends_on": ["ARCHIVED_DONE"], "run_at": past_iso},
        ]
        done_ids = {"ARCHIVED_DONE"}

        self.assertFalse(is_mission_runnable_now(missions[0], done_ids, now_ts=now_ts))
        self.assertFalse(is_mission_runnable_now(missions[1], done_ids, now_ts=now_ts))
        self.assertTrue(is_mission_runnable_now(missions[2], done_ids, now_ts=now_ts))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            write_json_atomic(
                root / "missions.json",
                {"config": {"enabled": True}, "done_ids": ["ARCHIVED_DONE"], "missions": missions},
            )
            done_cnt, total_cnt, demand_cnt, distinct_repos = _inspect_mission_demand(root, now_ts=now_ts)
            self.assertEqual((done_cnt, total_cnt, demand_cnt, distinct_repos), (0, 3, 1, 1))

            # Sentinel must also exclude time-deferred and dep-blocked missions -> no false concurrency_starvation
            eff = _effective_runnable_demand(
                missions + [{"id": "ARCHIVED_DONE", "status": "DONE"}],
                anomalies=[],
                raw_demand=3,
                now_ts=now_ts,
            )
            self.assertEqual(eff, 1)

            recent_rows = [
                {"runnable_demand": 2, "active_tasks": []},
                {"runnable_demand": 2, "active_tasks": []},
            ]
            sentinel = evaluate_l05_sentinel(
                root,
                ctx={
                    "missions": missions + [{"id": "ARCHIVED_DONE", "status": "DONE"}],
                    "recent_rows": recent_rows,
                    "runnable_demand": 3,
                    "current_running": 0,
                    "now_ts": now_ts,
                },
            )
            self.assertNotIn("concurrency_starvation", sentinel["reasons"])

    def test_detect_repeated_policy_tainted_excludes_done_missions(self):
        missions = [
            {"id": "OLD-1", "status": "DONE", "notes": "Fixed POLICY_TAINTED handling"},
            {"id": "OLD-2", "status": "DONE", "verification_notes": "Recovered from POLICY_TAINTED"},
            {"id": "ACT-1", "status": "HALTED", "halt_reason": "POLICY_TAINTED:./ops/verify-harness.sh"},
        ]
        # Only 1 non-DONE tainted mission -> must NOT trigger threshold=2
        self.assertIsNone(detect_repeated_policy_tainted(missions, threshold=2))

        missions.append({"id": "ACT-2", "status": "POLICY_TAINTED"})
        hit = detect_repeated_policy_tainted(missions, threshold=2)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["count"], 2)
        self.assertEqual(hit["ids"], ["ACT-1", "ACT-2"])

    def test_policy_deny_signature_rejects_prose_snippets(self):
        # Prose snippets must NOT extract as command signatures
        prose_samples = [
            "Hit POLICY_DECISION_DENY on the previous turn while checking status.",
            "Blocked: please use File-Spool instead of direct shell commands.",
            "Observed POLICY_DECISION_DENY on `some prose snippet about audit` in logs.",
            "POLICY_DECISION_DENY: running the audit check failed.",
        ]
        for text in prose_samples:
            cmd, sig = extract_blocked_command_signature(text)
            self.assertEqual((cmd, sig), ("", ""), f"prose leaked signature for: {text}")

        # Direct prose signature passed to record_policy_deny_hit must also be rejected
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            res = record_policy_deny_hit(root, "the previous turn while checking status")
            self.assertEqual(res["hits_24h"], 0)
            self.assertFalse((root / POLICY_DENY_STATE_FILE).exists())

        # Real shell commands MUST still extract cleanly
        taint = detect_policy_tainted(
            "Hit POLICY_DECISION_DENY on `~/.local/bin/devctl -- gtask export t_abc123`. Circuit-breaking."
        )
        self.assertIsNotNone(taint)
        self.assertEqual(taint["signature"], "gtask export t_abc123")


class TestNorn22PostRestartUsageFallback(unittest.TestCase):
    def _make_ctx(self, root: pathlib.Path, name: str = "pro") -> AccountContext:
        ctx = AccountContext(name=name, root=root, vnc_port=5901)
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        return ctx

    def test_post_restart_usage_none_falls_back_to_fresh_quota_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ctx = self._make_ctx(root, "pro")
            now_ts = time.time()
            fresh_usage = {
                "current_pct": 88.0,
                "weekly_pct": 42.0,
                "fetched_at": now_ts - 60,
            }
            # 1. Pre-restart inspect caches fresh usage into quota_state.json
            write_json_atomic(
                ctx.state_dir / "status.json",
                {"running": True, "auth_state": "OK", "usage": fresh_usage},
            )
            snap1 = inspect_account(ctx, client_factory=_HealthyStubClient())
            self.assertEqual(snap1["usage"]["current_pct"], 88.0)
            self.assertFalse(snap1.get("usage_unhydrated", False))

            # 2. Post-restart status.json has usage=None -> falls back to fresh cached usage
            write_json_atomic(
                ctx.state_dir / "status.json",
                {"running": True, "auth_state": "OK", "usage": None},
            )
            snap2 = inspect_account(ctx, client_factory=_HealthyStubClient())
            self.assertIsNotNone(snap2["usage"])
            self.assertEqual(snap2["usage"]["current_pct"], 88.0)
            self.assertEqual(snap2["usage"]["weekly_pct"], 42.0)
            self.assertFalse(snap2.get("usage_unhydrated", False))

            budget = build_account_budget(snap2, now_ts=now_ts)
            self.assertEqual(budget.current_pct, 88.0)
            self.assertTrue(budget.usage_fresh)
            self.assertEqual(compute_account_slot_limit(budget, BudgetPolicy()), 1)

    def test_unhydrated_post_restart_without_fresh_cache_caps_slot_limit_to_one(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ctx = self._make_ctx(root, "ultra")
            now_ts = time.time()
            # Stale cached usage (2 hours old) + status.json usage=None
            qstore = QuotaStore(root=root)
            qstore.record_account_usage("ultra", {"current_pct": 10.0, "fetched_at": now_ts - 7200})
            write_json_atomic(
                ctx.state_dir / "status.json",
                {"running": True, "auth_state": "OK", "usage": None},
            )
            snap = inspect_account(ctx, client_factory=_HealthyStubClient())
            self.assertIsNone(snap["usage"])
            self.assertTrue(snap.get("usage_unhydrated"))

            budget = build_account_budget(snap, now_ts=now_ts)
            self.assertIsNone(budget.current_pct)
            self.assertTrue(budget.usage_unhydrated)
            self.assertEqual(compute_account_slot_limit(budget, BudgetPolicy()), 1)


class TestNorn22EfficacyScopeDeadbandAndPrompt(unittest.TestCase):
    def test_efficacy_baseline_restricted_to_self_infra_missions(self):
        self.assertFalse(is_self_infra_mission({"id": "DDZ-SYNTH-04", "repo": "~/projects/dou-di-zhu"}))
        self.assertTrue(is_self_infra_mission({"id": "NORN-22", "repo": "~/projects/sandbox-devd/extras/gemini-auto"}))
        self.assertTrue(is_self_infra_mission({"id": "META-01", "repo": ""}))
        self.assertTrue(is_self_infra_mission({"id": "CUSTOM-1", "repo": "/home/u/projects/sandbox-devd"}))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            pre = {"devd_error_rate": 0.0, "wake_count": 0, "demand_idle_ratio": 0.1}
            int_res = {"status": "INTEGRATED", "integrated_sha": "abc1234"}

            # User-repo mission must NOT write efficacy_records
            _record_merge_efficacy_baseline(root, {"id": "DDZ-SYNTH-04", "repo": "~/projects/ddz"}, int_res, pre)
            meta_path = root / "meta_audit_state.json"
            self.assertFalse(meta_path.exists())

            # Self-infra mission MUST record baseline
            _record_merge_efficacy_baseline(
                root,
                {"id": "NORN-22", "repo": "~/projects/sandbox-devd/extras/gemini-auto"},
                int_res,
                pre,
            )
            doc = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(len(doc["efficacy_records"]), 1)
            self.assertEqual(doc["efficacy_records"][0]["mission_id"], "NORN-22")

    def test_efficacy_delta_deadband_suppresses_small_jitter(self):
        self.assertEqual(EFFICACY_IDLE_DEADBAND, 0.02)
        self.assertEqual(EFFICACY_ERR_DEADBAND, 0.005)

        pre = {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.10}
        # Within deadband: |d_err|=0.005, |d_idle|=0.02 -> NEUTRAL
        delta_flat, verdict_flat = _compute_efficacy_delta(
            pre, {"devd_error_rate": 0.015, "wake_count": 1, "demand_idle_ratio": 0.12}
        )
        self.assertEqual(verdict_flat, "NEUTRAL")
        self.assertEqual(delta_flat["devd_error_rate_delta"], 0.005)
        self.assertEqual(delta_flat["demand_idle_ratio_delta"], 0.02)

        # Sub-target drift above deadband: 0.10 -> 0.125 (<=0.25) -> NEUTRAL
        _, verdict_sub_idle = _compute_efficacy_delta(
            pre, {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.125}
        )
        self.assertEqual(verdict_sub_idle, "NEUTRAL")

        # Above healthy target (0.25) and above deadband: 0.24 -> 0.265 -> REGRESSED
        _, verdict_reg_idle = _compute_efficacy_delta(
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.24},
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.265},
        )
        self.assertEqual(verdict_reg_idle, "REGRESSED")

        # NORN-EVO-03 replay: err delta within deadband, wake=0, fpr=+0.0423, post idle 0.15 <= 0.25 -> IMPROVED
        delta_evo, verdict_evo = _compute_efficacy_delta(
            {"devd_error_rate": 0.0100, "wake_count": 2, "demand_idle_ratio": 0.05, "first_pass_rate": 0.8000},
            {"devd_error_rate": 0.0141, "wake_count": 2, "demand_idle_ratio": 0.15, "first_pass_rate": 0.8423},
        )
        self.assertEqual(verdict_evo, "IMPROVED")
        self.assertFalse(delta_evo["regression_suspected"])

        # Meaningful fpr gain (+0.01) still overridden when above-target idle? tie -> NEUTRAL
        _, verdict_tie = _compute_efficacy_delta(
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.24, "first_pass_rate": 0.80},
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.27, "first_pass_rate": 0.81},
        )
        self.assertEqual(verdict_tie, "NEUTRAL")

        # Sub-target idle with large first_pass_rate drop (>=0.10) still overrides to REGRESSED
        delta_fpr_drop, verdict_fpr_drop = _compute_efficacy_delta(
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.10, "first_pass_rate": 0.90},
            {"devd_error_rate": 0.010, "wake_count": 1, "demand_idle_ratio": 0.15, "first_pass_rate": 0.80},
        )
        self.assertEqual(verdict_fpr_drop, "REGRESSED")
        self.assertTrue(delta_fpr_drop["regression_suspected"])

        # Above deadband: d_err=+0.006 -> REGRESSED
        _, verdict_reg_err = _compute_efficacy_delta(
            pre, {"devd_error_rate": 0.016, "wake_count": 1, "demand_idle_ratio": 0.10}
        )
        self.assertEqual(verdict_reg_err, "REGRESSED")

        # Genuine improvement outside deadband -> IMPROVED
        _, verdict_imp = _compute_efficacy_delta(
            pre, {"devd_error_rate": 0.001, "wake_count": 1, "demand_idle_ratio": 0.05}
        )
        self.assertEqual(verdict_imp, "IMPROVED")

    def test_l3_prompt_uses_file_spool_directly_for_gtask_export(self):
        with tempfile.TemporaryDirectory() as td:
            prompt = _build_meta_prompt(pathlib.Path(td), 36, reason="batch_l3")
            self.assertIn("gtask export", prompt)
            self.assertIn("spool/inbox", prompt)
            self.assertIn("spool/outbox", prompt)
            self.assertIn('"argv":["gtask","export"', prompt)
            self.assertNotIn("via policy-safe `~/.local/bin/devctl -- gtask export", prompt)


if __name__ == "__main__":
    unittest.main()
