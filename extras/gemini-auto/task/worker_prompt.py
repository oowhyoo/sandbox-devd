"""Structured worker prompt assembly for autonomous Norn missions."""

import pathlib
from typing import Optional

from task.epic_progress import build_epic_prompt_notes
from task.prompt_health import strip_conflicting_memory_block
from task.protocols import build_explore_promote_block, build_worker_protocol_block
from task.reports import format_report_path_hint


def _repo_advisory_notes(mission: dict, worktree: Optional[dict], repo_state: Optional[dict]) -> list:
    notes = []
    if repo_state and repo_state.get("commit_deferred"):
        base_ref = repo_state.get("merge_base_ref") or "origin/main"
        notes.append(
            f"[commit_deferred: hook blocks commits vs {base_ref}; "
            "leave guarded harness files untouched, verify tests/harness, and leave ready for human commit]"
        )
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
    commit_contract_active = bool(worktree and not (repo_state and repo_state.get("commit_deferred")))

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
    if cleaned_memory:
        sections.append(f"Playbooks:\n{cleaned_memory}")
    return "\n\n".join(sections)
