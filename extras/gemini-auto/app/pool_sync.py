import random
from typing import Optional

from tab_health import (
    HUB_KEEPALIVE_JITTER_SEC,
    HUB_KEEPALIVE_MIN_SEC,
    MAX_SOFT_SYNCS_BEFORE_RELOAD,
    _TabState,
    compute_priority_overrides,
    evaluate_generating_state,
    hub_refresh_reason,
    is_captcha_url,
    is_prunable_non_task,
    mounted_urls,
    needs_flagged_approval_sync,
    norm_url,
    pick_auth_probe_tab,
    pick_coldest_victim,
    reset_chat_state,
    select_desired_links,
)


def maybe_probe_auth(pool, tabs: list, now: float) -> None:
    if not pool.guard_active():
        return
    probe = pick_auth_probe_tab(tabs, pool.auth_state, pool.auth_required_since, pool._auth_probe_sent, now)
    if not probe:
        return
    pool._auth_probe_sent = True
    try:
        pool.browser.navigate(probe.session_id, pool.cfg.hub_url)
        pool._emit("auth_silent_refresh_probed", url=probe.url)
    except Exception:
        pass


def rotate_victim(pool, victim: _TabState, item: dict, now: float) -> bool:
    old_url = victim.url
    try:
        pool.browser.navigate(victim.session_id, item["url"])
        with pool.lock:
            victim.intended_url = victim.url = item["url"]
            victim.last_active_ts, victim.last_hot_ts = now, 0.0
            victim.auth_required, victim.state_label = False, "WATCHING"
            reset_chat_state(victim, now)
            pool._dirty = True
        pool.last_tab_open_ts = now
        pool._emit("tab_rotated", old_url=old_url, new_url=item["url"], label=item.get("label", ""))
        return True
    except Exception:
        return False


def _find_or_promote_hub(non_leased: list, hub_norm: str) -> bool:
    if any(t.is_hub and (norm_url(t.url) == hub_norm or t.auth_required) for t in non_leased):
        return True
    for tab in non_leased:
        if norm_url(tab.url) == hub_norm:
            tab.role = "HUB"
            return True
    return False


def maybe_open_hub(pool, tabs: list, passive_budget: int, now: float) -> None:
    hub_norm = norm_url(pool.cfg.hub_url)
    non_leased = [t for t in tabs if t.role != "LEASED"]
    if _find_or_promote_hub(non_leased, hub_norm):
        return
    if (now - pool.last_tab_open_ts) < pool.cfg.tab_open_stagger_sec:
        return
    if len(non_leased) < passive_budget:
        try:
            tid = pool.browser.create_target(pool.cfg.hub_url)
            pool.last_tab_open_ts = now
            pool._emit("hub_tab_opened", url=pool.cfg.hub_url, target_id=tid)
        except Exception:
            pass
        return
    victim = pick_coldest_victim(tabs, set(), 0.0, now)
    if victim and rotate_victim(pool, victim, {"url": pool.cfg.hub_url, "label": "hub"}, now):
        victim.role = "HUB"
        pool._emit("hub_tab_opened", url=pool.cfg.hub_url, target_id=victim.target_id)


def open_or_rotate_worker(pool, tabs: list, desired_set: set, item: dict, now: float) -> None:
    passive_budget = pool._passive_budget(tabs)
    if sum(1 for t in tabs if t.role != "LEASED") < passive_budget:
        try:
            pool.browser.create_target(item["url"])
            pool.last_tab_open_ts = now
            pool._emit("tab_opened", url=item["url"], label=item.get("label", ""))
        except Exception as exc:
            pool._emit("tab_open_error", url=item["url"], error=str(exc))
        return
    with pool.lock:
        victim = pick_coldest_victim(tabs, desired_set, pool.cfg.hot_pin_sec, now)
    if victim:
        rotate_victim(pool, victim, item, now)


def _try_soft_sync(pool, tab: _TabState) -> bool:
    fn = getattr(pool.browser, "soft_sync_chat", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(tab.session_id, tab.url))
    except Exception:
        return False


def sync_single_flagged_tab(pool, tab: _TabState, raw: int, now: float) -> None:
    if tab.soft_sync_count < MAX_SOFT_SYNCS_BEFORE_RELOAD and _try_soft_sync(pool, tab):
        tab.soft_sync_count, tab.last_sync_ts = tab.soft_sync_count + 1, now
        tab.state_label, pool._dirty = "SYNCING_APPROVAL_CARD", True
        pool._emit("sidebar_flag_soft_synced", url=tab.url, title=tab.title)
        return
    if not consume_desync_reload_budget(pool, tab, now):
        return
    try:
        pool.browser.reload(tab.session_id)
        tab.last_refresh_ts = tab.last_sync_ts = tab.last_body_change_ts = now
        tab.soft_sync_count, tab.state_label = 0, "REFRESHED_SIDEBAR_DESYNC"
        pool.total_refreshes += 1
        pool._dirty = True
        pool._emit("sidebar_desync_refreshed", url=tab.url, title=tab.title, sidebar_priority=raw)
    except Exception as exc:
        pool._emit("refresh_error", url=tab.url, error=str(exc))


