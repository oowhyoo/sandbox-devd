"""Data-driven parser registration and mission/quota formatters for gtask."""

from task.board import DEFAULT_RECENT_DONE
from task.digest import DEFAULT_DIGEST_HOURS, DEFAULT_DIGEST_LIMIT
from task.dispatcher import DEFAULT_FALLBACK_TIMEOUT_SEC, DEFAULT_TARGET_CONCURRENCY
from task.epic import add_epic_parser
from task.patrol import DEFAULT_PATROL_IDLE
from task.primary_commit import add_repo_parser
from task.service import (
    DEFAULT_IDLE_SPEC,
    DEFAULT_MAX_STEERS,
    DEFAULT_WAIT_TIMEOUT,
    LATEST_RESPONSE_PREVIEW_CHARS,
)
from task.skills_sync import DEFAULT_SYNC_MODEL, DEFAULT_SYNC_TIMEOUT
from task.watchers import add_watch_parser

GTASK_CAPABILITIES_META = {
    "one_shot": [
        "gtask digest --json  # outcome-oriented user progress summary hiding internal lock/ADR plumbing",
        "gtask snapshot --json  # all sandboxes, live tabs, active tasks, missions, patrol, dispatcher, Meta-Triage",
        "gtask capabilities --json  # machine-readable CLI command & flag manifest",
        "gauto tabs --json  # live browser tabs without manual status.json parsing",
    ],
    "exit_codes": {
        "0": "success",
        "1": "runtime/remote error (offline sandbox, HALTED, no eligible sandbox)",
        "2": "CLI usage / argument validation error (includes self-guiding hint)",
        "3": "ERR_STEER_BUDGET_EXCEEDED",
    },
    "invariants": [
        "All subcommands support --json (including CLI usage errors).",
        "Canonical /app/<id> chat URLs only (ADR-006).",
        "Place flags after the subcommand name.",
    ],
}

_FLAG = {"action": "store_true"}
_JSON_HELP = "Emit machine-readable JSON"


def _opt(default=""):
    return {"default": default}


def _pos(default="", nargs="?"):
    return {"nargs": nargs, "default": default}


