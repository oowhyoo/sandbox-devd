from typing import Optional

from tab_health import (
    MAX_SOFT_SYNCS_BEFORE_RELOAD,
    _TabState,
    evaluate_generating_state,
    is_captcha_url,
    is_prunable_non_task,
    mounted_urls,
    needs_flagged_approval_sync,
    norm_url,
    pick_coldest_victim,
    reset_chat_state,
    select_desired_links,
)


def maybe_probe_auth(pool, tabs: list, now: float) -> None:
    if not pool.guard_active():
        return
    probe = pool.claim_auth_probe(tabs, now)
    if not probe:
        return
    try:
        pool.browser.navigate(probe.session_id, pool.cfg.hub_url)
        pool.emit("auth_silent_refresh_probed", url=probe.url)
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
        pool.mark_dirty()
        pool.last_tab_open_ts = now
        pool.emit("tab_rotated", old_url=old_url, new_url=item["url"], label=item.get("label", ""))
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
            pool.emit("hub_tab_opened", url=pool.cfg.hub_url, target_id=tid)
        except Exception:
            pass
        return
    victim = pick_coldest_victim(tabs, set(), 0.0, now)
    if victim and rotate_victim(pool, victim, {"url": pool.cfg.hub_url, "label": "hub"}, now):
        victim.role = "HUB"
        pool.emit("hub_tab_opened", url=pool.cfg.hub_url, target_id=victim.target_id)


def open_or_rotate_worker(pool, tabs: list, desired_set: set, item: dict, now: float) -> None:
    passive_budget = pool.passive_budget(tabs)
    if sum(1 for t in tabs if t.role != "LEASED") < passive_budget:
        try:
            pool.browser.create_target(item["url"])
            pool.last_tab_open_ts = now
            pool.emit("tab_opened", url=item["url"], label=item.get("label", ""))
        except Exception as exc:
            pool.emit("tab_open_error", url=item["url"], error=str(exc))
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


def sync_single_flagged_tab(pool, tab: _TabState, raw: int, now: float) -> None:
    if tab.soft_sync_count < MAX_SOFT_SYNCS_BEFORE_RELOAD and _try_soft_sync(pool, tab):
        tab.soft_sync_count, tab.last_sync_ts = tab.soft_sync_count + 1, now
        tab.state_label = "SYNCING_APPROVAL_CARD"
        pool.mark_dirty()
        pool.emit("sidebar_flag_soft_synced", url=tab.url, title=tab.title)
        return
    if not consume_desync_reload_budget(pool, tab, now):
        return
    try:
        pool.browser.reload(tab.session_id)
        pool.record_desync_refresh(tab, now)
        pool.emit("sidebar_desync_refreshed", url=tab.url, title=tab.title, sidebar_priority=raw)
    except Exception as exc:
        pool.emit("refresh_error", url=tab.url, error=str(exc))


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
    pool.evict_tab(tab)
    pool.emit("non_task_tab_closed", url=tab.url, title=tab.title)


def sync_workers(pool, tabs: list, links: list, now: float) -> None:
    if any(t.captcha_challenge or is_captcha_url(t.url) for t in tabs):
        return
    passive_budget = pool.passive_budget(tabs)
    maybe_open_hub(pool, tabs, passive_budget, now)
    prune_non_task_tabs(pool, tabs, now)
    if not links or (now - pool.last_tab_open_ts) < pool.cfg.tab_open_stagger_sec:
        return
    leased_urls = {norm_url(t.url) for t in tabs if t.role == "LEASED" and norm_url(t.url)}
    sync_flagged_approvals(pool, tabs, links, now)
    overrides = pool.priority_overrides(tabs, links, now)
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
    reason = pool.pending_hub_refresh_reason(hub, now)
    if not hub or not reason:
        return
    try:
        pool.browser.reload(hub.session_id)
        pool.record_hub_refreshed(hub, reason, now)
        pool.emit("hub_keepalive_refreshed", url=hub.url, reason=reason)
    except Exception as exc:
        pool.emit("refresh_error", url=hub.url, error=str(exc))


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
        pool.record_stall_refresh(tab, label, event_kind, now)
        pool.emit(event_kind, url=tab.url, title=tab.title, **meta)
    except Exception as exc:
        pool.emit("refresh_error", url=tab.url, error=str(exc))
