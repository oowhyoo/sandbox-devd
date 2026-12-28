"""Silent-friction cold-start audit & sandbox-vs-host telemetry gap detection."""

import json
import pathlib
import re
from typing import Optional

from history.client import extract_chat_id_from_url
from task.mission import _is_self_infra_card, read_missions_with_archive
from task.prompt_health import (
    analyze_prompt_health,
    format_prompt_health_summary,
    record_prompt_health_dispatch,
    summarize_prompt_health,
)
from task.store import TaskStore, parse_iso_ts

DEFAULT_DEVD_AUDIT_PATH = pathlib.Path.home() / ".local" / "share" / "devd" / "audit.jsonl"
DONE_SAMPLE_COUNT = 2
DONE_SAMPLE_MAX_TURNS = 3
SCOPE_DROP_SCAN_LIMIT = 20
SILENT_FRICTION_MIN_NONZERO_EXITS = 2
SILENT_FRICTION_MIN_RETRIES = 2
SILENT_FRICTION_MIN_RETRY_GAP = 2
SILENT_FRICTION_MIN_GAP = 3
SILENT_FRICTION_MIN_GAP_RATIO = 2.0
SESSION_WINDOW_SLACK_SEC = 120

_SID_RE = re.compile(r"/working_dir/c_([0-9a-f]{8,32})\b", re.IGNORECASE)
_NONZERO_EXIT_RE = re.compile(
    r"(?:exited with code\s+[1-9]\d*|exit[_\s]?code[\s:=]+[1-9]\d*|rc=[1-9]\d*"
    r"|command not found|no such file or directory|permission denied)",
    re.IGNORECASE,
)
_TOOL_TRACE_RE = re.compile(
    r"(?:execute_bash|run_command|~/.local/bin/devctl|\bdevctl\b|\bwhich\s+\w+|\bcommand\s+-v\b)",
    re.IGNORECASE,
)
_CONFIRM_PROMPT_RE = re.compile(r"are you sure you want to proceed with this action", re.IGNORECASE)

_WARMUP_RULES = (
    (
        "missing_path_devctl",
        re.compile(
            r"(?:devctl:\s*(?:command )?not found|which\s+devctl|command\s+-v\s+devctl"
            r"|export\s+PATH=[^\n]*\.local/bin|ls\s+[^\n]*\.local/bin)",
            re.IGNORECASE,
        ),
        "Invoke ~/.local/bin/devctl directly or add ~/.local/bin to sandbox PATH in bootstrap.",
    ),
    (
        "help_or_version_probe",
        re.compile(r"(?:devctl\s+--(?:help|version)\b|gtask\s+--help\b)", re.IGNORECASE),
        "Keep core devctl/gtask flags in concise SKILL.md pointer; drop cold-start --help probes.",
    ),
    (
        "redundant_env_probe",
        re.compile(r"(?:\b(?:printenv|echo\s+\$PATH|uname\s+-a)\b|\bwhich\s+(?:python3|git|node)\b)", re.IGNORECASE),
        "Drop redundant cold-start PATH/env discovery probes in opening turns.",
    ),
    (
        "sandbox_retry_loop",
        re.compile(r"(?:policy_decision_deny|retrying|attempt\s+[2-9]|fallback\s+to\s+spool)", re.IGNORECASE),
        "Route atomic devctl/spool commands on turn 1 to eliminate early retry loops.",
    ),
)

