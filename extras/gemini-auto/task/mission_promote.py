"""Explore-then-Promote intake: escalate complex missions into Epics or PARKED_NEEDS_DECISION."""

import pathlib
from typing import Callable, Optional

from swarm.lease_client import UnixLeaseClient
from task.lease_gc import release_task_lease_quietly
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso
from task.ticket_compiler import extract_needs_clarification, find_spec_clarifications

MISSION_STATUS_PROMOTED = "PROMOTED"
MISSION_STATUS_PARKED = "PARKED_NEEDS_DECISION"
_NON_PROMOTABLE_STATES = frozenset({"DONE", MISSION_STATUS_PROMOTED})


def parse_discovered_files(raw: object) -> list:
    """Normalize --files input (comma-separated string or list) into deduplicated paths."""
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw]
    else:
        parts = [seg.strip() for seg in str(raw or "").replace("\n", ",").split(",")]
    seen, out = set(), []
    for item in parts:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _derive_epic_id(mission_id: str, explicit_epic_id: str) -> str:
    if explicit_epic_id.strip():
        return explicit_epic_id.strip()
    mid = mission_id.strip()
    return mid if mid.upper().startswith("EPIC-") else f"EPIC-{mid}"


def _find_target_mission(doc: dict, mid: str) -> dict:
    for item in doc.get("missions") or []:
        if isinstance(item, dict) and str(item.get("id") or "") == mid:
            return item
    raise TaskError("ERR_UNKNOWN_MISSION", f"Unknown mission {mid!r}", 2)


def _check_clarifications(target: dict, cfg: dict) -> list:
    repo_raw = str(target.get("repo") or "").strip()
    repo_root = pathlib.Path(repo_raw) if repo_raw else None
    spec_file = str(cfg.get("spec_file") or target.get("spec_file") or "").strip()
    items = find_spec_clarifications(spec_file, repo_root=repo_root) if spec_file else []
    notes_items = extract_needs_clarification(str(cfg.get("notes") or ""))
    for entry in notes_items:
        if entry not in items:
            items.append(entry)
    return items


def _s(mapping: dict, key: str, default: str = "") -> str:
    val = mapping.get(key)
    text = "" if val is None else str(val).strip()
    return text if text else default


def _build_epic_opts(target: dict, epic_id: str, cfg: dict, files: list) -> dict:
    escalate = bool(cfg.get("escalate"))
    src_model = _s(target, "model", "helium").lower()
    epic_model = "neon" if escalate or src_model == "helium" else src_model
    base_goal = _s(target, "objective") or _s(target, "title")
    goal = f"{base_goal}\nDiscovered files: {', '.join(files)}".strip() if files else base_goal
    epic_opts = {
        "id": epic_id,
        "title": _s(target, "title", epic_id),
        "goal": goal,
        "repo": _s(target, "repo"),
        "model": epic_model,
        "priority": int(target.get("priority") or 30),
        "source_mission_id": _s(target, "id"),
        "discovered_files": list(files),
        "escalated_from": src_model if escalate else "",
        "spawn": escalate,
        "notes": _s(cfg, "notes"),
    }
    for key in ("spec_file", "tickets_dir", "integration_branch", "progress_file"):
        if _s(cfg, key):
            epic_opts[key] = _s(cfg, key)
    return epic_opts


def _apply_promoted_fields(target: dict, promo_meta: dict) -> str:
    last_task_id = _s(target, "last_task_id")
    target.update({
        "status": MISSION_STATUS_PROMOTED,
        "promoted_epic_id": promo_meta["epic_id"],
        "promoted_at": utc_now_iso(),
        "escalated": promo_meta["escalate"],
        "discovered_files": promo_meta["files"],
        "needs_verification": False,
    })
    if promo_meta["notes"]:
        target["notes"] = promo_meta["notes"]
    return last_task_id


def _persist_promoted_state(mpath: pathlib.Path, mid: str, promo_meta: dict, fallback_doc: dict) -> str:
    from task.mission import read_missions, write_missions_compacted

    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath) or fallback_doc
        target = _find_target_mission(fresh, mid)
        cur_status = _s(target, "status").upper()
        if cur_status in _NON_PROMOTABLE_STATES:
            raise TaskError("ERR_INVALID_TRANSITION", f"Mission {mid!r} cannot be promoted from {cur_status}", 2)
        last_task_id = _apply_promoted_fields(target, promo_meta)
        write_missions_compacted(mpath, fresh)
    return last_task_id


