"""24h Quota-Harvesting Portfolio Patrol with Evolver-style dedup & stagnation guards (VNEXT-06).

Grounded in docs/specs/vnext-06-portfolio-patrol-and-best-practices.md:
- Zero-LLM deterministic scanning and eligibility gating (Anthropic workflows-first).
- Single bounded mission enqueue per harvest cycle through the centralized DAG + Critic
  bottleneck (Google Research scaling laws; Anthropic Generator/Evaluator separation).
- Signal deduplication (260-char clipped sha256, >=3/8 window suppression, 24h cooldown),
  stagnation/repair-loop circuit breakers, and core-protection guards (Evolver GEP; DGM).
- Atomic file-locked checkpoints with monotonic fencing epoch (PB-08; Durable Execution).
- Hard <=20% self-infra cap enforcement (PB-16) and task-typed models (ADR-010).
"""

import hashlib
import json
import pathlib
import re
import time
from typing import Callable, Optional

from task.mission import (
    DEFAULT_MISSIONS_FILE,
    SELF_INFRA_CAP_RATIO,
    _is_self_infra_card,
    cmd_mission,
    read_missions,
)
from swarm.lease_client import UnixLeaseClient
from task.quota import is_5h_reset_imminent, is_weekly_reset_imminent, minutes_until_5h_reset
from task.service import cmd_new
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

HARVESTER_ROLE = "quota_harvester"
HARVESTER_TITLE = "Norn Quota Harvester"
HARVESTER_COOLDOWN_SEC = 1800
EXPIRING_IDLE_5H_MAX_PCT = 50.0

PORTFOLIO_STATE_FILE = "portfolio_patrol_state.json"
PORTFOLIO_LOCK_FILE = ".portfolio_patrol.lock"
DEFAULT_PROJECTS_ROOT = pathlib.Path.home() / "projects"

# Quota-harvesting thresholds (ADR-010 compliant: no model downshifting)
HARVEST_EXPIRING_5H_MAX_PCT = 80.0
HARVEST_EXPIRING_WEEKLY_MAX_PCT = 85.0
HARVEST_SURPLUS_5H_MAX_PCT = 50.0
HARVEST_SURPLUS_WEEKLY_MAX_PCT = 75.0
HARVEST_WEEKLY_5H_CAP_PCT = 70.0

# Evolver GEP-grounded dedup & stagnation constants
SIGNAL_DETAIL_MAX_CHARS = 260
DEDUP_WINDOW_SIZE = 8
DEDUP_WINDOW_HITS = 3
SIGNAL_COOLDOWN_SEC = 86400
REPAIR_LOOP_THRESHOLD = 3
HIGH_FAILURE_RATIO = 0.75
SATURATION_EMPTY_CYCLES = 3
MAX_HISTORY_ENTRIES = 32
DEFAULT_FRESH_LOG_HOURS = 24.0
DEFAULT_MAX_ENQUEUE = 1

FORBIDDEN_CORE_PATHS = (
    "ops/harnesscheck.py",
    "ops/verify-harness.sh",
    "tests/test_harness_gates.py",
    ".env",
    "secrets/",
)

_SKIP_DIR_NAMES = frozenset({"_archive", "__pycache__", "node_modules", ".git"})
_SELF_INFRA_REPO_NAMES = frozenset({"gemini-auto", "sandbox-devd"})
_ACTIVE_MISSION_STATUSES = frozenset({"PENDING", "IN_PROGRESS", "VERIFY_PENDING"})


def _empty_state() -> dict:
    return {
        "version": 1,
        "epoch": 0,
        "updated_at": "",
        "history": [],
        "signal_cooldowns": {},
        "repo_fail_streaks": {},
        "outcomes": [],
    }


