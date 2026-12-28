from typing import Optional
import asyncio
import base64
import http.client
import json
import os
import pathlib
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from bridge import ALLOWED_WS_ORIGIN, BridgeConfig, ExtensionBridge


def _client_ws_frame(opcode: int, payload: bytes) -> bytes:
    mask = b"\x11\x22\x33\x44"
    n, b1 = len(payload), 0x80 | (opcode & 0x0F)
    if n < 126:
        hdr = struct.pack("!BB", b1, 0x80 | n)
    elif n < 65536:
        hdr = struct.pack("!BBH", b1, 0x80 | 126, n)
    else:
        hdr = struct.pack("!BBQ", b1, 0x80 | 127, n)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return hdr + mask + masked


def _read_server_ws_frame(sock: socket.socket) -> tuple:
    def rx(k: int) -> bytes:
        buf = bytearray()
        while len(buf) < k:
            chunk = sock.recv(k - len(buf))
            if not chunk:
                raise EOFError("ws closed")
            buf.extend(chunk)
        return bytes(buf)

    b1, b2 = rx(2)
    op, length = b1 & 0x0F, b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", rx(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", rx(8))
    return op, rx(length)


class FakeExtensionPeer:
    def __init__(self, port: int):
        self.port = port
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {ALLOWED_WS_ORIGIN}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(1024)
        assert b"101 " in buf
        self.received = []
        self.rpc_delay = 0.0
        self.leases = {}
        self.closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def send_json(self, doc: dict) -> None:
        self.sock.sendall(_client_ws_frame(0x1, json.dumps(doc).encode("utf-8")))

    def _handle_rpc(self, msg: dict) -> None:
        if self.rpc_delay > 0:
            time.sleep(self.rpc_delay)
        rid, action, p = msg["id"], msg["action"], msg.get("payload") or {}
        if action == "create_lease":
            lid = f"ls_{len(self.leases) + 1}"
            rec = {
                "lease_id": lid, "target_id": f"tab_{lid}", "chat_url": f"https://gemini.google.com/app/{lid}",
                "title": p.get("title", ""), "model": p.get("model", "neon"),
                "status": "RUNNING", "page_phase": "RUNNING", "turn_seq": 1, "approvals": 0,
                "active_streams": 0, "is_generating": True, "has_pending_card": False, "latest_response": "",
            }
            self.leases[lid] = rec
            self.send_json({"reply_to": rid, "ok": True, "http_status": 201, "data": {"ok": True, **rec}})
        elif action == "attach_lease":
            url = str(p.get("chat_url") or "")
            if not url.startswith("https://gemini.google.com/app/"):
                self.send_json({"reply_to": rid, "ok": False, "http_status": 400, "error": {"code": "ERR_INVALID_CHAT_URL", "message": "invalid url"}})
                return
            for existing_lid, rec in self.leases.items():
                if rec.get("chat_url") == url:
                    self.send_json({"reply_to": rid, "ok": False, "http_status": 409, "error": {"code": "ERR_ALREADY_LEASED", "message": "already leased", "existing_lease_id": existing_lid}})
                    return
            lid = f"ls_{len(self.leases) + 1}"
            rec = {
                "lease_id": lid, "target_id": f"tab_{lid}", "chat_url": url,
                "title": "Attached", "model": "neon", "status": "TURN_COMPLETED",
                "page_phase": "COMPLETED", "turn_seq": 0, "approvals": 0,
                "active_streams": 0, "is_generating": False, "has_pending_card": False,
                "latest_response": "Existing answer.",
            }
            self.leases[lid] = rec
            self.send_json({"reply_to": rid, "ok": True, "http_status": 201, "data": {"ok": True, "lease_id": lid, "target_id": rec["target_id"], "chat_url": url, "title": "Attached", "status": "TURN_COMPLETED", "latest_response": "Existing answer."}})
        elif action == "list_leases":
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "leases": list(self.leases.values())}})
        elif action == "get_lease":
            rec = self.leases.get(p["lease_id"])
            if not rec:
                self.send_json({"reply_to": rid, "ok": False, "http_status": 404, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "not found"}})
            else:
                self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "lease": rec}})
        elif action == "send_turn":
            rec = self.leases[p["lease_id"]]
            rec["turn_seq"] += 1
            if p.get("model"):
                rec["model"] = p["model"]
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "lease_id": rec["lease_id"], "turn_seq": rec["turn_seq"], "model": rec["model"]}})
        elif action == "stop_turn":
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "lease_id": p["lease_id"], "stopped": True}})
        elif action == "release_lease":
            self.leases.pop(p["lease_id"], None)
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "lease_id": p["lease_id"]}})
        elif action == "get_usage":
            usage = {
                "fetched_at": int(time.time()),
                "url": "https://gemini.google.com/usage",
                "plan": "PRO",
                "current_pct": 12,
                "current_reset": "Resets at 1:44 PM",
                "weekly_pct": 65,
                "weekly_reset": "Resets Dec 26 at 10:44 PM",
            }
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "cached": False, "usage": usage}})
        elif action in ("warm_status", "replenish_warm"):
            wp = {"target": 1, "tab_id": 77, "ready": True, "hits": 2, "misses": 0, "replenishes": 3, "recycles": 0}
            self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "warm_pool": wp}})

    def _loop(self) -> None:
        try:
            while not self.closed:
                op, data = _read_server_ws_frame(self.sock)
                if op == 0x8:
                    break
                if op == 0x9:
                    self.sock.sendall(_client_ws_frame(0xA, data))
                elif op == 0x1:
                    msg = json.loads(data.decode("utf-8"))
                    self.received.append(msg)
                    if msg.get("type") == "RPC":
                        self._handle_rpc(msg)
        except Exception:
            pass

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


