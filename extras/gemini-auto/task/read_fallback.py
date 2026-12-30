import json

from history.client import extract_chat_id_from_url

DEFAULT_FALLBACK_PREVIEW_CHARS = 500


def _truncate_response(text: str, full: bool, max_chars: int = DEFAULT_FALLBACK_PREVIEW_CHARS) -> tuple:
    limit = max(1, int(max_chars or DEFAULT_FALLBACK_PREVIEW_CHARS))
    if full or len(text) <= limit:
        return text, False
    return text[:limit], True


_truncate_preview = _truncate_response


def load_exported_chat_preview(ctx, chat_url: str, full: bool = False, max_chars: int = DEFAULT_FALLBACK_PREVIEW_CHARS) -> tuple:
    chat_id = extract_chat_id_from_url(str(chat_url or ""))
    if not chat_id:
        return "", False, ""
    chat_path = ctx.history_dir / "chats" / f"{chat_id}.md"
    if not chat_path.is_file():
        return "", False, ""
    try:
        content = chat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", False, ""
    preview, truncated = _truncate_preview(content, full, max_chars)
    return preview, truncated, str(chat_path)


def is_task_released(record: dict) -> bool:
    return str(record.get("status") or "").strip().upper() == "RELEASED"


def is_lease_not_found(status_code: int, code: str) -> bool:
    return status_code == 404 or code == "ERR_LEASE_NOT_FOUND"


def build_released_read_payload(record: dict, ctx, read_opts: dict) -> dict:
    chat_url = str(record.get("chat_url") or "")
    preview, truncated, export_path = load_exported_chat_preview(
        ctx,
        chat_url,
        full=bool(read_opts.get("full")),
        max_chars=int(read_opts.get("max_chars") or DEFAULT_FALLBACK_PREVIEW_CHARS),
    )
    return {
        "ok": True,
        "task_id": str(record.get("task_id") or ""),
        "account": ctx.name,
        "lease_id": str(record.get("lease_id") or ""),
        "chat_url": chat_url,
        "title": str(record.get("title") or ""),
        "model": str(record.get("model") or ""),
        "status": "RELEASED",
        "lease_released": True,
        "turn_seq": int(record.get("turn_seq") or 0),
        "approvals": 0,
        "is_generating": False,
        "has_pending_card": False,
        "active_streams": 0,
        "turn_completed_at": str(record.get("turn_completed_at") or ""),
        "latest_response": preview,
        "truncated": truncated,
        "exported_chat_path": export_path,
        "vnc_port": ctx.vnc_port,
        "anomaly": None,
        "halt_reason": str(record.get("halt_reason") or "").strip(),
    }


def _load_status_tabs(ctx) -> list:
    status_path = getattr(ctx, "status_path", None)
    if not status_path or not status_path.is_file():
        return []
    try:
        raw = json.loads(status_path.read_text(encoding="utf-8", errors="replace"))
        return [t for t in (raw.get("tabs") or []) if isinstance(t, dict)]
    except (OSError, ValueError, AttributeError):
        return []


def _is_bare_leased_tab(tab: dict) -> bool:
    role = str(tab.get("role") or "").upper()
    return role == "LEASED" and not extract_chat_id_from_url(str(tab.get("url") or ""))


def _classify_empty_reason(chat_url: str, ctx) -> str:
    tabs = _load_status_tabs(ctx)
    if not tabs:
        return "MODEL_NO_TEXT"
    chat_id = extract_chat_id_from_url(str(chat_url or ""))
    matched = [t for t in tabs if chat_id and extract_chat_id_from_url(str(t.get("url") or "")) == chat_id]
    if matched:
        dom = str(matched[0].get("dom_state") or "").upper()
        return "TOOL_RUNNING" if dom == "TOOL_RUNNING" else "MODEL_NO_TEXT"
    return "LEASE_TAB_ON_BARE_APP" if any(_is_bare_leased_tab(t) for t in tabs) else "TAB_MISSING"


def annotate_empty_response(payload: dict, ctx) -> dict:
    if (
        str(payload.get("status") or "").upper() == "TURN_COMPLETED"
        and int(payload.get("turn_seq") or 0) >= 1
        and not str(payload.get("latest_response") or "").strip()
        and not payload.get("anomaly")
    ):
        reason = _classify_empty_reason(str(payload.get("chat_url") or ""), ctx)
        payload["empty_reason"] = reason
        payload["anomaly"] = {"kind": "EMPTY_RESPONSE", "reason": reason}
    return payload
