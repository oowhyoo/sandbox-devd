import pathlib
import re
from typing import Optional

from history.client import HistoryError
from history.store import HistoryStore, utc_now_iso, write_json_atomic


def _compile_regex(pattern: Optional[str], flag_name: str):
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except re.error as exc:
        raise HistoryError("ERR_INVALID_INPUT", f"invalid regex for {flag_name}: {exc}", 400) from exc


def _matches_record(store: HistoryStore, rec: dict, title_rx, body_rx, opts: dict) -> bool:
    if rec.get("deleted_at") or rec.get("status") == "deleted":
        return False
    if rec.get("pinned") and not opts.get("include_pinned"):
        return False
    cid = str(rec.get("chat_id") or "")
    exported = store.is_exported(cid)
    if opts.get("only_exported") and not exported:
        return False
    if title_rx and not title_rx.search(str(rec.get("title") or "")):
        return False
    if body_rx:
        if not exported:
            return False
        _, mpath = store.chat_paths(cid)
        if not body_rx.search(mpath.read_text(encoding="utf-8", errors="replace")):
            return False
    return True


def build_deletion_plan(store: HistoryStore, opts: dict, out_path: Optional[pathlib.Path] = None) -> dict:
    title_rx = _compile_regex(opts.get("title_re"), "--title-re")
    body_rx = _compile_regex(opts.get("body_re"), "--body-re")
    limit = int(opts.get("limit") or 0)
    if limit < 0:
        raise HistoryError("ERR_INVALID_INPUT", "--limit must be >= 0", 400)

    index_doc = store.load_index()
    records = sorted(
        index_doc.get("records", {}).values(),
        key=lambda r: (int(r.get("sidebar_index", 0)), str(r.get("chat_id", ""))),
    )
    targets = []
    for rec in records:
        if not _matches_record(store, rec, title_rx, body_rx, opts):
            continue
        targets.append({
            "chat_id": str(rec.get("chat_id") or ""),
            "title": str(rec.get("title") or ""),
            "url": str(rec.get("url") or ""),
            "pinned": bool(rec.get("pinned", False)),
            "exported": store.is_exported(str(rec.get("chat_id") or "")),
        })
        if limit > 0 and len(targets) >= limit:
            break

    plan = {
        "version": 1,
        "created_at": utc_now_iso(),
        "filters": {
            "title_re": opts.get("title_re") or "",
            "body_re": opts.get("body_re") or "",
            "only_exported": bool(opts.get("only_exported")),
            "include_pinned": bool(opts.get("include_pinned")),
            "limit": limit,
        },
        "total": len(targets),
        "targets": targets,
    }
    if out_path is not None:
        write_json_atomic(pathlib.Path(out_path), plan)
    return plan