_FIX_BY_PATTERN = {name: fix for name, _, fix in _WARMUP_RULES}
_SCOPE_DROP_FIX = "Block partial-DONE scope drops in L2 SPEC_AXIS; install user-space tools in ~/tools/ or PARK."
_ZH_NEG_PREFIX_RE = re.compile(r"(?:无需|不需要|无任何|无|零|清理|消除|解决)\s*$")
_EN_NEG_PREFIX_RE = re.compile(r"(?:\b(?:0|zero|no|none|not|without|never)\s+)$", re.IGNORECASE)
_SCOPE_DROP_RULES = (
    ("human_deferral_zh", re.compile(r"(?:需要?人工|待人工|人工介入|人工复核)"), _ZH_NEG_PREFIX_RE),
    ("unresolved_leftover_zh", re.compile(r"遗留"), _ZH_NEG_PREFIX_RE),
    ("missing_tool_zh", re.compile(r"(?:未安装|未能运行|无法运行)"), None),
    ("hook_blocked_zh", re.compile(r"(?:钩子拦截|hook\s*拦截|被\s*hook\s*拦截)", re.IGNORECASE), None),
    ("not_installed_en", re.compile(r"\bnot\s+installed\b", re.IGNORECASE), None),
    (
        "skipped_en",
        re.compile(
            r"(?:\b(?:tests?|suites?|checks?|verification|verify|harness|lint(?:er|ing)?|e2e|integration|unit|"
            r"build|gates?|steps?|cases?|specs?|benchmarks?|migrations?|audits?|coverage|"
            r"playwright|cargo|pytest|unittest|[1-9]\d*)\s+(?:was\s+|were\s+|got\s+|been\s+)?skipped\b"
            r"|\bskipped\s+(?:(?:the|some|all|remaining|additional|optional|extra|other|slow|flaky|live|full|local|remote)\s+){0,2}"
            r"(?:tests?|suites?|checks?|verification|verify|harness|lint(?:er|ing)?|e2e|integration|"
            r"unit|build|gates?|steps?|cases?|specs?|benchmarks?|migrations?|audits?|coverage|because|due\s+to|for\s+now|pending)\b)",
            re.IGNORECASE,
        ),
        _EN_NEG_PREFIX_RE,
    ),
    ("deferred_to_human_en", re.compile(r"\bdeferred\s+to\s+human\b", re.IGNORECASE), _EN_NEG_PREFIX_RE),
    ("manual_review_en", re.compile(r"\bmanual\s+review\b", re.IGNORECASE), _EN_NEG_PREFIX_RE),
)


def _is_policy_deny_record(rec: dict) -> bool:
    for key in ("decision", "policy_decision", "outcome", "kind"):
        if "DENY" in str(rec.get(key) or "").upper():
            return True
    return False


def _is_nonzero_exit(rec: dict) -> bool:
    code = rec.get("exit_code")
    return isinstance(code, int) and not isinstance(code, bool) and code != 0


def _parse_audit_line(line: str) -> Optional[dict]:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return None
    return rec if isinstance(rec, dict) else None


_SPOOL_404_ERR_TOKENS = ("file not found", "no such file", "404")


def _is_not_found_status(rec: dict) -> bool:
    http_status = rec.get("http_status")
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        return http_status == 404
    if http_status is not None:
        return str(http_status).strip() == "404"
    if not _is_nonzero_exit(rec):
        return False
    err_text = str(rec.get("err") or "").lower()
    return any(tok in err_text for tok in _SPOOL_404_ERR_TOKENS)


_SPOOL_POLL_SHELL_OPS = frozenset({"run-shell", "run-argv"})
_SPOOL_INBOX_OPS = frozenset({"write_file", "push"})
_SPOOL_POLL_CMD_RE = re.compile(r"(?:^|[\s;&|])(?:test\s+-[a-z]|stat|ls)\b", re.IGNORECASE)
_SPOOL_OUTBOX_DIR_RE = re.compile(r"spool/outbox(?:/|\s|$)", re.IGNORECASE)
_SPOOL_INBOX_DIR_RE = re.compile(r"spool/inbox(?:/|\s|$)", re.IGNORECASE)
_JSON_BASENAME_RE = re.compile(r"([^\s/\\]+\.json)\b", re.IGNORECASE)
_SPOOL_REPEAT_POLL_MIN = 3
_HEX_16_SID_RE = re.compile(r"^[0-9a-f]{16}$", re.IGNORECASE)


def _bare_json_read_target(rec: dict) -> str:
    op = str(rec.get("op") or rec.get("tool") or rec.get("cmd") or "").strip().lower()
    if op != "read_file" or not _is_not_found_status(rec):
        return ""
    raw = str(rec.get("cmd_head") or rec.get("path") or "").strip()
    if not raw or any(ch in raw for ch in ("/", "\\", " ", "\t")):
        return ""
    low = raw.lower()
    return low if low.endswith(".json") else ""


def _rec_op_name(rec: dict) -> str:
    return str(rec.get("op") or rec.get("tool") or rec.get("cmd") or "").strip().lower()


def _extract_spool_inbox_basenames(rec: dict) -> set:
    if _rec_op_name(rec) not in _SPOOL_INBOX_OPS:
        return set()
    blob = " ".join(str(rec.get(k) or "") for k in ("cwd", "cmd_head", "path")).replace("\\", "/").lower()
    if not _SPOOL_INBOX_DIR_RE.search(blob):
        return set()
    return {m.group(1).lower() for m in _JSON_BASENAME_RE.finditer(blob)}


