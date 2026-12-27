import datetime
import pathlib
import tempfile
import unittest

from task.lifecycle import cmd_prune
from task.worker_prompt import _build_worker_prompt
from tests.test_dispatcher import _setup_sandbox_root


def _iso_ago(seconds: float) -> str:
    ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Norn46PruneGraceWindowTest(unittest.TestCase):
    def test_cmd_prune_honors_control_grace_window_and_reclaims_expired_or_tainted(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            pro_leases = state["leases"].setdefault("pro01", {})

            protected_ids = []
            reclaim_ids = []

            for role in ("critic", "meta_audit", "brain", "brain:l3"):
                role_key = role.replace(":", "_")
                # Fresh TURN_COMPLETED within 180s grace window -> MUST NOT be pruned
                lid_fresh = f"ls_fresh_{role_key}"
                rec_fresh = store.create_task({
                    "account": "pro01",
                    "lease_id": lid_fresh,
                    "model": "neon",
                    "role": role,
                    "auto_release": True,
                    "status": "ACTIVE",
                    "turn_completed_at": _iso_ago(60),
                    "last_activity_at": _iso_ago(60),
                })
                pro_leases[lid_fresh] = {
                    "lease_id": lid_fresh,
                    "status": "TURN_COMPLETED",
                    "turn_completed_at": _iso_ago(60),
                    "is_generating": False,
                    "has_pending_card": False,
                    "active_streams": 0,
                }
                protected_ids.append(rec_fresh["task_id"])

                # Aged TURN_COMPLETED past 180s grace window -> MUST be pruned
                lid_aged = f"ls_aged_{role_key}"
                rec_aged = store.create_task({
                    "account": "pro01",
                    "lease_id": lid_aged,
                    "model": "neon",
                    "role": role,
                    "auto_release": True,
                    "status": "ACTIVE",
                    "turn_completed_at": _iso_ago(240),
                    "last_activity_at": _iso_ago(240),
                })
                pro_leases[lid_aged] = {
                    "lease_id": lid_aged,
                    "status": "TURN_COMPLETED",
                    "turn_completed_at": _iso_ago(240),
                    "is_generating": False,
                    "has_pending_card": False,
                    "active_streams": 0,
                }
                reclaim_ids.append(rec_aged["task_id"])

                # Fresh POLICY_TAINTED (even 10s ago) -> MUST be pruned immediately
                lid_pt = f"ls_pt_{role_key}"
                rec_pt = store.create_task({
                    "account": "pro01",
                    "lease_id": lid_pt,
                    "model": "neon",
                    "role": role,
                    "auto_release": True,
                    "status": "ACTIVE",
                    "turn_completed_at": _iso_ago(10),
                    "last_activity_at": _iso_ago(10),
                })
                pro_leases[lid_pt] = {
                    "lease_id": lid_pt,
                    "status": "POLICY_TAINTED",
                    "turn_completed_at": _iso_ago(10),
                    "is_generating": False,
                    "has_pending_card": False,
                    "active_streams": 0,
                }
                reclaim_ids.append(rec_pt["task_id"])

            # Non-grace control role (quota_harvester) on fresh TURN_COMPLETED -> MUST be pruned
            rec_qh = store.create_task({
                "account": "pro01",
                "lease_id": "ls_qh",
                "model": "helium",
                "role": "quota_harvester",
                "auto_release": True,
                "status": "ACTIVE",
                "turn_completed_at": _iso_ago(20),
            })
            pro_leases["ls_qh"] = {
                "lease_id": "ls_qh",
                "status": "TURN_COMPLETED",
                "turn_completed_at": _iso_ago(20),
                "is_generating": False,
                "has_pending_card": False,
                "active_streams": 0,
            }
            reclaim_ids.append(rec_qh["task_id"])

            # Safety guard: POLICY_TAINTED still generating -> MUST NOT be pruned
            rec_gen = store.create_task({
                "account": "pro01",
                "lease_id": "ls_pt_gen",
                "model": "neon",
                "role": "critic",
                "auto_release": True,
                "status": "ACTIVE",
                "turn_completed_at": _iso_ago(10),
            })
            pro_leases["ls_pt_gen"] = {
                "lease_id": "ls_pt_gen",
                "status": "POLICY_TAINTED",
                "turn_completed_at": _iso_ago(10),
                "is_generating": True,
                "has_pending_card": False,
                "active_streams": 0,
            }
            protected_ids.append(rec_gen["task_id"])

            res = cmd_prune(store, client_factory=factory)
            self.assertTrue(res["ok"])
            reclaimed_set = set(res["reclaimed_ids"])
            for tid in protected_ids:
                self.assertNotIn(tid, reclaimed_set, f"Protected lease {tid} was prematurely pruned")
                self.assertEqual(store.get_task(tid)["status"], "ACTIVE")
            for tid in reclaim_ids:
                self.assertIn(tid, reclaimed_set, f"Eligible lease {tid} was not pruned")
                self.assertEqual(store.get_task(tid)["status"], "RELEASED")


class Norn46WorkerPromptExplorePromoteSkipTest(unittest.TestCase):
    def test_skips_explore_then_promote_on_ci_fix_and_repair_prompts(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ci_fix_mission = {
                "id": "CI-FIX-SANDBOX-DEVD-A1B2C3D",
                "title": "Fix CI failure on sandbox-devd (a1b2c3d)",
                "repo": str(root),
                "model": "neon",
                "objective": "Fix GitHub Actions CI FAILURE on sandbox-devd.",
                "done_criteria": "Tests pass.",
            }
            ci_prompt = _build_worker_prompt(ci_fix_mission, root)
            self.assertNotIn("[Explore-then-Promote]", ci_prompt)

            repair_mission = {
                "id": "NORN-99",
                "title": "Fix integration conflict",
                "repo": str(root),
                "model": "neon",
                "objective": "Resolve merge conflict in task/lifecycle.py.",
                "done_criteria": "Tests pass.",
                "repair_context": {
                    "round": 1,
                    "max_rounds": 2,
                    "instructions": "Rebase cleanly onto main.",
                },
            }
            repair_prompt = _build_worker_prompt(repair_mission, root)
            self.assertIn("[Integration Repair Round 1/2:", repair_prompt)
            self.assertNotIn("[Explore-then-Promote]", repair_prompt)

            normal_mission = {
                "id": "NORN-99",
                "title": "Normal standalone code mission",
                "repo": str(root),
                "model": "neon",
                "objective": "Implement feature X.",
                "done_criteria": "Tests pass.",
            }
            normal_prompt = _build_worker_prompt(normal_mission, root)
            self.assertIn("[Explore-then-Promote]", normal_prompt)


if __name__ == "__main__":
    unittest.main()
