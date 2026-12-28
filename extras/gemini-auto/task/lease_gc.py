"""Atomic terminal lease GC and live sandbox lease reconciler (NORN-11).

Enforces the invariant ``active_leases == running_workers + running_brains``:
1. Immediate lease release on terminal mission/task transitions (DONE/HALTED/FAILED).
2. Live sandbox LEASED tab reconciliation at the start of every dispatcher cycle
   and patrol sweep, unconditionally reaping untracked/terminal/orphaned leases
   outside the creation grace window (default 60s).
"""

import pathlib
import re
import time
from typing import Callable, Optional

from account_ctx import list_accounts
from swarm.lease_client import UnixLeaseClient
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, read_archived_missions_tail, read_missions
from task.service import cmd_rm
from task.store import TaskError, TaskStore, parse_iso_ts

DEFAULT_LEASE_GRACE_SEC = 60.0
BLANK_TAB_ZOMBIE_SEC = 600.0
TERMINAL_MISSION_STATES = frozenset({"DONE", "HALTED", "FAILED", "PARKED_NEEDS_DECISION", "PROMOTED", "AUTO_DROPPED"})
NON_ACTIVE_MISSION_STATES = TERMINAL_MISSION_STATES | frozenset({"VERIFY_PENDING"})
TERMINAL_TASK_STATES = frozenset({"DONE", "HALTED", "FAILED", "RELEASED"})
TERMINAL_LIVE_LEASE_STATES = frozenset({"HALTED", "FAILED"})
BLANK_TAB_ZOMBIE_STATES = frozenset({"STARTING", "RUNNING"})
_APP_SID_RE = re.compile(r"/app/[0-9a-fA-F]{16}(?:[/?#]|$)")


def release_task_lease_quietly(
    store: TaskStore,
    task_id: str,
    client_factory: Callable = UnixLeaseClient,
) -> bool:
    tid = str(task_id or "").strip()
    if not tid or not store.get_task(tid):
        return False
    try:
        cmd_rm(store, tid, client_factory=client_factory)
        return True
    except TaskError:
        return False


def _reconcile_one_terminal_mission(
    store: TaskStore,
    mission: object,
    client_factory: Callable,
) -> Optional[dict]:
    if not isinstance(mission, dict):
        return None
    st = str(mission.get("status") or "").upper()
    if st not in ("DONE", "HALTED", "FAILED", "AUTO_DROPPED"):
        return None
    tid = str(mission.get("last_task_id") or "").strip()
    rec = store.get_task(tid) if tid else None
    if not rec or str(rec.get("status") or "").upper() == "RELEASED":
        return None
    if not release_task_lease_quietly(store, tid, client_factory):
        return None
    return {"mission_id": str(mission.get("id") or ""), "task_id": tid, "from": st, "to": st, "lease_status": "RELEASED"}


def reclaim_halted_terminal_tasks(
    store: TaskStore,
    pending_ids: set,
    client_factory: Callable = UnixLeaseClient,
) -> list:
    out = []
    for tid in sorted(pending_ids):
        rec = store.get_task(tid)
        if rec and str(rec.get("status") or "").upper() in ("HALTED", "FAILED") and release_task_lease_quietly(store, tid, client_factory):
            out.append(tid)
    return out


def reconcile_terminal_mission_leases(
    store: TaskStore,
    doc: dict,
    dry_run: bool = False,
    client_factory: Callable = UnixLeaseClient,
) -> list:
    if dry_run:
        return []
    out = []
    for mission in doc.get("missions") or []:
        tr = _reconcile_one_terminal_mission(store, mission, client_factory)
        if tr is not None:
            out.append(tr)
    return out


def _parse_ts(val: object) -> Optional[float]:
    if isinstance(val, (int, float)) and val > 0:
        ts = float(val)
        return ts / 1000.0 if ts > 1e12 else ts
    return parse_iso_ts(val)


def _lease_created_ts(lease: dict, task_rec: Optional[dict]) -> Optional[float]:
    for raw in (
        lease.get("created_at"),
        lease.get("created_ts"),
        lease.get("createdAt"),
        (task_rec or {}).get("created_at"),
        lease.get("last_activity_at"),
    ):
        ts = _parse_ts(raw)
        if ts is not None:
            return ts
    return None


def _append_unique_archived(active: list, archived: list) -> list:
    seen = {str(m.get("id") or "").strip() for m in active}
    seen.discard("")
    for rec in reversed(archived):
        mid = str(rec.get("id") or "").strip()
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        active.append(rec)
    return active


def _load_all_missions(root: pathlib.Path, missions_doc: Optional[dict]) -> list:
    mpath = root / DEFAULT_MISSIONS_FILE
    doc = missions_doc if isinstance(missions_doc, dict) else (read_missions(mpath) or {})
    active = [m for m in (doc.get("missions") or []) if isinstance(m, dict)]
    archived = read_archived_missions_tail(mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE))
    return _append_unique_archived(active, archived)


def _build_lease_index(store: TaskStore, missions_doc: Optional[dict]) -> dict:
    task_by_key = {}
    for rec in store.list_tasks():
        acct = str(rec.get("account") or "").strip()
        lid = str(rec.get("lease_id") or "").strip()
        if acct and lid:
            task_by_key[(acct, lid)] = rec
    mission_status_by_tid = {}
    in_progress_tids = set()
    for m in _load_all_missions(store.root, missions_doc):
        tid = str(m.get("last_task_id") or "").strip()
        st = str(m.get("status") or "").upper()
        if not tid:
            continue
        mission_status_by_tid.setdefault(tid, st)
        if st == "IN_PROGRESS":
            in_progress_tids.add(tid)
    return {
        "task_by_key": task_by_key,
        "mission_status_by_tid": mission_status_by_tid,
        "in_progress_tids": in_progress_tids,
    }