def _collect_spool_poll_basenames(records: list) -> set:
    inbox_jobs = set()
    read_404_counts = {}
    for rec in records:
        if str(rec.get("record_kind") or "").strip() == "client_timing":
            continue
        inbox_jobs.update(_extract_spool_inbox_basenames(rec))
        bare = _bare_json_read_target(rec)
        if bare:
            read_404_counts[bare] = read_404_counts.get(bare, 0) + 1
    repeated = {name for name, cnt in read_404_counts.items() if cnt >= _SPOOL_REPEAT_POLL_MIN}
    return inbox_jobs | repeated


def _is_shell_spool_404(rec: dict) -> bool:
    code = rec.get("exit_code")
    is_exit_1 = isinstance(code, int) and not isinstance(code, bool) and code == 1
    cmd_text = " ".join(str(rec.get(k) or "") for k in ("cmd_head", "cmd")).lower()
    return is_exit_1 and bool(_SPOOL_POLL_CMD_RE.search(cmd_text))


def _is_spool_outbox_404_poll(rec: dict, known_basenames: Optional[set] = None) -> bool:
    op = _rec_op_name(rec)
    path_blob = " ".join(str(rec.get(k) or "") for k in ("cwd", "cmd_head", "path", "err")).replace("\\", "/").lower()
    if not _SPOOL_OUTBOX_DIR_RE.search(path_blob):
        bare = _bare_json_read_target(rec) if (known_basenames and op == "read_file") else ""
        return bool(bare and bare in known_basenames)
    if op == "read_file":
        return _is_not_found_status(rec)
    return op in _SPOOL_POLL_SHELL_OPS and _is_shell_spool_404(rec)


def _norm_sid(raw: object) -> str:
    s = str(raw or "").strip().lower()
    return s[2:] if s.startswith("c_") and len(s) > 2 else s


def _task_record_sids(rec: object) -> set:
    if not isinstance(rec, dict):
        return set()
    found = set()
    sid = _norm_sid(rec.get("sid"))
    if sid:
        found.add(sid)
    url_sid = _norm_sid(extract_chat_id_from_url(str(rec.get("chat_url") or "")))
    if url_sid and _HEX_16_SID_RE.match(url_sid):
        found.add(url_sid)
    return found


def collect_known_norn_sids(root: pathlib.Path) -> set:
    """Collect normalized Norn task session IDs (sids) from TaskStore and missions."""
    sids = set()
    base = pathlib.Path(root)
    try:
        tasks = TaskStore(root=base).list_tasks()
    except Exception:
        tasks = []
    for rec in tasks:
        sids.update(_task_record_sids(rec))
    for mission in read_missions_with_archive(base):
        if not isinstance(mission, dict):
            continue
        for key in ("sid", "last_sid"):
            sid = _norm_sid(mission.get(key))
            if sid:
                sids.add(sid)
    return sids


def _accumulate_audit_record(
    summary: dict,
    rec: dict,
    allowed_sids: Optional[set] = None,
    spool_basenames: Optional[set] = None,
) -> None:
    if str(rec.get("record_kind") or "").strip() == "client_timing":
        summary["excluded_client_timing"] += 1
        return
    if _is_spool_outbox_404_poll(rec, known_basenames=spool_basenames):
        summary["spool_poll_404_count"] += 1
        return
    if allowed_sids is not None and _norm_sid(rec.get("sid")) not in allowed_sids:
        summary["external_records"] += 1
        if _is_nonzero_exit(rec):
            summary["external_nonzero_exits"] += 1
        return
    summary["records_analyzed"] += 1
    if _is_policy_deny_record(rec):
        summary["policy_denies"] += 1
    if not _is_nonzero_exit(rec):
        return
    summary["nonzero_exits"] += 1
    tool_name = str(rec.get("tool") or rec.get("op") or rec.get("cmd") or "").strip()
    if tool_name == "edit_file":
        summary["edit_failures"] += 1


def summarize_devd_audit(
    audit_path: pathlib.Path = DEFAULT_DEVD_AUDIT_PATH,
    max_lines: int = 500,
    norn_sids: Optional[set] = None,
) -> dict:
    """Summarize devd audit.jsonl excluding client_timing, spool 404 polls, and optional non-Norn sids."""
    summary = {
        "path": str(audit_path),
        "records_analyzed": 0,
        "excluded_client_timing": 0,
        "spool_poll_404_count": 0,
        "external_records": 0,
        "external_nonzero_exits": 0,
        "policy_denies": 0,
        "nonzero_exits": 0,
        "edit_failures": 0,
        "devd_error_rate": 0.0,
    }
    if not audit_path.is_file() or max_lines <= 0:
        return summary
    try:
        lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return summary
    allowed = {_norm_sid(s) for s in norn_sids if _norm_sid(s)} if norn_sids is not None else None
    records = [r for r in (_parse_audit_line(line) for line in lines) if r is not None]
    spool_basenames = _collect_spool_poll_basenames(records)
    for rec in records:
        _accumulate_audit_record(summary, rec, allowed_sids=allowed, spool_basenames=spool_basenames)
    analyzed = summary["records_analyzed"]
    summary["devd_error_rate"] = round(summary["nonzero_exits"] / analyzed, 4) if analyzed > 0 else 0.0
    return summary


