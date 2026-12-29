import json
import math
import pathlib
import time
from typing import Callable, Optional

from account_ctx import (
    AccountContext,
    count_active_leases,
    list_accounts,
    read_account_status,
    resolve_account,
)
from swarm.lease_client import UnixLeaseClient
from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    account_from_dict,
    account_rank_key,
    compute_account_slot_limit,
    compute_control_in_flight_burn,
    compute_in_flight_burn,
    compute_next_refresh_at,
    compute_projected_5h_pct,
    compute_remaining_pro_units,
    compute_worker_in_flight_burn,
    compute_worker_projected_5h_pct,
    has_projected_headroom,
)
from task.quota import (
    QuotaStore,
    classify_account_leases,
    hours_until_weekly_reset,
    is_5h_usage_reset,
    is_captcha_cooldown_reason,
    is_weekly_reset_imminent,
    minutes_until_5h_reset,
    next_5h_reset_ts,
    resolve_account_tier_weight,
    resolve_tier_weight,
)
from task.store import TaskError, TaskStore
from task.vnc_ux import has_active_sorry_tab, is_account_challenged, is_account_live_healthy

MAX_WORKER_LEASES = 5
DEFAULT_USAGE_STALE_SEC = 1800
SOFT_5H_PCT = 85.0
SOFT_WEEKLY_PCT = 90.0
HARD_WEEKLY_PCT = 98.0
_HALT_STATES = {"AUTH_REQUIRED", "CAPTCHA_HALT"}


_EXT_MANIFEST_PATH = pathlib.Path(__file__).resolve().parent.parent / "extension" / "manifest.json"


def parse_ext_version(ver: object) -> tuple:
    raw = str(ver or "").strip().lstrip("vV")
    parts = raw.split(".") if raw else []
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return ()
    return tuple(int(p) for p in parts)


def read_disk_ext_version(manifest_path: Optional[pathlib.Path] = None) -> tuple:
    path = _EXT_MANIFEST_PATH if manifest_path is None else pathlib.Path(manifest_path)
    if not path.is_file():
        return ()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    return parse_ext_version(doc.get("version")) if isinstance(doc, dict) else ()


def latest_ext_version(snaps: list, disk_version: Optional[tuple] = None) -> tuple:
    disk_ver = read_disk_ext_version() if disk_version is None else disk_version
    if disk_ver:
        return disk_ver
    valid = [
        parse_ext_version(s.get("ext_version"))
        for s in (snaps or [])
        if isinstance(s, dict) and s.get("running", True)
    ]
    valid = [p for p in valid if p]
    return max(valid) if valid else ()


def _resolve_drift_target(versions: dict, disk_version: Optional[tuple]) -> tuple:
    disk_ver = read_disk_ext_version() if disk_version is None else disk_version
    if disk_ver:
        return disk_ver, ".".join(str(p) for p in disk_ver)
    reported = [str(ver or "").strip() for ver in versions.values() if parse_ext_version(ver)]
    if len(versions) < 2 or not reported:
        return (), ""
    target_t = max(parse_ext_version(v) for v in reported)
    target_ver = next(v for v in reported if parse_ext_version(v) == target_t)
    return target_t, target_ver


def detect_ext_version_drift(versions: dict, disk_version: Optional[tuple] = None) -> list:
    if not versions:
        return []
    target_t, target_ver = _resolve_drift_target(versions, disk_version)
    if not target_t:
        return []
    lagging = sorted(acct for acct, ver in versions.items() if parse_ext_version(ver) != target_t)
    if not lagging:
        return []
    return [{
        "account": "fleet",
        "kind": "ext_version_drift",
        "latest_version": target_ver,
        "versions": {k: (str(v or "").strip() or "unknown") for k, v in sorted(versions.items())},
        "lagging_accounts": lagging,
        "count": len(lagging),
        "window_sec": 0,
    }]


def _default_client(sock_path) -> UnixLeaseClient:
    return UnixLeaseClient(sock_path, timeout=3.0)


def _health_halt_reason(err_code: str) -> str:
    if err_code in ("ERR_CAPTCHA_HALT", "ERR_AUTH_REQUIRED"):
        return err_code.removeprefix("ERR_").lower()
    return ""


def _apply_ok_health(snap: dict, doc: dict) -> None:
    snap["running"] = True
    if doc.get("auth_state"):
        snap["auth_state"] = str(doc["auth_state"])
    if snap.get("auth_state") == "OK" and not snap.get("has_sorry_tab") and not bool(doc.get("captcha_halt")):
        snap["captcha_halt"] = False
        halt_low = str(snap.get("recent_halt_reason") or "").strip().lower()
        if "captcha" in halt_low or "auth" in halt_low:
            snap["recent_halt_reason"] = ""
    raw_leases = doc.get("active_leases")
    if isinstance(raw_leases, int) and not isinstance(raw_leases, bool):
        snap["active_leases"] = max(0, raw_leases)
    if doc.get("ext_version"):
        snap["ext_version"] = str(doc["ext_version"]).strip()
    if isinstance(doc.get("warm_pool"), dict):
        snap["warm_pool"] = doc["warm_pool"]


