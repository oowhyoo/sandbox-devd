from typing import Optional
import collections
import time
from dataclasses import dataclass, field

MAX_WORKER_LEASES = 5
MIN_PASSIVE_SLOTS = 3
VALID_DOM_STATES = ("WAITING_APPROVAL", "THINKING", "TOOL_RUNNING", "IDLE")

NET_DROP_ERRORS = (
    "ERR_NETWORK_CHANGED", "ERR_INTERNET_DISCONNECTED", "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED", "ERR_QUIC_PROTOCOL_ERROR", "ERR_ADDRESS_UNREACHABLE",
)
NET_RECOVER_DELAY_SEC = 4.0
NET_RECOVER_COOLDOWN_SEC = 300.0
HUB_ACTIVE_WINDOW_SEC = 1800.0
HUB_KEEPALIVE_MIN_SEC = 600.0
HUB_KEEPALIVE_JITTER_SEC = 300.0
TOOL_STALL_MIN_SEC = 600.0
APPROVAL_SYNC_INTERVAL_SEC = 35.0
MAX_SOFT_SYNCS_BEFORE_RELOAD = 2
NON_TASK_PRUNE_GRACE_SEC = 15.0


def norm_url(u: str) -> str:
    return (u or "").split("?")[0].rstrip("/")


def is_captcha_url(u: str) -> bool:
    low = (u or "").lower()
    return "/sorry/" in low or "/sorry?" in low or "recaptcha" in low


def is_watchable_url(url: str, app_origin: str) -> bool:
    if not url or url.startswith(("devtools://", "chrome-extension://")):
        return False
    return url.startswith(app_origin) or "accounts.google.com" in url or is_captcha_url(url) or url == "about:blank"


def resolve_initial_role(url: str, hub_url: str, has_hub: bool, is_leased: bool) -> str:
    if is_leased:
        return "LEASED"
    if not has_hub and norm_url(url) == norm_url(hub_url):
        return "HUB"
    return "PASSIVE"


@dataclass
class PoolConfig:
    app_origin: str = "https://gemini.google.com"
    max_tabs: int = 8
    dead_stream_grace: float = 15.0
    remote_stall_sec: float = 120.0
    max_reloads_per_hour: int = 6
    hot_pin_sec: float = 600.0
    tab_open_stagger_sec: float = 10.0

    @property
    def hub_url(self) -> str:
        return f"{self.app_origin.rstrip('/')}/app"


@dataclass
class _TabState:
    target_id: str
    session_id: str
    boot_script_id: str = ""
    url: str = ""
    intended_url: str = ""
    title: str = ""
    role: str = "PASSIVE"
    lease_id: str = ""
    difficulty: str = ""
    turn_seq: int = 0
    saw_turn_activity: bool = False
    page_phase: str = "IDLE"
    dom_state: str = "IDLE"
    sidebar_prio: int = 0
    soft_sync_count: int = 0
    last_sync_ts: float = 0.0
    approvals_count: int = 0
    latest_response: str = ""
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
    is_task_chat: Optional[bool] = None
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
    desired_title: str = ""
    sidebar_fresh_ts: float = 0.0
    reload_ts: collections.deque = field(default_factory=collections.deque)
    desync_reload_ts: collections.deque = field(default_factory=collections.deque)

    @property
    def is_hub(self) -> bool:
        return self.role == "HUB"


def reset_chat_state(tab: _TabState, now: float):
    tab.active_streams.clear()
    tab.bytes_rx = tab.remote_refresh_count = tab.last_resp_len = tab.soft_sync_count = tab.sidebar_prio = 0
    tab.last_byte_ts = tab.dead_spinner_since = 0.0
    tab.saw_local_stream = tab.has_pending_card = tab.loop_paused = False
    tab.dom_state = "IDLE"
    tab.is_task_chat = None
    tab.last_body_change_ts = now


