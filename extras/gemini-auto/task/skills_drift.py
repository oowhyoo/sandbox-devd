"""Pure helpers for local Git skill hashing, mirroring, and drift detection."""

import hashlib
import pathlib
import shutil

_SKIP_NAMES = frozenset({".DS_Store", "__pycache__", ".git"})
_EXTRA_SKILL_DIRS = ("norn", "gtask")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def should_skip_rel(rel_parts: tuple) -> bool:
    return any(part in _SKIP_NAMES or part.startswith(".") for part in rel_parts)


def iter_skill_files(skill_dir: pathlib.Path) -> list:
    files = []
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if should_skip_rel(path.relative_to(skill_dir).parts):
            continue
        files.append(path)
    return files


def copy_skill_dir(src: pathlib.Path, dst: pathlib.Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for fpath in iter_skill_files(src):
        target = dst / fpath.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fpath, target)


def _iter_local_skill_sources(repo_root: pathlib.Path) -> dict:
    """Map tracked skill name -> {rel_posix: source_path} for local Git skill sources."""
    sources = {}
    devctl_src = repo_root / "skill"
    if (devctl_src / "SKILL.md").is_file():
        sources["devctl"] = {
            fpath.relative_to(devctl_src).as_posix(): fpath
            for fpath in iter_skill_files(devctl_src)
        }
    gswarm_src = repo_root / "extras" / "gemini-auto" / "skill" / "SKILL.md"
    if gswarm_src.is_file():
        sources["gswarm"] = {"SKILL.md": gswarm_src}
    for skill_name in _EXTRA_SKILL_DIRS:
        src_dir = repo_root / "extras" / "gemini-auto" / "skill" / skill_name
        if (src_dir / "SKILL.md").is_file():
            sources[skill_name] = {
                fpath.relative_to(src_dir).as_posix(): fpath
                for fpath in iter_skill_files(src_dir)
            }
    return sources


def sync_local_git_skills(mirror_dir: pathlib.Path, repo_root: pathlib.Path) -> list:
    synced = []
    mirror_dir.mkdir(parents=True, exist_ok=True)
    devctl_src = repo_root / "skill"
    if (devctl_src / "SKILL.md").is_file():
        copy_skill_dir(devctl_src, mirror_dir / "devctl")
        synced.append("devctl")
    gswarm_src = repo_root / "extras" / "gemini-auto" / "skill" / "SKILL.md"
    if gswarm_src.is_file():
        dst = mirror_dir / "gswarm"
        if dst.exists():
            shutil.rmtree(dst)
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gswarm_src, dst / "SKILL.md")
        synced.append("gswarm")
    for skill_name in _EXTRA_SKILL_DIRS:
        src_dir = repo_root / "extras" / "gemini-auto" / "skill" / skill_name
        if (src_dir / "SKILL.md").is_file():
            copy_skill_dir(src_dir, mirror_dir / skill_name)
            synced.append(skill_name)
    return synced


def _hash_mirror_skill(mirror_dir: pathlib.Path, skill_name: str) -> dict:
    dst_dir = mirror_dir / skill_name
    if not dst_dir.is_dir():
        return {}
    return {
        fpath.relative_to(dst_dir).as_posix(): sha256_file(fpath)
        for fpath in iter_skill_files(dst_dir)
    }


def detect_local_skill_drift(mirror_dir: pathlib.Path, repo_root: pathlib.Path) -> dict:
    """Compare deterministic SHA-256 digests of local Git skills against skills-mirror."""
    if not repo_root.is_dir():
        return {"drifted": False, "drifted_skills": [], "changed_files": []}
    sources = _iter_local_skill_sources(repo_root)
    drifted_skills = []
    changed_files = []
    for skill_name in sorted(sources):
        src_map = {rel: sha256_file(path) for rel, path in sources[skill_name].items()}
        dst_map = _hash_mirror_skill(mirror_dir, skill_name)
        skill_diffs = [
            f"{skill_name}/{rel}"
            for rel in sorted(set(src_map) | set(dst_map))
            if src_map.get(rel) != dst_map.get(rel)
        ]
        if skill_diffs:
            drifted_skills.append(skill_name)
            changed_files.extend(skill_diffs)
    return {
        "drifted": bool(drifted_skills),
        "drifted_skills": drifted_skills,
        "changed_files": changed_files,
    }
