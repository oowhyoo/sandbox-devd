import datetime
import pathlib
import tempfile
import unittest

from task.dag_kernel import is_burning_lease
from task.patrol import _reclaim_control_and_audit_halted_leases
from task.quota import classify_account_leases, is_control_plane_role
from task.reclamation import CONTROL_RECLAIM_GRACE_SEC, safe_reclaim_completed_task
from task.router import _resolve_lease_breakdown, build_account_budget
from task.store import TaskStore
from tests.test_dispatcher import _setup_sandbox_root

CONTROL_ROLES = (
    "quota_harvester",
    "meta_audit",
    "critic",
    "observer",
    "brain",
    "exception_wake",
    "commit_worker",
)


def _iso_ago(seconds: float) -> str:
    ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Norn38PolicyTaintedControlReclaimTest(unittest.TestCase):
    def test_reclaims_finished_policy_tainted_control_plane_roles(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            pro_leases = state["leases"].setdefault("pro01", {})
            active_tasks = []
            created_ids = []
            for idx, role in enumerate(CONTROL_ROLES):
                lid = f"ls_pt_{idx}"
                rec = store.create_task({
                    "account": "pro01",
                    "lease_id": lid,
                    "model": "helium",
                    "role": role,
                    "status": "ACTIVE",
                    "last_activity_at": _iso_ago(3600),
                })
                pro_leases[lid] = {
                    "lease_id": lid,
                    "status": "POLICY_TAINTED",
                    "turn_seq": 1,
                    "is_generating": False,
                    "has_pending_card": False,
                    "active_streams": 0,
                }
                active_tasks.append({
                    "task_id": rec["task_id"],
                    "account": "pro01",
                    "model": "helium",
                    "status": "POLICY_TAINTED",
                })
                created_ids.append(rec["task_id"])

            reclaimed, anomalies = _reclaim_control_and_audit_halted_leases(
                store, active_tasks, set(), factory
            )
            for tid in created_ids:
                self.assertIn(tid, reclaimed)
                self.assertEqual(store.get_task(tid)["status"], "RELEASED")
            self.assertEqual(anomalies, [])

    def test_safe_reclaim_policy_tainted_respects_safety_guards(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            pro_leases = state["leases"].setdefault("pro01", {})

            for name, meta in (
                ("generating", {"status": "POLICY_TAINTED", "is_generating": True}),
                ("pending_card", {"status": "POLICY_TAINTED", "has_pending_card": True}),
                ("streams", {"status": "POLICY_TAINTED", "active_streams": 1}),
            ):
                lid = f"ls_guard_{name}"
                rec = store.create_task({
                    "account": "pro01",
                    "lease_id": lid,
                    "model": "helium",
                    "role": "quota_harvester",
                    "status": "ACTIVE",
                })
                pro_leases[lid] = {"lease_id": lid, **meta}
                self.assertFalse(safe_reclaim_completed_task(store, rec["task_id"], factory))
                self.assertEqual(store.get_task(rec["task_id"])["status"], "ACTIVE")

            # Safe POLICY_TAINTED task with no guards triggered IS reclaimed
            lid_ok = "ls_ok_pt"
            rec_ok = store.create_task({
                "account": "pro01",
                "lease_id": lid_ok,
                "model": "helium",
                "role": "quota_harvester",
                "status": "ACTIVE",
            })
            pro_leases[lid_ok] = {
                "lease_id": lid_ok,
                "status": "POLICY_TAINTED",
                "is_generating": False,
                "has_pending_card": False,
                "active_streams": 0,
            }
            self.assertTrue(safe_reclaim_completed_task(store, rec_ok["task_id"], factory))
            self.assertEqual(store.get_task(rec_ok["task_id"])["status"], "RELEASED")

    def test_classify_account_leases_and_router_never_miscount_policy_tainted_control(self):
        for role in CONTROL_ROLES:
            self.assertTrue(is_control_plane_role(role), role)
        self.assertFalse(is_control_plane_role("worker"))
        self.assertFalse(is_burning_lease({"status": "ACTIVE", "lease_status": "POLICY_TAINTED"}))

        tasks = [
            {
                "task_id": "t_1842a5",
                "account": "pro01",
                "model": "helium",
                "role": "quota_harvester",
                "status": "ACTIVE",
            }
        ]
        classified = classify_account_leases(tasks, live_statuses={"t_1842a5": "POLICY_TAINTED"})
        self.assertEqual(classified["pro01"]["active_worker_leases"], 0)
        self.assertEqual(classified["pro01"]["active_control_leases"], 0)
        self.assertEqual(classified["pro01"]["non_burning_control_leases"], 1)
        self.assertEqual(classified["pro01"]["all_models"], ())

        snap = {"name": "pro01", "running": True, "auth_state": "OK", "active_leases": 1, "free_slots": 4}
        breakdown = _resolve_lease_breakdown(snap, {}, (), classified.get("pro01"))
        self.assertEqual(breakdown["active_leases"], 1)
        self.assertEqual(breakdown["active_worker_leases"], 0)
        self.assertEqual(breakdown["in_flight_models"], ())

        budget = build_account_budget(snap, in_flight_meta=classified.get("pro01"))
        self.assertEqual(budget.worker_leases, 0)

    def test_grace_window_protects_critic_meta_audit_and_brain_on_turn_completed(self):
        self.assertGreaterEqual(CONTROL_RECLAIM_GRACE_SEC, 180)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            pro_leases = state["leases"].setdefault("pro01", {})
            active_tasks = []
            fresh_ids = []
            aged_ids = []
            for role in ("critic", "meta_audit", "brain"):
                lid_fresh = f"ls_fresh_{role}"
                rec_fresh = store.create_task({
                    "account": "pro01",
                    "lease_id": lid_fresh,
                    "model": "neon",
                    "role": role,
                    "status": "ACTIVE",
                    "turn_completed_at": _iso_ago(60),
                    "last_activity_at": _iso_ago(60),
                })
                pro_leases[lid_fresh] = {
                    "lease_id": lid_fresh,
                    "status": "TURN_COMPLETED",
                    "turn_completed_at": _iso_ago(60),
                }
                active_tasks.append({
                    "task_id": rec_fresh["task_id"],
                    "account": "pro01",
                    "model": "neon",
                    "status": "TURN_COMPLETED",
                })
                fresh_ids.append(rec_fresh["task_id"])

                lid_aged = f"ls_aged_{role}"
                rec_aged = store.create_task({
                    "account": "pro01",
                    "lease_id": lid_aged,
                    "model": "neon",
                    "role": role,
                    "status": "ACTIVE",
                    "turn_completed_at": _iso_ago(240),
                    "last_activity_at": _iso_ago(240),
                })
                pro_leases[lid_aged] = {
                    "lease_id": lid_aged,
                    "status": "TURN_COMPLETED",
                    "turn_completed_at": _iso_ago(240),
                }
                active_tasks.append({
                    "task_id": rec_aged["task_id"],
                    "account": "pro01",
                    "model": "neon",
                    "status": "TURN_COMPLETED",
                })
                aged_ids.append(rec_aged["task_id"])

            reclaimed, _anomalies = _reclaim_control_and_audit_halted_leases(
                store, active_tasks, set(), factory
            )
            for tid in fresh_ids:
                self.assertNotIn(tid, reclaimed)
                self.assertEqual(store.get_task(tid)["status"], "ACTIVE")
            for tid in aged_ids:
                self.assertIn(tid, reclaimed)
                self.assertEqual(store.get_task(tid)["status"], "RELEASED")


if __name__ == "__main__":
    unittest.main()
