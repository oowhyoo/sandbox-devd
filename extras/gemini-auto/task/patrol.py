import json
import pathlib
import time
from typing import Callable, Optional

from account_ctx import list_accounts, read_account_status
from swarm.lease_client import UnixLeaseClient
from task.mission import run_mission_tick
from task.quota import QuotaStore, detect_quota_signal
from task.router import list_account_snapshots
from task.service import cmd_ls, cmd_new, cmd_prune, cmd_read
from task.store import TaskError, TaskStore, utc_now_iso, write_json_atomic

PATROL_LOG_MAX_LINES = 200
DEFAULT_PATROL_IDLE = "90m"
DEFAULT_SUPERVISOR_TITLE = "GTask Patrol Supervisor"


GUARD_RENEW_MARGIN_SEC = 1200


def _refresh_account_usage(acct, client_factory: Callable, force: bool = False, max_age_sec: int = 300) -> Optional[dict]:
    client = client_factory(acct.sock_path)
    if not hasattr(client, "get_usage"):
        return None
    code, doc = client.get_usage(force=force, max_age_sec=max_age_sec)
    if code == 200 and isinstance(doc.get("usage"), dict):
        return doc["usage"]
    return None


def _account_quota_entry(acct, qstore: QuotaStore, refresh: bool, client_factory: Callable) -> dict:
    summary = qstore.summarize_account(acct.name)
    st_doc = read_account_status(acct)
    usage = st_doc.get("usage") if isinstance(st_doc.get("usage"), dict) else None
    if refresh and st_doc.get("running") and st_doc.get("auth_state") == "OK":
        live = _refresh_account_usage(acct, client_factory, force=True, max_age_sec=0)
        if live is not None:
            usage = live
    summary["chrome_usage"] = usage
    return summary


