"""Out-of-tree append-only mission report ledger under runtime state (~/.local/share/gemini-auto/reports/)."""

import os
import pathlib
import re
from typing import Optional

from task.store import _FileLock, utc_now_iso, write_text_atomic

DEFAULT_REPORTS_DIR = "reports"
DEFAULT_MISSION_REPORT_LEDGER = "mission-reports.md"
DEFAULT_REPORT_HINT_PATH = "~/.local/share/gemini-auto/reports/mission-reports.md"
DEFAULT_AUDITS_DIR = "audits"
DEFAULT_META_AUDIT_FILE = "meta-system-audit.md"
DEFAULT_META_AUDIT_ARCHIVE_FILE = "meta-system-audit-archive.md"
DEFAULT_META_AUDIT_MAX_BYTES = 128 * 1024
DEFAULT_META_AUDIT_KEEP_RUNS = 20
_RUN_HEADING_RE = re.compile(r"^##\s+Run\b", re.MULTILINE)


def mission_report_path(root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(root) / DEFAULT_REPORTS_DIR / DEFAULT_MISSION_REPORT_LEDGER


def format_report_path_hint(root: pathlib.Path) -> str:
    rpath = mission_report_path(root)
    default_root = pathlib.Path("~/.local/share/gemini-auto").expanduser().resolve()
    try:
        if pathlib.Path(root).expanduser().resolve() == default_root:
            return DEFAULT_REPORT_HINT_PATH
    except OSError:
        pass
    return str(rpath)


def _format_integration_line(integration: dict) -> str:
    status = str(integration.get("status") or "").strip()
    if not status or status == "SKIPPED":
        return ""
    parts = [f"integration={status}"]
    for key in ("method", "reason", "branch", "primary_branch", "integrated_sha"):
        val = str(integration.get(key) or "").strip()
        if val:
            parts.append(f"{key}={val}")
    return "- Integration: " + ", ".join(parts)


def _extract_integration_lines(mission: dict, extra: Optional[dict]) -> list:
    integration = extra.get("integration") if isinstance(extra, dict) else None
    if not isinstance(integration, dict):
        integration = mission.get("integration")
    if not isinstance(integration, dict):
        return []
    out = []
    int_line = _format_integration_line(integration)
    if int_line:
        out.append(int_line)
    diff_summary = str(integration.get("diff_summary") or "").strip()
    if diff_summary:
        out.append(f"- Diff summary: {diff_summary.splitlines()[-1].strip()}")
    return out


def _format_mission_report_entry(mission: dict, notes: str, extra: Optional[dict]) -> str:
    now = utc_now_iso()
    mid = str(mission.get("id", "M?")).strip() or "M?"
    status = str(mission.get("status", "DONE")).strip().upper() or "DONE"
    suffix = " (verified)" if mission.get("verified") else ""
    lines = [f"## {now} | {mid} | {status}{suffix}"]
    for label, key, fmt in (("Title", "title", "{}"), ("Repo", "repo", "`{}`")):
        val = str(mission.get(key, "")).strip()
        if val:
            lines.append(f"- {label}: " + fmt.format(val))
    lines.extend(_extract_integration_lines(mission, extra))
    clean_notes = str(notes if notes else mission.get("notes", "")).strip()
    if clean_notes:
        lines.append(f"- Notes: {clean_notes}")
    return "\n".join(lines) + "\n\n"


def append_mission_report(
    root: pathlib.Path,
    mission: dict,
    notes: str = "",
    extra: Optional[dict] = None,
) -> pathlib.Path:
    """Append a verified mission completion/integration entry to out-of-tree runtime reports."""
    rpath = mission_report_path(root)
    rpath.parent.mkdir(parents=True, exist_ok=True)
    entry = _format_mission_report_entry(mission, notes, extra)
    with _FileLock(rpath.parent / ".reports.lock"):
        with open(rpath, "a", encoding="utf-8") as fh:
            fh.write(entry)
            fh.flush()
            os.fsync(fh.fileno())
    return rpath


def meta_audit_report_path(root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(root) / DEFAULT_AUDITS_DIR / DEFAULT_META_AUDIT_FILE


def _append_text_fsync(path: pathlib.Path, chunk: str) -> None:
    if not chunk:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_sep = path.exists() and path.stat().st_size > 0
    with open(path, "a", encoding="utf-8") as fh:
        if needs_sep:
            fh.write("\n")
        fh.write(chunk)
        fh.flush()
        os.fsync(fh.fileno())


def _split_meta_audit_runs(text: str, keep_runs: int) -> tuple:
    matches = list(_RUN_HEADING_RE.finditer(text))
    if len(matches) <= keep_runs:
        return "", text, 0, len(matches)
    keep_start = matches[-keep_runs].start()
    first_start = matches[0].start()
    header = text[:first_start]
    archived = text[first_start:keep_start].rstrip() + "\n"
    kept = header + text[keep_start:]
    return archived, kept, len(matches) - keep_runs, keep_runs


def rotate_meta_audit_report(
    root: pathlib.Path,
    max_bytes: int = DEFAULT_META_AUDIT_MAX_BYTES,
    keep_runs: int = DEFAULT_META_AUDIT_KEEP_RUNS,
) -> dict:
    """Rotate older Run sections to meta-system-audit-archive.md when report exceeds max_bytes."""
    report_path = meta_audit_report_path(root)
    if not report_path.exists():
        return {"rotated": False, "archived_runs": 0, "kept_runs": 0, "bytes_before": 0, "bytes_after": 0}
    archive_path = report_path.with_name(DEFAULT_META_AUDIT_ARCHIVE_FILE)
    keep = max(1, int(keep_runs))
    with _FileLock(report_path.parent / ".audits.lock"):
        size_before = report_path.stat().st_size
        if size_before <= int(max_bytes):
            return {"rotated": False, "archived_runs": 0, "kept_runs": 0, "bytes_before": size_before, "bytes_after": size_before}
        text = report_path.read_text(encoding="utf-8", errors="replace")
        archived, kept, archived_runs, kept_runs = _split_meta_audit_runs(text, keep)
        if archived_runs <= 0:
            return {"rotated": False, "archived_runs": 0, "kept_runs": kept_runs, "bytes_before": size_before, "bytes_after": size_before}
        _append_text_fsync(archive_path, archived)
        write_text_atomic(report_path, kept)
        size_after = report_path.stat().st_size
    return {
        "rotated": True,
        "archived_runs": archived_runs,
        "kept_runs": kept_runs,
        "bytes_before": size_before,
        "bytes_after": size_after,
    }
