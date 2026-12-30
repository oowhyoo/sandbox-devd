import math
import time
from typing import Callable, Optional

from account_ctx import AccountError, list_accounts, load_account
from swarm.lease_client import UnixLeaseClient
from task.invariants import (
    CONTROL_RECLAIM_GRACE_SEC,
    RECLAIMABLE_COMPLETED_STATUSES,
    can_reclaim_lease,
    load_recent_devd_sid_ts,
)
from task.quota import is_captcha_cooldown_reason
from task.store import TaskError, TaskStore, parse_duration, parse_iso_ts
from task.tier_quota import BudgetPolicy, DEFAULT_HARD_5H_PCT

DEFAULT_IDLE_SPEC = "10m"
SATURATED_5H_PCT = DEFAULT_HARD_5H_PCT
_TERMINAL_WAIT_STATUSES = {"TURN_COMPLETED", "HALTED"}
_INFINITE_WAIT_SPECS = frozenset({"0", "0s", "0m", "0h", "inf", "infinite", "none"})
DEFAULT_WAIT_TIMEOUT = "10m"
DEFAULT_WAIT_POLL_SEC = 0.25


def parse_wait_timeout(raw: str) -> Optional[int]:
    val = str(raw or "").strip().lower()
    if val in _INFINITE_WAIT_SPECS:
        return None
    return parse_duration(raw)


def _is_snapshot_terminal(snap: dict) -> bool:
    st = str(snap.get("status") or "")
    if st == "HALTED":
        return True
    if st != "TURN_COMPLETED":
        return False
    return not (snap.get("is_generating") or snap.get("has_pending_card") or int(snap.get("active_streams") or 0) > 0)


def _compact_live_lease(item: dict) -> dict:
    return {
        "lease_id": str(item.get("lease_id") or ""),
        "chat_url": str(item.get("chat_url") or ""),
        "status": str(item.get("status") or ""),
        "turn_seq": int(item.get("turn_seq") or 0),
        "approvals": int(item.get("approvals") or 0),
        "is_generating": bool(item.get("is_generating")),
        "has_pending_card": bool(item.get("has_pending_card")),
        "active_streams": int(item.get("active_streams") or 0),
        "turn_completed_at": str(item.get("turn_completed_at") or ""),
    }


def _extract_live_lease_maps(doc: dict) -> tuple:
    live_ids, live_urls, live_meta = set(), {}, {}
    for item in doc.get("leases") or []:
        if not isinstance(item, dict) or not item.get("lease_id"):
            continue
        lid = str(item["lease_id"])
        live_ids.add(lid)
        if item.get("chat_url"):
            live_urls[lid] = str(item["chat_url"])
        live_meta[lid] = _compact_live_lease(item)
    return live_ids, live_urls, live_meta


def reconcile_active_accounts(store: TaskStore, tasks: list, client_factory: Callable) -> dict:
    active_accounts = sorted({t.get("account") for t in tasks if t.get("status") == "ACTIVE" and t.get("account")})
    live_by_lease = {}
    for acct_name in active_accounts:
        try:
            ctx = load_account(acct_name, root=store.root)
        except AccountError:
            continue
        st, doc = client_factory(ctx.sock_path).list_leases()
        if st != 200 or not doc.get("ok"):
            continue
        live_ids, live_urls, live_meta = _extract_live_lease_maps(doc)
        store.reconcile_account(acct_name, live_ids, live_urls=live_urls, live_meta=live_meta)
        for lid, meta in live_meta.items():
            live_by_lease[(acct_name, lid)] = meta
    return live_by_lease


def _wait_is_done(snapshots: list, wait_any: bool) -> bool:
    flags = [_is_snapshot_terminal(s) for s in snapshots]
    return any(flags) if wait_any else all(flags)


def _wait_backoff(
    poll_sec: float,
    remaining: Optional[float],
    timeout_sec: Optional[int],
    max_poll: float = 5.0,
) -> float:
    sleep_for = poll_sec if remaining is None else min(poll_sec, remaining)
    time.sleep(max(0.0, sleep_for))
    if timeout_sec is not None and timeout_sec <= 5:
        return poll_sec
    return min(max_poll, poll_sec * 1.5)


def _init_wait_clock(timeout_spec: str) -> tuple:
    timeout_sec = parse_wait_timeout(timeout_spec or DEFAULT_WAIT_TIMEOUT)
    deadline = None if timeout_sec is None else (time.monotonic() + timeout_sec)
    poll_sec = DEFAULT_WAIT_POLL_SEC if (timeout_sec is not None and timeout_sec <= 5) else 1.0
    return timeout_sec, deadline, poll_sec


def _partition_wait_sessions(snapshots: list) -> dict:
    completed_ids = [s["task_id"] for s in snapshots if s.get("status") == "TURN_COMPLETED"]
    halted_ids = [s["task_id"] for s in snapshots if s.get("status") == "HALTED"]
    pending_ids = [s["task_id"] for s in snapshots if s.get("status") not in _TERMINAL_WAIT_STATUSES]
    return {
        "completed_ids": completed_ids,
        "halted_ids": halted_ids,
        "pending_ids": pending_ids,
    }


