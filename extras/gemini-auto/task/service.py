import datetime
import json
import pathlib
import re
import time
import urllib.parse
import uuid
from typing import Callable

from account_ctx import AccountError, list_accounts, load_account
from app.diag_store import DIAG_FILENAME, extract_chat_id
from swarm.lease_client import UnixLeaseClient
from task.quota import QuotaStore
from task.router import list_account_snapshots, select_target, select_target_with_quota
from task.store import TaskError, TaskStore, parse_duration, utc_now_iso
from task.uploads import cleanup_staged_uploads, stage_upload_files, validate_upload_paths

VALID_MODELS = ("helium", "neon", "carbon")
DEFAULT_MAX_STEERS = 5
DEFAULT_IDLE_SPEC = "2h"
CANONICAL_APP_ORIGIN = "https://gemini.google.com"
_CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CHAT_PATH_RE = re.compile(r"^/app/([A-Za-z0-9_-]+)/?$")
LATEST_RESPONSE_PREVIEW_CHARS = 500
_HALT_LEASE_STATUSES = {"AUTH_REQUIRED", "CAPTCHA_HALT", "TAB_CLOSED"}
_SANDBOX_HALT_KINDS = {
    "captcha_breaker_halt": "captcha_challenge",
    "captcha_challenge": "captcha_challenge",
    "auth_required": "auth_required",
    "stale_auth_tab_closed": "auth_required",
}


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


def _find_reusable_task(store: TaskStore, title: str, account: str) -> dict:
    if not title:
        return {}
    for rec in reversed(store.list_tasks()):
        if rec.get("status") != "ACTIVE":
            continue
        if account and rec.get("account") != account:
            continue
        raw_t = str(rec.get("title") or "").removesuffix(" - Google Gemini").strip()
        if raw_t == title and int(rec.get("steer_count") or 0) < int(rec.get("max_steers") or DEFAULT_MAX_STEERS):
            return rec
    return {}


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
    reusable = _find_reusable_task(store, title, str(opts.get("account") or "").strip())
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
    except TaskError:
        return {}


