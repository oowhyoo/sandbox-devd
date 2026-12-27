"""Deterministic zero-token Markdown spec & ticket compiler for Norn Epics."""

import pathlib
import re
from typing import Optional

from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

NEEDS_CLARIFICATION_RE = re.compile(r"\[NEEDS\s+CLARIFICATION\]", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\s*#\s+(?:Ticket\s+)?(\d{1,3})\s*[:\-–—]\s*(.+?)\s*$", re.IGNORECASE)
_FILENAME_NUM_RE = re.compile(r"^(\d{1,3})(?:[-_](.+))?$")
_META_LINE_RE = re.compile(r"^\s*(?:\*\*([A-Za-z][A-Za-z _-]+):\*\*|([A-Za-z][A-Za-z _-]+):)\s*(.*?)\s*$")
_AC_HEADING_RE = re.compile(r"^\s*#{2,3}\s+Acceptance\s+Criteria\b", re.IGNORECASE)
_ANY_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_NONE_BLOCKER_RE = re.compile(r"^(?:none(?:\s*\(.*\))?|n/a|-|—|nil)$", re.IGNORECASE)
_DEP_NUM_TOKEN_RE = re.compile(r"(?:#|(?:ticket|slice)\s+)?(\d{1,3})(?=\s*(?:[:\-–—.,;)\]]|$))", re.IGNORECASE)
_EXPLICIT_ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*-[A-Z0-9]+(?:-[A-Z0-9]+)*\b")


def extract_needs_clarification(text: str) -> list:
    """Return every non-empty line containing [NEEDS CLARIFICATION]."""
    if not text:
        return []
    items = []
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if line and NEEDS_CLARIFICATION_RE.search(line):
            items.append(re.sub(r"^[-*+]\s*", "", line).strip())
    return items


def resolve_spec_path(spec_file: str, repo_root: Optional[pathlib.Path] = None) -> Optional[pathlib.Path]:
    raw = str(spec_file or "").strip()
    if not raw:
        return None
    p = pathlib.Path(raw).expanduser()
    if p.is_absolute() or repo_root is None:
        return p
    return pathlib.Path(repo_root).expanduser() / p


def find_spec_clarifications(spec_file: str, repo_root: Optional[pathlib.Path] = None) -> list:
    """Read a spec Markdown file if present and return any [NEEDS CLARIFICATION] items."""
    path = resolve_spec_path(spec_file, repo_root=repo_root)
    if path is None or not path.exists():
        return []
    if not path.is_file():
        raise TaskError("ERR_SPEC_UNREADABLE", f"Spec path is not a readable file: {path}", 2)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskError("ERR_SPEC_UNREADABLE", f"Failed to read spec file {path}: {exc}", 2) from exc
    return extract_needs_clarification(text)


def _extract_heading_and_num(lines: list, filename: str) -> tuple:
    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            return m.group(1).zfill(2), m.group(2).strip()
    stem = pathlib.Path(filename).stem
    fm = _FILENAME_NUM_RE.match(stem)
    if fm:
        title = (fm.group(2) or stem).replace("-", " ").replace("_", " ").strip()
        return fm.group(1).zfill(2), title or stem
    raise TaskError("ERR_INVALID_PLAN", f"Ticket file {filename!r} missing leading ticket number", 2)


def _extract_metadata(lines: list) -> dict:
    meta = {}
    for line in lines:
        if _ANY_HEADING_RE.match(line) and not line.lstrip().startswith("# "):
            break
        m = _META_LINE_RE.match(line)
        if not m:
            continue
        key = (m.group(1) or m.group(2) or "").strip().lower().replace(" ", "_")
        val = (m.group(3) or "").strip()
        if key and key not in meta:
            meta[key] = val
    return meta


def _extract_acceptance_criteria(lines: list) -> list:
    in_section = False
    criteria = []
    for raw in lines:
        if _AC_HEADING_RE.match(raw):
            in_section = True
            continue
        if in_section and _ANY_HEADING_RE.match(raw):
            break
        if not in_section:
            continue
        line = raw.strip()
        if not line:
            continue
        cleaned = re.sub(r"^(?:[-*+]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*)", "", line).strip()
        if cleaned:
            criteria.append(cleaned)
    return criteria


def parse_blocked_by(raw: str, epic_id: str) -> list:
    """Parse a ticket's Blocked by field into canonical child mission IDs."""
    text = str(raw or "").strip()
    if not text or _NONE_BLOCKER_RE.match(text):
        return []
    deps, seen = [], set()
    for part in re.split(r"(?:[,;&]+|\band\b)", text, flags=re.IGNORECASE):
        seg = part.strip()
        if not seg or _NONE_BLOCKER_RE.match(seg):
            continue
        exp = _EXPLICIT_ID_RE.search(seg)
        if exp:
            dep_id = exp.group(0)
        else:
            num_m = _DEP_NUM_TOKEN_RE.search(seg)
            if not num_m:
                continue
            dep_id = f"{epic_id}-{num_m.group(1).zfill(2)}"
        if dep_id not in seen:
            seen.add(dep_id)
            deps.append(dep_id)
    return deps


def build_sparse_pointer_objective(
    num: str,
    title: str,
    spec_file: str,
    ticket_file: str,
    integration_branch: str,
) -> str:
    """Build a compact sparse-pointer objective without duplicating ticket/spec prose."""
    return (
        f"Implement ticket {num} ({title}) on integration branch `{integration_branch}`. "
        f"Read spec `{spec_file}` and ticket `{ticket_file}` directly before editing; do not mutate main."
    )


def _relative_display_path(path: pathlib.Path, repo_root: Optional[pathlib.Path]) -> str:
    if repo_root is None:
        return str(path)
    try:
        return str(path.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        return str(path)


def parse_ticket_markdown(
    path: pathlib.Path,
    epic: dict,
    repo_root: Optional[pathlib.Path] = None,
) -> dict:
    """Compile a single to-tickets Markdown file into a normalized child mission dict."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskError("ERR_INVALID_PLAN", f"Failed reading ticket {path}: {exc}", 2) from exc
    lines = text.splitlines()
    eid = str(epic.get("id") or "").strip()
    num, title = _extract_heading_and_num(lines, path.name)
    meta = _extract_metadata(lines)
    criteria = _extract_acceptance_criteria(lines)
    if not criteria:
        raise TaskError("ERR_INVALID_PLAN", f"Ticket {path.name!r} has no items under ## Acceptance Criteria", 2)

    spec_file = str(epic.get("spec_file") or "").strip()
    branch = str(epic.get("integration_branch") or "").strip()
    rel_ticket = _relative_display_path(path, repo_root)
    card = {
        "id": f"{eid}-{num}",
        "title": title,
        "objective": build_sparse_pointer_objective(num, title, spec_file, rel_ticket, branch),
        "done_criteria": "; ".join(criteria),
        "depends_on": parse_blocked_by(meta.get("blocked_by", ""), eid),
        "lock_scope": meta.get("lock_scope") or meta.get("scope") or "",
        "spec_file": spec_file,
        "ticket_file": rel_ticket,
    }
    if meta.get("model"):
        card["model"] = meta["model"].strip().lower()
    if meta.get("priority") and meta["priority"].isdigit():
        card["priority"] = int(meta["priority"])
    if meta.get("read_only", "").lower() in ("true", "yes", "1"):
        card["read_only"] = True
    return card


def _ticket_sort_key(path: pathlib.Path) -> tuple:
    fm = _FILENAME_NUM_RE.match(path.stem)
    return (int(fm.group(1)), path.name) if fm else (999999, path.name)


def compile_tickets_dir(
    epic: dict,
    tickets_dir: pathlib.Path,
    repo_root: Optional[pathlib.Path] = None,
) -> dict:
    """Deterministically compile tickets/*.md into an Epic DAG plan (zero LLM tokens)."""
    tdir = pathlib.Path(tickets_dir).expanduser()
    if not tdir.is_dir():
        raise TaskError("ERR_INVALID_ARGS", f"Tickets directory not found: {tickets_dir}", 2)
    eff_repo = repo_root or (pathlib.Path(str(epic.get("repo") or "")).expanduser() if epic.get("repo") else None)
    clarifications = find_spec_clarifications(str(epic.get("spec_file") or ""), repo_root=eff_repo)
    if clarifications:
        return {
            "needs_clarification": True,
            "clarification_items": clarifications,
            "spec_file": str(epic.get("spec_file") or ""),
            "tickets_dir": str(tdir),
        }
    md_files = sorted((p for p in tdir.iterdir() if p.is_file() and p.suffix.lower() == ".md"), key=_ticket_sort_key)
    if not md_files:
        raise TaskError("ERR_INVALID_PLAN", f"No ticket Markdown files found in {tickets_dir}", 2)
    missions = [parse_ticket_markdown(p, epic, repo_root=eff_repo) for p in md_files]
    return {
        "needs_clarification": False,
        "missions": missions,
        "tickets_dir": _relative_display_path(tdir, eff_repo),
        "notes": f"Compiled {len(missions)} ticket(s) deterministically from {_relative_display_path(tdir, eff_repo)}",
    }


def _park_source_mission(store: TaskStore, source_mid: str, meta: dict) -> None:
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted

    mpath = store.root / DEFAULT_MISSIONS_FILE
    with _FileLock(mpath.with_name(".missions.lock")):
        mdoc = read_missions(mpath)
        if not mdoc:
            return
        for item in mdoc.get("missions") or []:
            if isinstance(item, dict) and str(item.get("id") or "") == source_mid:
                item.update({
                    "status": "PARKED_NEEDS_DECISION",
                    "park_reason": "needs_clarification",
                    "clarification_items": list(meta["clarifications"]),
                    "parked_at": meta["now"],
                    "needs_verification": False,
                    "notes": meta["note"],
                })
                break
        write_missions_compacted(mpath, mdoc)


def park_epic_for_clarification(
    store: TaskStore,
    epic_id: str,
    clarifications: list,
    spec_file: str = "",
) -> dict:
    """Park an Epic in PARKED and its source mission (if any) in PARKED_NEEDS_DECISION."""
    from task.epic import DEFAULT_EPICS_FILE, DEFAULT_EPICS_LOCK, EPIC_STATE_PARKED, find_epic, read_epics
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted

    now = utc_now_iso()
    note = f"Spec {spec_file or '(spec)'} contains [NEEDS CLARIFICATION] ({len(clarifications)} item(s))"
    epath = store.root / DEFAULT_EPICS_FILE
    source_mid = ""
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, epic_id)
        if target is None:
            raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {epic_id!r}", 2)
        source_mid = str(target.get("source_mission_id") or "").strip()
        target.update({
            "status": EPIC_STATE_PARKED,
            "park_reason": "needs_clarification",
            "clarification_items": list(clarifications),
            "notes": note,
            "updated_at": now,
        })
        updated_epic = dict(target)
        write_json_atomic(epath, doc)

    if source_mid:
        _park_source_mission(store, source_mid, {"clarifications": clarifications, "note": note, "now": now})
    return {
        "ok": True,
        "action": "materialize",
        "id": epic_id,
        "status": "PARKED_NEEDS_DECISION",
        "epic_status": EPIC_STATE_PARKED,
        "parked": True,
        "clarification_items": list(clarifications),
        "epic": updated_epic,
        "source_mission_id": source_mid,
    }