def load_devd_audit_records(audit_path: pathlib.Path = DEFAULT_DEVD_AUDIT_PATH, max_lines: int = 2000) -> list:
    """Load non-client_timing records from devd audit.jsonl."""
    if not audit_path.is_file() or max_lines <= 0:
        return []
    try:
        lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return []
    records = []
    for line in lines:
        rec = _parse_audit_line(line)
        if rec is None:
            continue
        if str(rec.get("record_kind") or "").strip() == "client_timing":
            continue
        records.append(rec)
    return records


def _scan_warmup_patterns(text: str, found: set) -> None:
    if not text:
        return
    for name, regex, _ in _WARMUP_RULES:
        if regex.search(text):
            found.add(name)


def _normalize_cmd_head(raw: str) -> str:
    tokens = str(raw or "").strip().split()
    return " ".join(tokens[:2]).lower() if tokens else ""


def _extract_structured_tool_signals(calls: list, state: dict) -> None:
    prev_failed = False
    for call in calls:
        if not isinstance(call, dict):
            continue
        state["sandbox_tool_calls"] += 1
        cmd = str(call.get("command") or call.get("cmd") or call.get("tool") or call.get("name") or "")
        detail = f"{cmd}\n{call.get('stderr') or ''}\n{call.get('output') or ''}"
        _scan_warmup_patterns(detail, state["warmup_patterns"])
        head = _normalize_cmd_head(cmd)
        is_fail = _is_nonzero_exit(call) or bool(_NONZERO_EXIT_RE.search(detail))
        if is_fail:
            state["early_nonzero_exits"] += 1
        if prev_failed or (head and head in state["seen_heads"]):
            state["early_retries"] += 1
        if head:
            state["seen_heads"].add(head)
        prev_failed = is_fail


def _extract_text_turn_signals(turn: dict, state: dict) -> None:
    role = str(turn.get("role") or "").strip().lower()
    text = f"{turn.get('markdown') or ''}\n{turn.get('thoughts') or ''}".strip()
    if not text:
        return
    if not state["detected_sid"]:
        match = _SID_RE.search(text)
        if match:
            state["detected_sid"] = match.group(1).lower()
    if role == "user":
        return
    _scan_warmup_patterns(text, state["warmup_patterns"])
    if turn.get("tool_calls"):
        return
    hits = len(_TOOL_TRACE_RE.findall(text))
    if _CONFIRM_PROMPT_RE.search(text):
        hits = max(hits, 1)
    state["sandbox_tool_calls"] += hits
    err_hits = len(_NONZERO_EXIT_RE.findall(text))
    state["early_nonzero_exits"] += err_hits
    if err_hits >= 2 or (err_hits >= 1 and len(state["warmup_patterns"]) >= 1):
        state["early_retries"] += max(1, err_hits - 1)


def extract_opening_turn_signals(chat: dict, max_turns: int = DONE_SAMPLE_MAX_TURNS) -> dict:
    """Extract sandbox-side opening-turn tool calls, retries, exits, and warmup cues."""
    limit = max(1, int(max_turns))
    turns = [t for t in (chat.get("turns") or []) if isinstance(t, dict)][:limit]
    state = {
        "sandbox_tool_calls": 0,
        "early_nonzero_exits": 0,
        "early_retries": 0,
        "warmup_patterns": set(),
        "seen_heads": set(),
        "detected_sid": str(chat.get("sid") or "").strip().lower(),
    }
    top_calls = chat.get("tool_calls")
    if isinstance(top_calls, list):
        opening_calls = [
            c for c in top_calls
            if isinstance(c, dict) and int(c.get("turn_index", c.get("turn", 0)) or 0) < limit
        ]
        _extract_structured_tool_signals(opening_calls, state)
    for turn in turns:
        t_calls = turn.get("tool_calls")
        if isinstance(t_calls, list) and t_calls:
            _extract_structured_tool_signals(t_calls, state)
        _extract_text_turn_signals(turn, state)
    return {
        "turns_inspected": len(turns),
        "sandbox_tool_calls": state["sandbox_tool_calls"],
        "early_nonzero_exits": state["early_nonzero_exits"],
        "early_retries": state["early_retries"],
        "warmup_patterns": sorted(state["warmup_patterns"]),
        "detected_sid": state["detected_sid"],
    }


