"""Deterministic lease reclamation policies for mission, control, and saturated-sandbox leases."""

import pathlib
import re
import time
from typing import Callable, Optional

from task.anomalies import detect_task_dead_stream_stall
from task.lease_gc import reclaim_halted_terminal_tasks
from task.invariants import (
    CONTROL_RECLAIM_GRACE_SEC,
    RECLAIMABLE_COMPLETED_STATUSES,
    can_reclaim_lease,
    load_recent_devd_sid_ts,
)
from task.lifecycle import (
    is_control_reclaim_in_grace,
    is_lease_protected,
    is_lease_safe_to_reclaim,
    saturated_account_reason,
)
from task.mission import DEFAULT_MISSIONS_FILE, read_missions, read_missions_with_archive
from task.service import cmd_read, cmd_rm, cmd_stop
from task.store import TaskError, TaskStore, parse_iso_ts

TERMINAL_MISSION_STATUSES = frozenset({"DONE", "HALTED", "PARKED_NEEDS_DECISION", "PROMOTED", "VERIFY_PENDING", "FAILED", "PAUSED", "CANCELLED"})
_RECLAIMABLE_SUPERSEDED_STATUSES = frozenset({"TURN_COMPLETED", "HALTED"})
WORKER_SUBAGENT_PARK_GRACE_SEC = 480
WORKER_ACTIVE_WORKTREE_GRACE_SEC = 300
_SUBAGENT_PARK_RE = re.compile(
    r"(?:invoke_subagent|subagent|in parallel|parallel tracks?"
    r"|i(?:\x27m| am) (?:investigating|analyzing|exploring|inspecting|checking|auditing|researching)"
    r"|we(?:\x27re| are) (?:investigating|analyzing|exploring)"
    r"|正在并行|并行(?:调研|排查|分析|检查))",
    re.IGNORECASE,
)
_SUBAGENT_DONE_RE = re.compile(r"\b(?:mission done|all tests pass|verified done|completed mission)\b", re.IGNORECASE)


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


def stop_and_release_task_quietly(store: TaskStore, task_id: str, client_factory: Callable) -> bool:
    """Explicitly stop an active worker turn before releasing its lease."""
    tid = str(task_id or "").strip()
    rec = store.get_task(tid) if tid else None
    if not rec or str(rec.get("status") or "").upper() == "RELEASED":
        return False
    try:
        cmd_stop(store, tid, client_factory=client_factory)
    except (TaskError, AttributeError):
        pass
    try:
        cmd_rm(store, tid, client_factory=client_factory)
        return True
    except TaskError:
        return False


def stop_superseded_worktree_workers(store: TaskStore, mission: dict, client_factory: Callable) -> list:
    """Stop and release all prior active worker attempts for a worktree mission before re-dispatch."""
    return [tid for tid in _collect_mission_attempt_ids(mission) if stop_and_release_task_quietly(store, tid, client_factory)]


def _norm_wt_path(raw: object) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    try:
        return str(pathlib.Path(txt).expanduser().resolve())
    except OSError:
        return txt.rstrip("/")


def _task_is_released(store: TaskStore, task_id: str) -> bool:
    rec = store.get_task(task_id) if task_id else None
    return rec is not None and str(rec.get("status") or "").upper() == "RELEASED"


def _other_mission_holds_worktree(store: TaskStore, other: object, skip_mid: str, targets: set) -> str:
    if not isinstance(other, dict) or str(other.get("status") or "").upper() != "IN_PROGRESS":
        return ""
    oid = str(other.get("id") or "").strip()
    if not oid or oid == skip_mid or _norm_wt_path(other.get("worktree_path")) not in targets:
        return ""
    return "" if _task_is_released(store, str(other.get("last_task_id") or "").strip()) else oid


def find_active_worktree_conflict(store: TaskStore, doc: dict, mission: dict, wt_path: str) -> str:
    """Return blocking mission_id if another IN_PROGRESS mission holds an active worker on the same worktree."""
    mid = str(mission.get("id") or "").strip()
    targets = {p for p in (_norm_wt_path(wt_path), _norm_wt_path(mission.get("worktree_path"))) if p}
    if not targets:
        return ""
    for other in doc.get("missions") or []:
        blocker = _other_mission_holds_worktree(store, other, mid, targets)
        if blocker:
            return blocker
    return ""


def build_worktree_busy_skip(store: TaskStore, doc: dict, mission: dict, wt_info: Optional[dict]) -> Optional[dict]:
    """Return a skip payload when another active worker already holds the target worktree."""
    wt_path = str((wt_info or {}).get("worktree_path") or "")
    blocker = find_active_worktree_conflict(store, doc, mission, wt_path)
    if not blocker:
        return None
    return {
        "mission_id": str(mission.get("id") or ""),
        "reason": "worktree_busy",
        "blocking_mission_id": blocker,
        "repo": str(mission.get("repo") or ""),
        "branch": str((wt_info or {}).get("branch") or ""),
    }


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


