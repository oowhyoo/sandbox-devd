import json
import pathlib
import time
from typing import Callable, Optional

from swarm.lease_client import UnixLeaseClient
from task.service import cmd_new, cmd_read, cmd_rm
from task.store import TaskError, TaskStore, utc_now_iso, write_json_atomic

OBSERVER_TITLE = "GTask Macro Observer"
DEFAULT_MISSIONS_FILE = "missions.json"
DEFAULT_HANDOFF_FILE = "observer_handoff.md"
_ACTIVE_STATUSES = ("IN_PROGRESS", "PENDING")
_DONE_TASK_STATES = ("TURN_COMPLETED", "RELEASED", "HALTED")
DEFAULT_REACTIVE_GAP_SEC = 90


def _read_missions(path: pathlib.Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _pick_next_mission(missions: list) -> Optional[dict]:
    candidates = [m for m in missions if isinstance(m, dict) and m.get("status") in _ACTIVE_STATUSES]
    if not candidates:
        return None
    order = {"IN_PROGRESS": 0, "PENDING": 1}
    candidates.sort(key=lambda m: (order.get(m.get("status"), 9), int(m.get("priority") or 50), str(m.get("id") or "")))
    return candidates[0]


def _should_run_observer(doc: dict, next_mission: Optional[dict]) -> bool:
    cfg = doc.get("config") or {}
    ticks = int(cfg.get("ticks_completed") or 0)
    every_n = max(1, int(cfg.get("observer_every_n_ticks") or 2))
    if next_mission is None:
        return True
    if ticks > 0 and ticks % every_n == 0:
        return True
    if int(next_mission.get("attempts") or 0) >= 2:
        return True
    return False


def _find_active_observer(store: TaskStore) -> Optional[dict]:
    for rec in reversed(store.list_tasks()):
        if rec.get("status") != "ACTIVE":
            continue
        raw = str(rec.get("title") or "").removesuffix(" - Google Gemini").strip()
        if raw == OBSERVER_TITLE:
            return rec
    return None


def _observer_needs_rotation(store: TaskStore, rec: dict, cfg: dict, client_factory: Callable) -> bool:
    max_turns = max(1, int(cfg.get("observer_max_turns") or 5))
    max_age = max(600, int(cfg.get("observer_max_age_sec") or 4500))
    try:
        snap = cmd_read(store, rec["task_id"], full=False, client_factory=client_factory)
    except TaskError:
        return True
    if int(snap.get("turn_seq") or 0) >= max_turns:
        return True
    created = str(rec.get("created_at") or "")
    if created:
        try:
            import datetime
            ts = datetime.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
            if (time.time() - ts) >= max_age:
                return True
        except ValueError:
            pass
    return False


def _build_observer_prompt(root: pathlib.Path, rotated: bool) -> str:
    handoff_path = root / DEFAULT_HANDOFF_FILE
    missions_path = root / DEFAULT_MISSIONS_FILE
    rot_note = "You are a FRESH blank Macro Observer session inheriting from the previous Observer." if rotated else "Continue your Macro Observer oversight."
    return " ".join([
        f"{rot_note} Step outside any single task and audit the ENTIRE pipeline end-to-end via devctl (devctl -> gtask CLI/patrol/mission -> bridge.py -> Chrome extension -> Docker/systemd -> docs/skills):",
        f"(1) Read {handoff_path}, {missions_path}, {root / 'patrol_status.json'}, {root / 'quota_state.json'}, {root / 'accounts'}/{{pro,pro01}}/state/{{status.json,events.jsonl,diagnostics.jsonl}} (tails/counters), and ~/projects/sandbox-devd/extras/gemini-auto/docs/{{gtask-bootstrap-report.md,meta-system-audit.md}}.",
        "(2) Anti-laziness & Anti-band-aid audit: verify recent git diffs/tests for any DONE mission; REOPEN if unverified OR if it only applied a minimal surface band-aid instead of fixing the structural root cause.",
        "(3) Anti-grinding stop-loss: if a mission has >=3 distinct attempts without convergence, mark it PARKED_NEEDS_DECISION with a concise diagnostic dossier and unblock the next priority.",
        "(4) Immediate structural derivation & dynamic backlog: whenever you spot anomalies in ANY link (e.g. reload_budget_exhausted, stall->close races, orphan tabs, WS drops, quota waste, doc/ADR drift across gemini-auto, doudizhu-assist, leigod-auto-pause, Debian hygiene, careful dual-track devctl), IMMEDIATELY derive and inject prioritized structural refactoring cards (P5-P20) into missions.json—never just log passive complaints.",
        "(5) Rewrite observer_handoff.md concisely (<250 words) so the next fresh Observer inherits full context, and append a timestamped summary to docs/gtask-bootstrap-report.md.",
        "Guardrails: never touch live devd, never restart the container hosting your own session, never delete user code/saves/backups, and never bypass CAPTCHA/login.",
    ])


def _build_worker_prompt(mission: dict, root: pathlib.Path) -> str:
    mid = mission.get("id", "M?")
    repo = mission.get("repo", "")
    obj = mission.get("objective", "")
    criteria = mission.get("done_criteria", "")
    return " ".join([
        f"Execute Mission {mid}: {mission.get('title', '')} (target: {repo}).",
        f"Objective: {obj}",
        f"Done Criteria (mandatory primary verification): {criteria}",
        "Engineering bar: optimize the whole chain structurally—NO minimal band-aid patches; fix root causes and clean architectural seams within repo harness gates; if you uncover a deeper systemic issue outside this card, immediately add a prioritized structural follow-up card in missions.json.",
        "Rules: Use in-session subagents for parallel exploration to avoid sidebar pollution; use `devctl -- gtask` to delegate sub-tasks when beneficial; follow repo AGENTS.md/GLOSSARY.md/ADRs; keep devctl commands atomic (no && chains, use `devctl -w -- python3 -m unittest ...`);",
        f"when finished or blocked, update status/notes in {root / DEFAULT_MISSIONS_FILE} and append a verified entry to ~/projects/sandbox-devd/extras/gemini-auto/docs/gtask-bootstrap-report.md.",
        "Guardrails: never touch live devd, never restart your own container, never delete user data/backups, never bypass CAPTCHA/login.",
    ])


def _dispatch_observer(store: TaskStore, doc: dict, client_factory: Callable) -> dict:
    cfg = doc.get("config") or {}
    existing = _find_active_observer(store)
    rotated = False
    if existing and _observer_needs_rotation(store, existing, cfg, client_factory):
        try:
            cmd_rm(store, existing["task_id"], client_factory=client_factory)
        except TaskError:
            pass
        rotated = True
    opts = {
        "auto": True,
        "model": str(cfg.get("observer_model") or "neon"),
        "fallback": True,
        "reuse": not rotated,
        "title": OBSERVER_TITLE,
        "idle": "2h",
        "max_steers": 12,
        "prompt": _build_observer_prompt(store.root, rotated=rotated or not existing),
    }
    res = cmd_new(store, opts, client_factory=client_factory)
    return {"role": "observer", "ok": True, "task_id": res.get("task_id"), "account": res.get("account"), "model": res.get("model"), "rotated": rotated, "reused": bool(res.get("reused"))}


def _is_task_running(store: TaskStore, task_id: str, client_factory: Callable) -> bool:
    if not task_id:
        return False
    try:
        snap = cmd_read(store, task_id, full=False, client_factory=client_factory)
    except TaskError:
        return False
    return str(snap.get("status") or "") in ("RUNNING", "ACTIVE", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL")


def _last_dispatched_finished(store: TaskStore, doc: dict, client_factory: Callable) -> bool:
    last = (doc.get("config") or {}).get("last_outcome")
    if not isinstance(last, dict) or last.get("skipped"):
        return False
    tid = str(last.get("task_id") or "")
    if not tid:
        return False
    try:
        snap = cmd_read(store, tid, full=False, client_factory=client_factory)
        return str(snap.get("status") or "") in _DONE_TASK_STATES
    except TaskError:
        return True


def _dispatch_worker(store: TaskStore, mission: dict, client_factory: Callable) -> dict:
    mid = str(mission.get("id") or "M00")
    last_tid = str(mission.get("last_task_id") or "")
    if _is_task_running(store, last_tid, client_factory):
        return {"role": "worker", "mission_id": mid, "skipped": True, "reason": "worker_still_running", "task_id": last_tid}
    title = f"Mission {mid}: {str(mission.get('title') or '')[:40]}"
    opts = {
        "auto": True,
        "model": str(mission.get("model") or "helium"),
        "fallback": True,
        "reuse": True,
        "title": title,
        "idle": "2h",
        "max_steers": 15,
        "prompt": _build_worker_prompt(mission, store.root),
    }
    res = cmd_new(store, opts, client_factory=client_factory)
    mission["status"] = "IN_PROGRESS"
    mission["attempts"] = int(mission.get("attempts") or 0) + 1
    mission["last_task_id"] = res.get("task_id")
    mission["last_run_at"] = utc_now_iso()
    return {"role": "worker", "mission_id": mid, "ok": True, "task_id": res.get("task_id"), "account": res.get("account"), "model": res.get("model"), "reused": bool(res.get("reused"))}


def _tick_blocked_reason(store: TaskStore, doc: dict, now_ts: float, force: bool, client_factory: Callable) -> Optional[dict]:
    cfg = doc.get("config") or {}
    if not cfg.get("enabled") and not force:
        return {}
    ticks = int(cfg.get("ticks_completed") or 0)
    max_ticks = int(cfg.get("max_total_ticks") or 48)
    if not force and ticks >= max_ticks:
        return {"skipped": True, "ticks_completed": ticks, "max_total_ticks": max_ticks}
    elapsed = now_ts - float(cfg.get("last_tick_ts") or 0)
    min_gap = int(cfg.get("min_worker_interval_sec") or 900)
    reactive_gap = int(cfg.get("min_reactive_gap_sec") or DEFAULT_REACTIVE_GAP_SEC)
    if force or elapsed >= min_gap:
        return None
    if elapsed >= reactive_gap and _last_dispatched_finished(store, doc, client_factory):
        return None
    return {"skipped": True, "ticks_completed": ticks, "max_total_ticks": max_ticks}


def run_mission_tick(store: TaskStore, force: bool = False, client_factory: Callable = UnixLeaseClient) -> Optional[dict]:
    mpath = store.root / DEFAULT_MISSIONS_FILE
    doc = _read_missions(mpath)
    if not doc:
        return None
    cfg = doc.setdefault("config", {})
    now_ts = time.time()
    blocked = _tick_blocked_reason(store, doc, now_ts, force, client_factory)
    if blocked is not None:
        return blocked or None
    next_m = _pick_next_mission(doc.get("missions") or [])
    try:
        outcome = _dispatch_observer(store, doc, client_factory) if _should_run_observer(doc, next_m) else _dispatch_worker(store, next_m, client_factory)
    except TaskError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}
    ticks = int(cfg.get("ticks_completed") or 0) + (0 if outcome.get("skipped") else 1)
    cfg["ticks_completed"] = ticks
    cfg["last_tick_ts"] = int(now_ts)
    cfg["last_outcome"] = outcome
    if ticks >= int(cfg.get("max_total_ticks") or 48):
        cfg["enabled"] = False
    write_json_atomic(mpath, doc)
    return outcome


def cmd_mission(store: TaskStore, action: str = "status", opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    cfg_opts = opts if isinstance(opts, dict) else {}
    act = str(action or "status").strip().lower()
    mpath = store.root / DEFAULT_MISSIONS_FILE
    doc = _read_missions(mpath)
    if not doc:
        return {"ok": True, "action": act, "configured": False, "missions": []}
    if act == "status":
        return {"ok": True, "action": "status", "configured": True, "config": doc.get("config") or {}, "missions": doc.get("missions") or []}
    if act in ("pause", "resume"):
        doc.setdefault("config", {})["enabled"] = (act == "resume")
        write_json_atomic(mpath, doc)
        return {"ok": True, "action": act, "enabled": doc["config"]["enabled"]}
    if act == "tick":
        outcome = run_mission_tick(store, force=bool(cfg_opts.get("force")), client_factory=client_factory)
        return {"ok": True, "action": "tick", "outcome": outcome}
    raise TaskError("ERR_INVALID_ARGS", f"Unknown mission action: {act!r}", 2)
