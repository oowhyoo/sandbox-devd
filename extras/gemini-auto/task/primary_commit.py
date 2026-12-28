"""Safe Norn primary-checkout auto-commit and NEEDS_MERGE unblock workflow (NORN-27)."""

import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time
from typing import Callable, Optional

from swarm.git_ops import SwarmGitError, ensure_git_identity_env, ensure_git_repo, run_git
from swarm.lease_client import UnixLeaseClient
from task.integrator import touches_guarded_harness_files
from task.repo_guard import GUARDRAIL_CONFIGS, inspect_repo_state
from task.store import TaskStore, _FileLock, utc_now_iso, write_json_atomic

PRIMARY_COMMIT_STATE_FILE = "primary_commit_state.json"
PRIMARY_COMMIT_LOCK_FILE = ".primary_commit.lock"
DEFAULT_MAX_AUTO_COMMIT_FILES = 25
DEFAULT_MAX_AUTO_COMMIT_LINES = 1500
DEFAULT_COMMIT_TIMEOUT_SEC = 180
DEFAULT_HALT_COOLDOWN_SEC = 1800
_MAX_REPORTED_FILES = 50
_MAX_STATE_ENTRIES = 64

_SAFE_ENV_BASENAMES = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
})
_SECRET_BASENAMES = frozenset({
    "config.local.json",
    "credentials.json",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
})
_SECRET_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_PLACEHOLDER_MARKERS = (
    "changeme",
    "example",
    "placeholder",
    "your_",
    "your-",
    "dummy",
    "fake",
    "sample",
    "xxxx",
    "****",
    "<",
)
_SECRET_PATTERNS = (
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{36,}\b")),
    ("api_secret_key", re.compile(r"\bsk-(?:live|test|proj|ant-api03)?[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b(?:api_key|secret_key|private_key|access_token|auth_token|password|passwd|db_password|client_secret)"
            r"\s*[:=]\s*['\"]?([A-Za-z0-9_/+=-]{12,})['\"]?"
        ),
    ),
)