def looks_like_subagent_park(text: object, turn_seq: int = 1) -> bool:
    raw = str(text or "").strip()
    if not raw or len(raw) > 800 or int(turn_seq or 0) > 2:
        return False
    if _SUBAGENT_DONE_RE.search(raw):
        return False
    return bool(_SUBAGENT_PARK_RE.search(raw))


def _worker_dom_liveness_reason(snap: dict) -> str:
    if snap.get("is_generating"):
        return "dom_is_generating"
    if snap.get("has_pending_card"):
        return "dom_has_pending_card"
    if int(snap.get("active_streams") or 0) > 0:
        return "dom_active_streams"
    if str(snap.get("dom_state") or "").strip().upper() in ("THINKING", "TOOL_RUNNING"):
        return "dom_active_state"
    return ""


def _worker_devd_liveness_reason(snap: dict, rec: dict, ref_now: float, recent_devd_sids: Optional[dict]) -> str:
    from history.client import extract_chat_id_from_url

    sid = str(rec.get("sid") or snap.get("sid") or extract_chat_id_from_url(str(snap.get("chat_url") or rec.get("chat_url") or ""))).strip().lower()
    if not sid:
        return ""
    devd_sids = load_recent_devd_sid_ts(now_ts=ref_now, window_sec=WORKER_ACTIVE_WORKTREE_GRACE_SEC) if recent_devd_sids is None else recent_devd_sids
    last_devd = devd_sids.get(sid) if isinstance(devd_sids, dict) else None
    if last_devd is not None and (ref_now - float(last_devd)) < WORKER_ACTIVE_WORKTREE_GRACE_SEC:
        return "recent_devd_activity"
    return ""


def _worker_liveness_reason(snap: dict, rec: dict, ref_now: float, recent_devd_sids: Optional[dict]) -> str:
    return _worker_dom_liveness_reason(snap) or _worker_devd_liveness_reason(snap, rec, ref_now, recent_devd_sids)


def worker_turn_completed_grace_reason(
    mission: dict,
    snap: dict,
    task_rec: Optional[dict] = None,
    now_ts: Optional[float] = None,
    recent_devd_sids: Optional[dict] = None,
) -> str:
    """Return a non-empty grace reason when a worker TURN_COMPLETED is still live or in grace."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    rec = task_rec if isinstance(task_rec, dict) else {}
    live_reason = _worker_liveness_reason(snap, rec, ref_now, recent_devd_sids)
    if live_reason:
        return live_reason
    completed_ts = (
        parse_iso_ts(snap.get("turn_completed_at"))
        or parse_iso_ts(rec.get("turn_completed_at"))
        or parse_iso_ts(rec.get("last_activity_at"))
    )
    age = 0.0 if completed_ts is None else max(0.0, ref_now - completed_ts)
    turn_seq = int(snap.get("turn_seq") or rec.get("turn_seq") or 0)
    if looks_like_subagent_park(snap.get("latest_response"), turn_seq) and age < WORKER_SUBAGENT_PARK_GRACE_SEC:
        return "subagent_park_grace"
    wt_path = str(mission.get("worktree_path") or "").strip()
    if wt_path and pathlib.Path(wt_path).is_dir() and age < WORKER_ACTIVE_WORKTREE_GRACE_SEC:
        return "active_worktree_grace"
    return ""


def collect_in_progress_worker_ids(root: pathlib.Path) -> set:
    """Return last_task_id values for all currently IN_PROGRESS missions."""
    doc = read_missions(pathlib.Path(root) / DEFAULT_MISSIONS_FILE) or {}
    out = set()
    for item in doc.get("missions") or []:
        if isinstance(item, dict) and str(item.get("status") or "").upper() == "IN_PROGRESS":
            tid = str(item.get("last_task_id") or "").strip()
            if tid:
                out.add(tid)
    return out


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


def safe_reclaim_completed_task(
    store: TaskStore,
    tid: str,
    client_factory: Callable,
    now_ts: Optional[float] = None,
    recent_devd_sid_ts: Optional[dict] = None,
) -> bool:
    rec = store.get_task(tid)
    if is_lease_protected(rec):
        return False
    try:
        fresh = cmd_read(store, tid, full=False, client_factory=client_factory)
    except TaskError:
        return False
    ref_now = time.time() if now_ts is None else float(now_ts)
    devd_ts = load_recent_devd_sid_ts(now_ts=ref_now) if recent_devd_sid_ts is None else recent_devd_sid_ts
    role = str(rec.get("role") or "") if isinstance(rec, dict) else ""
    if not can_reclaim_lease(role, fresh, rec or {}, now_ts=ref_now, recent_devd_sid_ts=devd_ts)[0]:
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
    seen = set(already_reclaimed) | collect_in_progress_worker_ids(store.root)
    reclaimed = []
    for task in tasks:
        if not _is_saturated_completed_candidate(task, snap_by_name, seen):
            continue
        tid = str(task.get("task_id") or "")
        if safe_reclaim_completed_task(store, tid, client_factory):
            reclaimed.append(tid)
            seen.add(tid)
    return reclaimed
