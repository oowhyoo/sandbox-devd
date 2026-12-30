"""Approval-queue observability and L0.5 sentinel helpers."""

import math
from typing import Optional

from app.diag_store import extract_chat_id

STAGGER_COOLDOWN_ALERT_THRESHOLD = 5
STAGGER_COOLDOWN_RECENCY_SEC = 900
CARD_SKIPPED_ALERT_THRESHOLD = 5
UNMOUNTED_FLAGGED_GRACE_SEC = 45
UNMOUNTED_FLAGGED_CONFIRM_WINDOW_SEC = 600
APPROVAL_QUEUE_SENTINEL_KINDS = frozenset({
    "unmounted_flagged_chat",
    "stale_flag_orphaned_card",
    "pool_open_blocked",
    "sidenav_expand_failed",
})


def _norm_url_key(url: object) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    cid = extract_chat_id(raw)
    if cid:
        return cid.lower()
    return raw.split("#")[0].split("?")[0].rstrip("/").lower()


def _norm_chat_key(item: dict) -> str:
    cid = str(item.get("chat_id") or "").strip().lower()
    if cid:
        return cid
    return _norm_url_key(item.get("url"))


def _coerce_priority(raw: object) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _mounted_tab_keys(tabs: list) -> set:
    mounted = set()
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        for field in ("chat_id", "url", "intended_url"):
            key = str(tab.get(field) or "").strip().lower() if field == "chat_id" else _norm_url_key(tab.get(field))
            if key:
                mounted.add(key)
    return mounted


def _in_startup_grace(st_doc: dict, now_ts: Optional[float], grace_sec: int) -> bool:
    if now_ts is None:
        return False
    raw_started = st_doc.get("started_at")
    if isinstance(raw_started, bool) or raw_started is None:
        return False
    try:
        started_at = float(raw_started)
    except (TypeError, ValueError):
        return False
    if started_at <= 0:
        return False
    return (float(now_ts) - started_at) < grace_sec


def detect_unmounted_flagged_chats(
    acct_name: str,
    st_doc: Optional[dict],
    now_ts: Optional[float] = None,
) -> list:
    """Detect priority>=2 flagged sidebar_hot chats missing from live tabs."""
    if not isinstance(st_doc, dict) or _in_startup_grace(st_doc, now_ts, UNMOUNTED_FLAGGED_GRACE_SEC):
        return []
    hot = st_doc.get("sidebar_hot") if isinstance(st_doc.get("sidebar_hot"), list) else []
    if not hot:
        return []
    tabs = st_doc.get("tabs") if isinstance(st_doc.get("tabs"), list) else []
    mounted = _mounted_tab_keys(tabs)
    missing = []
    seen = set()
    for item in hot:
        if not isinstance(item, dict) or _coerce_priority(item.get("priority")) < 2:
            continue
        key = _norm_chat_key(item)
        if not key or key in mounted or key in seen:
            continue
        seen.add(key)
        missing.append(key)
    if not missing:
        return []
    return [{
        "account": acct_name,
        "kind": "unmounted_flagged_chat",
        "count": len(missing),
        "chat_ids": missing[:10],
        "window_sec": 0,
    }]


def _confirm_account_unmounted(acct: str, cids, prev_acct: dict, ts_now: float, window_sec: int) -> tuple:
    acct_next = {}
    acct_hits = []
    for cid in cids:
        key = str(cid).strip().lower()
        if not key:
            continue
        acct_next[key] = ts_now
        prev_ts = _parse_positive_epoch(prev_acct.get(key))
        if prev_ts is not None and 0 <= (ts_now - prev_ts) <= window_sec:
            acct_hits.append(key)
    hit_doc = {
        "account": acct,
        "kind": "unmounted_flagged_chat",
        "count": len(acct_hits),
        "chat_ids": acct_hits[:10],
        "window_sec": int(window_sec),
    } if acct_hits else None
    return hit_doc, acct_next


