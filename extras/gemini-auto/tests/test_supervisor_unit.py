import json
import pathlib
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))
from tab_pool import TabTracker, can_safely_reconcile, is_captcha_url, maybe_open_hub_tab, push_tab_guard_config
import cdp_client
import state_store
import supervisor as sup_mod
import tab_pool as pool_mod


class FakeCDP:
    def __init__(self):
        self.calls = []
        self.closed = False

    def call(self, method, params=None, session_id=None, timeout=8.0):
        self.calls.append((method, params or {}, session_id))
        return {}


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


class SupervisorUnitTests(unittest.TestCase):
    def _make_sup(self):
        s = sup_mod.Supervisor.__new__(sup_mod.Supervisor)
        now = time.time()
        s.mode, s.ttl_sec, s.idle_sec, s.max_tabs = "guard", 3600, 0, 4
        s.mode_started_ts = s.last_activity_ts = s.last_watchdog_ts = s.last_hub_nav_ts = now
        s.last_tab_open_ts = s.auth_required_since = 0.0
        s.control_sig = s.standby_reason = s.last_pushed_guard = None
        s.status_dirty, s.stop_flag, s.auth_state = False, False, "OK"
        s.total_approved = s.total_refreshes = 0
        s.lock = sup_mod.threading.Lock()
        s.tabs_by_sid, s.tabs_by_tid = {}, {}
        s.cdp = FakeCDP()
        s.event_queue = sup_mod.collections.deque()
        s.wakeup = sup_mod.threading.Event()
        return s

    def test_authoritative_sidebar_prefers_hub_over_stale_workers(self):
        hub = pool_mod.TabTracker("t0", "s0", url=sup_mod.HUB_URL, is_hub=True, sidebar_links=[{"url": f"{sup_mod.APP_ORIGIN}/app/new1"}])
        worker = pool_mod.TabTracker("t1", "s1", url=f"{sup_mod.APP_ORIGIN}/app/old1", sidebar_links=[{"url": f"{sup_mod.APP_ORIGIN}/app/stale"}])
        links = pool_mod.authoritative_sidebar_links([worker, hub], sup_mod.HUB_URL)
        self.assertEqual(links[0]["url"], f"{sup_mod.APP_ORIGIN}/app/new1")

    def test_cold_tab_evicted_before_hot_pinned_tab(self):
        td = pathlib.Path(tempfile.mkdtemp())
        state_store.STATE_DIR, state_store.EVENTS_FILE = td, td / "events.jsonl"
        s = self._make_sup()
        now = time.time()
        hub = pool_mod.TabTracker("t0", "s0", url=sup_mod.HUB_URL, is_hub=True)
        hot = pool_mod.TabTracker("t1", "s1", url=f"{sup_mod.APP_ORIGIN}/app/hot1", last_hot_ts=now - 10, last_active_ts=now - 10)
        cold = pool_mod.TabTracker("t2", "s2", url=f"{sup_mod.APP_ORIGIN}/app/cold", last_hot_ts=0.0, last_active_ts=now - 5)
        keep = pool_mod.TabTracker("t3", "s3", url=f"{sup_mod.APP_ORIGIN}/app/keep")
        s._rotate_tab([hub, hot, cold, keep], {f"{sup_mod.APP_ORIGIN}/app/keep"}, {"url": f"{sup_mod.APP_ORIGIN}/app/fresh", "label": "fresh"}, now)
        navs = [c for c in s.cdp.calls if c[0] == "Page.navigate"]
        self.assertEqual(len(navs), 1)
        self.assertEqual(navs[0][2], "s2")

    def test_reflex_bundle_uses_sha_version(self):
        expr = state_store.build_reflex_call("https://gemini.google.com", True)
        ver = state_store.reflex_script_version()
        self.assertEqual(len(ver), 12)
        self.assertTrue(expr.endswith(f'("https://gemini.google.com", true, "{ver}");'))

    def test_ws_fragmented_frames_reassembled(self):
        received = []
        raw = ws_frame(False, 0x1, b'{"method":"Test",') + ws_frame(True, 0x0, b'"params":{"ok":true}}') + ws_frame(True, 0x8, b"")
        conn = cdp_client.CDPConnection.__new__(cdp_client.CDPConnection)
        conn._sock = FakeSock(raw)
        conn._rx_buf = bytearray()
        conn._tx_lock = sup_mod.threading.Lock()
        conn._pending_lock = sup_mod.threading.Lock()
        conn._pending = {}
        conn.closed = False
        conn.on_event = received.append
        conn.on_close = None
        conn._read_loop()
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0]["params"]["ok"])

    def test_stall_detector_handles_half_open_and_dead_streams(self):
        now = time.time()
        tab = pool_mod.TabTracker("t1", "s1", last_byte_ts=now - 310, last_body_change_ts=now - 310)
        act = pool_mod.evaluate_generating_state(tab, 1, 15.0, 300.0, now)
        self.assertIsNotNone(act)
        self.assertEqual(act[1], "REFRESHED_HALF_OPEN_STREAM")
        tab2 = pool_mod.TabTracker("t2", "s2", saw_local_stream=True, dead_spinner_since=now - 20)
        act2 = pool_mod.evaluate_generating_state(tab2, 0, 15.0, 300.0, now)
        self.assertIsNotNone(act2)
        self.assertEqual(act2[1], "REFRESHED_DEAD_STREAM")

    def test_auth_breaker_uses_auth_required_since(self):
        td = pathlib.Path(tempfile.mkdtemp())
        state_store.STATE_DIR, state_store.EVENTS_FILE = td, td / "events.jsonl"
        s = self._make_sup()
        now = time.time()
        s.mode_started_ts = now - 600
        s.auth_state = "AUTH_REQUIRED"
        s.auth_required_since = now - 5
        self.assertFalse(s.check_lifecycle_breakers(now))
        s.auth_required_since = now - 30
        self.assertTrue(s.check_lifecycle_breakers(now))
        self.assertEqual(s.standby_reason, "auth_required")

    def test_control_file_dedup_by_content_hash(self):
        td = pathlib.Path(tempfile.mkdtemp())
        state_store.CONTROL_FILE = td / "control.json"
        state_store.CONTROL_FILE.write_text(json.dumps({"mode": "guard", "ttl_sec": 60}), encoding="utf-8")
        cfg1, sig1 = state_store.read_control_if_changed(None)
        self.assertIsNotNone(cfg1)
        cfg2, _ = state_store.read_control_if_changed(sig1)
        self.assertIsNone(cfg2)


    def test_captcha_breaker_and_reload_budget(self):
        self.assertTrue(is_captcha_url("https://www.google.com/sorry/index?continue=https://gemini.google.com/app"))
        self.assertTrue(is_captcha_url("https://www.google.com/recaptcha/enterprise/bframe?k=abc"))
        self.assertFalse(is_captcha_url("https://gemini.google.com/app/example_chat_01"))

        now = 2000.0
        t_cap = TabTracker("t1", "s1", url="https://www.google.com/sorry/index?continue=x", captcha_challenge=True)
        cdp = FakeCDP()
        self.assertIsNone(maybe_open_hub_tab(cdp, [t_cap], "https://gemini.google.com/app", 6, True))
        self.assertEqual(cdp.calls, [])

        sup = sup_mod.Supervisor.__new__(sup_mod.Supervisor)
        sup.mode, sup.ttl_sec, sup.idle_sec = "guard", 0, 0
        sup.mode_started_ts, sup.last_activity_ts = now, now
        sup.auth_state, sup.auth_required_since = "OK", 0.0
        sup.tabs_by_tid = {"t1": t_cap}
        sup.lock = __import__("threading").Lock()
        sup.status_dirty, sup.standby_reason = False, None
        sup.reload_timestamps = __import__("collections").deque()
        self.assertTrue(sup.check_lifecycle_breakers(now))
        self.assertEqual(sup.mode, "standby")
        self.assertEqual(sup.standby_reason, "captcha_challenge")

        for i in range(sup_mod.MAX_RELOADS_PER_HOUR):
            self.assertTrue(pool_mod.consume_reload_budget(sup.reload_timestamps, sup_mod.MAX_RELOADS_PER_HOUR, now + i))
        self.assertFalse(pool_mod.consume_reload_budget(sup.reload_timestamps, sup_mod.MAX_RELOADS_PER_HOUR, now + 100))
        self.assertTrue(pool_mod.consume_reload_budget(sup.reload_timestamps, sup_mod.MAX_RELOADS_PER_HOUR, now + 3601))

        cdp2 = FakeCDP()
        t_norm = TabTracker("t2", "s2", url="https://gemini.google.com/app/example_chat_01")
        push_tab_guard_config(cdp2, t_norm, "void 0", False)
        self.assertIn(("Emulation.setFocusEmulationEnabled", {"enabled": False}, "s2"), cdp2.calls)

    def test_stale_auth_worker_rotated_after_login_recovery(self):
        now = 2000.0
        hub = pool_mod.TabTracker("t-hub", "s-hub", "https://gemini.google.com/app", "https://gemini.google.com/app", is_hub=True)
        stale = pool_mod.TabTracker("t-1", "s-1", "https://gemini.google.com/app", "https://gemini.google.com/app/chat_a")
        stale.auth_required = True
        stale.last_active_ts = 100.0
        desired = {"https://gemini.google.com/app/chat_a"}
        self.assertNotIn("https://gemini.google.com/app/chat_a", pool_mod.mounted_urls([hub, stale]))
        victim = pool_mod.pick_coldest_victim([hub, stale], desired, 300.0, now)
        self.assertIs(victim, stale)

if __name__ == "__main__":
    unittest.main()
