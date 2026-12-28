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


def _read_commit_state(root: pathlib.Path) -> dict:
    path = root / PRIMARY_COMMIT_STATE_FILE
    if not path.is_file():
        return {"repos": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("repos"), dict):
            return doc
    except (OSError, json.JSONDecodeError):
        pass
    return {"repos": {}}


def _record_commit_state(root: pathlib.Path, repo_key: str, entry: dict) -> None:
    with _FileLock(root / PRIMARY_COMMIT_LOCK_FILE):
        state = _read_commit_state(root)
        repos = state.setdefault("repos", {})
        repos[repo_key] = entry
        if len(repos) > _MAX_STATE_ENTRIES:
            ordered = sorted(repos.items(), key=lambda kv: float(kv[1].get("ts") or 0))
            state["repos"] = dict(ordered[-_MAX_STATE_ENTRIES:])
        write_json_atomic(root / PRIMARY_COMMIT_STATE_FILE, state)


def _maybe_dispatch_split_worker(
    repo_raw: str,
    git_root: pathlib.Path,
    fingerprint: str,
    metrics: dict,
    cfg: dict,
) -> dict:
    store = cfg.get("store")
    if store is None or not cfg.get("allow_split_dispatch", True):
        return {
            "ok": False,
            "status": "HALTED",
            "reason": "diff_too_large_for_auto_commit",
            "git_root": str(git_root),
            "fingerprint": fingerprint,
            **metrics,
        }
    from task.service import cmd_new

    client_factory = cfg.get("client_factory") or UnixLeaseClient
    model = str(cfg.get("split_model") or "neon")
    prompt = (
        f"Analyze and split dirty primary checkout changes in {repo_raw} ({git_root}) "
        f"into clean, logical conventional commits ({metrics['file_count']} files, "
        f"{metrics['total_lines']} changed lines). Verify no guarded harness files or secrets "
        "are committed, run repo tests + ./ops/verify-harness.sh, and never use --no-verify."
    )
    res = cmd_new(
        store,
        {"auto": True, "model": model, "title": f"Commit split: {git_root.name}", "role": "commit_worker", "idle": "30m", "auto_release": True, "prompt": prompt},
        client_factory=client_factory,
    )
    return {
        "ok": False,
        "status": "DISPATCHED_SPLIT",
        "reason": "diff_requires_split",
        "git_root": str(git_root),
        "fingerprint": fingerprint,
        "task_id": str(res.get("task_id") or ""),
        **metrics,
    }


def _failed_gate_tail(gates: list) -> str:
    for g in reversed(gates or []):
        if isinstance(g, dict) and int(g.get("returncode") or 0) != 0:
            return str(g.get("output_tail") or "")[-300:].strip()
    return ""


