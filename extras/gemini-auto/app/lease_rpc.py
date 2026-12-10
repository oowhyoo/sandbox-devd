import http.server
import json
import os
import pathlib
import secrets
import socketserver
import threading
import time
from typing import Callable, Optional

from cdp_port import TurnActuationSpec
from tab_health import _TabState, is_captcha_url
from tab_pool import SessionPool

DIFFICULTY_MODE_IDS = {
    "simple": "56fdd199312815e2",
    "standard": "797f3d0293f288ad",
    "hard": "95a4c0abcba24364",
}


class LeaseError(Exception):
    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message


def _is_quiet_for_settlement(tab: _TabState, now: float) -> bool:
    if not tab.saw_turn_activity or tab.active_streams or tab.has_pending_card:
        return False
    return not (tab.last_click_ts > 0 and (now - tab.last_click_ts) < 10.0)


def compute_lease_status(tab: Optional[_TabState], pool_auth_state: str, now: float) -> str:
    if tab is None:
        return "TAB_CLOSED"
    if tab.captcha_challenge or is_captcha_url(tab.url):
        return "CAPTCHA_HALT"
    if tab.auth_required or pool_auth_state == "AUTH_REQUIRED":
        return "AUTH_REQUIRED"
    if _is_quiet_for_settlement(tab, now):
        if tab.page_phase == "COMPLETED":
            return "TURN_COMPLETED"
        if tab.page_phase == "SETTLING":
            return "SETTLING"
    if tab.saw_turn_activity or tab.is_generating or bool(tab.active_streams):
        return "RUNNING"
    return "STARTING"


