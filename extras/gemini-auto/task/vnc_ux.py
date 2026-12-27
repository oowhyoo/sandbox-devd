"""Zero-friction CAPTCHA & Auth noVNC auto-open, LAN URL, and auto-close lifecycle (NORN-07)."""

import json
import pathlib
import time
from typing import Callable, Optional

import gauto_ops
from task.store import _FileLock, utc_now_iso, write_json_atomic

VNC_UX_STATE_FILE = "vnc_ux_state.json"
VNC_AUTO_STOP_GRACE_SEC = 30.0
DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS = 3
_CHALLENGE_REASONS = ("captcha_challenge", "auth_required", "captcha_halt")
_RELEASED_TASK_STATES = frozenset({"RELEASED", "COMPLETED", "DONE", "CLOSED", "PRUNED"})


def has_active_sorry_tab(doc: Optional[dict]) -> bool:
    """Return True if any tab is on /sorry, recaptcha, or CAPTCHA_HALT (ignoring CAPTCHA_PENDING grace)."""
    if not isinstance(doc, dict):
        return False
    for tab in doc.get("tabs") or []:
        if not isinstance(tab, dict):
            continue
        state = str(tab.get("state") or "").strip().upper()
        if state == "CAPTCHA_PENDING":
            continue
        url = str(tab.get("url") or "").lower()
        if "/sorry" in url or "recaptcha" in url or state == "CAPTCHA_HALT":
            return True
    return False


def is_account_challenged(doc: Optional[dict]) -> tuple:
    """Return (True, reason) if an account status/snapshot requires CAPTCHA or login action."""
    if not isinstance(doc, dict):
        return False, ""
    auth = str(doc.get("auth_state") or "").strip().upper()
    halt = str(doc.get("stop_reason") or doc.get("recent_halt_reason") or "").strip().lower()
    if (
        auth == "CAPTCHA_HALT"
        or doc.get("captcha_halt") is True
        or doc.get("has_sorry_tab") is True
        or has_active_sorry_tab(doc)
        or "captcha" in halt
    ):
        return True, "captcha_challenge"
    if auth == "AUTH_REQUIRED" or "auth" in halt:
        return True, "auth_required"
    return False, ""


def is_account_live_healthy(snap: Optional[dict]) -> bool:
    """Return True when live polling confirms running, auth_state==OK, and zero /sorry tabs."""
    if not isinstance(snap, dict) or not snap.get("running"):
        return False
    if str(snap.get("auth_state") or "").strip().upper() != "OK":
        return False
    return not is_account_challenged(snap)[0]


def _strip_snapshot_captcha_cooldowns(snap: dict) -> None:
    quota = snap.get("quota")
    if not isinstance(quota, dict) or not isinstance(quota.get("cooldowns"), list):
        return
    quota["cooldowns"] = [
        c for c in quota["cooldowns"]
        if not (isinstance(c, dict) and "captcha" in str(c.get("reason") or "").lower())
    ]


def clear_recovered_captcha_cooldowns(qstore, snaps: list) -> list:
    """Auto-clear any persisted captcha_challenge cooldowns for accounts confirmed healthy."""
    cleared = []
    for snap in snaps or []:
        if not is_account_live_healthy(snap):
            continue
        name = str(snap.get("name") or "").strip()
        if not name:
            continue
        cleared.extend(qstore.clear_captcha_cooldowns(name))
        _strip_snapshot_captcha_cooldowns(snap)
    return cleared


def is_challenge_halt_reason(reason: object) -> bool:
    """Return True when a mission/task halt reason stems from a CAPTCHA challenge."""
    return "captcha" in str(reason or "").strip().lower()


def _is_snap_clear_healthy(snap: Optional[dict]) -> bool:
    if not is_account_live_healthy(snap):
        return False
    if snap.get("needs_human_action") is True:
        return False
    return not str(snap.get("vnc_url") or "").strip()


def _snap_has_model_cooldown(snap: dict, model: str) -> bool:
    quota = snap.get("quota")
    if not isinstance(quota, dict):
        return False
    want = model.strip().lower()
    for cd in quota.get("cooldowns") or []:
        if not isinstance(cd, dict):
            continue
        cd_model = str(cd.get("model") or "*").strip().lower()
        if cd_model == "*" or (want and cd_model == want):
            return True
    return False


