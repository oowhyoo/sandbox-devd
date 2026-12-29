"""Authority-boundary blocker classification and deterministic state-fingerprint dedup (NORN-13).

Pure module: zero I/O, zero network, zero subprocesses, and zero global mutable state.
"""

import hashlib
import json
from typing import Mapping, Optional, Sequence

HUMAN_AUTHORITY_BLOCKERS = frozenset({
    "AUTH_REQUIRED",
    "NEEDS_MERGE",
    "PARKED_NEEDS_DECISION",
    "CI_FAILURE_ESCALATED",
})

_AUTO_HANDLED_TECHNICAL_REASONS = frozenset({
    "repo_dirty",
    "repo_dirty_working_tree",
    "primary_checkout_dirty",
    "worktree_uncommitted_changes",
    "cherry_pick_conflict",
    "fast_forward_failed",
    "harness_gate_failed",
    "primary_commit_harness_gate_failed",
})

_ACTION_HINTS = {
    "AUTH_REQUIRED": "Sign in to the sandbox via VNC; never automate login.",
    "NEEDS_MERGE": "Review and resolve the human-gated merge blocker in the target repo.",
    "PARKED_NEEDS_DECISION": "Review and decide on the parked mission blocker or merge redline.",
    "CI_FAILURE_ESCALATED": "Investigate repeated post-push GitHub Actions CI failures in target repo.",
}

_VOLATILE_FP_KEYS = frozenset({
    "ts",
    "updated_at",
    "idle_sec",
    "stale_sec",
    "window_sec",
    "now_ts",
    "last_wake_ts",
    "last_wake_at",
    "fetched_at",
    "sample_age_s",
    "quiet_sec",
})

MAX_TRACKED_FINGERPRINTS = 64

_NEEDS_MERGE_SUBSTRINGS = (
    "guarded_harness_files_",
    "secret_or_env_file_detected",
    "plaintext_secret_detected",
)


def _is_needs_merge_human_reason(raw: str, st: str) -> bool:
    if raw in _AUTO_HANDLED_TECHNICAL_REASONS:
        return False
    if st == "NEEDS_MERGE" or raw == "repo_unborn_head":
        return True
    if "repair_budget_exhausted" in raw or "needs_merge" in raw:
        return True
    return any(tok in raw for tok in _NEEDS_MERGE_SUBSTRINGS)


def classify_human_authority_blocker(reason_or_kind: object, status: object = "") -> str:
    """Return canonical human-authority blocker type, or '' if Norn handles it autonomously."""
    st = str(status or "").strip().upper()
    raw = str(reason_or_kind or "").strip().lower()
    if st == "AUTH_REQUIRED" or "auth_required" in raw or raw == "stale_auth_tab_closed":
        return "AUTH_REQUIRED"
    if st == "CI_FAILURE_ESCALATED" or raw == "ci_failure_escalated":
        return "CI_FAILURE_ESCALATED"
    if st == "READY_TO_MERGE":
        return ""
    if st == "PARKED_NEEDS_DECISION" or raw.startswith(("merge_redline:", "merge_queue_exhausted:")):
        return "PARKED_NEEDS_DECISION"
    return "NEEDS_MERGE" if _is_needs_merge_human_reason(raw, st) else ""


def is_human_authority_blocker(reason_or_kind: object, status: object = "") -> bool:
    """True when the blocker is outside agent authority and requires human action."""
    return bool(classify_human_authority_blocker(reason_or_kind, status=status))


def park_human_authority_repo_blocker(
    item: dict,
    blocked: dict,
    now_iso: str,
    transitions: Optional[list] = None,
    dry_run: bool = False,
) -> bool:
    """Transition a PENDING mission blocked by a human-authority repo blocker to PARKED_NEEDS_DECISION."""
    if not isinstance(item, dict) or not isinstance(blocked, dict):
        return False
    if str(item.get("status") or "PENDING").strip().upper() != "PENDING":
        return False
    reason = str(blocked.get("reason") or "").strip()
    if not is_human_authority_blocker(reason):
        return False
    if not dry_run:
        item["status"] = "PARKED_NEEDS_DECISION"
        item["blocker_reason"] = reason
        item["parked_at"] = now_iso
        if transitions is not None:
            transitions.append({"mission_id": str(item.get("id") or "").strip(), "from": "PENDING", "to": "PARKED_NEEDS_DECISION", "reason": reason})
    return True


def resolve_repo_blocked_node(
    item: dict,
    blocked: dict,
    now_iso: str,
    transitions: Optional[list] = None,
    dry_run: bool = False,
) -> Optional[dict]:
    """Park a human-authority repo-blocked PENDING mission and return the DAG node dict, if any."""
    if not park_human_authority_repo_blocker(item, blocked, now_iso, transitions, dry_run):
        return None
    return {**item, "status": "BLOCKED", "last_halt_reason": blocked.get("reason", "")} if dry_run else item