def _merge_health(snap: dict, status_code: int, doc: dict) -> None:
    if status_code == 200 and doc.get("ok"):
        _apply_ok_health(snap, doc)
        return
    err_code = str((doc.get("error") or {}).get("code") or "")
    halt = _health_halt_reason(err_code)
    if halt:
        snap["running"] = True
        snap["auth_state"] = "CAPTCHA_HALT" if halt == "captcha_halt" else "AUTH_REQUIRED"
        snap["recent_halt_reason"] = halt
    elif err_code in ("ERR_SUPERVISOR_OFFLINE", "ERR_SUPERVISOR_UNREACHABLE"):
        snap["running"] = False


def _resolve_account_usage(qstore: QuotaStore, account: str, status: dict, running: bool) -> tuple:
    raw_usage = status.get("usage") if isinstance(status.get("usage"), dict) else None
    if is_usage_fresh(raw_usage):
        qstore.record_account_usage(account, raw_usage)
        return raw_usage, False
    cached = qstore.get_last_usage(account)
    if is_usage_fresh(cached):
        return cached, False
    if not running and raw_usage is None and cached is not None:
        return cached, False
    unhydrated = bool(
        running and raw_usage is None
        and (cached is not None or "usage" in status or status.get("started_at") is not None)
    )
    return raw_usage, unhydrated


def inspect_account(ctx: AccountContext, client_factory: Callable = _default_client) -> dict:
    status = read_account_status(ctx)
    active_leases = count_active_leases(status)
    has_sorry = has_active_sorry_tab(status)
    raw_usage = status.get("usage") if isinstance(status.get("usage"), dict) else None
    snap = {
        "name": ctx.name,
        "vnc_port": ctx.vnc_port,
        "running": bool(status.get("running")),
        "auth_state": str(status.get("auth_state") or "UNKNOWN"),
        "signed_in_account": status.get("signed_in_account") or "",
        "ext_version": str(status.get("ext_version") or "").strip(),
        "active_leases": active_leases,
        "free_slots": max(0, MAX_WORKER_LEASES - active_leases),
        "recent_halt_reason": str(status.get("stop_reason") or ""),
        "has_sorry_tab": has_sorry,
        "captcha_halt": bool(status.get("captcha_halt")) or has_sorry,
        "usage": raw_usage,
        "usage_unhydrated": False,
        "warm_pool": status.get("warm_pool") if isinstance(status.get("warm_pool"), dict) else None,
    }
    client = client_factory(ctx.sock_path)
    st_code, doc = client.health()
    _merge_health(snap, st_code, doc)
    snap["free_slots"] = max(0, MAX_WORKER_LEASES - snap["active_leases"])
    qstore = QuotaStore(root=ctx.root)
    snap["usage"], snap["usage_unhydrated"] = _resolve_account_usage(qstore, ctx.name, status, bool(snap["running"]))
    if is_account_live_healthy(snap):
        qstore.clear_captcha_cooldowns(ctx.name)
    snap["quota"] = qstore.summarize_account(ctx.name)
    snap["tier_weight"] = resolve_account_tier_weight(ctx.root, ctx.name, snap=status)
    return snap


def list_account_snapshots(root=None, client_factory: Callable = _default_client) -> list:
    return [inspect_account(ctx, client_factory=client_factory) for ctx in list_accounts(root)]


def is_usage_fresh(
    usage: Optional[dict],
    now_ts: Optional[float] = None,
    max_age_sec: int = DEFAULT_USAGE_STALE_SEC,
) -> bool:
    if not isinstance(usage, dict):
        return False
    cur = usage.get("current_pct")
    if isinstance(cur, bool) or not isinstance(cur, (int, float)) or not math.isfinite(cur):
        return False
    fetched_at = usage.get("fetched_at")
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)) or not math.isfinite(fetched_at) or fetched_at <= 0:
        return False
    ref = time.time() if now_ts is None else float(now_ts)
    if is_5h_usage_reset(usage, now_ts=ref):
        return False
    return (ref - float(fetched_at)) <= max_age_sec


def collect_in_flight_leases(root=None, live_statuses: Optional[dict] = None) -> dict:
    try:
        tasks = TaskStore(root=root).list_tasks()
    except Exception:
        return {}
    return classify_account_leases(tasks, live_statuses=live_statuses)