def _snap_has_capacity_after_cooldown(snap: dict, model: str = "") -> bool:
    if not _is_snap_clear_healthy(snap):
        return False
    free = int(snap.get("free_slots")) if snap.get("free_slots") is not None else (
        int(snap.get("max_leases") or 5) - int(snap.get("active_leases") or 0)
    )
    if free <= 0:
        return False
    return not _snap_has_model_cooldown(snap, model)


def _task_lease_is_cleared(tasks_by_id: dict, mission: dict) -> bool:
    tid = str(mission.get("last_task_id") or mission.get("task_id") or "").strip()
    if not tid:
        return True
    rec = tasks_by_id.get(tid)
    if not isinstance(rec, dict):
        return True
    return str(rec.get("status") or "").strip().upper() in _RELEASED_TASK_STATES


def _first_failover_account(snaps: list, pinned: str, model: str) -> str:
    for snap in snaps or []:
        if not isinstance(snap, dict):
            continue
        name = str(snap.get("name") or "").strip()
        if name and (not pinned or name == pinned) and _snap_has_capacity_after_cooldown(snap, model=model):
            return name
    return ""


def _find_recovery_account(mission: dict, snaps_by_name: dict, snaps: list) -> tuple:
    pinned = str(mission.get("account") or "").strip()
    last_acct = str(mission.get("last_account") or "").strip()
    if last_acct and (not pinned or pinned == last_acct) and _is_snap_clear_healthy(snaps_by_name.get(last_acct)):
        return last_acct, "last_account_healthy"
    model = str(mission.get("model") or mission.get("last_model") or "").strip().lower()
    failover = _first_failover_account(snaps, pinned, model)
    return (failover, "healthy_failover_available") if failover else ("", "")


def _apply_challenge_recovery(
    mission: dict,
    halt_reason: str,
    target_acct: str,
    via: str,
    max_attempts: int,
) -> dict:
    now_iso = utc_now_iso()
    next_attempts = int(mission.get("captcha_recovery_attempts") or 0) + 1
    mission["status"] = "PENDING"
    mission.pop("last_halt_reason", None)
    mission.pop("halt_reason", None)
    if str(mission.get("avoid_account") or "").strip() == target_acct:
        mission.pop("avoid_account", None)
    mission["captcha_recovery_attempts"] = next_attempts
    mission["last_captcha_recovered_at"] = now_iso
    max_exec = max(1, int(mission.get("max_attempts") or 3))
    if int(mission.get("attempts") or 0) >= max_exec:
        mission["attempts"] = max(0, max_exec - 1)
    mission["notes"] = (
        f"Auto-recovered from stale {halt_reason} ({via}:{target_acct}, "
        f"attempt {next_attempts}/{max_attempts}) at {now_iso}"
    )
    return {
        "mission_id": str(mission.get("id") or ""),
        "prev_halt_reason": halt_reason,
        "account": target_acct,
        "via": via,
        "captcha_recovery_attempts": next_attempts,
    }


def _recover_one_challenge_mission(
    mission: dict,
    tasks_by_id: dict,
    snaps_by_name: dict,
    snaps: list,
    max_attempts: int,
) -> Optional[dict]:
    if not isinstance(mission, dict) or str(mission.get("status") or "").strip().upper() != "HALTED":
        return None
    halt_reason = str(mission.get("last_halt_reason") or mission.get("halt_reason") or "").strip()
    if not is_challenge_halt_reason(halt_reason):
        return None
    rec_attempts = int(mission.get("captcha_recovery_attempts") or 0)
    if rec_attempts >= max_attempts or not _task_lease_is_cleared(tasks_by_id, mission):
        return None
    target_acct, via = _find_recovery_account(mission, snaps_by_name, snaps)
    if not target_acct:
        return None
    return _apply_challenge_recovery(mission, halt_reason, target_acct, via, max_attempts)


def _normalize_skip_ids(skip_ids: object) -> set:
    out = set()
    for item in skip_ids or ():
        if isinstance(item, dict):
            if str(item.get("to") or "").strip().upper() == "HALTED" and item.get("mission_id"):
                out.add(str(item["mission_id"]).strip())
        elif item:
            out.add(str(item).strip())
    return out


def _recover_missions_in_doc(doc: dict, tasks_by_id: dict, snaps: list, max_attempts: int, skip_set: Optional[set] = None) -> list:
    snaps_by_name = {
        str(s.get("name") or "").strip(): s
        for s in (snaps or [])
        if isinstance(s, dict) and s.get("name")
    }
    excluded = skip_set or set()
    recovered = []
    for mission in doc.get("missions") or []:
        if isinstance(mission, dict) and str(mission.get("id") or "").strip() in excluded:
            continue
        hit = _recover_one_challenge_mission(mission, tasks_by_id, snaps_by_name, snaps, max_attempts)
        if hit is not None:
            recovered.append(hit)
    return recovered


