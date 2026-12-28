"""Deterministic prompt-health telemetry, compact greedy packing, and conflict filtering."""

import json
import pathlib
import re
from typing import Optional

from account_ctx import resolve_root
from task.store import _FileLock, utc_now_iso, write_text_atomic

PROMPT_HEALTH_FILE = "prompt_health.jsonl"
PROMPT_HEALTH_LOCK = ".prompt_health.lock"
MAX_PROMPT_HEALTH_RECORDS = 200
PROMPT_BLOAT_CHARS = 2400
MAX_FIXED_OVERHEAD_CHARS = 1000
MAX_BOILERPLATE_RATIO = 0.75
MAX_INJECTABLE_SUMMARY_CHARS = 180
DEFAULT_PB01_NARROW_RULE = (
    "Avoid &&-chained devctl calls and /tmp/ script execution; "
    "use single atomic devctl commands, devctl edit_file/write_file, and explicit test entrypoints."
)

_AVOID_CLAUSE_RE = re.compile(
    r"\b(?:avoid|never(?:\s+(?:use|run|call|execute|bypass))?|do\s+not(?:\s+(?:use|run|call|execute|bypass))?|don't(?:\s+(?:use|run|call|execute|bypass))?)\s+(.+?)(?=(?:\.\s+|;\s*|\n|$))",
    re.IGNORECASE,
)
_TARGET_TOKEN_RE = re.compile(
    r"(?:\.?/)?[a-z0-9_.-]+(?:/[a-z0-9_.-]+)+\.[a-z0-9]+|(?:\.?/)?[a-z0-9_.-]+\.(?:sh|py|js|json|md)|--[a-z0-9][a-z0-9-]+|discover\s+-p|/tmp/",
    re.IGNORECASE,
)
_NEGATION_WINDOW_RE = re.compile(
    r"\b(?:avoid|never|do\s+not|don't|without|skip|forbid|ban)\b",
    re.IGNORECASE,
)
_MEMORY_PREFIX_RE = re.compile(r"^\[Memory Top-\d+\]\s*")
_MEMORY_TAG_RE = re.compile(r"\[Memory Top-\d+\]\s*")
_PLAYBOOKS_SECTION_RE = re.compile(r"(?:\n\n|\A)Playbooks:\n.*?(?=\n\n|\Z)", re.DOTALL)
_MEMORY_LINE_RE = re.compile(r"(?:^|\n)[^\n]*\[Memory Top-\d+\][^\n]*")
_DANGLING_TAIL_WORDS = frozenset({
    "a", "an", "and", "as", "at", "by", "e.g", "for", "from",
    "i.e", "in", "of", "on", "or", "over", "the", "to", "via", "with",
})


def _trim_dangling_tail(text: str) -> str:
    out = str(text or "").rstrip(" ,;:-")
    if out.count("(") > out.count(")"):
        open_idx = out.rfind("(")
        if open_idx >= 24:
            out = out[:open_idx].rstrip(" ,;:-")
    words = out.split()
    while len(words) > 3 and words[-1].rstrip(".,;:").lower() in _DANGLING_TAIL_WORDS:
        words.pop()
    return " ".join(words).rstrip(" ,;:-")


def _summary_needs_recompact(summary: str) -> bool:
    if not summary or len(summary) > MAX_INJECTABLE_SUMMARY_CHARS:
        return True
    if summary.count("(") != summary.count(")"):
        return True
    words = summary.split()
    return bool(words and words[-1].rstrip(".,;:").lower() in _DANGLING_TAIL_WORDS)


