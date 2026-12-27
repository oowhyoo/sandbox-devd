"""Passive POLICY_TAINTED session recovery and 24h >=2-hit consolidation."""

import hashlib
import json
import pathlib
import time
from typing import Callable, Optional

from task.anomalies import detect_policy_tainted, is_valid_command_signature
from task.mission import DEFAULT_MISSIONS_FILE, read_done_ids, read_missions, write_missions_compacted
from task.service import cmd_rm
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

POLICY_DENY_STATE_FILE = "policy_deny_state.json"
CONSOLIDATION_WINDOW_SEC = 24 * 3600
CONSOLIDATION_HIT_THRESHOLD = 2
DEFAULT_MAX_POLICY_RETRIES = 2


def _read_deny_state(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {"signatures": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"signatures": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("signatures"), dict):
        return {"signatures": {}}
    return doc


def _prune_recent_hits(raw_hits: list, cutoff_ts: float) -> list:
    kept = []
    for item in raw_hits:
        if isinstance(item, dict):
            ts = float(item.get("ts") or 0.0)
            if ts >= cutoff_ts:
                kept.append(item)
        elif isinstance(item, (int, float)) and float(item) >= cutoff_ts:
            kept.append({"ts": float(item), "task_id": ""})
    return kept


def _consolidation_mission_id(signature: str) -> str:
    digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:6].upper()
    return f"POL-{digest}"


def build_ephemeral_avoidance_hint(
    blocked_command: str,
    signature: str = "",
    worktree_path: str = "",
) -> str:
    cmd = str(blocked_command or signature or "").strip()
    wt_note = f" Existing worktree progress in {worktree_path} is preserved—continue from current files." if worktree_path else " Existing worktree progress is preserved—continue from current files."
    if cmd:
        return (
            f"[Ephemeral Retry Hint: prior session hit POLICY_DECISION_DENY on `{cmd}`."
            f"{wt_note} Avoid re-running that exact command; use a clean Makefile target or atomic primitive instead.]"
        )
    return (
        f"[Ephemeral Retry Hint: prior session hit POLICY_DECISION_DENY.{wt_note} "
        "Avoid the blocked command pattern and use clean Makefile targets or atomic primitives.]"
    )


def _update_signature_entry(entry: dict, info: dict, ts: float, cutoff: float) -> dict:
    raw_hits = entry.get("hits") if isinstance(entry.get("hits"), list) else []
    hits = _prune_recent_hits(raw_hits, cutoff)
    task_id = str(info.get("task_id") or "").strip()
    if not (task_id and any(str(h.get("task_id") or "") == task_id for h in hits)):
        hits.append({"ts": round(ts, 3), "task_id": task_id})
    entry["hits"] = hits
    for src, dst in (("blocked_command", "last_command"), ("mission_id", "last_mission_id"), ("account", "last_account")):
        if info.get(src):
            entry[dst] = str(info[src])
    entry["updated_at"] = utc_now_iso()
    return entry


def record_policy_deny_hit(
    root: pathlib.Path,
    signature: str,
    meta: Optional[dict] = None,
    now_ts: Optional[float] = None,
) -> dict:
    sig = str(signature or "").strip()
    if not sig or not is_valid_command_signature(sig):
        return {"signature": "", "hits_24h": 0, "threshold_reached": False, "already_consolidated": False}
    ts = time.time() if now_ts is None else float(now_ts)
    info = meta if isinstance(meta, dict) else {}
    state_path = pathlib.Path(root) / POLICY_DENY_STATE_FILE
    with _FileLock(pathlib.Path(root) / ".policy_deny.lock"):
        state = _read_deny_state(state_path)
        prev = state["signatures"].get(sig)
        entry = _update_signature_entry(prev if isinstance(prev, dict) else {}, info, ts, ts - CONSOLIDATION_WINDOW_SEC)
        state["signatures"][sig] = entry
        write_json_atomic(state_path, state)
        hit_count = len(entry["hits"])
        mid = str(entry.get("consolidation_mission_id") or "")
    return {
        "signature": sig,
        "hits_24h": hit_count,
        "threshold_reached": hit_count >= CONSOLIDATION_HIT_THRESHOLD,
        "already_consolidated": bool(mid),
        "consolidation_mission_id": mid,
    }


def _mark_signature_consolidated(root: pathlib.Path, signature: str, mission_id: str) -> None:
    state_path = pathlib.Path(root) / POLICY_DENY_STATE_FILE
    with _FileLock(pathlib.Path(root) / ".policy_deny.lock"):
        state = _read_deny_state(state_path)
        entry = state["signatures"].get(signature)
        if isinstance(entry, dict):
            entry["consolidation_mission_id"] = mission_id
            entry["consolidated_at"] = utc_now_iso()
            write_json_atomic(state_path, state)