_CMD_SPECS = [
    ("accounts", "Show registered account sandboxes, slots, and 5h quota", []),
    ("new", "Spawn a new asynchronous task session (or --reuse active title)", [
        (("-a", "--account"), "Target account sandbox name", _opt()),
        (("--auto",), "Auto-select least-loaded healthy sandbox", _FLAG),
        (("-m", "--model"), "helium | neon | carbon", _opt("neon")),
        (("--fallback",), "Downgrade neon->helium if neon is in cooldown", _FLAG),
        (("--reuse",), "Reuse active session matching -t/--title", _FLAG),
        (("-t", "--title"), "Optional session title", _opt()),
        (("--max-steers",), "Max follow-up steers", {"type": int, "default": DEFAULT_MAX_STEERS}),
        (("--idle",), "Idle timeout duration (e.g. 90m, 2h)", _opt(DEFAULT_IDLE_SPEC)),
        (("--auto-release",), "Auto-release lease once TURN_COMPLETED (one-shot/mission tasks)", _FLAG),
        (("-f", "--file"), "Attach local file (repeatable)", {"dest": "files", "action": "append", "default": []}),
        (("--prompt-file",), "Read prompt text from file", _opt()),
        (("--stdin",), "Read prompt text from stdin", {"dest": "use_stdin", "action": "store_true"}),
        (("prompt",), "Initial prompt for the task session", _pos()),
    ]),
    ("attach", "Attach an existing canonical /app/<id> chat record", [
        (("-a", "--account"), "Target account sandbox name", _opt()),
        (("--max-steers",), "Max follow-up steers", {"type": int, "default": DEFAULT_MAX_STEERS}),
        (("--idle",), "Idle timeout duration (e.g. 90m, 2h)", _opt(DEFAULT_IDLE_SPEC)),
        (("--auto-release",), "Auto-release lease once TURN_COMPLETED", _FLAG),
        (("target",), "Canonical https://gemini.google.com/app/<id> URL or bare chat_id"),
    ]),
    ("ls", "List task sessions reconciled against live leases", [
        (("-a", "--account"), "Filter by account sandbox name", _opt()),
        (("--all",), "Include RELEASED and HALTED sessions", {"dest": "show_all", "action": "store_true"}),
    ]),
    ("read", "Read live state and latest response for a task session", [
        (("task_id",), "Short task ID (e.g. t_1a2b3c)"),
        (("--full",), "Return full latest_response without truncation", _FLAG),
        (("--max-chars",), "Preview length", {"type": int, "default": LATEST_RESPONSE_PREVIEW_CHARS}),
    ]),
    ("send", "Send a follow-up turn asynchronously", [
        (("task_id",), "Short task ID (e.g. t_1a2b3c)"),
        (("-m", "--model"), "helium | neon | carbon", _opt()),
        (("--interrupt",), "Interrupt active generation before sending", _FLAG),
        (("-t", "--title"), "Update session title", _opt()),
        (("-f", "--file"), "Attach local file (repeatable)", {"dest": "files", "action": "append", "default": []}),
        (("--prompt-file",), "Read follow-up message from file", _opt()),
        (("--stdin",), "Read follow-up message from stdin", {"dest": "use_stdin", "action": "store_true"}),
        (("message",), "Follow-up prompt message", _pos()),
    ]),
    ("stop", "Stop active generation without releasing lease slot", [
        (("task_ids",), "One or more short task IDs", {"nargs": "+"}),
    ]),
    ("wait", "Poll task sessions until TURN_COMPLETED, HALTED, or timeout", [
        (("task_ids",), "One or more short task IDs", {"nargs": "+"}),
        (("--timeout",), "Wait timeout (e.g. 30s, 10m, 0=unlimited)", _opt(DEFAULT_WAIT_TIMEOUT)),
        (("--any",), "Return when any target finishes", {"dest": "any_done", "action": "store_true"}),
        (("--partial",), "Exit 0 on partial completion", _FLAG),
        (("--stream",), "Stream deltas/heartbeats until done", _FLAG),
        (("--heartbeat",), "Stream heartbeat interval", _opt("15s")),
    ], "JSON/NDJSON output"),
    ("rm", "Release task session lease(s) while preserving chat_url", [
        (("task_ids",), "One or more short task IDs", {"nargs": "+"}),
        (("--keep-record",), "Keep RELEASED record in tasks.json (default)", _FLAG),
        (("--purge-history",), "Guarded ghistory delete for released chat_id", _FLAG),
        (("--execute",), "Execute delete with --purge-history (ADR-004)", _FLAG),
    ]),
    ("prune", "Reclaim idle completed task session leases across online sandboxes", [
        (("--idle",), "Override idle threshold duration (e.g. 90m, 2h)", _opt()),
    ]),
    ("quota", "Inspect or manage 5h quota counters and cooldowns", [
        (("action",), "status | cooldown | clear", _pos("status")),
        (("account",), "Account sandbox name", _pos()),
        (("model",), "Model name (helium | neon | carbon | *)", _pos()),
        (("--minutes",), "Cooldown duration in minutes", {"type": int, "default": 30}),
        (("--reason",), "Cooldown reason label", _opt("quota_5h")),
        (("--refresh",), "Fetch live Chrome /usage telemetry from running sandboxes", _FLAG),
    ]),
    ("patrol", "Run one host patrol pass (reconcile, quota/memory hygiene, prune, supervise)", [
        (("--idle",), "Idle threshold for pruning (default 90m)", _opt(DEFAULT_PATROL_IDLE)),
        (("--supervise",), "Run converged DAG dispatch and stateless exception wake", _FLAG),
        (("--portfolio",), "Enable 24h quota-harvesting Portfolio Patrol when backlog is empty", _FLAG),
        (("--projects-root",), "Override ~/projects scan root for Portfolio Patrol", _opt()),
        (("--dry-run-portfolio",), "Scan portfolio signals without enqueueing missions", _FLAG),
    ]),
    ("mission", "Inspect/mutate missions (ls|done|reject|park|add|compact|tick)", [
        (("action",), "status|ls|list|done|reject|park|add|promote|compact|pause|resume|tick", _pos("status")),
        (("target_id",), "Mission ID for done/reject/park/promote", _pos()),
        (("--id",), "Mission ID for add", {"dest": "mission_id", "default": ""}),
        (("--priority",), "Mission priority (lower runs first)", {"type": int, "default": 50}),
        (("--repo",), "Target repository path", _opt()),
        (("--model",), "helium | neon | carbon", _opt("helium")),
        (("--lock-scope",), "Subsystem lock scope (e.g. task/, extension/, docs/)", _opt()),
        (("--title",), "Mission title for add", _opt()),
        (("--objective",), "Mission objective text for add", _opt()),
        (("--objective-file",), "Read mission objective from file for add", _opt()),
        (("--done-criteria",), "Done criteria for add", _opt()),
        (("--depends-on",), "Comma-separated dependency mission IDs", _opt()),
        (("--severity",), "Optional severity (P0 exempts self-infra priority floor)", _opt()),
        (("--worktree",), "Optional explicit worktree path", _opt()),
        (("--read-only",), "Mark mission as read-only", _FLAG),
        (("--allow-guarded",), "Pre-authorize guarded harness file edits during integration", _FLAG),
        (("--run-at",), "Optional ISO-8601 scheduled start time (UTC or offset)", _opt()),
        (("--recur",), "Optional recurrence (daily@HH:MM, weekly@MON,FRI@HH:MM, every:Nh/Nd)", _opt()),
        (("--watch-json",), "Optional JSON condition watch spec for recurring missions", _opt()),
        (("--epic-id",), "Optional parent Epic ID", _opt()),
        (("--integration-branch",), "Optional Epic integration branch (e.g. epic/<id>)", _opt()),
        (("--progress-file",), "Optional Epic progress.md handoff ledger path", _opt()),
        (("--notes",), "Completion notes for done", _opt()),
        (("--verified",), "Mark mission as Critic-verified for done", _FLAG),
        (("--escalate",), "Escalate promote to a neon planning session", _FLAG),
        (("--no-spawn",), "Skip auto-spawning initializer on mission promote", _FLAG),
        (("--files",), "Comma-separated discovered files for mission promote", _opt()),
        (("--spec-file",), "Optional spec path to check for [NEEDS CLARIFICATION]", _opt()),
        (("--all",), "Include archived DONE missions in ls", {"dest": "show_all", "action": "store_true"}),
        (("--force",), "Force immediate dispatch tick ignoring enabled/cooldown gates", _FLAG),
    ]),
    ("export", "Policy-safe chat export for a task_id (wraps ghistory host-side)", [
        (("task_id",), "Short task ID (e.g. t_1a2b3c)"),
        (("--include-thoughts",), "Include <details> Thinking block in Markdown", _FLAG),
        (("--force",), "Re-export even if already present locally", _FLAG),
    ]),
    ("meta-audit", "Trigger independent out-of-band Meta-System Observer", [
        (("-m", "--model"), "neon | helium", _opt("neon")),
        (("--force",), "Force run ignoring interval", _FLAG),
    ]),
    ("dispatch", "Event-driven DAG dispatcher (ADR-009)", [
        (("action",), "status | once | run", _pos("status")),
        (("--target-concurrency",), "Target concurrent workers (0 = dynamic per-account sizing)", {"type": int, "default": DEFAULT_TARGET_CONCURRENCY}),
        (("--fallback-sec",), "Bounded fallback timeout in seconds", {"type": float, "default": DEFAULT_FALLBACK_TIMEOUT_SEC}),
        (("--max-cycles",), "Max event loop cycles for run (0 = unlimited)", {"type": int, "default": 0}),
        (("--dry-run",), "Plan without mutating missions or spawning tasks", _FLAG),
        (("--force",), "Ignore wake cooldowns", _FLAG),
    ]),
    ("board", "Read-only project-grouped status board with quota bars", [
        (("--recent",), "Recent archived DONE count (default 5)", {"type": int, "default": DEFAULT_RECENT_DONE}),
    ]),
    ("digest", "Outcome-oriented user progress digest (hides internal lock/ADR plumbing)", [
        (("--hours",), "Lookback window in hours (default 24)", {"type": float, "default": DEFAULT_DIGEST_HOURS}),
        (("--limit",), "Max completed outcomes to show (default 10)", {"type": int, "default": DEFAULT_DIGEST_LIMIT}),
    ]),
    ("snapshot", "One-shot view of sandboxes, tabs, tasks, missions, patrol, dispatcher", [
        (("-a", "--account"), "Filter to a single account sandbox", _opt()),
        (("--refresh-usage",), "Refresh live Chrome /usage telemetry", _FLAG),
    ]),
    ("sync-skills", "Mirror, pack, and losslessly sync user skills across Account Sandboxes", [
        (("action",), "status | pack | push", _pos("status")),
        (("--mirror-dir",), "Override skills-mirror directory", _opt()),
        (("--sync-local",), "Refresh devctl/gswarm/gtask from local Git repo first", _FLAG),
        (("--repo-root",), "Override local Git repo root for --sync-local", _opt()),
        (("--skills",), "Comma-separated subset of skill names (default: all mirrored)", _opt()),
        (("--out",), "Output tarball path for pack/push", _opt()),
        (("--to",), "Comma-separated target account sandboxes for push", _opt()),
        (("--all-online",), "Push to all running auth=OK sandboxes", _FLAG),
        (("--exclude",), "Comma-separated accounts to skip with --all-online/--to", _opt()),
        (("-m", "--model"), "Model for sync sessions (default: helium)", _opt(DEFAULT_SYNC_MODEL)),
        (("--timeout",), "Wait timeout for synchronous push (default: 10m)", _opt(DEFAULT_SYNC_TIMEOUT)),
        (("--async",), "Return immediately after spawning push tasks", {"dest": "async_mode", "action": "store_true"}),
        (("--no-update",), "Skip already_exists skills instead of updating", _FLAG),
        (("--keep-lease",), "Keep sync task leases open after completion", _FLAG),
        (("--dry-run",), "Pack and preview push plan without spawning tasks", _FLAG),
    ]),
]


