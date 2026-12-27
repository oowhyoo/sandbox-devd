import pathlib
import subprocess
from typing import Mapping, Optional

from task.protocols import build_critic_two_axis_rubric
from task.store import TaskStore

CRITIC_TITLE = "GTask L2 Critic"
CRITIC_ROLE = "critic"
CRITIC_VERDICTS = ("PASS", "REJECT", "PARK")
CRITIC_MAX_DISPATCHES = 3


def critic_dedup_key(mission: Mapping, reason: str = "verify_pending") -> str:
    mid = str(mission.get("id") or "").strip()
    attempt = int(mission.get("attempts") or mission.get("attempt") or 1)
    completed_at = str(mission.get("completed_at") or "").strip()
    base = f"{mid}:{attempt}:{reason}"
    return f"{base}:{completed_at}" if completed_at else base


def is_critic_exhausted(spath: pathlib.Path, entry: Optional[Mapping]) -> bool:
    if not isinstance(entry, Mapping) or int(entry.get("dispatches") or 1) < CRITIC_MAX_DISPATCHES:
        return False
    tid = str(entry.get("task_id") or "").strip()
    if not tid:
        return True
    rec = TaskStore(spath.parent).get_task(tid) if (spath.parent / "tasks.json").exists() else None
    return rec is None or str(rec.get("status") or "").strip().upper() != "ACTIVE"


def clear_critic_exhausted_state(mission: dict) -> None:
    mission.pop("critic_exhausted", None)
    for key in ("halt_reason", "last_halt_reason"):
        if str(mission.get(key) or "").strip().lower() == "critic_exhausted":
            mission.pop(key, None)
SUBAGENT_FANOUT_INSTRUCTION = (
    "In-slot parallelism: whenever this task spans >=2 independent modules, file groups, or review axes, "
    "natively fan out parallel read-only exploration/analysis via `invoke_subagent` in the same turn before synthesizing."
)
_CRITIC_FAILURE_STATES = ("FAILED", "HALTED", "PENDING", "RETRY_PENDING")
AGENT_DOC_FILENAMES = frozenset({"SKILL.md", "AGENTS.md"})
AGENT_DOC_AUDIT_ITEMS = (
    "1. No sediment: zero ## Changelog / ## History / obsolete migration notes",
    "2. No environment caching: zero copied --help tables, file listings, or config dumps",
    "3. Zero no-ops / tutorial fluff: cut redundant warmup instructions and instructions that do not alter behavior beyond defaults",
    "4. Positive-first: state target behavior positively; reserve bans for hard guardrails",
    "5. Progressive disclosure: keep main file tight; push branch-specific detail into pointer-reached references",
    "6. Sharp pointers: one clear trigger per distinct branch without duplication",
)


def _is_agent_doc_path(rel_path: str) -> bool:
    name = pathlib.PurePosixPath(str(rel_path or "").replace("\\", "/")).name
    return name in AGENT_DOC_FILENAMES


def _git_lines(repo_dir: pathlib.Path, args: list) -> list:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def _git_ref_exists(repo_dir: pathlib.Path, ref: str) -> bool:
    return bool(ref and _git_lines(repo_dir, ["rev-parse", "--verify", "--quiet", ref]))