class LeaseManager:
    def __init__(self, pool: SessionPool, wakeup_cb: Optional[Callable[[], None]] = None):
        self.pool = pool
        self._wakeup = wakeup_cb or (lambda: None)
        self._baseline_resp: dict = {}

    def _validate_difficulty(self, difficulty: str) -> str:
        key = (difficulty or "standard").strip().lower()
        if key not in DIFFICULTY_MODE_IDS:
            raise LeaseError(400, "ERR_INVALID_DIFFICULTY", f"unsupported difficulty: {difficulty}")
        return key

    def _require_prompt(self, prompt: str) -> str:
        val = (prompt or "").strip()
        if not val:
            raise LeaseError(400, "ERR_EMPTY_PROMPT", "prompt is required")
        return val

    def _notify(self):
        self.pool.mark_dirty()
        self._wakeup()

    def _schedule_async_rename(self, lease_id: str, title: str) -> None:
        clean = (title or "").strip()[:120]
        if not clean:
            return
        tab = self.pool.get_leased_tab(lease_id)
        if tab:
            tab.desired_title = clean
        threading.Thread(target=self._async_rename_loop, args=(lease_id, clean), daemon=True).start()

    def _async_rename_loop(self, lease_id: str, target_title: str) -> None:
        deadline = time.time() + 45.0
        renamed_once = False
        while time.time() < deadline:
            tab = self.pool.get_leased_tab(lease_id)
            if not tab or tab.desired_title != target_title:
                return
            if "/app/" not in (tab.url or ""):
                self._refresh_from_dom(tab)
            if "/app/" in (tab.url or "") and self.pool.browser.rename_chat(tab.session_id, tab.url, target_title):
                tab.title = target_title
                self._notify()
                if renamed_once:
                    return
                renamed_once = True
                time.sleep(8.0)
                continue
            time.sleep(1.5)

    def create_lease(self, difficulty: str, prompt: str, title: str = "") -> dict:
        diff = self._validate_difficulty(difficulty)
        clean_prompt = self._require_prompt(prompt)
        lease_id = f"ls_{secrets.token_hex(6)}"
        hub_sid = self.pool.hub_session_id()
        try:
            tab = self.pool.reserve_lease_tab(lease_id, difficulty=diff)
        except BufferError as exc:
            raise LeaseError(429, "ERR_LEASE_CAPACITY", str(exc)) from exc
        except PermissionError as exc:
            raise LeaseError(503, str(exc), str(exc)) from exc
        tab.turn_seq = 1
        tab.saw_turn_activity = False
        tab.page_phase = "STARTING"
        try:
            act = self.pool.browser.actuate_lease_turn(TurnActuationSpec(
                session_id=tab.session_id, prompt=clean_prompt, mode_id=DIFFICULTY_MODE_IDS[diff],
                hub_session_id=hub_sid, is_new_tab=True, interrupt=False,
            ))
        except Exception as exc:
            self.pool.release_lease_tab(lease_id)
            raise LeaseError(502, "ERR_ACTUATION_FAILED", str(exc)) from exc
        if act.get("chat_url"):
            tab.url = tab.intended_url = str(act["chat_url"])
        self._baseline_resp[lease_id] = int(act.get("resp_count_before") or 0)
        if title:
            self._schedule_async_rename(lease_id, title)
        self._notify()
        return {"ok": True, "lease_id": lease_id, "target_id": tab.target_id, "chat_url": tab.url, "difficulty": diff, "turn_seq": tab.turn_seq, "desired_title": tab.desired_title}

    def send_turn(self, lease_id: str, prompt: str, difficulty: Optional[str] = None, interrupt: bool = False, title: str = "") -> dict:
        clean_prompt = self._require_prompt(prompt)
        tab = self.pool.get_leased_tab(lease_id)
        if not tab:
            raise LeaseError(404, "ERR_LEASE_NOT_FOUND", f"unknown lease_id: {lease_id}")
        if tab.captcha_challenge or is_captcha_url(tab.url):
            raise LeaseError(503, "ERR_CAPTCHA_HALT", "captcha challenge active")
        if tab.auth_required or self.pool.auth_state == "AUTH_REQUIRED":
            raise LeaseError(503, "ERR_AUTH_REQUIRED", "Google session signed out")
        new_diff = self._validate_difficulty(difficulty) if difficulty else tab.difficulty
        mode_id = DIFFICULTY_MODE_IDS[new_diff] if new_diff != tab.difficulty else ""
        tab.difficulty = new_diff
        tab.turn_seq += 1
        tab.saw_turn_activity = False
        tab.page_phase = "STARTING"
        try:
            act = self.pool.browser.actuate_lease_turn(TurnActuationSpec(
                session_id=tab.session_id, prompt=clean_prompt, mode_id=mode_id,
                hub_session_id="", is_new_tab=False, interrupt=bool(interrupt),
            ))
        except Exception as exc:
            raise LeaseError(502, "ERR_ACTUATION_FAILED", str(exc)) from exc
        self._baseline_resp[lease_id] = int(act.get("resp_count_before") or 0)
        if title:
            self._schedule_async_rename(lease_id, title)
        self._notify()
        return {"ok": True, "lease_id": lease_id, "turn_seq": tab.turn_seq, "difficulty": tab.difficulty, "desired_title": tab.desired_title}

    def stop_turn(self, lease_id: str) -> dict:
        tab = self.pool.get_leased_tab(lease_id)
        if not tab:
            raise LeaseError(404, "ERR_LEASE_NOT_FOUND", f"unknown lease_id: {lease_id}")
        stopped = self.pool.browser.stop_generation(tab.session_id)
        self._notify()
        return {"ok": True, "lease_id": lease_id, "stopped": stopped}

    def _refresh_from_dom(self, tab: _TabState):
        try:
            snap = self.pool.browser.evaluate(tab.session_id, "window.__gautoCtl && window.__gautoCtl.getTurnSnapshot()", timeout=3.0)
        except Exception:
            return
        if not isinstance(snap, dict):
            return
        if snap.get("url"):
            tab.url = str(snap["url"])
        if snap.get("title"):
            tab.title = str(snap["title"])
        if snap.get("phase"):
            tab.page_phase = str(snap["phase"])
        tab.is_generating = bool(snap.get("isGenerating"))
        tab.has_pending_card = bool(snap.get("anyPendingCard"))
        if snap.get("latestResponse") is not None:
            tab.latest_response = str(snap["latestResponse"])
        base_cnt = self._baseline_resp.get(tab.lease_id, 0)
        if tab.is_generating or tab.page_phase in ("RUNNING", "SETTLING") or int(snap.get("respCount") or 0) > base_cnt:
            tab.saw_turn_activity = True

    def serialize_lease(self, tab: _TabState, refresh_dom: bool = True, now: Optional[float] = None) -> dict:
        if refresh_dom:
            self._refresh_from_dom(tab)
        ts = now if now is not None else time.time()
        status = compute_lease_status(tab, self.pool.auth_state, ts)
        return {
            "lease_id": tab.lease_id,
            "target_id": tab.target_id,
            "chat_url": tab.url,
            "title": tab.title,
            "difficulty": tab.difficulty,
            "status": status,
            "page_phase": tab.page_phase,
            "turn_seq": tab.turn_seq,
            "approvals": tab.approvals_count,
            "active_streams": len(tab.active_streams),
            "is_generating": tab.is_generating,
            "has_pending_card": tab.has_pending_card,
            "latest_response": tab.latest_response,
        }

    def get_lease(self, lease_id: str, refresh_dom: bool = True) -> dict:
        tab = self.pool.get_leased_tab(lease_id)
        if not tab:
            raise LeaseError(404, "ERR_LEASE_NOT_FOUND", f"unknown lease_id: {lease_id}")
        return {"ok": True, "lease": self.serialize_lease(tab, refresh_dom=refresh_dom)}

    def ensure_ready(self, wake: bool = True) -> dict:
        if any(t.captcha_challenge or is_captcha_url(t.url) for t in self.pool._tabs()):
            raise LeaseError(503, "ERR_CAPTCHA_HALT", "captcha challenge active")
        if self.pool.auth_state == "AUTH_REQUIRED":
            raise LeaseError(503, "ERR_AUTH_REQUIRED", "Google session signed out")
        woke = False
        if wake and self.pool.mode == "standby":
            self.pool.set_guard_mode("guard", force=True, now=time.time())
            self.pool._emit("rpc_auto_woke_guard")
            self._notify()
            woke = True
        return {
            "ok": True,
            "mode": self.pool.mode,
            "woke": woke,
            "auth_state": self.pool.auth_state,
            "active_leases": self.pool.active_lease_count(),
        }

    def list_leases(self, refresh_dom: bool = False) -> dict:
        leases = [self.serialize_lease(t, refresh_dom=refresh_dom) for t in self.pool.list_leased_tabs()]
        return {"ok": True, "leases": leases}

    def release_lease(self, lease_id: str) -> dict:
        self._baseline_resp.pop(lease_id, None)
        if not self.pool.release_lease_tab(lease_id):
            raise LeaseError(404, "ERR_LEASE_NOT_FOUND", f"unknown lease_id: {lease_id}")
        self._notify()
        return {"ok": True, "lease_id": lease_id}


