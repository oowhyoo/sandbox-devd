import collections
import json
import os
import pathlib
import signal
import threading
import time

from cdp_client import CDPConnection, discover_browser_ws
from lease_rpc import LeaseManager, LeaseRPCServer
from state_store import (
    STATE_DIR,
    build_reflex_call,
    load_recent_approvals,
    load_saved_counters,
    log_event,
    read_control_if_changed,
    reflex_script_version,
    write_supervisor_status,
)
from tab_pool import LiveCDPBrowserAdapter, PoolConfig, SessionPool

_env = os.environ.get
APP_ORIGIN = _env("GAUTO_APP_ORIGIN", "https://gemini.google.com").rstrip("/")
WATCHDOG_INTERVAL_SEC = float(_env("GAUTO_WATCHDOG_SEC", _env("GAUTO_POLL_SEC", "15.0")))
LEASE_SOCK_PATH = pathlib.Path(_env("GAUTO_LEASE_SOCK", str(STATE_DIR / "supervisor.sock")))


class Supervisor:
    def __init__(self):
        now = time.time()
        self.mode = _env("GAUTO_MODE", "guard")
        self.max_tabs = max(2, int(_env("GAUTO_MAX_TABS", "8")))
        self.ttl_sec = int(_env("GAUTO_TTL_SEC", "7200"))
        self.idle_sec = int(_env("GAUTO_IDLE_SEC", "2700"))
        self.mode_started_ts = now
        self.last_watchdog_ts = 0.0
        self.control_sig = None
        self.standby_reason = None
        self.stop_flag = False
        self.cdp = None
        self.pool = None
        self.rpc_server = None
        self.event_queue = collections.deque()
        self.wakeup = threading.Event()
        self.reload_control()

    def _make_pool_config(self) -> PoolConfig:
        return PoolConfig(
            app_origin=APP_ORIGIN,
            max_tabs=self.max_tabs,
            dead_stream_grace=float(_env("GAUTO_DEAD_STREAM_SEC", "15")),
            remote_stall_sec=float(_env("GAUTO_REMOTE_STALL_SEC", "120")),
            max_reloads_per_hour=int(_env("GAUTO_MAX_RELOADS_PER_HOUR", "6")),
            hot_pin_sec=float(_env("GAUTO_PIN_ACTIVE_SEC", "600")),
            tab_open_stagger_sec=float(_env("GAUTO_TAB_STAGGER_SEC", "10")),
        )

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
        self.standby_reason = None
        if self.pool:
            self.pool.set_guard_mode(self.mode, max_tabs=self.max_tabs, force=True, now=now)
        log_event("config_reloaded", mode=self.mode, ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        return True

    def on_cdp_event(self, msg: dict):
        method, params = msg.get("method", ""), msg.get("params", {})
        if method == "Target.detachedFromTarget":
            if self.pool:
                self.pool.on_detached(params.get("sessionId"))
            self.wakeup.set()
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
        elif self.pool:
            self.pool.on_network_event(sid, method, params)

    def _enqueue_page_push(self, sid: str, raw_payload: str):
        try:
            self.event_queue.append(("page_push", sid, json.loads(raw_payload)))
            self.wakeup.set()
        except Exception as e:
            log_event("page_push_parse_error", error=str(e))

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

    def drain_events(self):
        deferred = []
        while self.event_queue:
            ev = self.event_queue.popleft()
            if ev[0] == "page_push":
                self.pool.on_page_push(ev[1], ev[2])
            else:
                deferred.append(ev)
        for kind, sid, payload in deferred:
            if kind == "target_event" and (self.mode != "standby" or self.pool.active_lease_count() > 0):
                self.pool.attach_target_info(payload)
            elif kind == "page_loaded":
                self.pool.on_page_loaded(sid)

    def check_lifecycle_breakers(self, now: float) -> bool:
        if self.pool.guard_active() and self.mode == "standby":
            self.mode, self.standby_reason, self.mode_started_ts = "guard", None, now
        reason = self.pool.check_breakers(now, self.ttl_sec, self.idle_sec, self.mode_started_ts)
        if not reason:
            return False
        self.mode, self.standby_reason = "standby", reason
        self.pool.set_guard_mode("standby", force=True)
        log_event("entered_standby", reason=reason)
        return True

    def next_wakeup_timeout(self, now: float) -> float:
        if self.event_queue or self.pool.is_dirty():
            return 0.0
        snap = self.pool.summary(now)
        if self.mode == "standby":
            return 1.5 if snap["has_pending_sync"] else 3.0
        delays = [max(0.5, WATCHDOG_INTERVAL_SEC - (now - self.last_watchdog_ts)), 2.5]
        if self.ttl_sec > 0 and snap["active_leases"] == 0:
            delays.append(max(0.2, self.ttl_sec - (now - self.mode_started_ts)))
        if self.idle_sec > 0 and snap["active_leases"] == 0:
            delays.append(max(0.2, self.idle_sec - (now - snap["last_activity_ts"])))
        if snap["has_busy_tabs"]:
            delays.append(1.0)
        return min(delays)

    def write_status(self, stop_reason=None):
        self.pool.consume_dirty()
        snap = self.pool.summary(time.time())
        dto = {
            "mode": self.mode,
            "started_at": self.mode_started_ts,
            "last_activity_ts": snap["last_activity_ts"],
            "ttl_sec": self.ttl_sec,
            "idle_limit_sec": self.idle_sec if self.idle_sec > 0 else None,
            "running": not self.stop_flag and stop_reason is None,
            "stop_reason": stop_reason,
            "auth_state": snap["auth_state"],
            "active_leases": snap["active_leases"],
            "total_approved": snap["total_approved"],
            "total_dead_stream_refreshes": snap["total_refreshes"],
            "tabs": snap["tabs"],
        }
        try:
            write_supervisor_status(dto)
        except Exception:
            self.pool.mark_dirty()

    def _run_cycle(self) -> bool:
        self.wakeup.clear()
        now = time.time()
        self.check_lifecycle_breakers(now)
        self.reload_control()
        try:
            self.drain_events()
            if self.mode != "standby":
                self.pool.tick()
                if (time.time() - self.last_watchdog_ts) >= WATCHDOG_INTERVAL_SEC:
                    self.last_watchdog_ts = time.time()
                    self.pool.watchdog_sweep(reflex_script_version())
                    self.drain_events()
            elif self.pool.summary()["has_pending_sync"]:
                self.pool.set_guard_mode("standby", force=True)
            return True
        except ConnectionError:
            return False
        except Exception as e:
            log_event("loop_warning", error=str(e))
            return True

    def run(self):
        self.connect_cdp()
        adapter = LiveCDPBrowserAdapter(self.cdp)
        self.pool = SessionPool(adapter, self._make_pool_config(), lambda en: build_reflex_call(APP_ORIGIN, en), log_event)
        self.pool.set_counters(*load_saved_counters())
        self.pool.seed_recent_approvals(load_recent_approvals())
        self.pool.set_guard_mode(self.mode, max_tabs=self.max_tabs, force=True)
        self.pool.reconcile_targets()
        self.rpc_server = LeaseRPCServer(LeaseManager(self.pool, self.wakeup.set), LEASE_SOCK_PATH)
        self.rpc_server.start()
        self.last_watchdog_ts = time.time()
        log_event("supervisor_started", mode=self.mode, engine="reactive-v3", ttl_sec=self.ttl_sec, idle_sec=self.idle_sec, max_tabs=self.max_tabs)
        stop_reason = None
        try:
            while not self.stop_flag:
                if self.cdp.closed or not self._run_cycle():
                    stop_reason = "browser_closed"
                    break
                if self.pool.is_dirty():
                    self.write_status(stop_reason=self.standby_reason)
                timeout = self.next_wakeup_timeout(time.time())
                if timeout > 0:
                    self.wakeup.wait(timeout=timeout)
        finally:
            if self.rpc_server:
                self.rpc_server.close()
        snap = self.pool.summary()
        log_event("supervisor_stopped", reason=stop_reason or "signal", total_approved=snap["total_approved"])
        self.write_status(stop_reason=stop_reason or "stopped")


def main():
    sup = Supervisor()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _s, _f: (setattr(sup, "stop_flag", True), sup.wakeup.set()))
    sup.run()


if __name__ == "__main__":
    main()
