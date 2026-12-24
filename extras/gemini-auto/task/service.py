import uuid
from typing import Callable

from account_ctx import AccountError, load_account
from swarm.lease_client import UnixLeaseClient
from task.router import list_account_snapshots, select_target
from task.store import TaskError, TaskStore, parse_duration

VALID_DIFFICULTIES = ("simple", "standard", "hard")
DEFAULT_MAX_STEERS = 5
DEFAULT_IDLE_SPEC = "2h"


def _extract_error(doc: dict, fallback_code: str) -> tuple:
    err = doc.get("error") if isinstance(doc.get("error"), dict) else {}
    code = str(err.get("code") or fallback_code)
    message = str(err.get("message") or code)
    return code, message


def _validate_new_opts(opts: dict) -> tuple:
    prompt = str(opts.get("prompt") or "").strip()
    if not prompt:
        raise TaskError("ERR_INVALID_ARGS", "Prompt must not be empty", 2)
    difficulty = str(opts.get("difficulty") or "standard").strip().lower()
    if difficulty not in VALID_DIFFICULTIES:
        allowed = ", ".join(VALID_DIFFICULTIES)
        raise TaskError("ERR_INVALID_ARGS", f"Invalid difficulty {difficulty!r} (expected {allowed})", 2)
    max_steers = int(opts.get("max_steers") if opts.get("max_steers") is not None else DEFAULT_MAX_STEERS)
    if max_steers < 1:
        raise TaskError("ERR_INVALID_ARGS", "--max-steers must be >= 1", 2)
    idle_sec = parse_duration(opts.get("idle") or DEFAULT_IDLE_SPEC)
    return prompt, difficulty, max_steers, idle_sec


def cmd_accounts(root=None, client_factory: Callable = UnixLeaseClient) -> dict:
    return {"ok": True, "accounts": list_account_snapshots(root=root, client_factory=client_factory)}


def cmd_new(store: TaskStore, opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    prompt, difficulty, max_steers, idle_sec = _validate_new_opts(opts)
    title = str(opts.get("title") or "").strip()
    ctx = select_target(
        root=store.root,
        account=str(opts.get("account") or "").strip(),
        auto=bool(opts.get("auto")),
        client_factory=client_factory,
    )
    client = client_factory(ctx.sock_path)
    wake_st, wake_doc = client.wake_supervisor()
    if wake_st >= 400 or not wake_doc.get("ok"):
        code, msg = _extract_error(wake_doc, "ERR_SUPERVISOR_OFFLINE")
        raise TaskError(code, msg, 1)
    request_id = str(opts.get("request_id") or uuid.uuid4())
    cr_st, cr_doc = client.create_lease(difficulty, prompt, title=title, request_id=request_id)
    if cr_st >= 400 or not cr_doc.get("ok"):
        code, msg = _extract_error(cr_doc, "ERR_LEASE_CREATE_FAILED")
        raise TaskError(code, msg, 1)
    record = store.create_task(
        {
            "account": ctx.name,
            "lease_id": str(cr_doc.get("lease_id") or ""),
            "chat_url": str(cr_doc.get("chat_url") or ""),
            "title": str(cr_doc.get("desired_title") or title),
            "difficulty": str(cr_doc.get("difficulty") or difficulty),
            "status": "ACTIVE",
            "steer_count": 0,
            "max_steers": max_steers,
            "idle_timeout_sec": idle_sec,
        }
    )
    return dict(record, ok=True)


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
