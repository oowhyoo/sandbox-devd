import hashlib
import json
import pathlib
import re
import time
import uuid
from typing import Optional

from account_ctx import resolve_root
from task.prompt_health import (
    MAX_INJECTABLE_SUMMARY_CHARS,
    compact_playbook_summary,
    compact_playbooks_doc,
    filter_conflicting_playbooks,
    is_commit_deferred_playbook,
    pack_recall_segments,
)
from task.store import _FileLock, parse_iso_ts, utc_now_iso, write_json_atomic, write_text_atomic

MEMORY_DIR_NAME = "memory"
PLAYBOOKS_FILE = "playbooks.json"
EPISODES_FILE = "episodes.jsonl"
LOCK_FILE = ".memory.lock"
PLAYBOOK_SCHEMA_VERSION = 1

DEFAULT_TOP_K = 3
MAX_ACTIVE_PLAYBOOKS = 12
DEFAULT_MAX_INJECT_CHARS = 900
DEFAULT_MAX_EPISODES = 250
DEFAULT_PRUNE_MIN_HITS = 5
DEFAULT_PRUNE_MIN_HELP_RATE = 0.20
DEFAULT_PRUNE_STALE_DAYS = 30
DEFAULT_REHAB_MIN_HITS = 4
DEFAULT_REHAB_MIN_HELP_RATE = 0.50

_PROMOTABLE_KINDS = ("policy_deny", "task_failure", "reopened", "halt_anomaly", "quota_waste")
EXTERNAL_INFRA_HALT_REASONS = (
    "captcha_challenge",
    "auth_required",
    "bridge_ws_disconnected",
)


def is_external_infra_halt(reason: object = "", detail: object = "") -> bool:
    blob = f"{reason or ''} {detail or ''}".lower()
    return any(tok in blob for tok in EXTERNAL_INFRA_HALT_REASONS)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_./-]*", re.IGNORECASE)
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "that", "this", "only", "your",
    "use", "via", "not", "all", "are", "was", "were", "has", "have", "had", "can",
    "will", "should", "must", "when", "then", "also", "over", "under", "after",
    "before", "run", "add", "new", "fix", "check", "verify", "mission", "task",
})

_KNOWN_DISTILLERS = (
    (
        ("policy_decision_deny", "&&", "discover -p", "/tmp/"),
        "policy_deny",
        "Zero-Deny Atomic devctl Commands",
        "Avoid &&-chained devctl calls and /tmp/ script execution; use single atomic devctl commands, devctl edit_file/write_file, and explicit test entrypoints.",
        ("devctl", "policy", "atomic"),
    ),
    (
        ("gauto restart", "own container", "active_leases", "self-host"),
        "sandbox_safety",
        "Alternate-Sandbox-Only Container Reload",
        "Never restart the container hosting your active session or a sandbox with active_leases > 0; prefer gauto reload or restart only an idle alternate sandbox.",
        ("docker", "sandbox", "reload", "lease"),
    ),
    (
        ("quill", "multiline", "multi-line", "content_lease", "inserttext"),
        "composer_safety",
        "Quill Multi-Line Composer Safety",
        "Avoid raw execCommand('insertText') for multi-line prompts in Gemini Web Quill composer; use paragraph-node insertion with whitespace-stripped length verification.",
        ("extension", "prompt", "quill", "content_lease"),
    ),
    (
        ("auto-rename", "requested_title", "title-only", "duplicate commander", "duplicate observer"),
        "lease_identity",
        "Immutable Role & Tracked Task ID Reuse",
        "Never match active control-plane sessions by mutable chat title alone; persist requested_title/role and tracked task_id to prevent duplicate spawns and lease leaks.",
        ("lease", "reuse", "commander", "observer", "store"),
    ),
    (
        ("sidenav_expand_failed", "hub_heartbeat_refreshed", "reload_budget_exhausted"),
        "extension_stability",
        "Persistent SW Backoff & Hydration Grace Window",
        "Persist sidenav backoff in chrome.storage.session rather than content-script memory, wait for post-reload hydration grace, and avoid 180s reloads on healthy idle hubs.",
        ("extension", "sidenav", "hub", "backoff", "bg_pool"),
    ),
    (
        ("button_disabled", "card_skipped", "false halted"),
        "halt_detection",
        "Correlate Historical card_skipped Before Halting",
        "Do not mark a RUNNING task HALTED from stale button_disabled diagnostics; correlate card approval state and recency before halting.",
        ("service", "diagnostics", "halted", "reflex"),
    ),
)


