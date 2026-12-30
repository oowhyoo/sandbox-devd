import datetime
import unittest

from task.lifecycle import _is_idle_completed


def _iso_from_ts(ts: float) -> str:
    return (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class TestIdleCompletedOverrideCap(unittest.TestCase):
    def _make_pair(self, now_ts: float, idle_age_sec: int, task_idle_sec=None, lease_idle_sec=None):
        completed_iso = _iso_from_ts(now_ts - idle_age_sec)
        lease = {
            "status": "TURN_COMPLETED",
            "turn_completed_at": completed_iso,
            "is_generating": False,
            "has_pending_card": False,
            "active_streams": 0,
        }
        task = {
            "role": "worker",
            "turn_completed_at": completed_iso,
            "last_activity_at": completed_iso,
        }
        if task_idle_sec is not None:
            task["idle_timeout_sec"] = task_idle_sec
        if lease_idle_sec is not None:
            lease["idle_timeout_sec"] = lease_idle_sec
        return lease, task

    def test_shorter_task_idle_is_not_extended_by_override(self):
        now_ts = 1_800_000_000.0
        # 30m task (1800s) under --idle 90m (5400s): not pruned at 29m, pruned past 30m
        lease_under, task_under = self._make_pair(now_ts, idle_age_sec=1740, task_idle_sec=1800)
        self.assertFalse(_is_idle_completed(lease_under, task_under, 5400, now_ts, recent_devd_sid_ts={}))

        lease_over, task_over = self._make_pair(now_ts, idle_age_sec=1860, task_idle_sec=1800)
        self.assertTrue(_is_idle_completed(lease_over, task_over, 5400, now_ts, recent_devd_sid_ts={}))

        # Same when idle_timeout_sec lives only on lease
        lease_only, task_only = self._make_pair(now_ts, idle_age_sec=1860, lease_idle_sec=1800)
        self.assertTrue(_is_idle_completed(lease_only, task_only, 5400, now_ts, recent_devd_sid_ts={}))

    def test_longer_task_idle_is_capped_at_override(self):
        now_ts = 1_800_000_000.0
        # 120m task (7200s) under --idle 90m (5400s): not pruned at 89m, pruned past 90m
        lease_under, task_under = self._make_pair(now_ts, idle_age_sec=5340, task_idle_sec=7200)
        self.assertFalse(_is_idle_completed(lease_under, task_under, 5400, now_ts, recent_devd_sid_ts={}))

        lease_over, task_over = self._make_pair(now_ts, idle_age_sec=5460, task_idle_sec=7200)
        self.assertTrue(_is_idle_completed(lease_over, task_over, 5400, now_ts, recent_devd_sid_ts={}))

    def test_unset_override_or_task_idle_preserves_existing_behavior(self):
        now_ts = 1_800_000_000.0
        # override_sec=0 uses task idle_timeout_sec (1800s)
        l1, t1 = self._make_pair(now_ts, idle_age_sec=1740, task_idle_sec=1800)
        self.assertFalse(_is_idle_completed(l1, t1, 0, now_ts, recent_devd_sid_ts={}))
        l2, t2 = self._make_pair(now_ts, idle_age_sec=1860, task_idle_sec=1800)
        self.assertTrue(_is_idle_completed(l2, t2, 0, now_ts, recent_devd_sid_ts={}))

        # task_idle_sec unset/0 uses override_sec (5400s)
        l3, t3 = self._make_pair(now_ts, idle_age_sec=1860, task_idle_sec=0)
        self.assertFalse(_is_idle_completed(l3, t3, 5400, now_ts, recent_devd_sid_ts={}))
        l4, t4 = self._make_pair(now_ts, idle_age_sec=5460, task_idle_sec=0)
        self.assertTrue(_is_idle_completed(l4, t4, 5400, now_ts, recent_devd_sid_ts={}))

        # both unset/0 falls back to DEFAULT_IDLE_SPEC (600s)
        l5, t5 = self._make_pair(now_ts, idle_age_sec=540)
        self.assertFalse(_is_idle_completed(l5, t5, 0, now_ts, recent_devd_sid_ts={}))
        l6, t6 = self._make_pair(now_ts, idle_age_sec=660)
        self.assertTrue(_is_idle_completed(l6, t6, 0, now_ts, recent_devd_sid_ts={}))


if __name__ == "__main__":
    unittest.main()