def collect_in_flight_models(root=None) -> dict:
    return {k: v["all_models"] for k, v in collect_in_flight_leases(root).items()}


def build_budget_policy(
    root=None,
    target_concurrency: int = 0,
    max_concurrency: int = 0,
    now_ts: Optional[float] = None,
) -> BudgetPolicy:
    costs = QuotaStore(root=root).estimate_model_5h_costs(now_ts=now_ts)
    return BudgetPolicy(
        target_concurrency=target_concurrency,
        max_concurrency=max_concurrency,
        model_5h_costs=tuple(sorted(costs.items())),
    )


def _extract_cooldowns(quota: dict) -> tuple:
    cds: list = []
    cd_until: list = []
    for item in quota.get("cooldowns") or []:
        if not isinstance(item, dict) or is_captcha_cooldown_reason(item.get("reason")):
            continue
        model = str(item.get("model") or "").strip().lower()
        if not model:
            continue
        cds.append(model)
        until = item.get("until_ts")
        if isinstance(until, (int, float)) and not isinstance(until, bool):
            cd_until.append((model, float(until)))
    return cds, cd_until


def _reconcile_live_models(active: int, ctrl_leases: int, raw_all: tuple, ctrl_models: tuple) -> tuple:
    if active <= 0:
        return (), ()
    ctrl_t = tuple(ctrl_models or ())[:ctrl_leases]
    all_t = tuple(raw_all or ())
    return (all_t[:active] if len(all_t) > active else all_t), ctrl_t


def _resolve_lease_breakdown(snap: dict, quota: dict, in_flight_models: tuple, in_flight_meta: Optional[dict]) -> dict:
    meta = in_flight_meta if isinstance(in_flight_meta, dict) else {}
    has_live_active = "active_leases" in snap and snap.get("active_leases") is not None
    active = max(0, int(snap.get("active_leases") or 0))
    ctrl_models = meta.get("control_models", snap.get("control_in_flight_models") or ())
    raw_ctrl = meta.get("active_control_leases", quota.get("active_control_leases"))
    ctrl_leases = len(ctrl_models) if raw_ctrl is None else max(0, int(raw_ctrl))
    raw_worker = meta.get("active_worker_leases", quota.get("active_worker_leases"))
    raw_all = meta.get("all_models", in_flight_models)
    if has_live_active:
        nb_ctrl = max(0, int(meta.get("non_burning_control_leases") or 0))
        ctrl_leases = min(ctrl_leases, active)
        worker_leases = max(0, active - min(active, ctrl_leases + nb_ctrl))
        eff_all, eff_ctrl = _reconcile_live_models(active, ctrl_leases, raw_all, ctrl_models)
    else:
        worker_leases = max(0, int(raw_worker or 0))
        active = ctrl_leases + worker_leases
        eff_all, eff_ctrl = raw_all, ctrl_models
    return {
        "active_leases": active,
        "active_worker_leases": worker_leases,
        "active_control_leases": ctrl_leases,
        "in_flight_models": eff_all,
        "control_in_flight_models": eff_ctrl,
    }


def _is_recently_challenged(snap: dict, quota: dict) -> bool:
    if bool(snap.get("recently_challenged")):
        return True
    halt = str(snap.get("recent_halt_reason") or "").strip().lower()
    if "captcha" in halt or "challenge" in halt:
        return True
    for item in quota.get("cooldowns") or []:
        if isinstance(item, dict):
            reason = str(item.get("reason") or "").lower()
            if "captcha" in reason or "challenge" in reason:
                return True
    return False


def _resolve_auth_state(snap: dict) -> str:
    challenged, chal_reason = is_account_challenged(snap)
    if challenged:
        return "CAPTCHA_HALT" if chal_reason == "captcha_challenge" else "AUTH_REQUIRED"
    halt = str(snap.get("recent_halt_reason") or "").strip().upper()
    return halt if halt in _HALT_STATES else str(snap.get("auth_state") or "UNKNOWN").strip().upper()


