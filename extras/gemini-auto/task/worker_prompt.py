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


def _is_scope_hint_eligible(mission: dict) -> bool:
    if not isinstance(mission, dict) or mission.get("read_only") or mission.get("repair_context"):
        return False
    if str(mission.get("epic_id") or "").strip():
        return False
    return str(mission.get("task_type") or "").strip().lower() not in _NON_CODE_SCOPE_TYPES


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
    blob = _URL_RE.sub(" ", " ".join(str(mission.get(k) or "") for k in ("title", "objective", "done_criteria")))
    files = sorted({m.group(1).lstrip("./") for m in _TARGET_FILE_RE.finditer(blob)})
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
        f"[80%-Horizon Scope Hint]: Objective spans {scope['file_count']} files / "
        f"{scope['module_count']} modules; evaluate `devctl -- gtask mission promote {mid}` "
        "before editing source files."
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
        notes.append("[dirty_main_checkout: main checkout is dirty; work only in this worktree/read-only and keep main untouched]")
    elif repo_state and repo_state.get("dirty") and not worktree:
        notes.append("[dirty_checkout: preserve unrelated staged/unstaged files]")
    return notes


def _build_contract_line(
    mid: str,
    report_hint: str,
    worktree: Optional[dict],
    commit_contract_active: bool,
) -> str:
    done_cmd = f'`devctl -- gtask mission done {mid} --notes "..."` ({report_hint}; File-Spool if policy-blocked)'
    if commit_contract_active and worktree:
        branch = worktree["branch"]
        return f"- [commit_contract: commit verified changes on {branch} (keep hooks; no --no-verify)], then {done_cmd}."
    return f"- Keep git hooks intact (no --no-verify); finish via {done_cmd}."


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
    scope_hint = str(mission.get("oversized_scope_hint") or "").strip() or build_oversized_scope_hint(mission)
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
