import datetime
import json
import pathlib
import re
import time
import urllib.parse
import uuid
from typing import Callable, Optional

from account_ctx import load_account
from swarm.lease_client import UnixLeaseClient
from task.anomalies import _card_skip_is_transient, _find_halt_anomaly
from task.lifecycle import (
    DEFAULT_WAIT_POLL_SEC,
    DEFAULT_WAIT_TIMEOUT,
    cmd_prune,
    reconcile_active_accounts,
    wait_for_tasks,
)
from task.quota import QuotaStore
from task.router import list_account_snapshots, select_target, select_target_with_quota
from task.store import TaskError, TaskStore, merge_chat_url, parse_duration, task_title_match_rank, utc_now_iso
from task.uploads import cleanup_staged_uploads, stage_upload_files, validate_upload_paths

VALID_MODELS = ("helium", "neon", "carbon")
DEFAULT_MAX_STEERS = 5
DEFAULT_IDLE_SPEC = "10m"
CANONICAL_APP_ORIGIN = "https://gemini.google.com"
_CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CHAT_PATH_RE = re.compile(r"^/app/([A-Za-z0-9_-]+)/?$")
LATEST_RESPONSE_PREVIEW_CHARS = 500
_HALT_LEASE_STATUSES = {"AUTH_REQUIRED", "CAPTCHA_HALT", "TAB_CLOSED"}
_REUSE_FALLBACK_ERROR_CODES = frozenset({
    "ERR_LEASE_NOT_FOUND",
    "ERR_STEER_BUDGET_EXCEEDED",
    "ERR_UNKNOWN_TASK",
})


def _extract_error(doc: dict, fallback_code: str) -> tuple:
    err = doc.get("error") if isinstance(doc.get("error"), dict) else {}
    code = str(err.get("code") or fallback_code)
    message = str(err.get("message") or code)
    return code, message


def _validate_new_opts(opts: dict) -> tuple:
    prompt = str(opts.get("prompt") or "").strip()
    if not prompt:
        raise TaskError("ERR_INVALID_ARGS", "Prompt must not be empty", 2)
    model = str(opts.get("model") or "neon").strip().lower()
    if model not in VALID_MODELS:
        allowed = ", ".join(VALID_MODELS)
        raise TaskError("ERR_INVALID_ARGS", f"Invalid model {model!r} (expected {allowed})", 2)
    max_steers = int(opts.get("max_steers") if opts.get("max_steers") is not None else DEFAULT_MAX_STEERS)
    if max_steers < 1:
        raise TaskError("ERR_INVALID_ARGS", "--max-steers must be >= 1", 2)
    idle_sec = parse_duration(opts.get("idle") or DEFAULT_IDLE_SPEC)
    return prompt, model, max_steers, idle_sec


def cmd_accounts(root=None, client_factory: Callable = UnixLeaseClient) -> dict:
    return {"ok": True, "accounts": list_account_snapshots(root=root, client_factory=client_factory)}


def _find_reusable_task(store: TaskStore, title: str, account: str, role: str = "") -> dict:
    fallback = {}
    for rec in reversed(store.list_tasks()):
        if rec.get("status") != "ACTIVE" or (account and rec.get("account") != account):
            continue
        if int(rec.get("steer_count") or 0) >= int(rec.get("max_steers") or DEFAULT_MAX_STEERS):
            continue
        rank = task_title_match_rank(rec, title, role=role)
        if rank == 2:
            return rec
        if rank == 1 and not fallback:
            fallback = rec
    return fallback


def _create_remote_lease(client, state_dir, spec: dict) -> dict:
    wake_st, wake_doc = client.wake_supervisor()
    if wake_st >= 400 or not wake_doc.get("ok"):
        code, msg = _extract_error(wake_doc, "ERR_SUPERVISOR_OFFLINE")
        raise TaskError(code, msg, 1)
    container_files, stage_dir = stage_upload_files(state_dir, spec["request_id"], spec["upload_paths"])
    try:
        cr_st, cr_doc = client.create_lease(
            spec["model"],
            spec["prompt"],
            title=spec["title"],
            request_id=spec["request_id"],
            idle_timeout_sec=spec["idle_sec"],
            files=container_files or None,
        )
    finally:
        cleanup_staged_uploads(stage_dir)
    if cr_st >= 400 or not cr_doc.get("ok"):
        code, msg = _extract_error(cr_doc, "ERR_LEASE_CREATE_FAILED")
        raise TaskError(code, msg, 1)
    return cr_doc


