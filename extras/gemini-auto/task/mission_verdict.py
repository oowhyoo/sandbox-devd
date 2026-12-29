"""L2 Critic verdict transitions (reject, park) for VERIFY_PENDING missions."""

import pathlib
from typing import Callable

from swarm.lease_client import UnixLeaseClient
from task.critic import clear_critic_exhausted_state
from task.lease_gc import release_task_lease_quietly
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso

_VERDICT_TARGETS = {
    "reject": ("PENDING", False, True),
    "park": ("PARKED_NEEDS_DECISION", False, False),
}


def _append_notes(target: dict, notes: str) -> None:
    if not notes:
        return
    prev = str(target.get("notes") or "").strip()
    target["notes"] = f"{prev}\n{notes}" if prev else notes


def _find_mission(doc: dict, mid: str) -> dict:
    for item in doc.get("missions") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == mid:
            return item
    raise TaskError("ERR_UNKNOWN_MISSION", f"Unknown mission {mid!r}", 2)


def _validate_verdict_inputs(action: str, cfg_opts: dict) -> tuple:
    act = str(action or "").strip().lower()
    if act not in _VERDICT_TARGETS:
        raise TaskError("ERR_INVALID_ARGS", f"Unsupported verdict action: {act!r}", 2)
    mid = str((cfg_opts or {}).get("id") or "").strip()
    if not mid:
        raise TaskError("ERR_INVALID_ARGS", f"gtask mission {act} requires <ID>", 2)
    notes = str((cfg_opts or {}).get("notes") or "").strip()
    return act, mid, notes


def _apply_verdict_fields(target: dict, act: str, notes: str) -> str:
    next_status, needs_ver, clear_exhausted = _VERDICT_TARGETS[act]
    target["status"] = next_status
    target["needs_verification"] = needs_ver
    target["last_verdict"] = act.upper()
    target["last_verdict_at"] = utc_now_iso()
    if clear_exhausted:
        clear_critic_exhausted_state(target)
    if act == "park" and notes:
        target["park_reason"] = notes
    _append_notes(target, notes)
    return next_status


def apply_mission_verdict(
    store: TaskStore,
    mpath: pathlib.Path,
    action: str,
    cfg_opts: dict,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Atomically apply L2 Critic reject or park verdict to a VERIFY_PENDING mission."""
    act, mid, notes = _validate_verdict_inputs(action, cfg_opts)
    with _FileLock(mpath.with_name(".missions.lock")):
        from task.mission import read_missions, write_missions_compacted

        fresh = read_missions(mpath)
        if not fresh:
            raise TaskError("ERR_MISSIONS_NOT_CONFIGURED", "No missions.json configured", 1)
        target = _find_mission(fresh, mid)
        cur_status = str(target.get("status") or "").strip().upper()
        if cur_status != "VERIFY_PENDING":
            raise TaskError("ERR_INVALID_TRANSITION", f"Mission {mid!r} cannot be {act}ed from {cur_status} (expected VERIFY_PENDING)", 2)
        last_task_id = str(target.get("last_task_id") or "").strip()
        next_status = _apply_verdict_fields(target, act, notes)
        write_missions_compacted(mpath, fresh)
    if last_task_id:
        release_task_lease_quietly(store, last_task_id, client_factory)
    return {
        "ok": True,
        "action": act,
        "id": mid,
        "status": next_status,
        "previous_status": cur_status,
        "needs_verification": False,
        "notes": str(target.get("notes") or ""),
    }