def register_parsers(sub) -> None:
    """Register all gtask subcommands on an argparse subparsers action."""
    for entry in _CMD_SPECS:
        name, help_text, args_spec = entry[0], entry[1], entry[2]
        json_help = entry[3] if len(entry) > 3 else _JSON_HELP
        parser = sub.add_parser(name, help=help_text)
        for arg in args_spec:
            kw = dict(arg[2]) if len(arg) > 2 else {}
            parser.add_argument(*arg[0], help=arg[1], **kw)
        parser.add_argument("--json", action="store_true", help=json_help)
    add_epic_parser(sub)
    add_repo_parser(sub)
    add_watch_parser(sub)
    p_caps = sub.add_parser("capabilities", help="Emit concise machine-readable CLI capabilities manifest")
    p_caps.add_argument("--json", action="store_true", help=_JSON_HELP)


def _format_chrome_usage(cu: object) -> str:
    if not isinstance(cu, dict) or cu.get("current_pct") is None:
        return ""
    rst = f" ({cu['current_reset']})" if cu.get("current_reset") else ""
    wk = f" weekly={cu['weekly_pct']}%" if cu.get("weekly_pct") is not None else ""
    return f" | chrome={cu['current_pct']}%{rst}{wk}"


def format_quota(res: dict) -> str:
    act = res.get("action")
    if act == "cooldown":
        cd = res["cooldown"]
        return f"[gtask] Cooldown set: {cd['key']} until {cd['until_iso']} ({cd['reason']})"
    if act == "clear":
        return f"[gtask] Cleared cooldown(s) for {res['account']}: {', '.join(res['removed']) or 'none'}"
    lines = ["[gtask] 5h quota & cooldown status:"]
    for name, info in (res.get("accounts") or {}).items():
        t = info.get("turns_5h") or {}
        cds = info.get("cooldowns") or []
        cd_str = ", ".join(f"{c['model']}({c['remaining_min']}m:{c['reason']})" for c in cds) or "none"
        lines.append(
            f"  - {name} | 5h: total={t.get('total', 0)} he={t.get('helium', 0)} "
            f"neon={t.get('neon', 0)}{_format_chrome_usage(info.get('chrome_usage'))} | cooldowns={cd_str}"
        )
    return "\n".join(lines)