def _record_in_window(rec: dict, start_ts: Optional[float], end_ts: Optional[float], slack: int) -> bool:
    if start_ts is None and end_ts is None:
        return True
    ts = parse_iso_ts(rec.get("ts"))
    if ts is None:
        return False
    if start_ts is not None and ts < (start_ts - slack):
        return False
    if end_ts is not None and ts > (end_ts + slack):
        return False
    return True


def _clean_audit_records(audit_records: list) -> list:
    out = []
    for rec in audit_records or []:
        if isinstance(rec, dict) and str(rec.get("record_kind") or "").strip() != "client_timing":
            out.append(rec)
    return out


def _match_session_audit_records(audit_records: list, sid: str, worktree_path: str, window: tuple) -> list:
    start_ts, end_ts, slack = window
    clean = _clean_audit_records(audit_records)
    if sid:
        return [r for r in clean if str(r.get("sid") or "").strip().lower() == sid]
    if worktree_path:
        norm = worktree_path.rstrip("/")
        scoped = [r for r in clean if str(r.get("cwd") or "").rstrip("/").startswith(norm)]
        return [r for r in scoped if _record_in_window(r, start_ts, end_ts, slack)]
    if start_ts is not None or end_ts is not None:
        return [r for r in clean if _record_in_window(r, start_ts, end_ts, slack)]
    return clean


def _evaluate_gap_reasons(signals: dict, devd_hits: int, devd_nonzero: int, cfg: dict) -> list:
    reasons = []
    sandbox_calls = signals["sandbox_tool_calls"]
    gap = max(0, sandbox_calls - devd_hits)
    ratio = round(sandbox_calls / max(1, devd_hits), 2) if sandbox_calls > 0 else 0.0
    min_exits = int(cfg.get("min_nonzero_exits") or SILENT_FRICTION_MIN_NONZERO_EXITS)
    min_retries = int(cfg.get("min_retries") or SILENT_FRICTION_MIN_RETRIES)
    min_retry_gap = int(cfg.get("min_retry_gap") or SILENT_FRICTION_MIN_RETRY_GAP)
    min_gap = int(cfg.get("min_gap") or SILENT_FRICTION_MIN_GAP)
    min_ratio = float(cfg.get("min_gap_ratio") or SILENT_FRICTION_MIN_GAP_RATIO)
    if signals["early_nonzero_exits"] >= min_exits and signals["early_nonzero_exits"] > devd_nonzero:
        reasons.append("early_nonzero_exits_hidden_from_devd")
    if signals["early_retries"] >= min_retries and gap >= min_retry_gap:
        reasons.append("early_sandbox_retries_exceed_devd")
    if gap >= min_gap and ratio >= min_ratio:
        reasons.append("tool_calls_exceed_devd_hits")
    return reasons


def detect_sandbox_devd_gap(chat: dict, audit_records: list, opts: Optional[dict] = None) -> dict:
    """Compare exported session opening-turn traces against host devd audit.jsonl hits."""
    cfg = opts if isinstance(opts, dict) else {}
    max_turns = int(cfg.get("max_turns") or DONE_SAMPLE_MAX_TURNS)
    signals = extract_opening_turn_signals(chat if isinstance(chat, dict) else {}, max_turns=max_turns)
    sid = str(cfg.get("sid") or signals["detected_sid"] or "").strip().lower()
    worktree_path = str(cfg.get("worktree_path") or "").strip()
    start_ts = cfg.get("start_ts") if isinstance(cfg.get("start_ts"), (int, float)) else parse_iso_ts(cfg.get("created_at"))
    end_ts = cfg.get("end_ts") if isinstance(cfg.get("end_ts"), (int, float)) else parse_iso_ts(cfg.get("updated_at"))
    slack = int(cfg.get("window_slack_sec") if cfg.get("window_slack_sec") is not None else SESSION_WINDOW_SLACK_SEC)
    matched = _match_session_audit_records(audit_records, sid, worktree_path, (start_ts, end_ts, slack))
    devd_hits = len(matched)
    devd_nonzero = sum(1 for r in matched if _is_nonzero_exit(r))
    sandbox_calls = signals["sandbox_tool_calls"]
    telemetry_gap = max(0, sandbox_calls - devd_hits)
    gap_ratio = round(sandbox_calls / max(1, devd_hits), 2) if sandbox_calls > 0 else 0.0
    reasons = _evaluate_gap_reasons(signals, devd_hits, devd_nonzero, cfg)
    return {
        "turns_inspected": signals["turns_inspected"],
        "sandbox_tool_calls": sandbox_calls,
        "devd_hits": devd_hits,
        "devd_nonzero_exits": devd_nonzero,
        "telemetry_gap": telemetry_gap,
        "gap_ratio": gap_ratio,
        "early_nonzero_exits": signals["early_nonzero_exits"],
        "early_retries": signals["early_retries"],
        "warmup_patterns": signals["warmup_patterns"],
        "detected_sid": sid,
        "flagged": bool(reasons),
        "reasons": reasons,
    }


