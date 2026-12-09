import collections, json, threading, time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

def norm_url(u: str) -> str: return (u or "").split("?")[0].rstrip("/")

def is_captcha_url(u: str) -> bool:
    low = (u or "").lower()
    return "/sorry/" in low or "/sorry?" in low or "recaptcha" in low

def _is_watchable_url(url: str, app_origin: str) -> bool:
    if not url or url.startswith(("devtools://", "chrome-extension://")):
        return False
    return url.startswith(app_origin) or "accounts.google.com" in url or is_captcha_url(url) or url == "about:blank"

@dataclass
class PoolConfig:
    app_origin: str = "https://gemini.google.com"
    max_tabs: int = 6
    dead_stream_grace: float = 15.0
    remote_stall_sec: float = 120.0
    max_reloads_per_hour: int = 6
    hot_pin_sec: float = 180.0
    tab_open_stagger_sec: float = 10.0
    @property
    def hub_url(self) -> str: return f"{self.app_origin.rstrip('/')}/app"

class BrowserPort(Protocol):
    def list_page_targets(self) -> list: ...
    def attach_target(self, target_id: str, boot_js: str) -> tuple: ...
    def detach_target(self, session_id: str) -> None: ...
    def set_active(self, session_id: str, active: bool) -> None: ...
    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str: ...
    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0): ...
    def create_target(self, url: str) -> str: ...
    def navigate(self, session_id: str, url: str) -> None: ...
    def reload(self, session_id: str) -> None: ...
    def trusted_click(self, session_id: str, pid: str) -> bool: ...

class LiveCDPBrowserAdapter:
    def __init__(self, cdp): self.cdp = cdp
    def list_page_targets(self) -> list: return [i for i in self.cdp.call("Target.getTargets").get("targetInfos", []) if i.get("type") == "page"]
    def set_active(self, session_id: str, active: bool) -> None:
        calls = [("Emulation.setFocusEmulationEnabled", {"enabled": bool(active)})]
        if active:
            calls.append(("Page.setWebLifecycleState", {"state": "active"}))
        for m, p in calls:
            try:
                self.cdp.call(m, p, session_id=session_id, timeout=2.0)
            except Exception:
                pass
    def attach_target(self, target_id: str, boot_js: str) -> tuple:
        sid = self.cdp.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        try:
            for m, p in (("Runtime.enable", {}), ("Runtime.addBinding", {"name": "__gautoPush"}), ("Network.enable", {"maxPostDataSize": 1024}), ("Page.enable", {})):
                self.cdp.call(m, p, session_id=sid)
            self.set_active(sid, True)
            reg = self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=sid)
            self.cdp.call("Runtime.evaluate", {"expression": boot_js}, session_id=sid, timeout=4.0)
            return sid, reg.get("identifier", "")
        except Exception:
            self.detach_target(sid)
            raise
    def detach_target(self, session_id: str) -> None:
        try:
            self.cdp.call("Target.detachFromTarget", {"sessionId": session_id}, timeout=2.0)
        except Exception:
            pass
    def update_boot_script(self, session_id: str, old_id: str, boot_js: str, want_guard: bool) -> str:
        if old_id:
            self.cdp.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": old_id}, session_id=session_id, timeout=3.0)
        reg = self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=session_id, timeout=3.0)
        self.cdp.call("Runtime.evaluate", {"expression": f"window.__gautoCtl && window.__gautoCtl.setConfig({json.dumps({'enabled': want_guard})})"}, session_id=session_id, timeout=3.0)
        return reg.get("identifier", "")
    def evaluate(self, session_id: str, expression: str, timeout: float = 3.0): return self.cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session_id=session_id, timeout=timeout).get("result", {}).get("value")
    def create_target(self, url: str) -> str: return self.cdp.call("Target.createTarget", {"url": url, "background": True}).get("targetId", "")
    def navigate(self, session_id: str, url: str) -> None: self.cdp.call("Page.navigate", {"url": url}, session_id=session_id)
    def reload(self, session_id: str) -> None: self.cdp.call("Page.reload", {"ignoreCache": False}, session_id=session_id)
    def trusted_click(self, session_id: str, pid: str) -> bool:
        if not pid:
            return False
        self.cdp.call("Page.bringToFront", {}, session_id=session_id, timeout=4.0)
        time.sleep(0.05)
        pt = self.evaluate(session_id, f"window.__gautoCtl && window.__gautoCtl.prepareTrustedClick({json.dumps(pid)})", timeout=4.0)
        if not pt:
            return False
        for pkt in (
            {"type": "mouseMoved", "x": pt["x"], "y": pt["y"], "button": "none"},
            {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "buttons": 1, "clickCount": 1},
            {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "buttons": 0, "clickCount": 1},
        ):
            self.cdp.call("Input.dispatchMouseEvent", pkt, session_id=session_id)
        time.sleep(0.25)
        return bool(self.evaluate(session_id, f"window.__gautoCtl ? window.__gautoCtl.isButtonCleared({json.dumps(pid)}) : true", timeout=3.0))