def confirm_unmounted_flagged_chats(
    raw_anomalies: list,
    prev_candidates: Optional[dict],
    now_ts: float,
    window_sec: int = UNMOUNTED_FLAGGED_CONFIRM_WINDOW_SEC,
) -> tuple:
    """Emit unmounted_flagged_chat only when seen on 2 consecutive ticks within window_sec."""
    prev = prev_candidates if isinstance(prev_candidates, dict) else {}
    ts_now = float(now_ts)
    confirmed = []
    next_candidates = {}
    for anom in raw_anomalies:
        if not isinstance(anom, dict) or anom.get("kind") != "unmounted_flagged_chat":
            confirmed.append(anom)
            continue
        acct = str(anom.get("account") or "").strip()
        if not acct:
            continue
        prev_acct = prev.get(acct) if isinstance(prev.get(acct), dict) else {}
        hit_doc, acct_next = _confirm_account_unmounted(acct, anom.get("chat_ids") or (), prev_acct, ts_now, window_sec)
        if acct_next:
            next_candidates[acct] = acct_next
        if hit_doc:
            confirmed.append(hit_doc)
    return confirmed, next_candidates


def _tab_is_leased(tab: dict) -> bool:
    role = str(tab.get("role") or "").strip().upper()
    return role in ("LEASE", "LEASED") or bool(str(tab.get("lease_id") or "").strip())


def _leased_tab_keys(st_doc: Optional[dict]) -> set:
    tabs = st_doc.get("tabs") if isinstance(st_doc, dict) else None
    leased = [t for t in (tabs if isinstance(tabs, list) else ()) if isinstance(t, dict) and _tab_is_leased(t)]
    return _mounted_tab_keys(leased)


def _is_completed_non_generating(rec: dict) -> bool:
    if not isinstance(rec, dict):
        return False
    lease_status = str(rec.get("lease_status") or "").strip().upper()
    if lease_status != "TURN_COMPLETED":
        return False
    return not bool(rec.get("is_generating"))


def _completed_task_keys(acct_name: str, task_index: Optional[dict]) -> set:
    by_url = task_index.get("by_url") if isinstance(task_index, dict) else None
    if not isinstance(by_url, dict):
        return set()
    completed = set()
    for (acct, url), rec in by_url.items():
        if acct != acct_name or not isinstance(rec, dict):
            continue
        if not _is_completed_non_generating(rec):
            continue
        key = _norm_url_key(url) or _norm_chat_key(rec)
        if key:
            completed.add(key)
    return completed


def _active_task_keys(acct_name: str, task_index: Optional[dict]) -> set:
    by_url = task_index.get("by_url") if isinstance(task_index, dict) else None
    if not isinstance(by_url, dict):
        return set()
    active = set()
    for (acct, url), rec in by_url.items():
        if acct != acct_name or not isinstance(rec, dict):
            continue
        if str(rec.get("status") or "").strip().upper() != "ACTIVE":
            continue
        if _is_completed_non_generating(rec):
            continue
        key = _norm_url_key(url) or _norm_chat_key(rec)
        if key:
            active.add(key)
    return active


def collect_active_chat_ids(
    acct_name: str,
    st_doc: Optional[dict] = None,
    task_index: Optional[dict] = None,
) -> set:
    """Return normalized chat IDs for ACTIVE non-completed tasks and LEASED tabs on acct_name."""
    completed = _completed_task_keys(acct_name, task_index)
    return (_leased_tab_keys(st_doc) - completed) | _active_task_keys(acct_name, task_index)


def is_active_stale_flag_diag(
    rec: dict,
    st_doc: Optional[dict],
    active_chat_ids: Optional[set] = None,
) -> bool:
    """Return True if a stale_flag_orphaned_card diag is active and flagged priority>=2."""
    if isinstance(rec, dict) and _is_completed_non_generating(rec):
        return False
    rec_key = _norm_chat_key(rec) if isinstance(rec, dict) else ""
    if not rec_key:
        return True
    if active_chat_ids is not None:
        norm_active = {_norm_url_key(cid) for cid in active_chat_ids if str(cid or "").strip()}
        if rec_key not in norm_active:
            return False
    if not isinstance(st_doc, dict):
        return True
    hot = st_doc.get("sidebar_hot")
    if not isinstance(hot, list):
        return True
    return any(
        isinstance(item, dict)
        and _norm_chat_key(item) == rec_key
        and _coerce_priority(item.get("priority")) >= 2
        for item in hot
    )


