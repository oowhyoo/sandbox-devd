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
DEFAULT_TASKS_ARCHIVE_FILE = "tasks_archive.jsonl"
DEFAULT_TERMINAL_KEEP = 200
DEFAULT_TERMINAL_MAX_KEEP = 500
DEFAULT_TERMINAL_MAX_AGE_SEC = 7 * 86400
TERMINAL_TASK_STATES = frozenset({"DONE", "HALTED", "FAILED", "RELEASED"})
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


def parse_iso_ts(raw: object) -> Optional[float]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def normalize_title(raw: object) -> str:
    return str(raw or "").removesuffix(" - Google Gemini").strip()


def task_title_match_rank(rec: dict, expected_title: str, role: str = "") -> int:
    want = normalize_title(expected_title)
    if not want:
        return 0
    rec_role = str(rec.get("role") or "").strip().lower()
    if role and rec_role and rec_role != role.strip().lower():
        return 0
    req = normalize_title(rec.get("requested_title") or "")
    if req:
        return 2 if req == want else 0
    return 1 if normalize_title(rec.get("title") or "") == want else 0


def _find_active_by_id(tasks: list, tracked_id: str) -> Optional[dict]:
    if not tracked_id:
        return None
    for rec in reversed(tasks):
        if rec.get("task_id") == tracked_id and rec.get("status") == "ACTIVE":
            return rec
    return None


def find_active_task_by_role(
    store: "TaskStore",
    role: str,
    expected_title: str,
    tracked_id: str = "",
) -> Optional[dict]:
    tasks = store.list_tasks()
    hit = _find_active_by_id(tasks, tracked_id)
    if hit is not None:
        return hit
    fallback = None
    want_role = role.strip().lower()
    for rec in reversed(tasks):
        if rec.get("status") != "ACTIVE":
            continue
        rank = task_title_match_rank(rec, expected_title, role=want_role)
        if rank == 2 or (want_role and str(rec.get("role") or "").strip().lower() == want_role):
            return rec
        if rank == 1 and fallback is None:
            fallback = rec
    return fallback


def parse_duration(raw: str) -> int:
    match = _DURATION_RE.match(str(raw or ""))
    if not match:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid duration {raw!r} (use e.g. 90s, 30m, 2h)", 2)
    value = int(match.group(1))
    if value <= 0:
        raise TaskError("ERR_INVALID_ARGS", f"Duration must be positive: {raw!r}", 2)
    return value * _DURATION_MULT[match.group(2).lower()]


