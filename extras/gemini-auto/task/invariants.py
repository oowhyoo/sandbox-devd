"""Single-source-of-truth control-plane invariant predicates for Norn."""

import json
import pathlib
import time
from typing import Mapping, Optional, Sequence

from task.blocker_routing import is_human_authority_blocker
from task.schedule import is_time_deferred
from task.store import parse_iso_ts

RECLAIMABLE_COMPLETED_STATUSES = frozenset({"TURN_COMPLETED", "POLICY_TAINTED"})
CONTROL_RECLAIM_GRACE_SEC = 180
GRACE_PROTECTED_CONTROL_ROLES = frozenset({"critic", "meta_audit", "brain"})
DEFAULT_DEVD_AUDIT_PATH = pathlib.Path.home() / ".local" / "share" / "devd" / "audit.jsonl"
_FAILED_UPSTREAM_STATES = frozenset({"FAILED", "HALTED", "PARKED_NEEDS_DECISION"})


def _parse_audit_ts(raw: object) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return parse_iso_ts(raw)


def _extract_audit_sid_ts(line: str, cutoff: float) -> tuple[str, float]:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return "", 0.0
    if not isinstance(rec, dict) or str(rec.get("record_kind") or "").strip() == "client_timing":
        return "", 0.0
    sid = str(rec.get("sid") or "").strip().lower()
    ts = _parse_audit_ts(rec.get("ts") or rec.get("timestamp"))
    return (sid, ts) if (sid and ts >= cutoff) else ("", 0.0)


def load_recent_devd_sid_ts(
    audit_path: Optional[pathlib.Path] = None,
    *,
    now_ts: Optional[float] = None,
    window_sec: int = 600,
    max_lines: int = 500,
) -> dict[str, float]:
    """Return {lowercase_sid: latest_epoch_ts} from recent non-client_timing devd audit records."""
    path = pathlib.Path(audit_path) if audit_path is not None else DEFAULT_DEVD_AUDIT_PATH
    if not path.is_file() or max_lines <= 0:
        return {}
    cutoff = (time.time() if now_ts is None else float(now_ts)) - max(0, int(window_sec))
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return {}
    latest: dict[str, float] = {}
    for line in lines:
        sid, ts = _extract_audit_sid_ts(line, cutoff)
        if sid and ts > latest.get(sid, 0.0):
            latest[sid] = ts
    return latest


def _lease_dom_veto_reason(lease: Mapping) -> str:
    status = str(lease.get("status") or "").strip().upper()
    if status not in RECLAIMABLE_COMPLETED_STATUSES:
        return f"status:{status or 'UNKNOWN'}"
    if lease.get("is_generating"):
        return "is_generating"
    if lease.get("has_pending_card"):
        return "has_pending_card"
    return "active_streams" if int(lease.get("active_streams") or 0) > 0 else ""


def _in_control_grace(role: str, lease: Mapping, task: Mapping, now_ts: float, grace_sec: int) -> bool:
    if str(lease.get("status") or "").strip().upper() == "POLICY_TAINTED":
        return False
    norm_role = str(role or task.get("role") or "").strip().lower()
    base_role = "brain" if norm_role.startswith("brain:") else norm_role
    if base_role not in GRACE_PROTECTED_CONTROL_ROLES:
        return False
    anchor_ts = (
        parse_iso_ts(lease.get("turn_completed_at")) or parse_iso_ts(task.get("turn_completed_at"))
        or parse_iso_ts(lease.get("last_activity_at")) or parse_iso_ts(task.get("last_activity_at")) or 0.0
    )
    return bool(anchor_ts and (float(now_ts) - anchor_ts) < grace_sec)


