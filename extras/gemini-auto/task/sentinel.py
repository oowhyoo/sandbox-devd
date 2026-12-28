"""L0.5 deterministic efficiency sentinel and L2.5 helium mini-observer (VNEXT-14)."""

import json
import pathlib
import re
import time
from typing import Callable, Optional

from swarm.lease_client import UnixLeaseClient
from task.anomalies import detect_repeated_submit_unconfirmed
from task.approval_health import detect_approval_queue_findings
from task.critic import critic_dedup_key
from task.mission import (
    DEFAULT_MISSIONS_ARCHIVE_FILE,
    DEFAULT_MISSIONS_FILE,
    iter_archived_missions,
    read_done_ids,
    read_missions,
    read_missions_with_archive,
)
from task.schedule import is_time_deferred
from task.service import cmd_new, cmd_read
from task.store import TaskError, TaskStore, _FileLock, find_active_task_by_role, parse_iso_ts, write_json_atomic

SENTINEL_IDLE_EXPIRING_MINS = 120.0
SENTINEL_IDLE_MAX_PCT = 30.0
SENTINEL_STARVATION_DEMAND = 2
SENTINEL_STARVATION_MAX_RUNNING = 1
SENTINEL_STARVATION_TICKS = 3
SENTINEL_REPEAT_THRESHOLD = 2

MINI_OBSERVER_TITLE = "GTask L2.5 Mini-Observer"
MINI_OBSERVER_ROLE = "mini_observer"
MINI_OBSERVER_INTERVAL_SEC = 4 * 3600
MINI_OBSERVER_VERDICTS = ("ALL_CLEAR", "ESCALATE")

