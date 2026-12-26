import http.client
import json
import pathlib
import socket
from typing import Optional


class UnixLeaseClient:
    def __init__(self, sock_path: pathlib.Path, timeout: float = 60.0):
        self.sock_path = pathlib.Path(sock_path)
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> tuple:
        if not self.sock_path.exists():
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE", "message": f"missing socket: {self.sock_path}"}}
        conn = http.client.HTTPConnection("localhost", timeout=self.timeout)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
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

    def health(self) -> tuple:
        return self._request("GET", "/v1/health")

    def wake_supervisor(self) -> tuple:
        return self._request("POST", "/v1/wake", {})

    def get_usage(self, force: bool = False, max_age_sec: int = 60) -> tuple:
        return self._request("POST", "/v1/usage", {"force": bool(force), "max_age_sec": int(max_age_sec)})

    def create_lease(
        self,
        model: str,
        prompt: str,
        *,
        title: str = "",
        request_id: str = "",
        idle_timeout_sec: Optional[int] = None,
        files: Optional[list] = None,
    ) -> tuple:
        payload = {"model": model, "prompt": prompt}
        if title:
            payload["title"] = title
        if request_id:
            payload["request_id"] = request_id
        if idle_timeout_sec is not None:
            payload["idle_timeout_sec"] = int(idle_timeout_sec)
        if files:
            payload["files"] = [str(f) for f in files if str(f).strip()]
        return self._request("POST", "/v1/leases", payload)

    def attach_lease(self, chat_url: str, idle_timeout_sec: Optional[int] = None, request_id: str = "") -> tuple:
        payload = {"chat_url": chat_url}
        if idle_timeout_sec is not None:
            payload["idle_timeout_sec"] = int(idle_timeout_sec)
        if request_id:
            payload["request_id"] = request_id
        return self._request("POST", "/v1/leases/attach", payload)

    def send_turn(
        self,
        lease_id: str,
        prompt: str,
        *,
        model: Optional[str] = None,
        interrupt: bool = False,
        title: str = "",
        request_id: str = "",
        files: Optional[list] = None,
    ) -> tuple:
        payload = {"prompt": prompt, "interrupt": bool(interrupt)}
        if model:
            payload["model"] = model
        if title:
            payload["title"] = title
        if request_id:
            payload["request_id"] = request_id
        if files:
            payload["files"] = [str(f) for f in files if str(f).strip()]
        return self._request("POST", f"/v1/leases/{lease_id}/send", payload)

    def stop_turn(self, lease_id: str) -> tuple:
        return self._request("POST", f"/v1/leases/{lease_id}/stop", {})

    def get_lease(self, lease_id: str) -> tuple:
        return self._request("GET", f"/v1/leases/{lease_id}")

    def list_leases(self) -> tuple:
        return self._request("GET", "/v1/leases")

    def release_lease(self, lease_id: str) -> tuple:
        return self._request("DELETE", f"/v1/leases/{lease_id}")
