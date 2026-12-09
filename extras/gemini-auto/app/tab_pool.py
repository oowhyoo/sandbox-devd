import json
import time
from dataclasses import dataclass, field


def norm_url(u: str) -> str:
    return (u or "").split("?")[0].rstrip("/")


def is_captcha_url(u: str) -> bool:
    low = (u or "").lower()
    return "/sorry/" in low or "/sorry?" in low or "recaptcha" in low


@dataclass
class TabTracker:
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
    last_reconcile_ts: float = field(default_factory=time.time)
    loop_paused: bool = False
    guard_sync_pending: bool = False
    state_label: str = "INIT"


def reset_tab_chat_state(tab: TabTracker, now: float):
    tab.active_streams.clear()
    tab.bytes_rx = 0
    tab.last_byte_ts = 0.0
    tab.saw_local_stream = False
    tab.dead_spinner_since = 0.0
    tab.remote_refresh_count = 0
    tab.last_resp_len = 0
    tab.last_body_change_ts = now
    tab.last_reconcile_ts = now
    tab.has_pending_card = False
    tab.loop_paused = False


def authoritative_sidebar_links(tabs: list, hub_url: str) -> list:
    hub_norm = norm_url(hub_url)
    hub = next((t for t in tabs if (t.is_hub or norm_url(t.url) == hub_norm) and t.sidebar_links), None)
    if hub:
        return list(hub.sidebar_links)
    newest = sorted((t for t in tabs if t.sidebar_links), key=lambda x: x.attached_ts, reverse=True)
    return list(newest[0].sidebar_links) if newest else []


def mounted_urls(tabs: list) -> set:
    return {u for t in tabs if not t.auth_required for u in (norm_url(t.url), norm_url(t.intended_url)) if u}


def select_desired_links(discovered_links: list, hub_url: str, limit: int) -> list:
    hub_norm = norm_url(hub_url)
    desired, seen = [], set()
    for item in discovered_links:
        nu = norm_url(item["url"])
        if nu and nu != hub_norm and nu not in seen:
            seen.add(nu)
            desired.append((nu, item))
        if len(desired) >= limit:
            break
    return desired


def _is_evictable_worker(t: TabTracker, desired_set: set, now: float) -> bool:
    if t.is_hub or t.is_generating or t.active_streams or t.auth_required:
        return False
    if t.captcha_challenge or is_captcha_url(t.url):
        return False
    if t.off_domain and (now - t.last_active_ts) < 60.0:
        return False
    return norm_url(t.url) not in desired_set and norm_url(t.intended_url) not in desired_set


def pick_coldest_victim(tabs: list, desired_set: set, hot_pin_sec: float, now: float):
    stale_auth = [t for t in tabs if not t.is_hub and t.auth_required and not t.captcha_challenge and not is_captcha_url(t.url)]
    if stale_auth:
        return min(stale_auth, key=lambda x: x.last_active_ts)
    candidates = [t for t in tabs if _is_evictable_worker(t, desired_set, now)]
    if not candidates:
        return None
    return min(candidates, key=lambda x: (1 if (now - x.last_hot_ts) < hot_pin_sec else 0, x.last_hot_ts, x.last_active_ts))


def set_target_active(cdp, sid: str, active: bool = True):
    """Enable foreground focus/lifecycle virtualization in guard mode; release in standby/login."""
    calls = [("Emulation.setFocusEmulationEnabled", {"enabled": bool(active)})]
    if active:
        calls.append(("Page.setWebLifecycleState", {"state": "active"}))
    for method, params in calls:
        try:
            cdp.call(method, params, session_id=sid, timeout=2.0)
        except Exception:
            pass


def keep_target_active(cdp, sid: str):
    set_target_active(cdp, sid, True)


