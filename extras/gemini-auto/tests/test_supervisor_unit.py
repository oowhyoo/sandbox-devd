import json
import pathlib
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))
import cdp_client
import state_store
import http.client
import os
import socket
import time
from cdp_port import ActuationLock, TurnActuationSpec
from lease_rpc import DIFFICULTY_MODE_IDS, LeaseManager, LeaseRPCServer
from tab_pool import PoolConfig, SessionPool, is_captcha_url


class FakeBrowserPort:
    def __init__(self, targets=None):
        self.targets = list(targets or [])
        self.calls = []
        self._sid_seq = 0
        self._tid_seq = 0
        self.eval_results = {}
        self.trusted_click_ok = True

    def list_page_targets(self) -> list:
        return list(self.targets)

    def attach_target(self, target_id: str, boot_js: str) -> tuple:
        self._sid_seq += 1
        sid = f"s-{self._sid_seq}"
        self.calls.append(("attach_target", target_id, sid))
        return sid, f"boot-{self._sid_seq}"

    def detach_target(self, session_id: str) -> None:
        self.calls.append(("detach_target", session_id))

    def close_target(self, target_id: str) -> None:
        self.calls.append(("close_target", target_id))
        self.targets = [t for t in self.targets if t.get("targetId") != target_id]

    def set_active(self, session_id: str, active: bool) -> None:
        self.calls.append(("set_active", session_id, active))

    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str:
        self.calls.append(("update_boot_script", session_id, want_guard))
        return f"boot-{session_id}-{int(want_guard)}"

    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0):
        self.calls.append(("evaluate", session_id, expression[:40]))
        val = self.eval_results.get(session_id, "")
        return val(expression) if callable(val) else val

    def create_target(self, url: str) -> str:
        self._tid_seq += 1
        tid = f"t-new-{self._tid_seq}"
        self.calls.append(("create_target", url, tid))
        self.targets.append({"targetId": tid, "type": "page", "url": url, "title": ""})
        return tid

    def navigate(self, session_id: str, url: str) -> None:
        self.calls.append(("navigate", session_id, url))

    def reload(self, session_id: str) -> None:
        self.calls.append(("reload", session_id))

    def trusted_click(self, session_id: str, pid: str) -> bool:
        self.calls.append(("trusted_click", session_id, pid))
        return self.trusted_click_ok

    def actuate_lease_turn(self, spec: TurnActuationSpec) -> dict:
        self.calls.append(("actuate_lease_turn", spec.session_id, spec.mode_id, spec.hub_session_id, spec.is_new_tab, spec.interrupt, spec.prompt))
        chat_url = f"https://gemini.google.com/app/sw_{spec.session_id}" if spec.is_new_tab else ""
        return {"ok": True, "chat_url": chat_url, "baseline_mode_id": "797f3d0293f288ad", "selected_mode_id": spec.mode_id, "resp_count_before": 0}

    def stop_generation(self, session_id: str) -> bool:
        self.calls.append(("stop_generation", session_id))
        return True


class FakeSock:
    def __init__(self, data: bytes):
        self.data = bytearray(data)

    def recv(self, n: int) -> bytes:
        if not self.data:
            return b""
        out = bytes(self.data[:n])
        del self.data[:n]
        return out

    def sendall(self, _b: bytes):
        pass


def ws_frame(fin: bool, opcode: int, payload: bytes) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    return struct.pack("!BB", b1, len(payload)) + payload


