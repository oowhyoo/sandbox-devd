import datetime
import fcntl
import json
import os
import pathlib
import time
from typing import Optional

from history.client import HistoryError


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def write_text_atomic(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_json_atomic(path: pathlib.Path, doc: dict) -> None:
    write_text_atomic(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")


class HistoryLock:
    def __init__(self, lock_path: pathlib.Path, wait_timeout_sec: float = 0.0, poll_interval_sec: float = 0.1):
        self.lock_path = pathlib.Path(lock_path)
        self.wait_timeout_sec = max(0.0, float(wait_timeout_sec or 0.0))
        self.poll_interval_sec = max(0.01, float(poll_interval_sec or 0.1))
        self._fd: Optional[int] = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self.wait_timeout_sec
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.close(fd)
                    raise HistoryError("ERR_HISTORY_LOCKED", f"history job already running ({self.lock_path})", 409) from exc
                time.sleep(min(self.poll_interval_sec, remaining))
        self._fd = fd
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def _yaml_escape(text: str) -> str:
    clean = str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{clean}"'


def _format_attachments_md(atts: list) -> list:
    if not atts:
        return []
    lines = ["### Attachments"]
    for att in atts:
        kind = att.get("kind") or "file"
        label = att.get("label") or att.get("url") or "attachment"
        url = att.get("url") or ""
        suffix = f" ({url})" if url else ""
        lines.append(f"- [{kind}] {label}{suffix}")
    lines.append("")
    return lines


def _format_turn_md(turn: dict, include_thoughts: bool) -> list:
    role = "User" if turn.get("role") == "user" else "Gemini"
    lines = [f"## {role}", ""]
    thoughts = str(turn.get("thoughts") or "").strip()
    if include_thoughts and thoughts:
        lines.extend(["<details>", "<summary>Thinking</summary>", "", thoughts, "", "</details>", ""])
    body = str(turn.get("markdown") or "").strip()
    if body:
        lines.extend([body, ""])
    lines.extend(_format_attachments_md(turn.get("attachments") or []))
    return lines


def render_chat_markdown(chat: dict, include_thoughts: bool = False) -> str:
    cid = str(chat.get("chat_id") or "")
    title = str(chat.get("title") or cid)
    url = str(chat.get("url") or f"https://gemini.google.com/app/{cid}")
    exported_at = str(chat.get("captured_at") or utc_now_iso())
    lines = [
        "---",
        f"chat_id: {_yaml_escape(cid)}",
        f"title: {_yaml_escape(title)}",
        f"url: {_yaml_escape(url)}",
        f"exported_at: {_yaml_escape(exported_at)}",
        "---",
        "",
        f"# {title}",
        "",
    ]
    for turn in chat.get("turns") or []:
        lines.extend(_format_turn_md(turn, include_thoughts))
    return "\n".join(lines).rstrip() + "\n"


class HistoryStore:
    def __init__(self, data_dir: pathlib.Path):
        self.data_dir = pathlib.Path(data_dir)
        self.index_path = self.data_dir / "index.json"
        self.chats_dir = self.data_dir / "chats"
        self.trash_dir = self.data_dir / "trash_backup"
        self.lock_path = self.data_dir / "history.lock"
        self.report_path = self.data_dir / "delete-report.json"

    def lock(self, wait_timeout_sec: float = 0.0) -> HistoryLock:
        return HistoryLock(self.lock_path, wait_timeout_sec=wait_timeout_sec)

    def load_index(self) -> dict:
        if not self.index_path.exists():
            return {"version": 1, "updated_at": None, "records": {}}
        doc = json.loads(self.index_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("records"), dict):
            return {"version": 1, "updated_at": None, "records": {}}
        return doc

    def save_index(self, doc: dict) -> None:
        doc["version"] = 1
        doc["updated_at"] = utc_now_iso()
        write_json_atomic(self.index_path, doc)

    def merge_listed_items(self, items: list) -> dict:
        doc = self.load_index()
        recs = doc["records"]
        now = utc_now_iso()
        for item in items:
            cid = str(item.get("chat_id") or "").strip()
            if not cid:
                continue
            prev = dict(recs.get(cid) or {})
            recs[cid] = {
                "chat_id": cid,
                "url": str(item.get("url") or prev.get("url") or f"https://gemini.google.com/app/{cid}"),
                "title": str(item.get("title") or prev.get("title") or cid),
                "pinned": bool(item.get("pinned", False)),
                "sidebar_index": int(item.get("sidebar_index", 0)),
                "first_seen_at": prev.get("first_seen_at") or now,
                "last_seen_at": now,
                "exported_at": prev.get("exported_at"),
                "exported_complete": prev.get("exported_complete"),
                "exported_turns": prev.get("exported_turns"),
                "deleted_at": prev.get("deleted_at"),
                "status": prev.get("status") if prev.get("deleted_at") else "active",
            }
        self.save_index(doc)
        return doc

    def chat_paths(self, chat_id: str) -> tuple:
        return self.chats_dir / f"{chat_id}.json", self.chats_dir / f"{chat_id}.md"

    def is_exported(self, chat_id: str, index_doc: Optional[dict] = None) -> bool:
        jpath, mpath = self.chat_paths(chat_id)
        if not (jpath.is_file() and mpath.is_file() and jpath.stat().st_size > 0 and mpath.stat().st_size > 0):
            return False
        idx = index_doc if isinstance(index_doc, dict) else self.load_index()
        rec = idx.get("records", {}).get(chat_id)
        if isinstance(rec, dict) and isinstance(rec.get("exported_complete"), bool):
            turns = rec.get("exported_turns")
            if turns is not None and int(turns or 0) <= 0:
                return False
            return bool(rec["exported_complete"])
        doc = self.load_exported_chat(chat_id)
        return isinstance(doc, dict) and doc.get("complete") is not False and len(doc.get("turns") or []) > 0

    def load_exported_chat(self, chat_id: str) -> Optional[dict]:
        jpath, _ = self.chat_paths(chat_id)
        if not jpath.is_file():
            return None
        try:
            return json.loads(jpath.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save_exported_chat(self, chat: dict, include_thoughts: bool = False) -> tuple:
        cid = str(chat["chat_id"])
        jpath, mpath = self.chat_paths(cid)
        write_json_atomic(jpath, chat)
        write_text_atomic(mpath, render_chat_markdown(chat, include_thoughts=include_thoughts))
        doc = self.load_index()
        prev = dict(doc["records"].get(cid) or {})
        now = utc_now_iso()
        doc["records"][cid] = {
            "chat_id": cid,
            "url": str(chat.get("url") or prev.get("url") or f"https://gemini.google.com/app/{cid}"),
            "title": str(chat.get("title") or prev.get("title") or cid),
            "pinned": bool(prev.get("pinned", False)),
            "sidebar_index": int(prev.get("sidebar_index", 0)),
            "first_seen_at": prev.get("first_seen_at") or now,
            "last_seen_at": prev.get("last_seen_at") or now,
            "exported_at": now,
            "exported_complete": bool(chat.get("complete", True)),
            "exported_turns": len(chat.get("turns") or []),
            "deleted_at": prev.get("deleted_at"),
            "status": prev.get("status") or "active",
        }
        self.save_index(doc)
        return jpath, mpath

    def write_trash_backup(self, chat: dict, batch_stamp: str, include_thoughts: bool = False) -> tuple:
        cid = str(chat["chat_id"])
        bdir = self.trash_dir / batch_stamp
        jpath = bdir / f"{cid}.json"
        mpath = bdir / f"{cid}.md"
        write_json_atomic(jpath, chat)
        write_text_atomic(mpath, render_chat_markdown(chat, include_thoughts=include_thoughts))
        if not (jpath.is_file() and mpath.is_file() and jpath.stat().st_size > 2 and mpath.stat().st_size > 2):
            raise HistoryError("ERR_BACKUP_FAILED", f"trash backup verification failed for {cid}", 500)
        return jpath, mpath

    def mark_deleted(self, chat_id: str) -> None:
        doc = self.load_index()
        prev = dict(doc["records"].get(chat_id) or {"chat_id": chat_id})
        prev["deleted_at"] = utc_now_iso()
        prev["status"] = "deleted"
        doc["records"][chat_id] = prev
        self.save_index(doc)

    def write_delete_report(self, report: dict) -> pathlib.Path:
        write_json_atomic(self.report_path, report)
        return self.report_path
