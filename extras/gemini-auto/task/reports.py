"""Out-of-tree append-only mission report ledger under runtime state (~/.local/share/gemini-auto/reports/)."""

import os
import pathlib
from typing import Optional

from task.store import _FileLock, utc_now_iso

DEFAULT_REPORTS_DIR = "reports"
DEFAULT_MISSION_REPORT_LEDGER = "mission-reports.md"
DEFAULT_REPORT_HINT_PATH = "~/.local/share/gemini-auto/reports/mission-reports.md"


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
