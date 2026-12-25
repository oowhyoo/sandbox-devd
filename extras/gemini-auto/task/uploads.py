"""Host-side attachment staging and cleanup for gtask file uploads."""

import os
import pathlib
import re
import shutil
import uuid
from typing import Optional

from task.store import TaskError

CONTAINER_UPLOADS_ROOT = "/data/state/uploads"
_SAFE_REQ_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def validate_upload_paths(raw_files) -> list:
    if not raw_files:
        return []
    resolved = []
    for raw in raw_files:
        text = str(raw or "").strip()
        if not text:
            raise TaskError("ERR_INVALID_FILE", "File path must not be empty", 2)
        path = pathlib.Path(text).expanduser().resolve()
        if not path.exists():
            raise TaskError("ERR_FILE_NOT_FOUND", f"Attachment not found: {text}", 2)
        if not path.is_file():
            raise TaskError("ERR_INVALID_FILE", f"Attachment is not a regular file: {text}", 2)
        if not os.access(path, os.R_OK):
            raise TaskError("ERR_INVALID_FILE", f"Attachment is not readable: {text}", 2)
        resolved.append(path)
    return resolved


def _sanitize_req_id(request_id: str) -> str:
    cleaned = _SAFE_REQ_ID_RE.sub("_", str(request_id or "").strip()).strip("_")
    return cleaned[:64] if cleaned else uuid.uuid4().hex


def _unique_dest_name(name: str, used: set) -> str:
    safe_base = pathlib.Path(name).name
    if not safe_base or safe_base in (".", ".."):
        safe_base = "attachment"
    if safe_base not in used:
        used.add(safe_base)
        return safe_base
    stem = pathlib.Path(safe_base).stem
    suffix = pathlib.Path(safe_base).suffix
    idx = 1
    while f"{stem}_{idx}{suffix}" in used:
        idx += 1
    candidate = f"{stem}_{idx}{suffix}"
    used.add(candidate)
    return candidate


def _copy_file_0600(src: pathlib.Path, dst: pathlib.Path) -> None:
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out_f, src.open("rb") as in_f:
            shutil.copyfileobj(in_f, out_f, length=65536)
    except Exception:
        try:
            dst.unlink()
        except OSError:
            pass
        raise
    os.chmod(dst, 0o600)


def stage_upload_files(state_dir: pathlib.Path, request_id: str, files: list) -> tuple:
    if not files:
        return [], None
    safe_req = _sanitize_req_id(request_id)
    uploads_root = pathlib.Path(state_dir) / "uploads"
    uploads_root.mkdir(parents=True, exist_ok=True)
    os.chmod(uploads_root, 0o700)
    stage_dir = uploads_root / safe_req
    stage_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(stage_dir, 0o700)
    used_names = set()
    container_paths = []
    try:
        for src in files:
            dest_name = _unique_dest_name(src.name, used_names)
            dst = stage_dir / dest_name
            _copy_file_0600(src, dst)
            container_paths.append(f"{CONTAINER_UPLOADS_ROOT}/{safe_req}/{dest_name}")
    except Exception:
        cleanup_staged_uploads(stage_dir)
        raise
    return container_paths, stage_dir


def cleanup_staged_uploads(stage_dir: Optional[pathlib.Path]) -> None:
    if stage_dir is None:
        return
    try:
        shutil.rmtree(stage_dir, ignore_errors=True)
    except OSError:
        pass
