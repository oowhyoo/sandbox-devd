"""Idle-only extension parity and warm-pool readiness gate (PB-04)."""

import json
import os
import pathlib
import socket
import subprocess
import time
from typing import Callable, Optional

from account_ctx import list_accounts
from task.quota import QuotaStore, is_5h_usage_reset
from task.router import latest_ext_version, parse_ext_version
from task.store import _FileLock, write_json_atomic
from task.vnc_ux import is_account_challenged

PARITY_STATE_FILE = "parity_state.json"
PARITY_COOLDOWN_SEC = 1800
SELF_SANDBOX_ENV = "GAUTO_SELF_ACCOUNT"
_CONTAINER_PREFIX = "gemini-auto-"
_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read_parity_state(root: pathlib.Path) -> dict:
    path = pathlib.Path(root) / PARITY_STATE_FILE
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def detect_self_sandbox(explicit: str = "", env: Optional[dict] = None) -> str:
    norm = str(explicit or "").strip().lower()
    if norm:
        return norm
    src_env = os.environ if env is None else env
    env_val = str(src_env.get(SELF_SANDBOX_ENV) or "").strip().lower()
    if env_val:
        return env_val
    host = socket.gethostname().strip().lower()
    if host.startswith(_CONTAINER_PREFIX):
        return host[len(_CONTAINER_PREFIX):]
    return ""


def is_dormant_sandbox(snap: object) -> bool:
    """True when a sandbox is intentionally stopped with zero active leases."""
    return isinstance(snap, dict) and not bool(snap.get("running")) and int(snap.get("active_leases") or 0) == 0


def _readiness_reasons(snap: dict, ext_ver: str, ext_lagging: bool, warm: Optional[dict]) -> list:
    if not snap.get("running"):
        return ["dormant"] if is_dormant_sandbox(snap) else ["offline"]
    reasons = []
    if str(snap.get("auth_state") or "").upper() != "OK":
        reasons.append("auth_not_ok")
    if is_account_challenged(snap)[0]:
        reasons.append("challenged")
    if not parse_ext_version(ext_ver):
        reasons.append("ext_version_missing")
    elif ext_lagging:
        reasons.append("ext_version_lagging")
    if warm is None:
        reasons.append("warm_pool_missing")
    elif not warm.get("ready"):
        reasons.append("warm_pool_not_ready")
    return reasons


def _warm_pool_fields(raw_warm: object) -> tuple:
    warm = raw_warm if isinstance(raw_warm, dict) else None
    if warm is None:
        return None, {
            "warm_pool_present": False,
            "warm_pool_ready": False,
            "warm_pool_hits": None,
            "warm_pool_misses": None,
        }
    return warm, {
        "warm_pool_present": True,
        "warm_pool_ready": bool(warm.get("ready")),
        "warm_pool_hits": int(warm.get("hits") or 0),
        "warm_pool_misses": int(warm.get("misses") or 0),
    }


def evaluate_sandbox_readiness(snap: dict, latest_ext: tuple = ()) -> dict:
    ext_ver = str(snap.get("ext_version") or "").strip()
    running = bool(snap.get("running"))
    ext_lagging = bool(running and latest_ext and parse_ext_version(ext_ver) != latest_ext)
    warm, warm_fields = _warm_pool_fields(snap.get("warm_pool"))
    reasons = _readiness_reasons(snap, ext_ver, ext_lagging, warm)
    auth_ok = str(snap.get("auth_state") or "").upper() == "OK" and not is_account_challenged(snap)[0]
    return {
        "ext_version": ext_ver or "unknown",
        "ext_lagging": ext_lagging,
        **warm_fields,
        "parity_ready": bool(running and auth_ok and not ext_lagging and warm_fields["warm_pool_ready"]),
        "readiness_reason": ",".join(reasons) if reasons else "ok",
        "readiness_reasons": reasons,
    }


def _latest_ext_label(snaps: list, disk_version: Optional[tuple] = None) -> str:
    latest_t = latest_ext_version(snaps, disk_version=disk_version)
    return ".".join(str(p) for p in latest_t) if latest_t else ""


def build_parity_readiness_map(snaps: list, disk_version: Optional[tuple] = None) -> dict:
    latest_t = latest_ext_version(snaps, disk_version=disk_version)
    return {
        str(s.get("name") or ""): evaluate_sandbox_readiness(s, latest_ext=latest_t)
        for s in snaps
        if isinstance(s, dict) and s.get("name")
    }


