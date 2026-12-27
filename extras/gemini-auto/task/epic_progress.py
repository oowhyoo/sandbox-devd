"""Bounded append-only Epic progress ledger and worker prompt handoff tail.

Maintains an out-of-tree progress.jsonl (file-locked, capped, atomic) alongside
progress.md so stateless child workers orient in 1 turn without context bloat.
"""

import json
import pathlib
from typing import Optional, Sequence

from task.store import _FileLock, utc_now_iso, write_text_atomic

DEFAULT_PROGRESS_LOG = "progress.jsonl"
DEFAULT_PROGRESS_LOCK = ".progress.lock"
MAX_PROGRESS_ENTRIES = 50
DEFAULT_PROGRESS_TAIL_ENTRIES = 5
DEFAULT_PROGRESS_TAIL_CHARS = 900
_MAX_FILES_PER_ENTRY = 8
_MAX_FIELD_CHARS = 220
_MAX_EPIC_CONFLICT_RETRIES = 2
_CONFLICT_MERGE_REASONS = frozenset({"cherry_pick_conflict", "fast_forward_failed"})


def requeue_epic_conflict(target: dict, int_res: dict, notes: str, now: str) -> bool:
    int_branch = str(target.get("integration_branch") or "").strip()
    if not int_branch or int_res.get("reason") not in _CONFLICT_MERGE_REASONS:
        return False
    retries = int(target.get("merge_conflict_retries") or 0)
    if retries >= _MAX_EPIC_CONFLICT_RETRIES:
        return False
    conflicts = list(int_res.get("conflicts") or [])
    target["status"] = "PENDING"
    target["verified"] = False
    target["needs_verification"] = False
    target["merge_conflict_retries"] = retries + 1
    target["conflict_context"] = {
        "integration_branch": int_branch,
        "conflicts": conflicts,
        "error": str(int_res.get("error") or "")[:300],
        "retry": retries + 1,
        "recorded_at": now,
    }
    c_summary = ", ".join(conflicts[:4]) or str(int_res.get("reason") or "conflict")
    prefix = f"Requeued after merge conflict into {int_branch} ({c_summary})"
    target["notes"] = f"{prefix}; {notes}" if notes else prefix
    int_res["requeued"] = True
    int_res["retry"] = retries + 1
    return True


def progress_log_path(progress_md: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(progress_md).expanduser().with_name(DEFAULT_PROGRESS_LOG)


def _trim(raw: object, limit: int = _MAX_FIELD_CHARS) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)].rstrip() + "..."


def read_progress_entries(progress_md: pathlib.Path) -> list:
    log_path = progress_log_path(progress_md)
    if not log_path.is_file():
        return []
    entries = []
    try:
        raw_lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _merge_progress_entries(existing: list, entry: dict, max_entries: int) -> list:
    mid = str(entry.get("mission_id") or "").strip()
    status = str(entry.get("status") or "").strip().upper()
    sha = str(entry.get("integrated_sha") or "").strip()
    merged = list(existing)
    if merged and mid:
        last = merged[-1]
        same_key = (
            str(last.get("mission_id") or "").strip() == mid
            and str(last.get("status") or "").strip().upper() == status
            and str(last.get("integrated_sha") or "").strip() == sha
        )
        if same_key:
            merged[-1] = entry
        else:
            merged.append(entry)
    else:
        merged.append(entry)
    if len(merged) > max_entries:
        merged = merged[-max_entries:]
    return merged


def append_progress_entry(
    progress_md: pathlib.Path,
    entry: dict,
    max_entries: int = MAX_PROGRESS_ENTRIES,
) -> list:
    pfile = pathlib.Path(progress_md).expanduser()
    log_path = progress_log_path(pfile)
    lock_path = pfile.with_name(DEFAULT_PROGRESS_LOCK)
    with _FileLock(lock_path):
        existing = read_progress_entries(pfile)
        merged = _merge_progress_entries(existing, dict(entry), max_entries)
        payload = "\n".join(json.dumps(item, ensure_ascii=False) for item in merged)
        write_text_atomic(log_path, (payload + "\n") if payload else "")
    return merged


def _format_log_line(entry: dict) -> str:
    mid = str(entry.get("mission_id") or "?").strip()
    status = str(entry.get("status") or "DONE").strip().upper()
    meta = [status]
    sha = str(entry.get("integrated_sha") or "").strip()
    if sha:
        meta.append(f"sha={sha}")
    files = [str(f).strip() for f in (entry.get("changed_files") or []) if str(f).strip()][:4]
    if files:
        meta.append(f"files={','.join(files)}")
    head = f"- `{mid}` ({', '.join(meta)})"
    details = []
    for label, key in (("", "summary"), ("contracts", "contracts"), ("gotchas", "gotchas")):
        val = _trim(entry.get(key), 180)
        if val:
            details.append(f"{label}: {val}" if label else val)
    return f"{head}: {'; '.join(details)}" if details else head


