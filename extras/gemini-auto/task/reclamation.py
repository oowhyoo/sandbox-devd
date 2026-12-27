"""Deterministic lease reclamation policies for mission, control, and saturated-sandbox leases."""

import pathlib
from typing import Callable, Optional

from task.anomalies import detect_task_dead_stream_stall
from task.lease_gc import reclaim_halted_terminal_tasks
from task.lifecycle import is_lease_protected, is_lease_safe_to_reclaim, saturated_account_reason
from task.mission import read_missions_with_archive
from task.service import cmd_read, cmd_rm
from task.store import TaskError, TaskStore

TERMINAL_MISSION_STATUSES = frozenset({"DONE", "HALTED", "PARKED_NEEDS_DECISION", "VERIFY_PENDING", "FAILED"})
_RECLAIMABLE_SUPERSEDED_STATUSES = frozenset({"TURN_COMPLETED", "HALTED"})


def _dedup_task_ids(items: list) -> list:
    out = []
    seen = set()
    for raw in items:
        tid = str(raw or "").strip()
        if tid and tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out


def record_mission_attempt(mission: dict, new_task_id: str) -> str:
    """Append prior last_task_id and new_task_id to mission.attempt_task_ids; return superseded tid."""
    prev_tid = str(mission.get("last_task_id") or "").strip()
    next_tid = str(new_task_id or "").strip()
    raw = mission.get("attempt_task_ids")
    existing = list(raw) if isinstance(raw, list) else []
    mission["attempt_task_ids"] = _dedup_task_ids(existing + [prev_tid, next_tid])
    return prev_tid if (prev_tid and prev_tid != next_tid) else ""


def release_superseded_task_quietly(store: TaskStore, task_id: str, client_factory: Callable) -> bool:
    """Quietly release a superseded/completed attempt lease once it is no longer RUNNING."""
    tid = str(task_id or "").strip()
    rec = store.get_task(tid) if tid else None
    if not rec or rec.get("status") == "RELEASED":
        return False
    try:
        snap = cmd_read(store, tid, full=False, client_factory=client_factory)
    except TaskError:
        return False
    if str(snap.get("status") or "").upper() not in _RECLAIMABLE_SUPERSEDED_STATUSES:
        return False
    if not is_lease_safe_to_reclaim(snap, rec):
        return False
    try:
        cmd_rm(store, tid, client_factory=client_factory)
    except TaskError:
        return False
    return True


def _collect_mission_attempt_ids(item: dict) -> list:
    raw = item.get("attempt_task_ids")
    candidates = list(raw) if isinstance(raw, list) else []
    candidates.append(item.get("last_task_id") or "")
    return _dedup_task_ids(candidates)


def _mission_reclaim_targets(item: dict) -> list:
    status = str(item.get("status") or "").upper()
    all_ids = _collect_mission_attempt_ids(item)
    if status in TERMINAL_MISSION_STATUSES:
        return all_ids
    cur = str(item.get("last_task_id") or "").strip()
    return [t for t in all_ids if t != cur]


def collect_reclaimable_mission_task_ids(root: pathlib.Path) -> tuple:
    """Return (terminal_ids, superseded_ids) across active and archived missions."""
    terminal_ids = set()
    superseded_ids = set()
    for item in read_missions_with_archive(root) or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").upper()
        targets = _mission_reclaim_targets(item)
        if status in TERMINAL_MISSION_STATUSES:
            terminal_ids.update(targets)
        else:
            superseded_ids.update(targets)
    return terminal_ids, superseded_ids


def reclaim_completed_mission_leases(store: TaskStore, doc: dict, client_factory: Callable) -> list:
    """Reclaim safe completed/superseded mission leases during dispatcher reconciliation."""
    candidates = []
    for item in doc.get("missions") or []:
        if isinstance(item, dict):
            candidates.extend(_mission_reclaim_targets(item))
    return [tid for tid in _dedup_task_ids(candidates) if release_superseded_task_quietly(store, tid, client_factory)]