def _normalize_rel(raw: object) -> str:
    rel = str(raw or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.lstrip("/")


def find_guarded_files(paths: list) -> list:
    """Return any paths matching GUARDRAIL_CONFIGS at repo root or nested subdirs."""
    hits = set(touches_guarded_harness_files(paths))
    for raw in paths or []:
        rel = _normalize_rel(raw)
        if not rel:
            continue
        for guard in GUARDRAIL_CONFIGS:
            prefix = guard.rstrip("/")
            if rel.endswith("/" + prefix) or ("/" + prefix + "/") in rel:
                hits.add(rel)
                break
    return sorted(hits)


def _is_secret_filename(rel: str) -> bool:
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return False
    base = parts[-1].lower()
    if base in _SAFE_ENV_BASENAMES:
        return False
    if base == ".env" or base.startswith(".env."):
        return True
    if base in _SECRET_BASENAMES:
        return True
    if any(base.endswith(ext) for ext in _SECRET_EXTENSIONS):
        return True
    return "secrets" in [p.lower() for p in parts[:-1]]


def find_secret_files(paths: list) -> list:
    """Return sorted paths that look like .env, key material, or secret stores."""
    hits = []
    for raw in paths or []:
        rel = _normalize_rel(raw)
        if rel and _is_secret_filename(rel):
            hits.append(rel)
    return sorted(set(hits))


def _is_placeholder_secret(value: str) -> bool:
    low = value.lower()
    return any(marker in low for marker in _PLACEHOLDER_MARKERS)


def _match_secret_kinds(line: str) -> list:
    hits = []
    for kind, pattern in _SECRET_PATTERNS:
        match = pattern.search(line)
        if not match:
            continue
        token = match.group(1) if match.lastindex else match.group(0)
        if kind == "secret_assignment" and _is_placeholder_secret(token):
            continue
        hits.append(kind)
    return hits


def scan_lines_for_secrets(lines: list, source_label: str = "diff") -> list:
    """Scan added or untracked lines for plaintext credentials without returning values."""
    findings, seen = [], set()
    for idx, line in enumerate(lines or [], start=1):
        for kind in _match_secret_kinds(line):
            key = (source_label, kind)
            if key not in seen:
                seen.add(key)
                findings.append({"source": source_label, "kind": kind, "line": idx})
    return findings


def _extract_added_diff_lines(git_root: pathlib.Path) -> tuple:
    unstaged = run_git(git_root, ["diff", "--unified=0"], check=False).stdout
    staged = run_git(git_root, ["diff", "--cached", "--unified=0"], check=False).stdout
    added = []
    removed = 0
    for block in (staged, unstaged):
        for line in block.splitlines():
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                added.append(line[1:])
            elif line.startswith("-"):
                removed += 1
    return added, len(added), removed


def _scan_untracked_contents(git_root: pathlib.Path, untracked_files: list) -> tuple:
    findings = []
    total_lines = 0
    for rel in untracked_files or []:
        fpath = git_root / rel
        if not fpath.is_file():
            continue
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if len(raw) > 512_000 or b"\x00" in raw[:4096]:
            continue
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total_lines += len(lines)
        findings.extend(scan_lines_for_secrets(lines, source_label=rel))
    return findings, total_lines


def compute_dirty_tree_fingerprint(git_root: pathlib.Path) -> str:
    """Deterministic fingerprint of the primary checkout HEAD + working tree status/diff."""
    head = run_git(git_root, ["rev-parse", "HEAD"], check=False).stdout.strip()
    status = run_git(git_root, ["status", "--porcelain"], check=False).stdout
    diff_u = run_git(git_root, ["diff", "--no-color"], check=False).stdout
    diff_c = run_git(git_root, ["diff", "--cached", "--no-color"], check=False).stdout
    h = hashlib.sha256()
    for part in (head, status, diff_u, diff_c):
        h.update(part.encode("utf-8", errors="replace"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _infer_commit_type(changed_files: list) -> str:
    if not changed_files:
        return "chore"
    if all(f.startswith("tests/") or "/tests/" in f or pathlib.Path(f).name.startswith("test_") for f in changed_files):
        return "test"
    if all(f.endswith(".md") or f.startswith("docs/") for f in changed_files):
        return "docs"
    return "chore"


def _infer_commit_scope(changed_files: list) -> str:
    tops = {f.split("/")[0] for f in changed_files if "/" in f}
    if len(tops) == 1:
        top = next(iter(tops))
        if top == "extras":
            subs = {"/".join(f.split("/")[:2]) for f in changed_files if len(f.split("/")) >= 2}
            return next(iter(subs)) if len(subs) == 1 else top
        return top
    return "repo"


def build_conventional_commit_message(changed_files: list, custom_message: str = "") -> str:
    """Synthesize a concise conventional commit message for clean primary-checkout changes."""
    custom = str(custom_message or "").strip()
    if custom:
        return custom
    files = sorted({_normalize_rel(f) for f in (changed_files or []) if _normalize_rel(f)})
    ctype = _infer_commit_type(files)
    scope = _infer_commit_scope(files)
    noun = "file" if len(files) == 1 else "files"
    subject = f"{ctype}({scope}): auto-commit primary checkout changes ({len(files)} {noun})"
    if not files:
        return subject
    listed = "\n".join(f"- {f}" for f in files[:15])
    if len(files) > 15:
        listed += f"\n- ... and {len(files) - 15} more"
    return f"{subject}\n\n{listed}"


def _parse_cmd_spec(spec: object) -> list:
    if isinstance(spec, (list, tuple)):
        return [str(x) for x in spec if str(x)]
    raw = str(spec or "").strip()
    return shlex.split(raw) if raw else []


def _harness_runs_unittest(script: pathlib.Path) -> bool:
    try:
        return "unittest" in script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _detect_harness_gates(bases: list, target_dir: pathlib.Path, harness_override: list) -> tuple:
    if harness_override:
        return [("harness", target_dir, harness_override)], set()
    gates, covered_unittest = [], set()
    for base in bases:
        script = base / "ops" / "verify-harness.sh"
        if script.is_file():
            gates.append(("harness", base, ["bash", str(script)]))
            if _harness_runs_unittest(script):
                covered_unittest.add(base.resolve())
    return gates, covered_unittest


def _uses_pytest(base: pathlib.Path, tests_dir: pathlib.Path) -> bool:
    if (base / "pytest.ini").is_file() or (base / "conftest.py").is_file() or (tests_dir / "conftest.py").is_file():
        return True
    pyproject = base / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        return "[tool.pytest" in pyproject.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def _detect_verification_gates(git_root: pathlib.Path, target_dir: pathlib.Path, cfg: dict) -> list:
    bases = list(dict.fromkeys([target_dir, git_root]))
    gates, covered = _detect_harness_gates(bases, target_dir, _parse_cmd_spec(cfg.get("harness_cmd")))
    test_override = _parse_cmd_spec(cfg.get("test_cmd"))
    if test_override:
        gates.append(("test", target_dir, test_override))
        return gates
    for base in bases:
        tdir = base / "tests"
        if base.resolve() not in covered and tdir.is_dir() and any(tdir.glob("test_*.py")):
            cmd = [sys.executable, "-m", "pytest"] if _uses_pytest(base, tdir) else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
            gates.append(("test", base, cmd))
    if (git_root / "go.mod").is_file():
        gates.append(("test", git_root, ["go", "test", "./..."]))
    return gates


def _build_gate_env(cwd: pathlib.Path, git_root: Optional[pathlib.Path] = None) -> dict:
    env = dict(os.environ)
    cwd_path = pathlib.Path(cwd).resolve()
    root_path = pathlib.Path(git_root).resolve() if git_root is not None else None
    if root_path is None:
        root_path = next((p for p in (cwd_path, *cwd_path.parents) if (p / ".git").exists()), None)
    candidates = [cwd_path / ".venv" / "bin"]
    if root_path is not None and root_path != cwd_path:
        candidates.append(root_path / ".venv" / "bin")
    candidates.append(pathlib.Path.home() / ".local" / "bin")
    existing = []
    for path in candidates:
        pstr = str(path)
        if path.is_dir() and pstr not in existing:
            existing.append(pstr)
    cur_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged = existing + [p for p in cur_parts if p not in existing]
    if merged:
        env["PATH"] = os.pathsep.join(merged)
    return env


def _default_cmd_runner(
    cmd: list,
    cwd: pathlib.Path,
    timeout: int,
    git_root: Optional[pathlib.Path] = None,
) -> subprocess.CompletedProcess:
    env = _build_gate_env(cwd, git_root=git_root)
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout, check=False)


def _run_verification_gates(git_root: pathlib.Path, target_dir: pathlib.Path, cfg: dict) -> tuple:
    gates = _detect_verification_gates(git_root, target_dir, cfg)
    timeout = int(cfg.get("timeout_sec") or DEFAULT_COMMIT_TIMEOUT_SEC)
    runner = cfg.get("cmd_runner") or _default_cmd_runner
    results = []
    for kind, cwd, cmd in gates:
        try:
            proc = runner(cmd, cwd, timeout)
            rc = int(getattr(proc, "returncode", 1))
            out_tail = ((getattr(proc, "stderr", "") or "") + "\n" + (getattr(proc, "stdout", "") or "")).strip()[-500:]
        except subprocess.TimeoutExpired:
            rc = 124
            out_tail = f"timeout after {timeout}s"
        results.append({"kind": kind, "cwd": str(cwd), "cmd": cmd, "returncode": rc, "output_tail": out_tail})
        if rc != 0:
            reason = "harness_gate_failed" if kind == "harness" else "test_suite_failed"
            return False, reason, results
    return True, "", results


def _halt_result(git_root: pathlib.Path, branch: str, reason: str, extra: Optional[dict] = None) -> dict:
    out = {
        "ok": False,
        "status": "HALTED",
        "reason": reason,
        "git_root": str(git_root),
        "branch": branch,
        "checked_at": utc_now_iso(),
    }
    if extra:
        out.update(extra)
    return out


def _preflight_primary_commit(
    git_root: pathlib.Path,
    state: dict,
    candidate_files: list,
    untracked_files: list,
    include_untracked: bool,
) -> Optional[dict]:
    branch = str(state.get("branch") or "")
    guarded = find_guarded_files(candidate_files + list(state.get("harness_working_tree_files") or []))
    if guarded or state.get("harness_working_tree_modified"):
        return _halt_result(git_root, branch, "guarded_harness_files_modified", {"guarded_files": guarded[:_MAX_REPORTED_FILES]})
    secret_files = find_secret_files(candidate_files + untracked_files)
    if secret_files:
        return _halt_result(git_root, branch, "secret_or_env_file_detected", {"secret_files": secret_files[:_MAX_REPORTED_FILES]})
    added_lines, added_cnt, removed_cnt = _extract_added_diff_lines(git_root)
    findings = scan_lines_for_secrets(added_lines, source_label="git_diff")
    untracked_lines = 0
    if include_untracked and untracked_files:
        ut_findings, untracked_lines = _scan_untracked_contents(git_root, untracked_files)
        findings.extend(ut_findings)
    if findings:
        return _halt_result(git_root, branch, "plaintext_secret_detected", {"secret_findings": findings[:20]})
    return {"added_lines": added_cnt + untracked_lines, "removed_lines": removed_cnt}


def _stage_and_commit_primary(git_root: pathlib.Path, include_untracked: bool, message: str) -> tuple:
    prev_staged = set(run_git(git_root, ["diff", "--cached", "--name-only"], check=False).stdout.splitlines())
    add_args = ["add", "-A"] if include_untracked else ["add", "-u"]
    add_proc = run_git(git_root, add_args, check=False)
    if add_proc.returncode != 0:
        err = (add_proc.stderr or add_proc.stdout or "").strip()[-400:]
        return False, "git_stage_failed", {"error": err}
    commit_proc = run_git(git_root, ["commit", "-m", message], env=ensure_git_identity_env(), check=False)
    if commit_proc.returncode != 0:
        cur_staged = set(run_git(git_root, ["diff", "--cached", "--name-only"], check=False).stdout.splitlines())
        newly_staged = sorted(cur_staged - prev_staged)
        if newly_staged:
            run_git(git_root, ["reset", "HEAD", "--", *newly_staged], check=False)
        err = (commit_proc.stderr or commit_proc.stdout or "").strip()[-400:]
        return False, "git_commit_hook_failed", {"error": err}
    sha = run_git(git_root, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip()
    return True, sha, {}


def _collect_candidate_files(state: dict, include_untracked: bool) -> tuple:
    dirty = sorted(set((state.get("staged_files") or []) + (state.get("unstaged_files") or [])))
    untracked = sorted(set(state.get("untracked_files") or []))
    candidates = sorted(set(dirty + (untracked if include_untracked else [])))
    return candidates, untracked


def _execute_verified_commit(
    git_root: pathlib.Path,
    branch: str,
    candidate_files: list,
    gate_results: list,
    cfg: dict,
) -> dict:
    fp = str(cfg.get("_fp") or "")
    message = build_conventional_commit_message(candidate_files, custom_message=str(cfg.get("message") or ""))
    base = {
        "git_root": str(git_root),
        "branch": branch,
        "commit_message": message,
        "committed_files": candidate_files[:_MAX_REPORTED_FILES],
        "gates": gate_results,
        "fingerprint": fp,
    }
    if cfg.get("dry_run"):
        return {"ok": True, "status": "DRY_RUN", **base}
    ok, sha_or_reason, extra = _stage_and_commit_primary(git_root, bool(cfg.get("include_untracked")), message)
    if not ok:
        return _halt_result(git_root, branch, sha_or_reason, {**extra, "gates": gate_results, "fingerprint": fp})
    return {"ok": True, "status": "COMMITTED", "commit_sha": sha_or_reason, "committed_at": utc_now_iso(), **base}


def _check_size_or_gates_and_commit(
    git_root: pathlib.Path,
    target_dir: pathlib.Path,
    branch: str,
    candidate_files: list,
    cfg: dict,
) -> dict:
    total_lines = int(cfg.get("_total_lines") or 0)
    fp = compute_dirty_tree_fingerprint(git_root)
    max_files = int(cfg.get("max_files") or DEFAULT_MAX_AUTO_COMMIT_FILES)
    max_lines = int(cfg.get("max_lines") or DEFAULT_MAX_AUTO_COMMIT_LINES)
    if len(candidate_files) > max_files or total_lines > max_lines:
        metrics = {"file_count": len(candidate_files), "total_lines": total_lines, "dirty_files": candidate_files[:_MAX_REPORTED_FILES]}
        return _halt_result(git_root, branch, "diff_too_large_for_auto_commit", {"fingerprint": fp, **metrics})
    gates_ok, gate_reason, gate_results = _run_verification_gates(git_root, target_dir, cfg)
    if not gates_ok:
        return _halt_result(git_root, branch, gate_reason, {"gates": gate_results, "fingerprint": fp})
    cfg["_fp"] = fp
    return _execute_verified_commit(git_root, branch, candidate_files, gate_results, cfg)


def commit_primary_checkout(repo_raw: str, opts: Optional[dict] = None) -> dict:
    """Inspect, verify (guardrails, secrets, tests, harness), and commit a dirty primary checkout."""
    cfg = dict(opts) if isinstance(opts, dict) else {}
    target_raw = pathlib.Path(str(repo_raw or "")).expanduser()
    try:
        git_root = ensure_git_repo(target_raw)
    except SwarmGitError as exc:
        return {"ok": False, "status": "HALTED", "reason": "not_git_repo", "error": str(exc)}
    target_dir = target_raw.resolve() if target_raw.is_dir() else git_root
    state = inspect_repo_state(str(target_dir))
    branch = str(state.get("branch") or "")
    if not branch or branch == "DETACHED":
        return _halt_result(git_root, branch, "primary_detached_head")
    include_untracked = bool(cfg.get("include_untracked"))
    candidate_files, untracked_files = _collect_candidate_files(state, include_untracked)
    if not candidate_files:
        return {"ok": True, "status": "CLEAN", "reason": "already_clean", "git_root": str(git_root), "branch": branch}
    pre = _preflight_primary_commit(git_root, state, candidate_files, untracked_files, include_untracked)
    if pre and pre.get("status") == "HALTED":
        return pre
    cfg["_total_lines"] = int((pre or {}).get("added_lines", 0)) + int((pre or {}).get("removed_lines", 0))
    return _check_size_or_gates_and_commit(git_root, target_dir, branch, candidate_files, cfg)


def reconcile_needs_merge_missions(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Backward-compatible wrapper delegating to the ADR-011 Autonomous Merge Queue."""
    from task.merge_queue import drain_merge_queue

    return drain_merge_queue(store, opts=opts, client_factory=client_factory)


def _is_resolved_dirty_anomaly(item: object, resolved: set) -> bool:
    if not isinstance(item, dict) or item.get("kind") != "repo_dirty_working_tree":
        return False
    repo_raw = str(item.get("repo") or "").strip()
    if not repo_raw:
        return False
    try:
        return str(ensure_git_repo(pathlib.Path(repo_raw)).resolve()) in resolved
    except SwarmGitError:
        return False


def prune_resolved_dirty_anomalies(health_anomalies: list, committed_repos: list) -> None:
    """Remove stale repo_dirty_working_tree anomalies for repos just cleanly committed."""
    if not health_anomalies or not committed_repos:
        return
    resolved = {str(pathlib.Path(p).resolve()) for p in committed_repos if p}
    health_anomalies[:] = [item for item in health_anomalies if not _is_resolved_dirty_anomaly(item, resolved)]


def add_repo_parser(sub) -> None:
    """Register `gtask repo ...` subcommand parser."""
    p_repo = sub.add_parser("repo", help="Inspect and safely auto-commit dirty primary checkouts")
    repo_sub = p_repo.add_subparsers(dest="repo_action", required=True)
    p_commit = repo_sub.add_parser("commit", help="Verify and commit clean dirty changes in a primary checkout")
    p_commit.add_argument("repo", help="Target repository path (git root or subdirectory)")
    p_commit.add_argument("-m", "--message", default="", help="Custom conventional commit message")
    p_commit.add_argument("--include-untracked", action="store_true", help="Include untracked files in safety scan and commit")
    p_commit.add_argument("--dry-run", action="store_true", help="Run safety scans and verification gates without committing")
    p_commit.add_argument("--allow-split", action="store_true", help="Dispatch a Norn commit-worker session when diff exceeds size thresholds")
    p_commit.add_argument("--integrate", action="store_true", help="Retry blocked NEEDS_MERGE missions for this repo after committing")
    p_commit.add_argument("--test-cmd", default="", help="Override repo test suite command")
    p_commit.add_argument("--harness-cmd", default="", help="Override repo harness verification command")
    p_commit.add_argument("--json", action="store_true", help="Emit machine-readable JSON")


def handle_repo_cli(args, store: Optional[TaskStore] = None) -> tuple:
    """Execute `gtask repo commit <repo>` and return (doc, summary_text, exit_code)."""
    st = store if store is not None else TaskStore()
    opts = {
        "message": args.message,
        "include_untracked": bool(args.include_untracked),
        "dry_run": bool(args.dry_run),
        "allow_split_dispatch": bool(args.allow_split),
        "test_cmd": args.test_cmd,
        "harness_cmd": args.harness_cmd,
        "store": st if args.allow_split else None,
    }
    res = commit_primary_checkout(args.repo, opts=opts)
    if args.integrate and res.get("status") in ("COMMITTED", "CLEAN"):
        res["reconcile"] = reconcile_needs_merge_missions(st, opts={"filter_repo": res.get("git_root") or args.repo, "cooldown_sec": 0})
    status = str(res.get("status") or "HALTED")
    if status == "COMMITTED":
        summary = f"[gtask repo] COMMITTED {res.get('commit_sha', '')} on {res.get('branch', '')} ({len(res.get('committed_files') or [])} files)"
    elif status == "CLEAN":
        summary = f"[gtask repo] CLEAN: {res.get('git_root', args.repo)} has no uncommitted changes."
    elif status == "DRY_RUN":
        summary = f"[gtask repo] DRY_RUN OK: ready to commit {len(res.get('committed_files') or [])} files."
    else:
        summary = f"[gtask repo] {status} ({res.get('reason', 'unknown')}): {res.get('git_root', args.repo)}"
    return res, summary, (0 if res.get("ok") else 1)