def _fmt_mission_sched(m: dict, sep: str) -> str:
    parts = [f"{k}={m[k]}" for k in ("run_at", "recur") if m.get(k)]
    return (sep + sep.join(parts)) if parts else ""


def _format_mission_ls(res: dict) -> str:
    cfg = res.get("config") or {}
    done_n = int(res.get("done_ids_count") or len(res.get("done_ids") or []))
    lines = [f"[gtask] Missions (enabled={cfg.get('enabled')} ticks={cfg.get('ticks_completed', 0)}/{cfg.get('max_total_ticks', 48)} done_archived={done_n}):"]
    for m in res.get("missions") or []:
        lines.append(
            f"  - {m.get('id')} | P{m.get('priority', 50)} | {m.get('status')} | "
            f"{m.get('model', 'helium')} | att={m.get('attempts', 0)}{_fmt_mission_sched(m, ' | ')} | {m.get('repo', '')} | {m.get('title', '')}"
        )
    return "\n".join(lines)


def _format_mission_done(res: dict) -> str:
    st = res.get("status") or "DONE"
    if st == "NEEDS_MERGE":
        integ = res.get("integration") or {}
        return f"[gtask] Mission {res.get('id')} marked NEEDS_MERGE (branch={integ.get('branch', '')}, reason={integ.get('reason', '')})."
    suffix = " (already archived)" if res.get("already_done") else f" (archived={res.get('archived_count', 0)}, done_ids={res.get('done_ids_count', 0)})"
    rearm = f" -> re-armed run_at={res['next_run_at']}" if res.get("rearmed") else ""
    return f"[gtask] Mission {res.get('id')} marked {st}{suffix}{rearm}."


