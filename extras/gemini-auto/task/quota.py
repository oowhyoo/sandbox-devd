import datetime
import json
import pathlib
import re
import time
from typing import Optional

from account_ctx import resolve_root
from task.store import _FileLock, write_json_atomic

QUOTA_VERSION = 1
WINDOW_5H_SEC = 5 * 3600
DEFAULT_COOLDOWN_MINUTES = 30
_QUOTA_SIGNAL_RE = re.compile(
    r"(?:reached your (?:usage |)limit|usage limit|rate limit|quota exceeded|"
    r"too many requests|try again (?:later|in \d+)|limit resets|"
    r"达到.*上限|已达限额|配额已满|超出限制)",
    re.IGNORECASE,
)


def _iso_from_ts(ts: float) -> str:
    return (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def detect_quota_signal(text: str) -> str:
    raw = str(text or "")
    sample = raw if len(raw) <= 2400 else f"{raw[:1200]}\n{raw[-1200:]}"
    match = _QUOTA_SIGNAL_RE.search(sample)
    return match.group(0) if match else ""


def _read_quota_doc(path: pathlib.Path) -> dict:
    if not path.exists():
        return {"version": QUOTA_VERSION, "dispatches": [], "cooldowns": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": QUOTA_VERSION, "dispatches": [], "cooldowns": {}}
    if not isinstance(data, dict):
        return {"version": QUOTA_VERSION, "dispatches": [], "cooldowns": {}}
    dispatches = data.get("dispatches") if isinstance(data.get("dispatches"), list) else []
    cooldowns = data.get("cooldowns") if isinstance(data.get("cooldowns"), dict) else {}
    return {"version": QUOTA_VERSION, "dispatches": dispatches, "cooldowns": cooldowns}


def _prune_doc(doc: dict, now_ts: float) -> None:
    cutoff = now_ts - WINDOW_5H_SEC
    doc["dispatches"] = [
        d for d in doc["dispatches"]
        if isinstance(d, dict) and float(d.get("ts") or 0) >= cutoff
    ]
    doc["cooldowns"] = {
        k: v for k, v in doc["cooldowns"].items()
        if isinstance(v, dict) and float(v.get("until_ts") or 0) > now_ts
    }


def _active_cooldown(cooldowns: dict, account: str, model: str, now_ts: float) -> Optional[dict]:
    for key in (f"{account}:*", f"{account}:{model}"):
        entry = cooldowns.get(key)
        if isinstance(entry, dict) and float(entry.get("until_ts") or 0) > now_ts:
            return dict(entry, key=key, remaining_min=max(1, int((float(entry["until_ts"]) - now_ts) / 60) + 1))
    return None


class QuotaStore:
    def __init__(self, root: Optional[pathlib.Path] = None):
        self.root = resolve_root(root)
        self.path = self.root / "quota_state.json"
        self.lock_path = self.root / ".quota.lock"

    def load(self, now_ts: Optional[float] = None) -> dict:
        ts = time.time() if now_ts is None else float(now_ts)
        doc = _read_quota_doc(self.path)
        _prune_doc(doc, ts)
        return doc

    def record_dispatch(self, account: str, model: str, now_ts: Optional[float] = None) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            doc["dispatches"].append({"ts": int(ts), "account": str(account), "model": str(model or "neon")})
            write_json_atomic(self.path, doc)

    def mark_cooldown(self, account: str, model: str, minutes: int = DEFAULT_COOLDOWN_MINUTES, reason: str = "quota_5h") -> dict:
        ts = time.time()
        mins = max(1, int(minutes))
        until_ts = ts + mins * 60
        eff_model = str(model or "*")
        key = f"{account}:{eff_model}"
        entry = {
            "account": str(account),
            "model": eff_model,
            "reason": str(reason or "quota_5h"),
            "until_ts": int(until_ts),
            "until_iso": _iso_from_ts(until_ts),
        }
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            doc["cooldowns"][key] = entry
            write_json_atomic(self.path, doc)
        return dict(entry, key=key)

    def clear_cooldown(self, account: str, model: str = "") -> list:
        ts = time.time()
        removed = []
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            prefix = f"{account}:"
            target = f"{account}:{model}" if model else ""
            for key in list(doc["cooldowns"].keys()):
                if (target and key == target) or (not target and key.startswith(prefix)):
                    doc["cooldowns"].pop(key, None)
                    removed.append(key)
            write_json_atomic(self.path, doc)
        return removed

    def is_cooled_down(self, account: str, model: str, now_ts: Optional[float] = None) -> Optional[dict]:
        ts = time.time() if now_ts is None else float(now_ts)
        doc = self.load(ts)
        return _active_cooldown(doc["cooldowns"], account, model, ts)

    def summarize_account(self, account: str, now_ts: Optional[float] = None) -> dict:
        ts = time.time() if now_ts is None else float(now_ts)
        doc = self.load(ts)
        counts = {"total": 0, "helium": 0, "neon": 0, "carbon": 0}
        for d in doc["dispatches"]:
            if d.get("account") != account:
                continue
            counts["total"] += 1
            m = str(d.get("model") or "neon")
            if m in counts:
                counts[m] += 1
        prefix = f"{account}:"
        active_cds = [
            dict(v, key=k, remaining_min=max(1, int((float(v["until_ts"]) - ts) / 60) + 1))
            for k, v in doc["cooldowns"].items()
            if k.startswith(prefix)
        ]
        return {"turns_5h": counts, "cooldowns": active_cds}
