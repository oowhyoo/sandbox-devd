"""Deterministic raw failure trace bundle for L3 Meta-Audit (zero lossy paraphrasing)."""

import json
import pathlib
from typing import Optional

from task.mission import (
    DEFAULT_MISSIONS_ARCHIVE_FILE,
    DEFAULT_MISSIONS_FILE,
    iter_archived_missions,
    read_missions,
)
from task.silent_friction import (
    DEFAULT_DEVD_AUDIT_PATH,
    _is_not_found_status,
    _is_policy_deny_record,
    _is_spool_outbox_404_poll,
    load_devd_audit_records,
)
from task.store import parse_iso_ts, utc_now_iso, write_text_atomic

RAW_TRACES_FILENAME = "latest_raw_traces.json"
RAW_TRACES_REL = "~/.local/share/gemini-auto/audits/latest_raw_traces.json"
MAX_RAW_TRACES = 5
MAX_RAW_TRACE_BYTES = 12288
_HALTED_MISSION_STATES = frozenset({"HALTED", "FAILED", "PARKED_NEEDS_DECISION", "AUTO_DROPPED"})


def raw_traces_path(root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(root) / "audits" / RAW_TRACES_FILENAME


def _mission_ts(mission: dict) -> str:
    for key in ("updated_at", "completed_at", "dropped_at", "last_run_at", "created_at"):
        val = str(mission.get(key) or "").strip()
        if val:
            return val
    return ""


def _critic_reject_reason(mission: dict) -> str:
    raw = str(mission.get("reopen_reason") or "").strip()
    if raw:
        return raw
    vnotes = str(mission.get("verification_notes") or "").strip()
    if "reject" in vnotes.lower():
        return vnotes
    rc = mission.get("repair_context")
    if isinstance(rc, dict):
        cand = str(rc.get("rationale") or rc.get("reason") or "").strip()
        if "reject" in cand.lower():
            return cand
    return ""


def _extract_critic_reject(mission: dict, ts: str) -> Optional[dict]:
    raw = _critic_reject_reason(mission)
    if not raw:
        return None
    return {
        "kind": "critic_reject",
        "ts": str(mission.get("reopen_at") or "").strip() or ts,
        "mission_id": str(mission.get("id") or "").strip(),
        "task_id": str(mission.get("reopen_task_id") or mission.get("last_task_id") or "").strip(),
        "source": "missions.json",
        "raw": raw,
        "truncated": False,
    }


def _integration_block_to_trace(blk: dict, mid: str, tid: str, ts: str) -> Optional[dict]:
    err = str(blk.get("stderr") or blk.get("error") or "").strip()
    reason = str(blk.get("reason") or "").strip()
    conflicts = blk.get("conflicts") if isinstance(blk.get("conflicts"), list) else []
    status = str(blk.get("status") or "").upper()
    if status != "NEEDS_MERGE" and not err and not conflicts:
        return None
    raw = err or reason
    if not raw:
        return None
    entry = {
        "kind": "integration_error",
        "ts": ts,
        "mission_id": mid,
        "task_id": tid,
        "source": "missions.json",
        "raw": raw,
        "truncated": False,
    }
    if reason:
        entry["reason"] = reason
    if conflicts:
        entry["conflicts"] = [str(c) for c in conflicts[:10]]
    return entry


def _extract_integration_error(mission: dict, ts: str) -> Optional[dict]:
    mid = str(mission.get("id") or "").strip()
    tid = str(mission.get("last_task_id") or "").strip()
    for key in ("integration", "conflict_context", "repair_context"):
        blk = mission.get(key)
        if not isinstance(blk, dict):
            continue
        entry = _integration_block_to_trace(blk, mid, tid, ts)
        if entry is not None:
            return entry
    return None


def _extract_mission_halted(mission: dict, ts: str) -> Optional[dict]:
    mid = str(mission.get("id") or "").strip()
    tid = str(mission.get("last_task_id") or "").strip()
    status = str(mission.get("status") or "").strip().upper()
    raw = str(
        mission.get("last_halt_reason")
        or mission.get("halt_reason")
        or mission.get("drop_reason")
        or ""
    ).strip()
    if not raw and status not in _HALTED_MISSION_STATES:
        return None
    if not raw:
        raw = status
    return {
        "kind": "halted",
        "ts": ts,
        "mission_id": mid,
        "task_id": tid,
        "status": status,
        "source": "missions.json",
        "raw": raw,
        "truncated": False,
    }


def _collect_mission_traces(root: pathlib.Path) -> list:
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    doc = read_missions(mpath) or {}
    records = list(iter_archived_missions(mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE)))
    records.extend(m for m in (doc.get("missions") or ()) if isinstance(m, dict))
    out = []
    for mission in records:
        ts = _mission_ts(mission)
        for extractor in (_extract_critic_reject, _extract_integration_error, _extract_mission_halted):
            item = extractor(mission, ts)
            if item is not None:
                out.append(item)
    return out


