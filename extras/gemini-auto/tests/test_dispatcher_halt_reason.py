import unittest

from task.dispatcher import DispatcherConfig, _transition_non_running_mission


class _DummyStore:
    def __init__(self):
        self.root = None


class DispatcherHaltReasonTest(unittest.TestCase):
    def test_max_attempts_overwrites_stale_captcha_halt_reason(self):
        mission = {
            "id": "XFLOW-TEST-01",
            "status": "IN_PROGRESS",
            "attempts": 3,
            "max_attempts": 3,
            "last_halt_reason": "captcha_challenge",
        }
        res = _transition_non_running_mission(
            _DummyStore(),
            mission,
            ("XFLOW-TEST-01", "t_1", "TURN_COMPLETED", ""),
            DispatcherConfig(dry_run=True),
            lambda *_a, **_kw: None,
        )
        self.assertEqual(res["to"], "PARKED_NEEDS_DECISION")
        self.assertEqual(mission["last_halt_reason"], "max_attempts_exhausted:TURN_COMPLETED")
        self.assertIn("XFLOW-TEST-01", str(mission.get("failure_digest") or ""))

    def test_retry_pending_clears_stale_halt_reason(self):
        mission = {
            "id": "BA-TEST-01",
            "status": "IN_PROGRESS",
            "attempts": 1,
            "max_attempts": 3,
            "last_halt_reason": "captcha_challenge",
        }
        res = _transition_non_running_mission(
            _DummyStore(),
            mission,
            ("BA-TEST-01", "t_2", "RELEASED", ""),
            DispatcherConfig(dry_run=True),
            lambda *_a, **_kw: None,
        )
        self.assertEqual(res["to"], "PENDING")
        self.assertNotIn("last_halt_reason", mission)


if __name__ == "__main__":
    unittest.main()
