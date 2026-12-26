from typing import Callable, Optional

from account_ctx import (
    AccountContext,
    count_active_leases,
    list_accounts,
    read_account_status,
    resolve_account,
)
from swarm.lease_client import UnixLeaseClient
from task.quota import QuotaStore
from task.store import TaskError

MAX_WORKER_LEASES = 5
_HALT_STATES = {"AUTH_REQUIRED", "CAPTCHA_HALT"}


def _default_client(sock_path) -> UnixLeaseClient:
    return UnixLeaseClient(sock_path, timeout=3.0)


def _health_halt_reason(err_code: str) -> str:
    if err_code in ("ERR_CAPTCHA_HALT", "ERR_AUTH_REQUIRED"):
        return err_code.removeprefix("ERR_").lower()
    return ""


def _merge_health(snap: dict, status_code: int, doc: dict) -> None:
    if status_code == 200 and doc.get("ok"):
        snap["running"] = True
        if doc.get("auth_state"):
            snap["auth_state"] = str(doc["auth_state"])
        raw_leases = doc.get("active_leases")
        if isinstance(raw_leases, int) and not isinstance(raw_leases, bool):
            snap["active_leases"] = max(0, raw_leases)
        return
    err_code = str((doc.get("error") or {}).get("code") or "")
    halt = _health_halt_reason(err_code)
    if halt:
        snap["running"] = True
        snap["auth_state"] = "CAPTCHA_HALT" if halt == "captcha_halt" else "AUTH_REQUIRED"
        snap["recent_halt_reason"] = halt
    elif err_code in ("ERR_SUPERVISOR_OFFLINE", "ERR_SUPERVISOR_UNREACHABLE"):
        snap["running"] = False


def inspect_account(ctx: AccountContext, client_factory: Callable = _default_client) -> dict:
    status = read_account_status(ctx)
    active_leases = count_active_leases(status)
    snap = {
        "name": ctx.name,
        "vnc_port": ctx.vnc_port,
        "running": bool(status.get("running")),
        "auth_state": str(status.get("auth_state") or "UNKNOWN"),
        "signed_in_account": status.get("signed_in_account") or "",
        "active_leases": active_leases,
        "free_slots": max(0, MAX_WORKER_LEASES - active_leases),
        "recent_halt_reason": str(status.get("stop_reason") or ""),
    }
    client = client_factory(ctx.sock_path)
    st_code, doc = client.health()
    _merge_health(snap, st_code, doc)
    snap["free_slots"] = max(0, MAX_WORKER_LEASES - snap["active_leases"])
    qstore = QuotaStore(root=ctx.root)
    snap["quota"] = qstore.summarize_account(ctx.name)
    return snap


def list_account_snapshots(root=None, client_factory: Callable = _default_client) -> list:
    return [inspect_account(ctx, client_factory=client_factory) for ctx in list_accounts(root)]


def _is_eligible(snap: dict, model: str = "", qstore: Optional[QuotaStore] = None) -> bool:
    if not snap.get("running"):
        return False
    if snap.get("auth_state") != "OK":
        return False
    if snap.get("free_slots", 0) <= 0:
        return False
    reason = str(snap.get("recent_halt_reason") or "").upper()
    if reason in _HALT_STATES:
        return False
    if model and qstore is not None and qstore.is_cooled_down(snap["name"], model):
        return False
    return True


def _rank_sandbox(snap: dict, model: str) -> tuple:
    turns = ((snap.get("quota") or {}).get("turns_5h") or {}).get(model, 0)
    return (snap["active_leases"], turns, snap["name"])


def select_target(
    root=None,
    account: str = "",
    auto: bool = False,
    env: Optional[dict] = None,
    client_factory: Callable = _default_client,
) -> AccountContext:
    ctx, _ = select_target_with_quota(
        root=root,
        opts={"account": account, "auto": auto, "env": env},
        client_factory=client_factory,
    )
    return ctx


def _select_auto_sandbox(root, model: str, fallback: bool, client_factory: Callable) -> tuple:
    qstore = QuotaStore(root=root)
    snaps = list_account_snapshots(root=root, client_factory=client_factory)
    eligible = [s for s in snaps if _is_eligible(s, model=model, qstore=qstore)]
    chosen_model = model
    if not eligible and fallback and model in ("neon", "carbon"):
        eligible = [s for s in snaps if _is_eligible(s, model="helium", qstore=qstore)]
        chosen_model = "helium" if eligible else model
    if not eligible:
        raise TaskError(
            "ERR_NO_ELIGIBLE_SANDBOX",
            "No online account sandbox with auth_state=OK, free lease slots, and available quota",
            1,
        )
    chosen = sorted(eligible, key=lambda s: _rank_sandbox(s, chosen_model or "neon"))[0]
    return chosen["name"], chosen_model


def select_target_with_quota(
    root=None,
    opts: Optional[dict] = None,
    client_factory: Callable = _default_client,
) -> tuple:
    cfg = opts if isinstance(opts, dict) else {}
    account = str(cfg.get("account") or "").strip()
    auto = bool(cfg.get("auto"))
    model = str(cfg.get("model") or "").strip().lower()
    env = cfg.get("env")
    if account and auto:
        raise TaskError("ERR_INVALID_ARGS", "Cannot specify both -a/--account and --auto", 2)
    if account or not auto:
        return resolve_account(explicit=account or None, root=root, env=env), model
    chosen_name, chosen_model = _select_auto_sandbox(root, model, bool(cfg.get("fallback")), client_factory)
    return resolve_account(explicit=chosen_name, root=root, env=env), chosen_model
