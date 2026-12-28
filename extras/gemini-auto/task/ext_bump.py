"""Auto-bump extension/manifest.json when cherry-picked commits touch runtime files."""

import json
import pathlib
import subprocess
import sys
from typing import Optional

from swarm.git_ops import run_git
from task.router import parse_ext_version

_EXT_DIR_PREFIX = "extras/gemini-auto/extension/"
_EXT_MANIFEST_REL = "extras/gemini-auto/extension/manifest.json"
_EXT_NON_RUNTIME_FILES = frozenset({"README.md", "manifest.json"})


def _touches_ext_runtime(changed_files: list) -> bool:
    for raw in changed_files or []:
        norm = str(raw or "").strip().replace("\\", "/").removeprefix("./")
        if norm.startswith(_EXT_DIR_PREFIX) and norm[len(_EXT_DIR_PREFIX):] not in _EXT_NON_RUNTIME_FILES:
            return True
    return False


def _read_git_manifest_version(git_root: pathlib.Path, rev: str) -> tuple:
    proc = run_git(git_root, ["show", f"{rev}:{_EXT_MANIFEST_REL}"], check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return "", ()
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "", ()
    raw = str(doc.get("version") or "").strip() if isinstance(doc, dict) else ""
    return raw, parse_ext_version(raw)


def maybe_auto_bump_ext_manifest(git_root: pathlib.Path, primary_head: str, git_env: dict) -> Optional[dict]:
    """Increment extension/manifest.json patch version if runtime files changed without version advance."""
    names_proc = run_git(git_root, ["diff", "--name-only", primary_head, "HEAD"], check=False)
    changed = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    if not _touches_ext_runtime(changed):
        return None
    manifest_path = git_root / _EXT_MANIFEST_REL
    if not manifest_path.is_file():
        return None
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    cur_raw = str(doc.get("version") or "").strip()
    cur_ver = parse_ext_version(cur_raw)
    _, prev_ver = _read_git_manifest_version(git_root, primary_head)
    if not cur_ver or not prev_ver or cur_ver > prev_ver:
        return None
    bumped_raw = ".".join(str(p) for p in (*cur_ver[:-1], cur_ver[-1] + 1))
    doc["version"] = bumped_raw
    manifest_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    run_git(git_root, ["add", "--", _EXT_MANIFEST_REL], env=git_env, check=False)
    commit = run_git(
        git_root,
        ["commit", "-m", f"chore(ext): auto-bump manifest to {bumped_raw}"],
        env=git_env,
        check=False,
    )
    if commit.returncode != 0:
        return None
    return {"from": cur_raw, "to": bumped_raw}


def post_cp_harness(git_root: pathlib.Path, primary_head: str) -> Optional[dict]:
    """Run ops/harnesscheck.py after cherry-pick; reset --hard primary_head on failure."""
    script = next(
        (git_root / r for r in ("ops/harnesscheck.py", "extras/gemini-auto/ops/harnesscheck.py") if (git_root / r).is_file()),
        None,
    )
    if script is None:
        return None
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(git_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        run_git(git_root, ["reset", "--hard", primary_head], check=False)
        return {"error": str(exc)[-400:], "primary_head": primary_head[:12]}
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        run_git(git_root, ["reset", "--hard", primary_head], check=False)
        return {"error": tail, "primary_head": primary_head[:12]}
    return None
