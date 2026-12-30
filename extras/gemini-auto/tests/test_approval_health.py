import pathlib
import tempfile
import unittest

from app.diag_store import append_diag
from task.approval_health import (
    APPROVAL_QUEUE_SENTINEL_KINDS,
    CARD_SKIPPED_ALERT_THRESHOLD,
    STAGGER_COOLDOWN_ALERT_THRESHOLD,
    STAGGER_COOLDOWN_RECENCY_SEC,
    UNMOUNTED_FLAGGED_CONFIRM_WINDOW_SEC,
    UNMOUNTED_FLAGGED_GRACE_SEC,
    collect_active_chat_ids,
    collect_approval_diag_anomalies,
    confirm_unmounted_flagged_chats,
    detect_approval_queue_findings,
    detect_unmounted_flagged_chats,
    is_active_stale_flag_diag,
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

    def test_suppresses_within_startup_grace_window(self):
        now_ts = 1_700_000_000.0
        self.assertEqual(UNMOUNTED_FLAGGED_GRACE_SEC, 45)
        for age_sec in (0.0, 13.0, UNMOUNTED_FLAGGED_GRACE_SEC - 0.1):
            st_doc = {
                "started_at": now_ts - age_sec,
                "sidebar_hot": [{"chat_id": "ea9937614884af7b", "priority": 2}],
                "tabs": [{"url": "https://gemini.google.com/app", "role": "PASSIVE"}],
            }
            self.assertEqual(detect_unmounted_flagged_chats("pro01", st_doc, now_ts=now_ts), [])

    def test_detects_after_startup_grace_window(self):
        now_ts = 1_700_000_000.0
        for age_sec in (UNMOUNTED_FLAGGED_GRACE_SEC, 60.0):
            st_doc = {
                "started_at": now_ts - age_sec,
                "sidebar_hot": [{"chat_id": "ea9937614884af7b", "priority": 2}],
                "tabs": [{"url": "https://gemini.google.com/app", "role": "PASSIVE"}],
            }
            anoms = detect_unmounted_flagged_chats("pro01", st_doc, now_ts=now_ts)
            self.assertEqual(len(anoms), 1)
            self.assertEqual(anoms[0]["chat_ids"], ["ea9937614884af7b"])

    def test_preserves_detection_when_started_at_or_now_ts_missing(self):
        now_ts = 1_700_000_000.0
        base = {
            "sidebar_hot": [{"chat_id": "ea9937614884af7b", "priority": 2}],
            "tabs": [],
        }
        for st_doc, ts_arg in (
            (dict(base), now_ts),
            ({**base, "started_at": None}, now_ts),
            ({**base, "started_at": "invalid"}, now_ts),
            ({**base, "started_at": True}, now_ts),
            ({**base, "started_at": now_ts - 5}, None),
        ):
            anoms = detect_unmounted_flagged_chats("pro01", st_doc, now_ts=ts_arg)
            self.assertEqual(len(anoms), 1)
            self.assertEqual(anoms[0]["kind"], "unmounted_flagged_chat")

    def test_confirm_requires_two_consecutive_ticks_within_600s(self):
        self.assertEqual(UNMOUNTED_FLAGGED_CONFIRM_WINDOW_SEC, 600)
        t0 = 1_700_000_000.0
        st_unmounted = {
            "sidebar_hot": [{"chat_id": "1b155b0105deeac1", "priority": 2}],
            "tabs": [{"url": "https://gemini.google.com/app", "role": "PASSIVE"}],
        }
        other = {"account": "ultra", "kind": "ws_disconnected", "count": 1, "window_sec": 0}
        raw1 = detect_unmounted_flagged_chats("ultra", st_unmounted, now_ts=t0) + [other]

        # Tick 1: tracked as candidate, not escalated; unrelated anomalies pass through
        conf1, cands1 = confirm_unmounted_flagged_chats(raw1, {}, now_ts=t0)
        self.assertEqual(conf1, [other])
        self.assertEqual(cands1, {"ultra": {"1b155b0105deeac1": t0}})

        # Tick 2 within 600s: still unmounted+flagged -> confirmed and wakes sentinel
        t2 = t0 + 180.0
        raw2 = detect_unmounted_flagged_chats("ultra", st_unmounted, now_ts=t2)
        conf2, cands2 = confirm_unmounted_flagged_chats(raw2, cands1, now_ts=t2)
        self.assertEqual(len(conf2), 1)
        self.assertEqual(conf2[0]["account"], "ultra")
        self.assertEqual(conf2[0]["kind"], "unmounted_flagged_chat")
        self.assertEqual(conf2[0]["chat_ids"], ["1b155b0105deeac1"])
        self.assertEqual(cands2, {"ultra": {"1b155b0105deeac1": t2}})

        # Tick 3 mounted: clears cleanly
        t3 = t2 + 120.0
        conf3, cands3 = confirm_unmounted_flagged_chats([], cands2, now_ts=t3)
        self.assertEqual(conf3, [])
        self.assertEqual(cands3, {})

        # Re-appearing after clearing requires another 2 consecutive ticks
        t4 = t3 + 60.0
        raw4 = detect_unmounted_flagged_chats("ultra", st_unmounted, now_ts=t4)
        conf4, cands4 = confirm_unmounted_flagged_chats(raw4, cands3, now_ts=t4)
        self.assertEqual(conf4, [])
        self.assertEqual(cands4, {"ultra": {"1b155b0105deeac1": t4}})

    def test_confirm_rejects_stale_candidate_over_600s(self):
        t0 = 1_700_000_000.0
        raw = [{"account": "ultra", "kind": "unmounted_flagged_chat", "count": 1, "chat_ids": ["1b155b0105deeac1"], "window_sec": 0}]
        conf, cands = confirm_unmounted_flagged_chats(raw, {"ultra": {"1b155b0105deeac1": t0}}, now_ts=t0 + 601.0)
        self.assertEqual(conf, [])
        self.assertEqual(cands, {"ultra": {"1b155b0105deeac1": t0 + 601.0}})


class StaleFlagDiagFilterTests(unittest.TestCase):
    def test_active_only_when_chat_still_flagged_priority2_in_sidebar_hot(self):
        rec_by_id = {"kind": "stale_flag_orphaned_card", "chat_id": "AAAA1111BBBB2222"}
        rec_by_url = {"kind": "stale_flag_orphaned_card", "url": "https://gemini.google.com/app/aaaa1111bbbb2222?hl=en"}
        flagged = {"sidebar_hot": [{"url": "https://gemini.google.com/app/aaaa1111bbbb2222", "priority": 2}]}
        demoted = {"sidebar_hot": [{"chat_id": "aaaa1111bbbb2222", "priority": 1}]}
        cleared = {"sidebar_hot": []}

        self.assertTrue(is_active_stale_flag_diag(rec_by_id, flagged))
        self.assertTrue(is_active_stale_flag_diag(rec_by_url, flagged))
        self.assertFalse(is_active_stale_flag_diag(rec_by_id, demoted))
        self.assertFalse(is_active_stale_flag_diag(rec_by_url, cleared))

    def test_fails_open_when_sidebar_hot_missing_or_rec_lacks_key(self):
        rec = {"kind": "stale_flag_orphaned_card", "chat_id": "aaaa1111bbbb2222"}
        self.assertTrue(is_active_stale_flag_diag(rec, None))
        self.assertTrue(is_active_stale_flag_diag(rec, {}))
        self.assertTrue(is_active_stale_flag_diag(rec, {"sidebar_hot": None}))
        self.assertTrue(is_active_stale_flag_diag({"kind": "stale_flag_orphaned_card"}, {"sidebar_hot": []}))

    def test_patrol_collect_diag_health_filters_resolved_stale_flag_and_keeps_active(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            append_diag(state_dir, "stale_flag_orphaned_card", "warn", {"chat_id": "aaaa1111bbbb2222"}, now=now_ts - 60)

            cleared_anoms = _collect_diag_health("acct1", state_dir, now_ts, st_doc={"sidebar_hot": []})
            self.assertNotIn("stale_flag_orphaned_card", {a["kind"] for a in cleared_anoms})

            active_doc = {"sidebar_hot": [{"chat_id": "aaaa1111bbbb2222", "priority": 2}]}
            active_anoms = _collect_diag_health("acct1", state_dir, now_ts, st_doc=active_doc)
            self.assertIn("stale_flag_orphaned_card", {a["kind"] for a in active_anoms})

    def test_active_chat_ids_scopes_stale_flag_and_preserves_fail_open(self):
        rec = {"kind": "stale_flag_orphaned_card", "chat_id": "AAAA1111BBBB2222"}
        flagged = {"sidebar_hot": [{"chat_id": "aaaa1111bbbb2222", "priority": 2}]}

        self.assertTrue(is_active_stale_flag_diag(rec, flagged))
        self.assertTrue(is_active_stale_flag_diag(rec, flagged, active_chat_ids=None))
        self.assertFalse(is_active_stale_flag_diag(rec, flagged, active_chat_ids=set()))
        self.assertFalse(is_active_stale_flag_diag(rec, flagged, active_chat_ids={"other1234567890"}))
        self.assertTrue(is_active_stale_flag_diag(rec, flagged, active_chat_ids={"aaaa1111bbbb2222"}))
        self.assertTrue(is_active_stale_flag_diag(rec, flagged, active_chat_ids={"https://gemini.google.com/app/AAAA1111BBBB2222"}))

    def test_collect_active_chat_ids_includes_active_tasks_and_leased_tabs(self):
        st_doc = {
            "tabs": [
                {"role": "LEASED", "url": "https://gemini.google.com/app/leased11112222"},
                {"role": "PASSIVE", "lease_id": "lease-9", "intended_url": "https://gemini.google.com/app/leased33334444"},
                {"role": "PASSIVE", "url": "https://gemini.google.com/app/human55556666"},
            ],
        }
        task_index = {
            "by_url": {
                ("acct1", "https://gemini.google.com/app/active77778888"): {"status": "ACTIVE", "chat_url": "https://gemini.google.com/app/active77778888"},
                ("acct1", "https://gemini.google.com/app/done99990000"): {"status": "RELEASED", "chat_url": "https://gemini.google.com/app/done99990000"},
                ("acct2", "https://gemini.google.com/app/otheracct12345"): {"status": "ACTIVE", "chat_url": "https://gemini.google.com/app/otheracct12345"},
            },
        }
        active = collect_active_chat_ids("acct1", st_doc, task_index)
        self.assertEqual(active, {"leased11112222", "leased33334444", "active77778888"})

    def test_patrol_collect_diag_health_scopes_stale_flag_with_active_chat_ids(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            append_diag(state_dir, "stale_flag_orphaned_card", "warn", {"chat_id": "passive11112222"}, now=now_ts - 60)
            active_doc = {"sidebar_hot": [{"chat_id": "passive11112222", "priority": 2}]}

            suppressed = _collect_diag_health("acct1", state_dir, now_ts, st_doc=active_doc, active_chat_ids={"leased99998888"})
            self.assertNotIn("stale_flag_orphaned_card", {a["kind"] for a in suppressed})

            kept = _collect_diag_health("acct1", state_dir, now_ts, st_doc=active_doc, active_chat_ids={"passive11112222"})
            self.assertIn("stale_flag_orphaned_card", {a["kind"] for a in kept})

    def test_collect_active_chat_ids_excludes_turn_completed_non_generating_and_keeps_running(self):
        st_doc = {
            "tabs": [
                {"role": "LEASED", "url": "https://gemini.google.com/app/donegrace11112222"},
                {"role": "LEASED", "url": "https://gemini.google.com/app/running11112222"},
                {"role": "LEASED", "url": "https://gemini.google.com/app/donegen11112222"},
            ],
        }
        task_index = {
            "by_url": {
                ("acct1", "https://gemini.google.com/app/donegrace11112222"): {
                    "task_id": "t_41198c",
                    "status": "ACTIVE",
                    "lease_status": "TURN_COMPLETED",
                    "is_generating": False,
                    "chat_url": "https://gemini.google.com/app/donegrace11112222",
                },
                ("acct1", "https://gemini.google.com/app/running11112222"): {
                    "task_id": "t_run001",
                    "status": "ACTIVE",
                    "lease_status": "RUNNING",
                    "is_generating": True,
                    "chat_url": "https://gemini.google.com/app/running11112222",
                },
                ("acct1", "https://gemini.google.com/app/donegen11112222"): {
                    "task_id": "t_gen001",
                    "status": "ACTIVE",
                    "lease_status": "TURN_COMPLETED",
                    "is_generating": True,
                    "chat_url": "https://gemini.google.com/app/donegen11112222",
                },
            },
        }
        active = collect_active_chat_ids("acct1", st_doc, task_index)
        self.assertEqual(active, {"running11112222", "donegen11112222"})

    def test_stale_flag_diag_suppresses_turn_completed_and_keeps_running(self):
        flagged = {"sidebar_hot": [{"chat_id": "aaaa1111bbbb2222", "priority": 2}]}
        running_rec = {"kind": "stale_flag_orphaned_card", "chat_id": "aaaa1111bbbb2222", "lease_status": "RUNNING"}
        done_rec = {"kind": "stale_flag_orphaned_card", "chat_id": "aaaa1111bbbb2222", "lease_status": "TURN_COMPLETED", "is_generating": False}
        done_gen_rec = {"kind": "stale_flag_orphaned_card", "chat_id": "aaaa1111bbbb2222", "lease_status": "TURN_COMPLETED", "is_generating": True}

        self.assertTrue(is_active_stale_flag_diag(running_rec, flagged))
        self.assertFalse(is_active_stale_flag_diag(done_rec, flagged))
        self.assertTrue(is_active_stale_flag_diag(done_gen_rec, flagged))

    def test_patrol_collect_diag_health_suppresses_turn_completed_grace_lease(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            cid_done = "donegrace11112222"
            cid_run = "running11112222"
            append_diag(state_dir, "stale_flag_orphaned_card", "warn", {"chat_id": cid_done}, now=now_ts - 60)
            st_doc = {
                "sidebar_hot": [
                    {"chat_id": cid_done, "priority": 2},
                    {"chat_id": cid_run, "priority": 2},
                ],
                "tabs": [
                    {"role": "LEASED", "url": f"https://gemini.google.com/app/{cid_done}"},
                    {"role": "LEASED", "url": f"https://gemini.google.com/app/{cid_run}"},
                ],
            }
            task_index = {
                "by_url": {
                    ("acct1", f"https://gemini.google.com/app/{cid_done}"): {
                        "task_id": "t_41198c",
                        "status": "ACTIVE",
                        "lease_status": "TURN_COMPLETED",
                        "is_generating": False,
                        "chat_url": f"https://gemini.google.com/app/{cid_done}",
                    },
                    ("acct1", f"https://gemini.google.com/app/{cid_run}"): {
                        "task_id": "t_run001",
                        "status": "ACTIVE",
                        "lease_status": "RUNNING",
                        "chat_url": f"https://gemini.google.com/app/{cid_run}",
                    },
                },
            }
            active_ids = collect_active_chat_ids("acct1", st_doc, task_index)
            suppressed = _collect_diag_health("acct1", state_dir, now_ts, st_doc=st_doc, active_chat_ids=active_ids)
            self.assertNotIn("stale_flag_orphaned_card", {a["kind"] for a in suppressed})

            append_diag(state_dir, "stale_flag_orphaned_card", "warn", {"chat_id": cid_run}, now=now_ts - 30)
            kept = _collect_diag_health("acct1", state_dir, now_ts, st_doc=st_doc, active_chat_ids=active_ids)
            self.assertIn("stale_flag_orphaned_card", {a["kind"] for a in kept})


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

    def test_stagger_cooldown_bounded_to_900s_recency_window_when_now_ts_given(self):
        now_ts = 1_700_000_000.0
        self.assertEqual(STAGGER_COOLDOWN_RECENCY_SEC, 900)
        stale_burst = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "epoch": now_ts - 901 - i}
            for i in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)
        ]
        self.assertEqual(collect_approval_diag_anomalies("acct1", stale_burst, window_sec=3600, now_ts=now_ts), [])

        recent_burst = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "epoch": now_ts - 60 - i}
            for i in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)
        ]
        anoms = collect_approval_diag_anomalies("acct1", recent_burst, window_sec=3600, now_ts=now_ts)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "pool_open_blocked")
        self.assertEqual(anoms[0]["stagger_cooldown"], STAGGER_COOLDOWN_ALERT_THRESHOLD)

        stale_pool_full = [
            {"kind": "pool_open_blocked", "reason": "pool_full_no_victim", "epoch": now_ts - 1800},
        ]
        pf_anoms = collect_approval_diag_anomalies("acct1", stale_pool_full, window_sec=3600, now_ts=now_ts)
        self.assertEqual(len(pf_anoms), 1)
        self.assertEqual(pf_anoms[0]["pool_full_no_victim"], 1)

    def test_card_skipped_requires_sustained_spike(self):
        below = [{"kind": "card_skipped", "reason": "button_not_found"} for _ in range(CARD_SKIPPED_ALERT_THRESHOLD - 1)]
        self.assertEqual(collect_approval_diag_anomalies("acct1", below, window_sec=3600), [])

        at_thresh = [{"kind": "card_skipped", "reason": "button_not_found"} for _ in range(CARD_SKIPPED_ALERT_THRESHOLD)]
        anoms = collect_approval_diag_anomalies("acct1", at_thresh, window_sec=3600)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "card_skipped")
        self.assertEqual(anoms[0]["count"], CARD_SKIPPED_ALERT_THRESHOLD)

    def test_card_skipped_ignores_button_disabled_reason(self):
        disabled_rows = [
            {"kind": "card_skipped", "reason": "button_disabled"}
            for _ in range(CARD_SKIPPED_ALERT_THRESHOLD + 2)
        ] + [
            {"kind": "card_skipped", "reason": "already_clicked_button_disabled"},
        ]
        self.assertEqual(collect_approval_diag_anomalies("acct1", disabled_rows, window_sec=3600), [])

        mixed = disabled_rows + [
            {"kind": "card_skipped", "reason": "button_not_found"}
            for _ in range(CARD_SKIPPED_ALERT_THRESHOLD)
        ]
        anoms = collect_approval_diag_anomalies("acct1", mixed, window_sec=3600)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["kind"], "card_skipped")
        self.assertEqual(anoms[0]["count"], CARD_SKIPPED_ALERT_THRESHOLD)

    def test_patrol_collect_diag_health_surfaces_pool_open_blocked_and_card_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            append_diag(state_dir, "pool_open_blocked", "warn", {"reason": "pool_full_no_victim", "chat_id": "chat0001"}, now=now_ts - 10)
            for idx in range(CARD_SKIPPED_ALERT_THRESHOLD):
                append_diag(state_dir, "card_skipped", "warn", {"reason": "button_not_found", "chat_id": f"chat{idx:04d}"}, now=now_ts - 20 - idx)
            anoms = _collect_diag_health("acct1", state_dir, now_ts)
            kinds = {a["kind"] for a in anoms}
            self.assertIn("pool_open_blocked", kinds)
            self.assertIn("card_skipped", kinds)

    def test_patrol_collect_diag_health_ages_out_old_stagger_cooldown_burst(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            now_ts = 1_700_000_000.0
            for idx in range(STAGGER_COOLDOWN_ALERT_THRESHOLD):
                append_diag(state_dir, "pool_open_blocked", "warn", {"reason": "stagger_cooldown", "chat_id": f"chat{idx:04d}"}, now=now_ts - 1200 - idx)
            anoms = _collect_diag_health("acct1", state_dir, now_ts)
            self.assertNotIn("pool_open_blocked", {a["kind"] for a in anoms})

    def test_stagger_cooldown_filters_priority_below_2_when_present(self):
        now_ts = 1_700_000_000.0
        low_prio = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": p % 2, "epoch": now_ts - 10 - p}
            for p in range(STAGGER_COOLDOWN_ALERT_THRESHOLD + 2)
        ]
        self.assertEqual(collect_approval_diag_anomalies("acct1", low_prio, window_sec=3600, now_ts=now_ts), [])

        high_prio = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 2, "epoch": now_ts - 10 - i}
            for i in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)
        ]
        anoms = collect_approval_diag_anomalies("acct1", high_prio, window_sec=3600, now_ts=now_ts)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["stagger_cooldown"], STAGGER_COOLDOWN_ALERT_THRESHOLD)

        mixed_legacy = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 1, "epoch": now_ts - 10},
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "epoch": now_ts - 20},
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 2, "epoch": now_ts - 30},
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 3, "epoch": now_ts - 40},
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "epoch": now_ts - 50},
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "epoch": now_ts - 60},
        ]
        anoms_mixed = collect_approval_diag_anomalies("acct1", mixed_legacy, window_sec=3600, now_ts=now_ts)
        self.assertEqual(len(anoms_mixed), 1)
        self.assertEqual(anoms_mixed[0]["stagger_cooldown"], 5)

    def test_stagger_cooldown_deduplicates_same_second_bursts(self):
        base_sec = 1_700_000_000
        now_ts = float(base_sec + 30)
        same_sec_burst = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 2, "epoch": base_sec + 0.1 * i}
            for i in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)
        ]
        self.assertEqual(collect_approval_diag_anomalies("acct1", same_sec_burst, window_sec=3600, now_ts=now_ts), [])

        distinct_secs = [
            {"kind": "pool_open_blocked", "reason": "stagger_cooldown", "priority": 2, "epoch": base_sec + i + 0.2}
            for i in range(STAGGER_COOLDOWN_ALERT_THRESHOLD)
        ]
        anoms = collect_approval_diag_anomalies("acct1", distinct_secs, window_sec=3600, now_ts=now_ts)
        self.assertEqual(len(anoms), 1)
        self.assertEqual(anoms[0]["stagger_cooldown"], STAGGER_COOLDOWN_ALERT_THRESHOLD)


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