class BridgeRPCTests(unittest.TestCase):
    def _start_bridge(self, ws_wait_sec: float = 0.25, ws_token: str = ""):
        td = pathlib.Path(tempfile.mkdtemp(prefix="gauto-bridge-"))
        cfg = BridgeConfig(state_dir=td, ws_port=0, ws_wait_sec=ws_wait_sec, ping_sec=0.4, ws_token=ws_token)
        bridge = ExtensionBridge(cfg)
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        holder = {}

        def run():
            asyncio.set_event_loop(loop)
            holder["task"] = loop.create_task(bridge.serve())

            async def wait_up():
                while not cfg.sock_path.exists():
                    await asyncio.sleep(0.02)
                ready.set()

            loop.create_task(wait_up())
            try:
                loop.run_until_complete(holder["task"])
            finally:
                loop.close()

        th = threading.Thread(target=run, daemon=True)
        th.start()
        assert ready.wait(timeout=5.0)
        self.addCleanup(lambda: (loop.call_soon_threadsafe(holder["task"].cancel), th.join(timeout=3.0)))
        return td, cfg, bridge

    def _unix_req(self, sock_path: pathlib.Path, method: str, path: str, raw_body: Optional[bytes] = None, json_body=None) -> tuple:
        conn = http.client.HTTPConnection("localhost", timeout=5.0)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        s.connect(str(sock_path))
        conn.sock = s
        body = raw_body if raw_body is not None else (json.dumps(json_body).encode("utf-8") if json_body is not None else None)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        try:
            conn.request(method, path, body=body, headers=headers)
        except BrokenPipeError:
            pass
        resp = conn.getresponse()
        doc = json.loads(resp.read().decode("utf-8"))
        code = resp.status
        conn.close()
        return code, doc

    def test_disconnect_503_routes_concurrent_idem_and_body_guards(self):
        td, cfg, bridge = self._start_bridge(ws_wait_sec=0.15)
        self.assertEqual(os.stat(cfg.sock_path).st_mode & 0o777, 0o600)

        # Disconnected extension returns 503 ERR_EXTENSION_DISCONNECTED
        code, doc = self._unix_req(cfg.sock_path, "GET", "/v1/health")
        self.assertEqual(code, 503)
        self.assertEqual(doc["error"]["code"], "ERR_EXTENSION_DISCONNECTED")

        # Malformed JSON & oversize body guards
        self.assertEqual(self._unix_req(cfg.sock_path, "POST", "/v1/leases", raw_body=b"{bad")[0], 400)
        self.assertEqual(self._unix_req(cfg.sock_path, "POST", "/v1/leases", raw_body=b"x" * (2 * 1024 * 1024 + 10))[0], 413)

        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0, "total_approved": 3}})
        time.sleep(0.1)

        code, h = self._unix_req(cfg.sock_path, "GET", "/v1/health")
        self.assertEqual(code, 200)
        self.assertEqual(h["auth_state"], "OK")
        rc, rdoc = self._unix_req(cfg.sock_path, "POST", "/v1/reload-ext", json_body={})
        self.assertEqual(rc, 404)
        self.assertFalse(rdoc.get("ok", True))

        # Concurrent create_lease with identical request_id coalesces to strictly 1 WS RPC
        peer.rpc_delay = 0.08
        barrier = threading.Barrier(2)
        results = []

        def create_worker():
            barrier.wait()
            results.append(self._unix_req(cfg.sock_path, "POST", "/v1/leases", json_body={"model": "helium", "prompt": "hi", "request_id": "idem-1"}))

        t1, t2 = threading.Thread(target=create_worker), threading.Thread(target=create_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(results[0][0], 201)
        self.assertEqual(results[0][1]["lease_id"], results[1][1]["lease_id"])
        rpc_creates = [m for m in peer.received if m.get("type") == "RPC" and m.get("action") == "create_lease"]
        self.assertEqual(len(rpc_creates), 1)

        lid = results[0][1]["lease_id"]
        peer.rpc_delay = 0.0
        self.assertEqual(self._unix_req(cfg.sock_path, "GET", "/v1/leases")[1]["leases"][0]["lease_id"], lid)
        self.assertEqual(self._unix_req(cfg.sock_path, "GET", f"/v1/leases/{lid}")[1]["lease"]["turn_seq"], 1)
        c_send, d_send = self._unix_req(cfg.sock_path, "POST", f"/v1/leases/{lid}/send", json_body={"prompt": "p2", "model": "carbon", "request_id": "s-1"})
        self.assertEqual((c_send, d_send["turn_seq"], d_send["model"]), (200, 2, "carbon"))
        self.assertEqual(self._unix_req(cfg.sock_path, "POST", f"/v1/leases/{lid}/stop", json_body={})[0], 200)
        self.assertEqual(self._unix_req(cfg.sock_path, "DELETE", f"/v1/leases/{lid}")[0], 200)
        self.assertEqual(self._unix_req(cfg.sock_path, "GET", f"/v1/leases/{lid}")[0], 404)

    def test_breakers_lease_deferral_auto_wake_and_log_rotation(self):
        td, cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)

        # Seed >1.2 MiB events.jsonl and trigger rotation via EVENT frame
        ev_file = td / "events.jsonl"
        ev_file.write_text('{"ts":"t","epoch":1,"kind":"seed","pad":"' + ("a" * 1_200_050) + '"}\n', encoding="utf-8")
        peer.send_json({"type": "EVENT", "kind": "auto_approved", "fields": {"url": "https://gemini.google.com/app/c1"}})
        time.sleep(0.15)
        self.assertLess(ev_file.stat().st_size, 500_000)

        # TTL standby is deferred while active_leases > 0, then fires once active_leases == 0
        (td / "control.json").write_text(json.dumps({"mode": "guard", "ttl_sec": 1, "idle_sec": 0, "max_tabs": 6, "started_at": time.time() - 5}), encoding="utf-8")
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 1}})
        time.sleep(0.5)
        st1 = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st1["mode"], "guard")

        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0}})
        time.sleep(0.5)
        st2 = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertEqual((st2["mode"], st2["running"], st2["stop_reason"], st2["engine"]), ("standby", True, "ttl_expired", "ext-v4"))

        # POST /v1/wake wakes standby -> guard and resets timer so it doesn't immediately re-expire
        (td / "control.json").write_text(json.dumps({"mode": "standby", "ttl_sec": 60, "idle_sec": 0, "max_tabs": 6, "started_at": time.time() - 120}), encoding="utf-8")
        time.sleep(0.5)
        code, woke = self._unix_req(cfg.sock_path, "POST", "/v1/wake", json_body={})
        self.assertEqual((code, woke["mode"], woke["woke"]), (200, "guard", True))
        time.sleep(0.5)
        self.assertEqual(json.loads((td / "status.json").read_text(encoding="utf-8"))["mode"], "guard")

        # CAPTCHA halt immediately enters standby and blocks /v1/wake with 503 ERR_CAPTCHA_HALT
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "captcha_halt": True, "active_leases": 0}})
        time.sleep(0.2)
        c_cap, d_cap = self._unix_req(cfg.sock_path, "POST", "/v1/wake", json_body={})
        self.assertEqual((c_cap, d_cap["error"]["code"]), (503, "ERR_CAPTCHA_HALT"))



    def test_ws_handshake_auth_rejects_bad_origin_path_token(self):
        _td, _cfg, bridge = self._start_bridge(ws_wait_sec=0.3, ws_token="sec_tok_123")
        port = bridge.ws_port_bound
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        cases = [
            f"GET /ws?token=sec_tok_123 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://evil.example\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n",
            f"GET /wrong?token=sec_tok_123 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {ALLOWED_WS_ORIGIN}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n",
            f"GET /ws?token=wrong_tok HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {ALLOWED_WS_ORIGIN}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n",
        ]
        for req in cases:
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s:
                s.sendall(req.encode("ascii"))
                resp = s.recv(1024).decode("latin-1", errors="replace")
                self.assertIn("403 Forbidden", resp)
        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s:
            ok_req = f"GET /ws?token=sec_tok_123 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {ALLOWED_WS_ORIGIN}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            s.sendall(ok_req.encode("ascii"))
            self.assertIn("101 Switching Protocols", s.recv(1024).decode("latin-1", errors="replace"))

    def test_harnesscheck_gate(self):
        import importlib.util
        hc_path = pathlib.Path(__file__).resolve().parent.parent / "ops" / "harnesscheck.py"
        spec = importlib.util.spec_from_file_location("harnesscheck", hc_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        errs = []
        mod.check_agents_md(errs)
        for py_path in mod.discover_py_targets():
            mod.check_python_file(py_path, errs)
        mod.check_all_js(errs)
        self.assertEqual(errs, [])

    def test_harnesscheck_rejects_pixel_threshold_heuristics(self):
        import importlib.util
        hc_path = pathlib.Path(__file__).resolve().parent.parent / "ops" / "harnesscheck.py"
        spec = importlib.util.spec_from_file_location("harnesscheck", hc_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            bad_js = pathlib.Path(tmp) / "bad_sidenav.js"
            bad_js.write_text(
                "if (sidenav.getBoundingClientRect().width < 160) { btn.click(); }\n",
                encoding="utf-8",
            )
            errs = []
            mod.check_js_file(bad_js, False, errs)
            self.assertTrue(
                any("pixel-threshold" in e for e in errs),
                f"Expected pixel-threshold violation, got: {errs}",
            )
            bad_cdp = pathlib.Path(tmp) / "bad_cdp.js"
            bad_cdp.write_text(
                "chrome.debugger.sendCommand(t, 'Runtime.evaluate', { expression: '1+1' });\n",
                encoding="utf-8",
            )
            errs_cdp = []
            mod.check_js_file(bad_cdp, False, errs_cdp)
            self.assertTrue(
                any("Runtime.evaluate" in e for e in errs_cdp),
                f"Expected Runtime.evaluate violation, got: {errs_cdp}",
            )

    def test_runtime_invariants_guard_regressions(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('"BrowserSignin":0', dockerfile)
        entrypoint = (root / "app" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn('/data/profile/Default/Service Worker/ScriptCache', entrypoint)
        self.assertIn('/data/profile/Default/Service Worker/Database', entrypoint)
        self.assertIn('--hide-crash-restore-bubble', entrypoint)
        self.assertNotIn('Default/Cookies', entrypoint)
        content_main = (root / "extension" / "content_main.js").read_text(encoding="utf-8")
        self.assertIn("sidenav-error-action-link", content_main)
        self.assertIn("accounts\\.google\\.com|\\/signin", content_main)
        reflex_core = (root / "extension" / "reflex_core.js").read_text(encoding="utf-8")
        self.assertIn("'fonticon'", reflex_core)
        self.assertIn("'data-mat-icon-name'", reflex_core)
        gauto_src = (root / "gauto").read_text(encoding="utf-8") + (root / "gauto_ops.py").read_text(encoding="utf-8")
        self.assertNotIn("ext_ok = _post_unix_reload_ext", gauto_src)
        self.assertIn("[STALE]", gauto_src)

    def test_diag_ws_frame_and_lifecycle_isolation(self):
        td, _cfg, bridge = self._start_bridge()
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        events_before = (td / "events.jsonl").read_text(encoding="utf-8")
        peer.send_json({
            "type": "DIAG",
            "kind": "card_skipped",
            "severity": "warn",
            "fields": {
                "url": "https://gemini.google.com/app/diag1234",
                "title": "Diag Test",
                "reason": "button_not_visible",
                "snippet": "Confirm action",
            },
        })
        diag_file = td / "diagnostics.jsonl"
        deadline = time.time() + 3.0
        rows = []
        while time.time() < deadline:
            if diag_file.exists():
                rows = [json.loads(ln) for ln in diag_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if any(r.get("kind") == "card_skipped" for r in rows):
                    break
            time.sleep(0.05)
        kinds = [r.get("kind") for r in rows]
        self.assertIn("bridge_ws_connected", kinds)
        self.assertIn("card_skipped", kinds)
        card_row = next(r for r in rows if r.get("kind") == "card_skipped")
        self.assertEqual(card_row.get("chat_id"), "diag1234")
        self.assertEqual(events_before, (td / "events.jsonl").read_text(encoding="utf-8"))
        peer.close()
        deadline = time.time() + 3.0
        while time.time() < deadline:
            rows = [json.loads(ln) for ln in diag_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if any(r.get("kind") == "bridge_ws_disconnected" for r in rows):
                break
            time.sleep(0.05)
        self.assertTrue(any(r.get("kind") == "bridge_ws_disconnected" for r in rows))

    def test_signed_in_account_status_and_no_authuser(self):
        td, _cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        self.assertNotIn("authuser", bridge._mode_frame())

        peer.send_json({
            "type": "STATUS_PUSH",
            "summary": {"auth_state": "OK", "active_leases": 0, "signed_in_account": "  Bob   Smith  "},
        })
        time.sleep(0.15)
        st = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertNotIn("authuser", st)
        self.assertEqual(st["signed_in_account"], "Bob Smith")

        peer.send_json({
            "type": "STATUS_PUSH",
            "summary": {"auth_state": "OK", "active_leases": 0, "signed_in_account": "Z" * 80},
        })
        time.sleep(0.15)
        st = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["signed_in_account"], "Z" * 60)

        peer.send_json({
            "type": "STATUS_PUSH",
            "summary": {"auth_state": "AUTH_REQUIRED", "active_leases": 0, "signed_in_account": "Bob Smith"},
        })
        time.sleep(0.15)
        st = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertIsNone(st["signed_in_account"])

    def test_no_authuser_or_u_n_routing_and_manifest_version(self):
        import re
        root = pathlib.Path(__file__).resolve().parent.parent
        targets = [root / "gauto", root / "app" / "bridge.py", *sorted((root / "extension").glob("*.js"))]
        bad_re = re.compile(r"--authuser|authuser|authUser|GAUTO_AUTHUSER|/u/\\d|/u/\d")
        hits = []
        for path in targets:
            for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if bad_re.search(line):
                    hits.append(f"{path.relative_to(root)}:{idx}: {line.strip()}")
        self.assertEqual(hits, [], msg="Unexpected authuser / /u/N references:\n" + "\n".join(hits))
        manifest = json.loads((root / "extension" / "manifest.json").read_text(encoding="utf-8"))
        ver = manifest["version"]
        self.assertRegex(ver, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(p) for p in ver.split(".")), (4, 0, 31))

    def test_attach_lease_wakes_coalesces_and_forwards_errors(self):
        _td, cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        bridge.mode = "standby"
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0}})
        time.sleep(0.05)

        url = "https://gemini.google.com/app/existing_abc"
        st1, d1 = self._unix_req(cfg.sock_path, "POST", "/v1/leases/attach", json_body={"chat_url": url, "request_id": "att-req-1"})
        self.assertEqual(st1, 201)
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["chat_url"], url)
        self.assertEqual(d1["latest_response"], "Existing answer.")
        self.assertEqual(bridge.mode, "guard", "POST /v1/leases/attach must wake supervisor from standby")

        # Duplicate request_id coalesces without sending a second RPC
        st2, d2 = self._unix_req(cfg.sock_path, "POST", "/v1/leases/attach", json_body={"chat_url": url, "request_id": "att-req-1"})
        self.assertEqual(st2, 201)
        self.assertEqual(d2["lease_id"], d1["lease_id"])
        attach_rpcs = [m for m in peer.received if m.get("type") == "RPC" and m.get("action") == "attach_lease"]
        self.assertEqual(len(attach_rpcs), 1)

        # New request_id for already-leased URL returns 409 ERR_ALREADY_LEASED with existing_lease_id
        st3, d3 = self._unix_req(cfg.sock_path, "POST", "/v1/leases/attach", json_body={"chat_url": url, "request_id": "att-req-2"})
        self.assertEqual(st3, 409)
        self.assertFalse(d3["ok"])
        self.assertEqual(d3["error"]["code"], "ERR_ALREADY_LEASED")
        self.assertEqual(d3["error"]["existing_lease_id"], d1["lease_id"])

        # Invalid URL returns 400 ERR_INVALID_CHAT_URL
        st4, d4 = self._unix_req(cfg.sock_path, "POST", "/v1/leases/attach", json_body={"chat_url": "https://evil.com/app/abc"})
        self.assertEqual(st4, 400)
        self.assertEqual(d4["error"]["code"], "ERR_INVALID_CHAT_URL")

    def test_upload_files_validation_and_rpc_forwarding(self):
        td, cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0}})
        time.sleep(0.05)

        up1 = td / "uploads" / "req-1" / "report.txt"
        up1.parent.mkdir(parents=True, exist_ok=True)
        up1.write_text("secret-payload-never-in-rpc", encoding="utf-8")
        up2 = td / "uploads" / "req-2" / "patch.diff"
        up2.parent.mkdir(parents=True, exist_ok=True)
        up2.write_text("diff-body", encoding="utf-8")

        st1, d1 = self._unix_req(
            cfg.sock_path,
            "POST",
            "/v1/leases",
            json_body={"model": "neon", "prompt": "Review file", "files": [str(up1)]},
        )
        self.assertEqual(st1, 201)
        self.assertTrue(d1["ok"])
        create_rpcs = [m for m in peer.received if m.get("type") == "RPC" and m.get("action") == "create_lease"]
        self.assertEqual(create_rpcs[-1]["payload"]["files"], [str(up1.resolve())])

        lid = d1["lease_id"]
        st2, d2 = self._unix_req(
            cfg.sock_path,
            "POST",
            f"/v1/leases/{lid}/send",
            json_body={"prompt": "Second file", "files": [str(up2)]},
        )
        self.assertEqual(st2, 200)
        self.assertTrue(d2["ok"])
        send_rpcs = [m for m in peer.received if m.get("type") == "RPC" and m.get("action") == "send_turn"]
        self.assertEqual(send_rpcs[-1]["payload"]["files"], [str(up2.resolve())])

        bad_cases = [
            ("not-a-list", "ERR_INVALID_FILES"),
            (["/etc/passwd"], "ERR_INVALID_FILES"),
            ([str(td / "uploads" / ".." / "status.json")], "ERR_INVALID_FILES"),
            ([str(td / "uploads" / "req-1" / "missing.txt")], "ERR_UPLOAD_FILE_NOT_FOUND"),
        ]
        for bad_files, expected_code in bad_cases:
            st_err, d_err = self._unix_req(
                cfg.sock_path,
                "POST",
                "/v1/leases",
                json_body={"model": "neon", "prompt": "Bad", "files": bad_files},
            )
            self.assertEqual(st_err, 400)
            self.assertEqual(d_err["error"]["code"], expected_code)

    def test_idle_timeout_wake_renewal_and_usage_rpc(self):
        td, cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        stale_ts = time.time() - 3600
        bridge.ttl_sec, bridge.idle_sec = 7200, 120
        bridge.mode_started_ts = stale_ts
        bridge.summary["last_activity_ts"] = stale_ts
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0, "last_activity_ts": stale_ts}})
        time.sleep(0.1)
        self.assertEqual((bridge.mode, bridge.standby_reason), ("standby", "idle_timeout"))

        # Waking from idle_timeout must refresh last_activity_ts so it does NOT re-enter standby
        st_w, d_w = self._unix_req(cfg.sock_path, "POST", "/v1/wake", json_body={})
        self.assertEqual(st_w, 200)
        self.assertTrue(d_w["woke"])
        self.assertTrue(d_w["renewed"])
        time.sleep(0.45)
        self.assertEqual((bridge.mode, bridge.standby_reason), ("guard", None))

        # Proactive POST /v1/wake while already in guard renews mode_started_ts without flipping woke
        bridge.mode_started_ts = time.time() - 7000
        st_r, d_r = self._unix_req(cfg.sock_path, "POST", "/v1/wake", json_body={})
        self.assertEqual(st_r, 200)
        self.assertFalse(d_r["woke"])
        self.assertTrue(d_r["renewed"])
        self.assertLess(time.time() - bridge.mode_started_ts, 5.0)

        # POST /v1/usage forwards RPC and persists usage into status.json
        st_u, d_u = self._unix_req(cfg.sock_path, "POST", "/v1/usage", json_body={"force": True})
        self.assertEqual(st_u, 200)
        self.assertEqual(d_u["usage"]["current_pct"], 12)
        st_disk = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st_disk["usage"]["current_pct"], 12)
        self.assertEqual(st_disk["usage"]["weekly_pct"], 65)

    def test_warm_pool_status_passthrough_and_endpoints(self):
        td, cfg, bridge = self._start_bridge(ws_wait_sec=0.2)
        peer = FakeExtensionPeer(bridge.ws_port_bound)
        self.addCleanup(peer.close)
        warm_snap = {"target": 1, "tab_id": 77, "ready": True, "age_s": 14, "hits": 2, "misses": 0}
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0, "warm_pool": warm_snap}})
        time.sleep(0.1)

        st_disk = json.loads((td / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st_disk["warm_pool"]["tab_id"], 77)
        self.assertTrue(st_disk["warm_pool"]["ready"])

        st_h, d_h = self._unix_req(cfg.sock_path, "GET", "/v1/health")
        self.assertEqual(st_h, 200)
        self.assertEqual(d_h["warm_pool"]["tab_id"], 77)

        st_w, d_w = self._unix_req(cfg.sock_path, "GET", "/v1/warm")
        self.assertEqual(st_w, 200)
        self.assertTrue(d_w["warm_pool"]["ready"])

        st_r, d_r = self._unix_req(cfg.sock_path, "POST", "/v1/warm/replenish", json_body={"force": True})
        self.assertEqual(st_r, 200)
        self.assertEqual(d_r["warm_pool"]["replenishes"], 3)

        # Quota >= 80% gates replenish cleanly without waking or spawning
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0, "usage": {"current_pct": 85}, "warm_pool": warm_snap}})
        time.sleep(0.1)
        st_hot, d_hot = self._unix_req(cfg.sock_path, "POST", "/v1/warm/replenish", json_body={"force": True})
        self.assertEqual(st_hot, 200)
        self.assertTrue(d_hot.get("skipped"))
        self.assertEqual(d_hot.get("reason"), "quota_hot")

        # Quota < 80% allows replenish again
        peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "active_leases": 0, "usage": {"current_pct": 40}, "warm_pool": warm_snap}})
        time.sleep(0.1)
        st_ok, d_ok = self._unix_req(cfg.sock_path, "POST", "/v1/warm/replenish", json_body={"force": True})
        self.assertEqual(st_ok, 200)
        self.assertFalse(d_ok.get("skipped", False))
        self.assertEqual(d_ok["warm_pool"]["replenishes"], 3)

    def test_dead_stream_refreshes_24h_excludes_old_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = pathlib.Path(tmp)
            now = time.time()
            ev_lines = [
                json.dumps({"epoch": now - 90000, "kind": "dead_stream_refreshed"}),
                json.dumps({"epoch": now - 86500, "kind": "remote_stall_refreshed"}),
                json.dumps({"epoch": now - 3600, "kind": "dead_stream_refreshed"}),
                json.dumps({"epoch": now - 120, "kind": "remote_stall_refreshed"}),
                json.dumps({"epoch": now - 60, "kind": "auto_approved"}),
            ]
            (td / "events.jsonl").write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
            (td / "status.json").write_text(json.dumps({"total_dead_stream_refreshes": 253}), encoding="utf-8")
            cfg = BridgeConfig(state_dir=td, sock_path=td / "s.sock", ws_port=0)
            bridge = ExtensionBridge(cfg)
            bridge.write_status()
            st = json.loads((td / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(st["total_dead_stream_refreshes"], 253)
            self.assertEqual(st["dead_stream_refreshes_24h"], 2)
            bridge.log_event("dead_stream_refreshed")
            bridge.write_status()
            st2 = json.loads((td / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(st2["dead_stream_refreshes_24h"], 3)

    def test_norn05_persistent_guard_defaults_and_startup_mode_started_ts_reset(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            td = pathlib.Path(tmp)
            cfg = BridgeConfig(state_dir=td, sock_path=td / "s.sock", ws_port=0)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GAUTO_TTL_SEC", None)
                os.environ.pop("GAUTO_IDLE_SEC", None)
                bridge_default = ExtensionBridge(cfg)
            self.assertEqual((bridge_default.ttl_sec, bridge_default.idle_sec), (0, 0))
            self.assertIsNone(bridge_default._evaluate_breaker_reason(time.time() + 100_000))

            stale_ts = time.time() - 86400
            (td / "control.json").write_text(
                json.dumps({"mode": "guard", "ttl_sec": 3600, "idle_sec": 0, "max_tabs": 6, "started_at": stale_ts}),
                encoding="utf-8",
            )
            before = time.time()
            bridge_restart = ExtensionBridge(cfg)
            after = time.time()
            self.assertGreaterEqual(bridge_restart.mode_started_ts, before - 0.1)
            self.assertLessEqual(bridge_restart.mode_started_ts, after + 0.1)
            self.assertIsNone(bridge_restart._evaluate_breaker_reason(after))


if __name__ == "__main__":
    unittest.main()
