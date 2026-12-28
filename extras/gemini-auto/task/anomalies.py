import json
import pathlib
import re
import time
from typing import Optional

from account_ctx import read_account_status, resolve_account
from app.diag_store import DIAG_ALERTS_FILENAME, DIAG_FILENAME, extract_chat_id
from task.quota import CONTROL_PLANE_ROLES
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
_CONTROL_NON_WORKER_ROLES = CONTROL_PLANE_ROLES | frozenset({"observer"})
_ZERO_POLICY_DENY_RE = re.compile(r"\b(?:0|zero|no|without)\s+`?POLICY_DECISION_DENY`?\b", re.IGNORECASE)
_POLICY_DENY_TOKEN_RE = re.compile(r"\bPOLICY_DECISION_DENY\b", re.IGNORECASE)
_POLICY_BLOCK_CUE_RE = re.compile(
    r"\b(?:blocked|denied|circuit[- ]?break(?:er|ing)?|fresh session|run manually|cannot (?:run|execute)|"
    r"unable to (?:run|execute)|halted|aborted|tainted|stopped|hit|triggered|failed|error|decision)\b",
    re.IGNORECASE,
)
_CIRCUIT_BREAKER_RE = re.compile(r"\bcircuit[- ]?break(?:er|ing)?\b", re.IGNORECASE)
_CIRCUIT_BREAKER_CTX_RE = re.compile(
    r"\b(?:policy|denied|blocked|fresh session|run manually|tainted|sandbox)\b",
    re.IGNORECASE,
)
_BACKTICK_CMD_RE = re.compile(r"`([^`\n]{3,180})`")
_INLINE_CMD_RE = re.compile(
    r"(?:POLICY_DECISION_DENY\s*(?:on|for|:)\s*|blocked(?:\s+command)?\s*[:\-]\s*|running\s+)([^\n.;]{3,180})",
    re.IGNORECASE,
)
_DEVCTL_WRAP_RE = re.compile(r"^(?:~?/?\.local/bin/)?devctl\s+(?:-(?:C\s+\S+|w)\s+)*--\s*")
_CMD_HEAD_RE = re.compile(r"^[~./A-Za-z0-9_=-]+$")
_LOWER_BIN_RE = re.compile(r"^[a-z][a-z0-9._-]{1,31}$")
_KNOWN_SHELL_BINS = frozenset({
    "devctl", "gtask", "gauto", "gswarm", "ghistory", "git", "gh",
    "python", "python3", "pytest", "make", "go", "npm", "npx", "node",
    "bash", "sh", "zsh", "rg", "grep", "find", "sed", "awk", "cat", "ls",
    "rm", "mv", "cp", "chmod", "chown", "tar", "curl", "wget", "ssh", "scp",
    "rsync", "docker", "systemctl", "journalctl", "env", "timeout", "xargs",
    "sudo", "uv", "pip", "pip3", "cargo", "rustc",
})
_PROSE_STOP_WORDS = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "it", "we", "i", "you", "they",
    "to", "for", "of", "in", "on", "at", "by", "with", "from", "as", "is", "are", "was",
    "were", "be", "been", "has", "have", "had", "do", "does", "did", "will", "would",
    "should", "could", "can", "may", "might", "please", "if", "when", "while", "after",
    "before", "because", "since", "no", "not", "all", "some", "any", "prior", "previous",
    "next", "new", "old", "first", "second", "last", "fixed", "detected", "found", "avoid",
    "use", "try", "check", "see", "note", "warning", "error", "failed", "blocked", "denied",
    "hit", "triggered", "occurs", "occurred", "during", "running", "executing", "observed",
})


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
    alert_rows = _read_jsonl_tail(ctx.state_dir / DIAG_ALERTS_FILENAME)
    diag_rows = _read_jsonl_tail(ctx.state_dir / DIAG_FILENAME)
    for rows in (alert_rows, diag_rows, events_rows[-200:]):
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


def _classify_stalled_record(rec: dict, has_lease: bool, fallback_role: str) -> tuple:
    tid = str(rec.get("task_id") or "")
    role = str(rec.get("role") or "").strip().lower()
    status = str(rec.get("status") or "").strip().upper()
    if role in _CONTROL_NON_WORKER_ROLES or role.startswith(("brain:", "epic:")):
        return tid, role, False
    if not has_lease and status and status != "ACTIVE":
        return tid, (role or fallback_role), False
    return tid, (role or "worker"), True


def _classify_stalled_tab(acct_name: str, tab: dict, task_index: Optional[dict]) -> tuple:
    tab_role = str(tab.get("role") or "").strip().upper()
    has_lease = bool(str(tab.get("lease_id") or "").strip()) or tab_role in ("LEASE", "LEASED")
    fallback = tab_role.lower() or "passive"
    rec = _match_tab_record(acct_name, tab, task_index)
    if rec is not None:
        return _classify_stalled_record(rec, has_lease, fallback)
    return ("", "worker", True) if has_lease else ("", fallback, False)


