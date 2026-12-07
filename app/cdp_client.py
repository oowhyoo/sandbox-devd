import base64
import json
import os
import queue
import socket
import struct
import threading
import urllib.parse
import urllib.request


def discover_browser_ws(port=9222, timeout=2.0):
    url = f"http://127.0.0.1:{port}/json/version"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        info = json.loads(resp.read().decode("utf-8"))
        return info["webSocketDebuggerUrl"]


class CDPConnection:
    def __init__(self, ws_url, on_event=None, on_close=None):
        self.ws_url = ws_url
        self.on_event = on_event
        self.on_close = on_close
        self._sock = None
        self._rx_buf = bytearray()
        self._tx_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending = {}
        self._seq = 0
        self.closed = False
        self._connect()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _connect(self):
        u = urllib.parse.urlparse(self.ws_url)
        sock = socket.create_connection((u.hostname or "127.0.0.1", u.port or 9222), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during WebSocket handshake")
            buf += chunk
        hdr_bytes, rest = buf.split(b"\r\n\r\n", 1)
        status_line = hdr_bytes.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in status_line:
            sock.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")
        sock.settimeout(None)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 10, 0))
        except OSError:
            pass
        self._sock = sock
        self._rx_buf.extend(rest)

    def _send_frame(self, opcode, payload_bytes):
        mask = os.urandom(4)
        n = len(payload_bytes)
        b1 = 0x80 | (opcode & 0x0F)
        if n < 126:
            hdr = struct.pack("!BB", b1, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", b1, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", b1, 0x80 | 127, n)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload_bytes))
        with self._tx_lock:
            self._sock.sendall(hdr + mask + masked)

    def _read_exact(self, count):
        while len(self._rx_buf) < count:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("WebSocket closed")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:count])
        del self._rx_buf[:count]
        return out

    def _read_frame(self):
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _dispatch_message(self, payload):
        msg = json.loads(payload.decode("utf-8", errors="replace"))
        msg_id = msg.get("id")
        if msg_id is not None:
            with self._pending_lock:
                q = self._pending.pop(msg_id, None)
            if q is not None:
                q.put(msg)
            return
        if self.on_event:
            try:
                self.on_event(msg)
            except Exception:
                pass

    def _handle_data_frame(self, fin, opcode, payload, frag_state):
        frag_op, frag_buf = frag_state
        if opcode == 0x1:
            if fin and frag_op is None:
                self._dispatch_message(payload)
                return None, frag_buf
            return 0x1, bytearray(payload)
        if opcode == 0x0 and frag_op == 0x1:
            frag_buf.extend(payload)
            if fin:
                full = bytes(frag_buf)
                frag_buf.clear()
                self._dispatch_message(full)
                return None, frag_buf
        return frag_op, frag_buf

    def _read_loop(self):
        frag_state = (None, bytearray())
        try:
            while not self.closed:
                fin, opcode, payload = self._read_frame()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    self._send_frame(0xA, payload)
                elif opcode in (0x0, 0x1):
                    frag_state = self._handle_data_frame(fin, opcode, payload, frag_state)
        except Exception:
            pass
        finally:
            self._shutdown_pending()

    def _shutdown_pending(self):
        with self._pending_lock:
            self.closed = True
            for q in self._pending.values():
                q.put({"error": {"message": "connection_closed"}})
            self._pending.clear()
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                pass

    def call(self, method, params=None, session_id=None, timeout=8.0):
        q = queue.Queue(maxsize=1)
        with self._pending_lock:
            if self.closed:
                raise ConnectionError("CDP connection is closed")
            self._seq += 1
            cid = self._seq
            self._pending[cid] = q
        pkt = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            pkt["sessionId"] = session_id
        try:
            self._send_frame(0x1, json.dumps(pkt).encode("utf-8"))
        except Exception:
            with self._pending_lock:
                self._pending.pop(cid, None)
            raise
        try:
            res = q.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(cid, None)
            raise TimeoutError(f"CDP timeout on {method}")
        if "error" in res:
            raise RuntimeError(f"CDP error on {method}: {res['error']}")
        return res.get("result", {})

    def close(self):
        self.closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass
