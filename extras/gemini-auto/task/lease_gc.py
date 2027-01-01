"""Atomic terminal lease GC and live sandbox lease reconciler (NORN-11).

Enforces the invariant ``active_leases == running_workers + running_brains``:
1. Immediate lease release on terminal mission/task transitions (DONE/HALTED/FAILED).
2. Live sandbox LEASED tab reconciliation at the start of every dispatcher cycle
   and patrol sweep, unconditionally reaping untracked/terminal/orphaned leases
   outside the creation grace window (default 60s).
"""

import json
import pathlib
import re
import time
from typing import Callable, Optional

from account_ctx import list_accounts
from app.diag_store import append_diag
from swarm.lease_client import UnixLeaseClient
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, read_archived_missions_tail, read_missions
from task.reports import rotate_meta_audit_report
from task.service import cmd_rm
from task.store import TaskError, TaskStore, parse_iso_ts

DEFAULT_LEASE_GRACE_SEC = 60.0
BLANK_TAB_ZOMBIE_SEC = 120.0
DRIFTED_CANONICAL_ZOMBIE_SEC = 600.0
TERMINAL_MISSION_STATES = frozenset({"DONE", "HALTED", "FAILED", "PARKED_NEEDS_DECISION", "PROMOTED", "AUTO_DROPPED"})
NON_ACTIVE_MISSION_STATES = TERMINAL_MISSION_STATES | frozenset({"VERIFY_PENDING"})
TERMINAL_TASK_STATES = frozenset({"DONE", "HALTED", "FAILED", "RELEASED"})
TERMINAL_LIVE_LEASE_STATES = frozenset({"HALTED", "FAILED"})
BLANK_TAB_ZOMBIE_STATES = frozenset({"STARTING", "RUNNING"})
_ACTIVE_DOM_STATES = frozenset({"THINKING", "TOOL_RUNNING"})
_ACTIVE_SIDEBAR_ICONS = frozenset({"progress_activity", "flag"})
_APP_SID_RE = re.compile(r"/app/([0-9a-fA-F]{16})(?:[/?#]|$)")
_CRITIC_TITLE_PREFIX = "GTask L2 Critic: "
_META_STATE_FILE = "meta_audit_state.json"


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


def _load_critic_mid_by_tid(root: pathlib.Path) -> dict:
    path = root / _META_STATE_FILE
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hist = doc.get("critic_history") if isinstance(doc, dict) else None
    if not isinstance(hist, dict):
        return {}
    out = {}
    for key, entry in hist.items():
        if not isinstance(entry, dict):
            continue
        mid = str(key).split(":", 1)[0].strip()
        tid = str(entry.get("task_id") or "").strip()
        if mid and tid:
            out.setdefault(tid, mid)
    return out


def _critic_orphan_reason(task_rec: dict, index: dict) -> str:
    tid = str(task_rec.get("task_id") or "").strip()
    mid = index["critic_mid_by_tid"].get(tid, "")
    if not mid:
        req_title = str(task_rec.get("requested_title") or "").strip()
        if req_title.startswith(_CRITIC_TITLE_PREFIX):
            mid = req_title[len(_CRITIC_TITLE_PREFIX):].strip()
    if not mid:
        return ""
    cm_status = index["mission_status_by_id"].get(mid, "")
    if cm_status and cm_status != "VERIFY_PENDING":
        return f"critic_mission_{cm_status.lower()}"
    return ""


def _index_mission_statuses(missions: list) -> tuple:
    mission_status_by_tid = {}
    mission_status_by_id = {}
    in_progress_tids = set()
    for m in missions:
        mid = str(m.get("id") or "").strip()
        tid = str(m.get("last_task_id") or "").strip()
        st = str(m.get("status") or "").upper()
        if mid:
            mission_status_by_id.setdefault(mid, st)
        if not tid:
            continue
        mission_status_by_tid.setdefault(tid, st)
        if st == "IN_PROGRESS":
            in_progress_tids.add(tid)
    return mission_status_by_tid, mission_status_by_id, in_progress_tids


