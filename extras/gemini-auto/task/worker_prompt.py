"""Structured worker prompt assembly for autonomous Norn missions."""

import pathlib
import re
from typing import Optional

from task.epic_progress import build_epic_prompt_notes

OVERSIZED_FILE_THRESHOLD = 5
OVERSIZED_MODULE_THRESHOLD = 3
_URL_RE = re.compile(r"https?://\S+")
_TARGET_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|go|sh|json|yaml|yml|md|css|html|sql|toml))\b"
)
_MODULE_DIR_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z][A-Za-z0-9_-]*(?:/[A-Za-z0-9_-]+)*)/(?=[\s,;)\]}`\"']|$)"
)
_NON_CODE_SCOPE_TYPES = frozenset({"audit", "research", "review", "docs", "patrol"})
_NEGATIVE_CLAUSE_RE = re.compile(
    r"\b(?:(?:do\s+not|don't|never|avoid|must\s+not)\s+"
    r"(?:modify|edit|touch|change|alter|update|refactor|rewrite|delete|remove|write\s+to)"
    r"|without\s+(?:modifying|editing|touching|changing|altering|updating)"
    r"|zero\s+(?:unintended\s+)?(?:edits|changes|modifications)\s+(?:outside|in|to)"
    r"|no\s+(?:edits|changes|modifications)\s+(?:outside|in|to))\b"
    r"(?:[^.;\n)]|\.(?!\s|$))*",
    re.IGNORECASE,
)
_CONCRETE_FILE_RE = re.compile(
    r"^(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|go|sh|json|yaml|yml|md|css|html|sql|toml|txt|cfg|ini)$"
)


def _is_scope_hint_eligible(mission: dict) -> bool:
    if not isinstance(mission, dict) or mission.get("read_only") or mission.get("repair_context"):
        return False
    if str(mission.get("epic_id") or "").strip():
        return False
    return str(mission.get("task_type") or "").strip().lower() not in _NON_CODE_SCOPE_TYPES


def _parse_lock_scope_items(raw: object) -> list:
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    raw_str = str(raw or "").strip()
    if not raw_str or raw_str.lower() == "none":
        return []
    return [part.strip() for part in re.split(r"[\s,;]+", raw_str) if part.strip()]


def _narrow_lock_scope(mission: dict) -> Optional[dict]:
    items = _parse_lock_scope_items(mission.get("lock_scope"))
    if not items:
        return None
    normed = [item.replace("\\", "/").lstrip("./") for item in items]
    if any(not p or p.endswith("/") or not _CONCRETE_FILE_RE.match(p) for p in normed):
        return None
    unique_files = sorted(set(normed))
    modules = sorted({f.rsplit("/", 1)[0] for f in unique_files if "/" in f})
    if len(unique_files) > OVERSIZED_FILE_THRESHOLD or len(modules) >= OVERSIZED_MODULE_THRESHOLD:
        return None
    return {
        "oversized": False,
        "file_count": len(unique_files),
        "module_count": len(modules),
        "files": unique_files,
        "modules": modules,
    }


def _strip_negative_clauses(text: str) -> str:
    return _NEGATIVE_CLAUSE_RE.sub(" ", text)


_VERIFICATION_SCRIPT_BASENAMES = frozenset({"verify-harness.sh", "check.sh", "run-tests.sh"})
_OPS_SCRIPT_RE = re.compile(r"(?:^|/)ops/[^/]+\.sh$", re.IGNORECASE)


def _is_verification_script(path: str) -> bool:
    norm = path.replace("\\", "/").lstrip("./")
    base = norm.rsplit("/", 1)[-1].lower()
    return base in _VERIFICATION_SCRIPT_BASENAMES or bool(_OPS_SCRIPT_RE.search(norm))


def _dedupe_suffix_paths(files: list) -> list:
    unique = sorted({f.replace("\\", "/").lstrip("./") for f in files if f}, key=lambda p: (-len(p), p))
    kept = []
    for path in unique:
        if any(existing.endswith("/" + path) for existing in kept):
            continue
        kept.append(path)
    return sorted(kept)


def _collect_scope_modules(blob: str, files: list) -> list:
    modules = {f.rsplit("/", 1)[0] for f in files if "/" in f}
    for m in _MODULE_DIR_RE.finditer(blob):
        mod = m.group(1).strip("/")
        if mod and not any(f.startswith(mod + "/") for f in files):
            modules.add(mod)
    return sorted(modules)


def detect_oversized_scope(mission: dict) -> dict:
    """Detect non-Epic missions whose objective spans >5 target files or >=3 modules (80%-horizon hint)."""
    if not _is_scope_hint_eligible(mission):
        return {"oversized": False, "file_count": 0, "module_count": 0, "files": [], "modules": []}
    narrow = _narrow_lock_scope(mission)
    if narrow is not None:
        return narrow
    raw_blob = _URL_RE.sub(" ", " ".join(str(mission.get(k) or "") for k in ("title", "objective", "done_criteria")))
    blob = _strip_negative_clauses(raw_blob)
    raw_files = [m.group(1).lstrip("./") for m in _TARGET_FILE_RE.finditer(blob)]
    files = _dedupe_suffix_paths([f for f in raw_files if not _is_verification_script(f)])
    mod_list = _collect_scope_modules(blob, files)
    oversized = len(files) > OVERSIZED_FILE_THRESHOLD or len(mod_list) >= OVERSIZED_MODULE_THRESHOLD
    return {
        "oversized": oversized,
        "file_count": len(files),
        "module_count": len(mod_list),
        "files": files,
        "modules": mod_list,
    }


def build_oversized_scope_hint(mission: dict) -> str:
    """Build a concise 80%-horizon scope pre-flight hint for oversized non-Epic missions."""
    scope = detect_oversized_scope(mission)
    if not scope["oversized"]:
        return ""
    mid = str(mission.get("id") or "M?").strip()
    return (
        f"[80%-Horizon]: {scope['file_count']}f/{scope['module_count']}m; "
        f"eval `devctl -- gtask mission promote {mid}` pre-edit."
    )
from task.prompt_health import strip_conflicting_memory_block
from task.protocols import build_explore_promote_block, build_worker_protocol_block
from task.reports import format_report_path_hint


def _repo_advisory_notes(mission: dict, worktree: Optional[dict], repo_state: Optional[dict]) -> list:
    notes = []
    dirty_main = bool(
        (worktree and worktree.get("dirty_main_checkout"))
        or (repo_state and repo_state.get("dirty") and (worktree or mission.get("read_only")))
    )
    if dirty_main:
        notes.append("[dirty_main_checkout: keep main untouched; stay in worktree/read-only]")
    elif repo_state and repo_state.get("dirty") and not worktree:
        notes.append("[dirty_checkout: keep unrelated edits]")
    return notes


def _build_contract_line(
    mid: str,
    report_hint: str,
    worktree: Optional[dict],
    commit_contract_active: bool,
) -> str:
    done_cmd = f'`devctl -- gtask mission done {mid} --notes "..."` ({report_hint}; File-Spool if blocked)'
    if commit_contract_active and worktree:
        branch = worktree["branch"]
        return f"- [commit_contract: commit {branch}, keep hooks/no --no-verify]; {done_cmd}."
    return f"- Keep hooks/no --no-verify; {done_cmd}."


def _format_repair_note(mission: dict) -> str:
    repair_ctx = mission.get("repair_context")
    if not isinstance(repair_ctx, dict):
        return ""
    instr = str(repair_ctx.get("instructions") or "").strip()
    if not instr:
        return ""
    rnd = int(repair_ctx.get("round") or 1)
    mx = int(repair_ctx.get("max_rounds") or 2)
    return f"[Integration Repair Round {rnd}/{mx}: {instr}]"


def _collect_worker_advisory(
    mission: dict, root: pathlib.Path, worktree: Optional[dict], repo_state: Optional[dict]
) -> list:
    advisory = _repo_advisory_notes(mission, worktree, repo_state) + build_epic_prompt_notes(mission, root)
    repair_note = _format_repair_note(mission)
    if repair_note:
        advisory.append(repair_note)
    if mission.get("ephemeral_avoid_hint"):
        advisory.append(str(mission["ephemeral_avoid_hint"]).strip())
    proto = build_worker_protocol_block(mission)
    if proto["text"]:
        advisory.append(proto["text"])
    if _is_scope_hint_eligible(mission):
        scope_hint = build_oversized_scope_hint(mission)
        if scope_hint:
            advisory.append(scope_hint)
    promote_rule = build_explore_promote_block(mission)
    if promote_rule:
        advisory.append(promote_rule)
    return advisory


def _build_worker_prompt(
    mission: dict,
    root: pathlib.Path,
    worktree: Optional[dict] = None,
    repo_state: Optional[dict] = None,
    memory_block: str = "",
) -> str:
    mid = mission.get("id", "M?")
    target = worktree["target_path"] if worktree else mission.get("repo", "")
    wt_note = f" [worktree: {worktree['branch']}]" if worktree else ""
    report_hint = format_report_path_hint(root)
    commit_contract_active = bool(worktree)

    objective = str(mission.get("objective") or "").strip()
    done_criteria = str(mission.get("done_criteria") or "").strip()
    cleaned_memory, _ = strip_conflicting_memory_block(
        memory_block,
        objective_text=f"{objective}\n{done_criteria}",
        commit_contract_active=commit_contract_active,
    )

    advisory = _collect_worker_advisory(mission, root, worktree, repo_state)

    contract_lines = [_build_contract_line(mid, report_hint, worktree, commit_contract_active)] + [
        f"- {item}" for item in advisory
    ]

    sections = [
        f"Execute Mission {mid}: {mission.get('title', '')}\nTarget: {target}{wt_note}",
        f"Objective: {objective}",
        f"Done Criteria: {done_criteria}",
        "Contract:\n" + "\n".join(contract_lines),
    ]
    watch_delta = str(mission.get("watch_delta") or "").strip()
    if watch_delta:
        sections.append(f"Watch Delta:\n{watch_delta[:4096]}")
    if cleaned_memory:
        sections.append(f"Playbooks:\n{cleaned_memory}")
    return "\n\n".join(sections)