def cmd_quota(
    store: TaskStore,
    action: str = "status",
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    qstore = QuotaStore(root=store.root)
    act = str(action or "status").strip().lower()
    if act == "status":
        refresh = bool(cfg.get("refresh"))
        accounts = {
            acct.name: _account_quota_entry(acct, qstore, refresh, client_factory)
            for acct in list_accounts(root=store.root)
        }
        return {"ok": True, "action": "status", "accounts": accounts}
    account = str(cfg.get("account") or "").strip()
    if not account:
        raise TaskError("ERR_INVALID_ARGS", "Account name is required", 2)
    model = str(cfg.get("model") or "").strip().lower()
    if act == "cooldown":
        mins = int(cfg.get("minutes") or 30)
        reason = str(cfg.get("reason") or "quota_5h").strip()
        entry = qstore.mark_cooldown(account, model or "*", minutes=mins, reason=reason)
        return {"ok": True, "action": "cooldown", "cooldown": entry}
    if act == "clear":
        removed = qstore.clear_cooldown(account, model=model)
        return {"ok": True, "action": "clear", "account": account, "removed": removed}
    raise TaskError("ERR_INVALID_ARGS", f"Unknown quota action: {act!r}", 2)


_SAFE_STANDBY_REASONS = {"", "ttl_expired", "idle_timeout"}


def _expiring_soon(limit_sec: int, ref_ts: float, now_ts: float) -> bool:
    return limit_sec > 0 and ref_ts > 0 and (limit_sec - (now_ts - ref_ts)) <= GUARD_RENEW_MARGIN_SEC


def _guard_renewal_reason(st_doc: dict, now_ts: float) -> str:
    mode = str(st_doc.get("mode") or "")
    if mode == "standby":
        reason = str(st_doc.get("stop_reason") or "").lower()
        return (reason or "standby") if reason in _SAFE_STANDBY_REASONS else ""
    if mode != "guard":
        return ""
    if _expiring_soon(int(st_doc.get("ttl_sec") or 0), float(st_doc.get("started_at") or 0.0), now_ts):
        return "ttl_renew"
    if _expiring_soon(int(st_doc.get("idle_limit_sec") or 0), float(st_doc.get("last_activity_ts") or 0.0), now_ts):
        return "idle_renew"
    return ""


def _try_wake_sandbox(acct, client_factory: Callable) -> Optional[dict]:
    st_doc = read_account_status(acct)
    trigger = _guard_renewal_reason(st_doc, time.time())
    if not trigger:
        return None
    code, doc = client_factory(acct.sock_path).wake_supervisor()
    if code == 200 and doc.get("ok"):
        return {"account": acct.name, "prev_reason": trigger}
    return None


def _keepalive_guards(root, snaps: list, client_factory: Callable) -> list:
    woken = []
    by_name = {a.name: a for a in list_accounts(root=root)}
    for s in snaps:
        acct = by_name.get(s["name"]) if (s.get("running") and s.get("auth_state") == "OK") else None
        if acct is None:
            continue
        hit = _try_wake_sandbox(acct, client_factory)
        if hit:
            woken.append(hit)
        _refresh_account_usage(acct, client_factory, force=False, max_age_sec=300)
    return woken


def _record_sandbox_halts(snaps: list, qstore: QuotaStore) -> list:
    alerts = []
    for s in snaps:
        auth = str(s.get("auth_state") or "")
        halt = str(s.get("recent_halt_reason") or "").lower()
        if auth in ("CAPTCHA_HALT", "AUTH_REQUIRED") or "captcha" in halt or "auth" in halt:
            reason = halt or auth.lower()
            qstore.mark_cooldown(s["name"], "*", minutes=30, reason=reason)
            alerts.append({"account": s["name"], "reason": reason, "vnc_port": s.get("vnc_port")})
    return alerts


def _inspect_active_tasks(store: TaskStore, qstore: QuotaStore, client_factory: Callable) -> tuple:
    active = cmd_ls(store, show_all=False, client_factory=client_factory).get("tasks") or []
    summaries = []
    quota_hits = []
    for task in active:
        tid = str(task.get("task_id") or "")
        try:
            snap = cmd_read(store, tid, full=True, client_factory=client_factory)
        except TaskError as exc:
            summaries.append({"task_id": tid, "account": task.get("account"), "status": "ERROR", "error": exc.code})
            continue
        sig = detect_quota_signal(snap.get("latest_response") or "")
        if sig:
            model = str(snap.get("model") or "neon")
            qstore.mark_cooldown(snap["account"], model, minutes=60, reason=f"quota_5h:{sig}")
            quota_hits.append({"task_id": tid, "account": snap["account"], "model": model, "signal": sig})
        summaries.append({
            "task_id": tid,
            "account": snap.get("account"),
            "model": snap.get("model"),
            "status": snap.get("status"),
            "turn_seq": snap.get("turn_seq"),
            "halt_reason": snap.get("halt_reason") or "",
        })
    return summaries, quota_hits


def _append_patrol_log(root: pathlib.Path, entry: dict) -> None:
    log_path = root / "patrol_log.jsonl"
    lines = []
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    lines.append(json.dumps(entry, ensure_ascii=False))
    lines = lines[-PATROL_LOG_MAX_LINES:]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    write_json_atomic(root / "patrol_status.json", entry)


def _read_queue(path: pathlib.Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _supervisor_opts(queue: dict) -> dict:
    return {
        "auto": True,
        "model": str(queue.get("model") or "helium"),
        "fallback": True,
        "reuse": True,
        "title": str(queue.get("title") or DEFAULT_SUPERVISOR_TITLE),
        "idle": str(queue.get("idle") or "2h"),
        "max_steers": int(queue.get("max_steers") or 20),
        "prompt": str(queue.get("prompt") or "").strip(),
    }


def _run_supervisor_if_due(store: TaskStore, client_factory: Callable) -> Optional[dict]:
    qpath = store.root / "patrol_queue.json"
    queue = _read_queue(qpath)
    if not queue or not queue.get("enabled"):
        return None
    now_ts = time.time()
    max_runs = int(queue.get("max_runs") or 6)
    runs_done = int(queue.get("runs_completed") or 0)
    if runs_done >= max_runs or (now_ts - float(queue.get("last_run_ts") or 0)) < int(queue.get("min_interval_sec") or 1800):
        return {"skipped": True, "runs_completed": runs_done, "max_runs": max_runs}
    opts = _supervisor_opts(queue)
    if not opts["prompt"]:
        return None
    try:
        res = cmd_new(store, opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}
    queue["runs_completed"] = runs_done + 1
    queue["last_run_ts"] = int(now_ts)
    queue["last_task_id"] = res.get("task_id")
    if queue["runs_completed"] >= max_runs:
        queue["enabled"] = False
    write_json_atomic(qpath, queue)
    return {"ok": True, "task_id": res.get("task_id"), "account": res.get("account"), "reused": bool(res.get("reused"))}


def cmd_patrol(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    qstore = QuotaStore(root=store.root)
    snaps = list_account_snapshots(root=store.root, client_factory=client_factory)
    sandbox_alerts = _record_sandbox_halts(snaps, qstore)
    woken = _keepalive_guards(store.root, snaps, client_factory)
    tasks, quota_hits = _inspect_active_tasks(store, qstore, client_factory)
    idle_spec = str(cfg.get("idle") or DEFAULT_PATROL_IDLE)
    pruned = cmd_prune(store, idle_spec=idle_spec, client_factory=client_factory)
    supervised = None
    if cfg.get("supervise"):
        supervised = run_mission_tick(store, client_factory=client_factory) or _run_supervisor_if_due(store, client_factory)
    entry = {
        "ok": True,
        "ts": utc_now_iso(),
        "accounts": [
            {
                "name": s["name"],
                "running": s["running"],
                "auth_state": s["auth_state"],
                "active_leases": s["active_leases"],
                "free_slots": s["free_slots"],
                "turns_5h": ((s.get("quota") or {}).get("turns_5h") or {}).get("total", 0),
                "cooldowns": len((s.get("quota") or {}).get("cooldowns") or []),
            }
            for s in snaps
        ],
        "sandbox_alerts": sandbox_alerts,
        "guards_woken": woken,
        "active_tasks": tasks,
        "quota_alerts": quota_hits,
        "reclaimed_count": pruned["reclaimed_count"],
        "reclaimed_ids": pruned["reclaimed_ids"],
        "supervised": supervised,
    }
    _append_patrol_log(store.root, entry)
    return entry