def _load_exported_chat_json(root: pathlib.Path, account: str, chat_id: str) -> Optional[dict]:
    if not chat_id:
        return None
    candidates = []
    if account:
        candidates.append(root / "accounts" / account / "history" / "chats" / f"{chat_id}.json")
    accounts_dir = root / "accounts"
    if not candidates and accounts_dir.is_dir():
        candidates.extend(sorted(accounts_dir.glob(f"*/history/chats/{chat_id}.json")))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict):
            return doc
    return None


def _is_eligible_done_mission(mission: object, exclude_ids: set) -> bool:
    if not isinstance(mission, dict):
        return False
    mid = str(mission.get("id") or "").strip()
    if _is_self_infra_card(mid) or str(mission.get("status") or "").strip().upper() != "DONE":
        return False
    tid = str(mission.get("last_task_id") or "").strip()
    return bool(tid and tid not in exclude_ids)


def _dedup_ordered_candidates(ordered: list, limit: int) -> list:
    seen = set()
    selected = []
    for _, _, mission in ordered:
        tid = str(mission.get("last_task_id") or "").strip()
        if tid in seen:
            continue
        seen.add(tid)
        selected.append(mission)
        if len(selected) >= limit:
            break
    return selected


def _collect_done_candidates(root: pathlib.Path, exclude_ids: set, limit: int) -> list:
    ordered = []
    for idx, m in enumerate(read_missions_with_archive(root)):
        if not _is_eligible_done_mission(m, exclude_ids):
            continue
        ts = parse_iso_ts(m.get("completed_at")) or parse_iso_ts(m.get("last_run_at")) or float(idx)
        ordered.append((ts, idx, m))
    ordered.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return _dedup_ordered_candidates(ordered, limit)


def _sample_single_done_task(root: pathlib.Path, cand: dict, audit_records: list, cfg: dict) -> dict:
    store = cfg["store"]
    tid = str(cand.get("last_task_id") or "").strip()
    trec = store.get_task(tid) or {}
    account = str(trec.get("account") or cand.get("last_account") or "").strip()
    chat_url = str(trec.get("chat_url") or "").strip()
    chat_id = extract_chat_id_from_url(chat_url) or ""
    loader = cfg.get("export_loader")
    chat = loader(account, chat_id, trec) if callable(loader) else _load_exported_chat_json(root, account, chat_id)
    base = {
        "mission_id": str(cand.get("id") or "").strip(),
        "task_id": tid,
        "account": account,
        "chat_id": chat_id,
        "exported": chat is not None,
    }
    if chat is None:
        base.update({"flagged": False, "needs_export": True, "reasons": [], "warmup_patterns": []})
        return base
    gap_opts = {
        "max_turns": cfg.get("max_turns") or DONE_SAMPLE_MAX_TURNS,
        "worktree_path": str(cand.get("worktree_path") or "").strip(),
        "created_at": trec.get("created_at") or cand.get("last_run_at"),
        "updated_at": trec.get("updated_at") or cand.get("completed_at"),
        "sid": trec.get("sid") or "",
    }
    base.update(detect_sandbox_devd_gap(chat, audit_records, opts=gap_opts))
    base["needs_export"] = False
    return base


def _aggregate_warmup_fixes(samples: list) -> tuple:
    counts = {}
    flagged_patterns = set()
    for sample in samples:
        if not sample.get("exported"):
            continue
        for pat in sample.get("warmup_patterns") or []:
            counts[pat] = counts.get(pat, 0) + 1
            if sample.get("flagged"):
                flagged_patterns.add(pat)
    recurring = sorted(pat for pat, cnt in counts.items() if cnt >= 2)
    fix_keys = recurring or sorted(flagged_patterns)
    fixes = [_FIX_BY_PATTERN[k] for k in fix_keys if k in _FIX_BY_PATTERN][:3]
    return counts, recurring, fixes


