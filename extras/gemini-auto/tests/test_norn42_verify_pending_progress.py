"""Regression tests for NORN-42: VERIFY_PENDING counts as active progress in stalled-queue deadlock detection."""

import unittest

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    WakeTrigger,
    evaluate_commander_wake_gate,
    plan_dispatch,
)


def _healthy_accounts():
    return [
        AccountBudget(name="pro", running=True, auth_state="OK", current_pct=10.0, weekly_pct=10.0),
    ]


class VerifyPendingActiveProgressTest(unittest.TestCase):
    def test_pending_waiting_on_verify_pending_does_not_trigger_deadlock(self):
        nodes = [
            MissionNode(id="NORN-36", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="NORN-40", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="NORN-41", status="PENDING", repo="/tmp/repo", depends_on=("NORN-36", "NORN-40")),
        ]
        plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
        self.assertEqual(plan.dispatches, ())
        triggers = {w.trigger for w in plan.wake_events}
        self.assertIn(WakeTrigger.ANTI_LAZINESS_VERIFICATION, triggers)
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, triggers)

        cmd_triggers = evaluate_commander_wake_gate(
            nodes,
            {"missions_configured": True, "dispatcher_stale": False, "pacing_state": "normal", "deferred_count": 0},
        )
        self.assertNotIn("unhandled_halt_or_deadlock", cmd_triggers)
        self.assertEqual(cmd_triggers, ())

    def test_transitive_pending_chain_behind_verify_pending_not_stalled(self):
        nodes = [
            MissionNode(id="V1", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="P1", status="PENDING", repo="/tmp/repo", depends_on=("V1",)),
            MissionNode(id="P2", status="PENDING", repo="/tmp/repo", depends_on=("P1",)),
        ]
        plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
        self.assertEqual(plan.dispatches, ())
        self.assertNotIn(WakeTrigger.DEADLOCK_EXCEPTION, {w.trigger for w in plan.wake_events})
        self.assertEqual(evaluate_commander_wake_gate(nodes, {"missions_configured": True}), ())

    def test_genuine_cycle_still_triggers_deadlock_alongside_verify_pending(self):
        nodes = [
            MissionNode(id="V1", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="C1", status="PENDING", repo="/tmp/repo", depends_on=("C2",)),
            MissionNode(id="C2", status="PENDING", repo="/tmp/repo", depends_on=("C1",)),
        ]
        plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
        deadlocks = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
        self.assertEqual(len(deadlocks), 1)
        self.assertEqual(deadlocks[0].mission_ids, ("C1", "C2"))
        self.assertIn("unhandled_halt_or_deadlock", evaluate_commander_wake_gate(nodes, {"missions_configured": True}))

    def test_missing_dependency_still_triggers_deadlock_alongside_verify_pending(self):
        nodes = [
            MissionNode(id="V1", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="M1", status="PENDING", repo="/tmp/repo", depends_on=("DOES-NOT-EXIST",)),
        ]
        plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
        deadlocks = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
        self.assertEqual(len(deadlocks), 1)
        self.assertEqual(deadlocks[0].mission_ids, ("M1",))
        self.assertIn("unhandled_halt_or_deadlock", evaluate_commander_wake_gate(nodes, {"missions_configured": True}))

    def test_failed_and_exception_upstream_still_triggers_deadlock_alongside_verify_pending(self):
        for exc_status in ("FAILED", "HALTED", "DEADLOCKED"):
            with self.subTest(exc_status=exc_status):
                nodes = [
                    MissionNode(id="V1", status="VERIFY_PENDING", repo="/tmp/repo"),
                    MissionNode(id="U1", status=exc_status, repo="/tmp/repo"),
                    MissionNode(id="P1", status="PENDING", repo="/tmp/repo", depends_on=("U1",)),
                ]
                plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
                deadlocks = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
                self.assertEqual(len(deadlocks), 1)
                self.assertEqual(deadlocks[0].mission_ids, ("U1",))
                self.assertIn("unhandled_halt_or_deadlock", evaluate_commander_wake_gate(nodes, {"missions_configured": True}))

    def test_exhausted_attempts_still_triggers_deadlock_alongside_verify_pending(self):
        nodes = [
            MissionNode(id="V1", status="VERIFY_PENDING", repo="/tmp/repo"),
            MissionNode(id="EX", status="PENDING", repo="/tmp/repo", attempts=3, max_attempts=3),
        ]
        plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
        deadlocks = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
        self.assertEqual(len(deadlocks), 1)
        self.assertEqual(deadlocks[0].mission_ids, ("EX",))
        self.assertIn("unhandled_halt_or_deadlock", evaluate_commander_wake_gate(nodes, {"missions_configured": True}))

    def test_pending_blocked_only_on_non_progressing_upstream_triggers_deadlock(self):
        for upstream_status in ("BLOCKED", "PROMOTED"):
            with self.subTest(upstream_status=upstream_status):
                nodes = [
                    MissionNode(id="U1", status=upstream_status, repo="/tmp/repo"),
                    MissionNode(id="P1", status="PENDING", repo="/tmp/repo", depends_on=("U1",)),
                ]
                plan = plan_dispatch(nodes, _healthy_accounts(), BudgetPolicy())
                deadlocks = [w for w in plan.wake_events if w.trigger == WakeTrigger.DEADLOCK_EXCEPTION]
                self.assertEqual(len(deadlocks), 1)
                self.assertEqual(deadlocks[0].mission_ids, ("P1",))
                self.assertIn("unhandled_halt_or_deadlock", evaluate_commander_wake_gate(nodes, {"missions_configured": True}))


if __name__ == "__main__":
    unittest.main()