def read_portfolio_state(root: pathlib.Path) -> dict:
    path = pathlib.Path(root) / PORTFOLIO_STATE_FILE
    if not path.is_file():
        return _empty_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    state = _empty_state()
    state.update(raw)
    for key in ("history", "outcomes"):
        if not isinstance(state.get(key), list):
            state[key] = []
    for key in ("signal_cooldowns", "repo_fail_streaks"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    state["epoch"] = int(state.get("epoch") or 0)
    return state


def compute_signal_id(repo_name: str, kind: str, detail: str) -> str:
    clipped = re.sub(r"\s+", " ", str(detail or "")).strip()[:SIGNAL_DETAIL_MAX_CHARS]
    canonical = json.dumps(
        {"repo": str(repo_name or "").strip().lower(), "kind": str(kind or "").strip().lower(), "detail": clipped},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


def _extract_pct(usage: dict, key: str) -> Optional[float]:
    val = usage.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return max(0.0, min(100.0, float(val)))


def _pick_harvest_trigger(usage: dict, p5: float, pw: Optional[float], now_ts: float) -> str:
    if is_5h_reset_imminent(usage, now_ts=now_ts) and p5 < HARVEST_EXPIRING_5H_MAX_PCT:
        return "expiring_5h"
    weekly_expiring = pw is not None and pw < HARVEST_EXPIRING_WEEKLY_MAX_PCT and p5 < HARVEST_WEEKLY_5H_CAP_PCT
    if weekly_expiring and is_weekly_reset_imminent(usage, now_ts=now_ts):
        return "expiring_weekly"
    if p5 <= HARVEST_SURPLUS_5H_MAX_PCT and (pw is None or pw <= HARVEST_SURPLUS_WEEKLY_MAX_PCT):
        return "surplus_5h"
    return ""


def _classify_account_harvest(snap: dict, now_ts: float) -> Optional[dict]:
    healthy = bool(snap.get("running")) and str(snap.get("auth_state") or "").upper() == "OK"
    if not healthy or int(snap.get("free_slots") or 0) < 1:
        return None
    usage = snap.get("usage") if isinstance(snap.get("usage"), dict) else {}
    p5 = _extract_pct(usage, "current_pct")
    if p5 is None:
        return None
    pw = _extract_pct(usage, "weekly_pct")
    kind = _pick_harvest_trigger(usage, p5, pw, now_ts)
    if not kind:
        return None
    return {"name": str(snap.get("name") or ""), "trigger_kind": kind, "pct_5h": p5, "pct_weekly": pw}


def _count_active_backlog(root: pathlib.Path) -> tuple:
    doc = read_missions(pathlib.Path(root) / DEFAULT_MISSIONS_FILE) or {}
    missions = [m for m in (doc.get("missions") or []) if isinstance(m, dict)]
    active = [m for m in missions if str(m.get("status") or "PENDING").upper() in _ACTIVE_MISSION_STATUSES]
    non_done = [m for m in missions if str(m.get("status") or "PENDING").upper() != "DONE"]
    return len(active), non_done


def evaluate_harvest_eligibility(
    root: pathlib.Path,
    snaps: list,
    now_ts: Optional[float] = None,
) -> dict:
    """Return whether surplus/expiring quota should trigger a Portfolio Patrol pass."""
    ts = time.time() if now_ts is None else float(now_ts)
    active_count, _ = _count_active_backlog(root)
    if active_count > 0:
        return {"eligible": False, "reason": "user_backlog_non_empty", "trigger_kind": "none", "accounts": [], "active_backlog": active_count}
    eligible_accts = []
    for snap in snaps or []:
        if isinstance(snap, dict):
            hit = _classify_account_harvest(snap, ts)
            if hit is not None:
                eligible_accts.append(hit)
    if not eligible_accts:
        return {"eligible": False, "reason": "no_harvestable_headroom", "trigger_kind": "none", "accounts": [], "active_backlog": 0}
    priority = {"expiring_5h": 0, "expiring_weekly": 1, "surplus_5h": 2}
    eligible_accts.sort(key=lambda a: (priority.get(a["trigger_kind"], 9), a["pct_5h"], a["name"]))
    return {
        "eligible": True,
        "reason": f"harvest_{eligible_accts[0]['trigger_kind']}",
        "trigger_kind": eligible_accts[0]["trigger_kind"],
        "accounts": eligible_accts,
        "active_backlog": 0,
    }


def _newest_mtime_under(directory: pathlib.Path, max_entries: int = 200) -> tuple:
    newest = 0.0
    newest_name = ""
    count = 0
    try:
        for child in directory.iterdir():
            count += 1
            if count > max_entries:
                break
            try:
                mt = child.stat().st_mtime
            except OSError:
                continue
            if mt > newest:
                newest = mt
                newest_name = child.name
    except OSError:
        return 0.0, ""
    return newest, newest_name


def _is_primary_git_repo(path: pathlib.Path) -> bool:
    if not path.is_dir() or path.name.startswith(".") or path.name in _SKIP_DIR_NAMES:
        return False
    # Main repos have `.git` as a directory; linked git worktrees have `.git` as a file.
    return (path / ".git").is_dir()


def _inspect_repo_signals(repo_path: pathlib.Path, now_ts: float, fresh_sec: float) -> list:
    signals = []
    rname = repo_path.name
    abs_repo = str(repo_path.resolve())
    is_infra = rname in _SELF_INFRA_REPO_NAMES
    logs_dir = repo_path / "logs"
    if logs_dir.is_dir():
        newest_mt, newest_name = _newest_mtime_under(logs_dir)
        if newest_mt > 0 and (now_ts - newest_mt) <= fresh_sec:
            detail = f"fresh_logs:{newest_name}"
            signals.append({
                "signal_id": compute_signal_id(rname, "fresh_match_logs", detail),
                "repo": abs_repo,
                "repo_name": rname,
                "kind": "fresh_match_logs",
                "detail": detail,
                "summary": f"Analyze fresh capture/match logs ({newest_name}) in {rname} for regressions or edge cases",
                "suggested_model": "helium",
                "read_only": True,
                "is_self_infra": is_infra,
                "score": 90,
            })
    fail_marker = repo_path / ".pytest_cache" / "v" / "cache" / "lastfailed"
    if fail_marker.is_file():
        try:
            failed_doc = json.loads(fail_marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            failed_doc = {}
        if isinstance(failed_doc, dict) and failed_doc:
            sample = ",".join(sorted(str(k) for k in failed_doc.keys())[:3])
            signals.append({
                "signal_id": compute_signal_id(rname, "test_regression", sample),
                "repo": abs_repo,
                "repo_name": rname,
                "kind": "test_regression",
                "detail": sample[:SIGNAL_DETAIL_MAX_CHARS],
                "summary": f"Investigate and fix failing tests ({sample}) in {rname}",
                "suggested_model": "neon",
                "read_only": False,
                "is_self_infra": is_infra,
                "score": 95,
            })
    if not signals and (repo_path / "AGENTS.md").is_file() and (repo_path / "tests").is_dir():
        detail = f"health_audit:{rname}"
        signals.append({
            "signal_id": compute_signal_id(rname, "health_audit", detail),
            "repo": abs_repo,
            "repo_name": rname,
            "kind": "health_audit",
            "detail": detail,
            "summary": f"Run bounded test & DX health check on {rname} during idle quota window",
            "suggested_model": "helium",
            "read_only": True,
            "is_self_infra": is_infra,
            "score": 40,
        })
    return signals


def scan_portfolio_repos(
    projects_root: Optional[pathlib.Path] = None,
    now_ts: Optional[float] = None,
    fresh_window_hours: float = DEFAULT_FRESH_LOG_HOURS,
) -> list:
    """Zero-LLM scan of active primary Git repos under projects_root."""
    base = pathlib.Path(projects_root or DEFAULT_PROJECTS_ROOT).expanduser()
    if not base.is_dir():
        return []
    ts = time.time() if now_ts is None else float(now_ts)
    fresh_sec = max(60.0, float(fresh_window_hours) * 3600.0)
    signals = []
    for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if not _is_primary_git_repo(child):
            continue
        signals.extend(_inspect_repo_signals(child, ts, fresh_sec))
    signals.sort(key=lambda s: (-int(s.get("score") or 0), s.get("repo_name", ""), s.get("kind", "")))
    return signals


def evaluate_stagnation_guards(state: dict) -> dict:
    """Evaluate Evolver GEP stagnation, repair-loop, and saturation circuit breakers."""
    outcomes = state.get("outcomes") or []
    recent_outcomes = outcomes[-DEDUP_WINDOW_SIZE:]
    fail_ratio = 0.0
    if len(recent_outcomes) >= 4:
        failures = sum(1 for o in recent_outcomes if isinstance(o, dict) and not o.get("ok"))
        fail_ratio = failures / len(recent_outcomes)
    high_failure = len(recent_outcomes) >= 4 and fail_ratio >= HIGH_FAILURE_RATIO

    history = state.get("history") or []
    tail = history[-SATURATION_EMPTY_CYCLES:]
    saturated = len(tail) >= SATURATION_EMPTY_CYCLES and all(
        isinstance(h, dict) and not h.get("enqueued_id") for h in tail
    )
    streaks = state.get("repo_fail_streaks") or {}
    blocked_repos = sorted(r for r, cnt in streaks.items() if int(cnt or 0) >= REPAIR_LOOP_THRESHOLD)
    return {
        "stagnated": high_failure,
        "high_failure_ratio": round(fail_ratio, 3),
        "saturated": saturated,
        "repair_loop_repos": blocked_repos,
    }


def _is_signal_suppressed(signal_id: str, state: dict, now_ts: float) -> str:
    cooldowns = state.get("signal_cooldowns") or {}
    last_ts = cooldowns.get(signal_id)
    if isinstance(last_ts, (int, float)) and (now_ts - float(last_ts)) < SIGNAL_COOLDOWN_SEC:
        return "cooldown_24h"
    recent = (state.get("history") or [])[-DEDUP_WINDOW_SIZE:]
    hits = sum(1 for h in recent if isinstance(h, dict) and signal_id in (h.get("seen_signals") or []))
    if hits >= DEDUP_WINDOW_HITS:
        return "window_dedup_3_of_8"
    return ""


def _would_exceed_self_infra_cap(non_done_missions: list) -> bool:
    infra_count = sum(1 for m in non_done_missions if _is_self_infra_card(str(m.get("id") or "")))
    next_total = len(non_done_missions) + 1
    return ((infra_count + 1) / next_total) > SELF_INFRA_CAP_RATIO


def _build_patrol_mission_opts(signal: dict, trigger_kind: str) -> dict:
    rname = re.sub(r"[^A-Za-z0-9]+", "-", str(signal.get("repo_name") or "REPO")).strip("-").upper()[:12]
    short_hash = str(signal.get("signal_id") or "000000").split(":")[-1][:6].upper()
    is_infra = bool(signal.get("is_self_infra"))
    mid = f"META-PATROL-{rname}-{short_hash}" if is_infra else f"PATROL-{rname}-{short_hash}"
    protected = ", ".join(FORBIDDEN_CORE_PATHS)
    objective = (
        f"[Portfolio Patrol ({trigger_kind}) | signal={signal['signal_id']}] {signal['summary']}. "
        f"Keep changes tightly bounded to this signal; NEVER edit protected harness/eval files ({protected}); "
        "verify with the repository's existing test/harness suite and report the user-visible outcome."
    )
    return {
        "id": mid,
        "priority": 70 if is_infra else 60,
        "repo": signal["repo"],
        "model": signal.get("suggested_model") or "helium",
        "title": signal["summary"][:100],
        "objective": objective,
        "done_criteria": "Bounded change or analysis verified by existing tests and fresh-context Critic without touching protected harness files.",
        "read_only": bool(signal.get("read_only")),
    }


def record_portfolio_outcome(root: pathlib.Path, repo_name: str, ok: bool, now_ts: Optional[float] = None) -> dict:
    """Record a completed portfolio mission outcome under _FileLock for stagnation tracking."""
    ts = time.time() if now_ts is None else float(now_ts)
    with _FileLock(pathlib.Path(root) / PORTFOLIO_LOCK_FILE):
        state = read_portfolio_state(root)
        state["epoch"] += 1
        state["updated_at"] = utc_now_iso()
        outcomes = list(state.get("outcomes") or [])
        outcomes.append({"ts": ts, "repo": str(repo_name or ""), "ok": bool(ok)})
        state["outcomes"] = outcomes[-MAX_HISTORY_ENTRIES:]
        streaks = dict(state.get("repo_fail_streaks") or {})
        key = str(repo_name or "").strip()
        if key:
            streaks[key] = 0 if ok else (int(streaks.get(key) or 0) + 1)
        state["repo_fail_streaks"] = streaks
        write_json_atomic(pathlib.Path(root) / PORTFOLIO_STATE_FILE, state)
    return state


def _select_candidate(signals: list, state: dict, non_done: list, now_ts: float, blocked_repos: set) -> tuple:
    suppressed = []
    for sig in signals:
        rname = str(sig.get("repo_name") or "")
        if rname in blocked_repos:
            suppressed.append({"signal_id": sig["signal_id"], "repo": rname, "reason": "repair_loop_breaker"})
            continue
        sup_reason = _is_signal_suppressed(sig["signal_id"], state, now_ts)
        if sup_reason:
            suppressed.append({"signal_id": sig["signal_id"], "repo": rname, "reason": sup_reason})
            continue
        if sig.get("is_self_infra") and _would_exceed_self_infra_cap(non_done):
            suppressed.append({"signal_id": sig["signal_id"], "repo": rname, "reason": "self_infra_cap_20pct"})
            continue
        return sig, suppressed
    return None, suppressed


def _commit_patrol_checkpoint(root: pathlib.Path, entry: dict, enqueued_sig: Optional[dict], now_ts: float) -> int:
    with _FileLock(pathlib.Path(root) / PORTFOLIO_LOCK_FILE):
        fresh = read_portfolio_state(root)
        fresh["epoch"] += 1
        fresh["updated_at"] = utc_now_iso()
        hist = list(fresh.get("history") or [])
        hist.append(entry)
        fresh["history"] = hist[-MAX_HISTORY_ENTRIES:]
        if enqueued_sig is not None:
            cds = dict(fresh.get("signal_cooldowns") or {})
            cds[enqueued_sig["signal_id"]] = now_ts
            fresh["signal_cooldowns"] = {k: v for k, v in cds.items() if (now_ts - float(v)) < (SIGNAL_COOLDOWN_SEC * 7)}
        write_json_atomic(pathlib.Path(root) / PORTFOLIO_STATE_FILE, fresh)
        return fresh["epoch"]


def _enqueue_chosen_candidate(
    store: TaskStore,
    chosen: Optional[dict],
    trigger_kind: str,
    dry_run: bool,
    enqueue_fn: Optional[Callable],
) -> tuple:
    if chosen is None:
        return None, ""
    m_opts = _build_patrol_mission_opts(chosen, trigger_kind)
    if dry_run:
        return {"id": m_opts["id"], "dry_run": True, "repo": m_opts["repo"], "title": m_opts["title"]}, ""
    adder = enqueue_fn or (lambda o: cmd_mission(store, action="add", opts=o))
    try:
        res = adder(m_opts)
        return {"id": res.get("id", m_opts["id"]), "repo": m_opts["repo"], "title": m_opts["title"]}, ""
    except TaskError as exc:
        return None, f"{exc.code}: {exc}"


def run_portfolio_patrol(
    store: TaskStore,
    snaps: list,
    opts: Optional[dict] = None,
    enqueue_fn: Optional[Callable] = None,
) -> dict:
    """Run one bounded 24h Quota-Harvesting Portfolio Patrol pass."""
    cfg = opts if isinstance(opts, dict) else {}
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    elig = evaluate_harvest_eligibility(store.root, snaps, now_ts=now_ts)
    if not elig["eligible"]:
        return {"ok": True, "triggered": False, "quiet": True, "status": "NO_REPLY", "eligibility": elig}

    state = read_portfolio_state(store.root)
    guards = evaluate_stagnation_guards(state)
    if guards["stagnated"]:
        return {
            "ok": True, "triggered": False, "quiet": False, "status": "STAGNATION_PAUSED",
            "eligibility": elig, "guards": guards,
        }

    signals = scan_portfolio_repos(
        projects_root=cfg.get("projects_root"),
        now_ts=now_ts,
        fresh_window_hours=float(cfg.get("fresh_window_hours") or DEFAULT_FRESH_LOG_HOURS),
    )
    _, non_done = _count_active_backlog(store.root)
    chosen, suppressed = _select_candidate(signals, state, non_done, now_ts, set(guards["repair_loop_repos"]))

    dry_run = bool(cfg.get("dry_run"))
    enqueued, enqueue_error = _enqueue_chosen_candidate(store, chosen, elig["trigger_kind"], dry_run, enqueue_fn)

    hist_entry = {
        "ts": now_ts,
        "trigger_kind": elig["trigger_kind"],
        "seen_signals": [s["signal_id"] for s in signals[:12]],
        "enqueued_id": enqueued["id"] if (enqueued and not dry_run) else "",
        "suppressed_count": len(suppressed),
    }
    epoch = state["epoch"] if dry_run else _commit_patrol_checkpoint(store.root, hist_entry, chosen if enqueued else None, now_ts)
    quiet = enqueued is None
    return {
        "ok": True,
        "triggered": enqueued is not None,
        "quiet": quiet,
        "status": "NO_REPLY" if quiet else "HARVEST_ENQUEUED",
        "epoch": epoch,
        "eligibility": elig,
        "guards": guards,
        "scanned_signals": len(signals),
        "suppressed": suppressed,
        "enqueued": enqueued,
        "enqueue_error": enqueue_error,
    }


def _classify_expiring_idle_account(snap: object, ts: float) -> Optional[dict]:
    if not isinstance(snap, dict):
        return None
    healthy = bool(snap.get("running")) and str(snap.get("auth_state") or "").upper() == "OK"
    if not healthy or int(snap.get("free_slots") or 0) < 1:
        return None
    usage = snap.get("usage") if isinstance(snap.get("usage"), dict) else {}
    p5 = _extract_pct(usage, "current_pct")
    if p5 is None or p5 >= EXPIRING_IDLE_5H_MAX_PCT or not is_5h_reset_imminent(usage, now_ts=ts):
        return None
    mins = minutes_until_5h_reset(usage, now_ts=ts)
    return {
        "name": str(snap.get("name") or ""),
        "current_pct": p5,
        "mins_to_5h_reset": round(float(mins), 1) if mins is not None else 0.0,
        "free_slots": int(snap.get("free_slots") or 0),
    }


def find_expiring_idle_accounts(snaps: list, now_ts: Optional[float] = None) -> list:
    """Return online accounts with mins_to_5h_reset <= 90, current_pct < 50, and free slots."""
    ts = time.time() if now_ts is None else float(now_ts)
    hits = [entry for snap in (snaps or []) if (entry := _classify_expiring_idle_account(snap, ts)) is not None]
    hits.sort(key=lambda a: (a["mins_to_5h_reset"], a["current_pct"], a["name"]))
    return hits


def build_quota_harvester_prompt(accounts: list, signals: list, root: pathlib.Path) -> str:
    """Build a strictly read-only Quota Harvester prompt to mint 2-3 zero-conflict micro-missions."""
    acct_desc = ", ".join(
        f"{a['name']} (5h={a['current_pct']:.0f}%, resets_in={a['mins_to_5h_reset']:.0f}m)"
        for a in accounts[:4]
    )
    seed_desc = "; ".join(
        f"{s['repo_name']}:{s['kind']} ({s['summary'][:60]})"
        for s in (signals or [])[:4]
    ) or "scan active repos under ~/projects"
    protected = ", ".join(FORBIDDEN_CORE_PATHS)
    return " ".join([
        f"[Norn Quota Harvester] Expiring 5h quota is sitting idle with zero runnable missions ({acct_desc}).",
        f"Seed signals: {seed_desc}.",
        f"Mission: Perform a strictly READ-ONLY inspection (never edit source files directly) and mint 2-3 zero-conflict, high-ROI micro-missions (tests, docs, or code hygiene) via `~/.local/bin/devctl -- gtask mission add` into {root / DEFAULT_MISSIONS_FILE}.",
        "Rules: Every minted mission MUST use either `--read-only` or `--worktree true` with disjoint `--lock-scope` so all 2-3 can execute concurrently without conflicts; respect the <=20% self-infra queue cap (priority >= 20); NEVER touch protected harness files (" + protected + ").",
        "Finish cleanly in one turn after enqueuing the 2-3 micro-missions.",
    ])


def _record_harvester_wake(root: pathlib.Path, task_id: str, account: str, now_ts: float) -> int:
    with _FileLock(pathlib.Path(root) / PORTFOLIO_LOCK_FILE):
        fresh = read_portfolio_state(root)
        fresh["epoch"] += 1
        fresh["updated_at"] = utc_now_iso()
        fresh["last_harvester_ts"] = int(now_ts)
        fresh["last_harvester_task_id"] = str(task_id or "")
        fresh["last_harvester_account"] = str(account or "")
        write_json_atomic(pathlib.Path(root) / PORTFOLIO_STATE_FILE, fresh)
        return fresh["epoch"]


def maybe_wake_quota_harvester(
    store: TaskStore,
    snaps: list,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> Optional[dict]:
    """Wake a read-only Quota Harvester subagent when no runnable missions exist and expiring 5h quota sits idle."""
    cfg = opts if isinstance(opts, dict) else {}
    if cfg.get("has_runnable"):
        return None
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    expiring = find_expiring_idle_accounts(snaps, now_ts=now_ts)
    if not expiring:
        return None
    state = read_portfolio_state(store.root)
    guards = evaluate_stagnation_guards(state)
    if guards["stagnated"]:
        return {"ok": True, "triggered": False, "skipped": True, "reason": "stagnation_paused", "expiring_accounts": expiring}
    cooldown = max(0, int(cfg.get("cooldown_sec") if cfg.get("cooldown_sec") is not None else HARVESTER_COOLDOWN_SEC))
    last_ts = float(state.get("last_harvester_ts") or 0.0)
    if not cfg.get("force") and (now_ts - last_ts) < cooldown:
        return {"ok": True, "triggered": False, "skipped": True, "reason": "harvester_cooldown", "expiring_accounts": expiring}
    target = expiring[0]
    signals = scan_portfolio_repos(projects_root=cfg.get("projects_root"), now_ts=now_ts) if cfg.get("projects_root") else []
    if cfg.get("dry_run"):
        return {"ok": True, "triggered": True, "dry_run": True, "account": target["name"], "model": "helium", "role": HARVESTER_ROLE, "expiring_accounts": expiring}
    task_opts = {
        "account": target["name"],
        "auto": False,
        "model": "helium",
        "fallback": False,
        "reuse": False,
        "title": HARVESTER_TITLE,
        "role": HARVESTER_ROLE,
        "idle": "30m",
        "max_steers": 4,
        "prompt": build_quota_harvester_prompt(expiring, signals, store.root),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message, "expiring_accounts": expiring}
    tid = str(res.get("task_id") or "")
    epoch = _record_harvester_wake(store.root, tid, target["name"], now_ts)
    return {
        "ok": True,
        "triggered": True,
        "skipped": False,
        "account": target["name"],
        "model": "helium",
        "role": HARVESTER_ROLE,
        "task_id": tid,
        "epoch": epoch,
        "expiring_accounts": expiring,
    }