def extract_stuck_worker_tabs(anomalies: list) -> list:
    return [a for a in anomalies if isinstance(a, dict) and a.get("kind") == "dead_stream_stall" and a.get("stuck_worker")]


def _should_skip_stalled_tab(acct_name: str, tab: dict, task_index: Optional[dict]) -> bool:
    tab_role = str(tab.get("role") or "").strip().upper()
    if bool(str(tab.get("lease_id") or "").strip()) or tab_role in ("LEASE", "LEASED"):
        return False
    if tab_role == "HISTORY":
        return True
    rec = _match_tab_record(acct_name, tab, task_index)
    return rec is not None and str(rec.get("status") or "").strip().upper() == "RELEASED"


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
        if idle_sec is None or idle_sec < idle_threshold_sec or _should_skip_stalled_tab(acct_name, tab, task_index):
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


def _normalize_command_signature(raw_cmd: str) -> str:
    cleaned = " ".join(str(raw_cmd or "").strip().strip("`'\".,").split())
    cleaned = _DEVCTL_WRAP_RE.sub("", cleaned).strip()
    return cleaned[:120]


def _has_shell_arg_signal(tokens: list) -> bool:
    return any(
        tok.startswith("-") or tok in ("&&", "||", "|", ";", ">", "<")
        or "/" in tok or tok.endswith((".py", ".sh"))
        for tok in tokens[1:]
    )


def _looks_like_shell_command(candidate: str) -> bool:
    txt = _normalize_command_signature(candidate)
    if not txt or _POLICY_DENY_TOKEN_RE.search(txt):
        return False
    tokens = txt.split()
    head = tokens[0]
    if head.lower() in _PROSE_STOP_WORDS or not _CMD_HEAD_RE.match(head):
        return False
    if "/" in head or head.endswith((".py", ".sh")) or "=" in head:
        return True
    if head.lower() in _KNOWN_SHELL_BINS:
        return True
    return bool(_LOWER_BIN_RE.match(head) and len(tokens) >= 2 and _has_shell_arg_signal(tokens))


is_valid_command_signature = _looks_like_shell_command


def extract_blocked_command_signature(text: object) -> tuple:
    raw = str(text or "")
    for match in _BACKTICK_CMD_RE.finditer(raw):
        cand = match.group(1).strip()
        if _looks_like_shell_command(cand):
            return cand[:160], _normalize_command_signature(cand)
    inline = _INLINE_CMD_RE.search(raw)
    if inline:
        cand = inline.group(1).strip().strip("`'\".,")
        if _looks_like_shell_command(cand):
            return cand[:160], _normalize_command_signature(cand)
    return "", ""


def detect_policy_tainted(text: object) -> Optional[dict]:
    """Detect outer-sandbox POLICY_DECISION_DENY or circuit-breaker aborts in worker replies."""
    raw = str(text or "").strip()
    if not raw:
        return None
    cleaned = _ZERO_POLICY_DENY_RE.sub("", raw)
    reason = ""
    if _POLICY_DENY_TOKEN_RE.search(cleaned):
        if _POLICY_BLOCK_CUE_RE.search(cleaned) or len(cleaned.split()) <= 12:
            reason = "policy_decision_deny"
    elif _CIRCUIT_BREAKER_RE.search(cleaned) and _CIRCUIT_BREAKER_CTX_RE.search(cleaned):
        reason = "policy_circuit_breaker"
    if not reason:
        return None
    blocked_cmd, signature = extract_blocked_command_signature(cleaned)
    return {
        "kind": "policy_tainted",
        "reason": reason,
        "blocked_command": blocked_cmd,
        "signature": signature,
    }


MISSIONS_ARCHIVE_FILENAME = "missions_archive.jsonl"
ROUTINE_YIELD_WINDOW = 10
ROUTINE_YIELD_MIN_SAMPLES = 5
ROUTINE_YIELD_ALERT_THRESHOLD = 0.60
ROUTINE_YIELD_MIN_PRIORITY = 15


def _routine_yield_outcome(row: dict) -> str:
    status = str(row.get("status") or "").strip().upper()
    if status not in ("DONE", "AUTO_DROPPED"):
        return ""
    if str(row.get("severity") or "").strip().upper() == "P0":
        return ""
    raw_pri = row.get("priority")
    try:
        priority = 50 if raw_pri is None else int(raw_pri)
    except (TypeError, ValueError):
        priority = 50
    return status if priority >= ROUTINE_YIELD_MIN_PRIORITY else ""


