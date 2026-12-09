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

    def set_active(self, session_id: str, active: bool) -> None:
        self.calls.append(("set_active", session_id, active))

    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str:
        self.calls.append(("update_boot_script", session_id, want_guard))
        return f"boot-{session_id}-{int(want_guard)}"

    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0):
        self.calls.append(("evaluate", session_id, expression[:40]))
        return self.eval_results.get(session_id, "")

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
        pool.on_page_push("s-1", {"type": "state", "url": self.HUB, "authRequired": False, "hasAppShell": True, "sidebarLinks": [{"url": f"{self.ORIGIN}/app/chat_a"}]}, now=t0 + 35)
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
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/keep"}],
        }, now=t0 + 1)
        pool.on_page_push("s-2", {"type": "state", "url": f"{self.ORIGIN}/app/hot", "hasAppShell": True, "respLen": 500, "sidebarLinks": [{"url": f"{self.ORIGIN}/app/stale"}]}, now=t0 + 5)
        pool.on_page_push("s-3", {"type": "state", "url": f"{self.ORIGIN}/app/cold", "hasAppShell": True, "respLen": 0}, now=t0 + 6)
        pool.on_page_push("s-4", {"type": "state", "url": f"{self.ORIGIN}/app/keep", "hasAppShell": True}, now=t0 + 7)
        pool.on_page_push("s-1", {
            "type": "state", "url": self.HUB, "hasAppShell": True,
            "sidebarLinks": [{"url": f"{self.ORIGIN}/app/fresh"}, {"url": f"{self.ORIGIN}/app/keep"}],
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


if __name__ == "__main__":
    unittest.main()
