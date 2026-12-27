import json
import pathlib
import re
import time
from typing import Optional

from account_ctx import read_account_status, resolve_account
from app.diag_store import DIAG_FILENAME, extract_chat_id
from task.store import parse_iso_ts

_SANDBOX_HALT_KINDS = {
    "captcha_breaker_halt": "captcha_challenge",
    "captcha_challenge": "captcha_challenge",
    "auth_required": "auth_required",
    "stale_auth_tab_closed": "auth_required",
}
_HALT_AUTH_STATES = frozenset({"AUTH_REQUIRED", "CAPTCHA_HALT"})
_HALT_STOP_REASONS = frozenset({
    "captcha_challenge",
    "captcha_halt",
    "captcha_breaker_halt",
    "auth_required",
    "stale_auth_tab_closed",
})
_APPROVAL_TAIL_LINES = 400
DEAD_STREAM_STALL_IDLE_SEC = 300
_REMOTE_THINKING_IDLE_RE = re.compile(r"REMOTE_THINKING\s*\(\s*idle\s+(\d+)s(?:\s*/\s*\d+s)?\s*\)", re.IGNORECASE)
_CONTROL_NON_WORKER_ROLES = ("meta_audit", "exception_wake")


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


def _card_sig(snippet) -> str:
    return " ".join(str(snippet or "").split())[:48].lower()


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


def _coerce_epoch(raw: object) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0.0 else 0.0
    text = str(raw).strip()
    if not text:
        return 0.0
    try:
        val = float(text)
        return val if val > 0.0 else 0.0
    except ValueError:
        parsed = parse_iso_ts(text)
        return parsed if parsed and parsed > 0.0 else 0.0


def _row_epoch(row: dict) -> float:
    ep = _coerce_epoch(row.get("epoch"))
    return ep if ep > 0.0 else _coerce_epoch(row.get("ts"))