def _format_halt_summary(halted: list) -> str:
    parts = [
        f"{s['task_id']}({s['halt_reason']} vnc_port={s['vnc_port']} url={s['chat_url']})"
        for s in halted
    ]
    return "Task session halted: " + ", ".join(parts)


def _finalize_wait_result(snapshots: list, timed_out: bool, partial: bool, label: str) -> dict:
    parts = _partition_wait_sessions(snapshots)
    extra = {"sessions": snapshots, **parts}
    if timed_out:
        if partial and parts["completed_ids"]:
            return {"ok": True, "outcome": "PARTIAL", "timed_out": True, **extra}
        raise TaskError("ERR_WAIT_TIMEOUT", f"Timed out {label}", 1, extra=extra)
    if parts["halted_ids"]:
        if partial and parts["completed_ids"]:
            return {"ok": True, "outcome": "PARTIAL", "timed_out": False, **extra}
        halted = [s for s in snapshots if s.get("status") == "HALTED"]
        raise TaskError("ERR_TASK_HALTED", _format_halt_summary(halted), 1, extra=extra)
    return {"ok": True, "outcome": "COMPLETED", **extra}


def _poll_snapshots(store: TaskStore, ids: list, read_fn: Callable, on_snapshot: object) -> list:
    snapshots = [read_fn(store, tid) for tid in ids]
    if callable(on_snapshot):
        on_snapshot(snapshots)
    return snapshots


def _remaining_sec(deadline: Optional[float]) -> Optional[float]:
    return None if deadline is None else (deadline - time.monotonic())


def wait_for_tasks(
    store: TaskStore,
    task_ids: list,
    read_fn: Callable,
    timeout_spec: str = DEFAULT_WAIT_TIMEOUT,
    opts: Optional[dict] = None,
) -> dict:
    ids = [str(t or "").strip() for t in task_ids if str(t or "").strip()]
    if not ids:
        raise TaskError("ERR_INVALID_ARGS", "At least one task_id is required", 2)
    cfg = opts if isinstance(opts, dict) else {}
    timeout_sec, deadline, poll_sec = _init_wait_clock(timeout_spec)
    max_poll = float(cfg.get("max_poll_sec") or 5.0)
    timed_out = False
    while True:
        snapshots = _poll_snapshots(store, ids, read_fn, cfg.get("on_snapshot"))
        if _wait_is_done(snapshots, bool(cfg.get("any"))):
            break
        remaining = _remaining_sec(deadline)
        if remaining is not None and remaining <= 0:
            timed_out = True
            break
        poll_sec = _wait_backoff(poll_sec, remaining, timeout_sec, max_poll=max_poll)
    label = f"after {timeout_spec} waiting for {', '.join(ids)}"
    return _finalize_wait_result(snapshots, timed_out, bool(cfg.get("partial")), label)


def is_lease_protected(task: Optional[dict]) -> bool:
    return bool(isinstance(task, dict) and (task.get("keep_warm") or task.get("pinned")))


def is_lease_safe_to_reclaim(lease: dict, task: Optional[dict] = None) -> bool:
    if is_lease_protected(task):
        return False
    if lease.get("is_generating") or lease.get("has_pending_card"):
        return False
    return int(lease.get("active_streams") or 0) == 0


def resolve_idle_anchor_ts(lease: dict, task: dict) -> float:
    return (
        parse_iso_ts(lease.get("turn_completed_at"))
        or parse_iso_ts(task.get("turn_completed_at"))
        or parse_iso_ts(task.get("completed_at"))
        or parse_iso_ts(lease.get("last_activity_at"))
        or parse_iso_ts(task.get("last_activity_at"))
        or parse_iso_ts(task.get("updated_at"))
        or 0.0
    )


def _usage_saturation_reason(usage: object, hard_5h_pct: float = DEFAULT_HARD_5H_PCT) -> str:
    if not isinstance(usage, dict):
        return ""
    cur = usage.get("current_pct")
    if isinstance(cur, bool) or not isinstance(cur, (int, float)) or not math.isfinite(cur):
        return ""
    return f"quota_5h_pct:{int(cur)}" if float(cur) >= float(hard_5h_pct) else ""


def _cooldown_saturation_reason(quota: object, task_model: str) -> str:
    if not isinstance(quota, dict):
        return ""
    want_model = str(task_model or "").strip().lower()
    for cd in quota.get("cooldowns") or []:
        if not isinstance(cd, dict) or is_captcha_cooldown_reason(cd.get("reason")):
            continue
        cd_model = str(cd.get("model") or "").strip().lower()
        if cd_model == "*" or (want_model and cd_model == want_model):
            return f"cooldown:{cd_model}:{cd.get('reason') or 'active'}"
    return ""