def render_progress_log_section(entries: Sequence[dict]) -> list:
    if not entries:
        return []
    lines = ["", "## Progress Log"]
    for item in entries:
        if isinstance(item, dict):
            lines.append(_format_log_line(item))
    return lines


def _resolve_progress_path(mission: dict, root: pathlib.Path) -> Optional[pathlib.Path]:
    raw = str(mission.get("progress_file") or "").strip()
    if raw:
        return pathlib.Path(raw).expanduser()
    eid = str(mission.get("epic_id") or "").strip()
    if not eid:
        return None
    from task.epic import default_progress_path

    return default_progress_path(root, eid)


def _extract_gotchas(mission: dict, integration: Optional[dict]) -> str:
    parts = []
    raw_gotcha = _trim(mission.get("gotchas"), 160)
    if raw_gotcha:
        parts.append(raw_gotcha)
    ctx = mission.get("conflict_context")
    if isinstance(ctx, dict) and ctx.get("conflicts"):
        cfiles = ",".join(str(x) for x in list(ctx.get("conflicts") or [])[:4])
        parts.append(f"merge conflict on {cfiles}")
    elif isinstance(integration, dict) and integration.get("conflicts"):
        cfiles = ",".join(str(x) for x in list(integration.get("conflicts") or [])[:4])
        parts.append(f"merge conflict on {cfiles}")
    return _trim("; ".join(parts), _MAX_FIELD_CHARS)


def _field(mapping: dict, key: str, default: str = "") -> str:
    val = mapping.get(key)
    text = "" if val is None else str(val).strip()
    return text if text else default


def _build_child_progress_entry(mission: dict, notes: str, integration: Optional[dict]) -> dict:
    int_doc = integration if isinstance(integration, dict) else {}
    changed = [str(f).strip() for f in int_doc.get("changed_files", []) if str(f).strip()]
    raw_summary = notes.strip() if notes else (_field(mission, "notes") or _field(mission, "title"))
    int_branch = _field(int_doc, "integration_branch") or _field(mission, "integration_branch")
    return {
        "ts": utc_now_iso(),
        "epic_id": _field(mission, "epic_id"),
        "mission_id": _field(mission, "id"),
        "title": _trim(mission.get("title", ""), 120),
        "status": _field(mission, "status", "DONE").upper(),
        "integration_branch": int_branch,
        "integrated_sha": _field(int_doc, "integrated_sha"),
        "changed_files": changed[:_MAX_FILES_PER_ENTRY],
        "summary": _trim(raw_summary, _MAX_FIELD_CHARS),
        "contracts": _trim(mission.get("contracts", ""), _MAX_FIELD_CHARS),
        "gotchas": _extract_gotchas(mission, int_doc),
    }


def record_epic_child_progress(
    root: pathlib.Path,
    mission: dict,
    notes: str = "",
    integration: Optional[dict] = None,
) -> Optional[pathlib.Path]:
    """Append a compact child outcome to progress.jsonl and atomically refresh progress.md."""
    pfile = _resolve_progress_path(mission, root)
    if pfile is None:
        return None
    entry = _build_child_progress_entry(mission, notes, integration)
    entries = append_progress_entry(pfile, entry)
    from task.epic import (
        DEFAULT_EPICS_FILE,
        EPIC_STATE_RUNNING,
        compute_epic_status,
        find_epic,
        read_epics,
        write_progress_ledger,
    )
    from task.mission import DEFAULT_MISSIONS_FILE, read_done_ids, read_missions, read_missions_with_archive

    eid = str(mission.get("epic_id") or "").strip()
    epic = find_epic(read_epics(root / DEFAULT_EPICS_FILE), eid) if eid else None
    if epic is not None:
        all_missions = read_missions_with_archive(root)
        done_ids = read_done_ids(read_missions(root / DEFAULT_MISSIONS_FILE))
        children = compute_epic_status(epic, all_missions, done_ids)["children"]
        epic_copy = dict(epic)
        epic_copy["progress_file"] = str(pfile)
        epic_copy["updated_at"] = utc_now_iso()
        write_progress_ledger(epic_copy, children, entries=entries)
        return pfile
    synth = {
        "id": eid or "EPIC",
        "title": "",
        "status": EPIC_STATE_RUNNING,
        "repo": str(mission.get("repo") or ""),
        "integration_branch": str(mission.get("integration_branch") or ""),
        "spec_file": "",
        "progress_file": str(pfile),
        "updated_at": utc_now_iso(),
        "notes": "",
    }
    write_progress_ledger(synth, [mission], entries=entries)
    return pfile