def _is_blank_tab_zombie(lease: dict, task_rec: Optional[dict], now_ts: float) -> bool:
    live_status = str(lease.get("status") or "").upper()
    if live_status not in BLANK_TAB_ZOMBIE_STATES:
        return False
    if bool(lease.get("is_generating")) or int(lease.get("active_streams") or 0) > 0:
        return False
    chat_url = str(lease.get("chat_url") or (task_rec or {}).get("chat_url") or "").strip()
    if _APP_SID_RE.search(chat_url):
        return False
    created_ts = _lease_created_ts(lease, task_rec)
    return created_ts is not None and (now_ts - created_ts) >= BLANK_TAB_ZOMBIE_SEC


def _orphan_reason(
    acct_name: str,
    lid: str,
    lease: dict,
    index: dict,
    now_ts: Optional[float] = None,
) -> str:
    task_rec = index["task_by_key"].get((acct_name, lid))
    if task_rec is None:
        return "orphan_untracked_lease"
    t_status = str(task_rec.get("status") or "").upper()
    if t_status in TERMINAL_TASK_STATES:
        return f"task_{t_status.lower()}"
    live_status = str(lease.get("status") or "").upper()
    if live_status in TERMINAL_LIVE_LEASE_STATES:
        return f"lease_{live_status.lower()}"
    tid = str(task_rec.get("task_id") or "").strip()
    m_status = index["mission_status_by_tid"].get(tid, "")
    if m_status in NON_ACTIVE_MISSION_STATES:
        return f"mission_{m_status.lower()}"
    role = str(task_rec.get("role") or "").strip().lower()
    if role == "worker" and tid not in index["in_progress_tids"]:
        return "orphan_worker_not_in_progress"
    if now_ts is not None and _is_blank_tab_zombie(lease, task_rec, now_ts):
        return f"zombie_blank_tab_{live_status.lower()}"
    return ""


def _release_live_lease(
    store: TaskStore,
    client,
    lid: str,
    task_rec: Optional[dict],
) -> bool:
    try:
        st, doc = client.release_lease(lid)
    except Exception:
        return False
    if st not in (200, 404) and not (isinstance(doc, dict) and doc.get("ok")):
        return False
    if task_rec and str(task_rec.get("status") or "").upper() != "RELEASED":
        tid = str(task_rec.get("task_id") or "").strip()
        if tid:
            store.update_task(tid, lambda item: item.__setitem__("status", "RELEASED"))
    return True


def _process_single_lease(
    store: TaskStore,
    client,
    ctx: tuple,
    lease: object,
    opts: dict,
) -> tuple:
    if not isinstance(lease, dict):
        return None, None
    lid = str(lease.get("lease_id") or "").strip()
    if not lid:
        return None, None
    acct_name, index = ctx
    reason = _orphan_reason(acct_name, lid, lease, index, now_ts=opts["now_ts"])
    if not reason:
        return None, None
    task_rec = index["task_by_key"].get((acct_name, lid))
    created_ts = _lease_created_ts(lease, task_rec)
    if created_ts is not None and (opts["now_ts"] - created_ts) < opts["grace_sec"]:
        return None, {"account": acct_name, "lease_id": lid, "reason": reason}
    if not _release_live_lease(store, client, lid, task_rec):
        return None, None
    tid = str((task_rec or {}).get("task_id") or "").strip()
    return {"account": acct_name, "lease_id": lid, "task_id": tid, "reason": reason}, None


def _reconcile_account_leases(
    store: TaskStore,
    acct,
    index: dict,
    client_factory: Callable,
    opts: dict,
) -> tuple:
    client = client_factory(acct.sock_path)
    try:
        st, doc = client.list_leases()
    except Exception:
        return [], []
    if st != 200 or not isinstance(doc, dict) or not doc.get("ok"):
        return [], []
    reaped, grace_skipped = [], []
    ctx = (acct.name, index)
    for lease in doc.get("leases") or []:
        reap_item, skip_item = _process_single_lease(store, client, ctx, lease, opts)
        if reap_item is not None:
            reaped.append(reap_item)
        elif skip_item is not None:
            grace_skipped.append(skip_item)
    return reaped, grace_skipped


def reconcile_live_leases(
    store: TaskStore,
    client_factory: Callable = UnixLeaseClient,
    missions_doc: Optional[dict] = None,
    grace_sec: float = DEFAULT_LEASE_GRACE_SEC,
    now_ts: Optional[float] = None,
) -> dict:
    ts_now = time.time() if now_ts is None else float(now_ts)
    opts = {"now_ts": ts_now, "grace_sec": max(0.0, float(grace_sec))}
    index = _build_lease_index(store, missions_doc)
    reaped, grace_skipped = [], []
    for acct in list_accounts(root=store.root):
        r_acct, g_acct = _reconcile_account_leases(store, acct, index, client_factory, opts)
        reaped.extend(r_acct)
        grace_skipped.extend(g_acct)
    return {
        "reaped": reaped,
        "reaped_count": len(reaped),
        "reaped_task_ids": [r["task_id"] for r in reaped if r.get("task_id")],
        "reaped_lease_ids": [r["lease_id"] for r in reaped],
        "grace_skipped": grace_skipped,
    }