def _build_lease_index(store: TaskStore, missions_doc: Optional[dict]) -> dict:
    task_by_key = {}
    for rec in store.list_tasks():
        acct = str(rec.get("account") or "").strip()
        lid = str(rec.get("lease_id") or "").strip()
        if acct and lid:
            task_by_key[(acct, lid)] = rec
    by_tid, by_id, in_progress = _index_mission_statuses(_load_all_missions(store.root, missions_doc))
    return {
        "task_by_key": task_by_key,
        "mission_status_by_tid": by_tid,
        "mission_status_by_id": by_id,
        "critic_mid_by_tid": _load_critic_mid_by_tid(store.root),
        "in_progress_tids": in_progress,
    }


def _extract_app_sid(url: object) -> str:
    s = str(url or "").strip().split("#", 1)[0].split("?", 1)[0]
    m = _APP_SID_RE.search(s)
    return m.group(1).lower() if m else ""


def _lease_last_activity_ts(lease: dict, task_rec: Optional[dict]) -> Optional[float]:
    for raw in (lease.get("last_activity_at"), lease.get("last_activity_ts"), (task_rec or {}).get("last_activity_at")):
        ts = _parse_ts(raw)
        if ts is not None:
            return ts
    return _lease_created_ts(lease, task_rec)


def _hot_item_sid(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    icons = item.get("icons")
    if not isinstance(icons, list) or not any(str(ic).strip() in _ACTIVE_SIDEBAR_ICONS for ic in icons):
        return ""
    cid = str(item.get("chat_id") or "").strip().lower()
    return cid or _extract_app_sid(item.get("url"))


def _extract_hot_sids(hot: object) -> frozenset:
    if not isinstance(hot, list):
        return frozenset()
    return frozenset(sid for item in hot if (sid := _hot_item_sid(item)))


def _parse_status_tabs(tabs: object) -> tuple:
    tab_urls, tab_dom_states = {}, {}
    if not isinstance(tabs, list):
        return tab_urls, tab_dom_states
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        lid = str(tab.get("lease_id") or "").strip()
        if not lid:
            continue
        url = str(tab.get("url") or "").strip()
        dom = str(tab.get("dom_state") or "").strip().upper()
        if url:
            tab_urls[lid] = url
        if dom:
            tab_dom_states[lid] = dom
    return tab_urls, tab_dom_states


def _empty_status_ctx() -> dict:
    return {"tab_urls": {}, "tab_dom_states": {}, "hot_sids": frozenset()}


def _load_status_ctx(acct) -> dict:
    sp = getattr(acct, "status_file", None) or (acct.state_dir / "status.json" if getattr(acct, "state_dir", None) else None)
    if not sp or not sp.is_file():
        return _empty_status_ctx()
    try:
        doc = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_status_ctx()
    if not isinstance(doc, dict):
        return _empty_status_ctx()
    tab_urls, tab_dom_states = _parse_status_tabs(doc.get("tabs"))
    return {"tab_urls": tab_urls, "tab_dom_states": tab_dom_states, "hot_sids": _extract_hot_sids(doc.get("sidebar_hot"))}


def _first_url(*candidates: object) -> str:
    for val in candidates:
        s = str(val or "").strip()
        if s:
            return s
    return ""


def _drifted_canonical_idle_expired(lease: dict, task_rec: Optional[dict], now_ts: float, canonical_sid: str, ctx: Optional[dict]) -> bool:
    dom_state = (ctx or {}).get("dom_state", "")
    hot_sids = (ctx or {}).get("hot_sids", frozenset())
    eff_dom = str(dom_state or lease.get("dom_state") or "").strip().upper()
    if eff_dom in _ACTIVE_DOM_STATES or canonical_sid in hot_sids:
        return False
    idle_sec = int((task_rec or {}).get("idle_timeout_sec") or lease.get("idle_timeout_sec") or 0)
    threshold = min(float(idle_sec), DRIFTED_CANONICAL_ZOMBIE_SEC) if idle_sec > 0 else DRIFTED_CANONICAL_ZOMBIE_SEC
    last_act_ts = _lease_last_activity_ts(lease, task_rec)
    return last_act_ts is not None and (now_ts - last_act_ts) >= threshold


def _is_blank_tab_zombie(
    lease: dict,
    task_rec: Optional[dict],
    now_ts: float,
    status_tab_url: str = "",
    status_ctx: Optional[dict] = None,
) -> bool:
    if str(lease.get("status") or "").upper() not in BLANK_TAB_ZOMBIE_STATES:
        return False
    if lease.get("is_generating") or int(lease.get("active_streams") or 0) > 0:
        return False
    candidates = (status_tab_url, lease.get("url"), lease.get("chat_url"), (task_rec or {}).get("chat_url"))
    if _extract_app_sid(_first_url(*candidates)):
        return False
    canonical_sid = next((sid for c in candidates if (sid := _extract_app_sid(c))), "")
    if not canonical_sid:
        created_ts = _lease_created_ts(lease, task_rec)
        return created_ts is not None and (now_ts - created_ts) >= BLANK_TAB_ZOMBIE_SEC
    return _drifted_canonical_idle_expired(lease, task_rec, now_ts, canonical_sid, status_ctx)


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
    if role == "critic":
        critic_reason = _critic_orphan_reason(task_rec, index)
        if critic_reason:
            return critic_reason
    if now_ts is not None and _is_blank_tab_zombie(
        lease,
        task_rec,
        now_ts,
        index.get("status_tab_urls", {}).get(lid, ""),
        status_ctx={"dom_state": index.get("status_tab_dom_states", {}).get(lid, ""), "hot_sids": index.get("status_hot_sids", frozenset())},
    ):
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
    sctx = _load_status_ctx(acct)
    acct_index = {
        **index,
        "status_tab_urls": sctx["tab_urls"],
        "status_tab_dom_states": sctx["tab_dom_states"],
        "status_hot_sids": sctx["hot_sids"],
    }
    ctx = (acct.name, acct_index)
    for lease in doc.get("leases") or []:
        reap_item, skip_item = _process_single_lease(store, client, ctx, lease, opts)
        if reap_item is not None:
            if str(reap_item.get("reason") or "").startswith("zombie_blank_tab_"):
                append_diag(acct.state_dir, reap_item["reason"], "warn", {"lease_id": reap_item["lease_id"], "task_id": reap_item.get("task_id", "")}, now=opts["now_ts"])
            reaped.append(reap_item)
        elif skip_item is not None:
            grace_skipped.append(skip_item)
    return reaped, grace_skipped


from contextlib import contextmanager
from contextvars import ContextVar

_SUPPRESS_COMPACTION: ContextVar[bool] = ContextVar("suppress_lease_gc_compaction", default=False)


@contextmanager
def suppress_lease_gc_compaction():
    token = _SUPPRESS_COMPACTION.set(True)
    try:
        yield
    finally:
        _SUPPRESS_COMPACTION.reset(token)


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
    run_compaction = not _SUPPRESS_COMPACTION.get()
    tasks_compacted = store.compact_tasks(now_ts=ts_now) if run_compaction else {"archived_count": 0, "kept_count": 0, "archived_ids": [], "skipped": True}
    meta_audit_rotated = rotate_meta_audit_report(store.root) if run_compaction else {"rotated": False, "archived_runs": 0, "kept_runs": 0, "skipped": True}
    return {
        "reaped": reaped,
        "reaped_count": len(reaped),
        "reaped_task_ids": [r["task_id"] for r in reaped if r.get("task_id")],
        "reaped_lease_ids": [r["lease_id"] for r in reaped],
        "grace_skipped": grace_skipped,
        "tasks_compacted": tasks_compacted,
        "meta_audit_rotated": meta_audit_rotated,
    }
