import pathlib
import tempfile
import unittest

from app.diag_store import append_diag
from task.approval_health import (
    APPROVAL_QUEUE_SENTINEL_KINDS,
    CARD_SKIPPED_ALERT_THRESHOLD,
    STAGGER_COOLDOWN_ALERT_THRESHOLD,
    collect_approval_diag_anomalies,
    detect_approval_queue_findings,
    detect_unmounted_flagged_chats,
)
from task.meta_audit import _sentinel_reactive_trigger
from task.patrol import _collect_diag_health
from task.sentinel import evaluate_l05_sentinel


class UnmountedFlaggedChatTests(unittest.TestCase):
    def test_detects_unmounted_priority2_chat_and_ignores_priority1(self):
        st_doc = {
            "sidebar_hot": [
                {"url": "https://gemini.google.com/app/aaaa1111bbbb2222", "label": "Flagged Unmounted", "priority": 2, "icons": ["flag"]},
                {"url": "https://gemini.google.com/app/cccc3333dddd4444", "label": "Thinking Unmounted", "priority": 1, "icons": ["progress_activity"]},
            ],
            "tabs": [
                {"url": "https://gemini.google.com/app", "role": "PASSIVE"},
            ],
        }
        anoms = detect_unmounted_flagged_chats("acct1", st_doc)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["account"], "acct1")
        self.assertEqual(anoms[0]["kind"], "unmounted_flagged_chat")
        self.assertEqual(anoms[0]["count"], 1)
        self.assertEqual(anoms[0]["chat_ids"], ["aaaa1111bbbb2222"])

    def test_normalizes_chat_id_url_and_intended_url(self):
        st_doc = {
            "sidebar_hot": [
                {"chat_id": "AAAA1111BBBB2222", "url": "https://gemini.google.com/app/aaaa1111bbbb2222?hl=en#top", "priority": 2},
                {"url": "https://gemini.google.com/app/eeee5555ffff6666/", "priority": 2},
            ],
            "tabs": [
                {"url": "https://gemini.google.com/app/aaaa1111bbbb2222", "role": "PASSIVE"},
                {"url": "https://gemini.google.com/app", "intended_url": "https://gemini.google.com/app/eeee5555ffff6666", "role": "PASSIVE"},
            ],
        }
        self.assertEqual(detect_unmounted_flagged_chats("acct1", st_doc), [])

    def test_deduplicates_duplicate_sidebar_hot_entries(self):
        st_doc = {
            "sidebar_hot": [
                {"url": "https://gemini.google.com/app/deadbeef00001111", "priority": 2},
                {"chat_id": "deadbeef00001111", "priority": 3},
            ],
            "tabs": [],
        }
        anoms = detect_unmounted_flagged_chats("acct2", st_doc)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["count"], 1)
        self.assertEqual(anoms[0]["chat_ids"], ["deadbeef00001111"])


class ApprovalDiagAggregationTests(unittest.TestCase):
    def test_pool_full_no_victim_triggers_at_one(self):
        rows = [{"kind": "pool_open_blocked", "reason": "pool_full_no_victim", "chat_id": "abc12345"}]
        anoms = collect_approval_diag_anomalies("acct1", rows, window_sec=3600)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "pool_open_blocked")
        self.assertEqual(anoms[0]["pool_full_no_victim"], 1)
        self.assertEqual(anoms[0]["stagger_cooldown"], 0)

    def test_stagger_cooldown_requires_threshold_and_ignores_bounce_cooled(self):
        below = [{"kind": "pool_open_blocked", "reason": "stagger_cooldown"} for _ in range(STAGGER_COOLDOWN_ALERT_THRESHOLD - 1)]
        below.append({"kind": "pool_open_blocked", "reason": "bounce_cooled"})
        self.assertEqual(collect_approval_diag_anomalies("acct1", below, window_sec=3600), [])

        at_thresh = [{"kind": "pool_open_blocked", "reason": "stagger_cooldown"} for _ in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)]
        anoms = collect_approval_diag_anomalies("acct1", at_thresh, window_sec=3600)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "pool_open_blocked")
        self.assertEqual(anoms[0]["stagger_cooldown"], STAGGER_COOLDOWN_ALERT_THRESHOLD)

    def test_card_skipped_requires_sustained_spike(self):
        below = [{"kind": "card_skipped", "reason": "button_disabled"} for _ in range(CARD_SKIPPED_ALERT_THRESHOLD - 1)]
        self.assertEqual(collect_approval_diag_anomalies("acct1", below, window_sec=3600), [])

        at_thresh = [{"kind": "card_skipped", "reason": "button_disabled"} for _ in range(CARD_SKIPPED_ALERT_THRESHOLD)]
        anoms = collect_approval_diag_anomalies("acct1", at_thresh, window_sec=3600)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "card_skipped")
        self.assertEqual(anoms[0]["count"], CARD_SKIPPED_ALERT_THRESHOLD)

    def test_patrol_collect_diag_health_surfaces_pool_open_blocked_and_card_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            append_diag(state_dir, "pool_open_blocked", "warn", {"reason": "pool_full_no_victim", "chat_id": "chat0001"}, now=now_ts - 10)
            for idx in range(CARD_SKIPPED_ALERT_THRESHOLD):
                append_diag(state_dir, "card_skipped", "warn", {"reason": "button_disabled", "chat_id": f"chat{idx:04d}"}, now=now_ts - 20 - idx)
            anoms = _collect_diag_health("acct1", state_dir, now_ts)
            kinds = {a["kind"] for a in anoms}
            self.assertIn("pool_open_blocked", kinds)
            self.assertIn("card_skipped", kinds)


class ApprovalSentinelEscalationTests(unittest.TestCase):
    def test_all_four_approval_queue_anomalies_trigger_l05_sentinel_and_l3(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            for kind in sorted(APPROVAL_QUEUE_SENTINEL_KINDS):
                with self.subTest(kind=kind):
                    anom = {"account": "acct1", "kind": kind, "count": 2, "window_sec": 3600}
                    res = evaluate_l05_sentinel(
                        root,
                        {
                            "snaps": [],
                            "acct_quota": {},
                            "health_anomalies": [anom],
                            "tasks": [],
                            "missions": [],
                            "recent_rows": [],
                            "runnable_demand": 0,
                        },
                    )
                    self.assertTrue(res["triggered"], f"Expected sentinel triggered for {kind}")
                    self.assertIn(kind, res["reasons"])
                    self.assertEqual(res["trigger_reason"], f"l05_sentinel:{kind}")
                    self.assertEqual(_sentinel_reactive_trigger(None, res), f"l05_sentinel:{kind}")

    def test_unrelated_anomalies_do_not_trigger_approval_sentinel(self):
        findings = detect_approval_queue_findings([
            {"account": "acct1", "kind": "orphan_passive_app_tab", "count": 2},
            {"account": "acct1", "kind": "card_skipped", "count": 5},
        ])
        self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