def _read_ctx_status(ctx) -> dict:
    status_path = getattr(ctx, "status_file", None)
    if status_path is None:
        status_path = ctx.state_dir / "status.json"
    if not isinstance(status_path, pathlib.Path) or not status_path.is_file():
        return {}
    try:
        doc = json.loads(status_path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _status_reflects_halt(status: dict) -> bool:
    if not isinstance(status, dict) or not status:
        return False
    auth_state = str(status.get("auth_state") or "").strip().upper()
    if auth_state in _HALT_AUTH_STATES:
        return True
    stop_reason = str(status.get("stop_reason") or "").strip().lower()
    return bool(
        stop_reason
        and (stop_reason in _HALT_STOP_REASONS or "captcha" in stop_reason or "auth" in stop_reason)
    )


def _latest_guard_recovery_epoch(status: dict, events_rows: list) -> float:
    best = 0.0
    mode = str(status.get("mode") or "").strip().lower()
    stop_reason = str(status.get("stop_reason") or "").strip()
    if mode == "guard" and not stop_reason and not _status_reflects_halt(status):
        best = _coerce_epoch(status.get("started_at"))
    for row in events_rows:
        if str(row.get("kind") or "").lower() != "config_reloaded":
            continue
        if str(row.get("mode") or "").strip().lower() != "guard":
            continue
        ep = _row_epoch(row)
        if ep > best:
            best = ep
    return best


def _sandbox_halt_is_stale(row: dict, cutoff_epoch: float, status_halted: bool) -> bool:
    if status_halted or cutoff_epoch <= 0.0:
        return False
    return _row_epoch(row) < cutoff_epoch


def _collect_approval_state_from_rows(rows: list, chat_id: str) -> tuple:
    best = 0.0
    sigs = set()
    for row in rows:
        if str(row.get("kind") or "").lower() != "auto_approved":
            continue
        if not _row_matches_chat(row, chat_id):
            continue
        ep = float(row.get("epoch") or 0.0)
        if ep > best:
            best = ep
        sig = _card_sig(row.get("snippet"))
        if sig:
            sigs.add(sig)
    return best, sigs


def _collect_approval_state(ctx, chat_id: str) -> tuple:
    return _collect_approval_state_from_rows(
        _read_jsonl_tail(ctx.events_file, max_lines=_APPROVAL_TAIL_LINES),
        chat_id,
    )


def _lease_shows_active_progress(lease: dict) -> bool:
    if bool(lease.get("has_pending_card")):
        return False
    if str(lease.get("status") or "") == "TURN_COMPLETED":
        return True
    return bool(lease.get("is_generating")) or int(lease.get("active_streams") or 0) > 0


def _card_skip_is_transient(
    row: dict,
    approved_epoch: float,
    lease: dict,
    approved_sigs: Optional[set] = None,
) -> bool:
    skip_epoch = float(row.get("epoch") or 0.0)
    if approved_epoch > 0.0 and (skip_epoch <= 0.0 or approved_epoch >= skip_epoch):
        return True
    sig = _card_sig(row.get("snippet"))
    if sig and approved_sigs and sig in approved_sigs:
        return True
    if _lease_shows_active_progress(lease):
        return True
    return skip_epoch > 0.0 and not lease.get("has_pending_card") and (time.time() - skip_epoch) < 3.0


def _find_halt_anomaly(ctx, chat_url: str, lease=None, task_created_at=None) -> dict:
    chat_id = extract_chat_id(chat_url)
    events_rows = _read_jsonl_tail(ctx.events_file, max_lines=_APPROVAL_TAIL_LINES)
    approved_epoch, approved_sigs = _collect_approval_state_from_rows(events_rows, chat_id)
    lease_info = lease if isinstance(lease, dict) else {}
    status = _read_ctx_status(ctx)
    status_halted = _status_reflects_halt(status)
    cutoff_epoch = max(_coerce_epoch(task_created_at), _latest_guard_recovery_epoch(status, events_rows))
    diag_rows = _read_jsonl_tail(ctx.state_dir / DIAG_FILENAME)
    for rows in (diag_rows, events_rows[-200:]):
        for row in reversed(rows):
            hit = _match_anomaly_row(row, chat_id)
            if not hit:
                continue
            if hit["kind"] == "card_skipped" and _card_skip_is_transient(
                row, approved_epoch, lease_info, approved_sigs=approved_sigs
            ):
                continue
            if hit["kind"] != "card_skipped" and _sandbox_halt_is_stale(row, cutoff_epoch, status_halted):
                continue
            return hit
    return {}


def _norm_tab_url(raw: object) -> str:
    return str(raw or "").split("#")[0].split("?")[0].rstrip("/")


def parse_remote_thinking_idle_sec(state: object) -> Optional[int]:
    match = _REMOTE_THINKING_IDLE_RE.search(str(state or ""))
    return int(match.group(1)) if match else None


def _index_task_record(rec: object, by_lease: dict, by_url: dict) -> None:
    if not isinstance(rec, dict):
        return
    acct = str(rec.get("account") or "").strip()
    if not acct:
        return
    active = rec.get("status") == "ACTIVE"
    lid = str(rec.get("lease_id") or "").strip()
    if lid and (active or (acct, lid) not in by_lease):
        by_lease[(acct, lid)] = rec
    url = _norm_tab_url(rec.get("chat_url"))
    if url and (active or (acct, url) not in by_url):
        by_url[(acct, url)] = rec


def build_task_tab_index(store) -> dict:
    by_lease = {}
    by_url = {}
    for rec in store.list_tasks():
        _index_task_record(rec, by_lease, by_url)
    return {"by_lease": by_lease, "by_url": by_url}


def _match_tab_record(acct_name: str, tab: dict, task_index: Optional[dict]) -> Optional[dict]:
    if not isinstance(task_index, dict):
        return None
    lid = str(tab.get("lease_id") or "").strip()
    if lid and (acct_name, lid) in task_index.get("by_lease", {}):
        return task_index["by_lease"][(acct_name, lid)]
    url = _norm_tab_url(tab.get("url") or tab.get("intended_url"))
    if url and (acct_name, url) in task_index.get("by_url", {}):
        return task_index["by_url"][(acct_name, url)]
    return None


def _classify_stalled_tab(acct_name: str, tab: dict, task_index: Optional[dict]) -> tuple:
    rec = _match_tab_record(acct_name, tab, task_index)
    if rec is not None:
        tid = str(rec.get("task_id") or "")
        role = str(rec.get("role") or "").strip().lower()
        if role in _CONTROL_NON_WORKER_ROLES or role.startswith("brain:"):
            return tid, role, False
        return tid, (role or "worker"), True
    tab_role = str(tab.get("role") or "").strip().upper()
    if str(tab.get("lease_id") or "").strip() or tab_role in ("LEASE", "LEASED"):
        return "", "worker", True
    return "", (tab_role.lower() or "passive"), False


def extract_stuck_worker_tabs(anomalies: list) -> list:
    return [a for a in anomalies if isinstance(a, dict) and a.get("kind") == "dead_stream_stall" and a.get("stuck_worker")]


def detect_dead_stream_stall_anomalies(
    acct_name: str,
    st_doc: dict,
    task_index: Optional[dict] = None,
    idle_threshold_sec: int = DEAD_STREAM_STALL_IDLE_SEC,
) -> list:
    tabs = st_doc.get("tabs") if isinstance(st_doc, dict) and isinstance(st_doc.get("tabs"), list) else []
    anomalies = []
    for tab in tabs:
        if not isinstance(tab, dict) or int(tab.get("active_streams") or 0) != 0:
            continue
        idle_sec = parse_remote_thinking_idle_sec(tab.get("state"))
        if idle_sec is None or idle_sec < idle_threshold_sec:
            continue
        task_id, task_role, is_worker = _classify_stalled_tab(acct_name, tab, task_index)
        anomalies.append({
            "account": acct_name,
            "kind": "dead_stream_stall",
            "idle_sec": idle_sec,
            "active_streams": 0,
            "state": str(tab.get("state") or ""),
            "tab_role": str(tab.get("role") or ""),
            "lease_id": str(tab.get("lease_id") or ""),
            "url": str(tab.get("url") or ""),
            "title": str(tab.get("title") or ""),
            "task_id": task_id,
            "task_role": task_role,
            "stuck_worker": is_worker,
            "count": 1,
            "window_sec": 0,
        })
    return anomalies


def detect_task_dead_stream_stall(
    root: pathlib.Path,
    rec: dict,
    idle_threshold_sec: int = DEAD_STREAM_STALL_IDLE_SEC,
) -> Optional[dict]:
    acct_name = str(rec.get("account") or "").strip()
    if not acct_name:
        return None
    try:
        st_doc = read_account_status(resolve_account(explicit=acct_name, root=root))
    except Exception:
        return None
    rec_lid = str(rec.get("lease_id") or "").strip()
    rec_url = _norm_tab_url(rec.get("chat_url"))
    for stall in detect_dead_stream_stall_anomalies(acct_name, st_doc, idle_threshold_sec=idle_threshold_sec):
        if rec_lid and stall.get("lease_id") == rec_lid:
            return stall
        if rec_url and _norm_tab_url(stall.get("url")) == rec_url:
            return stall
    return None


def is_active_reload_budget_diag(rec: dict, st_doc: Optional[dict]) -> bool:
    """Return True if a reload_budget_exhausted diag still applies to an open tab."""
    rec_url = _norm_tab_url(rec.get("url"))
    if not rec_url or not isinstance(st_doc, dict):
        return True
    tabs = st_doc.get("tabs")
    if not isinstance(tabs, list):
        return True
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        if rec_url in (_norm_tab_url(tab.get("url")), _norm_tab_url(tab.get("intended_url"))):
            state = str(tab.get("state") or "").strip().upper()
            return not state or state == "RELOAD_BUDGET_PAUSED"
    return False
