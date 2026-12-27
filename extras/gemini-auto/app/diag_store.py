from dataclasses import dataclass
import json
import os
import pathlib
import re
import time
from typing import Optional

DIAG_FILENAME = "diagnostics.jsonl"
DIAG_ALERTS_FILENAME = "diagnostics_alerts.jsonl"
EVENTS_FILENAME = "events.jsonl"
MAX_DIAG_BYTES = 2_000_000
COMPACT_TARGET_BYTES = 1_000_000
MAX_ALERT_DIAG_BYTES = 512_000
COMPACT_ALERT_TARGET_BYTES = 256_000
RETENTION_SEC = 7 * 86400
ANOMALY_GUARD_KINDS = frozenset({
    "entered_standby",
    "loop_fuse_tripped",
    "captcha_breaker_halt",
    "tab_redirect_bounce_cooled",
    "stale_auth_tab_closed",
})
_SENSITIVE_KEYS = frozenset({"cookie", "cookies", "token", "ws_token", "authorization", "password", "secret"})
_CHAT_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{4,})")


@dataclass(frozen=True)
class LogQuery:
    chat: str = ""
    errors_only: bool = False
    since_sec: int = 0
    limit: int = 25


def extract_chat_id(url: str) -> str:
    m = _CHAT_ID_RE.search(str(url or ""))
    return m.group(1) if m else ""


def _sanitize_hot_item(item: dict) -> dict:
    cid = item.get("chat_id") or extract_chat_id(item.get("url", ""))
    title = item.get("title") or item.get("label") or ""
    raw_icons = item.get("icons") or []
    return {
        "chat_id": str(cid)[:40],
        "title": str(title)[:60],
        "rank": int(item.get("rank") or 0),
        "icons": [str(x)[:32] for x in raw_icons[:8]],
        "priority": int(item.get("priority") or 0),
    }


def _sanitize_tab_item(tab: dict) -> dict:
    cid = tab.get("chat_id") or extract_chat_id(tab.get("url", ""))
    return {
        "chat_id": str(cid)[:40],
        "role": str(tab.get("role") or "")[:16],
        "state": str(tab.get("state") or "")[:36],
        "dom_state": str(tab.get("dom_state") or "")[:24],
        "is_generating": bool(tab.get("is_generating")),
        "any_pending_card": bool(tab.get("any_pending_card")),
        "is_task_chat": bool(tab.get("is_task_chat")),
        "active_streams": int(tab.get("active_streams") or 0),
    }


def _sanitize_snapshot(snap: dict) -> dict:
    hot_in = snap.get("sidebar_hot") if isinstance(snap.get("sidebar_hot"), list) else []
    tabs_in = snap.get("tabs") if isinstance(snap.get("tabs"), list) else []
    out = {
        "sidebar_hot": [_sanitize_hot_item(x) for x in hot_in[:10] if isinstance(x, dict)],
        "tabs": [_sanitize_tab_item(t) for t in tabs_in[:12] if isinstance(t, dict)],
    }
    if snap.get("hub_sample_age_s") is not None:
        out["hub_sample_age_s"] = int(snap["hub_sample_age_s"])
    return out


def _sanitize_value(key: str, val):
    if key == "title" and isinstance(val, str):
        return val[:60]
    if key == "snippet" and isinstance(val, str):
        return val[:160]
    if key == "snapshot" and isinstance(val, dict):
        return _sanitize_snapshot(val)
    return val


def sanitize_diag_fields(fields: Optional[dict]) -> dict:
    if not isinstance(fields, dict):
        return {}
    clean = {}
    for k, v in fields.items():
        lk = str(k).lower()
        if lk not in _SENSITIVE_KEYS:
            clean[k] = _sanitize_value(lk, v)
    if not clean.get("chat_id") and clean.get("url"):
        cid = extract_chat_id(str(clean["url"]))
        if cid:
            clean["chat_id"] = cid
    return clean


def _read_jsonl(path: pathlib.Path, default_stream: str) -> list:
    if not path.is_file():
        return []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for idx, line in enumerate(raw_lines):
        rec = _parse_json_dict(line)
        if rec is None:
            continue
        rec.setdefault("stream", default_stream)
        rec["_seq"] = idx
        rows.append(rec)
    return rows


def _parse_json_dict(line: str) -> Optional[dict]:
    if not line.strip():
        return None
    try:
        rec = json.loads(line)
    except Exception:
        return None
    return rec if isinstance(rec, dict) else None


def _keep_recent_lines(lines: list, cutoff: float) -> list:
    kept = []
    for line in lines:
        rec = _parse_json_dict(line)
        if rec is None:
            continue
        if cutoff > 0 and float(rec.get("epoch") or 0.0) < cutoff:
            continue
        kept.append(line)
    return kept