def _resolve_sample_config(root: pathlib.Path, opts: Optional[dict]) -> tuple:
    cfg = dict(opts) if isinstance(opts, dict) else {}
    sample_size = max(1, min(5, int(cfg.get("sample_size") or DONE_SAMPLE_COUNT)))
    max_turns = max(1, int(cfg.get("max_turns") or DONE_SAMPLE_MAX_TURNS))
    raw_excl = [] if cfg.get("include_already_sampled") else (cfg.get("exclude_task_ids") or [])
    exclude_ids = {str(t).strip() for t in raw_excl if str(t).strip()}
    audit_path = pathlib.Path(cfg["devd_audit_path"]) if cfg.get("devd_audit_path") else DEFAULT_DEVD_AUDIT_PATH
    audit_records = cfg.get("audit_records")
    if audit_records is None:
        audit_records = load_devd_audit_records(audit_path)
    cfg["store"] = TaskStore(root=root)
    cfg["max_turns"] = max_turns
    return cfg, sample_size, max_turns, exclude_ids, audit_records


def _rule_matches_unnegated(text: str, regex, neg_re) -> bool:
    for match in regex.finditer(text):
        if neg_re is None:
            return True
        prefix = text[max(0, match.start() - 16):match.start()]
        if not neg_re.search(prefix):
            return True
    return False


def find_scope_drop_signals(text: str) -> list:
    """Return deterministic silent_scope_drop pattern names matched in DONE notes."""
    if not text:
        return []
    return [name for name, regex, neg_re in _SCOPE_DROP_RULES if _rule_matches_unnegated(text, regex, neg_re)]


def _eligible_scope_drop_mission_id(mission: object, exclude_ids: set) -> str:
    if not isinstance(mission, dict):
        return ""
    mid = str(mission.get("id") or "").strip()
    if not mid or mid in exclude_ids or _is_self_infra_card(mid):
        return ""
    return mid if str(mission.get("status") or "").strip().upper() == "DONE" else ""


def _dedup_ordered_by_mid(ordered: list, limit: int) -> list:
    seen, selected = set(), []
    for _, _, mid, mission in ordered:
        if mid in seen:
            continue
        seen.add(mid)
        selected.append(mission)
        if len(selected) >= limit:
            break
    return selected


def _collect_recent_done_missions_for_notes(root: pathlib.Path, exclude_ids: set, limit: int) -> list:
    ordered = []
    for idx, m in enumerate(read_missions_with_archive(root)):
        mid = _eligible_scope_drop_mission_id(m, exclude_ids)
        if not mid:
            continue
        ts = parse_iso_ts(m.get("completed_at")) or parse_iso_ts(m.get("last_run_at")) or float(idx)
        ordered.append((ts, idx, mid, m))
    ordered.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return _dedup_ordered_by_mid(ordered, limit)


_CLEAN_SPEC_AXIS_PASS_RE = re.compile(r"\bSPEC_AXIS\s*:?\s*PASS\b", re.IGNORECASE)
_AXIS_FAIL_RE = re.compile(r"\b(?:SPEC_AXIS|STANDARDS_AXIS)\s*:?\s*FAIL\b", re.IGNORECASE)


def _is_clean_spec_axis_pass_note(text: str) -> bool:
    return bool(text and _CLEAN_SPEC_AXIS_PASS_RE.search(text) and not _AXIS_FAIL_RE.search(text))


def _match_scope_drop_field(text: str, allow_suppress: bool) -> list:
    hits = find_scope_drop_signals(text)
    if allow_suppress and _is_clean_spec_axis_pass_note(text):
        return [pat for pat in hits if pat != "skipped_en"]
    return list(hits)


def _build_scope_drop_sample(mission: dict) -> Optional[dict]:
    notes = str(mission.get("notes") or "").strip()
    vnotes = str(mission.get("verification_notes") or "").strip()
    note_text = "\n".join(p for p in (notes, vnotes) if p)
    allow_suppress = not _AXIS_FAIL_RE.search(note_text)
    matched = _match_scope_drop_field(notes, allow_suppress)
    for pat in _match_scope_drop_field(vnotes, allow_suppress):
        if pat not in matched:
            matched.append(pat)
    if not matched:
        return None
    return {
        "mission_id": str(mission.get("id") or "").strip(),
        "task_id": str(mission.get("last_task_id") or "").strip(),
        "matched_patterns": matched,
        "excerpt": " ".join(note_text.split())[:160],
        "completed_at": str(mission.get("completed_at") or "").strip(),
    }