def format_patrol_account_row(snap: dict, acct_quota: dict, readiness_map: Optional[dict] = None) -> dict:
    name = snap["name"]
    q = acct_quota.get(name) or {}
    rd = (readiness_map or {}).get(name) or evaluate_sandbox_readiness(snap)
    return {
        "name": name,
        "running": snap["running"],
        "dormant": is_dormant_sandbox(snap),
        "auth_state": snap["auth_state"],
        "needs_human_action": bool(snap.get("needs_human_action")),
        "vnc_url": snap.get("vnc_url"),
        "ext_version": snap.get("ext_version") or "",
        "ext_lagging": rd["ext_lagging"],
        "warm_pool_present": rd["warm_pool_present"],
        "warm_pool_ready": rd["warm_pool_ready"],
        "warm_pool_hits": rd["warm_pool_hits"],
        "warm_pool_misses": rd["warm_pool_misses"],
        "parity_ready": rd["parity_ready"],
        "readiness_reason": rd["readiness_reason"],
        "active_leases": snap["active_leases"],
        "active_worker_leases": q.get("active_worker_leases", snap["active_leases"]),
        "active_control_leases": q.get("active_control_leases", 0),
        "free_slots": snap["free_slots"] if snap.get("running") else 0,
        "turns_5h": ((snap.get("quota") or {}).get("turns_5h") or {}).get("total", 0),
        "cooldowns": len((snap.get("quota") or {}).get("cooldowns") or []),
        "current_pct": q.get("current_pct"),
        "projected_5h_pct": q.get("projected_5h_pct"),
        "worker_projected_5h_pct": q.get("worker_projected_5h_pct", q.get("projected_5h_pct")),
        "in_flight_burn_pct": q.get("in_flight_burn_pct", 0.0),
        "control_in_flight_burn_pct": q.get("control_in_flight_burn_pct", 0.0),
        "mins_to_5h_reset": q.get("mins_to_5h_reset"),
        "weekly_pct": q.get("weekly_pct"),
        "tier_weight": q.get("tier_weight", 1.0),
        "remaining_pro_units": q.get("remaining_pro_units"),
    }


def enrich_dispatch_accounts(summaries: list, snaps: list) -> list:
    readiness = build_parity_readiness_map(snaps)
    by_name = {str(s.get("name") or ""): s for s in snaps if isinstance(s, dict)}
    enriched = []
    for row in summaries:
        name = str(row.get("name") or "")
        rd = readiness.get(name) or evaluate_sandbox_readiness(by_name.get(name) or row)
        merged = dict(row)
        merged.update({
            "ext_version": rd["ext_version"],
            "ext_lagging": rd["ext_lagging"],
            "warm_pool_present": rd["warm_pool_present"],
            "warm_pool_ready": rd["warm_pool_ready"],
            "parity_ready": rd["parity_ready"],
            "readiness_reason": rd["readiness_reason"],
        })
        enriched.append(merged)
    return enriched