def _maybe_dispatch_gate_repair_worker(
    repo_raw: str,
    git_root: pathlib.Path,
    branch: str,
    gate_info: dict,
    cfg: dict,
) -> dict:
    reason, gates, fp = gate_info["reason"], gate_info["gates"], gate_info["fingerprint"]
    store = cfg.get("store")
    if store is None or not cfg.get("allow_gate_dispatch", True):
        return _halt_result(git_root, branch, reason, {"gates": gates, "fingerprint": fp})
    from task.service import cmd_new
    from task.store import TaskError

    blocked_ids = [str(x).strip() for x in (cfg.get("blocked_mission_ids") or []) if str(x).strip()]
    ids_label = ", ".join(blocked_ids) if blocked_ids else "(none)"
    tail = _failed_gate_tail(gates) or reason
    model = str(cfg.get("gate_model") or cfg.get("split_model") or "neon")
    prompt = (
        f"Unblock primary checkout integration in {repo_raw} ({git_root}, branch {branch}) after {reason}. "
        f"Blocked NEEDS_MERGE missions: {ids_label}. Gate output tail: {tail}. "
        "Two safe options (never drop uncommitted WIP, never commit secrets/guarded harness files, never use --no-verify): "
        "(1) If dirty files in primary checkout are unfinished WIP disjoint from the blocked mission branch(es), "
        "run `git stash push -u -m \"norn-merge-hold\"`, integrate each blocked mission via `gtask mission integrate <id>`, "
        "then `git stash pop` to restore WIP untouched; "
        "(2) Otherwise fix the failing gate cleanly in primary checkout, verify tests + ./ops/verify-harness.sh, "
        "commit cleanly, and run `gtask mission integrate <id>`."
    )
    try:
        res = cmd_new(
            store,
            {"auto": True, "model": model, "title": f"Commit unblock: {git_root.name}", "role": "commit_worker", "idle": "30m", "auto_release": True, "prompt": prompt},
            client_factory=cfg.get("client_factory") or UnixLeaseClient,
        )
    except TaskError:
        return _halt_result(git_root, branch, reason, {"gates": gates, "fingerprint": fp})
    return {
        "ok": False,
        "status": "DISPATCHED_GATE_REPAIR",
        "reason": reason,
        "git_root": str(git_root),
        "branch": branch,
        "gates": gates,
        "fingerprint": fp,
        "task_id": str(res.get("task_id") or ""),
        "checked_at": utc_now_iso(),
    }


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
        return _maybe_dispatch_split_worker(str(target_dir), git_root, fp, metrics, cfg)
    gates_ok, gate_reason, gate_results = _run_verification_gates(git_root, target_dir, cfg)
    if not gates_ok:
        gate_info = {"reason": gate_reason, "gates": gate_results, "fingerprint": fp}
        return _maybe_dispatch_gate_repair_worker(str(target_dir), git_root, branch, gate_info, cfg)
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


def _resolve_blocked_mission_repo(m: object, filter_repo: Optional[pathlib.Path]) -> Optional[tuple]:
    if not isinstance(m, dict) or str(m.get("status") or "").upper() != "NEEDS_MERGE":
        return None
    integ = m.get("integration") if isinstance(m.get("integration"), dict) else {}
    reason = str(integ.get("reason") or "")
    if reason != "primary_checkout_dirty" and not reason.startswith("primary_commit_"):
        return None
    repo_raw = str(m.get("repo") or "").strip()
    if not repo_raw:
        return None
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError:
        return None
    if filter_repo is not None and git_root.resolve() != filter_repo.resolve():
        return None
    return repo_raw, git_root


def _collect_blocked_needs_merge_by_repo(missions: list, filter_repo: Optional[pathlib.Path] = None) -> dict:
    by_repo: dict = {}
    for m in missions or []:
        resolved = _resolve_blocked_mission_repo(m, filter_repo)
        if resolved is None:
            continue
        repo_raw, git_root = resolved
        by_repo.setdefault(str(git_root), {"repo_raw": repo_raw, "git_root": git_root, "missions": []})["missions"].append(m)
    return by_repo


def _should_skip_halted_fingerprint(root: pathlib.Path, repo_key: str, fp: str, cooldown_sec: int) -> bool:
    with _FileLock(root / PRIMARY_COMMIT_LOCK_FILE):
        prev = _read_commit_state(root).get("repos", {}).get(repo_key)
    if not isinstance(prev, dict):
        return False
    if prev.get("fingerprint") != fp or prev.get("status") not in ("HALTED", "DISPATCHED_SPLIT", "DISPATCHED_GATE_REPAIR"):
        return False
    return (time.time() - float(prev.get("ts") or 0)) < cooldown_sec


def _apply_halt_to_missions_list(missions: list, id_set: set, commit_res: dict) -> bool:
    changed = False
    for m in missions or []:
        if not isinstance(m, dict) or str(m.get("id") or "") not in id_set:
            continue
        if str(m.get("status") or "").upper() != "NEEDS_MERGE":
            continue
        integ = dict(m.get("integration") or {})
        integ["primary_commit"] = commit_res
        if commit_res.get("status") == "HALTED":
            integ["primary_commit_halt_reason"] = str(commit_res.get("reason") or "")
        else:
            integ.pop("primary_commit_halt_reason", None)
        m["integration"] = integ
        changed = True
    return changed


