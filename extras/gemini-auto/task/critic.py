import pathlib
import re
import subprocess
from typing import Mapping, Optional

from task.protocols import build_critic_two_axis_rubric
from task.repo_guard import GUARDRAIL_CONFIGS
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


FAST_PATH_MAX_FILES = 3
FAST_PATH_MAX_CHANGED_LINES = 150
CORE_CONTROL_PLANE_FILES = frozenset({
    "task/dispatcher.py",
    "task/integrator.py",
    "task/patrol.py",
    "task/dag_kernel.py",
    "task/mission.py",
    "task/critic.py",
    "task/meta_audit.py",
})
_TESTS_PASS_RE = re.compile(
    r"(?:\b(?:pytest|unittest|go\s+test|npm\s+test|cargo\s+test|tests?)\b[^\n.;]{0,60}\b(?:pass(?:ed)?|ok)\b"
    r"|\b\d+/\d+\s+(?:tests?\s+)?pass(?:ed)?\b)",
    re.IGNORECASE,
)
_HARNESS_PASS_RE = re.compile(
    r"(?:verify-harness\.sh|\bharness\b)[^\n.;]{0,60}\b(?:pass(?:ed)?|ok|green)\b",
    re.IGNORECASE,
)
_CHECK_FAIL_RE = re.compile(
    r"(?:verify-harness\.sh|\b(?:pytest|unittest|tests?|harness)\b)[^\n.;]{0,40}\b(?:fail(?:ed|ure)?|error(?:ed)?)\b",
    re.IGNORECASE,
)


def _norm_rel_path(path: str) -> str:
    return str(path or "").strip().replace("\\", "/").removeprefix("./")


def _is_guarded_fast_path_file(rel: str) -> bool:
    if _is_agent_doc_path(rel):
        return True
    for guard in GUARDRAIL_CONFIGS:
        prefix = guard.rstrip("/")
        if rel == prefix or rel.startswith(prefix + "/") or rel.endswith("/" + prefix) or f"/{prefix}/" in f"/{rel}":
            return True
    return False


def _is_core_control_plane_file(rel: str) -> bool:
    return any(rel == core or rel.endswith("/" + core) for core in CORE_CONTROL_PLANE_FILES)


def _path_has_dir_segment(rel: str, segment: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    return segment in parts[:-1]


def _prod_module_key(rel: str) -> str:
    if _path_has_dir_segment(rel, "tests") or _path_has_dir_segment(rel, "docs"):
        return ""
    parts = list(pathlib.PurePosixPath(rel).parts)
    if len(parts) >= 3 and parts[0] == "extras":
        parts = parts[2:]
    return parts[0] if len(parts) > 1 else "."


def _parse_numstat_lines(lines: list) -> tuple:
    files = []
    total_lines = 0
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, rel = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not rel:
            continue
        files.append(rel)
        if not add_s.isdigit() or not del_s.isdigit():
            return sorted(set(files)), None
        total_lines += int(add_s) + int(del_s)
    return sorted(set(files)), total_lines


def _collect_repo_diff_stats(repo_dir: pathlib.Path, base_branch: str = "") -> tuple:
    base_ref = _resolve_diff_base(repo_dir, base_branch)
    diff_spec = f"{base_ref}...HEAD" if base_ref else "HEAD~1..HEAD"
    lines = _git_lines(repo_dir, ["diff", "--numstat", diff_spec])
    if not lines:
        return [], None
    return _parse_numstat_lines(lines)


def _resolve_diff_stats(mission: dict) -> tuple:
    if isinstance(mission.get("changed_files"), list):
        files = [_norm_rel_path(p) for p in mission["changed_files"] if str(p or "").strip()]
        raw_lines = mission.get("changed_lines")
        if raw_lines is not None:
            return files, int(raw_lines)
        if mission.get("diff_insertions") is not None or mission.get("diff_deletions") is not None:
            return files, int(mission.get("diff_insertions") or 0) + int(mission.get("diff_deletions") or 0)
        return files, None
    repo_dir = _resolve_mission_repo_dir(mission)
    if repo_dir is None:
        return [], None
    base_branch = str(mission.get("base_branch") or "").strip()
    files, total_lines = _collect_repo_diff_stats(repo_dir, base_branch=base_branch)
    return [_norm_rel_path(p) for p in files], total_lines


def _deterministic_checks_passed(mission: dict, note_text: str) -> bool:
    for flag in ("deterministic_checks_passed", "tests_passed", "harness_passed"):
        if mission.get(flag) is False:
            return False
    if mission.get("deterministic_checks_passed") is True:
        return True
    if mission.get("tests_passed") is True and mission.get("harness_passed") is True:
        return True
    if not note_text or _CHECK_FAIL_RE.search(note_text):
        return False
    return bool(_TESTS_PASS_RE.search(note_text) and _HARNESS_PASS_RE.search(note_text))


def _is_low_risk_diff(changed_files: list, changed_lines: Optional[int]) -> bool:
    if not changed_files:
        return False
    for rel in changed_files:
        if _is_guarded_fast_path_file(rel) or _is_core_control_plane_file(rel):
            return False
    if all(_path_has_dir_segment(rel, "tests") for rel in changed_files):
        return True
    if all(_path_has_dir_segment(rel, "docs") for rel in changed_files):
        return True
    if len(changed_files) > FAST_PATH_MAX_FILES or changed_lines is None or changed_lines > FAST_PATH_MAX_CHANGED_LINES:
        return False
    prod_modules = {m for m in (_prod_module_key(rel) for rel in changed_files) if m}
    return len(prod_modules) <= 1


def _qualifies_for_critic_fast_path(mission: dict) -> bool:
    from task.silent_friction import find_scope_drop_signals

    parts = [str(mission.get(k) or "").strip() for k in ("notes", "verification_notes")]
    note_text = "\n".join(p for p in parts if p)
    if find_scope_drop_signals(note_text):
        return False
    if not _deterministic_checks_passed(mission, note_text):
        return False
    changed_files, changed_lines = _resolve_diff_stats(mission)
    return _is_low_risk_diff(changed_files, changed_lines)


def should_trigger_critic(mission: dict) -> tuple:
    """L2 Critic gate: tiered fast-path for verified low-risk VERIFY_PENDING diffs; full LLM Critic otherwise."""
    if not isinstance(mission, dict):
        return False, "invalid_mission"
    if bool(mission.get("critic_skip")):
        return False, "critic_skip"
    status = str(mission.get("status") or "").strip().upper()
    if status == "VERIFY_PENDING":
        if _qualifies_for_critic_fast_path(mission):
            return False, "critic_fast_path"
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