def can_reclaim_lease(
    role: str,
    lease: Mapping,
    task: Mapping,
    *,
    now_ts: float,
    recent_devd_sid_ts: Optional[Mapping[str, float]] = None,
    grace_sec: int = CONTROL_RECLAIM_GRACE_SEC,
) -> tuple[bool, str]:
    """Sole authority deciding whether a completed lease may be reclaimed."""
    lmap = lease if isinstance(lease, Mapping) else {}
    tmap = task if isinstance(task, Mapping) else {}
    if tmap.get("keep_warm") or tmap.get("pinned"):
        return False, "protected"
    dom_veto = _lease_dom_veto_reason(lmap)
    if dom_veto:
        return False, dom_veto
    sid = str(tmap.get("sid") or lmap.get("sid") or "").strip().lower()
    last_devd = recent_devd_sid_ts.get(sid) if (sid and recent_devd_sid_ts) else None
    if last_devd is not None and (float(now_ts) - float(last_devd)) < grace_sec:
        return False, "recent_devd_activity"
    if _in_control_grace(role, lmap, tmap, now_ts, grace_sec):
        return False, "control_reclaim_grace"
    return True, "ok"


def _worktree_ahead_count(wt_path: pathlib.Path, mission: Mapping) -> tuple[Optional[int], str]:
    from swarm.git_ops import run_git

    for cand in (
        str(mission.get("base_branch") or "").strip(),
        str(mission.get("integration_branch") or "").strip(),
        str(mission.get("base_sha") or "").strip(),
        "main", "master", "origin/main", "origin/master",
    ):
        if not cand:
            continue
        chk = run_git(wt_path, ["rev-parse", "--verify", "--quiet", cand], check=False)
        if chk.returncode != 0 or not chk.stdout.strip():
            continue
        mb = run_git(wt_path, ["merge-base", "HEAD", cand], check=False)
        base_sha = mb.stdout.strip() if (mb.returncode == 0 and mb.stdout.strip()) else cand
        cnt = run_git(wt_path, ["rev-list", "--count", f"{base_sha}..HEAD"], check=False)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            return int(cnt.stdout.strip()), cand
    return None, ""


def probe_worktree_verify_state(mission: Mapping, *, dirty_probe=None) -> dict:
    """Inspect a mission's worktree on disk and return normalized state for can_enter_verify."""
    empty = {"has_worktree": False, "dirty": False, "ahead_count": None, "base_ref": ""}
    wt_raw = "" if bool(mission.get("read_only")) else str(mission.get("worktree_path") or "").strip()
    if not wt_raw:
        return empty
    wt_path = pathlib.Path(wt_raw).expanduser()
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return empty
    if dirty_probe is None:
        from task.integrator import worktree_is_dirty as dirty_probe
    ahead_count, base_ref = _worktree_ahead_count(wt_path, mission)
    return {
        "has_worktree": True, "worktree_path": str(wt_path),
        "dirty": bool(dirty_probe(str(wt_path))), "ahead_count": ahead_count, "base_ref": base_ref,
    }


def can_enter_verify(mission: Mapping, worktree_state: Mapping) -> tuple[bool, str]:
    """Sole authority deciding whether a mission may enter VERIFY_PENDING."""
    mmap = mission if isinstance(mission, Mapping) else {}
    wmap = worktree_state if isinstance(worktree_state, Mapping) else {}
    if bool(mmap.get("read_only")):
        return True, "read_only"
    if wmap.get("has_worktree") is False:
        return True, "no_worktree"
    dirty = bool(wmap.get("dirty"))
    ahead_raw = wmap.get("ahead_count")
    zero_commits = ahead_raw is not None and int(ahead_raw) < 1
    if dirty and zero_commits:
        return False, "worktree_dirty_and_zero_commits"
    if dirty:
        return False, "worktree_dirty"
    return (False, "zero_commits_ahead") if zero_commits else (True, "ok")


def _mget(item: object, key: str, default: object = None) -> object:
    return item.get(key, default) if isinstance(item, Mapping) else getattr(item, key, default)


def _norm_deps(item: object) -> tuple[str, ...]:
    return tuple(str(d or "").strip() for d in (_mget(item, "depends_on") or ()) if str(d or "").strip())


