"""Outcome-oriented user progress digests hiding internal lock/ADR plumbing (VNEXT-06)."""

import datetime
import json
import pathlib
import re
from typing import Optional

from account_ctx import resolve_root
from task.mission import (
    DEFAULT_MISSIONS_ARCHIVE_FILE,
    DEFAULT_MISSIONS_FILE,
    read_archived_missions_tail,
    read_missions,
)
from task.portfolio_patrol import evaluate_stagnation_guards, read_portfolio_state
from task.store import TaskStore, parse_iso_ts, utc_now_iso

DEFAULT_DIGEST_HOURS = 24.0
DEFAULT_DIGEST_LIMIT = 10

_PLUMBING_PATTERNS = (
    re.compile(r"\[(?:commit_deferred|dirty_checkout|isolated worktree)[^\]]*\]", re.IGNORECASE),
    re.compile(r"\b(?:ADR|PB)-\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:lock_key|lock_scope|lease_id|turn_seq|wake_events?)\s*=\s*\S+", re.IGNORECASE),
    re.compile(r"\b(?:wt:|repo:)\S+", re.IGNORECASE),
    re.compile(r"(?:\.(?:missions|patrol|dispatcher|meta_audit|quota|tasks)\.lock\b|\b(?:_FileLock|_NonBlockingFileLock|write_json_atomic|inotify)\b)"),
    re.compile(r"\bt_[0-9a-f]{6}\b", re.IGNORECASE),
    re.compile(r"\(\s*\)"),
)
_ATTENTION_STATUSES = frozenset({"HALTED", "PARKED_NEEDS_DECISION", "DEADLOCKED", "FAILED"})
_ACTIVE_STATUSES = frozenset({"IN_PROGRESS", "VERIFY_PENDING"})


def _project_label(repo: object) -> str:
    raw = str(repo or "").strip().rstrip("/")
    if not raw:
        return "general"
    return pathlib.PurePosixPath(raw).name or "general"


def sanitize_outcome_text(text: object, max_len: int = 160) -> str:
    """Strip internal lock/ADR/lease plumbing and normalize to a user-readable outcome."""
    cleaned = str(text or "")
    for pat in _PLUMBING_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"\s*[,;|]\s*([,;|])", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:;,.|")
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 3].rsplit(" ", 1)[0]
    return (cut or cleaned[: max_len - 3]).rstrip(".,;:") + "..."


def _within_window(iso_ts: object, cutoff_ts: float) -> bool:
    parsed = parse_iso_ts(str(iso_ts or ""))
    if parsed is None:
        return True
    return parsed >= cutoff_ts


def _read_patrol_status(root: pathlib.Path) -> dict:
    path = root / "patrol_status.json"
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _build_completed_item(row: dict, cutoff_ts: float, seen: set) -> Optional[dict]:
    if str(row.get("status") or "").upper() != "DONE":
        return None
    mid = str(row.get("id") or "").strip()
    ts_ref = row.get("completed_at") or row.get("archived_at") or ""
    if (mid and mid in seen) or not _within_window(ts_ref, cutoff_ts):
        return None
    if mid:
        seen.add(mid)
    return {
        "project": _project_label(row.get("repo")),
        "title": sanitize_outcome_text(row.get("title") or mid, max_len=96),
        "outcome": sanitize_outcome_text(row.get("notes") or row.get("title") or ""),
        "verified": bool(row.get("verified")),
        "completed_at": str(ts_ref),
    }


def _summarize_completed(rows: list, cutoff_ts: float, limit: int) -> list:
    items, seen = [], set()
    for row in reversed(rows):
        item = _build_completed_item(row, cutoff_ts, seen) if isinstance(row, dict) else None
        if item is not None:
            items.append(item)
            if len(items) >= limit:
                break
    return items


def _summarize_live_missions(missions: list) -> tuple:
    in_progress = []
    attention = []
    for m in missions:
        if not isinstance(m, dict):
            continue
        status = str(m.get("status") or "PENDING").upper()
        proj = _project_label(m.get("repo"))
        title = sanitize_outcome_text(m.get("title") or m.get("id") or "", max_len=96)
        if status in _ACTIVE_STATUSES:
            stage = "verifying results" if status == "VERIFY_PENDING" else "in progress"
            in_progress.append({"project": proj, "title": title, "stage": stage})
        elif status in _ATTENTION_STATUSES:
            reason = sanitize_outcome_text(m.get("verification_notes") or m.get("notes") or status.lower().replace("_", " "))
            attention.append({"project": proj, "title": title, "reason": reason})
    return in_progress, attention