def clean_compact_text(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    window = clean[:limit]
    for sep in (". ", "; "):
        idx = window.rfind(sep)
        if idx >= max(36, limit // 3):
            return _trim_dangling_tail(window[: idx + 1])
    cut = window.rfind(" ")
    base = window[:cut] if cut >= max(24, limit // 2) else window
    return _trim_dangling_tail(base)


def compact_playbook_summary(pb: dict, max_chars: int = MAX_INJECTABLE_SUMMARY_CHARS) -> str:
    raw = str(pb.get("summary") or "").strip() or str(pb.get("rule") or "").strip()
    return clean_compact_text(raw, max_chars)


def _format_whole_segment(pb: dict) -> str:
    pid = str(pb.get("id") or "PB")
    title = clean_compact_text(str(pb.get("title") or ""), 48)
    summary = compact_playbook_summary(pb, MAX_INJECTABLE_SUMMARY_CHARS)
    return f"{pid} ({title}): {summary}" if title else f"{pid}: {summary}"


def pack_recall_segments(playbooks: list, max_chars: int = 900) -> dict:
    if not playbooks or max_chars <= 0:
        return {"text": "", "packed": [], "dropped_count": len(playbooks or []), "truncated_count": 0}
    packed_pbs = []
    segments = []
    used = 0
    for pb in playbooks:
        seg = _format_whole_segment(pb)
        sep = 3 if segments else 0
        next_prefix_len = len(f"[Memory Top-{len(segments) + 1}] ")
        if next_prefix_len + used + sep + len(seg) <= max_chars:
            packed_pbs.append(pb)
            segments.append(seg)
            used += sep + len(seg)
    text = f"[Memory Top-{len(segments)}] " + " | ".join(segments) if segments else ""
    return {
        "text": text,
        "packed": packed_pbs,
        "dropped_count": max(0, len(playbooks) - len(packed_pbs)),
        "truncated_count": 0,
    }


def _needs_pb01_narrowing(pb: dict) -> bool:
    if str(pb.get("id") or "") != "PB-01":
        return False
    rule = str(pb.get("rule") or "")
    return "verify-harness.sh" in rule or "tests.test_harness_gates" in rule


def compact_playbooks_doc(doc: dict) -> list:
    updated_ids = []
    for pb in doc.get("playbooks") or []:
        pid = str(pb.get("id") or "")
        changed = False
        if _needs_pb01_narrowing(pb):
            pb["rule"] = DEFAULT_PB01_NARROW_RULE
            pb["tags"] = sorted(set(t for t in (pb.get("tags") or []) if t != "unittest"))
            changed = True
        cur = str(pb.get("summary") or "").strip()
        target = compact_playbook_summary({"rule": pb.get("rule") or cur}, MAX_INJECTABLE_SUMMARY_CHARS)
        if _summary_needs_recompact(cur) or changed:
            pb["summary"] = target
            changed = True
        if changed:
            updated_ids.append(pid)
    return updated_ids


def _extract_avoided_targets(text: str) -> list:
    targets = []
    seen = set()
    for match in _AVOID_CLAUSE_RE.finditer(str(text or "")):
        clause = match.group(1)
        for tok_match in _TARGET_TOKEN_RE.finditer(clause):
            raw = tok_match.group(0).strip().lower()
            norm = raw[2:] if raw.startswith("./") else raw
            if norm and norm not in seen:
                seen.add(norm)
                targets.append(norm)
    return targets


def _objective_requires_target(objective_text: str, target: str) -> bool:
    low = str(objective_text or "").lower()
    if not low or not target:
        return False
    candidates = [target]
    if "/" in target and "." in target.rsplit("/", 1)[-1]:
        candidates.append(target.rsplit("/", 1)[-1])
    for cand in candidates:
        pos = low.find(cand)
        while pos != -1:
            prefix = low[max(0, pos - 28):pos]
            if not _NEGATION_WINDOW_RE.search(prefix):
                return True
            pos = low.find(cand, pos + len(cand))
    return False


def is_commit_deferred_playbook(pb: dict) -> bool:
    tags = " ".join(str(t) for t in (pb.get("tags") or []))
    blob = f"{pb.get('category') or ''} {tags} {pb.get('title') or ''} {pb.get('summary') or ''} {pb.get('rule') or ''}"
    return "commit_deferred" in blob.lower()


def detect_playbook_conflict(pb: dict, objective_text: str, commit_contract_active: bool = False) -> Optional[dict]:
    _ = commit_contract_active
    pid = str(pb.get("id") or "PB")
    if is_commit_deferred_playbook(pb):
        return {
            "signal": "playbook_conflict",
            "playbook_id": pid,
            "reason": "commit_deferred_retired",
            "target": "commit_deferred",
        }
    text = f"{pb.get('summary') or ''} {pb.get('rule') or ''}"
    for target in _extract_avoided_targets(text):
        if _objective_requires_target(objective_text, target):
            return {
                "signal": "playbook_conflict",
                "playbook_id": pid,
                "reason": "avoid_vs_objective",
                "target": target,
            }
    return None


def filter_conflicting_playbooks(
    playbooks: list,
    objective_text: str,
    commit_contract_active: bool = False,
) -> tuple:
    kept = []
    conflicts = []
    for pb in playbooks or []:
        conflict = detect_playbook_conflict(pb, objective_text, commit_contract_active=commit_contract_active)
        if conflict is not None:
            conflicts.append(conflict)
        else:
            kept.append(pb)
    return kept, conflicts


def strip_conflicting_memory_block(
    memory_block: str,
    objective_text: str,
    commit_contract_active: bool = False,
) -> tuple:
    raw = str(memory_block or "").strip()
    if not raw:
        return "", []
    had_prefix = bool(_MEMORY_PREFIX_RE.match(raw))
    body = _MEMORY_PREFIX_RE.sub("", raw)
    segments = [seg.strip() for seg in body.split(" | ") if seg.strip()]
    kept = []
    conflicts = []
    for seg in segments:
        pid = seg.split(" ", 1)[0].rstrip(":")
        conflict = detect_playbook_conflict({"id": pid, "rule": seg}, objective_text, commit_contract_active=commit_contract_active)
        if conflict is not None:
            conflicts.append(conflict)
        else:
            kept.append(seg)
    if not kept:
        return "", conflicts
    prefix = f"[Memory Top-{len(kept)}] " if had_prefix else ""
    return prefix + " | ".join(kept), conflicts


def _count_prompt_memory_truncations(prompt: str) -> int:
    count = 0
    for line in str(prompt or "").splitlines():
        if "[Memory Top-" not in line:
            continue
        body = _MEMORY_PREFIX_RE.sub("", line.split("[Memory Top-", 1)[-1])
        if "]" in body and not line.strip().startswith("[Memory Top-"):
            body = body.split("]", 1)[-1].strip()
        count += sum(1 for seg in body.split(" | ") if seg.strip().endswith("..."))
    return count


def _extract_prompt_playbook_ids(prompt: str) -> set:
    ids = set()
    for line in str(prompt or "").splitlines():
        m = _MEMORY_TAG_RE.search(line)
        if not m:
            continue
        body = line[m.end():].strip()
        for seg in body.split(" | "):
            pid = seg.strip().split(" ", 1)[0].rstrip(":") if seg.strip() else ""
            if pid:
                ids.add(pid)
    return ids


def _resolve_injected_playbook_ids(prompt: str, mission: dict, meta: dict) -> set:
    injected = _extract_prompt_playbook_ids(prompt)
    for raw in (meta.get("playbook_ids"), mission.get("memory_playbook_ids") if isinstance(mission, dict) else None):
        if isinstance(raw, (list, tuple, set)):
            injected.update(str(pid).strip() for pid in raw if str(pid).strip())
    return injected


def _strip_objective_text(prompt_low: str, objective_text: str) -> str:
    cleaned = prompt_low
    for raw_part in str(objective_text or "").splitlines():
        part = raw_part.strip().lower()
        if not part:
            continue
        cleaned = cleaned.replace(part, "")
        compact = " ".join(part.split())
        if compact and compact != part:
            cleaned = cleaned.replace(compact, "")
    return cleaned


def _inspect_rendered_conflicts(prompt: str, objective_text: str) -> tuple:
    low = str(prompt or "").lower()
    non_obj_low = _strip_objective_text(low, objective_text)
    hits = 1 if ("[commit_contract:" in non_obj_low and "[commit_deferred:" in non_obj_low) else 0
    contract_on = "[commit_contract:" in non_obj_low
    ids = set()
    for line in str(prompt or "").splitlines():
        if "[Memory Top-" not in line:
            continue
        _, conflicts = strip_conflicting_memory_block(line, objective_text, commit_contract_active=contract_on)
        hits += len(conflicts)
        ids.update(str(c.get("playbook_id") or "").strip() for c in conflicts if isinstance(c, dict) and c.get("playbook_id"))
    return hits, ids


def _collect_scoped_conflicts(prompt: str, objective_text: str, mission: dict, meta: dict) -> tuple:
    injected_ids = _resolve_injected_playbook_ids(prompt, mission, meta)
    meta_ids = [
        str(c.get("playbook_id") or "").strip()
        for c in (meta.get("conflicts") or [])
        if isinstance(c, dict) and str(c.get("playbook_id") or "").strip() in injected_ids
    ]
    rendered_hits, rendered_ids = _inspect_rendered_conflicts(prompt, objective_text)
    return len(meta_ids) + rendered_hits, sorted(set(meta_ids) | rendered_ids)


def _compute_playbooks_chars(prompt: str) -> int:
    text = str(prompt or "")
    matches = list(_PLAYBOOKS_SECTION_RE.finditer(text))
    if matches:
        return sum(m.end() - m.start() for m in matches)
    return sum(m.end() - m.start() for m in _MEMORY_LINE_RE.finditer(text))


def _compute_health_alerts(
    chars: int,
    fixed_overhead: int,
    trunc: int,
    conflicts: int,
    boilerplate_ratio: float = 0.0,
) -> list:
    alerts = []
    if fixed_overhead > MAX_FIXED_OVERHEAD_CHARS or (
        chars > PROMPT_BLOAT_CHARS and boilerplate_ratio > MAX_BOILERPLATE_RATIO
    ):
        alerts.append("prompt_bloat")
    if trunc > 0:
        alerts.append("memory_truncation")
    if conflicts > 0:
        alerts.append("instruction_conflict")
    return alerts


def analyze_prompt_health(
    prompt: str,
    mission: dict,
    memory_meta: Optional[dict] = None,
    commit_contract_active: bool = False,
) -> dict:
    text = str(prompt or "")
    prompt_chars = len(text)
    objective = str(mission.get("objective") or "")
    done_criteria = str(mission.get("done_criteria") or "")
    signal_chars = min(prompt_chars, len(str(mission.get("title") or "")) + len(objective) + len(done_criteria))
    playbooks_chars = _compute_playbooks_chars(text)
    fixed_overhead_chars = max(0, prompt_chars - playbooks_chars - signal_chars)
    boilerplate_ratio = round(max(0, prompt_chars - signal_chars) / prompt_chars, 4) if prompt_chars else 0.0

    meta = memory_meta if isinstance(memory_meta, dict) else {}
    memory_truncated_count = max(int(meta.get("truncated_count") or 0), _count_prompt_memory_truncations(text))
    instruction_conflict_hits, conflict_ids = _collect_scoped_conflicts(text, f"{objective}\n{done_criteria}", mission, meta)
    alerts = _compute_health_alerts(
        prompt_chars,
        fixed_overhead_chars,
        memory_truncated_count,
        instruction_conflict_hits,
        boilerplate_ratio=boilerplate_ratio,
    )
    return {
        "mission_id": str(mission.get("id") or ""),
        "ts": utc_now_iso(),
        "prompt_chars": prompt_chars,
        "fixed_overhead_chars": fixed_overhead_chars,
        "boilerplate_ratio": boilerplate_ratio,
        "memory_truncated_count": memory_truncated_count,
        "instruction_conflict_hits": instruction_conflict_hits,
        "playbook_conflict_ids": conflict_ids,
        "commit_contract_active": bool(commit_contract_active),
        "alerts": alerts,
    }


def _read_health_records(path: pathlib.Path, limit: int = MAX_PROMPT_HEALTH_RECORDS) -> list:
    if not path.is_file():
        return []
    out = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        raw = line.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out[-max(1, int(limit)):]


def record_prompt_health_dispatch(
    root: pathlib.Path,
    mission: dict,
    prompt: str,
    memory_meta: Optional[dict] = None,
    commit_contract_active: bool = False,
) -> dict:
    rec = analyze_prompt_health(
        prompt=prompt,
        mission=mission,
        memory_meta=memory_meta,
        commit_contract_active=commit_contract_active,
    )
    base = resolve_root(root)
    path = base / PROMPT_HEALTH_FILE
    with _FileLock(base / PROMPT_HEALTH_LOCK):
        records = _read_health_records(path, limit=MAX_PROMPT_HEALTH_RECORDS)
        records.append(rec)
        payload = "\n".join(json.dumps(item, ensure_ascii=False) for item in records[-MAX_PROMPT_HEALTH_RECORDS:]) + "\n"
        write_text_atomic(path, payload)
    return rec


def summarize_prompt_health(root: pathlib.Path, limit: int = 20) -> dict:
    records = _read_health_records(resolve_root(root) / PROMPT_HEALTH_FILE, limit=limit)
    if not records:
        return {
            "samples": 0, "avg_prompt_chars": 0, "max_prompt_chars": 0,
            "avg_fixed_overhead_chars": 0, "max_fixed_overhead_chars": 0,
            "avg_boilerplate_ratio": 0.0, "max_boilerplate_ratio": 0.0,
            "memory_truncated_count": 0, "instruction_conflict_hits": 0,
            "playbook_conflict_count": 0, "alert_reasons": [], "prompt_health_alert": False,
        }
    chars = [int(r.get("prompt_chars") or 0) for r in records]
    overheads = [int(r.get("fixed_overhead_chars") or 0) for r in records]
    ratios = [float(r.get("boilerplate_ratio") or 0.0) for r in records]
    trunc = sum(int(r.get("memory_truncated_count") or 0) for r in records)
    conflicts = sum(int(r.get("instruction_conflict_hits") or 0) for r in records)
    pb_conflicts = sum(len(r.get("playbook_conflict_ids") or []) for r in records)
    avg_chars = round(sum(chars) / len(chars))
    avg_overhead = round(sum(overheads) / len(overheads))
    avg_ratio = round(sum(ratios) / len(ratios), 4)
    reasons = _compute_health_alerts(avg_chars, avg_overhead, trunc, conflicts, boilerplate_ratio=avg_ratio)
    return {
        "samples": len(records),
        "avg_prompt_chars": avg_chars,
        "max_prompt_chars": max(chars),
        "avg_fixed_overhead_chars": avg_overhead,
        "max_fixed_overhead_chars": max(overheads),
        "avg_boilerplate_ratio": avg_ratio,
        "max_boilerplate_ratio": round(max(ratios), 4),
        "memory_truncated_count": trunc,
        "instruction_conflict_hits": conflicts,
        "playbook_conflict_count": pb_conflicts,
        "alert_reasons": reasons,
        "prompt_health_alert": bool(reasons),
    }


def format_prompt_health_summary(report: dict) -> str:
    r = report if isinstance(report, dict) else {}
    reasons = ",".join(r.get("alert_reasons") or []) or "none"
    return (
        f"PROMPT_HEALTH: samples={r.get('samples', 0)} "
        f"avg_chars={r.get('avg_prompt_chars', 0)} max_chars={r.get('max_prompt_chars', 0)} "
        f"fixed_overhead={r.get('avg_fixed_overhead_chars', 0)} "
        f"boilerplate_ratio={r.get('avg_boilerplate_ratio', 0.0)} "
        f"memory_truncated_count={r.get('memory_truncated_count', 0)} "
        f"instruction_conflict_hits={r.get('instruction_conflict_hits', 0)} "
        f"playbook_conflicts={r.get('playbook_conflict_count', 0)} "
        f"alert={bool(r.get('prompt_health_alert'))} ({reasons})."
    )