def resolve_dom_state(payload: dict) -> str:
    raw = str(payload.get("domState") or "")
    if raw in VALID_DOM_STATES:
        return raw
    if payload.get("anyPendingCardVisible"):
        return "WAITING_APPROVAL"
    return "THINKING" if payload.get("isGenerating") else "IDLE"


def is_waiting_approval(tab: _TabState, now: float) -> bool:
    if tab.has_pending_card or tab.dom_state == "WAITING_APPROVAL":
        return True
    return tab.sidebar_prio >= 2 and (now - tab.last_click_ts) >= 25.0


def authoritative_sidebar_links(tabs: list, hub_url: str) -> list:
    hub_norm = norm_url(hub_url)
    non_leased = [t for t in tabs if t.role != "LEASED"]
    hub = next((t for t in non_leased if (t.is_hub or norm_url(t.url) == hub_norm) and t.sidebar_links), None)
    if hub:
        return list(hub.sidebar_links)
    newest = sorted((t for t in non_leased if t.sidebar_links), key=lambda x: x.attached_ts, reverse=True)
    return list(newest[0].sidebar_links) if newest else []


def mounted_urls(tabs: list) -> set:
    return {u for t in tabs if not t.auth_required for u in (norm_url(t.url), norm_url(t.intended_url)) if u}


def _is_subagent_label(label: str) -> bool:
    low = (label or "").strip().lower()
    return low.startswith("[sub:") or low.startswith("[sub ") or low.startswith("[swarm]")


def _effective_link_priority(nu: str, raw: int, tab: Optional[_TabState], cleared_flags: dict, now: float) -> Optional[int]:
    if raw < 2:
        cleared_flags.pop(nu, None)
    if not tab:
        return 1 if (raw >= 2 and (now - cleared_flags.get(nu, 0.0)) < 120.0) else None
    if tab.has_pending_card or raw >= 2:
        return 2
    if tab.is_generating or tab.active_streams or (tab.last_click_ts > 0 and (now - tab.last_click_ts) < 35.0):
        return 1
    return None


def compute_priority_overrides(tabs: list, links: list, cleared_flags: dict, now: float) -> dict:
    mounted = {norm_url(t.url): t for t in tabs if norm_url(t.url)}
    overrides = {}
    for item in links:
        nu = norm_url(item.get("url", ""))
        prio = _effective_link_priority(nu, int(item.get("priority") or 0), mounted.get(nu), cleared_flags, now)
        if nu and prio is not None:
            overrides[nu] = prio
    return overrides


def _eligible_sidebar_url(item: dict, hub_norm: str, seen: set, skipped: set) -> str:
    nu = norm_url(item["url"])
    if not nu or nu == hub_norm or nu in seen or nu in skipped:
        return ""
    return "" if _is_subagent_label(item.get("label", "")) else nu


def select_desired_links(links: list, hub_url: str, limit: int, skip_urls: Optional[set] = None, priority_overrides: Optional[dict] = None) -> list:
    hub_norm, eligible, seen = norm_url(hub_url), [], set()
    skipped, overrides = (skip_urls or set()), (priority_overrides or {})
    for item in links:
        nu = _eligible_sidebar_url(item, hub_norm, seen, skipped)
        if not nu:
            continue
        seen.add(nu)
        prio = overrides[nu] if nu in overrides else int(item.get("priority") or 0)
        if prio > 0:
            eligible.append((nu, item, prio))
    eligible.sort(key=lambda row: -row[2])
    return [(nu, item) for nu, item, _ in eligible[:limit]]


def _is_busy_or_protected(tab: _TabState) -> bool:
    if tab.role != "PASSIVE" or tab.is_generating or tab.has_pending_card or tab.active_streams:
        return True
    return tab.auth_required or tab.captcha_challenge or is_captcha_url(tab.url)