def _parse_positive_epoch(raw: object) -> Optional[float]:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def is_active_sidenav_fail_diag(rec: dict, st_doc: Optional[dict], *, ext_lagging: bool = False) -> bool:
    """Return True if a sidenav_expand_failed diag is post-restart on a current extension."""
    if ext_lagging:
        return False
    started_at = _parse_positive_epoch(st_doc.get("started_at")) if isinstance(st_doc, dict) else None
    if started_at is None:
        return True
    rec_epoch = _parse_positive_epoch(rec.get("epoch")) if isinstance(rec, dict) else None
    return True if rec_epoch is None else rec_epoch >= started_at


def _count_diag_row(
    rec: dict,
    counts: dict,
    st_doc: Optional[dict],
    *,
    ext_lagging: bool = False,
    active_reload_fn=None,
    active_chat_ids: Optional[set] = None,
) -> None:
    kind = str(rec.get("kind") or "")
    if kind == "bridge_ws_disconnected" and str(rec.get("reason") or "") != "stopping":
        counts["ws_disconnect"] += 1
    elif kind == "reload_budget_exhausted":
        counts[kind] += int(active_reload_fn(rec, st_doc)) if active_reload_fn else 1
    elif kind == "stale_flag_orphaned_card":
        counts[kind] += int(is_active_stale_flag_diag(rec, st_doc, active_chat_ids))
    elif kind == "sidenav_expand_failed":
        counts[kind] += int(is_active_sidenav_fail_diag(rec, st_doc, ext_lagging=ext_lagging))
    elif kind in counts:
        counts[kind] += 1


def summarize_diag_health(
    acct_name: str,
    rows: list,
    window_sec: int,
    *,
    st_doc: Optional[dict] = None,
    ext_lagging: bool = False,
    now_ts: Optional[float] = None,
    sidenav_thresh: int = 5,
    active_reload_fn=None,
    active_chat_ids: Optional[set] = None,
) -> list:
    counts = {"reload_budget_exhausted": 0, "ws_disconnect": 0, "sidenav_expand_failed": 0, "stale_flag_orphaned_card": 0}
    for rec in rows:
        _count_diag_row(
            rec,
            counts,
            st_doc,
            ext_lagging=ext_lagging,
            active_reload_fn=active_reload_fn,
            active_chat_ids=active_chat_ids,
        )
    thresholds = (("reload_budget_exhausted", 1), ("ws_disconnect", 1), ("sidenav_expand_failed", sidenav_thresh), ("stale_flag_orphaned_card", 1))
    anomalies = [
        {"account": acct_name, "kind": kind, "count": counts[kind], "window_sec": window_sec}
        for kind, thresh in thresholds
        if counts[kind] >= thresh
    ]
    anomalies.extend(collect_approval_diag_anomalies(acct_name, rows, window_sec, now_ts=now_ts))
    return anomalies


def _is_within_recency(rec: dict, now_ts: Optional[float], recency_sec: int) -> bool:
    if now_ts is None:
        return True
    raw_epoch = rec.get("epoch")
    if raw_epoch is None:
        return True
    try:
        epoch = float(raw_epoch)
    except (TypeError, ValueError):
        return True
    return (float(now_ts) - epoch) <= recency_sec


def _stagger_epoch_sec(rec: dict) -> Optional[int]:
    raw_epoch = rec.get("epoch")
    if raw_epoch is None:
        return None
    try:
        return int(math.floor(float(raw_epoch)))
    except (TypeError, ValueError):
        return None


def _classify_approval_diag(rec: object, now_ts: Optional[float]) -> str:
    if not isinstance(rec, dict):
        return ""
    kind = str(rec.get("kind") or "")
    if kind == "card_skipped":
        return "" if "button_disabled" in str(rec.get("reason") or "") else "card_skipped"
    if kind != "pool_open_blocked":
        return ""
    reason = str(rec.get("reason") or "")
    if reason == "pool_full_no_victim":
        return "pool_full"
    if reason == "stagger_cooldown" and _is_within_recency(rec, now_ts, STAGGER_COOLDOWN_RECENCY_SEC):
        if "priority" in rec and rec.get("priority") is not None and _coerce_priority(rec.get("priority")) < 2:
            return ""
        return "stagger"
    return ""


def _tally_approval_diags(rows: list, now_ts: Optional[float] = None) -> tuple:
    counts = {"pool_full": 0, "stagger": 0, "card_skipped": 0}
    seen_stagger_secs = set()
    for rec in rows or ():
        bucket = _classify_approval_diag(rec, now_ts)
        if not bucket:
            continue
        if bucket == "stagger":
            sec = _stagger_epoch_sec(rec)
            if sec is not None:
                if sec in seen_stagger_secs:
                    continue
                seen_stagger_secs.add(sec)
        counts[bucket] += 1
    return counts["pool_full"], counts["stagger"], counts["card_skipped"]