def all_repo_blocks_human_authority(supervised: Optional[Mapping]) -> bool:
    """True when supervised repo_blocked entries are non-empty and all human-authority."""
    if not isinstance(supervised, Mapping):
        return False
    items = supervised.get("repo_blocked") or supervised.get("skipped_blocked") or ()
    dicts = [item for item in items if isinstance(item, Mapping)]
    if not dicts:
        return False
    return all(is_human_authority_blocker(item.get("reason")) for item in dicts)


def _canonicalize_value(val: object) -> object:
    if isinstance(val, Mapping):
        return {
            str(k): _canonicalize_value(v)
            for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
            if str(k) not in _VOLATILE_FP_KEYS and v not in (None, "", [], {})
        }
    if isinstance(val, (set, frozenset)):
        return sorted(_canonicalize_value(x) for x in val)
    if isinstance(val, (list, tuple)):
        return [_canonicalize_value(x) for x in val]
    return val


def compute_blocker_fingerprint(blocker_type: str, payload: object) -> str:
    """Deterministic 16-hex SHA-256 fingerprint for a (blocker_type, state) pair."""
    btype = str(blocker_type or "").strip().lower()
    canonical = json.dumps(_canonicalize_value(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(f"{btype}|{canonical}".encode("utf-8")).hexdigest()[:16]


def compute_deadlock_fingerprint(deadlocked: Sequence[str], by_id: Mapping, cycles: Sequence[tuple], missing_deps: Mapping) -> str:
    """Deterministic fingerprint for a DEADLOCK_EXCEPTION wake from DAG node state."""
    nodes = [
        {"id": mid, "status": by_id[mid].status, "attempts": by_id[mid].attempts, "halt_reason": by_id[mid].halt_reason}
        for mid in deadlocked if mid in by_id
    ]
    payload = {
        "nodes": nodes,
        "cycles": [list(c) for c in cycles],
        "missing_deps": {k: list(v) for k, v in missing_deps.items()},
    }
    return compute_blocker_fingerprint("deadlock_exception", payload)


def compute_exception_fingerprint(triggers: Sequence[str], context: Optional[Mapping] = None) -> tuple:
    """Return (blocker_type, state_fingerprint) for exception wake deduplication."""
    norm_trigs = sorted({str(t).strip().lower() for t in (triggers or ()) if str(t).strip()})
    joined = ",".join(norm_trigs)
    blocker_type = f"exception_wake:{joined}" if joined else "exception_wake"
    payload = {"triggers": norm_trigs}
    if isinstance(context, Mapping) and context:
        payload["context"] = _canonicalize_value(context)
    return blocker_type, compute_blocker_fingerprint(blocker_type, payload)


def evaluate_fingerprint_dedup(
    state: Mapping,
    blocker_type: str,
    fingerprint: str,
    opts: Optional[Mapping] = None,
) -> tuple:
    """Decide whether an exception wake should fire based on persisted state fingerprint.

    Returns (should_fire, skip_reason, wait_sec).
    """
    cfg = opts if isinstance(opts, Mapping) else {}
    if bool(cfg.get("force")):
        return True, "", 0
    fp_map = state.get("blocker_fingerprints") if isinstance(state, Mapping) else None
    prev = fp_map.get(blocker_type) if isinstance(fp_map, Mapping) else None
    if not isinstance(prev, Mapping):
        return True, "", 0
    if str(prev.get("fingerprint") or "") != str(fingerprint or ""):
        return True, "", 0
    cooldown_sec = max(0, int(cfg.get("cooldown_sec") or 0))
    now_ts = float(cfg.get("now_ts") or 0.0)
    last_ts = float(prev.get("last_wake_ts") or 0.0)
    wait = max(0, int(cooldown_sec - (now_ts - last_ts))) if cooldown_sec > 0 else 0
    if wait > 0:
        return False, str(cfg.get("cooldown_reason") or "cooldown_active"), wait
    return False, "state_fingerprint_unchanged", 0


def record_blocker_fingerprint(
    state: dict,
    blocker_type: str,
    fingerprint: str,
    meta: Optional[Mapping] = None,
) -> dict:
    """Persist (blocker_type -> fingerprint) record inside dispatcher_state dict."""
    fp_map = state.get("blocker_fingerprints")
    if not isinstance(fp_map, dict):
        fp_map = {}
    info = dict(meta) if isinstance(meta, Mapping) else {}
    fp_map[str(blocker_type)] = {
        "fingerprint": str(fingerprint),
        "last_wake_ts": int(info.get("last_wake_ts") or 0),
        "last_wake_at": str(info.get("last_wake_at") or ""),
        "last_task_id": str(info.get("last_task_id") or ""),
        "mission_ids": list(info.get("mission_ids") or []),
    }
    if len(fp_map) > MAX_TRACKED_FINGERPRINTS:
        ordered = sorted(fp_map.items(), key=lambda kv: int((kv[1] or {}).get("last_wake_ts") or 0))
        fp_map = dict(ordered[-MAX_TRACKED_FINGERPRINTS:])
    state["blocker_fingerprints"] = fp_map
    return fp_map


def _merge_human_action(bucket: dict, blocker_type: str, target: str, detail: Mapping) -> None:
    tgt = str(target or "").strip() or "host"
    key = (blocker_type, tgt)
    rec = bucket.setdefault(key, {"mission_ids": set(), "details": {}})
    for mid in detail.get("mission_ids") or ():
        s_mid = str(mid or "").strip()
        if s_mid:
            rec["mission_ids"].add(s_mid)
    single_mid = str(detail.get("mission_id") or "").strip()
    if single_mid:
        rec["mission_ids"].add(single_mid)
    for field in ("account", "vnc_port", "vnc_url", "repo", "branch", "staged_count", "unstaged_count", "reason", "status"):
        val = detail.get(field)
        if val not in (None, "", 0):
            rec["details"][field] = val


def _collect_from_sandboxes(bucket: dict, items: Sequence) -> None:
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        if item.get("running") is False and int(item.get("active_leases") or 0) == 0:
            continue
        btype = classify_human_authority_blocker(item.get("recent_halt_reason") or item.get("reason"), item.get("auth_state"))
        if not btype:
            continue
        acct = str(item.get("name") or item.get("account") or "").strip()
        _merge_human_action(bucket, btype, acct, {"account": acct, "vnc_port": item.get("vnc_port"), "vnc_url": item.get("vnc_url"), "reason": item.get("reason") or item.get("recent_halt_reason") or btype})


def _collect_from_anomalies(bucket: dict, items: Sequence) -> None:
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "")
        if kind == "ci_failure" and bool(item.get("escalated")):
            btype = "CI_FAILURE_ESCALATED"
        else:
            btype = classify_human_authority_blocker(kind or item.get("reason") or item.get("halt_reason"))
        if not btype:
            continue
        target = str(item.get("repo") or item.get("account") or item.get("mission_id") or "host")
        _merge_human_action(bucket, btype, target, item)


def _collect_from_repo_blocked(bucket: dict, items: Sequence) -> None:
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        btype = classify_human_authority_blocker(item.get("reason"))
        if not btype:
            continue
        target = str(item.get("repo") or item.get("mission_id") or "host")
        _merge_human_action(bucket, btype, target, item)


def _is_autonomous_merge_queue_active(item: Mapping, reason: str) -> bool:
    mq = item.get("merge_queue")
    if not isinstance(mq, Mapping):
        return False
    low = str(reason or "").strip().lower()
    if any(tok in low for tok in _NEEDS_MERGE_SUBSTRINGS) or "primary_harness_tampered" in low or "secret" in low:
        return False
    attempts = int(mq.get("attempts") or 0)
    max_attempts = int(mq.get("max_attempts") or 2)
    return attempts < max_attempts


def _needs_merge_context(item: Mapping, status: str) -> tuple:
    if status != "NEEDS_MERGE":
        return False, ""
    integ = item.get("integration")
    if not isinstance(integ, Mapping):
        return _is_autonomous_merge_queue_active(item, ""), ""
    pc = integ.get("primary_commit")
    if isinstance(pc, Mapping) and str(pc.get("status") or "").upper() == "DISPATCHED_SPLIT":
        return True, ""
    if bool(integ.get("repair_budget_exhausted")):
        return False, "repair_budget_exhausted"
    reason = str(integ.get("primary_commit_halt_reason") or integ.get("reason") or "").strip()
    if _is_autonomous_merge_queue_active(item, reason):
        return True, ""
    return False, reason


_ACTIVE_MISSION_BLOCKER_STATES = frozenset({"HALTED", "BLOCKED", "NEEDS_MERGE", "PARKED_NEEDS_DECISION"})
ROUTINE_AUTO_MIN_PRIORITY = 15
ROUTINE_AUTO_ORIGINS = frozenset({
    "patrol",
    "portfolio_patrol",
    "quota_harvester",
    "auto",
    "l3",
    "meta_audit",
    "ci_watch",
    "policy_recovery",
    "self_infra_patrol",
})
ROUTINE_AUTO_ID_PREFIXES = ("PATROL-", "META-PATROL-", "AUTO-", "HARVEST-", "POL-", "CI-FIX-")
ROUTINE_AUTO_TAGS = frozenset({
    "auto_generated",
    "portfolio_patrol",
    "quota_harvester",
    "policy_consolidation",
    "routine_auto",
})


def _mission_field(mission: object, key: str, default: object = None) -> object:
    if isinstance(mission, Mapping):
        return mission.get(key, default)
    return getattr(mission, key, default)


def is_routine_auto_mission(mission: object) -> bool:
    """True for routine low-priority (P>=15) auto/patrol-originated tasks (excludes P0 & user tasks)."""
    if mission is None:
        return False
    if str(_mission_field(mission, "severity", "") or "").strip().upper() == "P0":
        return False
    try:
        priority = int(_mission_field(mission, "priority", 50))
    except (TypeError, ValueError):
        priority = 50
    if priority < ROUTINE_AUTO_MIN_PRIORITY:
        return False
    origin = str(_mission_field(mission, "origin", "") or "").strip().lower()
    if origin == "user":
        return False
    if bool(_mission_field(mission, "auto_generated", False)) or origin in ROUTINE_AUTO_ORIGINS:
        return True
    mid = str(_mission_field(mission, "id", "") or "").strip().upper()
    if mid.startswith(ROUTINE_AUTO_ID_PREFIXES):
        return True
    tags = {str(t).strip().lower() for t in (_mission_field(mission, "tags", ()) or ()) if str(t).strip()}
    return bool(tags & ROUTINE_AUTO_TAGS)


def _mission_blocker_detail(item: Mapping, btype: str, status: str, reason: str) -> tuple:
    mid = str(item.get("id") or "").strip()
    repo = str(item.get("repo") or "").strip()
    target = mid or repo or "host"
    branch = item.get("worktree_branch") or item.get("branch")
    return target, {"mission_id": mid, "repo": repo, "branch": branch, "status": status, "reason": reason or status}


def _mission_human_action(item: Mapping) -> Optional[tuple]:
    if is_routine_auto_mission(item):
        return None
    status = str(item.get("status") or "").strip().upper()
    if status and status not in _ACTIVE_MISSION_BLOCKER_STATES:
        return None
    in_split, merge_reason = _needs_merge_context(item, status)
    if in_split:
        return None
    if status == "NEEDS_MERGE" and merge_reason:
        reason = merge_reason
    else:
        reason = str(item.get("blocker_reason") or item.get("last_halt_reason") or item.get("halt_reason") or merge_reason).strip()
    btype = classify_human_authority_blocker(reason, status=status)
    if not btype:
        return None
    target, detail = _mission_blocker_detail(item, btype, status, reason)
    return btype, target, detail


def _collect_from_missions(bucket: dict, items: Sequence) -> None:
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        hit = _mission_human_action(item)
        if hit is not None:
            _merge_human_action(bucket, hit[0], hit[1], hit[2])


def _collect_from_existing(bucket: dict, items: Sequence) -> None:
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        btype = classify_human_authority_blocker(item.get("blocker_type"))
        if not btype:
            continue
        details = dict(item.get("details") or {}) if isinstance(item.get("details"), Mapping) else {}
        if isinstance(item.get("mission_ids"), list):
            details["mission_ids"] = item["mission_ids"]
        _merge_human_action(bucket, btype, str(item.get("target") or ""), details)


def collect_needs_human_action(sources: Mapping) -> list:
    """Build a deduplicated, deterministically sorted needs_human_action list."""
    bucket: dict = {}
    if isinstance(sources, Mapping):
        _collect_from_existing(bucket, sources.get("existing") or ())
        _collect_from_sandboxes(bucket, sources.get("sandboxes") or ())
        _collect_from_sandboxes(bucket, sources.get("sandbox_alerts") or ())
        _collect_from_anomalies(bucket, sources.get("health_anomalies") or ())
        _collect_from_repo_blocked(bucket, sources.get("repo_blocked") or ())
        _collect_from_missions(bucket, sources.get("missions") or ())
    out = []
    for (btype, target), rec in sorted(bucket.items()):
        mids = sorted(rec["mission_ids"])
        details = dict(rec["details"])
        if mids:
            details["mission_ids"] = mids
        fp = compute_blocker_fingerprint(btype, {"target": target, "details": details})
        entry = {
            "blocker_type": btype,
            "target": target,
            "fingerprint": fp,
            "action_hint": _ACTION_HINTS.get(btype, "Human intervention required."),
            "details": details,
        }
        for k in ("account", "vnc_port", "vnc_url"):
            if k in details:
                entry[k] = details[k]
        out.append(entry)
    return out
