"""Regression tests for NORN-61: post-supervision starvation pruning, patrol_log demand scale, and halted free_slots."""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from account_ctx import AccountContext
from task.patrol import _compact_patrol_log_entry
from task.sentinel import (
    SENTINEL_STARVATION_DEMAND,
    detect_concurrency_starvation,
    evaluate_l05_sentinel,
    filter_sentinel_after_supervision,
)
from task.snapshot import _build_snapshot_summary, _inspect_snapshot_sandbox, _maybe_refresh_usage
from task.tier_quota import AccountBudget, BudgetPolicy, account_rank_key


def _starvation_sentinel(demand: int = 2, running: int = 0, extra_findings=None) -> dict:
    findings = [
        {"kind": "concurrency_starvation", "ticks": 3, "runnable_demand": demand, "running": running},
    ]
    if extra_findings:
        findings.extend(extra_findings)
    reasons = [f["kind"] for f in findings]
    return {
        "triggered": True,
        "findings": findings,
        "reasons": reasons,
        "trigger_reason": f"l05_sentinel:{reasons[0]}",
    }


class Norn61FilterStarvationTests(unittest.TestCase):
    def test_prunes_starvation_on_fresh_worker_dispatch_and_preserves_other_findings(self):
        sentinel = _starvation_sentinel(
            demand=2,
            running=0,
            extra_findings=[{"kind": "repeated_policy_tainted", "count": 2, "ids": ["M1", "M2"]}],
        )
        supervised = {
            "dispatched": [{"mission_id": "MM-SCALE-S01-STAGE1", "account": "ultra", "model": "neon"}],
            "critics_dispatched": [],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertNotIn("concurrency_starvation", filtered["reasons"])
        self.assertIn("repeated_policy_tainted", filtered["reasons"])
        self.assertTrue(filtered["triggered"])
        self.assertEqual(filtered["trigger_reason"], "l05_sentinel:repeated_policy_tainted")

    def test_prunes_starvation_fully_clears_triggered_when_only_finding(self):
        sentinel = _starvation_sentinel(demand=2, running=0)
        supervised = {
            "dispatched": [{"mission_id": "MM-SCALE-S01-STAGE1", "account": "ultra"}],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertEqual(filtered["findings"], [])
        self.assertEqual(filtered["reasons"], [])
        self.assertEqual(filtered["trigger_reason"], "")

    def test_does_not_prune_starvation_for_dry_run_or_skipped_or_failed_dispatch(self):
        sentinel = _starvation_sentinel(demand=2, running=0)
        supervised = {
            "dispatched": [
                {"mission_id": "M1", "dry_run": True},
                {"mission_id": "M2", "skipped": True},
                {"mission_id": "M3", "ok": False},
            ],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertIn("concurrency_starvation", filtered["reasons"])
        self.assertTrue(filtered["triggered"])

    def test_prunes_starvation_when_repo_blocked_drops_demand_below_threshold(self):
        # Reproduces Run #57: demand=2, ENGCAP-TEST-01 blocked by repo_unborn_head -> eff=1 < 2
        self.assertEqual(SENTINEL_STARVATION_DEMAND, 2)
        sentinel = _starvation_sentinel(demand=2, running=0)
        supervised = {
            "dispatched": [],
            "repo_blocked": [{"mission_id": "ENGCAP-TEST-01", "reason": "repo_unborn_head"}],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertNotIn("concurrency_starvation", filtered["reasons"])

    def test_keeps_starvation_when_repo_blocked_leaves_demand_at_or_above_threshold(self):
        sentinel = _starvation_sentinel(demand=3, running=0)
        supervised = {
            "dispatched": [],
            "repo_blocked": [{"mission_id": "ENGCAP-TEST-01", "reason": "repo_unborn_head"}],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertTrue(filtered["triggered"])
        self.assertIn("concurrency_starvation", filtered["reasons"])
        self.assertEqual(filtered["findings"][0]["runnable_demand"], 2)


class Norn61PatrolLogEffectiveDemandTests(unittest.TestCase):
    def test_evaluate_l05_sentinel_exposes_effective_runnable_demand(self):
        missions = [
            {"id": "ENGCAP-TEST-01", "status": "PENDING", "repo": "/tmp/r1"},
            {"id": "MM-SCALE-S01-STAGE1", "status": "PENDING", "repo": "/tmp/r2"},
            {"id": "VP-1", "status": "VERIFY_PENDING", "repo": "/tmp/r3"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = evaluate_l05_sentinel(
                pathlib.Path(td),
                {
                    "snaps": [{"name": "ultra", "running": True, "auth_state": "OK"}],
                    "missions": missions,
                    "repo_blocked": [{"mission_id": "ENGCAP-TEST-01", "reason": "repo_unborn_head"}],
                    "runnable_demand": 3,
                    "current_running": 0,
                    "recent_rows": [],
                },
            )
            self.assertEqual(res.get("effective_runnable_demand"), 1)
            self.assertNotIn("concurrency_starvation", res["reasons"])

    def test_compact_patrol_log_entry_prefers_effective_demand_and_avoids_scale_mismatch(self):
        # Prior ticks written via _compact_patrol_log_entry must record effective unblocked demand
        # so detect_concurrency_starvation compares consistent scales.
        entry = {
            "ok": True,
            "ts": "2026-12-27T23:00:00Z",
            "runnable_demand": 3,
            "effective_runnable_demand": 1,
            "reclaimed_count": 0,
            "active_tasks": [],
        }
        comp = _compact_patrol_log_entry(entry)
        self.assertEqual(comp["runnable_demand"], 1)
        self.assertIsNone(detect_concurrency_starvation([comp, comp], current_demand=1, current_running=0, min_ticks=3))


class Norn61SnapshotFreeSlotsTests(unittest.TestCase):
    def _make_ctx(self, root: pathlib.Path, name: str, port: int) -> AccountContext:
        acct_dir = root / "accounts" / name
        state_dir = acct_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "status.json").write_text(json.dumps({"running": True, "mode": "guard", "tabs": []}), encoding="utf-8")
        return AccountContext(name=name, root=root, vnc_port=port)

    def test_inspect_snapshot_sandbox_zeroes_free_slots_for_non_ok_auth_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ctx_ok = self._make_ctx(root, "healthy", 6080)
            ctx_cap = self._make_ctx(root, "captcha", 6081)
            ctx_auth = self._make_ctx(root, "loggedout", 6082)
            ctx_off = self._make_ctx(root, "stopped", 6083)

            fake_snaps = {
                "healthy": {"name": "healthy", "running": True, "auth_state": "OK", "active_leases": 1, "free_slots": 4},
                "captcha": {"name": "captcha", "running": True, "auth_state": "CAPTCHA_HALT", "active_leases": 0, "free_slots": 5},
                "loggedout": {"name": "loggedout", "running": True, "auth_state": "AUTH_REQUIRED", "active_leases": 0, "free_slots": 5},
                "stopped": {"name": "stopped", "running": False, "auth_state": "OK", "active_leases": 0, "free_slots": 5},
            }

            with mock.patch("task.snapshot.inspect_account", side_effect=lambda c, client_factory=None: fake_snaps[c.name]):
                row_ok, _ = _inspect_snapshot_sandbox(ctx_ok, refresh_usage=False)
                row_cap, _ = _inspect_snapshot_sandbox(ctx_cap, refresh_usage=False)
                row_auth, _ = _inspect_snapshot_sandbox(ctx_auth, refresh_usage=False)
                row_off, _ = _inspect_snapshot_sandbox(ctx_off, refresh_usage=False)

            self.assertEqual(row_ok["free_slots"], 4)
            self.assertEqual(row_cap["free_slots"], 0)
            self.assertEqual(row_auth["free_slots"], 0)
            self.assertEqual(row_off["free_slots"], 0)

    def test_build_snapshot_summary_excludes_non_ok_sandboxes_from_free_slots_total(self):
        sandboxes = [
            {"name": "healthy", "running": True, "auth_state": "OK", "active_leases": 1, "free_slots": 4, "dormant": False},
            {"name": "captcha", "running": True, "auth_state": "CAPTCHA_HALT", "active_leases": 0, "free_slots": 5, "dormant": False},
            {"name": "auth", "running": True, "auth_state": "AUTH_REQUIRED", "active_leases": 0, "free_slots": 5, "dormant": False},
            {"name": "stopped", "running": False, "auth_state": "OK", "active_leases": 0, "free_slots": 5, "dormant": False},
        ]
        missions = {"total": 0, "counts": {"DONE": 0, "IN_PROGRESS": 0, "PENDING": 0}}
        summary = _build_snapshot_summary(sandboxes, [], [], missions, [])
        self.assertEqual(summary["free_slots_total"], 4)


def _idle_expiring_sentinel(account: str = "ultra", eff_demand: int = 1, extra_findings=None) -> dict:
    findings = [
        {"kind": "idle_expiring_quota", "account": account, "mins_to_5h_reset": 18.9, "current_pct": 11.0, "active_leases": 0},
    ]
    if extra_findings:
        findings.extend(extra_findings)
    reasons = [f["kind"] for f in findings]
    return {
        "triggered": True,
        "findings": findings,
        "reasons": reasons,
        "trigger_reason": f"l05_sentinel:{reasons[0]}",
        "effective_runnable_demand": eff_demand,
    }


class Norn63IdleExpiringAndAffinityTests(unittest.TestCase):
    def test_prunes_idle_expiring_when_flagged_account_received_dispatch(self):
        sentinel = _idle_expiring_sentinel(account="ultra", eff_demand=3)
        supervised = {
            "dispatched": [{"mission_id": "M1", "account": "ultra", "model": "helium"}],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertNotIn("idle_expiring_quota", filtered["reasons"])

    def test_prunes_idle_expiring_when_remaining_unblocked_demand_is_zero(self):
        sentinel = _idle_expiring_sentinel(account="ultra", eff_demand=2)
        supervised = {
            "dispatched": [{"mission_id": "M1", "account": "pro", "model": "helium"}],
            "repo_blocked": [{"mission_id": "M2", "reason": "repo_unborn_head"}],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertFalse(filtered["triggered"])
        self.assertNotIn("idle_expiring_quota", filtered["reasons"])

    def test_keeps_idle_expiring_when_other_account_dispatched_and_demand_remains(self):
        sentinel = _idle_expiring_sentinel(account="ultra", eff_demand=3)
        supervised = {
            "dispatched": [{"mission_id": "M1", "account": "pro", "model": "helium"}],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertTrue(filtered["triggered"])
        self.assertIn("idle_expiring_quota", filtered["reasons"])

    def test_does_not_prune_idle_expiring_for_skipped_dry_run_or_failed_dispatch(self):
        sentinel = _idle_expiring_sentinel(account="ultra", eff_demand=1)
        supervised = {
            "dispatched": [
                {"mission_id": "M1", "account": "ultra", "dry_run": True},
                {"mission_id": "M2", "account": "ultra", "skipped": True},
                {"mission_id": "M3", "account": "ultra", "ok": False},
            ],
            "repo_blocked": [],
        }
        filtered = filter_sentinel_after_supervision(sentinel, supervised)
        self.assertTrue(filtered["triggered"])
        self.assertIn("idle_expiring_quota", filtered["reasons"])

    def test_account_rank_key_routes_helium_to_urgent_30m_elastic_ultra_ahead_of_pro(self):
        pol = BudgetPolicy()
        ultra_urgent = AccountBudget(name="ultra", current_pct=11.0, mins_to_5h_reset=18.9, tier_weight=5.0)
        pro_later = AccountBudget(name="pro", current_pct=54.0, mins_to_5h_reset=80.9, tier_weight=1.0)
        ranked = sorted([pro_later, ultra_urgent], key=lambda a: account_rank_key(a, "helium", pol))
        self.assertEqual([a.name for a in ranked], ["ultra", "pro"])
        self.assertEqual(account_rank_key(ultra_urgent, "helium", pol)[4], 0)

    def test_account_rank_key_keeps_pro_affinity_when_elastic_ultra_over_30m(self):
        pol = BudgetPolicy()
        ultra_non_urgent = AccountBudget(name="ultra", current_pct=11.0, mins_to_5h_reset=45.0, tier_weight=5.0)
        pro_later = AccountBudget(name="pro", current_pct=54.0, mins_to_5h_reset=80.9, tier_weight=1.0)
        ranked = sorted([ultra_non_urgent, pro_later], key=lambda a: account_rank_key(a, "helium", pol))
        self.assertEqual([a.name for a in ranked], ["pro", "ultra"])
        self.assertEqual(account_rank_key(ultra_non_urgent, "helium", pol)[4], 1)


class Norn89SnapshotUsageRefreshTests(unittest.TestCase):
    def _ctx(self) -> AccountContext:
        return AccountContext(name="pro", root=pathlib.Path("/tmp/norn89-test"), vnc_port=6081)

    def test_unpacks_200_tuple_from_lease_client_get_usage(self):
        old_usage = {"plan": "Pro", "current_pct": 10, "fetched_at": 100}
        new_usage = {"plan": "Pro", "current_pct": 42, "weekly_pct": 55, "fetched_at": 200}

        class FakeClient:
            def __init__(self, _sock):
                pass

            def get_usage(self, force=False, max_age_sec=300):
                return 200, {"ok": True, "cached": False, "usage": new_usage}

        snap = {"running": True, "auth_state": "OK", "usage": old_usage}
        out = _maybe_refresh_usage(self._ctx(), snap, True, FakeClient)
        self.assertEqual(out, new_usage)

    def test_preserves_existing_usage_on_non_200_tuple(self):
        old_usage = {"plan": "Pro", "current_pct": 10, "fetched_at": 100}

        class FakeClient:
            def __init__(self, _sock):
                pass

            def get_usage(self, force=False, max_age_sec=300):
                return 409, {"ok": False, "error": {"code": "ERR_USAGE_BUSY"}}

        snap = {"running": True, "auth_state": "OK", "usage": old_usage}
        out = _maybe_refresh_usage(self._ctx(), snap, True, FakeClient)
        self.assertEqual(out, old_usage)

    def test_still_supports_plain_dict_mock_from_get_usage(self):
        old_usage = {"plan": "Pro", "current_pct": 10, "fetched_at": 100}
        new_usage = {"plan": "Pro", "current_pct": 66, "fetched_at": 300}

        class FakeClient:
            def __init__(self, _sock):
                pass

            def get_usage(self, force=False, max_age_sec=300):
                return {"ok": True, "usage": new_usage}

        snap = {"running": True, "auth_state": "OK", "usage": old_usage}
        out = _maybe_refresh_usage(self._ctx(), snap, True, FakeClient)
        self.assertEqual(out, new_usage)


if __name__ == "__main__":
    unittest.main()
