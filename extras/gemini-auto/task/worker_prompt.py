"""Structured worker prompt assembly for autonomous Norn missions."""

import pathlib
from typing import Optional

from task.critic import SUBAGENT_FANOUT_INSTRUCTION
from task.epic_progress import build_epic_prompt_notes
from task.prompt_health import strip_conflicting_memory_block
from task.protocols import build_worker_protocol_block
from task.reports import format_report_path_hint


def _repo_advisory_notes(mission: dict, worktree: Optional[dict], repo_state: Optional[dict]) -> list:
    notes = []
    if repo_state and repo_state.get("commit_deferred"):
        base_ref = repo_state.get("merge_base_ref") or "origin/main"
        notes.append(
            f"[commit_deferred: pre-commit hook blocks commits due to historical harness drift vs {base_ref}; "
            "do NOT edit guarded harness files—implement, verify full tests/harness gates, "
            "and leave verified changes ready for human commit]"
        )
    elif worktree:
        mid = mission.get("id", "M?")
        branch = worktree["branch"]
        notes.append(
            f"[commit_contract: before running `devctl -- gtask mission done {mid}`, "
            f"stage and git commit all verified changes on branch {branch} so the worktree is clean]"
        )
    dirty_main = bool(
        (worktree and worktree.get("dirty_main_checkout"))
        or (repo_state and repo_state.get("dirty") and (worktree or mission.get("read_only")))
    )
    if dirty_main:
        notes.append(
            "[dirty_main_checkout: user main checkout has uncommitted dirty files; "
            "operate strictly read-only or inside your isolated worktree branched from HEAD and never mutate the main checkout]"
        )
    elif repo_state and repo_state.get("dirty") and not worktree:
        notes.append(
            "[dirty_checkout: preserve all pre-existing staged/unstaged user changes untouched; "
            "never run git reset/checkout on unrelated files]"
        )
    return notes


def _build_worker_prompt(
    mission: dict,
    root: pathlib.Path,
    worktree: Optional[dict] = None,
    repo_state: Optional[dict] = None,
    memory_block: str = "",
) -> str:
    mid = mission.get("id", "M?")
    target = worktree["target_path"] if worktree else mission.get("repo", "")
    wt_note = f" [isolated worktree branch: {worktree['branch']}; edit only inside this worktree]" if worktree else ""
    report_hint = format_report_path_hint(root)
    commit_contract_active = bool(worktree and not (repo_state and repo_state.get("commit_deferred")))

    objective = str(mission.get("objective") or "").strip()
    done_criteria = str(mission.get("done_criteria") or "").strip()
    cleaned_memory, _ = strip_conflicting_memory_block(
        memory_block,
        objective_text=f"{objective}\n{done_criteria}",
        commit_contract_active=commit_contract_active,
    )

    advisory = _repo_advisory_notes(mission, worktree, repo_state) + build_epic_prompt_notes(mission, root)
    repair_ctx = mission.get("repair_context")
    if isinstance(repair_ctx, dict) and repair_ctx.get("instructions"):
        rnd = int(repair_ctx.get("round") or 1)
        mx = int(repair_ctx.get("max_rounds") or 2)
        advisory.append(f"[Integration Repair Round {rnd}/{mx}: {str(repair_ctx['instructions']).strip()}]")
    if mission.get("ephemeral_avoid_hint"):
        advisory.append(str(mission["ephemeral_avoid_hint"]).strip())
    proto = build_worker_protocol_block(mission)
    if proto["text"]:
        advisory.append(proto["text"])

    constraints = [f"- {item}" for item in advisory] + [
        "- Engineering: optimize the whole chain structurally (no band-aid patches); fix root causes within repo harness gates; read target functions once and batch cohesive multi-hunk edits per file before running one combined verification pass; enqueue deeper out-of-scope systemic issues via `devctl -- gtask mission add`.",
        f"- Workflow: {SUBAGENT_FANOUT_INSTRUCTION} Follow repo AGENTS.md/GLOSSARY.md/ADRs; keep `devctl` commands atomic (no `&&` chains); avoid sidebar pollution; delegate sub-tasks via `devctl -- gtask` when beneficial.",
        f"- Completion: when finished or blocked, run `devctl -- gtask mission done {mid} --notes \"...\"` (appends to {report_hint} without dirtying Git; never append mission reports to Git-tracked docs).",
        "- Guardrails: never touch live devd, restart your own container, bypass pre-commit hooks (`--no-verify`), delete user data/backups, or bypass CAPTCHA/login.",
    ]

    sections = [
        f"Execute Mission {mid}: {mission.get('title', '')}\nTarget: {target}{wt_note}",
        f"Objective: {objective}",
        f"Done Criteria (mandatory primary verification): {done_criteria}",
        "Constraints & Workflow:\n" + "\n".join(constraints),
    ]
    if cleaned_memory:
        sections.append(f"Playbooks:\n{cleaned_memory}")
    return "\n\n".join(sections)