def sync_flagged_approvals(pool, tabs: list, links: list, now: float) -> None:
    mounted = {norm_url(t.url): t for t in tabs if t.role == "PASSIVE" and norm_url(t.url)}
    seen = set()
    for item in links:
        nu = norm_url(item.get("url", ""))
        tab = mounted.get(nu)
        if not tab:
            continue
        raw = int(item.get("priority") or 0)
        seen.add(nu)
        tab.sidebar_prio = raw
        if raw < 2:
            tab.soft_sync_count = 0
        elif needs_flagged_approval_sync(tab, raw, now):
            sync_single_flagged_tab(pool, tab, raw, now)
    for nu, tab in mounted.items():
        if nu not in seen:
            tab.sidebar_prio = tab.soft_sync_count = 0


def prune_non_task_tabs(pool, tabs: list, now: float) -> None:
    tab = next((t for t in tabs if is_prunable_non_task(t, now)), None)
    if not tab:
        return
    with pool.lock:
        pool._by_tid.pop(tab.target_id, None)
        pool._by_sid.pop(tab.session_id, None)
        pool._dirty = True
    pool.browser.close_target(tab.target_id)
    pool._emit("non_task_tab_closed", url=tab.url, title=tab.title)


def sync_workers(pool, tabs: list, links: list, now: float) -> None:
    if any(t.captcha_challenge or is_captcha_url(t.url) for t in tabs):
        return
    passive_budget = pool._passive_budget(tabs)
    maybe_open_hub(pool, tabs, passive_budget, now)
    prune_non_task_tabs(pool, tabs, now)
    if not links or (now - pool.last_tab_open_ts) < pool.cfg.tab_open_stagger_sec:
        return
    leased_urls = {norm_url(t.url) for t in tabs if t.role == "LEASED" and norm_url(t.url)}
    sync_flagged_approvals(pool, tabs, links, now)
    overrides = compute_priority_overrides(tabs, links, pool._cleared_flags, now)
    mounted = mounted_urls(tabs)
    desired = select_desired_links(
        links, pool.cfg.hub_url, max(1, passive_budget - 1), skip_urls=leased_urls, priority_overrides=overrides
    )
    desired_set = {nu for nu, _ in desired}
    for nu, item in desired:
        if nu not in mounted:
            open_or_rotate_worker(pool, tabs, desired_set, item, now)
            return


def maybe_refresh_hub(pool, tabs: list, now: float) -> None:
    if pool.active_lease_count() > 0:
        return
    hub: Optional[_TabState] = next((t for t in tabs if t.role == "HUB"), None)
    reason = hub_refresh_reason(hub, now, pool._net_recover_at, pool.last_activity_ts, pool._hub_keepalive_sec) if hub else ""
    if not hub or not reason:
        return
    try:
        pool.browser.reload(hub.session_id)
        with pool.lock:
            hub.last_refresh_ts = hub.sidebar_fresh_ts = now
            pool._net_recover_at = 0.0
            if reason == "net_drop":
                pool._last_net_recover_ts = now
            pool._hub_keepalive_sec = HUB_KEEPALIVE_MIN_SEC + random.uniform(0.0, HUB_KEEPALIVE_JITTER_SEC)
            pool._dirty = True
        pool._emit("hub_keepalive_refreshed", url=hub.url, reason=reason)
    except Exception as exc:
        pool._emit("refresh_error", url=hub.url, error=str(exc))


def consume_reload_budget(pool, tab: _TabState, now: float) -> bool:
    while tab.reload_ts and (now - tab.reload_ts[0]) >= 3600.0:
        tab.reload_ts.popleft()
    if len(tab.reload_ts) >= max(1, pool.cfg.max_reloads_per_hour):
        return False
    tab.reload_ts.append(now)
    return True


def consume_desync_reload_budget(pool, tab: _TabState, now: float) -> bool:
    while tab.desync_reload_ts and (now - tab.desync_reload_ts[0]) >= 3600.0:
        tab.desync_reload_ts.popleft()
    if len(tab.desync_reload_ts) >= max(6, pool.cfg.max_reloads_per_hour):
        return False
    tab.desync_reload_ts.append(now)
    return True


def check_stall(pool, tab: _TabState, now: float) -> None:
    with pool.lock:
        action = evaluate_generating_state(tab, pool.cfg.dead_stream_grace, pool.cfg.remote_stall_sec, now)
    if not action:
        return
    if not consume_reload_budget(pool, tab, now):
        tab.state_label = "RELOAD_BUDGET_PAUSED"
        return
    event_kind, label, meta = action
    try:
        pool.browser.reload(tab.session_id)
        with pool.lock:
            tab.last_refresh_ts = tab.last_body_change_ts = now
            tab.state_label, tab.dead_spinner_since, tab.saw_local_stream = label, 0.0, False
            tab.active_streams.clear()
            if event_kind == "remote_stall_refreshed":
                tab.remote_refresh_count += 1
            pool.total_refreshes += 1
            pool._dirty = True
        pool._emit(event_kind, url=tab.url, title=tab.title, **meta)
    except Exception as exc:
        pool._emit("refresh_error", url=tab.url, error=str(exc))