@dataclass
class _TabState:
    target_id: str
    session_id: str
    boot_script_id: str = ""
    url: str = ""
    intended_url: str = ""
    title: str = ""
    is_hub: bool = False
    attached_ts: float = field(default_factory=time.time)
    last_active_ts: float = field(default_factory=time.time)
    last_hot_ts: float = 0.0
    remote_refresh_count: int = 0
    active_streams: dict = field(default_factory=dict)
    bytes_rx: int = 0
    last_byte_ts: float = 0.0
    saw_local_stream: bool = False
    is_generating: bool = False
    auth_required: bool = False
    off_domain: bool = False
    captcha_challenge: bool = False
    has_app_shell: bool = False
    sidebar_links: list = field(default_factory=list)
    last_resp_len: int = 0
    last_body_change_ts: float = field(default_factory=time.time)
    dead_spinner_since: float = 0.0
    last_refresh_ts: float = 0.0
    has_pending_card: bool = False
    last_click_ts: float = 0.0
    doc_hidden: bool = False
    loop_paused: bool = False
    guard_sync_pending: bool = False
    state_label: str = "INIT"

def _reset_chat_state(tab: _TabState, now: float):
    tab.active_streams.clear()
    tab.bytes_rx = tab.remote_refresh_count = tab.last_resp_len = 0
    tab.last_byte_ts = tab.dead_spinner_since = 0.0
    tab.saw_local_stream = tab.has_pending_card = tab.loop_paused = False
    tab.last_body_change_ts = now

def _authoritative_sidebar_links(tabs: list, hub_url: str) -> list:
    hub_norm = norm_url(hub_url)
    hub = next((t for t in tabs if (t.is_hub or norm_url(t.url) == hub_norm) and t.sidebar_links), None)
    if hub:
        return list(hub.sidebar_links)
    newest = sorted((t for t in tabs if t.sidebar_links), key=lambda x: x.attached_ts, reverse=True)
    return list(newest[0].sidebar_links) if newest else []

def _mounted_urls(tabs: list) -> set: return {u for t in tabs if not t.auth_required for u in (norm_url(t.url), norm_url(t.intended_url)) if u}

def _select_desired_links(links: list, hub_url: str, limit: int) -> list:
    hub_norm, desired, seen = norm_url(hub_url), [], set()
    for item in links:
        nu = norm_url(item["url"])
        if nu and nu != hub_norm and nu not in seen:
            seen.add(nu)
            desired.append((nu, item))
        if len(desired) >= limit:
            break
    return desired

def _is_evictable_worker(t: _TabState, desired_set: set, now: float) -> bool:
    if t.is_hub or t.is_generating or t.active_streams or t.auth_required or t.captcha_challenge or is_captcha_url(t.url):
        return False
    if t.off_domain and (now - t.last_active_ts) < 60.0:
        return False
    return norm_url(t.url) not in desired_set and norm_url(t.intended_url) not in desired_set

def _pick_coldest_victim(tabs: list, desired_set: set, hot_pin_sec: float, now: float):
    stale_auth = [t for t in tabs if not t.is_hub and t.auth_required and not t.captcha_challenge and not is_captcha_url(t.url)]
    if stale_auth:
        return min(stale_auth, key=lambda x: x.last_active_ts)
    candidates = [t for t in tabs if _is_evictable_worker(t, desired_set, now)]
    return min(candidates, key=lambda x: (1 if (now - x.last_hot_ts) < hot_pin_sec else 0, x.last_hot_ts, x.last_active_ts)) if candidates else None

