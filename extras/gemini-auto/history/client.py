import http.client
import json
import pathlib
import re
import socket
from typing import Optional
from urllib.parse import urlparse

CHAT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,128}$")
CHAT_PATH_RE = re.compile(r"^/app/([a-zA-Z0-9_-]{4,128})$")


class HistoryError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def extract_chat_id_from_url(url: str) -> str:
    if not url:
        return ""
    path = urlparse(url).path.rstrip("/")
    match = CHAT_PATH_RE.match(path)
    return match.group(1) if match else ""


class HistoryClient:
    def __init__(self, sock_path: pathlib.Path, status_file: Optional[pathlib.Path] = None, timeout: float = 300.0):
        self.sock_path = pathlib.Path(sock_path)
        self.status_file = pathlib.Path(status_file) if status_file else self.sock_path.parent / "status.json"
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None, req_timeout: float = 0.0) -> tuple:
        if not self.sock_path.exists():
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE", "message": f"missing socket: {self.sock_path}"}}
        eff_timeout = max(self.timeout, req_timeout)
        conn = http.client.HTTPConnection("localhost", timeout=eff_timeout)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(eff_timeout)
        try:
            sock.connect(str(self.sock_path))
            conn.sock = sock
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
        except OSError as exc:
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_UNREACHABLE", "message": str(exc)}}
        finally:
            try:
                conn.close()
            except Exception:
                pass
        try:
            doc = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            doc = {"ok": False, "error": {"code": "ERR_BAD_JSON", "message": raw[:240]}}
        return status, doc

    def list_chats(self, max_items: int = 0, scroll_delay_ms: int = 650, idle_rounds: int = 3) -> tuple:
        payload = {"max_items": max_items, "scroll_delay_ms": scroll_delay_ms, "idle_rounds": idle_rounds}
        return self._request("POST", "/v1/history/list", payload)

    def export_chat(self, chat_id: str, timeout_ms: int = 15000, scroll_timeout_ms: int = 360000) -> tuple:
        payload = {"chat_id": chat_id, "timeout_ms": timeout_ms, "scroll_timeout_ms": scroll_timeout_ms}
        return self._request("POST", "/v1/history/export", payload, req_timeout=scroll_timeout_ms / 1000.0 + 60.0)

    def delete_chat(self, chat_id: str, allow_pinned: bool = False) -> tuple:
        return self._request("POST", "/v1/history/delete", {"chat_id": chat_id, "allow_pinned": bool(allow_pinned)})

    def read_active_guards(self) -> dict:
        protected = {}
        if not self.status_file.exists():
            return protected
        try:
            doc = json.loads(self.status_file.read_text(encoding="utf-8"))
        except Exception:
            return protected
        for tab in doc.get("tabs") or []:
            role = str(tab.get("role") or "PASSIVE").upper()
            cid = extract_chat_id_from_url(str(tab.get("url") or ""))
            if not cid:
                cid = extract_chat_id_from_url(str(tab.get("intended_url") or ""))
            if cid:
                protected[cid] = f"active_{role.lower()}_tab"
        return protected
