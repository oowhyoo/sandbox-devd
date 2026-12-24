import datetime
import fcntl
import json
import os
import pathlib
import re
import uuid
from typing import Callable, Optional

from account_ctx import resolve_root

STORE_VERSION = 1
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$", re.IGNORECASE)
_DURATION_MULT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


class TaskError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1, extra: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.extra = dict(extra) if isinstance(extra, dict) else {}


def utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_duration(raw: str) -> int:
    match = _DURATION_RE.match(str(raw or ""))
    if not match:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid duration {raw!r} (use e.g. 90s, 30m, 2h)", 2)
    value = int(match.group(1))
    if value <= 0:
        raise TaskError("ERR_INVALID_ARGS", f"Duration must be positive: {raw!r}", 2)
    return value * _DURATION_MULT[match.group(2).lower()]


def write_json_atomic(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    content = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_store_doc(path: pathlib.Path) -> dict:
    if not path.exists():
        return {"version": STORE_VERSION, "tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": STORE_VERSION, "tasks": {}}
    if not isinstance(data, dict):
        return {"version": STORE_VERSION, "tasks": {}}
    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        tasks = {}
    return {"version": STORE_VERSION, "tasks": tasks}


class _FileLock:
    def __init__(self, lock_path: pathlib.Path):
        self.lock_path = pathlib.Path(lock_path)
        self._fd: Optional[int] = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self._fd = fd
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def gen_task_id(existing: dict) -> str:
    for _ in range(64):
        candidate = f"t_{uuid.uuid4().hex[:6]}"
        if candidate not in existing:
            return candidate
    return f"t_{uuid.uuid4().hex[:8]}"


class TaskStore:
    def __init__(self, root: Optional[pathlib.Path] = None):
        self.root = resolve_root(root)
        self.tasks_path = self.root / "tasks.json"
        self.lock_path = self.root / ".tasks.lock"

    def load(self) -> dict:
        return _read_store_doc(self.tasks_path)

    def list_tasks(self) -> list:
        tasks = self.load()["tasks"]
        return sorted(tasks.values(), key=lambda t: (t.get("created_at") or "", t.get("task_id") or ""))

    def get_task(self, task_id: str) -> Optional[dict]:
        return self.load()["tasks"].get(task_id)

    def create_task(self, fields: dict) -> dict:
        now = utc_now_iso()
        with _FileLock(self.lock_path):
            doc = _read_store_doc(self.tasks_path)
            task_id = fields.get("task_id") or gen_task_id(doc["tasks"])
            record = dict(fields)
            record["task_id"] = task_id
            record.setdefault("created_at", now)
            record["updated_at"] = now
            record.setdefault("last_activity_at", now)
            doc["tasks"][task_id] = record
            write_json_atomic(self.tasks_path, doc)
            return dict(record)

    def update_task(self, task_id: str, updater: Callable[[dict], None]) -> Optional[dict]:
        with _FileLock(self.lock_path):
            doc = _read_store_doc(self.tasks_path)
            record = doc["tasks"].get(task_id)
            if not isinstance(record, dict):
                return None
            updater(record)
            record["updated_at"] = utc_now_iso()
            write_json_atomic(self.tasks_path, doc)
            return dict(record)

    def reconcile_account(self, account: str, live_lease_ids: set) -> list:
        changed = []
        now = utc_now_iso()
        with _FileLock(self.lock_path):
            doc = _read_store_doc(self.tasks_path)
            for record in doc["tasks"].values():
                if record.get("account") != account or record.get("status") != "ACTIVE":
                    continue
                if record.get("lease_id") in live_lease_ids:
                    continue
                record["status"] = "RELEASED"
                record["updated_at"] = now
                changed.append(dict(record))
            if changed:
                write_json_atomic(self.tasks_path, doc)
        return changed
