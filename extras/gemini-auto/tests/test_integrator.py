import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from task.dag_kernel import (
    AccountBudget,
    WakeTrigger,
    mission_from_dict,
    plan_dispatch,
    resolve_ready_missions,
)
from task.integrator import requeue_integration_repair


def _healthy_account(name: str = "acct-1") -> AccountBudget:
    return AccountBudget(
        name=name,
        running=True,
        auth_state="OK",
        current_pct=10.0,
        weekly_pct=10.0,
        usage_fresh=True,
        active_leases=0,
        max_leases=2,
    )


class TestIntegratorRepairRequeue(unittest.TestCase):
    def test_conflict_requeue_at_max_attempts_bumps_budget_and_is_dispatchable(self):
        target = {
            "id": "NORN-SUBMIT-VERIFY-01",
            "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd",
            "model": "neon",
            "attempts": 3,
            "max_attempts": 3,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-submit-verify-01",
            "worktree_path": "/tmp/wt-norn-submit-verify-01",
        }
        int_res = {
            "status": "NEEDS_MERGE",
            "reason": "cherry_pick_conflict",
            "conflicts": ["task/integrator.py"],
            "primary_head": "abc123456789",
            "error": "CONFLICT (content): Merge conflict in task/integrator.py",
        }

        requeued = requeue_integration_repair(target, int_res, "done", "2026-12-28T12:00:00Z")

        self.assertTrue(requeued)
        self.assertEqual(target["status"], "PENDING")
        self.assertEqual(target["max_attempts"], 4)
        self.assertEqual(target["integration_repair_rounds"], 1)

        node = mission_from_dict(target)
        ready, skipped = resolve_ready_missions([node])
        self.assertEqual([n.id for n in ready], ["NORN-SUBMIT-VERIFY-01"])
        self.assertEqual(skipped, [])

        plan = plan_dispatch([node], [_healthy_account()])
        self.assertEqual([d.mission_id for d in plan.dispatches], ["NORN-SUBMIT-VERIFY-01"])
        self.assertNotIn("attempts_exhausted", {s.reason for s in plan.skipped})
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})

    def test_harness_gate_requeue_at_max_attempts_bumps_and_preserves_higher_max(self):
        exhausted = {
            "id": "NORN-74-HARNESS",
            "status": "VERIFY_PENDING",
            "repo": "/tmp/sandbox-devd",
            "model": "neon",
            "attempts": 2,
            "max_attempts": 2,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-74-harness",
            "worktree_path": "/tmp/wt-norn-74-harness",
        }
        int_res = {"status": "NEEDS_MERGE", "reason": "harness_gate_failed", "error": "gate failed"}

        self.assertTrue(requeue_integration_repair(exhausted, int_res, "retry", "2026-12-28T12:00:00Z"))
        self.assertEqual(exhausted["max_attempts"], 3)

        plan = plan_dispatch([mission_from_dict(exhausted)], [_healthy_account()])
        self.assertEqual([d.mission_id for d in plan.dispatches], ["NORN-74-HARNESS"])
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})

        plenty_budget = {
            "id": "NORN-74-BUDGET",
            "status": "VERIFY_PENDING",
            "attempts": 1,
            "max_attempts": 5,
            "integration_branch": "main",
            "worktree_branch": "mission/norn-74-budget",
        }
        res_budget = {"status": "NEEDS_MERGE", "reason": "fast_forward_failed", "error": "ff failed"}
        self.assertTrue(requeue_integration_repair(plenty_budget, res_budget, "", "2026-12-28T12:00:00Z"))
        self.assertEqual(plenty_budget["max_attempts"], 5)


if __name__ == "__main__":
    unittest.main()
