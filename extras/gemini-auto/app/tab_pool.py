import random
import threading
import time
from typing import Callable, Optional

import pool_sync
from cdp_port import ActuationLock, BrowserPort, LiveCDPBrowserAdapter
from tab_health import (
    HUB_KEEPALIVE_JITTER_SEC,
    HUB_KEEPALIVE_MIN_SEC,
    MAX_WORKER_LEASES,
    MIN_PASSIVE_SLOTS,
    NET_RECOVER_COOLDOWN_SEC,
    NET_RECOVER_DELAY_SEC,
    PoolConfig,
    _TabState,
    authoritative_sidebar_links,
    classify_pool_auth,
    compute_priority_overrides,
    hub_refresh_reason,
    is_captcha_url,
    pick_auth_probe_tab,
    is_network_drop_error,
    is_soft_sync_bounce,
    is_waiting_approval,
    is_watchable_url,
    norm_url,
    reset_chat_state,
    resolve_dom_state,
    resolve_initial_role,
    update_task_flag,
)


class SessionPool:
    def __init__(
        self,
        browser: BrowserPort,
        config: PoolConfig,
        boot_js_fn: Callable[[bool], str],
        event_cb: Optional[Callable] = None,
    ):
        self.browser, self.cfg, self._boot_js_fn = browser, config, boot_js_fn
        self._emit = event_cb or (lambda _k, **_kw: None)
        self.lock, self._by_sid, self._by_tid, self._pending_leases = threading.Lock(), {}, {}, {}
        self.mode, self.auth_state = "guard", "CHECKING"
        self.auth_required_since = self.last_tab_open_ts = 0.0
        self.last_activity_ts, self.last_pushed_guard = time.time(), None
        self.total_approved = self.total_refreshes = 0
        self._last_worker_sync_ts, self._cleared_flags, self._dirty = 0.0, {}, True
        self._net_recover_at, self._last_net_recover_ts, self._auth_probe_sent = 0.0, 0.0, False
        self._hub_keepalive_sec = HUB_KEEPALIVE_MIN_SEC + random.uniform(0.0, HUB_KEEPALIVE_JITTER_SEC)

    def guard_active(self) -> bool:
        return self.mode == "guard"

    def mark_dirty(self):
        with self.lock:
            self._dirty = True

    def is_dirty(self) -> bool:
        with self.lock:
            return self._dirty

    def consume_dirty(self) -> bool:
        with self.lock:
            val, self._dirty = self._dirty, False
            return val

    def _tabs(self) -> list:
        with self.lock:
            return list(self._by_tid.values())

    def active_lease_count(self) -> int:
        with self.lock:
            return sum(1 for t in self._by_tid.values() if t.role == "LEASED") + len(self._pending_leases)

    def get_leased_tab(self, lease_id: str) -> Optional[_TabState]:
        with self.lock:
            return next((t for t in self._by_tid.values() if t.role == "LEASED" and t.lease_id == lease_id), None)

    def list_leased_tabs(self) -> list:
        with self.lock:
            return [t for t in self._by_tid.values() if t.role == "LEASED"]

    def hub_session_id(self) -> str:
        with self.lock:
            hub = next((t for t in self._by_tid.values() if t.role == "HUB"), None)
            return hub.session_id if hub else ""

    def emit(self, kind: str, **kw) -> None:
        self._emit(kind, **kw)

    def passive_budget(self, tabs: list) -> int:
        if any(t.role == "LEASED" for t in tabs):
            return max(self.cfg.max_tabs, 1 + MIN_PASSIVE_SLOTS)
        return self.cfg.max_tabs

    def priority_overrides(self, tabs: list, links: list, now: float) -> dict:
        with self.lock:
            return compute_priority_overrides(tabs, links, self._cleared_flags, now)

    def claim_auth_probe(self, tabs: list, now: float) -> Optional[_TabState]:
        probe = pick_auth_probe_tab(tabs, self.auth_state, self.auth_required_since, self._auth_probe_sent, now)
        if not probe:
            return None
        self._auth_probe_sent = True
        return probe

    def evict_tab(self, tab: _TabState) -> None:
        with self.lock:
            self._by_tid.pop(tab.target_id, None)
            self._by_sid.pop(tab.session_id, None)
            self._dirty = True
        self.browser.close_target(tab.target_id)

    def pending_hub_refresh_reason(self, hub: Optional[_TabState], now: float) -> str:
        if not hub:
            return ""
        return hub_refresh_reason(hub, now, self._net_recover_at, self.last_activity_ts, self._hub_keepalive_sec)

    def record_hub_refreshed(self, hub: _TabState, reason: str, now: float) -> None:
        with self.lock:
            hub.last_refresh_ts = hub.sidebar_fresh_ts = now
            self._net_recover_at = 0.0
            if reason == "net_drop":
                self._last_net_recover_ts = now
            self._hub_keepalive_sec = HUB_KEEPALIVE_MIN_SEC + random.uniform(0.0, HUB_KEEPALIVE_JITTER_SEC)
            self._dirty = True

    def record_stall_refresh(self, tab: _TabState, label: str, event_kind: str, now: float) -> None:
        with self.lock:
            tab.last_refresh_ts = tab.last_body_change_ts = now
            tab.state_label, tab.dead_spinner_since, tab.saw_local_stream = label, 0.0, False
            tab.active_streams.clear()
            if event_kind == "remote_stall_refreshed":
                tab.remote_refresh_count += 1
            self.total_refreshes += 1
            self._dirty = True

    def record_desync_refresh(self, tab: _TabState, now: float) -> None:
        with self.lock:
            tab.last_refresh_ts = tab.last_sync_ts = tab.last_body_change_ts = now
            tab.soft_sync_count, tab.state_label = 0, "REFRESHED_SIDEBAR_DESYNC"
            self.total_refreshes += 1
            self._dirty = True

    def set_counters(self, approved: int, refreshes: int):
        self.total_approved, self.total_refreshes = approved, refreshes

    def seed_recent_approvals(self, recent: dict):
        with self.lock:
            self._cleared_flags.update(recent or {})

    def set_guard_mode(self, mode: str, max_tabs: Optional[int] = None, force: bool = False, now: Optional[float] = None):
        self.mode = mode
        if max_tabs is not None:
            self.cfg.max_tabs = max(2, int(max_tabs))
        if now is not None:
            self.last_activity_ts = now
        self.auth_required_since, self._auth_probe_sent = 0.0, False
        self.mark_dirty()
        want = self.guard_active()
        if not force and self.last_pushed_guard == want:
            return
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

    def reserve_lease_tab(self, lease_id: str, difficulty: str = "standard", now: Optional[float] = None) -> _TabState:
        ts = now if now is not None else time.time()
        if any(t.captcha_challenge or is_captcha_url(t.url) for t in self._tabs()):
            raise PermissionError("ERR_CAPTCHA_HALT")
        if self.auth_state == "AUTH_REQUIRED":
            raise PermissionError("ERR_AUTH_REQUIRED")
        if self.active_lease_count() >= MAX_WORKER_LEASES:
            raise BufferError("ERR_LEASE_CAPACITY")
        if self.mode == "standby":
            self.set_guard_mode("guard", force=True, now=ts)
            self._emit("lease_auto_woke_guard", lease_id=lease_id)
        tid = self.browser.create_target(self.cfg.hub_url)
        if not tid:
            raise RuntimeError("ERR_CREATE_TARGET_FAILED")
        with self.lock:
            cur = self._by_tid.get(tid)
            if cur:
                cur.role, cur.lease_id, cur.difficulty, self._dirty = "LEASED", lease_id, difficulty, True
            else:
                self._pending_leases[tid] = {"lease_id": lease_id, "difficulty": difficulty}
        self.attach_target_info({"targetId": tid, "type": "page", "url": self.cfg.hub_url, "title": ""}, now=ts)
        tab = self.get_leased_tab(lease_id)
        if not tab:
            with self.lock:
                self._pending_leases.pop(tid, None)
            self.browser.close_target(tid)
            raise RuntimeError("ERR_ATTACH_LEASE_FAILED")
        return tab

    def release_lease_tab(self, lease_id: str) -> bool:
        tab = self.get_leased_tab(lease_id)
        if not tab:
            return False
        with self.lock:
            self._by_tid.pop(tab.target_id, None)
            self._by_sid.pop(tab.session_id, None)
            self._dirty = True
        self.browser.close_target(tab.target_id)
        self._emit("lease_released", lease_id=lease_id, url=tab.url)
        return True

    def _commit_attached_tab(self, info: dict, sid: str, bsid: str, ts: float, lease_meta: Optional[dict]):
        tid, url, title = info.get("targetId", ""), info.get("url", ""), info.get("title", "")
        with self.lock:
            meta = self._pending_leases.pop(tid, None) or lease_meta
            old = self._by_tid.get(tid)
            if old:
                if meta and old.role != "LEASED":
                    old.role, old.lease_id, old.difficulty, self._dirty = "LEASED", meta["lease_id"], meta["difficulty"], True
                return
            has_hub = any(t.is_hub for t in self._by_tid.values())
            role = resolve_initial_role(url, self.cfg.hub_url, has_hub, meta is not None)
            meta_d = meta or {}
            tab = _TabState(
                target_id=tid, session_id=sid, boot_script_id=bsid, url=url, intended_url=url, title=title,
                role=role, lease_id=meta_d.get("lease_id", ""), difficulty=meta_d.get("difficulty", ""),
                captcha_challenge=is_captcha_url(url), attached_ts=ts, last_active_ts=ts,
                last_body_change_ts=ts, last_click_ts=self._cleared_flags.get(norm_url(url), 0.0),
            )
            self._by_sid[sid] = self._by_tid[tid] = tab
            self._dirty = True

    def attach_target_info(self, info: dict, now: Optional[float] = None):
        tid, url = info.get("targetId", ""), info.get("url", "")
        if info.get("type") != "page" or not tid or not is_watchable_url(url, self.cfg.app_origin):
            return
        with self.lock:
            if tid in self._by_tid:
                return
            lease_meta = self._pending_leases.get(tid)
        try:
            sid, bsid = self.browser.attach_target(tid, self._boot_js_fn(self.guard_active()))
        except Exception:
            return
        self._commit_attached_tab(info, sid, bsid, now if now is not None else time.time(), lease_meta)

    def reconcile_targets(self, now: Optional[float] = None):
        infos = self.browser.list_page_targets()
        live_tids = {i["targetId"] for i in infos if i.get("type") == "page"}
        for info in infos:
            self.attach_target_info(info, now=now)
        with self.lock:
            for tid in [tid for tid in self._by_tid if tid not in live_tids]:
                tab = self._by_tid.pop(tid, None)
                if tab:
                    self._by_sid.pop(tab.session_id, None)

    def on_detached(self, session_id: str):
        with self.lock:
            tab = self._by_sid.pop(session_id, None)
            if tab and self._by_tid.get(tab.target_id) is tab:
                self._by_tid.pop(tab.target_id, None)
            self._dirty = True

    def on_page_loaded(self, session_id: str):
        with self.lock:
            tab = self._by_sid.get(session_id)
        if not tab:
            return
        tab.sidebar_fresh_ts = time.time()
        try:
            self.browser.set_active(session_id, self.guard_active() and not tab.captcha_challenge)
            self.browser.evaluate(session_id, self._boot_js_fn(self.guard_active()), timeout=3.0)
        except Exception as exc:
            self._emit("reinject_error", url=tab.url, error=str(exc))

    def _apply_stream_event(self, tab: _TabState, method: str, params: dict, ts: float):
        req_id = params.get("requestId")
        if method == "Network.requestWillBeSent":
            if "StreamGenerate" in params.get("request", {}).get("url", ""):
                tab.active_streams[req_id], tab.saw_local_stream, tab.dead_spinner_since = ts, True, 0.0
                tab.saw_turn_activity = True
                tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = ts
                self._dirty = True
            return
        if req_id not in tab.active_streams:
            return
        if method == "Network.dataReceived":
            tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = ts
            tab.bytes_rx += int(params.get("dataLength", 0))
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.active_streams.pop(req_id, None)
            self._dirty = self._dirty or (not tab.active_streams)

    def _note_network_drop(self, method: str, params: dict, ts: float):
        if is_network_drop_error(method, params) and self._net_recover_at == 0.0 and (ts - self._last_net_recover_ts) >= NET_RECOVER_COOLDOWN_SEC:
            self._net_recover_at = ts + NET_RECOVER_DELAY_SEC

    def on_network_event(self, session_id: str, method: str, params: dict, now: Optional[float] = None):
        if not params.get("requestId"):
            return
        ts = now if now is not None else time.time()
        with self.lock:
            self._note_network_drop(method, params, ts)
            tab = self._by_sid.get(session_id)
            if tab:
                self._apply_stream_event(tab, method, params, ts)

    def _handle_fuse_tripped(self, tab: _TabState):
        tab.loop_paused, tab.state_label = True, "LOOP_PAUSED"
        self.mark_dirty()
        self._emit("loop_fuse_tripped", url=tab.url, title=tab.title)

    def on_page_push(self, session_id: str, payload: dict, now: Optional[float] = None):
        ts = now if now is not None else time.time()
        with self.lock:
            tab = self._by_sid.get(session_id)
            non_leased_count = sum(1 for t in self._by_tid.values() if t.role != "LEASED")
        if not tab:
            return
        self._sync_tab_meta(tab, payload, non_leased_count, ts)
        ptype = payload.get("type")
        if ptype == "state":
            self._apply_state_push(tab, payload, ts)
        elif ptype == "fuse_tripped":
            self._handle_fuse_tripped(tab)
        elif ptype == "approved" and self.guard_active():
            self._record_approval(tab, payload, payload.get("mode", "DOM-Instant"), int(payload.get("latencyMs") or 1), ts)
        elif ptype == "need_trusted_click" and self.guard_active() and not tab.loop_paused:
            self._handle_trusted_escalation(tab, payload, ts)

    def _sync_tab_meta(self, tab: _TabState, payload: dict, non_leased_count: int, now: float):
        new_url = payload.get("url") or tab.url
        if is_soft_sync_bounce(tab, new_url, self.cfg.hub_url, now):
            return
        if new_url and tab.url and norm_url(new_url) != norm_url(tab.url):
            with self.lock:
                reset_chat_state(tab, now)
        tab.url, tab.title = new_url, (payload.get("title") or tab.title)
        if is_captcha_url(new_url):
            tab.captcha_challenge = True
        if tab.role == "HUB" and not payload.get("authRequired") and non_leased_count > 1 and norm_url(tab.url) != norm_url(self.cfg.hub_url):
            tab.role = "PASSIVE"

    def _record_approval(self, tab: _TabState, payload: dict, mode: str, latency_ms: int, now: float):
        label = payload.get("label", "Confirm")
        with self.lock:
            tab.last_active_ts = tab.last_hot_ts = tab.last_click_ts = self.last_activity_ts = now
            tab.has_pending_card, tab.remote_refresh_count, tab.soft_sync_count = False, 0, 0
            tab.sidebar_prio, self.total_approved = 0, self.total_approved + 1
            tab.approvals_count += 1
            nu = norm_url(tab.url)
            if nu:
                self._cleared_flags[nu] = now
            tab.state_label, self._dirty = f"APPROVED ({label}, {latency_ms}ms)", True
        self._emit("auto_approved", url=tab.url, title=tab.title, button=label, mode=mode, latency_ms=latency_ms, snippet=payload.get("snippet", ""))

    def _handle_trusted_escalation(self, tab: _TabState, payload: dict, now: float):
        tab.last_click_ts = now
        try:
            ok = self.browser.trusted_click(tab.session_id, payload.get("pid", ""))
        except Exception as exc:
            self._emit("approve_error", url=tab.url, error=str(exc))
            return
        if ok:
            det_ms = int(payload.get("detectedEpochMs") or int(now * 1000))
            self._record_approval(tab, payload, "CDP+Front", max(1, int(time.time() * 1000) - det_ms), time.time())
        else:
            self._emit("trusted_click_unverified", url=tab.url, button=payload.get("label", ""))

    def _apply_lease_phase_fields(self, tab: _TabState, payload: dict):
        if payload.get("phase"):
            tab.page_phase = str(payload["phase"])
        if tab.is_generating or tab.page_phase in ("RUNNING", "SETTLING"):
            tab.saw_turn_activity = True
        if payload.get("latestResponse") is not None:
            tab.latest_response = str(payload["latestResponse"])

    def _update_resp_progress(self, tab: _TabState, payload: dict, now: float):
        resp_len = int(payload.get("respLen") or 0)
        if resp_len == tab.last_resp_len:
            return
        tab.last_resp_len, tab.last_body_change_ts = resp_len, now
        tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = now
        if resp_len > 0 and (now - tab.last_refresh_ts) >= 20.0:
            tab.remote_refresh_count = 0

    def _apply_state_push(self, tab: _TabState, payload: dict, now: float):
        tab.off_domain, tab.auth_required = bool(payload.get("offDomain")), bool(payload.get("authRequired"))
        tab.has_app_shell, tab.is_generating = bool(payload.get("hasAppShell")), bool(payload.get("isGenerating"))
        tab.dom_state, tab.loop_paused = resolve_dom_state(payload), bool(payload.get("loopPaused"))
        new_links = payload.get("sidebarLinks") or []
        if new_links and new_links != tab.sidebar_links:
            tab.sidebar_links, tab.sidebar_fresh_ts = new_links, now
        tab.has_pending_card, tab.doc_hidden = bool(payload.get("anyPendingCardVisible")), bool(payload.get("docHidden"))
        if tab.has_pending_card:
            tab.soft_sync_count = 0
        tab.captcha_challenge = bool(payload.get("captchaChallenge")) or is_captcha_url(tab.url)
        update_task_flag(tab, payload)
        self._apply_lease_phase_fields(tab, payload)
        if self.guard_active() and tab.doc_hidden and not tab.captcha_challenge:
            self.browser.set_active(tab.session_id, True)
        self._update_resp_progress(tab, payload, now)
        if payload.get("enabled") is not None and bool(payload.get("enabled")) != self.guard_active():
            self._push_tab_guard(tab, self._boot_js_fn(self.guard_active()), self.guard_active())
        self._update_tab_label(tab, now)
        self._recompute_auth_and_workers(now)
        self.mark_dirty()

    def _mark_tab_idle(self, tab: _TabState, now: float):
        with self.lock:
            tab.dead_spinner_since, tab.saw_local_stream = 0.0, False
            if tab.has_app_shell and (now - tab.last_refresh_ts) >= 20.0:
                tab.remote_refresh_count = 0
        tab.state_label = "LOOP_PAUSED" if tab.loop_paused else "WATCHING"

    def _resolve_static_label(self, tab: _TabState, now: float) -> Optional[str]:
        if tab.captcha_challenge or is_captcha_url(tab.url):
            return "CAPTCHA_HALT"
        if tab.off_domain:
            return "PAUSED_OFF_DOMAIN"
        if tab.auth_required:
            return "SIGNING_IN (waiting for Google login)" if self.mode == "login" else "AUTH_REQUIRED"
        if self.mode == "login":
            return "LOGIN_READY" if tab.has_app_shell else "SIGNING_IN"
        if is_waiting_approval(tab, now):
            return "WAITING_CARD_COMMIT" if (now - tab.last_click_ts) < 25.0 else "WAITING_APPROVAL"
        if tab.role == "PASSIVE" and tab.is_task_chat is False and not tab.has_pending_card:
            return "NON_TASK_CHAT"
        return None

    def _update_tab_label(self, tab: _TabState, now: float):
        static_label = self._resolve_static_label(tab, now)
        if static_label:
            tab.state_label = static_label
            return
        if not tab.is_generating:
            self._mark_tab_idle(tab, now)
            return
        pool_sync.check_stall(self, tab, now)

    def _recompute_auth_and_workers(self, now: float):
        tabs = self._tabs()
        verdict = classify_pool_auth(tabs)
        if verdict == "AUTH_REQUIRED":
            if self.auth_state != "AUTH_REQUIRED":
                self.auth_required_since, self._auth_probe_sent = now, False
                if self.mode != "login":
                    self._emit("auth_required_halt", note="Google session signed out; run ./gauto login")
            self.auth_state = "AUTH_REQUIRED"
        elif verdict == "OK":
            self.auth_state, self.auth_required_since, self._auth_probe_sent = "OK", 0.0, False
        if self.guard_active() and self.auth_state == "OK" and (now - self._last_worker_sync_ts) >= 1.5:
            self._last_worker_sync_ts = now
            pool_sync.sync_workers(self, tabs, authoritative_sidebar_links(tabs, self.cfg.hub_url), now)

    def tick(self, now: Optional[float] = None):
        ts, tabs = (now if now is not None else time.time()), self._tabs()
        for tab in tabs:
            if tab.is_generating or is_waiting_approval(tab, ts):
                self._update_tab_label(tab, ts)
                self.mark_dirty()
            elif tab.state_label.startswith("APPROVED") and (ts - tab.last_active_ts) >= 4.0 and not tab.loop_paused:
                tab.state_label = "WATCHING"
                self.mark_dirty()
        pool_sync.maybe_probe_auth(self, tabs, ts)
        if self.guard_active() and self.auth_state == "OK":
            pool_sync.maybe_refresh_hub(self, tabs, ts)
            pool_sync.sync_workers(self, tabs, authoritative_sidebar_links(tabs, self.cfg.hub_url), ts)

    def watchdog_sweep(self, want_ver: str, now: Optional[float] = None):
        self.reconcile_targets(now=now)
        want_guard, boot_js = self.guard_active(), self._boot_js_fn(self.guard_active())
        for tab in self._tabs():
            try:
                if want_guard and tab.doc_hidden and not tab.captcha_challenge:
                    self.browser.set_active(tab.session_id, True)
                    tab.doc_hidden = False
                if tab.guard_sync_pending:
                    self._push_tab_guard(tab, boot_js, want_guard)
                    continue
                ver = self.browser.evaluate(tab.session_id, "window.__gautoCtl ? (window.__gautoCtl.scanNow(), window.__gautoCtl.version || '') : ''", timeout=3.0)
                if ver != want_ver:
                    self._push_tab_guard(tab, boot_js, want_guard)
                    self.browser.evaluate(tab.session_id, boot_js, timeout=4.0)
            except Exception as exc:
                tab.state_label = f"EVAL_ERR ({type(exc).__name__})"
                self.mark_dirty()

    def check_breakers(self, now: float, ttl_sec: int, idle_sec: int, mode_started_ts: float) -> Optional[str]:
        if not self.guard_active():
            return None
        if any(t.captcha_challenge or is_captcha_url(t.url) for t in self._tabs()):
            return "captcha_challenge"
        if self.auth_state == "AUTH_REQUIRED" and self.auth_required_since > 0 and (now - self.auth_required_since) > 25:
            return "auth_required"
        if self.active_lease_count() > 0:
            return None
        if ttl_sec > 0 and (now - mode_started_ts) >= ttl_sec:
            return "ttl_expired"
        if idle_sec > 0 and (now - self.last_activity_ts) >= idle_sec:
            return "idle_timeout"
        return None

    def summary(self, now: Optional[float] = None) -> dict:
        ts, tabs = (now if now is not None else time.time()), self._tabs()
        return {
            "tabs": [
                {
                    "url": t.url, "intended_url": t.intended_url, "title": t.title,
                    "is_hub": t.is_hub, "role": t.role, "lease_id": t.lease_id or None,
                    "state": t.state_label, "dom_state": t.dom_state, "is_task_chat": t.is_task_chat,
                    "active_streams": len(t.active_streams), "bytes_rx": t.bytes_rx,
                    "quiet_sec": round(ts - t.last_byte_ts, 1) if t.last_byte_ts > 0 else None,
                }
                for t in tabs
            ],
            "auth_state": self.auth_state, "total_approved": self.total_approved,
            "total_refreshes": self.total_refreshes, "active_leases": self.active_lease_count(),
            "last_activity_ts": self.last_activity_ts,
            "has_busy_tabs": any(t.is_generating or t.has_pending_card or t.state_label.startswith("APPROVED") or t.guard_sync_pending for t in tabs),
            "has_pending_sync": any(t.guard_sync_pending for t in tabs),
        }