def build_account_budget(
    snap: dict,
    in_flight_models: tuple = (),
    latest_ext: tuple = (),
    now_ts: Optional[float] = None,
    in_flight_meta: Optional[dict] = None,
) -> AccountBudget:
    quota = snap.get("quota") if isinstance(snap.get("quota"), dict) else {}
    turns_5h = int((quota.get("turns_5h") or {}).get("total") or 0)
    cds, cd_until = _extract_cooldowns(quota)
    usage = snap.get("usage") if isinstance(snap.get("usage"), dict) else {}
    mins_5h = minutes_until_5h_reset(usage, now_ts=now_ts)
    eff_usage = {**usage, "current_pct": 0.0} if (mins_5h is not None and mins_5h <= 0.0 and usage.get("current_pct") is not None) else usage
    leases = _resolve_lease_breakdown(snap, quota, in_flight_models, in_flight_meta)
    free = int(snap.get("free_slots") or 0)
    auth = _resolve_auth_state(snap)
    ext_lag = 1 if (latest_ext and parse_ext_version(snap.get("ext_version")) < latest_ext) else 0
    name = str(snap.get("name") or "")
    tier_weight = resolve_tier_weight(name, configured=snap.get("tier_weight", quota.get("tier_weight")))
    return account_from_dict({
        "name": name,
        "tier_weight": tier_weight,
        "running": bool(snap.get("running", False)),
        "auth_state": auth,
        "max_leases": (leases["active_leases"] + free) or MAX_WORKER_LEASES,
        "turns_5h": turns_5h,
        "usage": eff_usage,
        "usage_fresh": is_usage_fresh(usage, now_ts=now_ts),
        "usage_unhydrated": bool(snap.get("usage_unhydrated", False)),
        "weekly_reset_imminent": is_weekly_reset_imminent(usage, now_ts=now_ts),
        "mins_to_5h_reset": mins_5h,
        "hours_to_weekly_reset": hours_until_weekly_reset(usage, now_ts=now_ts),
        "next_reset_ts": next_5h_reset_ts(usage, now_ts=now_ts),
        "cooldown_models": cds,
        "cooldown_until": cd_until,
        "ext_lag": ext_lag,
        "recently_challenged": _is_recently_challenged(snap, quota),
        **leases,
    })


def summarize_account_quota(acct: AccountBudget, policy: BudgetPolicy) -> dict:
    return {
        "name": acct.name,
        "running": acct.running,
        "auth_state": acct.auth_state,
        "active_leases": acct.active_leases,
        "active_worker_leases": acct.worker_leases,
        "active_control_leases": acct.active_control_leases,
        "free_slots": acct.free_slots,
        "slot_limit": compute_account_slot_limit(acct, policy),
        "recently_challenged": acct.recently_challenged,
        "tier_weight": acct.tier_weight,
        "remaining_pro_units": compute_remaining_pro_units(acct, policy),
        "current_pct": acct.current_pct,
        "projected_5h_pct": compute_projected_5h_pct(acct, policy),
        "worker_projected_5h_pct": compute_worker_projected_5h_pct(acct, policy),
        "in_flight_burn_pct": compute_in_flight_burn(acct, policy),
        "worker_in_flight_burn_pct": compute_worker_in_flight_burn(acct, policy),
        "control_in_flight_burn_pct": compute_control_in_flight_burn(acct, policy),
        "in_flight_models": list(acct.in_flight_models),
        "control_in_flight_models": list(acct.control_in_flight_models),
        "mins_to_5h_reset": acct.mins_to_5h_reset,
        "weekly_pct": acct.weekly_pct,
        "hours_to_weekly_reset": acct.hours_to_weekly_reset,
        "weekly_reset_imminent": acct.weekly_reset_imminent,
    }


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


def _select_auto_sandbox(
    root,
    model: str,
    fallback: bool,
    client_factory: Callable,
    now_ts: Optional[float] = None,
) -> tuple:
    ts_now = time.time() if now_ts is None else float(now_ts)
    snaps = list_account_snapshots(root=root, client_factory=client_factory)
    in_flight = collect_in_flight_leases(root)
    latest_ext = latest_ext_version(snaps, disk_version=())
    policy = build_budget_policy(root=root, now_ts=ts_now)
    budgets = [
        build_account_budget(s, latest_ext=latest_ext, now_ts=ts_now, in_flight_meta=in_flight.get(s["name"]))
        for s in snaps
    ]
    req = str(model or "neon").strip().lower()
    primary = [b for b in budgets if has_projected_headroom(b, req, policy)]
    if primary:
        chosen = min(primary, key=lambda b: account_rank_key(b, req, policy))
        return chosen.name, model
    if fallback and req in ("neon", "carbon"):
        alt = [b for b in budgets if has_projected_headroom(b, "helium", policy)]
        if alt:
            chosen = min(alt, key=lambda b: account_rank_key(b, "helium", policy))
            return chosen.name, "helium"
    next_iso, detail = compute_next_refresh_at(budgets, req, policy, now_ts=ts_now)
    raise TaskError(
        "ERR_NO_ELIGIBLE_SANDBOX",
        f"DEFERRED_QUOTA_WAIT ({detail}, next_refresh_at={next_iso})",
        1,
    )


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
    chosen_name, chosen_model = _select_auto_sandbox(
        root,
        model,
        bool(cfg.get("fallback")),
        client_factory,
        now_ts=cfg.get("now_ts"),
    )
    return resolve_account(explicit=chosen_name, root=root, env=env), chosen_model