def _load_task_records(tpath: pathlib.Path) -> list:
    if not tpath.is_file():
        return []
    try:
        doc = json.loads(tpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw_tasks = doc.get("tasks") if isinstance(doc, dict) else None
    if isinstance(raw_tasks, dict):
        return list(raw_tasks.values())
    return raw_tasks if isinstance(raw_tasks, list) else []


def _task_to_halted_trace(rec: dict) -> Optional[dict]:
    status = str(rec.get("status") or "").strip().upper()
    reason = str(rec.get("halt_reason") or rec.get("last_error") or "").strip()
    if status != "HALTED" and not reason:
        return None
    ts = str(rec.get("updated_at") or rec.get("created_at") or "").strip()
    return {
        "kind": "halted",
        "ts": ts,
        "mission_id": "",
        "task_id": str(rec.get("task_id") or rec.get("id") or "").strip(),
        "status": status or "HALTED",
        "source": "tasks.json",
        "raw": reason or status,
        "truncated": False,
    }


def _collect_task_halted_traces(root: pathlib.Path) -> list:
    out = []
    for rec in _load_task_records(pathlib.Path(root) / "tasks.json"):
        if not isinstance(rec, dict):
            continue
        item = _task_to_halted_trace(rec)
        if item is not None:
            out.append(item)
    return out


def _collect_devd_deny_traces(audit_path: pathlib.Path) -> list:
    out = []
    for rec in load_devd_audit_records(audit_path):
        if not _is_policy_deny_record(rec):
            continue
        if _is_spool_outbox_404_poll(rec) or _is_not_found_status(rec):
            continue
        ts = str(rec.get("ts") or rec.get("timestamp") or "").strip()
        raw = str(rec.get("err") or rec.get("stderr") or rec.get("reason") or rec.get("cmd_head") or "POLICY_DECISION_DENY").strip()
        entry = {
            "kind": "devd_deny",
            "ts": ts,
            "mission_id": "",
            "task_id": "",
            "source": "devd_audit",
            "raw": raw,
            "truncated": False,
        }
        for key in ("op", "tool", "cmd_head", "path", "decision", "policy_decision", "http_status", "exit_code"):
            val = rec.get(key)
            if val not in (None, ""):
                entry[key] = val
        out.append(entry)
    return out


def collect_raw_failure_traces(
    root: pathlib.Path,
    devd_audit_path: Optional[pathlib.Path] = None,
    max_traces: int = MAX_RAW_TRACES,
) -> list:
    audit_path = pathlib.Path(devd_audit_path) if devd_audit_path else DEFAULT_DEVD_AUDIT_PATH
    candidates = []
    candidates.extend(_collect_mission_traces(root))
    candidates.extend(_collect_task_halted_traces(root))
    candidates.extend(_collect_devd_deny_traces(audit_path))
    indexed = list(enumerate(candidates))
    indexed.sort(
        key=lambda pair: (
            parse_iso_ts(pair[1].get("ts")) or 0.0,
            pair[0],
        ),
        reverse=True,
    )
    selected, seen = [], set()
    cap = max(0, int(max_traces))
    for _, item in indexed:
        if len(selected) >= cap:
            break
        dedup = (item["kind"], item.get("mission_id", ""), item.get("task_id", ""), item["raw"])
        if dedup in seen:
            continue
        seen.add(dedup)
        selected.append(item)
    return selected


def _slice_utf8_verbatim(text: str, max_bytes: int) -> tuple:
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) <= max_bytes:
        return text, False
    sliced = raw_bytes[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    return sliced, True


def _serialize_bundle(traces: list, max_traces: int, max_bytes: int, now_iso: str) -> tuple:
    doc = {
        "version": 1,
        "generated_at": now_iso,
        "max_traces": max_traces,
        "max_bytes": max_bytes,
        "trace_count": len(traces),
        "byte_size": 0,
        "traces": traces,
    }
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    size = len(text.encode("utf-8"))
    doc["byte_size"] = size
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    final_size = len(text.encode("utf-8"))
    if final_size != size:
        doc["byte_size"] = final_size
        text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        final_size = len(text.encode("utf-8"))
    return doc, text, final_size


def _bound_traces_to_bytes(traces: list, max_traces: int, max_bytes: int, now_iso: str) -> tuple:
    bounded = [dict(t) for t in traces]
    if bounded:
        per_raw = max(256, (max_bytes - 768) // len(bounded))
        for item in bounded:
            sliced, was_trunc = _slice_utf8_verbatim(str(item.get("raw") or ""), per_raw)
            item["raw"] = sliced
            if was_trunc:
                item["truncated"] = True
    doc, text, size = _serialize_bundle(bounded, max_traces, max_bytes, now_iso)
    while size > max_bytes and bounded:
        over = size - max_bytes
        longest = max(bounded, key=lambda t: len(str(t.get("raw") or "").encode("utf-8")))
        cur_bytes = len(str(longest.get("raw") or "").encode("utf-8"))
        if cur_bytes > over + 128:
            sliced, _ = _slice_utf8_verbatim(str(longest["raw"]), cur_bytes - over - 64)
            longest["raw"] = sliced
            longest["truncated"] = True
        else:
            bounded.pop()
        doc, text, size = _serialize_bundle(bounded, max_traces, max_bytes, now_iso)
    return doc, text, size


def write_raw_failure_trace_bundle(
    root: pathlib.Path,
    devd_audit_path: Optional[pathlib.Path] = None,
    max_traces: int = MAX_RAW_TRACES,
    max_bytes: int = MAX_RAW_TRACE_BYTES,
) -> dict:
    """Deterministically write bounded verbatim raw failure traces for L3 Meta-Audit."""
    traces = collect_raw_failure_traces(root, devd_audit_path=devd_audit_path, max_traces=max_traces)
    now_iso = utc_now_iso()
    doc, text, size = _bound_traces_to_bytes(traces, int(max_traces), int(max_bytes), now_iso)
    out_path = raw_traces_path(root)
    write_text_atomic(out_path, text)
    return {
        "path": str(out_path),
        "trace_count": doc["trace_count"],
        "byte_size": size,
        "max_bytes": int(max_bytes),
        "traces": doc["traces"],
    }