def _eval_remote_stall(tab: _TabState, remote_stall: float, now: float):
    if tab.has_pending_card or (now - tab.last_click_ts) < 25.0:
        tab.state_label = "WAITING_CARD_COMMIT"
        return None
    frozen = now - tab.last_body_change_ts
    threshold = remote_stall * (2 ** min(tab.remote_refresh_count, 2))
    if frozen >= threshold and (now - tab.last_refresh_ts) >= threshold:
        return ("remote_stall_refreshed", "REFRESHED_REMOTE_STALL", {"frozen_sec": round(frozen, 1)})
    tab.state_label = f"REMOTE_THINKING (idle {frozen:.0f}s/{threshold:.0f}s)"
    return None

def _evaluate_generating_state(tab: _TabState, dead_grace: float, remote_stall: float, now: float):
    if tab.active_streams:
        tab.dead_spinner_since = 0.0
        ago = (now - tab.last_byte_ts) if tab.last_byte_ts > 0 else 0.0
        half_open = max(180.0, remote_stall)
        if ago >= half_open and (now - tab.last_refresh_ts) >= half_open:
            return ("dead_stream_refreshed", "REFRESHED_HALF_OPEN_STREAM", {"quiet_sec": round(ago, 1)})
        tab.state_label = f"THINKING_LIVE (rx {ago:.0f}s ago)" if ago < 30 else f"WAITING_TOOL (stream open, quiet {int(ago)}s)"
        return None
    if tab.saw_local_stream:
        tab.dead_spinner_since = tab.dead_spinner_since or now
        stuck = now - tab.dead_spinner_since
        if stuck >= dead_grace and (now - tab.last_refresh_ts) >= 60.0:
            return ("dead_stream_refreshed", "REFRESHED_DEAD_STREAM", {"stuck_sec": round(stuck, 1)})
        tab.state_label = f"SPINNER_DEAD_STREAM ({stuck:.0f}s/{dead_grace:.0f}s)"
        return None
    return _eval_remote_stall(tab, remote_stall, now)

