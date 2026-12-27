"""Zero-friction CAPTCHA & Auth noVNC auto-open, LAN URL, and auto-close lifecycle (NORN-07)."""

import json
import pathlib
import time
from typing import Callable, Optional

import gauto_ops
from task.store import _FileLock, write_json_atomic

VNC_UX_STATE_FILE = "vnc_ux_state.json"
VNC_AUTO_STOP_GRACE_SEC = 30.0
_CHALLENGE_REASONS = ("captcha_challenge", "auth_required", "captcha_halt")


def has_active_sorry_tab(doc: Optional[dict]) -> bool:
    """Return True if any tab in status/snapshot is currently on /sorry, recaptcha, or CAPTCHA_HALT."""
    if not isinstance(doc, dict):
        return False
    for tab in doc.get("tabs") or []:
        if not isinstance(tab, dict):
            continue
        url = str(tab.get("url") or "").lower()
        if "/sorry" in url or "recaptcha" in url or str(tab.get("state") or "").upper() == "CAPTCHA_HALT":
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