def collect_approval_diag_anomalies(
    acct_name: str,
    rows: list,
    window_sec: int = 3600,
    now_ts: Optional[float] = None,
) -> list:
    """Aggregate pool_open_blocked and sustained card_skipped spikes from diag rows."""
    pool_full, stagger, card_skipped = _tally_approval_diags(rows, now_ts=now_ts)
    anomalies = []
    if pool_full >= 1 or stagger >= STAGGER_COOLDOWN_ALERT_THRESHOLD:
        anomalies.append({
            "account": acct_name,
            "kind": "pool_open_blocked",
            "count": pool_full + stagger,
            "pool_full_no_victim": pool_full,
            "stagger_cooldown": stagger,
            "window_sec": min(int(window_sec), STAGGER_COOLDOWN_RECENCY_SEC) if (pool_full == 0 and now_ts is not None) else int(window_sec),
        })
    if card_skipped >= CARD_SKIPPED_ALERT_THRESHOLD:
        anomalies.append({
            "account": acct_name,
            "kind": "card_skipped",
            "count": card_skipped,
            "window_sec": int(window_sec),
        })
    return anomalies


def _build_approval_finding(anom: dict) -> dict:
    kind = str(anom.get("kind") or "")
    acct = str(anom.get("account") or "").strip()
    count = max(1, int(anom.get("count") or 1))
    finding = {
        "kind": kind,
        "account": acct,
        "count": count,
        "detail": f"Approval-queue anomaly {kind} on {acct or 'unknown'} (count={count})",
    }
    for extra in ("chat_ids", "pool_full_no_victim", "stagger_cooldown", "window_sec"):
        if extra in anom:
            finding[extra] = anom[extra]
    return finding


def detect_approval_queue_findings(anomalies: Optional[list]) -> list:
    """Convert persistent approval-queue anomalies into L0.5 sentinel findings."""
    findings = []
    seen = set()
    for anom in anomalies or ():
        if not isinstance(anom, dict):
            continue
        kind = str(anom.get("kind") or "")
        if kind not in APPROVAL_QUEUE_SENTINEL_KINDS:
            continue
        acct = str(anom.get("account") or "").strip()
        key = (kind, acct)
        if key in seen:
            continue
        seen.add(key)
        findings.append(_build_approval_finding(anom))
    return findings


FLAGGED_TAB_STATES = frozenset({"WAITING_APPROVAL", "STALE_FLAG"})


def _tab_matches_key(tab: dict, target_key: str) -> bool:
    for field in ("chat_id", "url", "intended_url"):
        val = str(tab.get(field) or "").strip().lower() if field == "chat_id" else _norm_url_key(tab.get(field))
        if val and val == target_key:
            return True
    return False


def is_chat_flagged_in_status(st_doc: Optional[dict], chat_url: object) -> bool:
    """Return True if chat_url has sidebar_hot priority>=2 or WAITING_APPROVAL/STALE_FLAG tab state."""
    target_key = _norm_url_key(chat_url)
    if not target_key or not isinstance(st_doc, dict) or not st_doc:
        return False
    hot = st_doc.get("sidebar_hot")
    if isinstance(hot, list) and any(
        isinstance(i, dict) and _coerce_priority(i.get("priority")) >= 2 and _norm_chat_key(i) == target_key
        for i in hot
    ):
        return True
    tabs = st_doc.get("tabs")
    return isinstance(tabs, list) and any(
        isinstance(t, dict)
        and str(t.get("state") or "").strip().upper() in FLAGGED_TAB_STATES
        and _tab_matches_key(t, target_key)
        for t in tabs
    )


def is_sentinel_chat_flagged(root, rec: dict) -> bool:
    """Return True if rec's account status.json still flags rec['chat_url']."""
    acct = str(rec.get("account") or "").strip()
    if not acct or not rec.get("chat_url"):
        return False
    try:
        from account_ctx import AccountError, load_account, read_account_status
        st_doc = read_account_status(load_account(acct, root=root))
    except (AccountError, OSError, ValueError):
        return False
    return is_chat_flagged_in_status(st_doc, rec.get("chat_url"))