class SessionPool:
    def __init__(self, browser: BrowserPort, config: PoolConfig, boot_js_fn: Callable[[bool], str], event_cb: Optional[Callable] = None):
        self.browser, self.cfg, self._boot_js_fn = browser, config, boot_js_fn
        self._emit = event_cb or (lambda _k, **_kw: None)
        self.lock, self._by_sid, self._by_tid = threading.Lock(), {}, {}
        self.mode, self.auth_state = "guard", "CHECKING"
        self.auth_required_since = self.last_tab_open_ts = 0.0
        self.last_activity_ts, self.last_pushed_guard = time.time(), None
        self.total_approved = self.total_refreshes = 0
        self._reload_ts, self._dirty = collections.deque(), True
    def guard_active(self) -> bool: return self.mode == "guard"
    def mark_dirty(self):
        with self.lock: self._dirty = True
    def is_dirty(self) -> bool:
        with self.lock: return self._dirty
    def consume_dirty(self) -> bool:
        with self.lock:
            val, self._dirty = self._dirty, False
            return val
    def _tabs(self) -> list:
        with self.lock: return list(self._by_tid.values())
    def set_counters(self, approved: int, refreshes: int): self.total_approved, self.total_refreshes = approved, refreshes
    def set_guard_mode(self, mode: str, max_tabs: Optional[int] = None, force: bool = False, now: Optional[float] = None):
        self.mode = mode
        if max_tabs is not None: self.cfg.max_tabs = max(2, int(max_tabs))
        if now is not None: self.last_activity_ts = now
        self.auth_required_since = 0.0
        self.mark_dirty()
        want = self.guard_active()
        if not force and self.last_pushed_guard == want: return
        self.last_pushed_guard, boot_js = want, self._boot_js_fn(want)
        for tab in self._tabs():
            self._push_tab_guard(tab, boot_js, want)
    def _push_tab_guard(self, tab: _TabState, boot_js: str, want: bool) -> bool:
        try:
            self.browser.set_active(tab.session_id, want and not tab.captcha_challenge)
            tab.boot_script_id = self.browser.update_boot_script(tab.session_id, tab.boot_script_id, boot_js, want)
            tab.guard_sync_pending = False
            return True
        except Exception:
            tab.guard_sync_pending = True
            self._emit("guard_sync_retry_queued", url=tab.url, want_guard=want)
            return False
    def attach_target_info(self, info: dict, now: Optional[float] = None):
        tid, url = info.get("targetId", ""), info.get("url", "")
        if info.get("type") != "page" or not tid or not _is_watchable_url(url, self.cfg.app_origin): return
        with self.lock:
            if tid in self._by_tid: return
            has_hub = any(t.is_hub for t in self._by_tid.values())
        try:
            sid, bsid = self.browser.attach_target(tid, self._boot_js_fn(self.guard_active()))
        except Exception:
            return
        ts = now if now is not None else time.time()
        tab = _TabState(
            target_id=tid, session_id=sid, boot_script_id=bsid, url=url, intended_url=url, title=info.get("title", ""),
            is_hub=(norm_url(url) == norm_url(self.cfg.hub_url) and not has_hub), captcha_challenge=is_captcha_url(url),
            attached_ts=ts, last_active_ts=ts, last_body_change_ts=ts,
        )
        with self.lock:
            old = self._by_tid.get(tid)
            if old: self._by_sid.pop(old.session_id, None)
            self._by_sid[sid] = self._by_tid[tid] = tab
            self._dirty = True
    def reconcile_targets(self, now: Optional[float] = None):
        infos = self.browser.list_page_targets()
        live_tids = {i["targetId"] for i in infos if i.get("type") == "page"}
        for info in infos:
            self.attach_target_info(info, now=now)
        with self.lock:
            for tid in [tid for tid in self._by_tid if tid not in live_tids]:
                t = self._by_tid.pop(tid, None)
                if t: self._by_sid.pop(t.session_id, None)
    def on_detached(self, session_id: str):
        with self.lock:
            t = self._by_sid.pop(session_id, None)
            if t and self._by_tid.get(t.target_id) is t: self._by_tid.pop(t.target_id, None)
            self._dirty = True
    def on_page_loaded(self, session_id: str):
        with self.lock: tab = self._by_sid.get(session_id)
        if not tab: return
        try:
            self.browser.set_active(session_id, self.guard_active() and not tab.captcha_challenge)
            self.browser.evaluate(session_id, self._boot_js_fn(self.guard_active()), timeout=3.0)
        except Exception as e:
            self._emit("reinject_error", url=tab.url, error=str(e))
    def _apply_stream_event(self, tab: _TabState, method: str, params: dict, ts: float):
        req_id = params.get("requestId")
        if method == "Network.requestWillBeSent":
            if "StreamGenerate" in params.get("request", {}).get("url", ""):
                tab.active_streams[req_id], tab.saw_local_stream, tab.dead_spinner_since = ts, True, 0.0
                tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = ts
                self._dirty = True
            return
        if req_id not in tab.active_streams: return
        if method == "Network.dataReceived":
            tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = ts
            tab.bytes_rx += int(params.get("dataLength", 0))
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.active_streams.pop(req_id, None)
            self._dirty = self._dirty or (not tab.active_streams)
    def on_network_event(self, session_id: str, method: str, params: dict, now: Optional[float] = None):
        if not params.get("requestId"): return
        ts = now if now is not None else time.time()
        with self.lock:
            tab = self._by_sid.get(session_id)
            if tab: self._apply_stream_event(tab, method, params, ts)
    def on_page_push(self, session_id: str, payload: dict, now: Optional[float] = None):
        ts = now if now is not None else time.time()
        with self.lock: tab, tab_count = self._by_sid.get(session_id), len(self._by_tid)
        if not tab: return
        self._sync_tab_meta(tab, payload, tab_count, ts)
        ptype = payload.get("type")
        if ptype == "state": self._apply_state_push(tab, payload, ts)
        elif ptype == "fuse_tripped":
            tab.loop_paused, tab.state_label = True, "LOOP_PAUSED"
            self.mark_dirty()
            self._emit("loop_fuse_tripped", url=tab.url, title=tab.title)
        elif ptype == "approved" and self.guard_active():
            self._record_approval(tab, payload, payload.get("mode", "DOM-Instant"), int(payload.get("latencyMs") or 1), ts)
        elif ptype == "need_trusted_click" and self.guard_active() and not tab.loop_paused:
            self._handle_trusted_escalation(tab, payload, ts)
    def _sync_tab_meta(self, tab: _TabState, payload: dict, tab_count: int, now: float):
        new_url = payload.get("url") or tab.url
        if new_url and tab.url and norm_url(new_url) != norm_url(tab.url):
            with self.lock: _reset_chat_state(tab, now)
        tab.url, tab.title = new_url, (payload.get("title") or tab.title)
        if is_captcha_url(new_url): tab.captcha_challenge = True
        if tab.is_hub and tab_count > 1 and norm_url(tab.url) != norm_url(self.cfg.hub_url): tab.is_hub = False
    def _record_approval(self, tab: _TabState, payload: dict, mode: str, latency_ms: int, now: float):
        label = payload.get("label", "Confirm")
        with self.lock:
            tab.last_active_ts = tab.last_hot_ts = tab.last_click_ts = self.last_activity_ts = now
            tab.has_pending_card, self.total_approved = False, self.total_approved + 1
            tab.state_label, self._dirty = f"APPROVED ({label}, {latency_ms}ms)", True
        self._emit("auto_approved", url=tab.url, title=tab.title, button=label, mode=mode, latency_ms=latency_ms, snippet=payload.get("snippet", ""))
    def _handle_trusted_escalation(self, tab: _TabState, payload: dict, now: float):
        tab.last_click_ts = now
        try:
            ok = self.browser.trusted_click(tab.session_id, payload.get("pid", ""))
        except Exception as e:
            self._emit("approve_error", url=tab.url, error=str(e)); return
        if ok:
            det_ms = int(payload.get("detectedEpochMs") or int(now * 1000))
            self._record_approval(tab, payload, "CDP+Front", max(1, int(time.time() * 1000) - det_ms), time.time())
        else:
            self._emit("trusted_click_unverified", url=tab.url, button=payload.get("label", ""))
    def _apply_state_push(self, tab: _TabState, payload: dict, now: float):
        tab.off_domain, tab.auth_required = bool(payload.get("offDomain")), bool(payload.get("authRequired"))
        tab.has_app_shell, tab.is_generating = bool(payload.get("hasAppShell")), bool(payload.get("isGenerating"))
        tab.loop_paused, tab.sidebar_links = bool(payload.get("loopPaused")), (payload.get("sidebarLinks") or [])
        tab.has_pending_card, tab.doc_hidden = bool(payload.get("anyPendingCardVisible")), bool(payload.get("docHidden"))
        tab.captcha_challenge = bool(payload.get("captchaChallenge")) or is_captcha_url(tab.url)
        if self.guard_active() and tab.doc_hidden and not tab.captcha_challenge:
            self.browser.set_active(tab.session_id, True)
        resp_len = int(payload.get("respLen") or 0)
        if resp_len != tab.last_resp_len:
            tab.last_resp_len, tab.last_body_change_ts = resp_len, now
            tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = now
        if payload.get("enabled") is not None and bool(payload.get("enabled")) != self.guard_active():
            self._push_tab_guard(tab, self._boot_js_fn(self.guard_active()), self.guard_active())
        self._update_tab_label(tab, now)
        self._recompute_auth_and_workers(now)
        self.mark_dirty()
    def _update_tab_label(self, tab: _TabState, now: float):
        if tab.captcha_challenge or is_captcha_url(tab.url): tab.state_label = "CAPTCHA_HALT"; return
        if tab.off_domain: tab.state_label = "PAUSED_OFF_DOMAIN"; return
        if tab.auth_required:
            tab.state_label = "SIGNING_IN (waiting for Google login)" if self.mode == "login" else "AUTH_REQUIRED"; return
        if self.mode == "login":
            tab.state_label = "LOGIN_READY" if tab.has_app_shell else "SIGNING_IN"; return
        if not tab.is_generating:
            with self.lock: tab.dead_spinner_since, tab.saw_local_stream, tab.remote_refresh_count = 0.0, False, 0
            tab.state_label = "LOOP_PAUSED" if tab.loop_paused else "WATCHING"; return
        self._check_stall(tab, now)
    def _consume_reload_budget(self, now: float) -> bool:
        while self._reload_ts and (now - self._reload_ts[0]) >= 3600.0: self._reload_ts.popleft()
        if len(self._reload_ts) >= self.cfg.max_reloads_per_hour: return False
        self._reload_ts.append(now)
        return True
    def _check_stall(self, tab: _TabState, now: float):
        with self.lock: action = _evaluate_generating_state(tab, self.cfg.dead_stream_grace, self.cfg.remote_stall_sec, now)
        if not action: return
        if not self._consume_reload_budget(now): tab.state_label = "RELOAD_BUDGET_PAUSED"; return
        event_kind, label, meta = action
        try:
            self.browser.reload(tab.session_id)
            with self.lock:
                tab.last_refresh_ts = tab.last_body_change_ts = now
                tab.state_label, tab.dead_spinner_since, tab.saw_local_stream = label, 0.0, False
                tab.active_streams.clear()
                if event_kind == "remote_stall_refreshed": tab.remote_refresh_count += 1
                self.total_refreshes += 1; self._dirty = True
            self._emit(event_kind, url=tab.url, title=tab.title, **meta)
        except Exception as e:
            self._emit("refresh_error", url=tab.url, error=str(e))
    def _recompute_auth_and_workers(self, now: float):
        tabs = self._tabs()
        saw_auth = any(t.auth_required for t in tabs)
        saw_ok = any(t.has_app_shell and not t.auth_required and not t.off_domain for t in tabs)
        if saw_auth and not saw_ok:
            if self.auth_state != "AUTH_REQUIRED":
                self.auth_required_since = now
                if self.mode != "login": self._emit("auth_required_halt", note="Google session signed out; run ./gauto login")
            self.auth_state = "AUTH_REQUIRED"
        elif saw_ok:
            self.auth_state, self.auth_required_since = "OK", 0.0
        if self.guard_active() and self.auth_state == "OK":
            self._sync_workers(tabs, _authoritative_sidebar_links(tabs, self.cfg.hub_url), now)
    def _maybe_open_hub(self, tabs: list, now: float):
        hub_norm = norm_url(self.cfg.hub_url)
        if any(t.is_hub and norm_url(t.url) == hub_norm for t in tabs): return
        for t in tabs:
            if norm_url(t.url) == hub_norm: t.is_hub = True; return
        if (now - self.last_tab_open_ts) < self.cfg.tab_open_stagger_sec: return
        if len(tabs) < self.cfg.max_tabs:
            try:
                tid = self.browser.create_target(self.cfg.hub_url)
                self.last_tab_open_ts = now; self._emit("hub_tab_opened", url=self.cfg.hub_url, target_id=tid)
            except Exception:
                pass
            return
        victim = _pick_coldest_victim(tabs, set(), 0.0, now)
        if victim and self._rotate_victim(victim, {"url": self.cfg.hub_url, "label": "hub"}, now):
            victim.is_hub = True; self._emit("hub_tab_opened", url=self.cfg.hub_url, target_id=victim.target_id)
    def _rotate_victim(self, victim: _TabState, item: dict, now: float) -> bool:
        old_url = victim.url
        try:
            self.browser.navigate(victim.session_id, item["url"])
            with self.lock:
                victim.intended_url = victim.url = item["url"]
                victim.last_active_ts, victim.last_hot_ts = now, 0.0
                victim.auth_required, victim.state_label = False, "WATCHING"
                _reset_chat_state(victim, now); self._dirty = True
            self.last_tab_open_ts = now
            self._emit("tab_rotated", old_url=old_url, new_url=item["url"], label=item.get("label", ""))
            return True
        except Exception:
            return False
    def _open_or_rotate_worker(self, tabs: list, desired_set: set, item: dict, now: float):
        if len(tabs) < self.cfg.max_tabs:
            try:
                self.browser.create_target(item["url"])
                self.last_tab_open_ts = now; self._emit("tab_opened", url=item["url"], label=item.get("label", ""))
            except Exception as e:
                self._emit("tab_open_error", url=item["url"], error=str(e))
            return
        with self.lock: victim = _pick_coldest_victim(tabs, desired_set, self.cfg.hot_pin_sec, now)
        if victim: self._rotate_victim(victim, item, now)
    def _sync_workers(self, tabs: list, links: list, now: float):
        if any(t.captcha_challenge or is_captcha_url(t.url) for t in tabs): return
        self._maybe_open_hub(tabs, now)
        if not links or (now - self.last_tab_open_ts) < self.cfg.tab_open_stagger_sec: return
        mounted, desired = _mounted_urls(tabs), _select_desired_links(links, self.cfg.hub_url, max(1, self.cfg.max_tabs - 1))
        desired_set = {nu for nu, _ in desired}
        for nu, item in desired:
            if nu not in mounted:
                self._open_or_rotate_worker(tabs, desired_set, item, now)
                return
    def tick(self, now: Optional[float] = None):
        ts, tabs = (now if now is not None else time.time()), self._tabs()
        for tab in tabs:
            if tab.is_generating: self._update_tab_label(tab, ts); self.mark_dirty()
            elif tab.state_label.startswith("APPROVED") and (ts - tab.last_active_ts) >= 4.0 and not tab.loop_paused:
                tab.state_label = "WATCHING"; self.mark_dirty()
        if self.guard_active() and self.auth_state == "OK":
            self._sync_workers(tabs, _authoritative_sidebar_links(tabs, self.cfg.hub_url), ts)
    def watchdog_sweep(self, want_ver: str, now: Optional[float] = None):
        self.reconcile_targets(now=now)
        want_guard, boot_js = self.guard_active(), self._boot_js_fn(self.guard_active())
        for tab in self._tabs():
            try:
                if want_guard and tab.doc_hidden and not tab.captcha_challenge:
                    self.browser.set_active(tab.session_id, True); tab.doc_hidden = False
                if tab.guard_sync_pending: self._push_tab_guard(tab, boot_js, want_guard); continue
                ver = self.browser.evaluate(tab.session_id, "window.__gautoCtl ? (window.__gautoCtl.scanNow(), window.__gautoCtl.version || '') : ''", timeout=3.0)
                if ver != want_ver:
                    self._push_tab_guard(tab, boot_js, want_guard)
                    self.browser.evaluate(tab.session_id, boot_js, timeout=4.0)
            except Exception as e:
                tab.state_label = f"EVAL_ERR ({type(e).__name__})"; self.mark_dirty()
    def check_breakers(self, now: float, ttl_sec: int, idle_sec: int, mode_started_ts: float) -> Optional[str]:
        if not self.guard_active(): return None
        if ttl_sec > 0 and (now - mode_started_ts) >= ttl_sec: return "ttl_expired"
        if idle_sec > 0 and (now - self.last_activity_ts) >= idle_sec: return "idle_timeout"
        if any(t.captcha_challenge or is_captcha_url(t.url) for t in self._tabs()): return "captcha_challenge"
        if self.auth_state == "AUTH_REQUIRED" and self.auth_required_since > 0 and (now - self.auth_required_since) > 25:
            return "auth_required"
        return None
    def summary(self, now: Optional[float] = None) -> dict:
        ts, tabs = (now if now is not None else time.time()), self._tabs()
        return {
            "tabs": [{"url": t.url, "intended_url": t.intended_url, "title": t.title, "is_hub": t.is_hub, "state": t.state_label, "active_streams": len(t.active_streams), "bytes_rx": t.bytes_rx, "quiet_sec": round(ts - t.last_byte_ts, 1) if t.last_byte_ts > 0 else None} for t in tabs],
            "auth_state": self.auth_state, "total_approved": self.total_approved, "total_refreshes": self.total_refreshes,
            "last_activity_ts": self.last_activity_ts,
            "has_busy_tabs": any(t.is_generating or t.state_label.startswith("APPROVED") or t.guard_sync_pending for t in tabs),
            "has_pending_sync": any(t.guard_sync_pending for t in tabs),
        }