def _summarize_harvest(root: pathlib.Path, cutoff_ts: float) -> dict:
    pstate = read_portfolio_state(root)
    guards = evaluate_stagnation_guards(pstate)
    recent = [
        h for h in (pstate.get("history") or [])
        if isinstance(h, dict) and float(h.get("ts") or 0) >= cutoff_ts
    ]
    harvested = sum(1 for h in recent if h.get("enqueued_id"))
    suppressed = sum(int(h.get("suppressed_count") or 0) for h in recent)
    if guards["stagnated"]:
        headline = "Paused automatic portfolio harvesting after repeated failures; needs goal review."
    elif harvested > 0:
        headline = f"Harvested {harvested} idle/expiring quota window(s) into project work ({suppressed} duplicate signal(s) skipped)."
    elif recent:
        headline = f"Monitored active repos across {len(recent)} idle check(s); no new work needed ({suppressed} duplicate signal(s) skipped)."
    else:
        headline = "No idle quota-harvest cycles needed in this window."
    return {
        "headline": headline,
        "harvested_count": harvested,
        "suppressed_signals": suppressed,
        "stagnated": guards["stagnated"],
        "repair_loop_repos": guards["repair_loop_repos"],
    }


def build_outcome_digest(
    store: TaskStore,
    hours: float = DEFAULT_DIGEST_HOURS,
    max_items: int = DEFAULT_DIGEST_LIMIT,
    now_ts: Optional[float] = None,
) -> dict:
    """Build a concise user-facing outcome digest hiding internal lock/ADR plumbing."""
    root = resolve_root(store.root)
    ts = datetime.datetime.now(datetime.timezone.utc).timestamp() if now_ts is None else float(now_ts)
    window_h = max(1.0, float(hours))
    cutoff_ts = ts - (window_h * 3600.0)
    limit = max(1, int(max_items))

    doc = read_missions(root / DEFAULT_MISSIONS_FILE) or {}
    missions = [m for m in (doc.get("missions") or []) if isinstance(m, dict)]
    archived = read_archived_missions_tail(root / DEFAULT_MISSIONS_ARCHIVE_FILE, max_lines=max(limit * 8, 80))

    completed = _summarize_completed(archived + missions, cutoff_ts, limit)
    in_progress, attention = _summarize_live_missions(missions)
    harvest = _summarize_harvest(root, cutoff_ts)
    if harvest["stagnated"]:
        attention.append({"project": "portfolio", "title": "Portfolio Patrol paused", "reason": harvest["headline"]})

    patrol_status = _read_patrol_status(root)
    accts = patrol_status.get("accounts") if isinstance(patrol_status.get("accounts"), list) else []
    online_accts = sum(1 for a in accts if isinstance(a, dict) and a.get("running") and a.get("auth_state") == "OK")

    return {
        "ok": True,
        "generated_at": utc_now_iso(),
        "window_hours": window_h,
        "completed_outcomes": completed,
        "in_progress": in_progress,
        "needs_attention": attention,
        "quota_harvest": harvest,
        "accounts_online": online_accts,
        "accounts_total": len(accts),
    }


def _format_completed_line(item: dict) -> str:
    badge = " [verified]" if item.get("verified") else ""
    out = item.get("outcome") or ""
    effect = f" — {out}" if out and out != item.get("title") else ""
    return f"  + [{item['project']}] {item['title']}{badge}{effect}"


def format_digest_text(digest: dict) -> str:
    """Render an executive, outcome-first summary with zero internal plumbing."""
    hrs = int(round(float(digest.get("window_hours") or DEFAULT_DIGEST_HOURS)))
    lines = [f"Progress Digest (last {hrs}h):"]
    completed = digest.get("completed_outcomes") or []
    if completed:
        lines.append("\nSolved & Shipped:")
        lines.extend(_format_completed_line(item) for item in completed)
    else:
        lines.append("\nSolved & Shipped:\n  (none in this window)")
    active = digest.get("in_progress") or []
    if active:
        lines.append("\nIn Progress:")
        lines.extend(f"  * [{i['project']}] {i['title']} ({i['stage']})" for i in active)
    attention = digest.get("needs_attention") or []
    if attention:
        lines.append("\nNeeds Your Input:")
        lines.extend(f"  ! [{i['project']}] {i['title']} — {i['reason']}" for i in attention)
    headline = (digest.get("quota_harvest") or {}).get("headline")
    if headline:
        lines.append(f"\nQuota Harvest: {headline}")
    return "\n".join(lines)