def can_safely_reconcile(tab: TabTracker, now: float) -> bool:
    """Strict write-protection invariant: never reload a tab owning a stream, pending card, or fresh activity."""
    if tab.is_hub or tab.auth_required or tab.off_domain or not tab.has_app_shell:
        return False
    if tab.active_streams or tab.has_pending_card:
        return False
    if (now - tab.last_click_ts) < 25.0 or (now - tab.last_body_change_ts) < 15.0:
        return False
    return True


def _eval_remote_stall(tab: TabTracker, remote_stall: float, now: float):
    if tab.has_pending_card or (now - tab.last_click_ts) < 25.0:
        tab.state_label = "WAITING_CARD_COMMIT"
        return None
    frozen = now - tab.last_body_change_ts
    threshold = remote_stall * (2 ** min(tab.remote_refresh_count, 2))
    if frozen >= threshold and (now - tab.last_refresh_ts) >= threshold:
        return ("remote_stall_refreshed", "REFRESHED_REMOTE_STALL", {"frozen_sec": round(frozen, 1)})
    tab.state_label = f"REMOTE_THINKING (idle {frozen:.0f}s/{threshold:.0f}s)"
    return None


def evaluate_generating_state(tab: TabTracker, stream_count: int, dead_grace: float, remote_stall: float, now: float):
    """Pure state evaluator: returns (event_kind, label, meta) on reload trigger without mutating reload counters."""
    if stream_count > 0:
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





def dispatch_trusted_click(cdp, sid: str, x: int, y: int):
    for pkt in (
        {"type": "mouseMoved", "x": x, "y": y, "button": "none"},
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
    ):
        cdp.call("Input.dispatchMouseEvent", pkt, session_id=sid)


def execute_trusted_fallback(cdp, tab: TabTracker, pid: str) -> bool:
    if not pid:
        return False
    cdp.call("Page.bringToFront", {}, session_id=tab.session_id, timeout=4.0)
    time.sleep(0.05)
    expr = f"window.__gautoCtl && window.__gautoCtl.prepareTrustedClick({json.dumps(pid)})"
    pt = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, session_id=tab.session_id, timeout=4.0).get("result", {}).get("value")
    if not pt:
        return False
    dispatch_trusted_click(cdp, tab.session_id, pt["x"], pt["y"])
    time.sleep(0.25)
    chk = f"window.__gautoCtl ? window.__gautoCtl.isButtonCleared({json.dumps(pid)}) : true"
    return bool(cdp.call("Runtime.evaluate", {"expression": chk, "returnByValue": True}, session_id=tab.session_id, timeout=3.0).get("result", {}).get("value"))


def maybe_open_hub_tab(cdp, tabs: list, hub_url: str, max_tabs: int, can_open: bool):
    if any(t.captcha_challenge or is_captcha_url(t.url) for t in tabs):
        return None
    hub_norm = norm_url(hub_url)
    if any(t.is_hub and norm_url(t.url) == hub_norm for t in tabs):
        return None
    for t in tabs:
        if norm_url(t.url) == hub_norm:
            t.is_hub = True
            return None
    if not can_open:
        return None
    if len(tabs) < max_tabs:
        try:
            return cdp.call("Target.createTarget", {"url": hub_url, "background": True}).get("targetId", "")
        except Exception:
            return None
    victim = pick_coldest_victim(tabs, set(), 0.0, time.time())
    if victim and rotate_tab_to_item(cdp, victim, {"url": hub_url}, time.time()) is not None:
        victim.is_hub = True
        return victim.target_id
    return None


def rotate_tab_to_item(cdp, victim: TabTracker, item: dict, now: float):
    old_url = victim.url
    try:
        cdp.call("Page.navigate", {"url": item["url"]}, session_id=victim.session_id)
        victim.intended_url = victim.url = item["url"]
        victim.last_active_ts = now
        victim.last_hot_ts = 0.0
        victim.auth_required = False
        victim.state_label = "WATCHING"
        reset_tab_chat_state(victim, now)
        return old_url
    except Exception:
        return None