class SessionPoolIntegrationTests(unittest.TestCase):
    ORIGIN = "https://gemini.google.com"
    HUB = "https://gemini.google.com/app"

    def _make_pool(self, targets, max_tabs=4, stagger=0.0, max_reloads=3):
        browser = FakeBrowserPort(targets)
        events = []
        cfg = PoolConfig(
            app_origin=self.ORIGIN, max_tabs=max_tabs, dead_stream_grace=15.0,
            remote_stall_sec=120.0, max_reloads_per_hour=max_reloads, hot_pin_sec=180.0, tab_open_stagger_sec=stagger,
        )
        pool = SessionPool(browser, cfg, lambda en: f"BOOT({en})", lambda k, **kw: events.append((k, kw)))
        return pool, browser, events

    def test_auth_required_login_guard_stale_worker_recovery(self):
        t0 = 1000.0
        pool, browser, _ = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": self.HUB},
            {"targetId": "t-w1", "type": "page", "url": f"{self.ORIGIN}/app/chat_a"},
        ], max_tabs=2)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "authRequired": True, "hasAppShell": False}, now=t0)
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/chat_a", "authRequired": True, "hasAppShell": False}, now=t0)
        self.assertEqual(pool.summary(t0)["auth_state"], "AUTH_REQUIRED")
        self.assertIsNone(pool.check_breakers(t0 + 10, 3600, 0, t0))
        self.assertEqual(pool.check_breakers(t0 + 30, 3600, 0, t0), "auth_required")

        pool.set_guard_mode("login", now=t0 + 31)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "authRequired": False, "hasAppShell": True, "sidebarLinks": [{"url": f"{self.ORIGIN}/app/chat_a", "priority": 1}]}, now=t0 + 35)
        self.assertEqual(pool.summary(t0 + 35)["auth_state"], "OK")

        pool.set_guard_mode("guard", now=t0 + 40)
        pool.tick(now=t0 + 41)
        navs = [c for c in browser.calls if c[0] == "navigate"]
        self.assertEqual(navs, [("navigate", "s-2", f"{self.ORIGIN}/app/chat_a")])

    def test_cold_first_lru_rotation_respects_hot_pinning_and_hub_authority(self):
        t0 = 2000.0
        pool, browser, _ = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": self.HUB},
            {"targetId": "t-hot", "type": "page", "url": f"{self.ORIGIN}/app/hot"},
            {"targetId": "t-cold", "type": "page", "url": f"{self.ORIGIN}/app/cold"},
            {"targetId": "t-keep", "type": "page", "url": f"{self.ORIGIN}/app/keep"},
        ], max_tabs=4)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {
            "type": "state", "url": self.HUB, "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/keep", "priority": 1}],
        }, now=t0 + 1)
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/hot", "hasAppShell": True, "respLen": 500, "sidebarLinks": [{"url": f"{self.ORIGIN}/app/stale"}]}, now=t0 + 5)
        pool.on_page_push("s-3", {"type": "state", "url": f"{self.ORIGIN}/app/cold", "hasAppShell": True, "respLen": 0}, now=t0 + 6)
        pool.on_page_push("s-4", {"type": "state", "url": f"{self.ORIGIN}/app/keep", "hasAppShell": True}, now=t0 + 7)
        pool.on_page_push("s-1", {
            "type": "state", "url": self.HUB, "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/fresh", "priority": 1}, {"url": f"{self.ORIGIN}/app/keep", "priority": 1}],
        }, now=t0 + 10)
        navs = [c for c in browser.calls if c[0] == "navigate"]
        self.assertEqual(navs, [("navigate", "s-3", f"{self.ORIGIN}/app/fresh")])

    def test_dead_stream_half_open_and_hourly_reload_budget(self):
        t0 = 3000.0
        pool, browser, _ = self._make_pool([{"targetId": "t-1", "type": "page", "url": f"{self.ORIGIN}/app/c1"}], max_tabs=2, max_reloads=2)
        pool.reconcile_targets(now=t0)
        pool.on_network_event("s-1", "Network.requestWillBeSent", {"requestId": "r1", "request": {"url": "https://gemini.google.com/StreamGenerate"}}, now=t0)
        pool.on_network_event("s-1", "Network.dataReceived", {"requestId": "r1", "dataLength": 100}, now=t0 + 1)
        pool.on_page_push("s-1", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": True}, now=t0 + 200)
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [("reload", "s-1")])
        self.assertEqual(pool.summary(t0 + 200)["tabs"][0]["state"], "REFRESHED_HALF_OPEN_STREAM")

        pool.on_network_event("s-1", "Network.requestWillBeSent", {"requestId": "r2", "request": {"url": "https://gemini.google.com/StreamGenerate"}}, now=t0 + 210)
        pool.on_network_event("s-1", "Network.loadingFinished", {"requestId": "r2"}, now=t0 + 211)
        pool.on_page_push("s-1", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": True}, now=t0 + 270)
        pool.tick(now=t0 + 290)
        self.assertEqual(len([c for c in browser.calls if c[0] == "reload"]), 2)
        self.assertEqual(pool.summary(t0 + 290)["tabs"][0]["state"], "REFRESHED_DEAD_STREAM")

        pool.on_network_event("s-1", "Network.requestWillBeSent", {"requestId": "r3", "request": {"url": "https://gemini.google.com/StreamGenerate"}}, now=t0 + 300)
        pool.on_network_event("s-1", "Network.loadingFinished", {"requestId": "r3"}, now=t0 + 301)
        pool.on_page_push("s-1", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": True}, now=t0 + 360)
        pool.tick(now=t0 + 380)
        self.assertEqual(len([c for c in browser.calls if c[0] == "reload"]), 2)
        self.assertEqual(pool.summary(t0 + 380)["tabs"][0]["state"], "RELOAD_BUDGET_PAUSED")

    def test_remote_stall_backoff_survives_hydration_and_flag_desync_bypasses_stall_budget(self):
        t0 = 3500.0
        pool, browser, _ = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": f"{self.ORIGIN}/app"},
            {"targetId": "t-1", "type": "page", "url": f"{self.ORIGIN}/app/c1"},
        ], max_tabs=4, max_reloads=2)
        pool.reconcile_targets(now=t0)
        # Initial generating state; after 125s remote_stall triggers reload #1 (remote_refresh_count -> 1)
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": True, "respLen": 50}, now=t0)
        pool.tick(now=t0 + 125)
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [("reload", "s-2")])
        # Post-reload hydration briefly reports isGenerating=False and respLen=0->50; backoff must NOT reset
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": False, "respLen": 0}, now=t0 + 128)
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True, "isGenerating": True, "respLen": 50}, now=t0 + 131)
        # At +125s after reload #1 (t0 + 256), threshold is now 240s so it must NOT reload yet
        pool.tick(now=t0 + 256)
        self.assertEqual(len([c for c in browser.calls if c == ("reload", "s-2")]), 1)
        # At +250s after reload #1 (t0 + 385), reload #2 fires (exhausting max_reloads=2 stall budget)
        pool.tick(now=t0 + 385)
        self.assertEqual(len([c for c in browser.calls if c == ("reload", "s-2")]), 2)
        # At +490s after reload #2 (t0 + 880), stall budget is exhausted -> RELOAD_BUDGET_PAUSED
        pool.tick(now=t0 + 880)
        self.assertEqual(len([c for c in browser.calls if c == ("reload", "s-2")]), 2)
        self.assertEqual(pool.summary(t0 + 880)["tabs"][1]["state"], "RELOAD_BUDGET_PAUSED")
        # Now hub sidebar reports flag (priority=2) on c1 while c1 is stuck generating & stall-budget-paused:
        # isolated desync budget must still heal c1 to reveal the pending approval card!
        pool.on_page_push("s-1", {
            "type": "state", "url": f"{self.ORIGIN}/app", "hasAppShell": True, "isGenerating": False,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/c1", "label": "ddt mod", "priority": 2}],
        }, now=t0 + 900)
        self.assertEqual(len([c for c in browser.calls if c == ("reload", "s-2")]), 3)
        self.assertEqual(pool.summary(t0 + 900)["tabs"][1]["state"], "REFRESHED_SIDEBAR_DESYNC")

    def test_hub_event_driven_net_drop_recovery_and_active_only_keepalive(self):
        t0 = 5000.0
        pool, browser, events = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": f"{self.ORIGIN}/app"},
            {"targetId": "t-1", "type": "page", "url": f"{self.ORIGIN}/app/c1"},
        ], max_tabs=4)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": f"{self.ORIGIN}/app", "hasAppShell": True, "isGenerating": False}, now=t0)
        # Network drop triggers a single debounced HUB reload after 4s, then cools down for 300s
        pool.on_network_event("s-2", "Network.loadingFailed", {"requestId": "bg-1", "errorText": "net::ERR_NETWORK_CHANGED"}, now=t0 + 10)
        pool.tick(now=t0 + 12)
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [])
        pool.tick(now=t0 + 15)
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [("reload", "s-1")])
        # Second drop inside 300s cooldown is suppressed
        pool.on_network_event("s-2", "Network.loadingFailed", {"requestId": "bg-2", "errorText": "net::ERR_CONNECTION_RESET"}, now=t0 + 50)
        pool.tick(now=t0 + 60)
        self.assertEqual(len([c for c in browser.calls if c[0] == "reload"]), 1)
        # Active keepalive fires after 900s when last_activity_ts is recent (< 1800s)
        pool.last_activity_ts = t0 + 800
        pool.tick(now=t0 + 950)
        self.assertEqual(len([c for c in browser.calls if c[0] == "reload"]), 2)
        # When fully idle (> 1800s since last_activity_ts), zero keepalive reloads occur
        pool.tick(now=t0 + 4000)
        self.assertEqual(len([c for c in browser.calls if c[0] == "reload"]), 2)
        reasons = [kw.get("reason") for k, kw in events if k == "hub_keepalive_refreshed"]
        self.assertEqual(reasons, ["net_drop", "active_keepalive"])

    def test_explicit_dom_states_prevent_approval_thinking_confusion_and_prefer_spa_soft_sync(self):
        t0 = 6000.0
        pool, browser, events = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": f"{self.ORIGIN}/app"},
            {"targetId": "t-1", "type": "page", "url": f"{self.ORIGIN}/app/c1"},
        ], max_tabs=4, max_reloads=2)
        soft_calls = []
        browser.soft_sync_ok = True
        browser.soft_sync_chat = lambda sid, url: (soft_calls.append((sid, url)), browser.soft_sync_ok)[1]
        pool.reconcile_targets(now=t0)

        # 1) Stop button visible + pending card -> WAITING_APPROVAL (never REMOTE_THINKING, zero stall reloads)
        pool.on_page_push("s-2", {
            "type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True,
            "domState": "WAITING_APPROVAL", "isGenerating": True, "hasStopButton": True,
            "anyPendingCardVisible": True, "respLen": 100,
        }, now=t0)
        self.assertEqual(pool.summary(t0)["tabs"][1]["state"], "WAITING_APPROVAL")
        pool.tick(now=t0 + 400)
        self.assertEqual(pool.summary(t0 + 400)["tabs"][1]["state"], "WAITING_APPROVAL")
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [])

        # 2) Post-approval tool execution (stop button only, no thinking spinner) -> TOOL_RUNNING, no 120s stall reload
        pool.on_page_push("s-2", {
            "type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True,
            "domState": "TOOL_RUNNING", "isGenerating": True, "hasStopButton": True,
            "anyPendingCardVisible": False, "respLen": 120,
        }, now=t0 + 410)
        pool.tick(now=t0 + 560)
        self.assertTrue(pool.summary(t0 + 560)["tabs"][1]["state"].startswith("TOOL_RUNNING"))
        self.assertEqual([c for c in browser.calls if c[0] == "reload"], [])

        # 3) Sidebar priority=1 (progress_activity) on idle-looking tab must NOT spam reloads
        pool.on_page_push("s-2", {
            "type": "state", "url": f"{self.ORIGIN}/app/c1", "hasAppShell": True,
            "domState": "IDLE", "isGenerating": False, "anyPendingCardVisible": False, "respLen": 120,
        }, now=t0 + 570)
        pool.on_page_push("s-1", {
            "type": "state", "url": f"{self.ORIGIN}/app", "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/c1", "label": "ddt mod", "priority": 1}],
        }, now=t0 + 620)
        self.assertEqual(soft_calls, [])
        self.assertEqual([c for c in browser.calls if c == ("reload", "s-2")], [])

        # 4) Sidebar priority=2 (flag = waiting approval) prefers SPA soft_sync_chat first, then falls back to reload if still stuck
        pool.on_page_push("s-1", {
            "type": "state", "url": f"{self.ORIGIN}/app", "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/c1", "label": "ddt mod", "priority": 2}],
        }, now=t0 + 630)
        self.assertEqual(soft_calls, [("s-2", f"{self.ORIGIN}/app/c1")])
        self.assertEqual(pool.summary(t0 + 630)["tabs"][1]["state"], "SYNCING_APPROVAL_CARD")
        self.assertEqual([c for c in browser.calls if c == ("reload", "s-2")], [])

        # 2nd attempt after 35s tries SPA soft_sync_chat once more before escalating
        pool.tick(now=t0 + 670)
        self.assertEqual(len(soft_calls), 2)
        self.assertEqual([c for c in browser.calls if c == ("reload", "s-2")], [])
        # 3rd attempt (soft_sync_count >= 2) MUST escalate to Page.reload even while soft_sync_chat still returns True
        pool.tick(now=t0 + 710)
        self.assertEqual(len(soft_calls), 2)
        self.assertEqual([c for c in browser.calls if c == ("reload", "s-2")], [("reload", "s-2")])
        self.assertIn("sidebar_flag_soft_synced", [k for k, _ in events])
        self.assertIn("sidebar_desync_refreshed", [k for k, _ in events])

    def test_idle_and_non_task_chats_are_ignored_and_pruned(self):
        t0 = 7000.0
        pool, browser, events = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": self.HUB},
            {"targetId": "t-chat", "type": "page", "url": f"{self.ORIGIN}/app/plain_chat"},
            {"targetId": "t-task", "type": "page", "url": f"{self.ORIGIN}/app/real_task"},
        ], max_tabs=6)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {
            "type": "state", "url": self.HUB, "hasAppShell": True,
            "sidebarLinks": [
                {"url": f"{self.ORIGIN}/app/idle_chat_1", "label": "黎曼猜想与素数奥秘", "priority": 0},
                {"url": f"{self.ORIGIN}/app/active_task_1", "label": "网络延迟分析", "priority": 1},
            ],
        }, now=t0 + 1)
        opened_urls = [c[1] for c in browser.calls if c[0] == "create_target"]
        self.assertEqual(opened_urls, [f"{self.ORIGIN}/app/active_task_1"])

        pool.on_page_push("s-2", {
            "type": "state", "url": f"{self.ORIGIN}/app/plain_chat",
            "hasAppShell": True, "isTaskChat": False, "isGenerating": False, "respLen": 100,
        }, now=t0 + 2)
        pool.on_page_push("s-3", {
            "type": "state", "url": f"{self.ORIGIN}/app/real_task",
            "hasAppShell": True, "isTaskChat": True, "isGenerating": False, "respLen": 100,
        }, now=t0 + 2)
        self.assertEqual(next(t["state"] for t in pool.summary(t0 + 5)["tabs"] if t["url"].endswith("/plain_chat")), "NON_TASK_CHAT")
        pool.tick(now=t0 + 10)
        self.assertEqual([c for c in browser.calls if c[0] == "close_target"], [])
        pool.tick(now=t0 + 20)
        self.assertEqual([c for c in browser.calls if c[0] == "close_target"], [("close_target", "t-chat")])
        self.assertIn("non_task_tab_closed", [k for k, _ in events])
        remaining = [t["url"] for t in pool.summary(t0 + 20)["tabs"]]
        self.assertIn(f"{self.ORIGIN}/app/real_task", remaining)
        self.assertNotIn(f"{self.ORIGIN}/app/plain_chat", remaining)

    def test_seeded_recent_approvals_suppress_post_reload_resync_and_silent_auth_probe_recovers_cookie(self):
        td = pathlib.Path(tempfile.mkdtemp())
        ev_file = td / "events.jsonl"
        t0 = 8000.0
        ev_file.write_text(
            json.dumps({"kind": "auto_approved", "epoch": t0 - 10.0, "url": f"{self.ORIGIN}/app/c1?hl=zh"}) + "\n",
            encoding="utf-8",
        )
        old_ev = state_store.EVENTS_FILE
        state_store.EVENTS_FILE = ev_file
        try:
            recent = state_store.load_recent_approvals(max_age_sec=180.0, now=t0)
        finally:
            state_store.EVENTS_FILE = old_ev
        self.assertEqual(recent, {f"{self.ORIGIN}/app/c1": t0 - 10.0})

        pool, browser, events = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": self.HUB},
            {"targetId": "t-1", "type": "page", "url": f"{self.ORIGIN}/app/c1"},
        ], max_tabs=4)
        pool.seed_recent_approvals(recent)
        pool.reconcile_targets(now=t0)
        # Immediately after supervisor hot-reload (t0 + 5, only 15s since approval), stale HUB flag must NOT reload c1
        pool.on_page_push("s-1", {
            "type": "state", "url": self.HUB, "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/c1", "label": "c1", "priority": 2}],
        }, now=t0 + 5)
        self.assertEqual([c for c in browser.calls if c == ("reload", "s-2")], [])

        # Transient AUTH_REQUIRED triggers one silent HUB re-navigation at +8s to refresh SIDTS cookie before 25s breaker
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "authRequired": True, "hasAppShell": False}, now=t0 + 20)
        self.assertEqual(pool.summary(t0 + 20)["auth_state"], "AUTH_REQUIRED")
        pool.tick(now=t0 + 28)
        self.assertIn(("navigate", "s-1", self.HUB), browser.calls)
        self.assertIn("auth_silent_refresh_probed", [k for k, _ in events])
        # Silent refresh succeeds -> auth_state recovers to OK and breaker stays clear
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "authRequired": False, "hasAppShell": True}, now=t0 + 30)
        self.assertEqual(pool.summary(t0 + 30)["auth_state"], "OK")
        self.assertIsNone(pool.check_breakers(t0 + 50, 3600, 0, t0))

    def test_captcha_breaker_halts_guard_and_releases_focus(self):
        self.assertTrue(is_captcha_url("https://www.google.com/sorry/index?continue=https://gemini.google.com/app"))
        self.assertFalse(is_captcha_url(f"{self.ORIGIN}/app/chat1"))
        t0 = 4000.0
        pool, browser, _ = self._make_pool([
            {"targetId": "t-cap", "type": "page", "url": "https://www.google.com/sorry/index?continue=x"},
        ], max_tabs=4)
        pool.reconcile_targets(now=t0)
        self.assertEqual(pool.check_breakers(t0, 0, 0, t0), "captcha_challenge")
        pool.set_guard_mode("standby", force=True)
        self.assertIn(("set_active", "s-1", False), browser.calls)
        self.assertEqual([c for c in browser.calls if c[0] == "create_target"], [])

    def test_leased_tabs_cap_at_five_immune_from_lru_and_coexist_with_passive_slots(self):
        t0 = 5000.0
        pool, browser, _ = self._make_pool([
            {"targetId": "t-hub", "type": "page", "url": self.HUB},
            {"targetId": "t-p1", "type": "page", "url": f"{self.ORIGIN}/app/p1"},
        ], max_tabs=2)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "hasAppShell": True}, now=t0)

        leased_sids = []
        for idx in range(1, 6):
            tab = pool.reserve_lease_tab(f"ls-{idx}", difficulty="standard", now=t0 + idx)
            self.assertEqual(tab.role, "LEASED")
            self.assertFalse(tab.is_hub)
            leased_sids.append(tab.session_id)
        with self.assertRaises(BufferError):
            pool.reserve_lease_tab("ls-6", now=t0 + 6)

        sidebar = [{"url": f"{self.ORIGIN}/app/manual_{i}", "priority": 1} for i in range(1, 5)]
        for step in range(4):
            pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "hasAppShell": True, "sidebarLinks": sidebar}, now=t0 + 10 + step)
            pool.reconcile_targets(now=t0 + 10 + step)

        leased_navs = [c for c in browser.calls if c[0] == "navigate" and c[1] in leased_sids]
        self.assertEqual(leased_navs, [])
        snap = pool.summary(t0 + 20)
        self.assertEqual(snap["active_leases"], 5)
        passive_count = sum(1 for t in snap["tabs"] if t["role"] == "PASSIVE")
        self.assertGreaterEqual(passive_count, 3)

        self.assertTrue(pool.release_lease_tab("ls-1"))
        self.assertEqual(pool.active_lease_count(), 4)
        tab6 = pool.reserve_lease_tab("ls-6", difficulty="hard", now=t0 + 25)
        self.assertEqual(tab6.difficulty, "hard")

    def test_leased_tabs_auto_wake_standby_and_defer_ttl_idle_breakers(self):
        t0 = 6000.0
        pool, _, _ = self._make_pool([{"targetId": "t-hub", "type": "page", "url": self.HUB}], max_tabs=4)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "hasAppShell": True}, now=t0)
        pool.set_guard_mode("standby", force=True, now=t0)
        self.assertFalse(pool.guard_active())

        pool.reserve_lease_tab("ls-wake", now=t0 + 1)
        self.assertTrue(pool.guard_active())
        self.assertIsNone(pool.check_breakers(t0 + 9999, ttl_sec=10, idle_sec=10, mode_started_ts=t0))

        pool.release_lease_tab("ls-wake")
        self.assertEqual(pool.check_breakers(t0 + 9999, ttl_sec=10, idle_sec=10, mode_started_ts=t0), "ttl_expired")

    def test_actuation_lock_staggers_send_turns_without_delaying_focus(self):
        now_box = [100.0]
        slept = []
        lock = ActuationLock(
            min_send_interval_sec=2.5,
            clock=lambda: now_box[0],
            sleep_fn=lambda s: (slept.append(round(s, 2)), now_box.__setitem__(0, now_box[0] + s)),
        )
        with lock.send_turn():
            now_box[0] += 0.5
        with lock.focus():
            now_box[0] += 0.5
        with lock.send_turn():
            pass
        self.assertEqual(slept, [2.0])


    def _unix_json(self, sock_path: pathlib.Path, method: str, path: str, payload=None):
        conn = http.client.HTTPConnection("localhost")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(sock_path))
        conn.sock = s
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        doc = json.loads(resp.read().decode("utf-8"))
        status = resp.status
        conn.close()
        return status, doc

    def test_lease_rpc_unix_socket_lifecycle_carbon_upgrade_and_turn_settlement(self):
        t0 = 7000.0
        pool, browser, _ = self._make_pool([{"targetId": "t-hub", "type": "page", "url": self.HUB}], max_tabs=4)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "hasAppShell": True}, now=t0)

        sock_path = pathlib.Path(tempfile.mkdtemp(prefix="gauto-rpc-")) / "supervisor.sock"
        rpc = LeaseRPCServer(LeaseManager(pool), sock_path)
        rpc.start()
        self.addCleanup(rpc.close)
        self.assertEqual(os.stat(sock_path).st_mode & 0o777, 0o600)

        code, created = self._unix_json(sock_path, "POST", "/v1/leases", {"difficulty": "simple", "prompt": "[Swarm:repo/t1] run task"})
        self.assertEqual(code, 201)
        lid = created["lease_id"]
        tab = pool.get_leased_tab(lid)
        self.assertEqual(created["chat_url"], f"https://gemini.google.com/app/sw_{tab.session_id}")
        act_calls = [c for c in browser.calls if c[0] == "actuate_lease_turn"]
        self.assertEqual(act_calls[-1][2], DIFFICULTY_MODE_IDS["simple"])
        self.assertEqual(act_calls[-1][3], "s-1")

        # Turn settlement gate: active stream, pending card, or <10s post-click cooldown blocks TURN_COMPLETED
        now_now = time.time()
        browser.eval_results[tab.session_id] = {
            "url": tab.url, "title": "[Swarm:repo/t1]", "phase": "COMPLETED",
            "isGenerating": False, "anyPendingCard": False, "respCount": 1, "latestResponse": "done-v1",
        }
        pool.on_network_event(tab.session_id, "Network.requestWillBeSent", {"requestId": "r1", "request": {"url": "https://gemini.google.com/StreamGenerate"}}, now=now_now)
        self.assertEqual(self._unix_json(sock_path, "GET", f"/v1/leases/{lid}")[1]["lease"]["status"], "RUNNING")

        pool.on_network_event(tab.session_id, "Network.loadingFinished", {"requestId": "r1"}, now=now_now)
        pool.on_page_push(tab.session_id, {"type": "approved", "label": "Allow", "latencyMs": 10}, now=now_now)
        self.assertEqual(self._unix_json(sock_path, "GET", f"/v1/leases/{lid}")[1]["lease"]["status"], "RUNNING")

        tab.last_click_ts = now_now - 12.0
        _, done_doc = self._unix_json(sock_path, "GET", f"/v1/leases/{lid}")
        self.assertEqual(done_doc["lease"]["status"], "TURN_COMPLETED")
        self.assertEqual(done_doc["lease"]["latest_response"], "done-v1")
        self.assertEqual(done_doc["lease"]["approvals"], 1)

        # In-place escalation to Carbon (hard) with interrupt=True
        code, sent = self._unix_json(sock_path, "POST", f"/v1/leases/{lid}/send", {"prompt": "fix failing test", "difficulty": "hard", "interrupt": True})
        self.assertEqual(code, 200)
        self.assertEqual(sent["turn_seq"], 2)
        self.assertEqual(sent["difficulty"], "hard")
        act_calls = [c for c in browser.calls if c[0] == "actuate_lease_turn"]
        self.assertEqual(act_calls[-1][2], DIFFICULTY_MODE_IDS["hard"])
        self.assertTrue(act_calls[-1][5])

        self.assertEqual(self._unix_json(sock_path, "POST", f"/v1/leases/{lid}/stop", {})[0], 200)
        self.assertEqual(self._unix_json(sock_path, "DELETE", f"/v1/leases/{lid}")[0], 200)
        self.assertEqual(self._unix_json(sock_path, "GET", f"/v1/leases/{lid}")[0], 404)

    def test_reflex_bundle_control_dedup_and_ws_reassembly(self):
        expr = state_store.build_reflex_call(self.ORIGIN, True)
        ver = state_store.reflex_script_version()
        self.assertEqual(len(ver), 12)
        self.assertIn("window.__GeminiReflexCore", expr)
        self.assertTrue(expr.endswith(f'("{self.ORIGIN}", true, "{ver}");'))

        td = pathlib.Path(tempfile.mkdtemp())
        state_store.CONTROL_FILE = td / "control.json"
        state_store.CONTROL_FILE.write_text(json.dumps({"mode": "guard", "ttl_sec": 60}), encoding="utf-8")
        cfg1, sig1 = state_store.read_control_if_changed(None)
        self.assertIsNotNone(cfg1)
        self.assertIsNone(state_store.read_control_if_changed(sig1)[0])

        received = []
        raw = ws_frame(False, 0x1, b'{"method":"Test",') + ws_frame(True, 0x0, b'"params":{"ok":true}}') + ws_frame(True, 0x8, b"")
        conn = cdp_client.CDPConnection.__new__(cdp_client.CDPConnection)
        conn._sock, conn._rx_buf = FakeSock(raw), bytearray()
        conn._tx_lock, conn._pending_lock, conn._pending = threading.Lock(), threading.Lock(), {}
        conn.closed, conn.on_event, conn.on_close = False, received.append, None
        conn._read_loop()
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0]["params"]["ok"])


    def test_rpc_health_and_wake_endpoints_handle_standby_and_captcha(self):
        t0 = 8000.0
        pool, _, _ = self._make_pool([{"targetId": "t-hub", "type": "page", "url": self.HUB}], max_tabs=4)
        pool.reconcile_targets(now=t0)
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "hasAppShell": True}, now=t0)
        pool.set_guard_mode("standby", force=True, now=t0)

        sock_path = pathlib.Path(tempfile.mkdtemp(prefix="gauto-wake-")) / "supervisor.sock"
        rpc = LeaseRPCServer(LeaseManager(pool), sock_path)
        rpc.start()
        self.addCleanup(rpc.close)

        code, h1 = self._unix_json(sock_path, "GET", "/v1/health")
        self.assertEqual(code, 200)
        self.assertEqual(h1["mode"], "standby")
        self.assertFalse(h1["woke"])

        code, w1 = self._unix_json(sock_path, "POST", "/v1/wake", {})
        self.assertEqual(code, 200)
        self.assertEqual(w1["mode"], "guard")
        self.assertTrue(w1["woke"])
        self.assertTrue(pool.guard_active())

        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "captchaChallenge": True}, now=t0 + 5)
        code, cap = self._unix_json(sock_path, "POST", "/v1/wake", {})
        self.assertEqual(code, 503)
        self.assertEqual(cap["error"]["code"], "ERR_CAPTCHA_HALT")


if __name__ == "__main__":
    unittest.main()