def recover_cleared_challenge_missions(
    store,
    snaps: list,
    missions_doc: Optional[dict] = None,
    max_attempts: int = DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS,
    skip_ids: Optional[object] = None,
) -> list:
    """Auto-recover stale CAPTCHA HALTED missions to PENDING once account/failover is healthy."""
    cap = max(1, int(max_attempts or DEFAULT_MAX_CAPTCHA_RECOVERY_ATTEMPTS))
    excluded = _normalize_skip_ids(skip_ids)
    tasks_by_id = store.load().get("tasks") if store is not None else {}
    tasks_by_id = tasks_by_id if isinstance(tasks_by_id, dict) else {}
    if isinstance(missions_doc, dict):
        return _recover_missions_in_doc(missions_doc, tasks_by_id, snaps, cap, excluded)
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted

    mpath = pathlib.Path(store.root) / DEFAULT_MISSIONS_FILE
    if not mpath.is_file():
        return []
    with _FileLock(pathlib.Path(store.root) / ".missions.lock"):
        doc = read_missions(mpath)
        if doc is None:
            return []
        recovered = _recover_missions_in_doc(doc, tasks_by_id, snaps, cap, excluded)
        if recovered:
            write_missions_compacted(mpath, doc)
        return recovered


def recovered_challenge_mission_ids(recovered: list) -> list:
    """Extract non-empty mission IDs from recover_cleared_challenge_missions results."""
    return [str(item.get("mission_id") or "") for item in (recovered or []) if isinstance(item, dict) and item.get("mission_id")]


def resolve_lan_ip(lan_ip_fn: Optional[Callable] = None) -> str:
    fn = lan_ip_fn or gauto_ops.detect_lan_ips
    try:
        res = fn()
    except Exception:
        return "127.0.0.1"
    if isinstance(res, str) and res.strip():
        return res.strip()
    if isinstance(res, (list, tuple)) and res:
        return str(res[0]).strip() or "127.0.0.1"
    return "127.0.0.1"


def build_vnc_url(vnc_port: int, lan_ip: Optional[str] = None, lan_ip_fn: Optional[Callable] = None) -> str:
    ip = str(lan_ip).strip() if lan_ip else resolve_lan_ip(lan_ip_fn=lan_ip_fn)
    return f"http://{ip}:{int(vnc_port)}/vnc.html?autoconnect=1&resize=scale"


def read_vnc_ux_state(root: pathlib.Path) -> dict:
    path = pathlib.Path(root) / VNC_UX_STATE_FILE
    if not path.is_file():
        return {"accounts": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"accounts": {}}
    accts = doc.get("accounts") if isinstance(doc, dict) and isinstance(doc.get("accounts"), dict) else {}
    return {"accounts": dict(accts)}


def describe_human_action(
    name: str,
    vnc_port: int,
    doc: Optional[dict],
    vnc_state: Optional[dict] = None,
    lan_ip_fn: Optional[Callable] = None,
) -> dict:
    """Return {needs_human_action, reason, vnc_url} for status and snapshot views."""
    challenged, reason = is_account_challenged(doc)
    if not challenged:
        return {"needs_human_action": False, "reason": "", "vnc_url": None}
    accts = (vnc_state or {}).get("accounts") if isinstance(vnc_state, dict) else {}
    saved = accts.get(name) if isinstance(accts, dict) else None
    saved_url = str(saved.get("vnc_url") or "").strip() if isinstance(saved, dict) else ""
    vnc_url = saved_url or build_vnc_url(vnc_port, lan_ip_fn=lan_ip_fn)
    return {"needs_human_action": True, "reason": reason, "vnc_url": vnc_url}


def _handle_challenged_account(
    name: str,
    container_name: str,
    vnc_port: int,
    reason: str,
    ctx: dict,
) -> tuple:
    prev = ctx["accounts"].get(name)
    prev = prev if isinstance(prev, dict) else {}
    vnc_url = build_vnc_url(vnc_port, lan_ip_fn=ctx["lan_ip_fn"])
    action = None
    if not prev.get("vnc_active"):
        ctx["vnc_toggle_fn"](container_name, True)
        action = {"account": name, "action": "vnc_started", "reason": reason, "vnc_url": vnc_url}
    entry = {
        "vnc_active": True,
        "started_at": float(prev.get("started_at") or ctx["now_ts"]),
        "reason": reason,
        "vnc_url": vnc_url,
        "vnc_port": vnc_port,
        "recovered_at": None,
    }
    human_item = {
        "account": name,
        "reason": reason,
        "vnc_port": vnc_port,
        "vnc_url": vnc_url,
        "vnc_active": True,
    }
    return entry, action, human_item