def _annotate_missions_primary_commit_halt(root: pathlib.Path, mission_ids: list, commit_res: dict) -> None:
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted

    mpath = root / DEFAULT_MISSIONS_FILE
    if not mpath.is_file() or not mission_ids:
        return
    id_set = set(mission_ids)
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if fresh and _apply_halt_to_missions_list(fresh.get("missions") or [], id_set, commit_res):
            write_missions_compacted(mpath, fresh)


def _retry_unblocked_missions(
    store: TaskStore,
    missions: list,
    commit_res: dict,
    client_factory: Callable,
) -> tuple:
    from task.mission import cmd_mission

    integrated_ids, still_blocked_ids = [], []
    sha = str(commit_res.get("commit_sha") or "")
    note = f"Auto-retried integration after primary checkout commit {sha}".strip()
    for m in missions:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        res = cmd_mission(store, action="integrate", opts={"id": mid, "notes": note}, client_factory=client_factory)
        if res.get("status") == "DONE":
            integrated_ids.append(mid)
        else:
            still_blocked_ids.append({"id": mid, "reason": str((res.get("integration") or {}).get("reason") or res.get("status") or "")})
    return integrated_ids, still_blocked_ids


def reconcile_needs_merge_missions(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Auto-commit safe dirty primary checkouts blocking NEEDS_MERGE and retry integration."""
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions

    cfg = dict(opts) if isinstance(opts, dict) else {}
    if cfg.get("enabled") is False:
        return {"checked": 0, "committed_repos": [], "integrated_ids": [], "halted": [], "skipped_cooldown": []}
    mdoc = read_missions(store.root / DEFAULT_MISSIONS_FILE) or {}
    filter_repo = pathlib.Path(cfg["filter_repo"]) if cfg.get("filter_repo") else None
    by_repo = _collect_blocked_needs_merge_by_repo(mdoc.get("missions") or [], filter_repo=filter_repo)
    cooldown = int(cfg.get("cooldown_sec") if cfg.get("cooldown_sec") is not None else DEFAULT_HALT_COOLDOWN_SEC)
    out = {"checked": len(by_repo), "committed_repos": [], "integrated_ids": [], "still_blocked": [], "halted": [], "skipped_cooldown": []}
    for repo_key, group in by_repo.items():
        fp = compute_dirty_tree_fingerprint(group["git_root"])
        if cooldown > 0 and _should_skip_halted_fingerprint(store.root, repo_key, fp, cooldown):
            out["skipped_cooldown"].append({"repo": repo_key, "fingerprint": fp})
            continue
        mids = [str(m["id"]) for m in group["missions"] if m.get("id")]
        commit_opts = {**cfg, "store": store, "client_factory": client_factory, "blocked_mission_ids": mids}
        commit_res = commit_primary_checkout(group["repo_raw"], opts=commit_opts)
        _record_commit_state(store.root, repo_key, {"ts": time.time(), "fingerprint": fp, "status": commit_res.get("status"), "reason": commit_res.get("reason")})
        if commit_res.get("status") in ("COMMITTED", "CLEAN"):
            out["committed_repos"].append(repo_key)
            ok_ids, blocked_ids = _retry_unblocked_missions(store, group["missions"], commit_res, client_factory)
            out["integrated_ids"].extend(ok_ids)
            out["still_blocked"].extend(blocked_ids)
        else:
            _annotate_missions_primary_commit_halt(store.root, mids, commit_res)
            out["halted"].append({"repo": repo_key, "reason": commit_res.get("reason"), "status": commit_res.get("status"), "mission_ids": mids})
    return out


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
