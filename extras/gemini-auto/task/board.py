"""Lightweight read-only `gtask board` CLI view built from live runtime state."""

import pathlib, re
from account_ctx import resolve_root
from swarm.lease_client import UnixLeaseClient
from task.dag_kernel import normalize_lock_scope
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, read_archived_missions_tail, read_done_ids, read_missions
from task.schedule import is_time_deferred
from task.snapshot import cmd_snapshot
from task.store import TaskStore

DEFAULT_RECENT_DONE = 5
_ACTIVE_STATUSES = frozenset({"IN_PROGRESS", "VERIFY_PENDING", "READY_TO_MERGE", "NEEDS_MERGE", "HALTED", "PARKED_NEEDS_DECISION"})
_BAR_WIDTH = 10


def _project_name(repo: object) -> str:
    raw = str(repo or "").strip().rstrip("/")
    return (pathlib.PurePosixPath(raw).name if raw else "") or "general"


def _outcome_snippet(notes: object, max_len: int = 88) -> str:
    text = re.sub(r"\s+", " ", str(notes or "")).strip()
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 3].rsplit(" ", 1)[0]
    return (cut or text[: max_len - 3]).rstrip(".,;:") + "..."


def _ascii_bar(pct: object, width: int = _BAR_WIDTH) -> str:
    if pct is None:
        return "[" + "?" * width + "]"
    filled = int(round((max(0.0, min(100.0, float(pct))) / 100.0) * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def _format_account_row(sb: dict) -> dict:
    usage, quota = (sb.get("usage") if isinstance(sb.get("usage"), dict) else {}), (sb.get("quota") if isinstance(sb.get("quota"), dict) else {})
    active, free = int(sb.get("active_leases") or 0), int(sb.get("free_slots") or 0)
    return {"name": str(sb.get("name") or ""), "running": bool(sb.get("running")), "auth_state": str(sb.get("auth_state") or "UNKNOWN"), "pct_5h": usage.get("current_pct"), "reset_5h": str(usage.get("current_reset") or ""), "pct_weekly": usage.get("weekly_pct"), "weekly_reset": str(usage.get("weekly_reset") or ""), "active_leases": active, "free_slots": free, "total_slots": active + free, "cooldowns": len(quota.get("cooldowns") or [])}


def _task_phase_label(task_rec: dict) -> str:
    if not task_rec:
        return ""
    turn = int(task_rec.get("turn_seq") or 0)
    if task_rec.get("is_generating"):
        return f"gen t={turn}"
    st = str(task_rec.get("lease_status") or task_rec.get("status") or "").lower()
    return f"{st} t={turn}" if st else ""


def _wait_reason(mission: dict, done_ids: set, active_locks: dict) -> str:
    unmet = [str(d).strip() for d in (mission.get("depends_on") or []) if str(d).strip() and str(d).strip() not in done_ids]
    if unmet:
        return f"dep:{','.join(unmet)}"
    if is_time_deferred(mission.get("run_at")):
        return f"scheduled:{mission['run_at']}"
    scope = normalize_lock_scope(mission.get("lock_scope"))
    holder = active_locks.get((_project_name(mission.get("repo")), scope)) if scope else ""
    if holder:
        return f"lock:{holder}"
    attempts = int(mission.get("attempts") or 0)
    return f"reopened(att={attempts})" if (attempts > 0 and mission.get("verification_notes")) else "ready"


def _build_active_entry(m: dict, task_by_id: dict) -> dict:
    tid = str(m.get("last_task_id") or "").strip()
    st = str(m.get("status") or "IN_PROGRESS").upper()
    mq = m.get("merge_queue") if isinstance(m.get("merge_queue"), dict) else {}
    phase = _task_phase_label(task_by_id.get(tid) or {})
    if st in ("READY_TO_MERGE", "NEEDS_MERGE") and mq.get("phase") and not phase:
        phase = str(mq["phase"]).lower()
    return {
        "id": str(m.get("id") or ""), "title": str(m.get("title") or ""),
        "status": st, "phase": phase,
        "account": str(m.get("last_account") or ""),
        "model": str(m.get("last_model") or m.get("model") or ""), "task_id": tid,
    }


def _collect_recent_done(archive_path: pathlib.Path, recent: int) -> list:
    if recent <= 0:
        return []
    rows = read_archived_missions_tail(archive_path, max_lines=max(recent * 8, 50))
    return list(reversed([r for r in rows if str(r.get("status") or "").upper() == "DONE"][-recent:]))


def _bucket(projects: dict, proj: str) -> dict:
    return projects.setdefault(proj, {"active": [], "queued": [], "recent_done": []})


def _record_active(projects: dict, active_locks: dict, m: dict, task_by_id: dict) -> None:
    proj = _project_name(m.get("repo"))
    _bucket(projects, proj)["active"].append(_build_active_entry(m, task_by_id))
    scope = normalize_lock_scope(m.get("lock_scope"))
    if scope:
        active_locks[(proj, scope)] = str(m.get("id") or "")


def _build_queued_entry(m: dict, prio: int, mid: str, done_ids: set, active_locks: dict) -> dict:
    entry = {"id": mid, "title": str(m.get("title") or ""), "priority": prio, "wait_reason": _wait_reason(m, done_ids, active_locks)}
    if m.get("run_at"):
        entry["run_at"] = str(m["run_at"])
    if m.get("recur"):
        entry["recur"] = str(m["recur"])
    return entry


def _group_projects(missions: list, recent_done: list, done_ids: set, task_by_id: dict) -> dict:
    projects: dict = {}
    active_locks: dict = {}
    pending = []
    for m in missions:
        status = str(m.get("status") or "PENDING").upper()
        if status in _ACTIVE_STATUSES:
            _record_active(projects, active_locks, m, task_by_id)
        elif status == "PENDING":
            pending.append((int(m.get("priority") or 100), str(m.get("id") or ""), m))
    for prio, mid, m in sorted(pending, key=lambda x: (x[0], x[1])):
        _bucket(projects, _project_name(m.get("repo")))["queued"].append(_build_queued_entry(m, prio, mid, done_ids, active_locks))
    for r in recent_done:
        _bucket(projects, _project_name(r.get("repo")))["recent_done"].append(
            {"id": str(r.get("id") or ""), "title": str(r.get("title") or ""), "outcome": _outcome_snippet(r.get("notes"))}
        )
    return dict(sorted(projects.items()))


def _summarize_board(projects: dict, recent_done: list, done_ids: set) -> dict:
    return {"active": sum(len(b["active"]) for b in projects.values()), "queued": sum(len(b["queued"]) for b in projects.values()), "recent_done": len(recent_done), "done_total": len(done_ids)}


def cmd_board(store: TaskStore, recent: int = DEFAULT_RECENT_DONE, client_factory=UnixLeaseClient) -> dict:
    """Build a read-only project-grouped status board from live runtime state."""
    root = resolve_root(store.root)
    snap = cmd_snapshot(store, client_factory=client_factory)
    accts = [_format_account_row(sb) for sb in snap.get("sandboxes", ())]
    doc = read_missions(root / DEFAULT_MISSIONS_FILE) or {}
    missions = [m for m in doc.get("missions", ()) if isinstance(m, dict)]
    done_ids = set(read_done_ids(doc))
    limit = max(0, int(recent))
    recent_done = _collect_recent_done(root / DEFAULT_MISSIONS_ARCHIVE_FILE, limit)
    task_by_id = {str(t.get("task_id", "")): t for t in snap.get("tasks", ()) if isinstance(t, dict)}
    projects = _group_projects(missions, recent_done, done_ids, task_by_id)
    return {
        "ok": True, "generated_at": str(snap.get("generated_at", "")), "recent_limit": limit,
        "accounts": [a for a in accts if a["running"]],
        "stopped_accounts": [a["name"] for a in accts if not a["running"]],
        "summary": _summarize_board(projects, recent_done, done_ids),
        "projects": projects,
    }


def _render_account_line(a: dict) -> str:
    p5 = f"{a['pct_5h']}%" if a["pct_5h"] is not None else "n/a"
    rst = f" ({a['reset_5h']})" if a.get("reset_5h") else ""
    wk = f" | wk {a['pct_weekly']}%" if a["pct_weekly"] is not None else ""
    cd = f" | cd={a['cooldowns']}" if a.get("cooldowns") else ""
    return f"  {a['name']:<6} {_ascii_bar(a['pct_5h'])} {p5} 5h{rst}{wk} | slots {a['active_leases']}/{a['total_slots']} ({a['free_slots']} free){cd}"


def _render_project_lines(proj: str, bucket: dict) -> list:
    lines = [f"\n[{proj}]"]
    if bucket.get("active"):
        lines.append("  Active:")
        for it in bucket["active"]:
            ph = f", {it['phase']}" if it.get("phase") else ""
            acct = f"{it['account']}/{it['model']}" if it.get("account") else it.get("model", "")
            lines.append(f"    * {it['title']} [{it['status']}{ph}] {acct} ({it['id']})")
    if bucket.get("queued"):
        lines.append("  Queued:")
        lines.extend(f"    - {it['title']} [P{it['priority']}, {it['wait_reason']}] ({it['id']})" for it in bucket["queued"])
    if bucket.get("recent_done"):
        lines.append("  Recent Completed:")
        lines.extend(f"    + {it['title']} ({it['id']})" + (f" — {it['outcome']}" if it.get("outcome") else "") for it in bucket["recent_done"])
    return lines


def format_board_text(board: dict) -> str:
    """Render a compact human-scannable board from `cmd_board()` output."""
    accts, stopped = board.get("accounts") or [], board.get("stopped_accounts") or []
    stop_txt = f", {len(stopped)} stopped" if stopped else ""
    lines = [f"[gtask board] Accounts ({len(accts)} running{stop_txt}):"]
    lines.extend(_render_account_line(a) for a in accts) if accts else lines.append("  (none running)")
    projects = board.get("projects") or {}
    if not projects:
        lines.append("\nNo missions found.")
    for proj, bucket in projects.items():
        lines.extend(_render_project_lines(proj, bucket))
    return "\n".join(lines)
