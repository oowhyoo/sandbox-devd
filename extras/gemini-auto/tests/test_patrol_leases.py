import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXPECTED_EXPORTS = (
    "_CONTROL_ROLE_TITLES",
    "_read_json_dict",
    "_live_lease_ids_by_account",
    "_control_role_of_task",
    "_resolve_role_current_id",
    "_current_control_ids",
    "_release_halted_task",
    "_halted_lease_anomaly",
    "_is_superseded_control",
    "_should_reclaim_completed_control",
    "_reclaim_completed_control_leases",
    "_is_halted_with_live_lease",
    "_audit_halted_leases",
    "_reclaim_control_and_audit_halted_leases",
)


class TestPatrolLeasesExtraction(unittest.TestCase):
    def test_patrol_reexports_patrol_leases_helpers(self):
        from task import patrol, patrol_leases

        for name in EXPECTED_EXPORTS:
            self.assertTrue(hasattr(patrol_leases, name), f"missing {name} in patrol_leases")
            self.assertIs(getattr(patrol, name), getattr(patrol_leases, name), f"re-export mismatch for {name}")


if __name__ == "__main__":
    unittest.main()