def _handle_recovered_account(
    name: str,
    container_name: str,
    running: bool,
    prev: dict,
    ctx: dict,
) -> tuple:
    if not running:
        cleared = {**prev, "vnc_active": False, "recovered_at": None, "vnc_url": "", "reason": ""}
        return cleared, None
    rec_at = prev.get("recovered_at")
    if rec_at is None:
        return {**prev, "recovered_at": ctx["now_ts"]}, None
    elapsed = ctx["now_ts"] - float(rec_at)
    if elapsed < ctx["grace_sec"]:
        return prev, None
    ctx["vnc_toggle_fn"](container_name, False)
    action = {
        "account": name,
        "action": "vnc_stopped",
        "reason": "recovered_grace_elapsed",
        "recovered_age_s": round(elapsed, 1),
    }
    cleared = {**prev, "vnc_active": False, "recovered_at": None, "vnc_url": "", "reason": ""}
    return cleared, action


def _reconcile_one_account(snap: dict, accounts: dict, ctx: dict) -> tuple:
    name = str(snap["name"])
    container = str(snap.get("container_name") or f"gemini-auto-{name}")
    vnc_port = int(snap.get("vnc_port") or 6080)
    running = bool(snap.get("running"))
    challenged, reason = is_account_challenged(snap)
    prev = accounts.get(name) if isinstance(accounts.get(name), dict) else {}
    if running and challenged:
        nxt, act, human = _handle_challenged_account(name, container, vnc_port, reason, ctx)
        accounts[name] = nxt
        info = {"needs_human_action": True, "reason": reason, "vnc_url": human["vnc_url"], "vnc_active": True}
        return nxt != prev, act, human, info
    if prev.get("vnc_active"):
        nxt, act = _handle_recovered_account(name, container, running, prev, ctx)
        accounts[name] = nxt
        info = {"needs_human_action": False, "reason": "", "vnc_url": None, "vnc_active": bool(nxt.get("vnc_active"))}
        return nxt != prev, act, None, info
    return False, None, None, {"needs_human_action": False, "reason": "", "vnc_url": None, "vnc_active": False}


def reconcile_challenge_vnc(
    root: pathlib.Path,
    snaps: list,
    opts: Optional[dict] = None,
) -> dict:
    """Auto-start noVNC when an account is challenged; auto-stop 30s after recovery."""
    cfg = opts if isinstance(opts, dict) else {}
    now_ts = float(cfg["now_ts"]) if cfg.get("now_ts") is not None else time.time()
    accounts = read_vnc_ux_state(root)["accounts"]
    ctx = {
        "now_ts": now_ts,
        "grace_sec": float(cfg.get("grace_sec", VNC_AUTO_STOP_GRACE_SEC)),
        "vnc_toggle_fn": cfg.get("vnc_toggle_fn") or gauto_ops.toggle_vnc,
        "lan_ip_fn": cfg.get("lan_ip_fn"),
        "accounts": accounts,
    }
    actions, needs_human, by_account, dirty = [], [], {}, False
    for snap in snaps:
        if not isinstance(snap, dict) or not snap.get("name"):
            continue
        changed, act, human, info = _reconcile_one_account(snap, accounts, ctx)
        dirty = dirty or changed
        if act:
            actions.append(act)
        if human:
            needs_human.append(human)
        by_account[str(snap["name"])] = info
    if dirty:
        _persist_vnc_ux_accounts(root, accounts, set(by_account.keys()))
    return {"actions": actions, "needs_human_action": needs_human, "by_account": by_account}


def _persist_vnc_ux_accounts(root: pathlib.Path, accounts: dict, touched: set) -> None:
    with _FileLock(pathlib.Path(root) / ".vnc_ux_state.lock"):
        fresh = read_vnc_ux_state(root)["accounts"]
        for acct_name in touched:
            if acct_name in accounts:
                fresh[acct_name] = accounts[acct_name]
            else:
                fresh.pop(acct_name, None)
        write_json_atomic(pathlib.Path(root) / VNC_UX_STATE_FILE, {"accounts": fresh})
