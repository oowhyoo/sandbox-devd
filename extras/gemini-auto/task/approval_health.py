"""Approval-queue observability and L0.5 sentinel helpers."""

from typing import Optional

from app.diag_store import extract_chat_id

STAGGER_COOLDOWN_ALERT_THRESHOLD = 5
CARD_SKIPPED_ALERT_THRESHOLD = 5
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


def detect_unmounted_flagged_chats(acct_name: str, st_doc: Optional[dict]) -> list:
    """Detect priority>=2 flagged sidebar_hot chats missing from live tabs."""
    if not isinstance(st_doc, dict):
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


def _tally_approval_diags(rows: list) -> tuple:
    pool_full = 0
    stagger = 0
    card_skipped = 0
    for rec in rows or ():
        if not isinstance(rec, dict):
            continue
        kind = str(rec.get("kind") or "")
        reason = str(rec.get("reason") or "")
        if kind == "pool_open_blocked" and reason == "pool_full_no_victim":
            pool_full += 1
        elif kind == "pool_open_blocked" and reason == "stagger_cooldown":
            stagger += 1
        elif kind == "card_skipped":
            card_skipped += 1
    return pool_full, stagger, card_skipped


def collect_approval_diag_anomalies(acct_name: str, rows: list, window_sec: int = 3600) -> list:
    """Aggregate pool_open_blocked and sustained card_skipped spikes from diag rows."""
    pool_full, stagger, card_skipped = _tally_approval_diags(rows)
    anomalies = []
    if pool_full >= 1 or stagger >= STAGGER_COOLDOWN_ALERT_THRESHOLD:
        anomalies.append({
            "account": acct_name,
            "kind": "pool_open_blocked",
            "count": pool_full + stagger,
            "pool_full_no_victim": pool_full,
            "stagger_cooldown": stagger,
            "window_sec": int(window_sec),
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
