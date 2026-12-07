import collections, json, os, signal, threading, time

from cdp_client import CDPConnection, discover_browser_ws
from state_store import build_reflex_call, load_saved_counters, log_event, read_control_if_changed, reflex_script_version, write_supervisor_status
import tab_pool as tp

_env = os.environ.get
APP_ORIGIN = _env("GAUTO_APP_ORIGIN", "https://gemini.google.com").rstrip("/")
HUB_URL = f"{APP_ORIGIN}/app"
DEAD_STREAM_GRACE_SEC, REMOTE_STALL_SEC = float(_env("GAUTO_DEAD_STREAM_SEC", "15")), float(_env("GAUTO_REMOTE_STALL_SEC", "120"))
MAX_RELOADS_PER_HOUR = int(_env("GAUTO_MAX_RELOADS_PER_HOUR", "6"))
HOT_PIN_SEC, TAB_OPEN_STAGGER_SEC = float(_env("GAUTO_PIN_ACTIVE_SEC", "180")), float(_env("GAUTO_TAB_STAGGER_SEC", "10"))
WATCHDOG_INTERVAL_SEC = float(_env("GAUTO_WATCHDOG_SEC", _env("GAUTO_POLL_SEC", "15.0")))


class Supervisor:
    def __init__(self):
        now = time.time()
        self.mode, self.max_tabs = _env("GAUTO_MODE", "guard"), max(2, int(_env("GAUTO_MAX_TABS", "6")))
        self.ttl_sec, self.idle_sec = int(_env("GAUTO_TTL_SEC", "7200")), int(_env("GAUTO_IDLE_SEC", "2700"))
        self.mode_started_ts = self.last_activity_ts = now
        self.last_watchdog_ts = self.last_tab_open_ts = self.auth_required_since = 0.0
        self.control_sig = self.standby_reason = self.last_pushed_guard = None
        self.reload_timestamps = collections.deque()
        self.status_dirty, self.stop_flag, self.auth_state = True, False, "CHECKING"
        self.total_approved, self.total_refreshes = load_saved_counters()
        self.lock = threading.Lock()
        self.tabs_by_sid, self.tabs_by_tid = {}, {}
        self.cdp = None
        self.event_queue = collections.deque()
        self.wakeup = threading.Event()
        self.reload_control()

    def guard_active(self) -> bool: return self.mode == "guard"

    def _mark_dirty(self):
        with self.lock: self.status_dirty = True

    def reload_control(self) -> bool:
        cfg, sig = read_control_if_changed(self.control_sig)
        self.control_sig = sig
        if not cfg:
            return False
        self.mode = cfg.get("mode", self.mode)
        self.ttl_sec = int(cfg.get("ttl_sec", self.ttl_sec))
        self.idle_sec = int(cfg.get("idle_sec", self.idle_sec))
        self.max_tabs = max(2, int(cfg.get("max_tabs", self.max_tabs)))
        now = time.time()
        self.mode_started_ts = float(cfg.get("started_at") or now)
        self.last_activity_ts, self.standby_reason, self.auth_required_since = now, None, 0.0
        self._mark_dirty()
        log_event("config_reloaded", mode=self.mode, ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        return True

    def on_cdp_event(self, msg: dict):
        method, params = msg.get("method", ""), msg.get("params", {})
        if method == "Target.detachedFromTarget":
            self._handle_detached(params.get("sessionId"))
            return
        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            info = params.get("targetInfo") or {}
            if info.get("type") == "page":
                self.event_queue.append(("target_event", None, info))
                self.wakeup.set()
            return
        sid = msg.get("sessionId")
        if not sid:
            return
        if method == "Runtime.bindingCalled" and params.get("name") == "__gautoPush":
            self._enqueue_page_push(sid, params.get("payload") or "{}")
        elif method == "Page.loadEventFired":
            self.event_queue.append(("page_loaded", sid, {}))
            self.wakeup.set()
        else:
            self._handle_network_event(sid, method, params)

    def _handle_detached(self, old_sid):
        with self.lock:
            t = self.tabs_by_sid.pop(old_sid, None)
            if t and self.tabs_by_tid.get(t.target_id) is t:
                self.tabs_by_tid.pop(t.target_id, None)
            self.status_dirty = True
        self.wakeup.set()

    def _enqueue_page_push(self, sid: str, raw_payload: str):
        try:
            self.event_queue.append(("page_push", sid, json.loads(raw_payload)))
            self.wakeup.set()
        except Exception as e:
            log_event("page_push_parse_error", error=str(e))

    def _record_stream_start(self, tab: tp.TabTracker, req_id: str, now: float):
        tab.active_streams[req_id] = now
        tab.saw_local_stream = True
        tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = now
        tab.dead_spinner_since = 0.0
        self.status_dirty = True

    def _update_active_stream(self, tab: tp.TabTracker, method: str, params: dict, now: float):
        req_id = params.get("requestId")
        if method == "Network.requestWillBeSent":
            if "StreamGenerate" in params.get("request", {}).get("url", ""):
                self._record_stream_start(tab, req_id, now)
            return
        if req_id not in tab.active_streams:
            return
        if method == "Network.dataReceived":
            tab.last_byte_ts = tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = now
            tab.bytes_rx += int(params.get("dataLength", 0))
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.active_streams.pop(req_id, None)
            self.status_dirty = self.status_dirty or (not tab.active_streams)

    def _handle_network_event(self, sid: str, method: str, params: dict):
        if not params.get("requestId"):
            return
        now = time.time()
        with self.lock:
            tab = self.tabs_by_sid.get(sid)
            if tab:
                self._update_active_stream(tab, method, params, now)

    def connect_cdp(self):
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                self.cdp = CDPConnection(discover_browser_ws(9222, timeout=2.0), on_event=self.on_cdp_event, on_close=self.wakeup.set)
                self.cdp.call("Target.setDiscoverTargets", {"discover": True})
                return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("Failed to connect to Chromium CDP on 127.0.0.1:9222")

    def attach_single_target(self, info: dict):
        tid = info.get("targetId", "")
        with self.lock:
            if not tid or tid in self.tabs_by_tid:
                return
            has_hub = any(t.is_hub for t in self.tabs_by_tid.values())
        tracker = tp.attach_page_target(self.cdp, info, APP_ORIGIN, build_reflex_call(APP_ORIGIN, self.guard_active()), has_hub)
        if not tracker:
            return
        with self.lock:
            old = self.tabs_by_tid.get(tracker.target_id)
            if old:
                self.tabs_by_sid.pop(old.session_id, None)
            self.tabs_by_sid[tracker.session_id] = tracker
            self.tabs_by_tid[tracker.target_id] = tracker
            self.status_dirty = True

    def ensure_attached_targets(self):
        infos = self.cdp.call("Target.getTargets").get("targetInfos", [])
        live_tids = {i["targetId"] for i in infos if i.get("type") == "page"}
        for info in infos:
            if info.get("type") == "page":
                self.attach_single_target(info)
        with self.lock:
            for tid in [tid for tid in self.tabs_by_tid if tid not in live_tids]:
                t = self.tabs_by_tid.pop(tid, None)
                if t:
                    self.tabs_by_sid.pop(t.session_id, None)

    def sync_guard_config_to_tabs(self, force=False):
        want = self.guard_active()
        if not force and self.last_pushed_guard == want:
            return
        self.last_pushed_guard = want
        boot_js = build_reflex_call(APP_ORIGIN, want)
        with self.lock:
            tabs = list(self.tabs_by_tid.values())
        for tab in tabs:
            if not tp.push_tab_guard_config(self.cdp, tab, boot_js, want):
                log_event("guard_sync_retry_queued", url=tab.url, want_guard=want)

    def record_approval(self, tab: tp.TabTracker, payload: dict, mode: str, latency_ms: int):
        now = time.time()
        label = payload.get("label", "Confirm")
        with self.lock:
            tab.last_active_ts = tab.last_hot_ts = tab.last_click_ts = self.last_activity_ts = now
            tab.has_pending_card = False
            self.total_approved += 1
            tab.state_label = f"APPROVED ({label}, {latency_ms}ms)"
            self.status_dirty = True
        log_event("auto_approved", url=tab.url, title=tab.title, button=label, mode=mode, latency_ms=latency_ms, snippet=payload.get("snippet", ""))

    def recompute_auth_and_workers(self):
        with self.lock:
            tabs = list(self.tabs_by_tid.values())
        saw_auth = any(t.auth_required for t in tabs)
        saw_ok = any(t.has_app_shell and not t.auth_required and not t.off_domain for t in tabs)
        if saw_auth and not saw_ok:
            if self.auth_state != "AUTH_REQUIRED":
                self.auth_required_since = time.time()
                if self.mode != "login":
                    log_event("auth_required_halt", note="Google session signed out; run ./gauto login")
            self.auth_state = "AUTH_REQUIRED"
        elif saw_ok:
            self.auth_state, self.auth_required_since = "OK", 0.0
        if self.guard_active() and self.auth_state == "OK":
            self.sync_worker_tabs(tp.authoritative_sidebar_links(tabs, HUB_URL))

    def _sync_tab_meta(self, tab: tp.TabTracker, payload: dict, tab_count: int):
        new_url = payload.get("url") or tab.url
        if new_url and tab.url and tp.norm_url(new_url) != tp.norm_url(tab.url):
            with self.lock:
                tp.reset_tab_chat_state(tab, time.time())
        tab.url = new_url
        tab.title = payload.get("title") or tab.title
        if tp.is_captcha_url(new_url):
            tab.captcha_challenge = True
        if tab.is_hub and tab_count > 1 and tp.norm_url(tab.url) != tp.norm_url(HUB_URL):
            tab.is_hub = False

    def handle_page_push(self, sid: str, payload: dict):
        with self.lock:
            tab = self.tabs_by_sid.get(sid)
            tab_count = len(self.tabs_by_tid)
        if not tab:
            return
        self._sync_tab_meta(tab, payload, tab_count)
        ptype = payload.get("type")
        if ptype == "state":
            self._apply_state_push(tab, payload)
        elif ptype == "fuse_tripped":
            tab.loop_paused, tab.state_label = True, "LOOP_PAUSED"
            self._mark_dirty()
            log_event("loop_fuse_tripped", url=tab.url, title=tab.title)
        elif ptype == "approved" and self.guard_active():
            self.record_approval(tab, payload, payload.get("mode", "DOM-Instant"), int(payload.get("latencyMs") or 1))
        elif ptype == "need_trusted_click" and self.guard_active() and not tab.loop_paused:
            self._handle_trusted_escalation(tab, payload)

    def _handle_trusted_escalation(self, tab: tp.TabTracker, payload: dict):
        tab.last_click_ts = time.time()
        try:
            ok = tp.execute_trusted_fallback(self.cdp, tab, payload.get("pid", ""))
        except Exception as e:
            log_event("approve_error", url=tab.url, error=str(e))
            return
        if ok:
            det_ms = int(payload.get("detectedEpochMs") or int(time.time() * 1000))
            self.record_approval(tab, payload, "CDP+Front", max(1, int(time.time() * 1000) - det_ms))
        else:
            log_event("trusted_click_unverified", url=tab.url, button=payload.get("label", ""))

    def _apply_state_push(self, tab: tp.TabTracker, payload: dict):
        tab.off_domain, tab.auth_required = bool(payload.get("offDomain")), bool(payload.get("authRequired"))
        tab.has_app_shell, tab.is_generating = bool(payload.get("hasAppShell")), bool(payload.get("isGenerating"))
        tab.loop_paused, tab.sidebar_links = bool(payload.get("loopPaused")), (payload.get("sidebarLinks") or [])
        tab.has_pending_card, tab.doc_hidden = bool(payload.get("anyPendingCardVisible")), bool(payload.get("docHidden"))
        tab.captcha_challenge = bool(payload.get("captchaChallenge")) or tp.is_captcha_url(tab.url)
        if tab.doc_hidden and not tab.captcha_challenge:
            tp.keep_target_active(self.cdp, tab.session_id)
        now_ts = time.time()
        resp_len = int(payload.get("respLen") or 0)
        if resp_len != tab.last_resp_len:
            tab.last_resp_len, tab.last_body_change_ts = resp_len, now_ts
            tab.last_active_ts = tab.last_hot_ts = self.last_activity_ts = now_ts
        if payload.get("enabled") is not None and bool(payload.get("enabled")) != self.guard_active():
            tp.push_tab_guard_config(self.cdp, tab, build_reflex_call(APP_ORIGIN, self.guard_active()), self.guard_active())
        self.update_tab_state_label(tab)
        self.recompute_auth_and_workers()
        self._mark_dirty()

    def update_tab_state_label(self, tab: tp.TabTracker):
        if tab.captcha_challenge or tp.is_captcha_url(tab.url):
            tab.state_label = "CAPTCHA_HALT"; return
        if tab.off_domain:
            tab.state_label = "PAUSED_OFF_DOMAIN"; return
        if tab.auth_required:
            tab.state_label = "SIGNING_IN (waiting for Google login)" if self.mode == "login" else "AUTH_REQUIRED"
            return
        if self.mode == "login":
            tab.state_label = "LOGIN_READY" if tab.has_app_shell else "SIGNING_IN"
            return
        if not tab.is_generating:
            with self.lock:
                tab.dead_spinner_since, tab.saw_local_stream, tab.remote_refresh_count = 0.0, False, 0
            tab.state_label = "LOOP_PAUSED" if tab.loop_paused else "WATCHING"
            return
        self._check_generating_stall(tab)

    def _check_generating_stall(self, tab: tp.TabTracker):
        now = time.time()
        with self.lock:
            action = tp.evaluate_generating_state(tab, len(tab.active_streams), DEAD_STREAM_GRACE_SEC, REMOTE_STALL_SEC, now)
        if not action:
            return
        if not tp.consume_reload_budget(self.reload_timestamps, MAX_RELOADS_PER_HOUR, now):
            tab.state_label = "RELOAD_BUDGET_PAUSED"
            return
        event_kind, label, meta = action
        try:
            self.cdp.call("Page.reload", {"ignoreCache": False}, session_id=tab.session_id)
            with self.lock:
                tab.last_refresh_ts, tab.last_body_change_ts, tab.state_label = now, now, label
                tab.dead_spinner_since, tab.saw_local_stream = 0.0, False
                tab.active_streams.clear()
                if event_kind == "remote_stall_refreshed":
                    tab.remote_refresh_count += 1
                self.total_refreshes += 1
                self.status_dirty = True
            log_event(event_kind, url=tab.url, title=tab.title, **meta)
        except Exception as e:
            log_event("refresh_error", url=tab.url, error=str(e))

    def sync_worker_tabs(self, discovered_links: list):
        if not self.guard_active() or self.auth_state != "OK":
            return
        with self.lock:
            tabs = list(self.tabs_by_tid.values())
        now = time.time()
        tid = tp.maybe_open_hub_tab(self.cdp, tabs, HUB_URL, self.max_tabs, (now - self.last_tab_open_ts) >= TAB_OPEN_STAGGER_SEC)
        if tid is not None:
            self.last_tab_open_ts = now
            log_event("hub_tab_opened", url=HUB_URL, target_id=tid)
        if not discovered_links or (now - self.last_tab_open_ts) < TAB_OPEN_STAGGER_SEC:
            return
        mounted = {u for t in tabs for u in (tp.norm_url(t.url), tp.norm_url(t.intended_url)) if u}
        desired = tp.select_desired_links(discovered_links, HUB_URL, max(1, self.max_tabs - 1))
        desired_set = {nu for nu, _ in desired}
        for nu, item in desired:
            if nu in mounted:
                continue
            if len(tabs) < self.max_tabs:
                self._open_worker_tab(item, now)
            else:
                self._rotate_tab(tabs, desired_set, item, now)
            return

    def _open_worker_tab(self, item: dict, now: float):
        try:
            self.cdp.call("Target.createTarget", {"url": item["url"], "background": True})
            self.last_tab_open_ts = now
            log_event("tab_opened", url=item["url"], label=item.get("label", ""))
        except Exception as e:
            log_event("tab_open_error", url=item["url"], error=str(e))

    def _rotate_tab(self, tabs: list, desired_set: set, item: dict, now: float):
        with self.lock:
            victim = tp.pick_coldest_victim(tabs, desired_set, HOT_PIN_SEC, now)
        old_url = tp.rotate_tab_to_item(self.cdp, victim, item, now) if victim else None
        if old_url is not None:
            self.last_tab_open_ts = now
            self._mark_dirty()
            log_event("tab_rotated", old_url=old_url, new_url=item["url"], label=item.get("label", ""))

    def drain_events(self):
        while self.event_queue:
            kind, sid, payload = self.event_queue.popleft()
            if kind == "target_event" and self.mode != "standby":
                self.attach_single_target(payload)
            elif kind == "page_loaded":
                self._reinject_on_load(sid)
            elif kind == "page_push":
                self.handle_page_push(sid, payload)

    def _reinject_on_load(self, sid: str):
        with self.lock:
            tab = self.tabs_by_sid.get(sid)
        if tab:
            try:
                tp.keep_target_active(self.cdp, sid)
                tab.last_reconcile_ts = time.time()
                self.cdp.call("Runtime.evaluate", {"expression": build_reflex_call(APP_ORIGIN, self.guard_active())}, session_id=sid, timeout=3.0)
            except Exception as e:
                log_event("reinject_error", url=tab.url, error=str(e))

    def watchdog_sweep(self):
        self.ensure_attached_targets()
        want_ver, boot_js = reflex_script_version(), build_reflex_call(APP_ORIGIN, self.guard_active())
        with self.lock:
            tabs = list(self.tabs_by_tid.values())
        for tab in tabs:
            try:
                tp.sweep_tab_reflex(self.cdp, tab, want_ver, boot_js, self.guard_active())
            except Exception as e:
                tab.state_label = f"EVAL_ERR ({type(e).__name__})"
                self._mark_dirty()

    def _reconcile_and_hub(self, tabs: list, now: float):
        if any(t.captcha_challenge or tp.is_captcha_url(t.url) for t in tabs):
            return
        auth_links = tp.authoritative_sidebar_links(tabs, HUB_URL)
        if auth_links and (now - self.last_tab_open_ts) >= TAB_OPEN_STAGGER_SEC:
            self.sync_worker_tabs(auth_links)

    def tick_timers(self):
        now = time.time()
        with self.lock:
            tabs = list(self.tabs_by_tid.values())
        for tab in tabs:
            if tab.is_generating:
                self.update_tab_state_label(tab)
                self._mark_dirty()
            elif tab.state_label.startswith("APPROVED") and (now - tab.last_active_ts) >= 4.0 and not tab.loop_paused:
                tab.state_label = "WATCHING"
                self._mark_dirty()
        if self.guard_active() and self.auth_state == "OK":
            self._reconcile_and_hub(tabs, now)

    def check_lifecycle_breakers(self, now: float) -> bool:
        if not self.guard_active():
            return False
        reason = None
        if self.ttl_sec > 0 and (now - self.mode_started_ts) >= self.ttl_sec:
            reason = "ttl_expired"
        elif self.idle_sec > 0 and (now - self.last_activity_ts) >= self.idle_sec:
            reason = "idle_timeout"
        elif any(t.captcha_challenge or tp.is_captcha_url(t.url) for t in self.tabs_by_tid.values()):
            reason = "captcha_challenge"
        elif self.auth_state == "AUTH_REQUIRED" and self.auth_required_since > 0 and (now - self.auth_required_since) > 25:
            reason = "auth_required"
        if not reason:
            return False
        self.mode, self.standby_reason = "standby", reason
        self._mark_dirty()
        log_event("entered_standby", reason=reason)
        return True

    def next_wakeup_timeout(self, now: float) -> float:
        with self.lock:
            dirty = self.status_dirty
            tabs = list(self.tabs_by_tid.values())
        if self.event_queue or dirty:
            return 0.0
        if self.mode == "standby":
            return 1.5 if any(t.guard_sync_pending for t in tabs) else 3.0
        delays = [max(0.5, WATCHDOG_INTERVAL_SEC - (now - self.last_watchdog_ts)), 2.5]
        if self.ttl_sec > 0:
            delays.append(max(0.2, self.ttl_sec - (now - self.mode_started_ts)))
        if self.idle_sec > 0:
            delays.append(max(0.2, self.idle_sec - (now - self.last_activity_ts)))
        if any(t.is_generating or t.state_label.startswith("APPROVED") or t.guard_sync_pending for t in tabs):
            delays.append(1.0)
        return min(delays)

    def write_status(self, stop_reason=None):
        with self.lock:
            self.status_dirty = False
            snap = tp.build_tabs_snapshot(list(self.tabs_by_tid.values()), time.time())
        try:
            write_supervisor_status(self, snap, stop_reason=stop_reason)
        except Exception:
            self._mark_dirty()

    def _run_cycle(self) -> bool:
        self.wakeup.clear()
        now = time.time()
        changed = self.check_lifecycle_breakers(now) or self.reload_control()
        try:
            if changed:
                self.sync_guard_config_to_tabs(force=True)
            self.drain_events()
            if self.mode != "standby":
                self.tick_timers()
                if (time.time() - self.last_watchdog_ts) >= WATCHDOG_INTERVAL_SEC:
                    self.last_watchdog_ts = time.time()
                    self.watchdog_sweep()
                    self.drain_events()
            elif any(t.guard_sync_pending for t in self.tabs_by_tid.values()):
                self.sync_guard_config_to_tabs(force=True)
            return True
        except ConnectionError:
            return False
        except Exception as e:
            log_event("loop_warning", error=str(e))
            return True

    def run(self):
        self.connect_cdp()
        self.ensure_attached_targets()
        self.last_pushed_guard = self.guard_active()
        self.last_watchdog_ts = time.time()
        log_event("supervisor_started", mode=self.mode, engine="reactive-v3", ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        stop_reason = None
        while not self.stop_flag:
            if self.cdp.closed or not self._run_cycle():
                stop_reason = "browser_closed"
                break
            with self.lock:
                dirty = self.status_dirty
            if dirty:
                self.write_status(stop_reason=self.standby_reason)
            timeout = self.next_wakeup_timeout(time.time())
            if timeout > 0:
                self.wakeup.wait(timeout=timeout)
        log_event("supervisor_stopped", reason=stop_reason or "signal", total_approved=self.total_approved)
        self.write_status(stop_reason=stop_reason or "stopped")


def main():
    sup = Supervisor()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _s, _f: (setattr(sup, "stop_flag", True), sup.wakeup.set()))
    sup.run()


if __name__ == "__main__":
    main()