def _reserve_promotion_under_lock(mpath: pathlib.Path, mid: str, cfg: dict, promo_meta: dict) -> dict:
    from task.mission import read_missions, write_missions_compacted

    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if not fresh:
            raise TaskError("ERR_MISSIONS_NOT_CONFIGURED", "No missions.json configured", 1)
        target = _find_target_mission(fresh, mid)
        cur_status = _s(target, "status").upper()
        if cur_status in _NON_PROMOTABLE_STATES:
            raise TaskError("ERR_INVALID_TRANSITION", f"Mission {mid!r} cannot be promoted from {cur_status}", 2)
        clarifications = _check_clarifications(target, cfg)
        if clarifications:
            last_task_id = _s(target, "last_task_id")
            detail = _s(cfg, "notes") or f"Spec requires clarification ({len(clarifications)} item(s))"
            target.update({
                "status": MISSION_STATUS_PARKED,
                "park_reason": "needs_clarification",
                "clarification_items": list(clarifications),
                "parked_at": utc_now_iso(),
                "needs_verification": False,
                "notes": detail,
            })
            write_missions_compacted(mpath, fresh)
            return {"parked": True, "clarifications": clarifications, "notes": detail, "last_task_id": last_task_id}
        prev_snapshot = dict(target)
        last_task_id = _apply_promoted_fields(target, promo_meta)
        write_missions_compacted(mpath, fresh)
    return {"parked": False, "snapshot": prev_snapshot, "last_task_id": last_task_id}


def _rollback_promoted_reservation(mpath: pathlib.Path, mid: str, epic_id: str, prev_snapshot: dict) -> None:
    from task.mission import read_missions, write_missions_compacted

    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if not fresh:
            return
        missions = fresh.get("missions") or []
        for idx, item in enumerate(missions):
            if isinstance(item, dict) and str(item.get("id") or "") == mid:
                if item.get("promoted_epic_id") == epic_id:
                    missions[idx] = dict(prev_snapshot)
                    write_missions_compacted(mpath, fresh)
                return


def promote_mission(
    store: TaskStore,
    mpath: pathlib.Path,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Promote a standalone mission into an Epic (or park in PARKED_NEEDS_DECISION)."""
    from task.epic import create_epic

    cfg = opts if isinstance(opts, dict) else {}
    mid = _s(cfg, "id")
    if not mid:
        raise TaskError("ERR_INVALID_ARGS", "gtask mission promote requires <ID>", 2)
    files = parse_discovered_files(cfg.get("files"))
    escalate = bool(cfg.get("escalate"))
    epic_id = _derive_epic_id(mid, _s(cfg, "epic_id"))
    promo_meta = {"epic_id": epic_id, "escalate": escalate, "files": files, "notes": _s(cfg, "notes")}
    reserved = _reserve_promotion_under_lock(mpath, mid, cfg, promo_meta)
    last_task_id = str(reserved.get("last_task_id") or "")
    if reserved.get("parked"):
        if last_task_id:
            release_task_lease_quietly(store, last_task_id, client_factory)
        return {
            "ok": True,
            "action": "promote",
            "id": mid,
            "status": MISSION_STATUS_PARKED,
            "parked": True,
            "clarification_items": list(reserved["clarifications"]),
            "notes": reserved["notes"],
        }

    prev_snapshot = reserved["snapshot"]
    try:
        epic_res = create_epic(store, _build_epic_opts(prev_snapshot, epic_id, cfg, files), client_factory=client_factory)
    except Exception:
        _rollback_promoted_reservation(mpath, mid, epic_id, prev_snapshot)
        raise
    if escalate and last_task_id:
        release_task_lease_quietly(store, last_task_id, client_factory)
    return {
        "ok": True,
        "action": "promote",
        "id": mid,
        "status": MISSION_STATUS_PROMOTED,
        "epic_id": epic_id,
        "epic": epic_res["epic"],
        "escalated": escalate,
        "discovered_files": files,
        "initializer": epic_res.get("initializer"),
        "initializer_prompt": epic_res.get("initializer_prompt", ""),
        "progress_file": epic_res.get("progress_file", ""),
    }