def _default_restart_account(account_name: str) -> tuple:
    gauto_bin = str(_REPO_ROOT / "gauto")
    try:
        proc = subprocess.run(
            [gauto_bin, "restart", "-a", account_name],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()
    return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()


def _parity_ineligible_decision(snap: dict, rd: dict) -> Optional[tuple]:
    if not snap.get("running"):
        return "skip", ("dormant" if is_dormant_sandbox(snap) else "offline")
    if str(snap.get("auth_state") or "").upper() != "OK":
        return "skip", "auth_not_ok"
    if is_account_challenged(snap)[0]:
        return "skip", "challenged"
    if rd["parity_ready"]:
        return "none", "ready"
    return None


def _parity_action_for(snap: dict, rd: dict, ctx: dict) -> dict:
    name = str(snap.get("name") or "")
    leases = int(snap.get("active_leases") or 0)
    base = {
        "account": name,
        "ext_version": rd["ext_version"],
        "warm_pool_present": rd["warm_pool_present"],
        "warm_pool_ready": rd["warm_pool_ready"],
        "active_leases": leases,
        "readiness_reason": rd["readiness_reason"],
    }
    ineligible = _parity_ineligible_decision(snap, rd)
    if ineligible is not None:
        return {**base, "eligible": False, "action": ineligible[0], "reason": ineligible[1]}
    if ctx["self_sandbox"] and name == ctx["self_sandbox"]:
        return {**base, "eligible": False, "action": "deferred_self_container", "reason": "self_container_protected"}
    if leases > 0:
        return {**base, "eligible": False, "action": "deferred_active_leases", "reason": "active_leases_present"}
    last_ts = float((ctx["last_attempts"].get(name) or {}).get("ts") or 0.0)
    if last_ts > 0 and (ctx["now_ts"] - last_ts) < ctx["cooldown_sec"]:
        return {**base, "eligible": False, "action": "deferred_cooldown", "reason": "reload_cooldown"}
    return {**base, "eligible": True, "action": "restart_ready", "reason": rd["readiness_reason"]}


def _maybe_trigger_restart(item: dict, opts: dict, ctx: dict) -> Optional[dict]:
    name = item["account"]
    if not opts.get("auto_reload") or opts.get("dry_run"):
        return None
    if not item.get("eligible") or int(item.get("active_leases") or 0) > 0:
        return None
    if ctx["self_sandbox"] and name == ctx["self_sandbox"]:
        return None
    restart_fn = opts.get("restart_fn") or _default_restart_account
    ok, detail = restart_fn(name)
    ctx["last_attempts"][name] = {"ts": int(ctx["now_ts"]), "ok": bool(ok), "detail": detail[:200]}
    return {"account": name, "ok": bool(ok), "detail": detail[:200], "reason": item["reason"]}


def _eval_parity_snaps(snaps: list, readiness: dict, eff_opts: dict, ctx: dict) -> tuple:
    candidates, deferred, triggered = [], [], []
    max_reloads = max(1, int(eff_opts.get("max_reloads_per_tick", 1)))
    for snap in snaps:
        name = str(snap.get("name") or "")
        if not name:
            continue
        item = _parity_action_for(snap, readiness[name], ctx)
        if item["eligible"]:
            candidates.append(item)
            if len(triggered) < max_reloads:
                hit = _maybe_trigger_restart(item, eff_opts, ctx)
                if hit is not None:
                    triggered.append(hit)
        elif item["action"].startswith("deferred_"):
            deferred.append(item)
    return candidates, deferred, triggered


def _persist_parity_attempts(root: pathlib.Path, last_attempts: dict, triggered: list) -> None:
    touched = {str(h.get("account") or "") for h in triggered if h.get("account")}
    if not touched:
        return
    with _FileLock(pathlib.Path(root) / ".parity_state.lock"):
        fresh = _read_parity_state(root)
        raw_fresh = fresh.get("last_attempts")
        merged = dict(raw_fresh) if isinstance(raw_fresh, dict) else {}
        for acct in touched:
            if acct in last_attempts:
                merged[acct] = last_attempts[acct]
        fresh["last_attempts"] = merged
        write_json_atomic(pathlib.Path(root) / PARITY_STATE_FILE, fresh)


def run_idle_parity_gate(root: pathlib.Path, snaps: list, opts: Optional[dict] = None) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    state = _read_parity_state(root)
    raw_last = state.get("last_attempts")
    auto_reload = bool(cfg.get("auto_reload", state.get("auto_reload", True)))
    disk_version = cfg.get("disk_version")
    ctx = {
        "self_sandbox": detect_self_sandbox(str(cfg.get("self_account") or "")),
        "cooldown_sec": max(0, int(cfg.get("cooldown_sec", PARITY_COOLDOWN_SEC))),
        "now_ts": time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"]),
        "last_attempts": dict(raw_last) if isinstance(raw_last, dict) else {},
    }
    readiness = build_parity_readiness_map(snaps, disk_version=disk_version)
    candidates, deferred, triggered = _eval_parity_snaps(snaps, readiness, {**cfg, "auto_reload": auto_reload}, ctx)
    if triggered:
        _persist_parity_attempts(root, ctx["last_attempts"], triggered)
    return {
        "latest_ext_version": _latest_ext_label(snaps, disk_version=disk_version),
        "self_sandbox": ctx["self_sandbox"],
        "auto_reload": auto_reload,
        "candidates": candidates,
        "deferred": deferred,
        "triggered": triggered,
        "runbook_commands": [f"gauto restart -a {c['account']}" for c in candidates],
    }


def _default_start_account(account_name: str) -> tuple:
    gauto_bin = str(_REPO_ROOT / "gauto")
    try:
        proc = subprocess.run(
            [gauto_bin, "start", "-a", account_name, "--ttl", "0", "--idle", "0"],
            capture_output=True,
            text=True,
            timeout=90,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()
    return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()


def _dormant_wake_reason(snap: dict, acct, qstore: QuotaStore, runnable_demand: int, now_ts: float) -> str:
    if not is_dormant_sandbox(snap) or acct is None or bool(getattr(acct, "disabled", False)):
        return ""
    if str(snap.get("auth_state") or "").strip().upper() != "OK" or is_account_challenged(snap)[0]:
        return ""
    usage = snap.get("usage") if isinstance(snap.get("usage"), dict) else qstore.get_last_usage(acct.name)
    if is_5h_usage_reset(usage, now_ts=now_ts):
        return "quota_5h_reset"
    return "runnable_demand" if runnable_demand > 0 else ""


def wake_dormant_sandboxes(
    root: pathlib.Path,
    snaps: list,
    runnable_demand: int,
    opts: Optional[dict] = None,
) -> list:
    """Auto-wake dormant auth=OK worker sandboxes (not disabled) on 5h quota reset or runnable demand."""
    cfg = opts if isinstance(opts, dict) else {}
    if not cfg.get("auto_wake", True) or cfg.get("dry_run"):
        return []
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    start_fn = cfg.get("start_fn") or _default_start_account
    by_name = {a.name: a for a in list_accounts(root=root)}
    qstore = QuotaStore(root=root)
    woken = []
    for snap in snaps or []:
        if not isinstance(snap, dict) or not snap.get("name"):
            continue
        name = str(snap["name"])
        reason = _dormant_wake_reason(snap, by_name.get(name), qstore, runnable_demand, now_ts)
        if not reason:
            continue
        ok, detail = start_fn(name)
        woken.append({"account": name, "ok": bool(ok), "reason": reason, "detail": str(detail)[:200]})
    return woken