def _is_dirty_blocked(item: object, dirty_repos: Optional[set]) -> bool:
    if not dirty_repos:
        return False
    repo = str(_mget(item, "repo") or "").strip().rstrip("/")
    wt = str(_mget(item, "worktree") or "").strip().lower()
    return bool(repo and repo in dirty_repos and wt in ("off", "false", "0", "none"))


def _expand_sched_once(pending: list, status_by_id: dict[str, str], sched: set[str]) -> bool:
    changed = False
    for mid, m in pending:
        deps = _norm_deps(m)
        if mid in sched or not deps or any(status_by_id.get(d) in _FAILED_UPSTREAM_STATES for d in deps):
            continue
        if any(d in sched for d in deps):
            sched.add(mid)
            changed = True
    return changed


def _expand_human_blocked_once(pending: list, human_blocked: set[str]) -> bool:
    changed = False
    for mid, m in pending:
        deps = _norm_deps(m)
        if mid in human_blocked or not deps:
            continue
        if any(d in human_blocked for d in deps):
            human_blocked.add(mid)
            changed = True
    return changed


def _partition_missions(missions: Sequence[Mapping]) -> tuple:
    buckets = {"IN_PROGRESS": [], "VERIFY_PENDING": [], "READY_TO_MERGE": [], "DONE": [], "PENDING": []}
    human_blocked, status_by_id = set(), {}
    for m in missions or ():
        mid = str(_mget(m, "id") or "").strip()
        if not mid:
            continue
        st = str(_mget(m, "status") or "").strip().upper()
        status_by_id[mid] = st
        halt = str(_mget(m, "halt_reason") or _mget(m, "last_halt_reason") or "")
        if is_human_authority_blocker(halt, st):
            human_blocked.add(mid)
        if st in buckets:
            buckets[st].append((mid, m) if st == "PENDING" else mid)
    return buckets["IN_PROGRESS"], buckets["VERIFY_PENDING"], buckets["READY_TO_MERGE"], buckets["PENDING"], set(buckets["DONE"]), human_blocked, status_by_id


def _classify_pending(pending: list, sched: set[str], done_ids: set[str], human_blocked: set[str], dirty_repos: Optional[set]) -> tuple[list[str], list[str]]:
    ready, actionable = [], []
    for mid, m in pending:
        if mid in sched:
            continue
        deps = _norm_deps(m)
        if not any(d in human_blocked for d in deps):
            actionable.append(mid)
        if all(d in done_ids for d in deps) and not _is_dirty_blocked(m, dirty_repos):
            ready.append(mid)
    return ready, actionable


def classify_pipeline_progress(
    missions: Sequence[Mapping],
    *,
    now_ts: Optional[float] = None,
    dirty_repos: Optional[set] = None,
    seed_scheduled_ids: Optional[set] = None,
) -> dict:
    """Sole authority partitioning missions into active workers, verifications, ready pending, and scheduled wait."""
    workers, verifs, merges, pending, done_ids, human_blocked, status_by_id = _partition_missions(missions)
    sched = {str(s).strip() for s in (seed_scheduled_ids or ()) if str(s).strip()}
    sched.update(mid for mid, m in pending if is_time_deferred(_mget(m, "run_at"), now_ts))
    while _expand_sched_once(pending, status_by_id, sched):
        pass
    while _expand_human_blocked_once(pending, human_blocked):
        pass
    ready, actionable = _classify_pending(pending, sched, done_ids, human_blocked, dirty_repos)
    return {
        "active_workers": workers, "active_verifications": verifs, "active_merges": merges, "ready_pending": ready,
        "scheduled_wait": [mid for mid, _ in pending if mid in sched],
        "actionable_pending": actionable, "human_blocked": sorted(human_blocked),
        "active_progress_count": len(workers) + len(verifs) + len(merges), "worker_demand_count": len(workers) + len(ready),
    }