def cmd_new(store: TaskStore, opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    prompt, model, max_steers, idle_sec = _validate_new_opts(opts)
    upload_paths = validate_upload_paths(opts.get("files"))
    title = str(opts.get("title") or "").strip()
    reused = _try_reuse_session(store, {"reuse": opts.get("reuse"), "account": opts.get("account"), "prompt": prompt, "model": model, "files": opts.get("files")}, title, client_factory)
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
    record = store.create_task(
        {
            "account": ctx.name,
            "lease_id": str(cr_doc.get("lease_id") or ""),
            "chat_url": str(cr_doc.get("chat_url") or ""),
            "title": str(cr_doc.get("desired_title") or title),
            "model": str(cr_doc.get("model") or model),
            "status": "ACTIVE",
            "steer_count": 0,
            "max_steers": max_steers,
            "idle_timeout_sec": idle_sec,
        }
    )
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
    record = store.create_task(
        {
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
    )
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
    cfg = {"chat_url": chat_url, "max_steers": max_steers, "idle_sec": idle_sec}
    if att_st == 409 and err.get("code") == "ERR_ALREADY_LEASED" and err.get("existing_lease_id"):
        return _relink_existing_lease(store, ctx.name, str(err["existing_lease_id"]), cfg, client)
    if att_st >= 400 or not att_doc.get("ok"):
        code, msg = _extract_error(att_doc, "ERR_ATTACH_FAILED")
        raise TaskError(code, msg, 1)
    return _persist_attached_task(store, ctx.name, att_doc, cfg)


def _reconcile_active_accounts(store: TaskStore, tasks: list, client_factory: Callable) -> None:
    active_accounts = sorted({t.get("account") for t in tasks if t.get("status") == "ACTIVE" and t.get("account")})
    for acct_name in active_accounts:
        try:
            ctx = load_account(acct_name, root=store.root)
        except AccountError:
            continue
        st, doc = client_factory(ctx.sock_path).list_leases()
        if st != 200 or not doc.get("ok"):
            continue
        live_ids = {
            str(item.get("lease_id"))
            for item in (doc.get("leases") or [])
            if isinstance(item, dict) and item.get("lease_id")
        }
        store.reconcile_account(acct_name, live_ids)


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
    _reconcile_active_accounts(store, initial, client_factory)
    tasks = store.list_tasks()
    if acct_filter:
        tasks = [t for t in tasks if t.get("account") == acct_filter]
    if not show_all:
        tasks = [t for t in tasks if t.get("status") == "ACTIVE"]
    return {"ok": True, "tasks": tasks}


def _read_jsonl_tail(path: pathlib.Path, max_lines: int = 200) -> list:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _row_matches_chat(row: dict, chat_id: str) -> bool:
    if not chat_id:
        return False
    row_cid = str(row.get("chat_id") or "")
    if row_cid == chat_id:
        return True
    return extract_chat_id(str(row.get("url") or "")) == chat_id


def _match_anomaly_row(row: dict, chat_id: str) -> dict:
    kind = str(row.get("kind") or "").lower()
    reason = str(row.get("reason") or "").lower()
    if kind == "card_skipped" and "button_disabled" in reason and _row_matches_chat(row, chat_id):
        return {
            "kind": "card_skipped",
            "reason": "card_skipped (button_disabled)",
            "chat_id": chat_id,
            "ts": str(row.get("ts") or ""),
        }
    if kind in _SANDBOX_HALT_KINDS:
        if not chat_id or not (row.get("chat_id") or row.get("url")) or _row_matches_chat(row, chat_id):
            return {
                "kind": _SANDBOX_HALT_KINDS[kind],
                "reason": _SANDBOX_HALT_KINDS[kind],
                "chat_id": chat_id,
                "ts": str(row.get("ts") or ""),
            }
    return {}


def _latest_approval_epoch(ctx, chat_id: str) -> float:
    best = 0.0
    for row in _read_jsonl_tail(ctx.events_file):
        if str(row.get("kind") or "").lower() != "auto_approved":
            continue
        if not _row_matches_chat(row, chat_id):
            continue
        ep = float(row.get("epoch") or 0.0)
        if ep > best:
            best = ep
    return best


def _card_skip_is_transient(row: dict, approved_epoch: float, lease: dict) -> bool:
    skip_epoch = float(row.get("epoch") or 0.0)
    if approved_epoch > 0.0 and (skip_epoch <= 0.0 or approved_epoch >= skip_epoch):
        return True
    has_card = bool(lease.get("has_pending_card"))
    if str(lease.get("status") or "") == "TURN_COMPLETED" and not has_card:
        return True
    if skip_epoch > 0.0 and not has_card and (time.time() - skip_epoch) < 3.0:
        return True
    return False


def _find_halt_anomaly(ctx, chat_url: str, lease=None) -> dict:
    chat_id = extract_chat_id(chat_url)
    approved_epoch = _latest_approval_epoch(ctx, chat_id)
    lease_info = lease if isinstance(lease, dict) else {}
    for path in (ctx.state_dir / DIAG_FILENAME, ctx.events_file):
        for row in reversed(_read_jsonl_tail(path)):
            hit = _match_anomaly_row(row, chat_id)
            if not hit:
                continue
            if hit["kind"] == "card_skipped" and _card_skip_is_transient(row, approved_epoch, lease_info):
                continue
            return hit
    return {}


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


def _apply_lease_update(item: dict, lease: dict, status: str, halt_reason: str) -> None:
    if lease.get("chat_url"):
        item["chat_url"] = str(lease["chat_url"])
    if lease.get("title"):
        item["title"] = str(lease["title"])
    if lease.get("model"):
        item["model"] = str(lease["model"])
    item["last_activity_at"] = utc_now_iso()
    if status == "HALTED":
        item["status"] = "HALTED"
        item["halt_reason"] = halt_reason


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


def _resolve_halt_state(raw_status: str, anomaly: dict) -> tuple:
    halt_reason = ""
    if raw_status in _HALT_LEASE_STATUSES:
        halt_reason = raw_status
    elif anomaly:
        halt_reason = anomaly["reason"]
    return ("HALTED" if halt_reason else raw_status), halt_reason


def _build_read_payload(updated: dict, lease: dict, ctx, read_opts: dict, anomaly: dict) -> dict:
    eff_status, halt_reason = _resolve_halt_state(
        str(lease.get("status") or updated.get("status") or "ACTIVE"),
        anomaly,
    )
    preview, truncated = _truncate_response(
        str(lease.get("latest_response") or ""),
        bool(read_opts.get("full")),
        int(read_opts.get("max_chars") or LATEST_RESPONSE_PREVIEW_CHARS),
    )
    return {
        "ok": True,
        "task_id": str(updated.get("task_id") or ""),
        "account": ctx.name,
        "lease_id": str(updated.get("lease_id") or ""),
        "chat_url": str(updated.get("chat_url") or ""),
        "title": str(updated.get("title") or ""),
        "model": str(updated.get("model") or ""),
        "status": eff_status,
        "turn_seq": int(lease.get("turn_seq") or 0),
        "approvals": int(lease.get("approvals") or 0),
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
    anomaly = _find_halt_anomaly(ctx, chat_url, lease=lease)
    eff_status, halt_reason = _resolve_halt_state(
        str(lease.get("status") or record.get("status") or "ACTIVE"),
        anomaly,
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
    item["last_activity_at"] = utc_now_iso()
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


_TERMINAL_WAIT_STATUSES = {"TURN_COMPLETED", "HALTED"}
DEFAULT_WAIT_TIMEOUT = "10m"
DEFAULT_WAIT_POLL_SEC = 0.25


def _poll_wait_once(store: TaskStore, task_ids: list, client_factory: Callable) -> list:
    return [cmd_read(store, tid, full=False, client_factory=client_factory) for tid in task_ids]


def _wait_is_done(snapshots: list, wait_any: bool) -> bool:
    flags = [s.get("status") in _TERMINAL_WAIT_STATUSES for s in snapshots]
    return any(flags) if wait_any else all(flags)


def _wait_backoff(poll_sec: float, remaining: float, timeout_sec: int) -> float:
    time.sleep(min(poll_sec, remaining))
    return min(5.0, poll_sec * 1.5) if timeout_sec > 5 else poll_sec


def _format_halt_summary(halted: list) -> str:
    parts = [
        f"{s['task_id']}({s['halt_reason']} vnc_port={s['vnc_port']} url={s['chat_url']})"
        for s in halted
    ]
    return "Task session halted: " + ", ".join(parts)


def cmd_wait(
    store: TaskStore,
    task_ids: list,
    timeout_spec: str = DEFAULT_WAIT_TIMEOUT,
    wait_any: bool = False,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    ids = [str(t or "").strip() for t in task_ids if str(t or "").strip()]
    if not ids:
        raise TaskError("ERR_INVALID_ARGS", "At least one task_id is required", 2)
    timeout_sec = parse_duration(timeout_spec or DEFAULT_WAIT_TIMEOUT)
    deadline = time.monotonic() + timeout_sec
    poll_sec = DEFAULT_WAIT_POLL_SEC if timeout_sec <= 5 else 1.0
    snapshots = []
    while True:
        snapshots = _poll_wait_once(store, ids, client_factory)
        if _wait_is_done(snapshots, wait_any):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TaskError(
                "ERR_WAIT_TIMEOUT",
                f"Timed out after {timeout_spec} waiting for {', '.join(ids)}",
                1,
                extra={"sessions": snapshots},
            )
        poll_sec = _wait_backoff(poll_sec, remaining, timeout_sec)
    halted = [s for s in snapshots if s.get("status") == "HALTED"]
    if halted:
        raise TaskError(
            "ERR_TASK_HALTED",
            _format_halt_summary(halted),
            1,
            extra={"sessions": snapshots},
        )
    return {"ok": True, "outcome": "COMPLETED", "sessions": snapshots}


def cmd_rm(
    store: TaskStore,
    task_id: str,
    keep_record: bool = False,
    client_factory: Callable = UnixLeaseClient,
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

    updated = store.update_task(tid, _mark_released) or dict(record, status="RELEASED")
    return dict(updated, ok=True)


def _parse_iso_ts(raw) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _is_idle_completed(lease: dict, task: dict, override_sec: int, now_ts: float) -> bool:
    if str(lease.get("status") or "") != "TURN_COMPLETED":
        return False
    if lease.get("is_generating") or lease.get("has_pending_card"):
        return False
    if int(lease.get("active_streams") or 0) > 0:
        return False
    threshold = override_sec or int(task.get("idle_timeout_sec") or lease.get("idle_timeout_sec") or parse_duration(DEFAULT_IDLE_SPEC))
    last_ts = _parse_iso_ts(lease.get("last_activity_at")) or _parse_iso_ts(task.get("last_activity_at")) or _parse_iso_ts(task.get("updated_at"))
    if last_ts <= 0.0:
        return False
    return (now_ts - last_ts) >= threshold


def _active_tasks_by_lease(store: TaskStore, acct_name: str) -> dict:
    return {
        str(t["lease_id"]): t
        for t in store.list_tasks()
        if t.get("account") == acct_name and t.get("status") == "ACTIVE" and t.get("lease_id")
    }


def _release_one_idle(store: TaskStore, acct_name: str, client, lease: dict, task: dict):
    lid = str(lease["lease_id"])
    rel_st, rel_doc = client.release_lease(lid)
    if rel_st not in (200, 404) and not rel_doc.get("ok"):
        return None
    tid = str(task.get("task_id") or "")
    if tid:
        store.update_task(tid, lambda item: item.__setitem__("status", "RELEASED"))
    return {
        "account": acct_name,
        "lease_id": lid,
        "task_id": tid or lid,
        "chat_url": str(task.get("chat_url") or lease.get("chat_url") or ""),
    }


def _prune_account(store: TaskStore, acct, override_sec: int, client_factory: Callable) -> list:
    client = client_factory(acct.sock_path)
    st, doc = client.list_leases()
    if st != 200 or not doc.get("ok"):
        return []
    tasks_by_lease = _active_tasks_by_lease(store, acct.name)
    now_ts = time.time()
    reclaimed = []
    for lease in (doc.get("leases") or []):
        if not isinstance(lease, dict) or not lease.get("lease_id"):
            continue
        task = tasks_by_lease.get(str(lease["lease_id"])) or {}
        if not _is_idle_completed(lease, task, override_sec, now_ts):
            continue
        entry = _release_one_idle(store, acct.name, client, lease, task)
        if entry:
            reclaimed.append(entry)
    return reclaimed


def cmd_prune(
    store: TaskStore,
    idle_spec: str = "",
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    override_sec = parse_duration(idle_spec) if str(idle_spec or "").strip() else 0
    reclaimed = []
    for acct in list_accounts(root=store.root):
        reclaimed.extend(_prune_account(store, acct, override_sec, client_factory))
    return {
        "ok": True,
        "reclaimed_count": len(reclaimed),
        "reclaimed_ids": [r["task_id"] for r in reclaimed],
        "reclaimed": reclaimed,
    }