_RUNNING_STATES = frozenset({"RUNNING", "ACTIVE", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL"})
_POLICY_TAINTED_RE = re.compile(r"policy[_\s-]?tainted", re.IGNORECASE)
_ZERO_COMMIT_RE = re.compile(r"(?:0[- ]?commit|zero[- ]?commit|no diff|empty diff)", re.IGNORECASE)
_ESCALATE_RE = re.compile(r"(?:^|\n)\s*(?:\*\*|`|[-*]\s*)?ESCALATE\b[:\s-]*(.*)", re.IGNORECASE)
_ALL_CLEAR_RE = re.compile(r"\bALL_CLEAR\b", re.IGNORECASE)


def _row_running_count(row: dict) -> int:
    if isinstance(row.get("running"), int) and not isinstance(row.get("running"), bool):
        return int(row["running"])
    tasks = row.get("active_tasks") or []
    active = sum(1 for t in tasks if isinstance(t, dict) and str(t.get("status") or "") in _RUNNING_STATES)
    raw_disp = row.get("dispatched_count")
    dispatched = int(raw_disp) if isinstance(raw_disp, int) and not isinstance(raw_disp, bool) and raw_disp > 0 else 0
    return active + dispatched


def _load_tail_patrol_rows(root: pathlib.Path, limit: int = 10) -> list:
    path = pathlib.Path(root) / "patrol_log.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _idle_expiring_finding(snap: object, acct_quota: dict) -> Optional[dict]:
    if not isinstance(snap, dict) or not snap.get("running") or str(snap.get("auth_state") or "").upper() != "OK":
        return None
    name = str(snap.get("name") or "").strip()
    q = acct_quota.get(name) or {}
    active = int(q.get("active_leases", snap.get("active_leases") or 0))
    mins, cur = q.get("mins_to_5h_reset"), q.get("current_pct")
    if active != 0 or mins is None or cur is None:
        return None
    if not (0.0 <= float(mins) <= SENTINEL_IDLE_EXPIRING_MINS and float(cur) < SENTINEL_IDLE_MAX_PCT):
        return None
    return {
        "kind": "idle_expiring_quota",
        "account": name,
        "mins_to_5h_reset": round(float(mins), 1),
        "current_pct": round(float(cur), 2),
        "active_leases": 0,
        "tier_weight": float(q.get("tier_weight") or 1.0),
        "remaining_pro_units": q.get("remaining_pro_units"),
    }


def detect_idle_expiring_quota(acct_quota: dict, snaps: list) -> list:
    """Detect online accounts with expiring 5h quota (<30% used, <=120m left) and 0 active leases."""
    qmap = acct_quota if isinstance(acct_quota, dict) else {}
    return [hit for snap in (snaps or []) for hit in [_idle_expiring_finding(snap, qmap)] if hit is not None]


def detect_concurrency_starvation(
    recent_rows: list,
    current_demand: int,
    current_running: int,
    min_ticks: int = SENTINEL_STARVATION_TICKS,
) -> Optional[dict]:
    """Detect runnable_demand>=2 with running<=1 sustained for >=min_ticks consecutive patrol ticks."""
    needed = max(1, int(min_ticks))
    tail = list(recent_rows or [])[-(needed - 1):] if needed > 1 else []
    samples = []
    for row in tail:
        if not isinstance(row, dict):
            continue
        raw_d = row.get("runnable_demand")
        if isinstance(raw_d, bool) or not isinstance(raw_d, int):
            continue
        samples.append((raw_d, _row_running_count(row)))
    samples.append((int(current_demand), int(current_running)))
    if len(samples) < needed:
        return None
    if all(d >= SENTINEL_STARVATION_DEMAND and r <= SENTINEL_STARVATION_MAX_RUNNING for d, r in samples[-needed:]):
        return {
            "kind": "concurrency_starvation",
            "ticks": needed,
            "runnable_demand": int(current_demand),
            "running": int(current_running),
        }
    return None


def _text_has_policy_tainted(rec: dict, keys: tuple) -> bool:
    for key in keys:
        val = rec.get(key)
        if isinstance(val, str) and _POLICY_TAINTED_RE.search(val):
            return True
        if isinstance(val, list) and any(_POLICY_TAINTED_RE.search(str(x)) for x in val):
            return True
    return False


def _collect_tainted_ids(items: object, text_keys: tuple, id_keys: tuple, fallback: str) -> list:
    out = []
    for rec in items or []:
        if not isinstance(rec, dict) or not _text_has_policy_tainted(rec, text_keys):
            continue
        label = next((str(rec.get(k)) for k in id_keys if rec.get(k)), fallback)
        out.append(label)
    return out


def detect_repeated_policy_tainted(
    missions: list,
    anomalies: Optional[list] = None,
    tasks: Optional[list] = None,
    threshold: int = SENTINEL_REPEAT_THRESHOLD,
) -> Optional[dict]:
    """Detect repeated POLICY_TAINTED incidents across active missions, anomalies, or active tasks."""
    excluded = ("DONE", "PAUSED", "CANCELLED", "AUTO_DROPPED", "PARKED_NEEDS_DECISION")
    active_missions = [
        m for m in (missions or [])
        if isinstance(m, dict) and str(m.get("status") or "").strip().upper() not in excluded
    ]
    hits = _collect_tainted_ids(active_missions, ("status", "notes", "verification_notes", "halt_reason", "last_halt_reason", "tags"), ("id",), "mission")
    hits.extend(_collect_tainted_ids(anomalies, ("kind", "reason", "detail"), ("task_id", "account"), "anomaly"))
    hits.extend(_collect_tainted_ids(tasks, ("status", "halt_reason"), ("task_id",), "task"))
    if len(hits) >= max(1, int(threshold)):
        return {"kind": "repeated_policy_tainted", "count": len(hits), "ids": hits[:10]}
    return None


def _mission_zero_commit_count(mission: dict) -> int:
    explicit = mission.get("zero_commit_reopens")
    if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit > 0:
        return explicit
    attempts = int(mission.get("attempts") or 0)
    reopens = int(mission.get("reopen_count") or 0)
    has_reopen_ctx = attempts >= 2 or reopens >= 1 or bool(mission.get("verification_notes"))
    if not has_reopen_ctx:
        return 0
    for key in ("reopen_reason", "verification_notes", "notes"):
        val = mission.get(key)
        if isinstance(val, str) and _ZERO_COMMIT_RE.search(val):
            return max(1, reopens)
    return 0


def detect_repeated_zero_commit_reopens(
    missions: list,
    threshold: int = SENTINEL_REPEAT_THRESHOLD,
) -> Optional[dict]:
    """Detect repeated 0-commit mission reopens across active missions."""
    excluded = ("DONE", "VERIFY_PENDING", "PAUSED", "CANCELLED", "AUTO_DROPPED", "PARKED_NEEDS_DECISION")
    total = 0
    ids = []
    for m in missions or []:
        if not isinstance(m, dict) or str(m.get("status") or "").strip().upper() in excluded:
            continue
        cnt = _mission_zero_commit_count(m)
        if cnt > 0:
            total += cnt
            ids.append(str(m.get("id") or "mission"))
    if total >= max(1, int(threshold)):
        return {"kind": "repeated_zero_commit_reopens", "count": total, "mission_ids": ids[:10]}
    return None


def _resolve_sentinel_inputs(root: pathlib.Path, data: dict) -> tuple:
    tasks = data.get("tasks") or []
    recent_rows = data["recent_rows"] if data.get("recent_rows") is not None else _load_tail_patrol_rows(root, limit=10)
    missions = data["missions"] if data.get("missions") is not None else read_missions_with_archive(root)
    cur_running = data["current_running"] if data.get("current_running") is not None else _row_running_count({"active_tasks": tasks})
    return tasks, recent_rows, missions, int(cur_running)


def _has_healthy_online_account(snaps: list) -> bool:
    if not snaps:
        return True
    return any(isinstance(s, dict) and s.get("running") and str(s.get("auth_state") or "").upper() == "OK" for s in snaps)


def is_mission_runnable_now(
    m: dict,
    done_ids: set,
    dirty_repos: Optional[set] = None,
    now_ts: Optional[float] = None,
) -> bool:
    """Return True iff mission is active or PENDING with satisfied deps, not time-deferred, and not dirty-blocked."""
    from task.invariants import classify_pipeline_progress

    st = str(m.get("status") or "").strip().upper()
    if st == "VERIFY_PENDING":
        reason = str(m.get("halt_reason") or m.get("last_halt_reason") or "").strip().lower()
        return not m.get("critic_exhausted") and reason != "critic_exhausted"
    mid = str(m.get("id") or "__probe__").strip() or "__probe__"
    probe = {**m, "id": mid}
    synthetic = [{"id": did, "status": "DONE"} for did in (done_ids or ()) if did and did != mid]
    synthetic.append(probe)
    progress = classify_pipeline_progress(synthetic, now_ts=now_ts, dirty_repos=dirty_repos)
    return mid in progress["active_workers"] or mid in progress["ready_pending"]


_is_mission_runnable_now = is_mission_runnable_now


def _dirty_repo_set(anomalies: list) -> set:
    return {
        str(a["repo"]).strip().rstrip("/")
        for a in (anomalies or [])
        if isinstance(a, dict) and a.get("kind") == "repo_dirty" and a.get("repo")
    }


def _repo_blocked_mission_ids(raw_blocked: object) -> set:
    ids = set()
    for item in raw_blocked or ():
        if isinstance(item, dict):
            mid = str(item.get("mission_id") or item.get("id") or "").strip()
        elif isinstance(item, str):
            mid = item.strip()
        else:
            mid = ""
        if mid:
            ids.add(mid)
    return ids


def _effective_demand_counts(
    missions: list,
    anomalies: list,
    raw_demand: int,
    now_ts: Optional[float] = None,
    repo_blocked: object = None,
) -> tuple[int, int]:
    """Return (unblocked_worker_demand, unblocked_pending_demand) via classify_pipeline_progress."""
    from task.invariants import classify_pipeline_progress

    blocked_ids = _repo_blocked_mission_ids(repo_blocked)
    dict_missions = [m for m in (missions or []) if isinstance(m, dict)]
    if not dict_missions:
        fallback = max(0, int(raw_demand) - len(blocked_ids))
        return fallback, fallback
    progress = classify_pipeline_progress(dict_missions, now_ts=now_ts, dirty_repos=_dirty_repo_set(anomalies))
    pending_ids = set(progress.get("ready_pending") or ())
    runnable_ids = set(progress.get("active_workers") or ()) | pending_ids
    capped_raw = max(0, int(raw_demand))
    return min(capped_raw, len(runnable_ids - blocked_ids)), min(capped_raw, len(pending_ids - blocked_ids))


def _effective_runnable_demand(
    missions: list,
    anomalies: list,
    raw_demand: int,
    now_ts: Optional[float] = None,
    repo_blocked: object = None,
) -> int:
    """Compute unblocked worker demand via classify_pipeline_progress (excluding VERIFY_PENDING and repo_blocked)."""
    return _effective_demand_counts(missions, anomalies, raw_demand, now_ts=now_ts, repo_blocked=repo_blocked)[0]


def _read_critic_history(root: pathlib.Path) -> dict:
    path = root / "meta_audit_state.json"
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hist = doc.get("critic_history") if isinstance(doc, dict) else None
    return hist if isinstance(hist, dict) else {}


def _is_verify_pending_stalled(m: dict, hist: dict, active_ids: set, ts_now: float) -> bool:
    if str(m.get("status") or "").strip().upper() != "VERIFY_PENDING":
        return False
    mid = str(m.get("id") or "").strip()
    attempt = int(m.get("attempts") or m.get("attempt") or 1)
    entry = hist.get(critic_dedup_key(m)) or hist.get(f"{mid}:{attempt}:verify_pending")
    if isinstance(entry, dict) and str(entry.get("task_id") or "").strip() in active_ids:
        return False
    ref_ts = float(entry.get("ts") or 0) if isinstance(entry, dict) else 0.0
    if ref_ts <= 0:
        ref_ts = parse_iso_ts(m.get("completed_at")) or 0.0
    return ref_ts > 0 and (ts_now - ref_ts) >= 900


_APP_SID_RE = re.compile(r"/app/[0-9a-fA-F]{16}(?:[/?#]|$)")
_ACTIVE_CRITIC_STATES = frozenset({"RUNNING", "SETTLING", "ACTIVE", "STARTING"})
_BLANK_CRITIC_GRACE_SEC = 600.0


def _is_active_critic_task(t: object, ts_now: float) -> bool:
    if not isinstance(t, dict) or not str(t.get("task_id") or "").strip():
        return False
    eff_st = str(t.get("lease_status") or "").strip().upper() or str(t.get("status") or "").strip().upper()
    if eff_st not in _ACTIVE_CRITIC_STATES:
        return False
    has_sid = bool(_APP_SID_RE.search(str(t.get("chat_url") or "")))
    if has_sid:
        return True
    if eff_st == "STARTING":
        return False
    created_ts = parse_iso_ts(t.get("created_at"))
    if created_ts is not None:
        return (ts_now - created_ts) < _BLANK_CRITIC_GRACE_SEC
    return eff_st == "ACTIVE" and "chat_url" not in t


def detect_stalled_verify_pending(
    root: pathlib.Path,
    missions: list,
    tasks: list,
    now_ts: Optional[float] = None,
) -> Optional[dict]:
    """Flag VERIFY_PENDING missions stalled >=15m without an active Critic session."""
    ts_now = time.time() if now_ts is None else float(now_ts)
    hist = _read_critic_history(root)
    active_ids = {
        str(t.get("task_id") or "").strip()
        for t in (tasks or ())
        if _is_active_critic_task(t, ts_now)
    }
    stalled = [
        str(m.get("id") or "").strip()
        for m in (missions or ())
        if isinstance(m, dict) and _is_verify_pending_stalled(m, hist, active_ids, ts_now)
    ]
    if not stalled:
        return None
    return {
        "kind": "verify_pending_critic_deadlock",
        "mission_ids": stalled,
        "count": len(stalled),
        "detail": f"{len(stalled)} VERIFY_PENDING mission(s) stalled >=15m without an active Critic: {stalled}",
    }


def evaluate_l05_sentinel(root: pathlib.Path, ctx: Optional[dict] = None) -> dict:
    """Run all 0-token L0.5 deterministic efficiency sentinel checks."""
    data = ctx if isinstance(ctx, dict) else {}
    tasks, recent_rows, missions, cur_running = _resolve_sentinel_inputs(root, data)
    snaps = data.get("snaps") or []
    anomalies = data.get("health_anomalies") or []
    eff_demand, pending_demand = _effective_demand_counts(
        missions,
        anomalies,
        int(data.get("runnable_demand") or 0),
        now_ts=data.get("now_ts"),
        repo_blocked=data.get("repo_blocked"),
    )
    findings = []
    starvation = None
    if pending_demand > 0:
        findings.extend(detect_idle_expiring_quota(data.get("acct_quota") or {}, snaps))
        if _has_healthy_online_account(snaps):
            starvation = detect_concurrency_starvation(recent_rows, eff_demand, cur_running)
    candidates = (
        starvation,
        detect_repeated_policy_tainted(missions, anomalies=data.get("health_anomalies") or [], tasks=tasks),
        detect_repeated_zero_commit_reopens(missions),
        detect_stalled_verify_pending(root, missions, tasks, now_ts=data.get("now_ts")),
        detect_repeated_submit_unconfirmed(root, now_ts=data.get("now_ts"), extra_events=data.get("submit_events")),
    )
    findings.extend(item for item in candidates if item is not None)
    findings.extend(detect_approval_queue_findings(anomalies))
    reasons = [str(f.get("kind") or "") for f in findings if f.get("kind")]
    return {
        "triggered": bool(findings),
        "findings": findings,
        "reasons": reasons,
        "trigger_reason": f"l05_sentinel:{reasons[0]}" if reasons else "",
        "effective_runnable_demand": int(eff_demand),
        "effective_pending_demand": int(pending_demand),
    }


def _fresh_worker_dispatches(supervised: Optional[dict]) -> list:
    if not isinstance(supervised, dict):
        return []
    out = []
    for d in supervised.get("dispatched") or ():
        if not isinstance(d, dict) or d.get("skipped") or d.get("dry_run"):
            continue
        if d.get("ok") is False or d.get("triggered") is False:
            continue
        out.append(d)
    return out


def _has_fresh_worker_dispatch(supervised: Optional[dict]) -> bool:
    return bool(_fresh_worker_dispatches(supervised))


def _prune_idle_expiring_finding(item: object, dispatched_accounts: set, demand_exhausted: bool) -> Optional[object]:
    if not isinstance(item, dict) or item.get("kind") != "idle_expiring_quota":
        return item
    acct = str(item.get("account") or "").strip()
    if (acct and acct in dispatched_accounts) or demand_exhausted:
        return None
    return item


def _prune_starvation_finding(
    item: object,
    has_worker_dispatch: bool,
    blocked_ids: set,
    demand_exhausted: bool = False,
) -> Optional[object]:
    if not isinstance(item, dict) or item.get("kind") != "concurrency_starvation":
        return item
    if has_worker_dispatch or demand_exhausted:
        return None
    if blocked_ids:
        eff_after = max(0, int(item.get("runnable_demand") or 0) - len(blocked_ids))
        if eff_after < SENTINEL_STARVATION_DEMAND:
            return None
        return {**item, "runnable_demand": eff_after}
    return item


def _freshly_dispatched_critic_ids(supervised: Optional[dict]) -> set:
    if not isinstance(supervised, dict):
        return set()
    ids = set()
    for c in supervised.get("critics_dispatched") or ():
        if not isinstance(c, dict) or c.get("skipped") or c.get("exhausted"):
            continue
        if c.get("triggered") is False or c.get("ok") is False:
            continue
        mid = str(c.get("mission_id") or "").strip()
        if mid:
            ids.add(mid)
    return ids


def _prune_deadlock_finding(item: object, fresh_ids: set) -> Optional[object]:
    if not isinstance(item, dict) or item.get("kind") != "verify_pending_critic_deadlock":
        return item
    remaining = [str(m).strip() for m in (item.get("mission_ids") or ()) if str(m).strip() not in fresh_ids]
    remaining = [m for m in remaining if m]
    if not remaining:
        return None
    return {
        **item,
        "mission_ids": remaining,
        "count": len(remaining),
        "detail": f"{len(remaining)} VERIFY_PENDING mission(s) stalled >=15m without an active Critic: {remaining}",
    }


def resolve_logged_runnable_demand(entry: dict) -> int:
    """Return effective unblocked worker demand for patrol_log.jsonl consistency."""
    if entry.get("effective_runnable_demand") is not None:
        return int(entry["effective_runnable_demand"])
    sent = entry.get("sentinel")
    if isinstance(sent, dict) and sent.get("effective_runnable_demand") is not None:
        return int(sent["effective_runnable_demand"])
    return int(entry.get("runnable_demand") or 0)


def _build_supervision_prune_ctx(sentinel_res: dict, supervised: dict) -> dict:
    dispatches = _fresh_worker_dispatches(supervised)
    dispatched_accounts = {acct for d in dispatches if (acct := str(d.get("account") or "").strip())}
    blocked_ids = _repo_blocked_mission_ids(supervised.get("repo_blocked"))
    eff_demand = sentinel_res.get("effective_runnable_demand")
    idle_demand = sentinel_res.get("effective_pending_demand")
    if idle_demand is None:
        idle_demand = eff_demand
    demand_exhausted = idle_demand is not None and max(0, int(idle_demand) - len(blocked_ids) - len(dispatches)) == 0
    return {
        "fresh_ids": _freshly_dispatched_critic_ids(supervised),
        "has_worker_dispatch": bool(dispatches),
        "dispatched_accounts": dispatched_accounts,
        "blocked_ids": blocked_ids,
        "eff_demand": eff_demand,
        "demand_exhausted": demand_exhausted,
    }


def _prune_after_supervision_item(item: object, ctx: dict) -> Optional[object]:
    fresh_ids = ctx["fresh_ids"]
    pruned = _prune_deadlock_finding(item, fresh_ids) if fresh_ids else item
    pruned = _prune_starvation_finding(pruned, ctx["has_worker_dispatch"], ctx["blocked_ids"], ctx["demand_exhausted"])
    return _prune_idle_expiring_finding(pruned, ctx["dispatched_accounts"], ctx["demand_exhausted"])


def _format_filtered_sentinel(sentinel_res: dict, findings: list, ctx: dict) -> dict:
    reasons = [str(f["kind"]) for f in findings if isinstance(f, dict) and f.get("kind")]
    out = {
        **sentinel_res,
        "triggered": bool(findings),
        "findings": findings,
        "reasons": reasons,
        "trigger_reason": f"l05_sentinel:{reasons[0]}" if reasons else "",
    }
    if ctx["blocked_ids"] and ctx["eff_demand"] is not None:
        out["effective_runnable_demand"] = max(0, int(ctx["eff_demand"]) - len(ctx["blocked_ids"]))
    return out


def filter_sentinel_after_supervision(sentinel_res: Optional[dict], supervised: Optional[dict]) -> Optional[dict]:
    """Prune resolved deadlock, starvation, and idle_expiring_quota findings after supervision."""
    if not isinstance(sentinel_res, dict) or not isinstance(supervised, dict):
        return sentinel_res
    ctx = _build_supervision_prune_ctx(sentinel_res, supervised)
    if not (ctx["fresh_ids"] or ctx["has_worker_dispatch"] or ctx["blocked_ids"] or ctx["demand_exhausted"]):
        return sentinel_res
    findings = [p for item in (sentinel_res.get("findings") or ()) if (p := _prune_after_supervision_item(item, ctx)) is not None]
    return _format_filtered_sentinel(sentinel_res, findings, ctx)


def _tally_done_records(records, done_ids: set, skip_ids: set) -> int:
    unnamed = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        mid = str(rec.get("id") or "").strip()
        if (mid and mid in skip_ids) or str(rec.get("status") or "").strip().upper() != "DONE":
            continue
        if mid:
            done_ids.add(mid)
        else:
            unnamed += 1
    return unnamed


def count_all_done_missions(root: pathlib.Path) -> int:
    """Count all DONE missions unboundedly across active missions, done_ids, and streaming archive."""
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    doc = read_missions(mpath) or {}
    active = [m for m in (doc.get("missions") or ()) if isinstance(m, dict)]
    active_ids = {str(m.get("id") or "").strip() for m in active if str(m.get("id") or "").strip()}
    done_ids = set(read_done_ids(doc))
    unnamed = _tally_done_records(active, done_ids, set())
    unnamed += _tally_done_records(iter_archived_missions(mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE)), done_ids, active_ids)
    return len(done_ids) + unnamed


def should_trigger_mini_observer(
    root: pathlib.Path,
    state: dict,
    now_ts: Optional[float] = None,
    interval_sec: int = MINI_OBSERVER_INTERVAL_SEC,
) -> tuple:
    """Gate L2.5 helium mini-observer: <=1x/4h, only if L3 hasn't run in 4h and >=1 mission completed."""
    ts_now = time.time() if now_ts is None else float(now_ts)
    total_done = count_all_done_missions(root)
    watermark = int(state.get("last_mini_observer_done_count") or 0)
    done_delta = max(0, total_done - watermark)
    info = {
        "total_done": total_done,
        "last_mini_observer_done_count": watermark,
        "done_delta": done_delta,
        "interval_sec": int(interval_sec),
    }
    if not state.get("enabled", True):
        return False, "disabled", info
    last_l3_ts = float(state.get("last_run_ts") or 0)
    if last_l3_ts > 0 and (ts_now - last_l3_ts) < interval_sec:
        return False, "l3_ran_recently", info
    last_mini_ts = float(state.get("last_mini_observer_ts") or 0)
    if last_mini_ts > 0 and (ts_now - last_mini_ts) < interval_sec:
        return False, "mini_observer_cooldown_4h", info
    if done_delta < 1:
        return False, "no_completed_missions", info
    return True, "mini_observer_4h_due", info


def build_mini_observer_prompt(root: pathlib.Path) -> str:
    """Build ultra-lightweight L2.5 helium mini-observer prompt (1-3 RPCs, <=2% 5h cost)."""
    _ = root
    return " ".join([
        "[GTask L2.5 Mini-Observer] Ultra-lightweight 4h health scan (strict budget: 1-3 RPCs, <=2% 5h quota).",
        "STEP 1: Read `/home/ffmx_debian/.local/share/gemini-auto/snapshot.json` and `/home/ffmx_debian/.local/share/gemini-auto/meta_audit_state.json` via `~/.local/bin/devctl read_file` first (do NOT run gtask export, deep git diffs, nonexistent CLI status flags, or temporary python scripts).",
        "STEP 2: Check for silent friction: idle expiring quota, concurrency starvation, repeated failures/reopens, policy denies, or control-plane drift; if POLICY_DECISION_DENY occurs, use atomic File-Spool (`~/.local/bin/devctl write_file /home/ffmx_debian/.local/share/gemini-auto/spool/inbox/<id>.json` + `~/.local/bin/devctl read_file /home/ffmx_debian/.local/share/gemini-auto/spool/outbox/<id>.json`).",
        "STEP 3: Output strictly one verdict line: `ALL_CLEAR` if healthy, or `ESCALATE: <concise 1-line reason>` if L3 deep neon trajectory audit is needed.",
    ])


def parse_mini_observer_verdict(text: str) -> tuple:
    """Parse L2.5 mini-observer verdict strictly into ALL_CLEAR, ESCALATE, or UNKNOWN."""
    raw = str(text or "").strip()
    if not raw:
        return "UNKNOWN", ""
    m_esc = _ESCALATE_RE.search(raw)
    if m_esc:
        return "ESCALATE", str(m_esc.group(1) or "").strip()
    if _ALL_CLEAR_RE.search(raw):
        return "ALL_CLEAR", ""
    return "UNKNOWN", ""


def _read_meta_state_file(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {"enabled": True}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"enabled": True}
    return doc if isinstance(doc, dict) else {"enabled": True}


def _update_meta_state_file(path: pathlib.Path, updater: Callable[[dict], None]) -> dict:
    with _FileLock(path.with_name(".meta_audit.lock")):
        doc = _read_meta_state_file(path)
        updater(doc)
        write_json_atomic(path, doc)
        return doc


def _mini_observer_running(store: TaskStore, state: dict, client_factory: Callable) -> Optional[str]:
    tracked = str(state.get("last_mini_observer_task_id") or "")
    existing = find_active_task_by_role(store, MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE, tracked_id=tracked)
    if not existing:
        return None
    try:
        snap = cmd_read(store, existing["task_id"], full=False, client_factory=client_factory)
    except TaskError:
        return None
    return existing["task_id"] if str(snap.get("status") or "") in _RUNNING_STATES else None


def trigger_mini_observer(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Trigger L2.5 helium mini-observer (<=1x/4h, only if L3 hasn't run and >=1 mission completed)."""
    cfg = opts if isinstance(opts, dict) else {}
    spath = store.root / "meta_audit_state.json"
    state = _read_meta_state_file(spath)
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    interval = int(cfg.get("interval_sec") or MINI_OBSERVER_INTERVAL_SEC)
    eligible, reason, info = should_trigger_mini_observer(store.root, state, now_ts=now_ts, interval_sec=interval)
    if not cfg.get("force") and not eligible:
        return {"ok": True, "triggered": False, "skipped": True, "reason": reason, **info}
    busy_id = _mini_observer_running(store, state, client_factory)
    if busy_id:
        return {"ok": True, "triggered": False, "skipped": True, "reason": "mini_observer_still_running", "task_id": busy_id}
    task_opts = {
        "auto": True,
        "model": "helium",
        "fallback": False,
        "reuse": False,
        "title": MINI_OBSERVER_TITLE,
        "role": MINI_OBSERVER_ROLE,
        "idle": "15m",
        "max_steers": 2,
        "prompt": build_mini_observer_prompt(store.root),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message}

    def _mark(fresh: dict) -> None:
        fresh["mini_observer_runs"] = int(fresh.get("mini_observer_runs") or 0) + 1
        fresh["last_mini_observer_ts"] = int(now_ts)
        fresh["last_mini_observer_task_id"] = str(res.get("task_id") or "")
        fresh["last_mini_observer_done_count"] = int(info["total_done"])
        fresh["last_mini_observer_verdict"] = "PENDING"

    _update_meta_state_file(spath, _mark)
    return {
        "ok": True,
        "triggered": True,
        "skipped": False,
        "reason": "manual_force" if cfg.get("force") else reason,
        "task_id": res.get("task_id", ""),
        "account": res.get("account", ""),
        "model": "helium",
        "role": MINI_OBSERVER_ROLE,
        "verdicts": list(MINI_OBSERVER_VERDICTS),
        **info,
    }


def poll_mini_observer_and_escalate(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
    escalate_fn: Optional[Callable] = None,
) -> Optional[dict]:
    """Read completed L2.5 mini-observer verdict and wake L3 neon auditor on ESCALATE."""
    cfg = opts if isinstance(opts, dict) else {}
    spath = store.root / "meta_audit_state.json"
    state = _read_meta_state_file(spath)
    tid = str(state.get("last_mini_observer_task_id") or "").strip()
    if not tid or str(state.get("last_mini_observer_verdict") or "") != "PENDING":
        return None
    try:
        snap = cmd_read(store, tid, full=True, client_factory=client_factory)
    except TaskError:
        return None
    if str(snap.get("status") or "") != "TURN_COMPLETED":
        return None
    verdict, detail = parse_mini_observer_verdict(snap.get("latest_response") or "")

    def _mark_verdict(fresh: dict) -> None:
        fresh["last_mini_observer_verdict"] = verdict
        fresh["last_mini_observer_detail"] = detail

    _update_meta_state_file(spath, _mark_verdict)
    if verdict != "ESCALATE":
        return {"ok": True, "verdict": verdict, "escalated": False, "task_id": tid}
    esc_reason = f"l25_escalate:{detail}" if detail else "l25_escalate"
    l3_opts = {"force": True, "model": "neon", "reason": esc_reason}
    if cfg.get("now_ts") is not None:
        l3_opts["now_ts"] = float(cfg["now_ts"])
    if escalate_fn is None:
        from task.meta_audit import run_trajectory_audit
        escalate_fn = run_trajectory_audit
    l3_res = escalate_fn(store, opts=l3_opts, client_factory=client_factory)
    return {"ok": True, "verdict": verdict, "escalated": True, "reason": detail, "task_id": tid, "l3": l3_res}


def run_escalation_ladder(
    store: TaskStore,
    ctx: dict,
    client_factory: Callable = UnixLeaseClient,
) -> tuple:
    """Coordinate 3-tier ladder: L2.5 ESCALATE -> L3 neon; L0.5/reactive -> L3 neon; else L2.5 helium."""
    escalate_fn = ctx.get("escalate_fn")
    reactive_fn = ctx.get("reactive_fn")
    mini_poll = poll_mini_observer_and_escalate(store, client_factory=client_factory, escalate_fn=escalate_fn)
    if isinstance(mini_poll, dict) and mini_poll.get("escalated"):
        return mini_poll.get("l3"), mini_poll
    reactive_meta = reactive_fn(
        store,
        ctx.get("supervised"),
        ctx.get("wake_anoms"),
        client_factory=client_factory,
        sentinel=ctx.get("sentinel"),
    )
    if isinstance(reactive_meta, dict) and reactive_meta.get("triggered"):
        return reactive_meta, mini_poll
    mini_obs = trigger_mini_observer(store, client_factory=client_factory)
    return reactive_meta, mini_poll or mini_obs