def _try_reuse_session(store: TaskStore, opts: dict, title: str, client_factory: Callable) -> dict:
    if not opts.get("reuse") or not title:
        return {}
    reusable = _find_reusable_task(
        store,
        title,
        str(opts.get("account") or "").strip(),
        role=str(opts.get("role") or "").strip().lower(),
    )
    if not reusable:
        return {}
    try:
        sent = cmd_send(
            store,
            reusable["task_id"],
            {"message": opts["prompt"], "model": opts["model"], "files": opts.get("files") or []},
            client_factory=client_factory,
        )
        return dict(sent, reused=True)
    except TaskError as exc:
        if exc.code in _REUSE_FALLBACK_ERROR_CODES:
            return {}
        raise


def _attach_task_policy_fields(fields: dict, role: str, opts: dict) -> None:
    if role:
        fields["role"] = role
    if opts.get("auto_release"):
        fields["auto_release"] = True
    if opts.get("keep_warm") or opts.get("pinned"):
        fields["keep_warm"] = True


def cmd_new(store: TaskStore, opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    prompt, model, max_steers, idle_sec = _validate_new_opts(opts)
    upload_paths = validate_upload_paths(opts.get("files"))
    title = str(opts.get("title") or "").strip()
    role = str(opts.get("role") or "").strip().lower()
    reuse_opts = {"reuse": opts.get("reuse"), "account": opts.get("account"), "role": role, "prompt": prompt, "model": model, "files": opts.get("files")}
    reused = _try_reuse_session(store, reuse_opts, title, client_factory)
    if reused:
        return reused
    route_opts = {"account": opts.get("account"), "auto": bool(opts.get("auto")), "model": model, "fallback": bool(opts.get("fallback"))}
    ctx, chosen_model = select_target_with_quota(root=store.root, opts=route_opts, client_factory=client_factory)
    fallback_from = model if chosen_model and chosen_model != model else ""
    model = chosen_model or model
    cr_doc = _create_remote_lease(
        client_factory(ctx.sock_path),
        ctx.state_dir,
        {"model": model, "prompt": prompt, "title": title, "idle_sec": idle_sec, "request_id": str(opts.get("request_id") or uuid.uuid4()), "upload_paths": upload_paths},
    )
    fields = {
        "account": ctx.name,
        "lease_id": str(cr_doc.get("lease_id") or ""),
        "chat_url": str(cr_doc.get("chat_url") or ""),
        "title": str(cr_doc.get("desired_title") or title),
        "requested_title": title,
        "model": str(cr_doc.get("model") or model),
        "status": "ACTIVE",
        "steer_count": 0,
        "max_steers": max_steers,
        "idle_timeout_sec": idle_sec,
    }
    _attach_task_policy_fields(fields, role, opts)
    record = store.create_task(fields)
    QuotaStore(root=store.root).record_dispatch(ctx.name, model)
    extra = {"fallback_from": fallback_from} if fallback_from else {}
    return dict(record, ok=True, **extra)


def normalize_chat_url(raw: str) -> str:
    val = str(raw or "").strip()
    if not val:
        raise TaskError("ERR_INVALID_CHAT_URL", "Chat URL or ID must not be empty", 2)
    if _CHAT_ID_RE.match(val):
        return f"{CANONICAL_APP_ORIGIN}/app/{val}"
    parsed = urllib.parse.urlsplit(val)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    match = _CHAT_PATH_RE.match(parsed.path)
    if origin != CANONICAL_APP_ORIGIN or not match:
        raise TaskError("ERR_INVALID_CHAT_URL", f"Expected canonical /app/<id> URL or chat_id, got {val!r}", 2)
    return f"{CANONICAL_APP_ORIGIN}/app/{match.group(1)}"


def _validate_attach_opts(opts: dict) -> tuple:
    chat_url = normalize_chat_url(opts.get("chat_url") or "")
    max_steers = int(opts.get("max_steers") if opts.get("max_steers") is not None else DEFAULT_MAX_STEERS)
    if max_steers < 1:
        raise TaskError("ERR_INVALID_ARGS", "--max-steers must be >= 1", 2)
    idle_sec = parse_duration(opts.get("idle") or DEFAULT_IDLE_SPEC)
    return chat_url, max_steers, idle_sec


def _find_existing_task(store: TaskStore, account: str, lease_id: str, chat_url: str):
    for rec in store.list_tasks():
        if rec.get("account") != account or rec.get("status") != "ACTIVE":
            continue
        if rec.get("lease_id") == lease_id or rec.get("chat_url") == chat_url:
            return rec
    return None


def _relink_existing_lease(store: TaskStore, account: str, existing_lid: str, cfg: dict, client) -> dict:
    chat_url = cfg["chat_url"]
    live_st, live_doc = client.get_lease(existing_lid)
    lease = live_doc.get("lease") if (live_st == 200 and isinstance(live_doc.get("lease"), dict)) else {}
    latest_response = str(lease.get("latest_response") or "")
    lease_status = str(lease.get("status") or "")
    found = _find_existing_task(store, account, existing_lid, chat_url)
    if found is not None:
        return dict(found, latest_response=latest_response, lease_status=lease_status, already_leased=True, ok=True)
    record = store.create_task(
        {
            "account": account,
            "lease_id": existing_lid,
            "chat_url": chat_url,
            "title": str(lease.get("title") or ""),
            "model": str(lease.get("model") or "neon"),
            "status": "ACTIVE",
            "steer_count": 0,
            "max_steers": cfg["max_steers"],
            "idle_timeout_sec": cfg["idle_sec"],
        }
    )
    return dict(record, latest_response=latest_response, lease_status=lease_status, already_leased=True, ok=True)


def _persist_attached_task(store: TaskStore, account: str, att_doc: dict, cfg: dict) -> dict:
    fields = {
        "account": account,
        "lease_id": str(att_doc.get("lease_id") or ""),
        "chat_url": str(att_doc.get("chat_url") or cfg["chat_url"]),
        "title": str(att_doc.get("title") or ""),
        "model": "neon",
        "status": "ACTIVE",
        "steer_count": 0,
        "max_steers": cfg["max_steers"],
        "idle_timeout_sec": cfg["idle_sec"],
    }
    if cfg.get("auto_release"):
        fields["auto_release"] = True
    if cfg.get("keep_warm"):
        fields["keep_warm"] = True
    record = store.create_task(fields)
    return dict(
        record,
        latest_response=str(att_doc.get("latest_response") or ""),
        lease_status=str(att_doc.get("status") or ""),
        ok=True,
    )


def cmd_attach(store: TaskStore, opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    chat_url, max_steers, idle_sec = _validate_attach_opts(opts)
    ctx = select_target(
        root=store.root,
        account=str(opts.get("account") or "").strip(),
        auto=False,
        client_factory=client_factory,
    )
    client = client_factory(ctx.sock_path)
    wake_st, wake_doc = client.wake_supervisor()
    if wake_st >= 400 or not wake_doc.get("ok"):
        code, msg = _extract_error(wake_doc, "ERR_SUPERVISOR_OFFLINE")
        raise TaskError(code, msg, 1)
    request_id = str(opts.get("request_id") or uuid.uuid4())
    att_st, att_doc = client.attach_lease(chat_url, idle_timeout_sec=idle_sec, request_id=request_id)
    err = att_doc.get("error") if isinstance(att_doc.get("error"), dict) else {}
    cfg = {
        "chat_url": chat_url,
        "max_steers": max_steers,
        "idle_sec": idle_sec,
        "auto_release": bool(opts.get("auto_release")),
        "keep_warm": bool(opts.get("keep_warm") or opts.get("pinned")),
    }
    if att_st == 409 and err.get("code") == "ERR_ALREADY_LEASED" and err.get("existing_lease_id"):
        return _relink_existing_lease(store, ctx.name, str(err["existing_lease_id"]), cfg, client)
    if att_st >= 400 or not att_doc.get("ok"):
        code, msg = _extract_error(att_doc, "ERR_ATTACH_FAILED")
        raise TaskError(code, msg, 1)
    return _persist_attached_task(store, ctx.name, att_doc, cfg)


def _overlay_live_lease(rec: dict, live_by_lease: dict) -> dict:
    out = dict(rec)
    meta = live_by_lease.get((out.get("account", ""), out.get("lease_id", "")))
    if not isinstance(meta, dict):
        return out
    out["turn_seq"] = max(int(out.get("turn_seq") or 0), int(meta.get("turn_seq") or 0))
    out["is_generating"] = bool(meta.get("is_generating"))
    out["lease_status"] = str(meta.get("status") or "")
    out["has_pending_card"] = bool(meta.get("has_pending_card"))
    out["approvals"] = int(meta.get("approvals") or 0)
    return out


def cmd_ls(
    store: TaskStore,
    account: str = "",
    show_all: bool = False,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    acct_filter = str(account or "").strip()
    initial = store.list_tasks()
    if acct_filter:
        initial = [t for t in initial if t.get("account") == acct_filter]
    live_by_lease = reconcile_active_accounts(store, initial, client_factory) or {}
    tasks = store.list_tasks()
    if acct_filter:
        tasks = [t for t in tasks if t.get("account") == acct_filter]
    if not show_all:
        tasks = [t for t in tasks if t.get("status") == "ACTIVE"]
    enriched = [_overlay_live_lease(t, live_by_lease) for t in tasks]
    return {"ok": True, "tasks": enriched}


# Anomaly and card_skipped correlation live in task.anomalies (re-exported above).


def _truncate_response(text: str, full: bool, max_chars: int = LATEST_RESPONSE_PREVIEW_CHARS) -> tuple:
    limit = max(1, int(max_chars or LATEST_RESPONSE_PREVIEW_CHARS))
    if full or len(text) <= limit:
        return text, False
    return text[:limit], True


def _require_task(store: TaskStore, task_id: str) -> tuple:
    tid = str(task_id or "").strip()
    record = store.get_task(tid)
    if not record:
        raise TaskError("ERR_UNKNOWN_TASK", f"Unknown task {tid!r}", 2)
    return tid, record


def _copy_lease_identity(item: dict, lease: dict, status: str) -> str:
    if lease.get("chat_url"):
        item["chat_url"] = merge_chat_url(item.get("chat_url", ""), str(lease["chat_url"]))
    if lease.get("title"):
        item["title"] = str(lease["title"])
    if lease.get("model"):
        item["model"] = str(lease["model"])
    norm_status = str(status or "").strip().upper()
    if norm_status:
        item["lease_status"] = norm_status
    return norm_status


def _apply_lease_update(item: dict, lease: dict, status: str, halt_reason: str) -> None:
    norm_status = _copy_lease_identity(item, lease, status)
    live_turn = int(lease.get("turn_seq") or 0)
    if live_turn > int(item.get("turn_seq") or 0):
        item["turn_seq"] = live_turn
        item["turn_completed_at"] = ""
        item["last_activity_at"] = utc_now_iso()
    is_busy = bool(lease.get("is_generating") or lease.get("has_pending_card") or int(lease.get("active_streams") or 0) > 0)
    if norm_status == "TURN_COMPLETED":
        if not is_busy and not item.get("turn_completed_at"):
            item["turn_completed_at"] = str(lease.get("turn_completed_at") or utc_now_iso())
        return
    if norm_status == "HALTED":
        item["status"] = "HALTED"
        item["halt_reason"] = halt_reason
        return
    item["turn_completed_at"] = ""
    item["last_activity_at"] = utc_now_iso()


def _raise_read_error(store: TaskStore, record: dict, ctx, resp: tuple) -> None:
    st, doc = resp
    tid = str(record.get("task_id") or "")
    if st == 404:
        updated = store.update_task(tid, lambda item: item.__setitem__("status", "RELEASED")) or record
        chat_url = updated.get("chat_url", "")
        raise TaskError(
            "ERR_LEASE_NOT_FOUND",
            f"Lease {record['lease_id']} missing; re-attach via gtask attach {chat_url}",
            1,
            extra={"task_id": tid, "chat_url": chat_url},
        )
    code, msg = _extract_error(doc, "ERR_LEASE_READ_FAILED")
    if code in ("ERR_AUTH_REQUIRED", "ERR_CAPTCHA_HALT"):
        reason = "AUTH_REQUIRED" if code == "ERR_AUTH_REQUIRED" else "CAPTCHA_HALT"
        store.update_task(tid, lambda item: item.update({"status": "HALTED", "halt_reason": reason}))
    raise TaskError(code, msg, 1, extra={"vnc_port": ctx.vnc_port, "chat_url": record.get("chat_url", "")})


def _resolve_halt_state(raw_status: str, anomaly: dict, lease_halt_reason: str = "") -> tuple:
    halt_reason = ""
    if raw_status in _HALT_LEASE_STATUSES:
        halt_reason = raw_status
    elif anomaly:
        halt_reason = anomaly["reason"]
    elif raw_status == "HALTED" and lease_halt_reason:
        halt_reason = lease_halt_reason
    return ("HALTED" if halt_reason else raw_status), halt_reason


def _str_val(d: dict, key: str, default: str = "") -> str:
    return str(d.get(key) or default)


def _int_val(d: dict, key: str, default: int = 0) -> int:
    return int(d.get(key) or default)


def _build_read_payload(updated: dict, lease: dict, ctx, read_opts: dict, anomaly: dict) -> dict:
    raw_status = _str_val(lease, "status", _str_val(updated, "status", "ACTIVE"))
    raw_halt = _str_val(lease, "halt_reason", _str_val(updated, "halt_reason")).strip()
    eff_status, halt_reason = _resolve_halt_state(raw_status, anomaly, raw_halt)
    preview, truncated = _truncate_response(
        _str_val(lease, "latest_response"),
        bool(read_opts.get("full")),
        _int_val(read_opts, "max_chars", LATEST_RESPONSE_PREVIEW_CHARS),
    )
    return {
        "ok": True,
        "task_id": _str_val(updated, "task_id"),
        "account": ctx.name,
        "lease_id": _str_val(updated, "lease_id"),
        "chat_url": _str_val(updated, "chat_url"),
        "title": _str_val(updated, "title"),
        "model": _str_val(updated, "model"),
        "status": eff_status,
        "turn_seq": _int_val(lease, "turn_seq"),
        "approvals": _int_val(lease, "approvals"),
        "is_generating": bool(lease.get("is_generating")),
        "has_pending_card": bool(lease.get("has_pending_card")),
        "active_streams": _int_val(lease, "active_streams"),
        "turn_completed_at": _str_val(updated, "turn_completed_at"),
        "latest_response": preview,
        "truncated": truncated,
        "vnc_port": ctx.vnc_port,
        "anomaly": anomaly or None,
        "halt_reason": halt_reason,
    }


def cmd_read(
    store: TaskStore,
    task_id: str,
    full: bool = False,
    client_factory: Callable = UnixLeaseClient,
    max_chars: int = LATEST_RESPONSE_PREVIEW_CHARS,
) -> dict:
    tid, record = _require_task(store, task_id)
    ctx = load_account(record["account"], root=store.root)
    st, doc = client_factory(ctx.sock_path).get_lease(record["lease_id"])
    if st >= 400 or not doc.get("ok"):
        _raise_read_error(store, record, ctx, (st, doc))
    lease = doc.get("lease") if isinstance(doc.get("lease"), dict) else {}
    chat_url = str(lease.get("chat_url") or record.get("chat_url") or "")
    anomaly = _find_halt_anomaly(
        ctx,
        chat_url,
        lease=lease,
        task_created_at=record.get("created_at"),
    )
    eff_status, halt_reason = _resolve_halt_state(
        str(lease.get("status") or record.get("status") or "ACTIVE"),
        anomaly,
        str(lease.get("halt_reason") or record.get("halt_reason") or "").strip(),
    )
    updated = store.update_task(tid, lambda item: _apply_lease_update(item, lease, eff_status, halt_reason)) or record
    return _build_read_payload(updated, lease, ctx, {"full": full, "max_chars": max_chars}, anomaly)


def _validate_send_opts(opts: dict) -> tuple:
    prompt = str(opts.get("message") or opts.get("prompt") or "").strip()
    if not prompt:
        raise TaskError("ERR_INVALID_ARGS", "Message must not be empty", 2)
    raw_model = str(opts.get("model") or "").strip().lower()
    if raw_model and raw_model not in VALID_MODELS:
        allowed = ", ".join(VALID_MODELS)
        raise TaskError("ERR_INVALID_ARGS", f"Invalid model {raw_model!r} (expected {allowed})", 2)
    title = str(opts.get("title") or "").strip()
    interrupt = bool(opts.get("interrupt"))
    return prompt, raw_model, interrupt, title


def _check_steer_budget(record: dict) -> tuple:
    steer_count = int(record.get("steer_count") or 0)
    max_steers = int(record.get("max_steers") or DEFAULT_MAX_STEERS)
    if steer_count >= max_steers:
        chat_url = str(record.get("chat_url") or "")
        raise TaskError(
            "ERR_STEER_BUDGET_EXCEEDED",
            f"Steer budget exceeded ({steer_count}/{max_steers}) for {chat_url}",
            3,
            extra={
                "task_id": str(record.get("task_id") or ""),
                "steer_count": steer_count,
                "max_steers": max_steers,
                "chat_url": chat_url,
            },
        )
    return steer_count, max_steers


def _raise_send_error(store: TaskStore, record: dict, ctx, resp: tuple) -> None:
    st, doc = resp
    tid = str(record.get("task_id") or "")
    if st == 404:
        updated = store.update_task(tid, lambda item: item.__setitem__("status", "RELEASED")) or record
        chat_url = str(updated.get("chat_url") or "")
        raise TaskError(
            "ERR_LEASE_NOT_FOUND",
            f"Lease {record['lease_id']} missing; re-attach via gtask attach {chat_url}",
            1,
            extra={"task_id": tid, "chat_url": chat_url, "vnc_port": ctx.vnc_port},
        )
    code, msg = _extract_error(doc, "ERR_LEASE_SEND_FAILED")
    raise TaskError(
        code,
        msg,
        1,
        extra={"task_id": tid, "chat_url": str(record.get("chat_url") or ""), "vnc_port": ctx.vnc_port},
    )


def _apply_send_metadata(item: dict, doc: dict, model: str, title: str) -> None:
    item["steer_count"] = int(item.get("steer_count") or 0) + 1
    item["status"] = "ACTIVE"
    item["lease_status"] = "ACTIVE"
    item["turn_completed_at"] = ""
    item["last_activity_at"] = utc_now_iso()
    if doc.get("turn_seq"):
        item["turn_seq"] = max(int(item.get("turn_seq") or 0), int(doc.get("turn_seq") or 0))
    if doc.get("chat_url"):
        item["chat_url"] = merge_chat_url(item.get("chat_url", ""), str(doc["chat_url"]))
    if model:
        item["model"] = str(doc.get("model") or model)
    if title:
        item["title"] = str(doc.get("desired_title") or title)


def _build_send_payload(updated: dict, ctx, doc: dict) -> dict:
    return {
        "ok": True,
        "task_id": str(updated.get("task_id") or ""),
        "account": ctx.name,
        "lease_id": str(updated.get("lease_id") or ""),
        "chat_url": str(updated.get("chat_url") or ""),
        "title": str(updated.get("title") or ""),
        "model": str(updated.get("model") or ""),
        "turn_seq": int(doc.get("turn_seq") or 0),
        "steer_count": int(updated.get("steer_count") or 0),
        "max_steers": int(updated.get("max_steers") or DEFAULT_MAX_STEERS),
        "status": str(updated.get("status") or "ACTIVE"),
    }


def cmd_send(
    store: TaskStore,
    task_id: str,
    opts: dict,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    tid, record = _require_task(store, task_id)
    prompt, model, interrupt, title = _validate_send_opts(opts)
    upload_paths = validate_upload_paths(opts.get("files"))
    _check_steer_budget(record)
    ctx = load_account(record["account"], root=store.root)
    request_id = str(opts.get("request_id") or uuid.uuid4())
    container_files, stage_dir = stage_upload_files(ctx.state_dir, request_id, upload_paths)
    try:
        st, doc = client_factory(ctx.sock_path).send_turn(
            record["lease_id"],
            prompt,
            model=model or None,
            interrupt=interrupt,
            title=title,
            request_id=request_id,
            files=container_files or None,
        )
    finally:
        cleanup_staged_uploads(stage_dir)
    if st >= 400 or not doc.get("ok"):
        _raise_send_error(store, record, ctx, (st, doc))
    updated = store.update_task(tid, lambda item: _apply_send_metadata(item, doc, model, title)) or record
    QuotaStore(root=store.root).record_dispatch(ctx.name, str(updated.get("model") or model or "neon"))
    return _build_send_payload(updated, ctx, doc)


def cmd_stop(
    store: TaskStore,
    task_id: str,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    tid, record = _require_task(store, task_id)
    ctx = load_account(record["account"], root=store.root)
    st, doc = client_factory(ctx.sock_path).stop_turn(record["lease_id"])
    if st >= 400 or not doc.get("ok"):
        code, msg = _extract_error(doc, "ERR_LEASE_STOP_FAILED")
        raise TaskError(code, msg, 1, extra={"task_id": tid, "chat_url": str(record.get("chat_url") or "")})
    store.update_task(tid, lambda item: item.__setitem__("last_activity_at", utc_now_iso()))
    return {
        "ok": True,
        "task_id": tid,
        "account": ctx.name,
        "lease_id": str(record["lease_id"]),
        "chat_url": str(record.get("chat_url") or ""),
        "stopped": bool(doc.get("stopped", True)),
        "status": str(record.get("status") or "ACTIVE"),
    }


def cmd_wait(
    store: TaskStore,
    task_ids: list,
    timeout_spec: str = DEFAULT_WAIT_TIMEOUT,
    wait_opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    return wait_for_tasks(
        store,
        task_ids,
        read_fn=lambda s, tid: cmd_read(s, tid, full=False, client_factory=client_factory),
        timeout_spec=timeout_spec,
        opts=wait_opts,
    )


def _purge_released_chat_history(store: TaskStore, ctx: object, chat_url: str, purge_opts: dict) -> dict:
    from history.client import HistoryClient, HistoryError, extract_chat_id_from_url
    from history.runner import run_delete
    from history.store import HistoryStore

    chat_id = extract_chat_id_from_url(str(chat_url or ""))
    if not chat_id:
        return {"ok": True, "mode": "skipped", "reason": "no_chat_id", "chat_id": ""}
    h_factory = purge_opts.get("history_client_factory")
    h_client = (
        h_factory(ctx.sock_path, ctx.status_file, store.tasks_path)
        if h_factory is not None
        else HistoryClient(ctx.sock_path, status_file=ctx.status_file, tasks_file=store.tasks_path)
    )
    opts = {
        "ids": chat_id,
        "execute": bool(purge_opts.get("execute")),
        "include_pinned": False,
        "delay_range": str(purge_opts.get("delay_range") or "0,0"),
    }
    try:
        report = run_delete(h_client, HistoryStore(ctx.history_dir), opts)
    except HistoryError as exc:
        raise TaskError(exc.code, exc.message, 1) from exc
    return dict(report, chat_id=chat_id)


def cmd_rm(
    store: TaskStore,
    task_id: str,
    keep_record: bool = False,
    client_factory: Callable = UnixLeaseClient,
    purge_opts: Optional[dict] = None,
) -> dict:
    _ = keep_record
    tid = str(task_id or "").strip()
    record = store.get_task(tid)
    if not record:
        raise TaskError("ERR_UNKNOWN_TASK", f"Unknown task {tid!r}", 2)
    ctx = load_account(record["account"], root=store.root)
    client = client_factory(ctx.sock_path)
    st, doc = client.release_lease(record["lease_id"])
    if st not in (200, 404) and not doc.get("ok"):
        code, msg = _extract_error(doc, "ERR_LEASE_RELEASE_FAILED")
        raise TaskError(code, msg, 1)

    def _mark_released(item: dict) -> None:
        item["status"] = "RELEASED"
        if isinstance(doc, dict) and doc.get("chat_url"):
            item["chat_url"] = merge_chat_url(item.get("chat_url", ""), str(doc["chat_url"]))

    updated = store.update_task(tid, _mark_released) or dict(record, status="RELEASED")
    result = dict(updated, ok=True)
    if isinstance(purge_opts, dict) and purge_opts.get("enabled"):
        result["history_purge"] = _purge_released_chat_history(store, ctx, updated.get("chat_url", ""), purge_opts)
    return result


DEFAULT_EXPORT_LOCK_WAIT_SEC = 15.0


def cmd_export(
    store: TaskStore,
    task_id: str,
    opts: Optional[dict] = None,
    history_client_factory: Optional[Callable] = None,
) -> dict:
    from history.client import HistoryClient, HistoryError, extract_chat_id_from_url
    from history.runner import run_export
    from history.store import HistoryStore

    cfg_opts = opts if isinstance(opts, dict) else {}
    tid = str(task_id or "").strip()
    record = store.get_task(tid)
    if not record:
        raise TaskError("ERR_UNKNOWN_TASK", f"Unknown task {tid!r}", 2)
    chat_url = str(record.get("chat_url") or "")
    chat_id = extract_chat_id_from_url(chat_url)
    if not chat_id:
        raise TaskError("ERR_NO_CHAT_ID", f"Task {tid!r} has no canonical /app/<id> chat_url to export", 1)
    ctx = load_account(record["account"], root=store.root)
    h_client = (
        history_client_factory(ctx.sock_path, ctx.status_file, store.tasks_path)
        if history_client_factory is not None
        else HistoryClient(ctx.sock_path, status_file=ctx.status_file, tasks_file=store.tasks_path)
    )
    raw_lock_wait = cfg_opts.get("lock_wait_sec")
    lock_wait_sec = DEFAULT_EXPORT_LOCK_WAIT_SEC if raw_lock_wait is None else max(0.0, float(raw_lock_wait))
    export_opts = {
        "ids": chat_id,
        "force": bool(cfg_opts.get("force")),
        "include_thoughts_md": bool(cfg_opts.get("include_thoughts")),
        "delay_range": str(cfg_opts.get("delay_range") or "0.2,0.5"),
        "lock_wait_sec": lock_wait_sec,
        "progress": False,
    }
    try:
        report = run_export(h_client, HistoryStore(ctx.history_dir), export_opts)
    except HistoryError as exc:
        raise TaskError(exc.code, exc.message, 1) from exc
    exported = list(report.get("exported") or [])
    skipped = list(report.get("skipped") or [])
    failed = list(report.get("failed") or [])
    return {
        "ok": bool(report.get("ok")) and not failed,
        "task_id": tid,
        "account": record["account"],
        "chat_url": chat_url,
        "exported": exported,
        "skipped": skipped,
        "failed": failed,
        "aborted_reason": report.get("aborted_reason"),
    }


# cmd_prune, wait_for_tasks, and reconcile_active_accounts live in task.lifecycle (re-exported above).