def _resolve_diff_base(repo_dir: pathlib.Path, explicit_base: str) -> str:
    if explicit_base and _git_ref_exists(repo_dir, explicit_base):
        return explicit_base
    branch_lines = _git_lines(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_lines[0] if branch_lines else ""
    if branch in ("", "HEAD", "main", "master"):
        return ""
    for candidate in ("main", "master"):
        if _git_ref_exists(repo_dir, candidate):
            return candidate
    return ""


def _collect_repo_changed_files(repo_dir: pathlib.Path, base_branch: str = "") -> list:
    changed = set(_git_lines(repo_dir, ["diff", "--name-only", "HEAD"]))
    changed.update(_git_lines(repo_dir, ["ls-files", "--others", "--exclude-standard"]))
    base_ref = _resolve_diff_base(repo_dir, base_branch)
    if base_ref:
        changed.update(_git_lines(repo_dir, ["diff", "--name-only", f"{base_ref}...HEAD"]))
    elif not changed:
        changed.update(_git_lines(repo_dir, ["diff", "--name-only", "HEAD~1..HEAD"]))
    return sorted(changed)


def _resolve_mission_repo_dir(mission: dict) -> Optional[pathlib.Path]:
    if not isinstance(mission, dict):
        return None
    raw = str(mission.get("worktree_path") or mission.get("repo") or "").strip()
    if not raw:
        return None
    repo_dir = pathlib.Path(raw).expanduser()
    return repo_dir if repo_dir.is_dir() else None


def _resolve_changed_paths(mission: dict, changed_files: Optional[list]) -> list:
    if changed_files is not None:
        return [str(p) for p in changed_files if p]
    if isinstance(mission, dict) and isinstance(mission.get("changed_files"), list):
        return [str(p) for p in mission["changed_files"] if p]
    repo_dir = _resolve_mission_repo_dir(mission)
    if repo_dir is None:
        return []
    base_branch = str(mission.get("base_branch") or "").strip()
    return _collect_repo_changed_files(repo_dir, base_branch=base_branch)


def detect_modified_agent_docs(mission: dict, changed_files: Optional[list] = None) -> list:
    """Return sorted SKILL.md/AGENTS.md paths modified by a mission diff."""
    raw_paths = _resolve_changed_paths(mission, changed_files)
    return sorted({p for p in raw_paths if _is_agent_doc_path(p)})


def should_trigger_critic(mission: dict) -> tuple:
    """L2 Critic gate: fire on VERIFY_PENDING or attempt>=2 failure; bypass when critic_skip=True."""
    if not isinstance(mission, dict):
        return False, "invalid_mission"
    if bool(mission.get("critic_skip")):
        return False, "critic_skip"
    status = str(mission.get("status") or "").strip().upper()
    if status == "VERIFY_PENDING":
        return True, "verify_pending"
    attempts = int(mission.get("attempts") or mission.get("attempt") or 0)
    if attempts >= 2 and status in _CRITIC_FAILURE_STATES:
        return True, "attempt_gte_2"
    return False, "not_eligible"


from task.dag_kernel import select_critic_model


def _critic_prompt_fields(mission: dict) -> dict:
    mid = str(mission.get("id") or "M?").strip()
    repo = str(mission.get("worktree_path") or mission.get("repo") or "").strip() or "(target repo)"
    branch = str(mission.get("worktree_branch") or "").strip()
    task_id = str(mission.get("last_task_id") or "").strip()
    return {
        "mid": mid,
        "repo": repo,
        "branch_note": f", branch={branch}" if branch else "",
        "attempts": int(mission.get("attempts") or mission.get("attempt") or 1),
        "objective": str(mission.get("objective") or "").strip(),
        "criteria": str(mission.get("done_criteria") or "").strip(),
        "read_cmd": f"`devctl -- gtask read {task_id}`" if task_id else "`devctl -- gtask ls`",
    }


def build_critic_prompt(
    mission: dict,
    root: pathlib.Path,
    reason: str = "verify_pending",
    changed_files: Optional[list] = None,
) -> str:
    """Build fresh-context read-only two-axis L2 Critic prompt with agent-doc audit."""
    _ = root
    f = _critic_prompt_fields(mission)
    parts = [
        f"[GTask L2 Critic] Read-only two-axis verification for mission {f['mid']} (trigger={reason}, attempt={f['attempts']}, repo={f['repo']}{f['branch_note']}).",
        f"STAGE 1 (Primary Evidence): Run `devctl -- gtask snapshot --json`, inspect `git diff` and test output in {f['repo']}, and check worker trajectory tail via {f['read_cmd']}. {SUBAGENT_FANOUT_INSTRUCTION}",
    ]
    if f["objective"]:
        parts.append(f"Objective: {f['objective']}")
    if f["criteria"]:
        parts.append(f"Done Criteria: {f['criteria']}")
    modified_docs = detect_modified_agent_docs(mission, changed_files=changed_files)
    if modified_docs:
        doc_list = ", ".join(modified_docs[:5])
        parts.append(
            f"AGENT-DOC AUDIT (writing-for-agents checklist for {doc_list} — REJECT before DONE if any item fails): "
            + "; ".join(AGENT_DOC_AUDIT_ITEMS)
            + "."
        )
    parts.extend([
        build_critic_two_axis_rubric(f["mid"]),
        "Guardrails: strictly read-only on target repo code; never edit source files directly, never bypass git hooks or CAPTCHA/login.",
    ])
    return " ".join(parts)