def _compact_entry_bullet(entry: dict) -> str:
    mid = str(entry.get("mission_id") or "?").strip()
    st = str(entry.get("status") or "DONE").strip().upper()
    bits = [st]
    sha = str(entry.get("integrated_sha") or "").strip()
    if sha:
        bits.append(f"sha={sha}")
    files = [str(f).strip() for f in (entry.get("changed_files") or []) if str(f).strip()][:3]
    if files:
        bits.append(f"files={','.join(files)}")
    body_parts = []
    for tag, key in (("", "summary"), ("contracts", "contracts"), ("gotchas", "gotchas")):
        val = _trim(entry.get(key), 140)
        if val:
            body_parts.append(f"{tag}={val}" if tag else val)
    suffix = f": {'; '.join(body_parts)}" if body_parts else ""
    return f"{mid} ({', '.join(bits)}){suffix}"


def _fallback_md_tail(pfile: pathlib.Path) -> str:
    if not pfile.is_file():
        return ""
    try:
        text = pfile.read_text(encoding="utf-8")
    except OSError:
        return ""
    marker = "## Handoff Notes"
    idx = text.find(marker)
    if idx < 0:
        return ""
    tail = text[idx + len(marker) :].strip()
    if not tail or tail.lower() in ("_none yet._", "none"):
        return ""
    return " ".join(tail.split())


def build_epic_progress_tail(
    mission: dict,
    root: pathlib.Path,
    max_entries: int = DEFAULT_PROGRESS_TAIL_ENTRIES,
    max_chars: int = DEFAULT_PROGRESS_TAIL_CHARS,
) -> str:
    """Return a bounded, concise progress tail for a fresh Epic child worker prompt."""
    pfile = _resolve_progress_path(mission, root)
    if pfile is None:
        return ""
    entries = read_progress_entries(pfile)
    if entries:
        recent = entries[-max(1, int(max_entries)) :]
        body = " | ".join(_compact_entry_bullet(item) for item in recent)
    else:
        body = _fallback_md_tail(pfile)
    if not body:
        return ""
    prefix = "[Epic Progress Tail: "
    suffix = "]"
    budget = max(24, int(max_chars) - len(prefix) - len(suffix))
    if len(body) > budget:
        body = body[: max(1, budget - 3)].rstrip() + "..."
    return f"{prefix}{body}{suffix}"


def _format_conflict_retry_note(mission: dict) -> str:
    repair_ctx = mission.get("repair_context")
    if isinstance(repair_ctx, dict) and str(repair_ctx.get("instructions") or "").strip():
        return ""
    conflict_ctx = mission.get("conflict_context")
    if not isinstance(conflict_ctx, dict) or not conflict_ctx:
        return ""
    c_branch = str(conflict_ctx.get("integration_branch") or mission.get("integration_branch") or "epic").strip()
    c_files = ", ".join(str(f) for f in (conflict_ctx.get("conflicts") or [])[:6]) or "see git status"
    c_retry = int(conflict_ctx.get("retry") or mission.get("merge_conflict_retries") or 1)
    return f"[Merge Conflict Retry #{c_retry}: wave-merge into {c_branch} conflicted on {c_files}; rebase/reconcile onto {c_branch} and re-verify without touching main]"


def build_epic_prompt_notes(mission: dict, root: pathlib.Path) -> list:
    """Build Epic context, progress tail, and merge-conflict retry prompt notes."""
    notes = []
    epic_bits = [
        f"{label}={val}"
        for label, key in (
            ("epic", "epic_id"),
            ("branch", "integration_branch"),
            ("spec", "spec_file"),
            ("ticket", "ticket_file"),
            ("progress", "progress_file"),
        )
        if (val := str(mission.get(key) or "").strip())
    ]
    if epic_bits:
        notes.append(f"[Epic Context: {' | '.join(epic_bits)}; read progress ledger before editing and never mutate main/user branch]")
    progress_tail = build_epic_progress_tail(mission, root)
    if progress_tail:
        notes.append(progress_tail)
    conflict_note = _format_conflict_retry_note(mission)
    if conflict_note:
        notes.append(conflict_note)
    return notes