def saturated_account_reason(snap: dict, task_model: str = "", policy: Optional[BudgetPolicy] = None) -> str:
    if not snap.get("running") or str(snap.get("auth_state") or "") != "OK":
        return ""
    hard_pct = policy.hard_5h_pct if policy is not None else BudgetPolicy().hard_5h_pct
    return _usage_saturation_reason(snap.get("usage"), hard_pct) or _cooldown_saturation_reason(snap.get("quota"), task_model)


def is_control_reclaim_in_grace(
    role: str,
    snap: dict,
    rec: Optional[dict] = None,
    now_ts: Optional[float] = None,
    grace_sec: int = CONTROL_RECLAIM_GRACE_SEC,
) -> bool:
    """Return True when a TURN_COMPLETED critic/meta_audit/brain lease is inside its inter-tool grace window."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    probe = dict(snap) if isinstance(snap, dict) else {}
    probe.setdefault("status", "TURN_COMPLETED")
    _, reason = can_reclaim_lease(role, probe, rec or {}, now_ts=ref_now, grace_sec=grace_sec)
    return reason == "control_reclaim_grace"


def _is_idle_completed(
    lease: dict,
    task: dict,
    override_sec: int,
    now_ts: float,
    recent_devd_sid_ts: Optional[dict] = None,
) -> bool:
    role = str(task.get("role") or "").strip().lower()
    allowed, _ = can_reclaim_lease(role, lease, task, now_ts=now_ts, recent_devd_sid_ts=recent_devd_sid_ts)
    if not allowed:
        return False
    if task.get("auto_release") and role != "worker":
        return True
    task_idle_sec = int(task.get("idle_timeout_sec") or lease.get("idle_timeout_sec") or 0)
    if override_sec > 0 and task_idle_sec > 0:
        threshold = min(override_sec, task_idle_sec)
    else:
        threshold = override_sec or task_idle_sec or parse_duration(DEFAULT_IDLE_SPEC)
    anchor_ts = resolve_idle_anchor_ts(lease, task)
    return anchor_ts > 0.0 and (now_ts - anchor_ts) >= threshold


def _active_tasks_by_lease(store: TaskStore, acct_name: str) -> dict:
    return {
        str(t["lease_id"]): t
        for t in store.list_tasks()
        if t.get("account") == acct_name and t.get("status") == "ACTIVE" and t.get("lease_id")
    }


def _release_one_idle(store: TaskStore, acct_name: str, client, lease: dict, task: dict):
    lid = str(lease["lease_id"])
    rel_st, rel_doc = client.release_lease(lid)
    if rel_st not in (200, 404) and not rel_doc.get("ok"):
        return None
    tid = str(task.get("task_id") or "")
    if tid:
        store.update_task(tid, lambda item: item.__setitem__("status", "RELEASED"))
    return {
        "account": acct_name,
        "lease_id": lid,
        "task_id": tid or lid,
        "chat_url": str(task.get("chat_url") or lease.get("chat_url") or ""),
    }


def _prune_account(
    store: TaskStore,
    acct,
    override_sec: int,
    client_factory: Callable,
    *,
    now_ts: float,
    recent_devd_sid_ts: Optional[dict] = None,
) -> list:
    client = client_factory(acct.sock_path)
    st, doc = client.list_leases()
    if st != 200 or not doc.get("ok"):
        return []
    tasks_by_lease = _active_tasks_by_lease(store, acct.name)
    reclaimed = []
    for lease in (doc.get("leases") or []):
        if not isinstance(lease, dict) or not lease.get("lease_id"):
            continue
        task = tasks_by_lease.get(str(lease["lease_id"])) or {}
        if not _is_idle_completed(lease, task, override_sec, now_ts, recent_devd_sid_ts=recent_devd_sid_ts):
            continue
        entry = _release_one_idle(store, acct.name, client, lease, task)
        if entry:
            reclaimed.append(entry)
    return reclaimed


def cmd_prune(
    store: TaskStore,
    idle_spec: str = "",
    client_factory: Callable = UnixLeaseClient,
    *,
    now_ts: Optional[float] = None,
    recent_devd_sid_ts: Optional[dict] = None,
) -> dict:
    override_sec = parse_duration(idle_spec) if str(idle_spec or "").strip() else 0
    ref_now = time.time() if now_ts is None else float(now_ts)
    devd_ts = load_recent_devd_sid_ts(now_ts=ref_now) if recent_devd_sid_ts is None else recent_devd_sid_ts
    reclaimed = []
    for acct in list_accounts(root=store.root):
        reclaimed.extend(_prune_account(store, acct, override_sec, client_factory, now_ts=ref_now, recent_devd_sid_ts=devd_ts))
    return {
        "ok": True,
        "reclaimed_count": len(reclaimed),
        "reclaimed_ids": [r["task_id"] for r in reclaimed],
        "reclaimed": reclaimed,
    }