def format_mission(res: dict) -> str:
    if not res.get("configured", True):
        return "[gtask] No missions.json configured."
    act = res.get("action")
    if act in ("pause", "resume"):
        return f"[gtask] Mission loop {act}d (enabled={res.get('enabled')})."
    if act == "tick":
        return f"[gtask] Mission tick: {res.get('outcome')}"
    if act in ("done", "integrate"):
        return _format_mission_done(res)
    if act in ("reject", "park"):
        return f"[gtask] Mission {res.get('id')} marked {res.get('status')}."
    if act == "promote":
        msg = (
            f"parked in {res.get('status')} (clarifications={len(res.get('clarification_items') or [])})"
            if res.get("parked")
            else f"promoted to Epic {res.get('epic_id')} (escalated={bool(res.get('escalated'))})"
        )
        return f"[gtask] Mission {res.get('id')} {msg}."
    if act == "add":
        m = res.get("mission") or {}
        return f"[gtask] Mission {res.get('id')} added (P{m.get('priority', 50)}, {m.get('model', 'helium')}, {m.get('repo', '')}{_fmt_mission_sched(m, ', ')})."
    if act == "compact":
        return f"[gtask] Compacted missions.json (archived={res.get('archived_count', 0)}, active={res.get('active_count', 0)}, done_ids={res.get('done_ids_count', 0)})."
    return _format_mission_ls(res)
