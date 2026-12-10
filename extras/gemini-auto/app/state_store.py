import hashlib
import json
import os
import pathlib
import tempfile
import time

STATE_DIR = pathlib.Path("/data/state")
STATUS_FILE = STATE_DIR / "status.json"
EVENTS_FILE = STATE_DIR / "events.jsonl"
CONTROL_FILE = STATE_DIR / "control.json"
REFLEX_CORE_JS_PATH = pathlib.Path(__file__).resolve().parent / "reflex_core.js"
REFLEX_JS_PATH = pathlib.Path(__file__).resolve().parent / "page_reflex.js"


def _atomic_write_text(path: pathlib.Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def log_event(kind: str, **fields):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "epoch": round(time.time(), 2), "kind": kind, **fields}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    try:
        if EVENTS_FILE.stat().st_size > 1_200_000:
            lines = EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-2500:]
            _atomic_write_text(EVENTS_FILE, "\n".join(lines) + "\n")
    except OSError:
        pass


def load_saved_counters():
    if not STATUS_FILE.exists():
        return 0, 0
    try:
        prev = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        return int(prev.get("total_approved") or 0), int(prev.get("total_dead_stream_refreshes") or 0)
    except Exception:
        return 0, 0


def _extract_recent_approval(line: str, cutoff: float):
    try:
        ev = json.loads(line)
    except Exception:
        return None
    if ev.get("kind") != "auto_approved":
        return None
    ep = float(ev.get("epoch") or 0.0)
    url = str(ev.get("url") or "").split("?", 1)[0].rstrip("/")
    return (url, ep) if (url and ep >= cutoff) else None


def load_recent_approvals(max_age_sec: float = 180.0, now: float = None) -> dict:
    if not EVENTS_FILE.exists():
        return {}
    cutoff = (now if now is not None else time.time()) - max_age_sec
    recent = {}
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
    except OSError:
        return {}
    for line in lines:
        hit = _extract_recent_approval(line, cutoff)
        if hit:
            recent[hit[0]] = max(recent.get(hit[0], 0.0), hit[1])
    return recent


def read_control_if_changed(last_sig):
    if not CONTROL_FILE.exists():
        return None, last_sig
    try:
        st = CONTROL_FILE.stat()
        raw = CONTROL_FILE.read_bytes()
        sig = (st.st_mtime_ns, st.st_ino, hashlib.sha256(raw).hexdigest())
        if last_sig and sig[2] == last_sig[2]:
            return None, sig
        return json.loads(raw.decode("utf-8")), sig
    except Exception:
        return None, last_sig


def write_supervisor_status(snapshot: dict):
    doc = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "pid": os.getpid(),
        "engine": "reactive-v3",
        **snapshot,
    }
    _atomic_write_text(STATUS_FILE, json.dumps(doc, ensure_ascii=False, indent=2))


def reflex_script_version() -> str:
    payload = REFLEX_CORE_JS_PATH.read_bytes() + b"\n" + REFLEX_JS_PATH.read_bytes()
    return hashlib.sha256(payload).hexdigest()[:12]


def build_reflex_call(app_origin: str, initial_enabled: bool) -> str:
    core_src = REFLEX_CORE_JS_PATH.read_text(encoding="utf-8").strip()
    adapter_src = REFLEX_JS_PATH.read_text(encoding="utf-8").strip().rstrip(";")
    ver = reflex_script_version()
    return f"{core_src}\n({adapter_src})({json.dumps(app_origin)}, {'true' if initial_enabled else 'false'}, {json.dumps(ver)});"