def is_evictable_worker(t: _TabState, desired_set: set, now: float, hot_pin_sec: float = 0.0) -> bool:
    if _is_busy_or_protected(t):
        return False
    if hot_pin_sec > 0 and t.last_hot_ts > 0 and (now - t.last_hot_ts) < hot_pin_sec:
        return False
    if t.off_domain and (now - t.last_active_ts) < 60.0:
        return False
    return norm_url(t.url) not in desired_set and norm_url(t.intended_url) not in desired_set


def pick_coldest_victim(tabs: list, desired_set: set, hot_pin_sec: float, now: float):
    stale_auth = [t for t in tabs if t.role == "PASSIVE" and t.auth_required and not t.captcha_challenge and not is_captcha_url(t.url)]
    if stale_auth:
        return min(stale_auth, key=lambda x: x.last_active_ts)
    candidates = [t for t in tabs if is_evictable_worker(t, desired_set, now, hot_pin_sec)]
    return min(candidates, key=lambda x: (0 if x.is_task_chat is False else 1, x.last_hot_ts, x.last_active_ts)) if candidates else None


def eval_remote_stall(tab: _TabState, remote_stall: float, now: float):
    if (now - tab.last_click_ts) < 25.0:
        tab.state_label = "WAITING_CARD_COMMIT"
        return None
    if is_waiting_approval(tab, now):
        tab.state_label = "WAITING_APPROVAL"
        return None
    frozen = now - tab.last_body_change_ts
    if tab.dom_state == "TOOL_RUNNING":
        ceiling = max(TOOL_STALL_MIN_SEC, remote_stall * 4.0)
        if frozen >= ceiling and (now - tab.last_refresh_ts) >= ceiling:
            return ("remote_stall_refreshed", "REFRESHED_TOOL_STALL", {"frozen_sec": round(frozen, 1)})
        tab.state_label = f"TOOL_RUNNING (idle {frozen:.0f}s)"
        return None
    threshold = remote_stall * (2 ** min(tab.remote_refresh_count, 2))
    if frozen >= threshold and (now - tab.last_refresh_ts) >= threshold:
        return ("remote_stall_refreshed", "REFRESHED_REMOTE_STALL", {"frozen_sec": round(frozen, 1)})
    tab.state_label = f"REMOTE_THINKING (idle {frozen:.0f}s/{threshold:.0f}s)"
    return None


def _eval_active_stream(tab: _TabState, remote_stall: float, now: float):
    tab.dead_spinner_since = 0.0
    ago = (now - tab.last_byte_ts) if tab.last_byte_ts > 0 else 0.0
    half_open = max(180.0, remote_stall)
    if ago >= half_open and (now - tab.last_refresh_ts) >= half_open:
        return ("dead_stream_refreshed", "REFRESHED_HALF_OPEN_STREAM", {"quiet_sec": round(ago, 1)})
    is_live = tab.dom_state == "THINKING" and ago < 30.0
    tab.state_label = f"THINKING_LIVE (rx {ago:.0f}s ago)" if is_live else f"TOOL_RUNNING (stream open, quiet {int(ago)}s)"
    return None


def _eval_dead_spinner(tab: _TabState, dead_grace: float, now: float):
    tab.dead_spinner_since = tab.dead_spinner_since or now
    stuck = now - tab.dead_spinner_since
    if stuck >= dead_grace and (now - tab.last_refresh_ts) >= 60.0:
        return ("dead_stream_refreshed", "REFRESHED_DEAD_STREAM", {"stuck_sec": round(stuck, 1)})
    tab.state_label = f"SPINNER_DEAD_STREAM ({stuck:.0f}s/{dead_grace:.0f}s)"
    return None


def evaluate_generating_state(tab: _TabState, dead_grace: float, remote_stall: float, now: float):
    if is_waiting_approval(tab, now):
        tab.dead_spinner_since = 0.0
        tab.state_label = "WAITING_CARD_COMMIT" if (now - tab.last_click_ts) < 25.0 else "WAITING_APPROVAL"
        return None
    if tab.active_streams:
        return _eval_active_stream(tab, remote_stall, now)
    if tab.saw_local_stream and tab.dom_state == "THINKING":
        return _eval_dead_spinner(tab, dead_grace, now)
    return eval_remote_stall(tab, remote_stall, now)