def compact_diag_file(
    diag_file: pathlib.Path,
    now: float,
    retention_sec: int = RETENTION_SEC,
    target_bytes: int = COMPACT_TARGET_BYTES,
) -> None:
    if not diag_file.is_file():
        return
    try:
        lines = diag_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    cutoff = now - retention_sec if retention_sec > 0 else 0.0
    kept = _keep_recent_lines(lines, cutoff)
    payload = ("\n".join(kept) + "\n").encode("utf-8") if kept else b""
    if len(payload) > target_bytes:
        tail = payload[-target_bytes:]
        nl = tail.find(b"\n")
        payload = tail[nl + 1:] if (0 <= nl < len(tail) - 1) else tail
    tmp = diag_file.with_suffix(".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, diag_file)
    if diag_file.name == DIAG_FILENAME:
        alerts_file = diag_file.with_name(DIAG_ALERTS_FILENAME)
        if alerts_file.is_file():
            compact_diag_file(
                alerts_file,
                now,
                retention_sec=retention_sec,
                target_bytes=COMPACT_ALERT_TARGET_BYTES,
            )


def _append_diag_line(path: pathlib.Path, line: str, max_bytes: int, target_bytes: int, ts_now: float) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(line)
    if path.stat().st_size > max_bytes:
        compact_diag_file(path, ts_now, target_bytes=target_bytes)


def append_diag(
    state_dir: pathlib.Path,
    kind: str,
    severity: str = "warn",
    fields: Optional[dict] = None,
    now: Optional[float] = None,
) -> None:
    ts_now = time.time() if now is None else float(now)
    sev = str(severity or "warn").lower()
    if sev not in ("info", "warn", "error"):
        sev = "warn"
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts_now)),
        "epoch": round(ts_now, 3),
        "stream": "diag",
        "severity": sev,
        "kind": str(kind),
        **sanitize_diag_fields(fields),
    }
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        _append_diag_line(state_dir / DIAG_FILENAME, line, MAX_DIAG_BYTES, COMPACT_TARGET_BYTES, ts_now)
        if sev in ("warn", "error"):
            _append_diag_line(
                state_dir / DIAG_ALERTS_FILENAME,
                line,
                MAX_ALERT_DIAG_BYTES,
                COMPACT_ALERT_TARGET_BYTES,
                ts_now,
            )
    except OSError:
        pass


def prune_diag_if_needed(state_dir: pathlib.Path, now: Optional[float] = None, retention_sec: int = RETENTION_SEC) -> None:
    diag_file = state_dir / DIAG_FILENAME
    if not diag_file.is_file():
        return
    ts_now = time.time() if now is None else float(now)
    try:
        compact_diag_file(diag_file, ts_now, retention_sec=retention_sec)
    except OSError:
        pass


def is_anomaly_record(rec: dict) -> bool:
    if rec.get("stream") == "diag":
        return str(rec.get("severity") or "").lower() in ("warn", "error")
    return str(rec.get("kind") or "") in ANOMALY_GUARD_KINDS


def _matches_chat(rec: dict, needle: str) -> bool:
    q = needle.lower()
    for key in ("chat_id", "url", "old_url", "new_url", "intended_url", "landed_url", "title", "label"):
        val = rec.get(key)
        if val and q in str(val).lower():
            return True
    return False


def _matches_query(rec: dict, q: LogQuery, cutoff: float) -> bool:
    if cutoff > 0 and float(rec.get("epoch") or 0.0) < cutoff:
        return False
    if q.errors_only and not is_anomaly_record(rec):
        return False
    if q.chat and not _matches_chat(rec, q.chat):
        return False
    return True


def _log_sort_key(rec: dict) -> tuple:
    stream_ord = 0 if rec.get("stream") == "guard" else 1
    return (float(rec.get("epoch") or 0.0), stream_ord, int(rec.get("_seq") or 0))


def _dedup_diag_rows(primary_rows: list, alert_rows: list) -> list:
    if not alert_rows:
        return primary_rows
    seen = set()
    merged = []
    for rec in primary_rows + alert_rows:
        sig = json.dumps({k: v for k, v in rec.items() if k != "_seq"}, sort_keys=True, ensure_ascii=False)
        if sig in seen:
            continue
        seen.add(sig)
        merged.append(rec)
    return merged


def query_logs(state_dir: pathlib.Path, query: Optional[LogQuery] = None, now: Optional[float] = None) -> list:
    q = query or LogQuery()
    ts_now = time.time() if now is None else float(now)
    cutoff = (ts_now - q.since_sec) if q.since_sec > 0 else 0.0
    diag_rows = _dedup_diag_rows(
        _read_jsonl(state_dir / DIAG_FILENAME, "diag"),
        _read_jsonl(state_dir / DIAG_ALERTS_FILENAME, "diag"),
    )
    rows = _read_jsonl(state_dir / EVENTS_FILENAME, "guard") + diag_rows
    out = [rec for rec in rows if _matches_query(rec, q, cutoff)]
    out.sort(key=_log_sort_key)
    for rec in out:
        rec.pop("_seq", None)
    return out[-q.limit:] if q.limit > 0 else out


def recent_anomalies(state_dir: pathlib.Path, limit: int = 3, window_sec: int = 86400, now: Optional[float] = None) -> list:
    return query_logs(state_dir, LogQuery(errors_only=True, since_sec=window_sec, limit=limit), now=now)


def format_log_line(rec: dict) -> str:
    ts = str(rec.get("ts") or "")
    kind = str(rec.get("kind") or "")
    sev = str(rec.get("severity") or ("guard" if rec.get("stream") == "guard" else "info")).upper()
    rest = {k: v for k, v in rec.items() if k not in ("ts", "epoch", "kind", "stream", "severity")}
    return f"{ts}  [{sev:5s}]  {kind:24s}  {json.dumps(rest, ensure_ascii=False)}"


def format_anomaly_line(rec: dict) -> str:
    ts = str(rec.get("ts") or "")
    ts_short = ts[11:19] if len(ts) >= 19 else ts
    kind = str(rec.get("kind") or "")
    sev = str(rec.get("severity") or "warn").upper()
    target = str(rec.get("title") or rec.get("chat_id") or rec.get("url") or "")[:36]
    reason = str(rec.get("reason") or rec.get("error") or rec.get("message") or "")[:48]
    parts = [p for p in (reason, target) if p]
    detail = f" ({' | '.join(parts)})" if parts else ""
    return f"  - {ts_short} [{sev}] {kind}{detail}"