def detect_silent_scope_drops(root: pathlib.Path, opts: Optional[dict] = None) -> dict:
    """Scan recent archived/active DONE mission notes for unresolved silent scope drops."""
    cfg = opts if isinstance(opts, dict) else {}
    limit = max(1, min(100, int(cfg.get("limit") or SCOPE_DROP_SCAN_LIMIT)))
    raw_excl = [] if cfg.get("include_already_sampled") else (cfg.get("exclude_mission_ids") or [])
    exclude_ids = {str(m).strip() for m in raw_excl if str(m).strip()}
    candidates = _collect_recent_done_missions_for_notes(root, exclude_ids, limit)
    samples = [s for s in (_build_scope_drop_sample(m) for m in candidates) if s is not None]
    return {
        "scanned_count": len(candidates),
        "count": len(samples),
        "mission_ids": [s["mission_id"] for s in samples],
        "samples": samples,
    }


def build_silent_friction_state_snapshot(sf: dict) -> dict:
    """Build compact persistent state summary of the latest silent_friction scan."""
    return {
        "sampled_count": int(sf.get("sampled_count") or 0),
        "exported_count": int(sf.get("exported_count") or 0),
        "flagged_count": int(sf.get("flagged_count") or 0),
        "flagged_task_ids": list(sf.get("flagged_task_ids") or []),
        "recurring_warmup_patterns": list(sf.get("recurring_warmup_patterns") or []),
        "silent_scope_drop_count": int(sf.get("silent_scope_drop_count") or 0),
        "silent_scope_drop_mission_ids": list(sf.get("silent_scope_drop_mission_ids") or []),
        "silent_friction_alert": bool(sf.get("silent_friction_alert")),
    }


def sample_recent_done_tasks(root: pathlib.Path, opts: Optional[dict] = None) -> dict:
    """Sample 1-2 recent DONE tasks (first 3 turns) for silent friction, warmup waste, and scope drops."""
    cfg, sample_size, max_turns, exclude_ids, audit_records = _resolve_sample_config(root, opts)
    candidates = _collect_done_candidates(root, exclude_ids, sample_size)
    samples = [_sample_single_done_task(root, c, audit_records, cfg) for c in candidates]
    flagged_ids = [s["task_id"] for s in samples if s.get("flagged")]
    counts, recurring, fixes = _aggregate_warmup_fixes(samples)
    scope_drops = detect_silent_scope_drops(
        root,
        opts={
            "limit": cfg.get("scope_drop_limit") or SCOPE_DROP_SCAN_LIMIT,
            "exclude_mission_ids": cfg.get("exclude_mission_ids") or [],
            "include_already_sampled": bool(cfg.get("include_already_sampled")),
        },
    )
    if scope_drops["count"] > 0 and _SCOPE_DROP_FIX not in fixes:
        fixes = (fixes + [_SCOPE_DROP_FIX])[:3]
    return {
        "sampled_count": len(samples),
        "exported_count": sum(1 for s in samples if s.get("exported")),
        "max_turns": max_turns,
        "flagged_count": len(flagged_ids),
        "flagged_task_ids": flagged_ids,
        "samples": samples,
        "warmup_pattern_counts": counts,
        "recurring_warmup_patterns": recurring,
        "silent_scope_drop_count": scope_drops["count"],
        "silent_scope_drop_mission_ids": scope_drops["mission_ids"],
        "silent_scope_drop_samples": scope_drops["samples"],
        "proposed_fixes": fixes,
        "silent_friction_alert": bool(flagged_ids or recurring or scope_drops["count"]),
    }


def format_silent_friction_summary(report: dict) -> str:
    """Render a compact one-line silent-friction telemetry summary for L3 prompts."""
    if not isinstance(report, dict):
        return "SILENT_FRICTION_DONE_SAMPLE: sampled=0 flagged=0 recurring=none silent_scope_drop=0 (none)."
    tids = [s.get("task_id") for s in (report.get("samples") or []) if s.get("task_id")]
    rec = ",".join(report.get("recurring_warmup_patterns") or []) or "none"
    flagged = ",".join(report.get("flagged_task_ids") or []) or "none"
    sd_count = int(report.get("silent_scope_drop_count") or 0)
    sd_ids = ",".join(report.get("silent_scope_drop_mission_ids") or []) or "none"
    return (
        f"SILENT_FRICTION_DONE_SAMPLE: sampled={report.get('sampled_count', 0)} "
        f"exported={report.get('exported_count', 0)} max_turns={report.get('max_turns', DONE_SAMPLE_MAX_TURNS)} "
        f"flagged={report.get('flagged_count', 0)} ({flagged}) "
        f"sample_task_ids={','.join(tids) or 'none'} recurring_warmup={rec} "
        f"silent_scope_drop={sd_count} ({sd_ids}) "
        f"alert={bool(report.get('silent_friction_alert'))}."
    )