def write_text_atomic(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def write_json_atomic(path: pathlib.Path, doc: dict) -> None:
    write_text_atomic(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")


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

    def reconcile_account(
        self,
        account: str,
        live_lease_ids: set,
        live_urls: Optional[dict] = None,
        live_meta: Optional[dict] = None,
    ) -> list:
        changed = []
        dirty = False
        now = utc_now_iso()
        url_map = live_urls if isinstance(live_urls, dict) else {}
        meta_map = live_meta if isinstance(live_meta, dict) else {}
        with _FileLock(self.lock_path):
            doc = _read_store_doc(self.tasks_path)
            for record in doc["tasks"].values():
                if record.get("account") != account or record.get("status") != "ACTIVE":
                    continue
                released, updated = _reconcile_active_record(
                    record, live_lease_ids, url_map, meta_map, now
                )
                if released:
                    changed.append(dict(record))
                dirty = dirty or updated
            if dirty:
                write_json_atomic(self.tasks_path, doc)
        return changed

    def compact_tasks(
        self,
        keep_recent: int = DEFAULT_TERMINAL_KEEP,
        max_age_sec: float = DEFAULT_TERMINAL_MAX_AGE_SEC,
        now_ts: Optional[float] = None,
        max_terminal_keep: int = DEFAULT_TERMINAL_MAX_KEEP,
    ) -> dict:
        ts_now = datetime.datetime.now(datetime.timezone.utc).timestamp() if now_ts is None else float(now_ts)
        archive_path = self.root / DEFAULT_TASKS_ARCHIVE_FILE
        eff_keep = max(0, int(keep_recent))
        eff_cap = max(eff_keep, int(max_terminal_keep))
        with _FileLock(self.lock_path):
            doc = _read_store_doc(self.tasks_path)
            to_archive, kept = _partition_compactable_tasks(
                doc["tasks"], eff_keep, max(0.0, float(max_age_sec)), ts_now, eff_cap
            )
            if not to_archive:
                return {"archived_count": 0, "kept_count": len(kept), "archived_ids": []}
            seen_ids = _read_archived_task_ids(archive_path)
            new_rows = [rec for rec in to_archive if str(rec.get("task_id") or "") not in seen_ids]
            _append_jsonl_fsync(archive_path, new_rows)
            doc["tasks"] = kept
            write_json_atomic(self.tasks_path, doc)
        return {"archived_count": len(to_archive), "kept_count": len(kept), "archived_ids": [str(r.get("task_id") or "") for r in to_archive]}


def _task_sort_ts(rec: dict) -> float:
    for key in ("updated_at", "last_activity_at", "created_at"):
        ts = parse_iso_ts(rec.get(key))
        if ts is not None:
            return ts
    return 0.0


def _partition_compactable_tasks(
    tasks: dict,
    keep_recent: int,
    max_age_sec: float,
    now_ts: float,
    max_terminal_keep: int = DEFAULT_TERMINAL_MAX_KEEP,
) -> tuple:
    kept = {}
    terminal = []
    for tid, rec in tasks.items():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("status") or "").upper() in TERMINAL_TASK_STATES:
            terminal.append((tid, rec))
        else:
            kept[tid] = rec
    terminal.sort(key=lambda pair: (_task_sort_ts(pair[1]), str(pair[0])), reverse=True)
    hard_cap = max(keep_recent, int(max_terminal_keep))
    for tid, rec in terminal[:keep_recent]:
        kept[tid] = rec
    to_archive = []
    for tid, rec in terminal[keep_recent:hard_cap]:
        rec_ts = _task_sort_ts(rec)
        if rec_ts > 0 and (now_ts - rec_ts) > max_age_sec:
            to_archive.append(rec)
        else:
            kept[tid] = rec
    for _, rec in terminal[hard_cap:]:
        to_archive.append(rec)
    return to_archive, kept


def _read_archived_task_ids(archive_path: pathlib.Path) -> set:
    if not archive_path.exists():
        return set()
    seen = set()
    try:
        with open(archive_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("task_id"):
                    seen.add(str(rec["task_id"]))
    except OSError:
        return set()
    return seen


def _append_jsonl_fsync(path: pathlib.Path, rows: list) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def _sync_completion_timestamp(record: dict, meta: dict, now: str) -> bool:
    live_status = str(meta.get("status") or "").upper()
    is_busy = bool(meta.get("is_generating") or meta.get("has_pending_card") or int(meta.get("active_streams") or 0) > 0)
    if live_status == "TURN_COMPLETED" and not is_busy:
        if not record.get("turn_completed_at"):
            record["turn_completed_at"] = str(meta.get("turn_completed_at") or now or utc_now_iso())
            return True
        return False
    if live_status in ("RUNNING", "STARTING", "SETTLING") or is_busy:
        if record.get("turn_completed_at"):
            record["turn_completed_at"] = ""
            return True
    return False


def _sync_live_record_fields(record: dict, url: str, meta: dict, now: str = "") -> bool:
    dirty = False
    merged = merge_chat_url(record.get("chat_url", ""), url)
    if merged and merged != str(record.get("chat_url") or ""):
        record["chat_url"] = merged
        dirty = True
    if isinstance(meta, dict):
        live_turn = int(meta.get("turn_seq") or 0)
        if live_turn > int(record.get("turn_seq") or 0):
            record["turn_seq"] = live_turn
            record["turn_completed_at"] = ""
            record["last_activity_at"] = now or utc_now_iso()
            dirty = True
        live_st = str(meta.get("status") or "").strip().upper()
        if live_st and live_st != str(record.get("lease_status") or "").strip().upper():
            record["lease_status"] = live_st
            dirty = True
        dirty = _sync_completion_timestamp(record, meta, now) or dirty
    return dirty


def _reconcile_active_record(
    record: dict,
    live_lease_ids: set,
    url_map: dict,
    meta_map: dict,
    now: str,
) -> tuple:
    lid = str(record.get("lease_id") or "")
    if lid in live_lease_ids:
        dirty = _sync_live_record_fields(record, url_map.get(lid, ""), meta_map.get(lid) or {}, now=now)
        if dirty:
            record["updated_at"] = now
        return False, dirty
    record["status"] = "RELEASED"
    record["updated_at"] = now
    return True, True


def merge_chat_url(existing: str, candidate: str) -> str:
    from app.diag_store import extract_chat_id

    cur = str(existing or "").strip()
    nxt = str(candidate or "").strip()
    if extract_chat_id(cur):
        return cur
    if extract_chat_id(nxt):
        return nxt
    return nxt or cur