def build_tabs_snapshot(tabs: list, now: float) -> list:
    return [
        {
            "url": t.url, "intended_url": t.intended_url, "title": t.title,
            "is_hub": t.is_hub, "state": t.state_label,
            "active_streams": len(t.active_streams), "bytes_rx": t.bytes_rx,
            "quiet_sec": round(now - t.last_byte_ts, 1) if t.last_byte_ts > 0 else None,
        }
        for t in tabs
    ]


def attach_page_target(cdp, info: dict, app_origin: str, boot_js: str, has_hub: bool):
    tid, url = info.get("targetId", ""), info.get("url", "")
    if info.get("type") != "page" or not tid or url.startswith(("devtools://", "chrome-extension://")):
        return None
    if not (url.startswith(app_origin) or "accounts.google.com" in url or is_captcha_url(url) or url == "about:blank"):
        return None
    sid = None
    try:
        sid = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        cdp.call("Runtime.enable", {}, session_id=sid)
        cdp.call("Runtime.addBinding", {"name": "__gautoPush"}, session_id=sid)
        cdp.call("Network.enable", {"maxPostDataSize": 1024}, session_id=sid)
        cdp.call("Page.enable", {}, session_id=sid)
        keep_target_active(cdp, sid)
        reg = cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=sid)
        cdp.call("Runtime.evaluate", {"expression": boot_js}, session_id=sid, timeout=4.0)
        return TabTracker(
            target_id=tid, session_id=sid, boot_script_id=reg.get("identifier", ""),
            url=url, intended_url=url, title=info.get("title", ""),
            is_hub=(norm_url(url) == norm_url(f"{app_origin}/app") and not has_hub),
            captcha_challenge=is_captcha_url(url),
        )
    except Exception:
        if sid:
            try:
                cdp.call("Target.detachFromTarget", {"sessionId": sid}, timeout=2.0)
            except Exception:
                pass
        return None


def push_tab_guard_config(cdp, tab: TabTracker, boot_js: str, want: bool) -> bool:
    try:
        set_target_active(cdp, tab.session_id, want and not tab.captcha_challenge)
        if tab.boot_script_id:
            cdp.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": tab.boot_script_id}, session_id=tab.session_id, timeout=3.0)
        reg = cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot_js}, session_id=tab.session_id, timeout=3.0)
        tab.boot_script_id = reg.get("identifier", "")
        expr = f"window.__gautoCtl && window.__gautoCtl.setConfig({json.dumps({'enabled': want})})"
        cdp.call("Runtime.evaluate", {"expression": expr}, session_id=tab.session_id, timeout=3.0)
        tab.guard_sync_pending = False
        return True
    except Exception:
        tab.guard_sync_pending = True
        return False


def sweep_tab_reflex(cdp, tab: TabTracker, want_ver: str, boot_js: str, want_guard: bool):
    if want_guard and tab.doc_hidden and not tab.captcha_challenge:
        keep_target_active(cdp, tab.session_id)
        tab.doc_hidden = False
    if tab.guard_sync_pending:
        push_tab_guard_config(cdp, tab, boot_js, want_guard)
        return
    res = cdp.call(
        "Runtime.evaluate",
        {"expression": "window.__gautoCtl ? (window.__gautoCtl.scanNow(), window.__gautoCtl.version || '') : ''", "returnByValue": True},
        session_id=tab.session_id,
        timeout=3.0,
    )
    if res.get("result", {}).get("value") != want_ver:
        set_target_active(cdp, tab.session_id, want_guard and not tab.captcha_challenge)
        push_tab_guard_config(cdp, tab, boot_js, want_guard)
        cdp.call("Runtime.evaluate", {"expression": boot_js}, session_id=tab.session_id, timeout=4.0)


def consume_reload_budget(timestamps, max_per_hour: int, now: float) -> bool:
    while timestamps and (now - timestamps[0]) >= 3600.0:
        timestamps.popleft()
    if len(timestamps) >= max_per_hour:
        return False
    timestamps.append(now)
    return True