class _ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _parse_json_body(handler: http.server.BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or "0")
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    return json.loads(raw.decode("utf-8")) if raw else {}


def _write_json(handler: http.server.BaseHTTPRequestHandler, status: int, doc: dict):
    body = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _dispatch_member_route(manager: LeaseManager, method: str, tail: list, body: dict) -> Optional[tuple]:
    lid = tail[0]
    if len(tail) == 1:
        handlers = {
            "GET": lambda: (200, manager.get_lease(lid, refresh_dom=True)),
            "DELETE": lambda: (200, manager.release_lease(lid)),
        }
        fn = handlers.get(method)
        return fn() if fn else None
    if len(tail) == 2 and method == "POST":
        actions = {
            "send": lambda: (200, manager.send_turn(lid, body.get("prompt", ""), body.get("difficulty"), bool(body.get("interrupt")), title=str(body.get("title") or ""))),
            "stop": lambda: (200, manager.stop_turn(lid)),
        }
        fn = actions.get(tail[1])
        return fn() if fn else None
    return None


_SYS_WAKE_ROUTES = {("GET", "health"): False, ("POST", "wake"): True}


def _dispatch_lease_route(manager: LeaseManager, method: str, path: str, body: dict) -> tuple:
    clean = path.split("?", 1)[0].rstrip("/")
    parts = [p for p in clean.split("/") if p]
    if len(parts) == 2 and parts[0] == "v1" and (method, parts[1]) in _SYS_WAKE_ROUTES:
        return 200, manager.ensure_ready(wake=_SYS_WAKE_ROUTES[(method, parts[1])])
    if parts == ["v1", "leases"]:
        if method == "GET":
            return 200, manager.list_leases(refresh_dom=False)
        if method == "POST":
            return 201, manager.create_lease(body.get("difficulty", "standard"), body.get("prompt", ""), title=str(body.get("title") or ""))
    elif len(parts) in (3, 4) and parts[:2] == ["v1", "leases"]:
        out = _dispatch_member_route(manager, method, parts[2:], body)
        if out is not None:
            return out
    raise LeaseError(404, "ERR_NOT_FOUND", f"unknown route: {method} {clean}")


class LeaseRPCServer:
    def __init__(self, manager: LeaseManager, sock_path: pathlib.Path):
        self.manager = manager
        self.sock_path = pathlib.Path(sock_path)
        self._srv: Optional[_ThreadingUnixHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.sock_path.unlink()
        except FileNotFoundError:
            pass
        mgr = self.manager

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _handle(self, method: str):
                try:
                    payload = _parse_json_body(self) if method == "POST" else {}
                    code, doc = _dispatch_lease_route(mgr, method, self.path, payload)
                    _write_json(self, code, doc)
                except LeaseError as exc:
                    _write_json(self, exc.http_status, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
                except Exception as exc:
                    _write_json(self, 500, {"ok": False, "error": {"code": "ERR_INTERNAL", "message": str(exc)}})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

        self._srv = _ThreadingUnixHTTPServer(str(self.sock_path), Handler)
        os.chmod(self.sock_path, 0o600)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None
        try:
            self.sock_path.unlink()
        except OSError:
            pass