def memory_dir_path(root: Optional[pathlib.Path] = None) -> pathlib.Path:
    return resolve_root(root) / MEMORY_DIR_NAME


def normalize_repo_path(repo: object) -> str:
    raw = str(repo or "").strip()
    if not raw or raw == "*":
        return raw
    home = str(pathlib.Path.home()).rstrip("/")
    cleaned = raw.rstrip("/")
    if home and (cleaned == home or cleaned.startswith(home + "/")):
        cleaned = "~" + cleaned[len(home):]
    return cleaned or "/"


def _tokenize_single(raw: str, out: set) -> None:
    for match in _TOKEN_RE.findall(raw.lower()):
        if len(match) >= 2 and match not in _STOPWORDS:
            out.add(match)
        for part in re.split(r"[_./-]+", match):
            if len(part) >= 2 and part not in _STOPWORDS:
                out.add(part)


def extract_tokens(text: object = "", tags: Optional[list] = None) -> set:
    tokens = set()
    if isinstance(tags, (list, tuple, set)):
        for tag in tags:
            _tokenize_single(str(tag or ""), tokens)
    _tokenize_single(str(text or ""), tokens)
    return tokens


def _repo_match_score(playbook_repos: list, target_repo: str) -> float:
    if not playbook_repos:
        return 0.5
    norm_target = normalize_repo_path(target_repo)
    best = -1.0
    for item in playbook_repos:
        norm_item = normalize_repo_path(item)
        if norm_item == "*" or not norm_target:
            best = max(best, 0.5)
        elif norm_item == norm_target:
            return 4.0
        elif norm_target.startswith(norm_item + "/") or norm_item.startswith(norm_target + "/"):
            best = max(best, 3.0)
    return best


def _playbook_utility(pb: dict) -> float:
    hits = max(0, int(pb.get("hits") or 0))
    helped = max(0, min(hits, int(pb.get("helped") or 0)))
    return (helped + 1.0) / (hits + 2.0)


def _score_playbook(pb: dict, target_repo: str, query_tokens: set) -> Optional[tuple]:
    if not pb.get("active", True):
        return None
    repo_score = _repo_match_score(pb.get("repos") or [], target_repo)
    if repo_score < 0:
        return None
    tag_tokens = extract_tokens("", pb.get("tags") or [])
    body_text = f"{pb.get('title') or ''} {pb.get('summary') or ''} {pb.get('rule') or ''} {pb.get('category') or ''}"
    body_tokens = extract_tokens(body_text) - tag_tokens
    tag_hits = len(query_tokens & tag_tokens)
    body_hits = len(query_tokens & body_tokens)
    if query_tokens and repo_score <= 0.5 and tag_hits == 0 and body_hits < 2:
        return None
    utility = _playbook_utility(pb)
    total = round(repo_score + (2.5 * tag_hits) + (0.6 * min(body_hits, 5)) + (1.5 * utility), 4)
    return (-total, -tag_hits, -repo_score, str(pb.get("id") or ""))