def needs_flagged_approval_sync(tab: _TabState, raw_prio: int, now: float) -> bool:
    if raw_prio < 2 or tab.has_pending_card or tab.active_streams:
        return False
    if tab.captcha_challenge or tab.auth_required or tab.off_domain:
        return False
    if (now - tab.last_click_ts) < 35.0:
        return False
    last_attempt = max(tab.last_sync_ts, tab.last_refresh_ts)
    return (now - last_attempt) >= APPROVAL_SYNC_INTERVAL_SEC


def is_network_drop_error(method: str, params: dict) -> bool:
    if method != "Network.loadingFailed" or params.get("canceled"):
        return False
    err = str(params.get("errorText") or "")
    return any(tok in err for tok in NET_DROP_ERRORS)


def hub_refresh_reason(hub: _TabState, now: float, net_recover_at: float, last_activity_ts: float, keepalive_sec: float) -> str:
    if hub.captcha_challenge or hub.auth_required or hub.off_domain or hub.is_generating or hub.active_streams:
        return ""
    if net_recover_at > 0.0 and now >= net_recover_at:
        return "net_drop"
    if (now - last_activity_ts) > HUB_ACTIVE_WINDOW_SEC:
        return ""
    freshest = max(hub.sidebar_fresh_ts, hub.last_refresh_ts, hub.attached_ts)
    return "active_keepalive" if (now - freshest) >= keepalive_sec else ""


def is_soft_sync_bounce(tab: _TabState, new_url: str, hub_url: str, now: float) -> bool:
    if tab.role != "PASSIVE" or (now - tab.last_sync_ts) >= 5.0:
        return False
    return norm_url(new_url) == norm_url(hub_url)


def _has_any_captcha(tabs: list) -> bool:
    return any(t.captcha_challenge or is_captcha_url(t.url) for t in tabs)


def pick_auth_probe_tab(tabs: list, auth_state: str, auth_since: float, probe_sent: bool, now: float) -> Optional[_TabState]:
    if auth_state != "AUTH_REQUIRED" or probe_sent or auth_since <= 0.0:
        return None
    elapsed = now - auth_since
    if elapsed < 5.0 or elapsed >= 20.0 or _has_any_captcha(tabs):
        return None
    hub = next((t for t in tabs if t.role == "HUB"), None)
    return hub or next((t for t in tabs if t.role != "LEASED" and t.auth_required), None)


def classify_pool_auth(tabs: list) -> Optional[str]:
    if any(t.is_hub and t.auth_required for t in tabs):
        return "AUTH_REQUIRED"
    saw_auth = any(t.auth_required for t in tabs)
    saw_ok = any(t.has_app_shell and not t.auth_required and not t.off_domain for t in tabs)
    if saw_auth and not saw_ok:
        return "AUTH_REQUIRED"
    return "OK" if saw_ok else None


def is_prunable_non_task(tab: _TabState, now: float) -> bool:
    if tab.role != "PASSIVE" or tab.is_task_chat is not False or not tab.has_app_shell:
        return False
    if tab.is_generating or tab.has_pending_card or tab.active_streams or tab.sidebar_prio > 0:
        return False
    if tab.auth_required or tab.captcha_challenge or tab.off_domain:
        return False
    return (now - tab.attached_ts) >= NON_TASK_PRUNE_GRACE_SEC and (now - tab.last_body_change_ts) >= NON_TASK_PRUNE_GRACE_SEC


def update_task_flag(tab: _TabState, payload: dict) -> None:
    if tab.has_pending_card or tab.sidebar_prio > 0:
        tab.is_task_chat = True
    elif payload.get("isTaskChat") is not None and tab.has_app_shell:
        tab.is_task_chat = bool(payload["isTaskChat"])