def _build_consolidation_card(mid: str, signature: str, repo: str, hits_24h: int) -> dict:
    short_sig = signature if len(signature) <= 48 else signature[:45] + "..."
    return {
        "id": mid,
        "priority": 35,
        "status": "PENDING",
        "repo": str(repo or "").strip(),
        "model": "helium",
        "lock_scope": "",
        "title": f"Consolidate blocked command ({short_sig})",
        "objective": (
            f"Command signature `{signature}` triggered {hits_24h} POLICY_DECISION_DENY blocks within 24h. "
            "Wrap it cleanly into an idiomatic Makefile target or static snapshot.json field "
            "(zero permanent AGENTS.md/SKILL.md deny-workaround bloat) and add a regression test."
        ),
        "done_criteria": "Clean Makefile target or snapshot.json field implemented; unit tests and tests.test_harness_gates PASS.",
        "depends_on": [],
        "tags": ["policy_consolidation"],
        "created_at": utc_now_iso(),
    }


def maybe_enqueue_consolidation_in_doc(
    doc: dict,
    root: pathlib.Path,
    hit: dict,
    repo: str = "",
) -> Optional[dict]:
    if not hit.get("threshold_reached") or not hit.get("signature"):
        return None
    sig = str(hit["signature"])
    mid = _consolidation_mission_id(sig)
    missions = doc.setdefault("missions", [])
    existing = {str(m.get("id") or "").strip() for m in missions if isinstance(m, dict)} | set(read_done_ids(doc))
    if mid in existing:
        if not hit.get("already_consolidated"):
            _mark_signature_consolidated(root, sig, mid)
        return None
    card = _build_consolidation_card(mid, sig, repo, int(hit.get("hits_24h") or CONSOLIDATION_HIT_THRESHOLD))
    missions.append(card)
    _mark_signature_consolidated(root, sig, mid)
    return card


def enqueue_consolidation_mission(
    root: pathlib.Path,
    hit: dict,
    repo: str = "",
) -> Optional[dict]:
    if not hit.get("threshold_reached") or not hit.get("signature"):
        return None
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        if doc is None:
            return None
        card = maybe_enqueue_consolidation_in_doc(doc, pathlib.Path(root), hit, repo=repo)
        if card is not None:
            write_missions_compacted(mpath, doc)
        return card


def _release_tainted_lease(store: TaskStore, task_id: str, client_factory: Callable) -> None:
    from task.reclamation import stop_and_release_task_quietly
    stop_and_release_task_quietly(store, task_id, client_factory)


def _apply_taint_retry_transition(mission: dict, sig: str, blocked_cmd: str, reason: str) -> tuple:
    retries = int(mission.get("policy_taint_retries") or 0) + 1
    max_retries = max(1, int(mission.get("max_policy_retries") or DEFAULT_MAX_POLICY_RETRIES))
    mission["policy_taint_retries"] = retries
    if retries <= max_retries:
        mission["status"] = "PENDING"
        mission["avoid_account"] = str(mission.get("last_account") or "").strip()
        mission["ephemeral_avoid_hint"] = build_ephemeral_avoidance_hint(
            blocked_cmd, sig, worktree_path=str(mission.get("worktree_path") or "")
        )
        return "PENDING", retries
    mission["status"] = "HALTED"
    mission["last_halt_reason"] = f"POLICY_TAINTED:{sig or reason or 'policy_decision_deny'}"
    return "HALTED", retries


def recover_policy_tainted_mission(
    store: TaskStore,
    doc: dict,
    mission: dict,
    taint: dict,
    ctx: dict,
) -> dict:
    mid = str(mission.get("id") or "")
    task_id = str(ctx.get("task_id") or mission.get("last_task_id") or "")
    sig = str(taint.get("signature") or "").strip()
    blocked_cmd = str(taint.get("blocked_command") or sig).strip()
    consolidation_id = ""
    if not ctx.get("dry_run"):
        _release_tainted_lease(store, task_id, ctx["client_factory"])
        meta = {"task_id": task_id, "mission_id": mid, "account": mission.get("last_account", ""), "blocked_command": blocked_cmd}
        hit = record_policy_deny_hit(store.root, sig, meta=meta)
        card = maybe_enqueue_consolidation_in_doc(doc, store.root, hit, repo=str(mission.get("repo") or ""))
        consolidation_id = str(card["id"]) if card is not None else ""
    next_st, retries = _apply_taint_retry_transition(mission, sig, blocked_cmd, str(taint.get("reason") or ""))
    out = {
        "mission_id": mid,
        "task_id": task_id,
        "from": "IN_PROGRESS",
        "to": next_st,
        "lease_status": "POLICY_TAINTED",
        "policy_taint_retry": retries,
        "blocked_signature": sig,
    }
    if consolidation_id:
        out["consolidation_mission_id"] = consolidation_id
    return out


def handle_patrol_policy_taint(root: pathlib.Path, snap: dict) -> Optional[dict]:
    """Detect POLICY_TAINTED on a patrol task read, record signature hit, and trigger >=2-hit consolidation."""
    if str(snap.get("status") or "").upper() != "TURN_COMPLETED":
        return None
    taint = detect_policy_tainted(snap.get("latest_response") or "")
    if not taint:
        return None
    sig = str(taint.get("signature") or "").strip()
    if sig:
        hit = record_policy_deny_hit(
            root,
            sig,
            meta={
                "task_id": str(snap.get("task_id") or ""),
                "account": str(snap.get("account") or ""),
                "blocked_command": str(taint.get("blocked_command") or sig),
            },
        )
        enqueue_consolidation_mission(root, hit)
    return taint