def compute_routine_pool_yield(
    root: pathlib.Path,
    window: int = ROUTINE_YIELD_WINDOW,
    min_samples: int = ROUTINE_YIELD_MIN_SAMPLES,
    threshold: float = ROUTINE_YIELD_ALERT_THRESHOLD,
) -> dict:
    """Compute rolling routine (priority >= 15) merge yield over missions_archive.jsonl."""
    win = max(1, int(window))
    min_req = max(1, int(min_samples))
    rows = _read_jsonl_tail(pathlib.Path(root) / MISSIONS_ARCHIVE_FILENAME, max_lines=max(200, win * 20))
    outcomes = [out for row in rows if (out := _routine_yield_outcome(row))]
    recent = outcomes[-win:]
    merged = sum(1 for st in recent if st == "DONE")
    auto_dropped = sum(1 for st in recent if st == "AUTO_DROPPED")
    sample_count = merged + auto_dropped
    yield_ratio = round(merged / sample_count, 4) if sample_count > 0 else 1.0
    alert = sample_count >= min_req and yield_ratio < float(threshold)
    return {
        "window": win,
        "sample_count": sample_count,
        "merged": merged,
        "auto_dropped": auto_dropped,
        "yield_ratio": yield_ratio,
        "alert": alert,
    }


def build_routine_yield_anomaly(summary: dict) -> Optional[dict]:
    """Return routine_yield_degraded anomaly payload when routine_pool_yield alert is active."""
    if not isinstance(summary, dict) or not summary.get("alert"):
        return None
    return {
        "account": "host",
        "kind": "routine_yield_degraded",
        "count": int(summary.get("auto_dropped") or 0),
        "window_sec": 0,
        "window": int(summary.get("window") or ROUTINE_YIELD_WINDOW),
        "sample_count": int(summary.get("sample_count") or 0),
        "merged": int(summary.get("merged") or 0),
        "auto_dropped": int(summary.get("auto_dropped") or 0),
        "yield_ratio": float(summary.get("yield_ratio") or 0.0),
    }


def append_routine_yield_anomaly(root: pathlib.Path, anomalies: list) -> dict:
    """Compute routine_pool_yield and append routine_yield_degraded anomaly when degraded."""
    summary = compute_routine_pool_yield(root)
    anom = build_routine_yield_anomaly(summary)
    if anom is not None:
        anomalies.append(anom)
    return summary


SUBMIT_UNCONFIRMED_WINDOW_SEC = 3600
SUBMIT_UNCONFIRMED_THRESHOLD = 3


def _classify_submit_unconfirmed_rec(rec: object) -> str:
    if not isinstance(rec, dict):
        return ""
    kind = str(rec.get("kind") or "").strip().lower()
    reason = str(rec.get("reason") or "").strip().lower()
    if kind == "submit_not_confirmed" or reason == "submit_not_confirmed":
        return "submit_not_confirmed"
    if kind.startswith("zombie_blank_tab_") or reason.startswith("zombie_blank_tab_"):
        return "zombie_blank_tab"
    return ""


def _tally_submit_unconfirmed_rows(acct_name: str, rows: list, seen: set, counts: dict) -> None:
    for idx, rec in enumerate(rows or ()):
        bucket = _classify_submit_unconfirmed_rec(rec)
        if not bucket:
            continue
        lid = str(rec.get("lease_id") or "").strip()
        dedup_key = (acct_name, bucket, lid) if lid else (acct_name, bucket, str(rec.get("epoch") or rec.get("ts") or idx))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        counts[bucket] += 1
        if acct_name:
            counts["accounts"].add(acct_name)


def detect_repeated_submit_unconfirmed(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    threshold: int = SUBMIT_UNCONFIRMED_THRESHOLD,
    window_sec: int = SUBMIT_UNCONFIRMED_WINDOW_SEC,
    extra_events: Optional[list] = None,
) -> Optional[dict]:
    """Scan recent diagnostics/events for >=3 submit_not_confirmed or zombie_blank_tab_* hits within 1h."""
    from account_ctx import list_accounts
    from app.diag_store import LogQuery, query_logs

    ts_now = time.time() if now_ts is None else float(now_ts)
    win = max(60, int(window_sec))
    seen: set = set()
    counts = {"submit_not_confirmed": 0, "zombie_blank_tab": 0, "accounts": set()}
    for acct in list_accounts(root=pathlib.Path(root)):
        rows = query_logs(acct.state_dir, LogQuery(since_sec=win, limit=500), now=ts_now)
        _tally_submit_unconfirmed_rows(acct.name, rows, seen, counts)
    for rec in extra_events or ():
        acct_name = str(rec.get("account") or "").strip() if isinstance(rec, dict) else ""
        _tally_submit_unconfirmed_rows(acct_name, [rec], seen, counts)
    sub_cnt = counts["submit_not_confirmed"]
    zom_cnt = counts["zombie_blank_tab"]
    total = sub_cnt + zom_cnt
    if total < max(1, int(threshold)):
        return None
    accounts = sorted(counts["accounts"])
    return {
        "kind": "repeated_submit_unconfirmed",
        "count": total,
        "submit_not_confirmed_count": sub_cnt,
        "zombie_blank_tab_count": zom_cnt,
        "accounts": accounts,
        "window_sec": win,
        "detail": (
            f"{total} unconfirmed submit / blank-tab zombie event(s) in {win}s "
            f"(submit_not_confirmed={sub_cnt}, zombie_blank_tab={zom_cnt}, accounts={accounts})"
        ),
    }