def safe_reclaim_completed_task(store: TaskStore, tid: str, client_factory: Callable) -> bool:
    rec = store.get_task(tid)
    if is_lease_protected(rec):
        return False
    try:
        fresh = cmd_read(store, tid, full=False, client_factory=client_factory)
    except TaskError:
        return False
    if str(fresh.get("status") or "") != "TURN_COMPLETED":
        return False
    if not is_lease_safe_to_reclaim(fresh, rec):
        return False
    try:
        cmd_rm(store, tid, client_factory=client_factory)
    except TaskError:
        return False
    return True


def safe_reclaim_terminal_mission_task(
    store: TaskStore,
    tid: str,
    client_factory: Callable,
    allow_halted: bool = False,
) -> bool:
    try:
        fresh = cmd_read(store, tid, full=False, client_factory=client_factory)
    except TaskError:
        return False
    if fresh.get("has_pending_card") or int(fresh.get("active_streams") or 0) > 0:
        return False
    status = str(fresh.get("status") or "")
    if status == "TURN_COMPLETED" or (allow_halted and status == "HALTED"):
        if fresh.get("is_generating"):
            return False
    elif detect_task_dead_stream_stall(store.root, fresh) is None:
        return False
    try:
        cmd_rm(store, tid, client_factory=client_factory)
    except TaskError:
        return False
    return True


def _reclaim_mission_candidates(
    store: TaskStore,
    candidates: list,
    seen: set,
    client_factory: Callable,
) -> list:
    reclaimed = []
    for tid in candidates:
        if not tid or tid in seen:
            continue
        if safe_reclaim_terminal_mission_task(store, tid, client_factory, allow_halted=True):
            reclaimed.append(tid)
            seen.add(tid)
    return reclaimed


def _collect_active_mission_cands(tasks: list, target_ids: set, stalled: set) -> list:
    out = []
    for task in tasks:
        tid = str(task.get("task_id") or "")
        if tid in target_ids and (str(task.get("status") or "") in _RECLAIMABLE_SUPERSEDED_STATUSES or tid in stalled):
            out.append(tid)
    return out


def reclaim_mission_leases(
    store: TaskStore,
    tasks: list,
    already_reclaimed: set,
    client_factory: Callable,
    stuck_worker_ids: Optional[set] = None,
) -> list:
    terminal_ids, superseded_ids = collect_reclaimable_mission_task_ids(store.root)
    target_ids = terminal_ids | superseded_ids
    if not target_ids:
        return []
    stalled = stuck_worker_ids or set()
    active_cands = _collect_active_mission_cands(tasks, target_ids, stalled)
    halted_cands = [str(r["task_id"]) for r in store.list_tasks() if r.get("status") == "HALTED" and r.get("task_id") in target_ids]
    seen = set(already_reclaimed)
    reclaimed = reclaim_halted_terminal_tasks(store, terminal_ids - seen, client_factory)
    seen.update(reclaimed)
    reclaimed.extend(_reclaim_mission_candidates(store, active_cands + halted_cands, seen, client_factory))
    return reclaimed


def _is_saturated_completed_candidate(task: dict, snap_by_name: dict, seen: set) -> bool:
    tid = str(task.get("task_id") or "")
    if not tid or tid in seen or str(task.get("status") or "") != "TURN_COMPLETED":
        return False
    snap = snap_by_name.get(str(task.get("account") or ""))
    return bool(snap and saturated_account_reason(snap, task_model=str(task.get("model") or "")))


def reclaim_saturated_sandbox_leases(
    store: TaskStore,
    snaps: list,
    tasks: list,
    already_reclaimed: set,
    client_factory: Callable,
) -> list:
    """Proactively reclaim safe TURN_COMPLETED leases on quota-saturated sandboxes."""
    snap_by_name = {str(s.get("name") or ""): s for s in snaps if isinstance(s, dict) and s.get("name")}
    seen = set(already_reclaimed)
    reclaimed = []
    for task in tasks:
        if not _is_saturated_completed_candidate(task, snap_by_name, seen):
            continue
        tid = str(task.get("task_id") or "")
        if safe_reclaim_completed_task(store, tid, client_factory):
            reclaimed.append(tid)
            seen.add(tid)
    return reclaimed