def _truncate_text(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[:limit]
    return clean[: limit - 3].rstrip(" ,;:") + "..."


def format_recall_block(playbooks: list, max_chars: int = DEFAULT_MAX_INJECT_CHARS) -> str:
    return pack_recall_segments(playbooks, max_chars=max_chars)["text"]


def _read_playbooks_doc(path: pathlib.Path) -> dict:
    empty = {"version": PLAYBOOK_SCHEMA_VERSION, "updated_at": "", "playbooks": []}
    if not path.is_file():
        return empty
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(doc, dict):
        return empty
    items = doc.get("playbooks")
    if not isinstance(items, list):
        items = []
    return {
        "version": int(doc.get("version") or PLAYBOOK_SCHEMA_VERSION),
        "updated_at": str(doc.get("updated_at") or ""),
        "playbooks": [p for p in items if isinstance(p, dict)],
    }


def _read_episodes_list(path: pathlib.Path, limit: int = DEFAULT_MAX_EPISODES) -> list:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines[-max(1, limit):]:
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _write_episodes_atomic(path: pathlib.Path, episodes: list, max_episodes: int = DEFAULT_MAX_EPISODES) -> None:
    trimmed = episodes[-max(1, max_episodes):]
    payload = "".join(json.dumps(ep, ensure_ascii=False) + "\n" for ep in trimmed)
    write_text_atomic(path, payload)


def _match_known_distiller(blob: str) -> Optional[tuple]:
    low = blob.lower()
    for needles, category, title, rule, tags in _KNOWN_DISTILLERS:
        if any(needle in low for needle in needles):
            return category, title, rule, list(tags)
    return None


def _compute_fingerprint(repo: str, category: str, tags: list, rule: str) -> str:
    key = "|".join([
        normalize_repo_path(repo) or "*",
        str(category or "general").strip().lower(),
        ",".join(sorted(set(str(t).lower() for t in tags[:6]))),
        " ".join(str(rule or "").lower().split())[:120],
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _build_fallback_distillation(event: dict, kind: str, summary: str, detail: str, raw_tags: list) -> tuple:
    explicit_rule = " ".join(str(event.get("avoidance_rule") or "").split())
    category = str(event.get("category") or kind)
    title = _truncate_text(str(event.get("title") or f"Avoid {kind}: {summary}"), 64)
    if explicit_rule:
        rule = explicit_rule
    else:
        cause = _truncate_text(summary or detail or kind, 140)
        rule = f"Avoid repeating {kind} ({cause}); verify root cause and preconditions before proceeding."
    base_tags = list(extract_tokens(f"{kind} {summary}", raw_tags))[:8]
    return category, title, rule, base_tags


def distill_avoidance_rule(event: dict) -> dict:
    kind = str(event.get("kind") or "task_failure").strip().lower()
    summary = " ".join(str(event.get("summary") or "").split())
    detail = " ".join(str(event.get("detail") or "").split())
    raw_tags = [str(t).strip().lower() for t in (event.get("tags") or []) if str(t).strip()]
    matched = None if str(event.get("avoidance_rule") or "").strip() else _match_known_distiller(
        f"{kind} {summary} {detail} {' '.join(raw_tags)}"
    )
    if matched:
        category, title, rule, base_tags = matched
    else:
        category, title, rule, base_tags = _build_fallback_distillation(event, kind, summary, detail, raw_tags)
    merged_tags = sorted(set(raw_tags + base_tags))[:10]
    repo = normalize_repo_path(event.get("repo") or "*") or "*"
    fp = _compute_fingerprint(repo, category, merged_tags, rule)
    return {
        "category": category,
        "title": title,
        "rule": _truncate_text(rule, 320),
        "tags": merged_tags,
        "repo": repo,
        "fingerprint": fp,
    }


def _next_reflexion_id(playbooks: list) -> str:
    used = {str(pb.get("id") or "") for pb in playbooks}
    for idx in range(1, 1000):
        cand = f"PB-R{idx:02d}"
        if cand not in used:
            return cand
    return f"PB-R{uuid.uuid4().hex[:6]}"


def _find_matching_playbook(playbooks: list, distilled: dict, target_id: str = "") -> Optional[dict]:
    for pb in playbooks:
        if target_id and pb.get("id") == target_id:
            return pb
        if distilled["fingerprint"] and pb.get("fingerprint") == distilled["fingerprint"]:
            return pb
        if pb.get("title") == distilled["title"] and pb.get("rule") == distilled["rule"]:
            return pb
    return None


def _upsert_distilled_playbook(doc: dict, distilled: dict, event: dict, now_iso: str) -> tuple:
    playbooks = doc["playbooks"]
    existing = _find_matching_playbook(playbooks, distilled, str(event.get("playbook_id") or ""))
    if existing is not None:
        repos = set(normalize_repo_path(r) for r in (existing.get("repos") or []) if r)
        if distilled["repo"]:
            repos.add(distilled["repo"])
        existing["repos"] = sorted(repos) if "*" not in repos else ["*"]
        existing["tags"] = sorted(set((existing.get("tags") or []) + distilled["tags"]))[:12]
        existing["recurrence"] = int(existing.get("recurrence") or 1) + 1
        existing["updated_at"] = now_iso
        return str(existing.get("id") or ""), False
    pb_id = _next_reflexion_id(playbooks)
    playbooks.append({
        "id": pb_id,
        "repos": [distilled["repo"]],
        "tags": distilled["tags"],
        "title": distilled["title"],
        "summary": compact_playbook_summary({"rule": distilled["rule"]}),
        "rule": distilled["rule"],
        "category": distilled["category"],
        "fingerprint": distilled["fingerprint"],
        "source": f"reflexion:{event.get('kind') or 'task_failure'}",
        "hits": 0,
        "helped": 0,
        "recurrence": 1,
        "active": True,
        "created_at": now_iso,
        "updated_at": now_iso,
    })
    return pb_id, True


def _prune_reason(pb: dict, now_ts: float, cfg: dict) -> str:
    if not pb.get("active", True) or pb.get("pinned"):
        return ""
    hits = max(0, int(pb.get("hits") or 0))
    helped = max(0, min(hits, int(pb.get("helped") or 0)))
    min_hits = max(1, int(cfg.get("min_hits", DEFAULT_PRUNE_MIN_HITS)))
    min_rate = float(cfg.get("min_help_rate", DEFAULT_PRUNE_MIN_HELP_RATE))
    if hits >= min_hits and (helped / hits) < min_rate:
        return f"low_help_rate ({helped}/{hits})"
    stale_days = max(1, int(cfg.get("stale_days", DEFAULT_PRUNE_STALE_DAYS)))
    ref_ts = parse_iso_ts(pb.get("last_hit_at")) or parse_iso_ts(pb.get("updated_at")) or parse_iso_ts(pb.get("created_at"))
    if ref_ts is not None and helped == 0 and (now_ts - ref_ts) >= (stale_days * 86400):
        return f"stale_unused (>{stale_days}d)"
    return ""


def _revert_hits_in_doc(doc: dict, wanted: set, now_iso: str) -> list:
    updated = []
    for pb in doc["playbooks"]:
        pid = str(pb.get("id") or "")
        if pid not in wanted:
            continue
        hits = max(0, int(pb.get("hits") or 0))
        helped = max(0, int(pb.get("helped") or 0))
        if hits > helped:
            pb["hits"] = hits - 1
            pb["updated_at"] = now_iso
            updated.append(pid)
    return updated


def _should_credit_helped(pb: dict, mission: Optional[dict]) -> bool:
    if not isinstance(mission, dict):
        return True
    repo_score = _repo_match_score(pb.get("repos") or [], str(mission.get("repo") or ""))
    if repo_score > 0.5:
        return True
    mission_text = " ".join([
        str(mission.get("title") or ""),
        str(mission.get("objective") or ""),
        str(mission.get("done_criteria") or ""),
    ])
    mission_tokens = extract_tokens(mission_text, mission.get("tags") or [])
    tag_tokens = extract_tokens("", pb.get("tags") or [])
    return bool(mission_tokens & tag_tokens)


def _apply_feedback_to_playbook(pb: dict, helped: bool, increment_hits: bool, now_iso: str) -> None:
    if increment_hits:
        pb["hits"] = int(pb.get("hits") or 0) + 1
        pb["last_hit_at"] = now_iso
    if helped:
        pb["helped"] = int(pb.get("helped") or 0) + 1
        pb["last_helped_at"] = now_iso
    pb["updated_at"] = now_iso


def _apply_prune_to_doc(doc: dict, now_ts: float, cfg: dict, now_iso: str) -> tuple:
    dry_run = bool(cfg.get("dry_run", False))
    pruned_ids = []
    reasons = {}
    for pb in doc["playbooks"]:
        reason = _prune_reason(pb, now_ts, cfg)
        if not reason:
            continue
        pid = str(pb.get("id") or "")
        pruned_ids.append(pid)
        reasons[pid] = reason
        if not dry_run:
            pb["active"] = False
            pb["pruned_reason"] = reason
            pb["pruned_at"] = now_iso
            pb["updated_at"] = now_iso
    return pruned_ids, reasons


def _rehab_reason(pb: dict, cfg: dict) -> str:
    if pb.get("active", True) or not str(pb.get("pruned_reason") or "").strip():
        return ""
    hits = max(0, int(pb.get("hits") or 0))
    helped = max(0, min(hits, int(pb.get("helped") or 0)))
    min_hits = max(1, int(cfg.get("rehab_min_hits", DEFAULT_REHAB_MIN_HITS)))
    min_rate = float(cfg.get("rehab_min_help_rate", DEFAULT_REHAB_MIN_HELP_RATE))
    if hits >= min_hits and (helped / hits) >= min_rate:
        return f"delayed_help_rate ({helped}/{hits})"
    return ""


def _cap_eviction_key(pb: dict) -> tuple:
    ts = parse_iso_ts(pb.get("last_helped_at"))
    if ts is None:
        ts = parse_iso_ts(pb.get("created_at"))
    return (_playbook_utility(pb), float(ts) if ts is not None else 0.0, str(pb.get("id") or ""))


def _select_cap_eviction_pool(active: list, overflow: int, protected: set) -> list:
    unpinned = [pb for pb in active if not pb.get("pinned") and str(pb.get("id") or "") not in protected]
    if len(unpinned) >= overflow:
        return unpinned
    fallback = [pb for pb in active if str(pb.get("id") or "") not in protected]
    return fallback if fallback else active


def _enforce_active_playbook_cap(
    doc: dict,
    now_iso: str,
    exclude_ids: Optional[set] = None,
    cap: int = MAX_ACTIVE_PLAYBOOKS,
    dry_run: bool = False,
) -> list:
    active = [pb for pb in doc["playbooks"] if pb.get("active", True)]
    overflow = len(active) - max(1, int(cap))
    if overflow <= 0:
        return []
    pool = sorted(_select_cap_eviction_pool(active, overflow, exclude_ids or set()), key=_cap_eviction_key)
    evicted_ids = []
    for victim in pool[:overflow]:
        evicted_ids.append(str(victim.get("id") or ""))
        if not dry_run:
            victim.update({"active": False, "pruned_reason": "cap_evicted", "pruned_at": now_iso, "updated_at": now_iso})
    return evicted_ids


def _apply_rehab_to_doc(doc: dict, cfg: dict, now_iso: str) -> tuple:
    dry_run = bool(cfg.get("dry_run", False))
    rehab_ids = []
    reasons = {}
    for pb in doc["playbooks"]:
        reason = _rehab_reason(pb, cfg)
        if not reason:
            continue
        pid = str(pb.get("id") or "")
        rehab_ids.append(pid)
        reasons[pid] = reason
        if not dry_run:
            pb["active"] = True
            pb["rehabilitated_reason"] = reason
            pb["rehabilitated_at"] = now_iso
            pb.pop("pruned_reason", None)
            pb.pop("pruned_at", None)
            pb["updated_at"] = now_iso
    return rehab_ids, reasons


class MemoryStore:
    def __init__(self, root: Optional[pathlib.Path] = None):
        self.dir = memory_dir_path(root)
        self.playbooks_path = self.dir / PLAYBOOKS_FILE
        self.episodes_path = self.dir / EPISODES_FILE
        self.lock_path = self.dir / LOCK_FILE

    def load_playbooks(self) -> dict:
        return _read_playbooks_doc(self.playbooks_path)

    def load_episodes(self, limit: int = DEFAULT_MAX_EPISODES) -> list:
        return _read_episodes_list(self.episodes_path, limit=limit)

    def recall(
        self,
        repo: str = "",
        tags: Optional[list] = None,
        query_text: str = "",
        top_k: int = DEFAULT_TOP_K,
        commit_contract_active: bool = False,
    ) -> list:
        doc = self.load_playbooks()
        query_tokens = extract_tokens(query_text, tags)
        scored = []
        for pb in doc["playbooks"]:
            if is_commit_deferred_playbook(pb):
                continue
            key = _score_playbook(pb, repo, query_tokens)
            if key is not None:
                scored.append((key, dict(pb)))
        scored.sort(key=lambda item: item[0])
        return [item[1] for item in scored[: max(0, int(top_k))]]

    def record_hits(self, playbook_ids: list) -> dict:
        wanted = {str(pid) for pid in (playbook_ids or []) if str(pid)}
        if not wanted:
            return {"updated": []}
        now_iso = utc_now_iso()
        updated = []
        with _FileLock(self.lock_path):
            doc = _read_playbooks_doc(self.playbooks_path)
            for pb in doc["playbooks"]:
                if str(pb.get("id") or "") in wanted:
                    pb["hits"] = int(pb.get("hits") or 0) + 1
                    pb["last_hit_at"] = now_iso
                    updated.append(str(pb["id"]))
            if updated:
                doc["updated_at"] = now_iso
                write_json_atomic(self.playbooks_path, doc)
        return {"updated": updated}

    def revert_hits(self, playbook_ids: list) -> dict:
        wanted = {str(pid) for pid in (playbook_ids or []) if str(pid)}
        if not wanted:
            return {"updated": []}
        now_iso = utc_now_iso()
        with _FileLock(self.lock_path):
            doc = _read_playbooks_doc(self.playbooks_path)
            updated = _revert_hits_in_doc(doc, wanted, now_iso)
            if updated:
                doc["updated_at"] = now_iso
                write_json_atomic(self.playbooks_path, doc)
        return {"updated": updated}

    def _apply_feedback_batch(self, doc: dict, wanted: set, opts: dict) -> tuple:
        updated, skipped = [], []
        helped, inc, mission, now_iso = opts["helped"], opts["inc"], opts["mission"], opts["now_iso"]
        for pb in doc["playbooks"]:
            pid = str(pb.get("id") or "")
            if pid not in wanted:
                continue
            if helped and not _should_credit_helped(pb, mission):
                skipped.append(pid)
                if inc:
                    _apply_feedback_to_playbook(pb, False, True, now_iso)
                continue
            _apply_feedback_to_playbook(pb, helped, inc, now_iso)
            updated.append(pid)
        return updated, skipped

    def record_feedback(
        self,
        playbook_ids: list,
        helped: bool,
        increment_hits: bool = False,
        mission: Optional[dict] = None,
    ) -> dict:
        wanted = {str(pid) for pid in (playbook_ids or []) if str(pid)}
        if not wanted:
            return {"updated": [], "helped": bool(helped), "skipped_wildcard_ids": []}
        now_iso = utc_now_iso()
        opts = {"helped": helped, "inc": increment_hits, "mission": mission, "now_iso": now_iso}
        with _FileLock(self.lock_path):
            doc = _read_playbooks_doc(self.playbooks_path)
            updated, skipped = self._apply_feedback_batch(doc, wanted, opts)
            if updated or (increment_hits and skipped):
                doc["updated_at"] = now_iso
                write_json_atomic(self.playbooks_path, doc)
        return {"updated": updated, "helped": bool(helped), "skipped_wildcard_ids": skipped}

    def record_episode(self, event: dict, promote: bool = True, max_episodes: int = DEFAULT_MAX_EPISODES) -> dict:
        now_iso = utc_now_iso()
        kind = str(event.get("kind") or "task_failure").strip().lower()
        distilled = distill_avoidance_rule(event)
        episode = {
            "id": f"ep_{uuid.uuid4().hex[:8]}",
            "ts": str(event.get("ts") or now_iso),
            "kind": kind,
            "mission_id": str(event.get("mission_id") or ""),
            "task_id": str(event.get("task_id") or ""),
            "repo": distilled["repo"],
            "tags": distilled["tags"],
            "summary": _truncate_text(str(event.get("summary") or ""), 240),
            "avoidance_rule": distilled["rule"],
            "fingerprint": distilled["fingerprint"],
        }
        external_halt = is_external_infra_halt(
            event.get("halt_reason") or event.get("summary"),
            event.get("detail"),
        )
        if external_halt:
            episode["external_infra_halt"] = True
        promoted_id, created, cap_evicted = "", False, []
        should_promote = (
            bool(promote)
            and not external_halt
            and (kind in _PROMOTABLE_KINDS or bool(event.get("avoidance_rule")))
        )
        with _FileLock(self.lock_path):
            episodes = _read_episodes_list(self.episodes_path, limit=max_episodes)
            episodes.append(episode)
            _write_episodes_atomic(self.episodes_path, episodes, max_episodes=max_episodes)
            if should_promote:
                doc = _read_playbooks_doc(self.playbooks_path)
                promoted_id, created = _upsert_distilled_playbook(doc, distilled, event, now_iso)
                cap_evicted = _enforce_active_playbook_cap(doc, now_iso, exclude_ids={promoted_id} if created else None)
                doc["updated_at"] = now_iso
                write_json_atomic(self.playbooks_path, doc)
        return {"episode": episode, "promoted_playbook_id": promoted_id, "created": created, "cap_evicted_ids": cap_evicted}

    def compact_summaries(self, dry_run: bool = False) -> dict:
        with _FileLock(self.lock_path):
            doc = _read_playbooks_doc(self.playbooks_path)
            updated_ids = compact_playbooks_doc(doc)
            if updated_ids and not dry_run:
                doc["updated_at"] = utc_now_iso()
                write_json_atomic(self.playbooks_path, doc)
        return {"updated_ids": updated_ids, "dry_run": bool(dry_run)}

    def prune(self, config: Optional[dict] = None) -> dict:
        cfg = dict(config) if isinstance(config, dict) else {}
        now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
        dry_run = bool(cfg.get("dry_run", False))
        now_iso = utc_now_iso()
        with _FileLock(self.lock_path):
            doc = _read_playbooks_doc(self.playbooks_path)
            checked = len(doc["playbooks"])
            rehab_ids, rehab_reasons = _apply_rehab_to_doc(doc, cfg, now_iso)
            pruned_ids, reasons = _apply_prune_to_doc(doc, now_ts, cfg, now_iso)
            cap_evicted = _enforce_active_playbook_cap(doc, now_iso, exclude_ids=set(rehab_ids), dry_run=dry_run)
            if (pruned_ids or rehab_ids or cap_evicted) and not dry_run:
                doc["updated_at"] = now_iso
                write_json_atomic(self.playbooks_path, doc)
            active_remaining = sum(1 for pb in doc["playbooks"] if pb.get("active", True))
        return {
            "checked": checked,
            "pruned_ids": pruned_ids,
            "reasons": reasons,
            "rehabilitated_ids": rehab_ids,
            "rehabilitated_reasons": rehab_reasons,
            "cap_evicted_ids": cap_evicted,
            "active_remaining": active_remaining,
            "dry_run": dry_run,
        }


def recall_playbooks(
    repo: str = "",
    tags: Optional[list] = None,
    query_text: str = "",
    top_k: int = DEFAULT_TOP_K,
    root: Optional[pathlib.Path] = None,
) -> list:
    return MemoryStore(root=root).recall(repo=repo, tags=tags, query_text=query_text, top_k=top_k)


def build_prompt_memory_block(
    mission: dict,
    root: Optional[pathlib.Path] = None,
    top_k: int = DEFAULT_TOP_K,
    max_chars: int = DEFAULT_MAX_INJECT_CHARS,
    mark_hits: bool = True,
) -> dict:
    store = MemoryStore(root=root)
    repo = str(mission.get("repo") or "")
    tags = mission.get("tags") if isinstance(mission.get("tags"), list) else []
    objective_text = f"{mission.get('objective') or ''}\n{mission.get('done_criteria') or ''}"
    query_text = f"{mission.get('title') or ''} {objective_text}"
    commit_contract_active = bool(mission.get("commit_contract_active") or mission.get("commit_contract"))
    candidates = store.recall(
        repo=repo,
        tags=tags,
        query_text=query_text,
        top_k=max(top_k * 2, top_k + 3),
        commit_contract_active=commit_contract_active,
    )
    filtered, conflicts = filter_conflicting_playbooks(
        candidates,
        objective_text=objective_text,
        commit_contract_active=commit_contract_active,
    )
    packed = pack_recall_segments(filtered[: max(0, int(top_k))], max_chars=max_chars)
    pb_ids = [str(pb.get("id") or "") for pb in packed["packed"] if pb.get("id")]
    if mark_hits and pb_ids:
        store.record_hits(pb_ids)
    text = packed["text"]
    return {
        "text": text,
        "playbook_ids": pb_ids,
        "count": len(packed["packed"]),
        "chars": len(text),
        "dropped_count": packed["dropped_count"],
        "truncated_count": packed["truncated_count"],
        "conflicts": conflicts,
    }


def record_episode(event: dict, root: Optional[pathlib.Path] = None, promote: bool = True) -> dict:
    return MemoryStore(root=root).record_episode(event=event, promote=promote)


def record_mission_outcome(
    playbook_ids: list, helped: bool, root: Optional[pathlib.Path] = None,
    failure_event: Optional[dict] = None, mission: Optional[dict] = None,
) -> dict:
    store = MemoryStore(root=root)
    is_ext_halt = (
        not helped and isinstance(failure_event, dict)
        and is_external_infra_halt(failure_event.get("halt_reason") or failure_event.get("summary"), failure_event.get("detail"))
    )
    if is_ext_halt:
        reverted = store.revert_hits(playbook_ids)
        return {
            "feedback": {"updated": [], "helped": False, "exempt_external_halt": True, "reverted_hits": reverted["updated"]},
            "episode": store.record_episode(failure_event, promote=False), "exempt_external_halt": True,
        }
    feedback = store.record_feedback(playbook_ids=playbook_ids, helped=helped, mission=mission)
    episode_res = store.record_episode(failure_event, promote=True) if (not helped and isinstance(failure_event, dict)) else None
    return {"feedback": feedback, "episode": episode_res, "skipped_wildcard_ids": feedback.get("skipped_wildcard_ids", [])}


def _is_regressive_playbook_candidate(pb: dict, since_ts: Optional[float]) -> bool:
    if not pb.get("active", True) or pb.get("pinned"):
        return False
    if since_ts is None:
        return str(pb.get("source") or "").startswith("reflexion:")
    ts = parse_iso_ts(pb.get("created_at")) or parse_iso_ts(pb.get("updated_at"))
    return ts is not None and ts >= float(since_ts)


def retire_regressive_playbooks(
    root: Optional[pathlib.Path] = None, pre_first_pass_rate: float = 1.0,
    post_first_pass_rate: float = 1.0, since_ts: Optional[float] = None, drop_threshold: float = 0.10,
) -> dict:
    """Auto-retire newly promoted unpinned playbooks when first_pass_rate drops >= drop_threshold."""
    drop = round(float(pre_first_pass_rate) - float(post_first_pass_rate), 4)
    if drop < float(drop_threshold):
        return {"regression_suspected": False, "first_pass_rate_drop": drop, "retired_ids": []}
    store, now_iso, retired = MemoryStore(root=root), utc_now_iso(), []
    reason = f"regression_suspected (first_pass_rate_drop={drop:.2f})"
    with _FileLock(store.lock_path):
        doc = _read_playbooks_doc(store.playbooks_path)
        for pb in doc["playbooks"]:
            if _is_regressive_playbook_candidate(pb, since_ts):
                pb.update({"active": False, "regression_suspected": True, "pruned_reason": reason, "pruned_at": now_iso, "updated_at": now_iso})
                retired.append(str(pb.get("id") or ""))
        if retired:
            doc["updated_at"] = now_iso
            write_json_atomic(store.playbooks_path, doc)
    return {"regression_suspected": True, "first_pass_rate_drop": drop, "retired_ids": retired}


def run_memory_maintenance(root: Optional[pathlib.Path] = None, now_ts: Optional[float] = None, dry_run: bool = False) -> dict:
    store = MemoryStore(root=root)
    return {
        "prune": store.prune({"now_ts": now_ts, "dry_run": dry_run}),
        "compact": store.compact_summaries(dry_run=dry_run),
        "episode_count": len(store.load_episodes()),
        "memory_dir": str(store.dir),
    }


def get_memory_summary(root: Optional[pathlib.Path] = None) -> dict:
    store = MemoryStore(root=root)
    doc, episodes = store.load_playbooks(), store.load_episodes()
    active = [pb for pb in doc["playbooks"] if pb.get("active", True)]
    inactive = [pb for pb in doc["playbooks"] if not pb.get("active", True)]
    return {
        "playbooks_total": len(doc["playbooks"]), "playbooks_active": len(active), "playbooks_inactive": len(inactive),
        "playbooks_cap": MAX_ACTIVE_PLAYBOOKS,
        "cap_evictions": sum(1 for pb in inactive if str(pb.get("pruned_reason") or "") == "cap_evicted"),
        "episodes_total": len(episodes), "updated_at": doc.get("updated_at") or "",
    }
