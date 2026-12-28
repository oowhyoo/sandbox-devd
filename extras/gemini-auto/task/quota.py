import datetime
import json
import pathlib
import re
import time
from typing import Optional

from account_ctx import resolve_root
from task.dag_kernel import is_burning_lease
from task.store import TaskStore, _FileLock, write_json_atomic
from task.tier_quota import (
    DEFAULT_TIER_WEIGHT,
    DEFAULT_TIER_WEIGHTS,
    positive_tier_weight as _positive_weight,
    resolve_tier_weight,
)

QUOTA_VERSION = 1
CONTROL_PLANE_ROLES = frozenset({"meta_audit", "mini_observer", "observer", "brain", "critic", "exception_wake", "commander", "quota_harvester", "commit_worker"})

def is_captcha_cooldown_reason(reason: object) -> bool:
    return "captcha" in str(reason or "").strip().lower()

def _read_json_optional(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}

def _account_meta_weight(meta: dict) -> Optional[float]:
    w = _positive_weight(meta.get("tier_weight"))
    return w if w is not None else DEFAULT_TIER_WEIGHTS.get(str(meta.get("tier") or "").strip().lower())

def load_account_tier_weights(root: Optional[pathlib.Path] = None) -> dict:
    """Load configurable per-account tier_weight from config.json and account.json."""
    root_path, weights = resolve_root(root), dict(DEFAULT_TIER_WEIGHTS)
    raw_map = _read_json_optional(root_path / "config.json").get("tier_weights")
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if (w := _positive_weight(v)) is not None:
                weights[str(k).strip().lower()] = w
    accts_dir = root_path / "accounts"
    if not accts_dir.is_dir():
        return weights
    for entry in sorted(accts_dir.iterdir()):
        meta = _read_json_optional(entry / "account.json")
        name, w = str(meta.get("name") or entry.name).strip().lower(), _account_meta_weight(meta)
        if name and w is not None:
            weights[name] = w
    return weights

def resolve_account_tier_weight(root: Optional[pathlib.Path], account: str, snap: Optional[dict] = None) -> float:
    configured = snap.get("tier_weight") if isinstance(snap, dict) else None
    return resolve_tier_weight(account, configured=configured, tier_weights=load_account_tier_weights(root))


def is_control_plane_role(role: object) -> bool:
    norm = str(role or "").strip().lower()
    return norm in CONTROL_PLANE_ROLES or norm.startswith("brain:")


def _is_active_burning_record(rec: object, live_map: dict) -> bool:
    if not isinstance(rec, dict):
        return False
    live_st = live_map.get(str(rec.get("task_id") or "")) or live_map.get(str(rec.get("lease_id") or ""))
    return is_burning_lease({**rec, "lease_status": live_st} if live_st else rec)


_NON_BURNING_CONTROL_LEASE_STATUSES = frozenset({"TURN_COMPLETED", "POLICY_TAINTED"})


def _is_non_burning_control_record(rec: object, live_map: dict) -> bool:
    if not isinstance(rec, dict) or not is_control_plane_role(rec.get("role")):
        return False
    if str(rec.get("status") or "").strip().upper() != "ACTIVE":
        return False
    live_st = live_map.get(str(rec.get("task_id") or "")) or live_map.get(str(rec.get("lease_id") or "")) or rec.get("lease_status")
    return str(live_st or "").strip().upper() in _NON_BURNING_CONTROL_LEASE_STATUSES


def _record_lease_classification(grouped: dict, rec: dict, live_map: dict) -> None:
    acct = str(rec.get("account") or "").strip()
    if not acct:
        return
    if _is_active_burning_record(rec, live_map):
        bucket = grouped.setdefault(acct, {"worker": [], "control": [], "nb_control": 0})
        key = "control" if is_control_plane_role(rec.get("role")) else "worker"
        bucket[key].append(str(rec.get("model") or "neon").strip().lower())
    elif _is_non_burning_control_record(rec, live_map):
        bucket = grouped.setdefault(acct, {"worker": [], "control": [], "nb_control": 0})
        bucket["nb_control"] += 1


def classify_account_leases(tasks: list, account: str = "", live_statuses: Optional[dict] = None) -> dict:
    want = str(account or "").strip()
    live_map = live_statuses if isinstance(live_statuses, dict) else {}
    grouped: dict = {}
    for rec in tasks or []:
        if isinstance(rec, dict) and (not want or str(rec.get("account") or "").strip() == want):
            _record_lease_classification(grouped, rec, live_map)
    out = {}
    for acct, b in grouped.items():
        w, c = tuple(b["worker"]), tuple(b["control"])
        out[acct] = {
            "active_worker_leases": len(w),
            "active_control_leases": len(c),
            "non_burning_control_leases": b["nb_control"],
            "worker_models": w,
            "control_models": c,
            "all_models": w + c,
        }
    return out
WINDOW_5H_SEC = 5 * 3600
DEFAULT_COOLDOWN_MINUTES = 30
ROI_DOWNSHIFT_5H_PCT = 60.0
ROI_DOWNSHIFT_WEEKLY_PCT = 75.0
WEEKLY_RESET_IMMINENT_HOURS = 24.0
RESET_5H_IMMINENT_MINUTES = 90.0
MAX_MISSION_ROI_RECORDS = 100
DEFAULT_MODEL_5H_COST = {"neon": 12.0, "helium": 6.0, "carbon": 18.0}
MIN_MODEL_5H_COST = 3.0
MAX_MODEL_5H_COST = 35.0

_QUOTA_SIGNAL_RE = re.compile(
    r"(?:reached your (?:usage |)limit|usage limit|rate limit|quota exceeded|"
    r"too many requests|try again (?:later|in \d+)|limit resets|"
    r"达到.*上限|已达限额|配额已满|超出限制)",
    re.IGNORECASE,
)
_EN_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_EN_MD_TIME_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})"
    r"(?:\s*(?:at|,)\s*|\s+)(\d{1,2}):(\d{2})(?:\s*(AM|PM))?",
    re.IGNORECASE,
)
_ZH_MD_TIME_RE = re.compile(
    r"(\d{1,2})月(\d{1,2})日\s*(上午|下午|晚上)?\s*(\d{1,2}):(\d{2})"
)
_REL_HOURS_RE = re.compile(
    r"(?:in\s+)?(\d+)\s*(?:h|hr|hrs|hour|hours|小时)"
    r"(?:\s*(\d+)\s*(?:m|min|mins|minute|minutes|分钟))?",
    re.IGNORECASE,
)
_REL_MINS_RE = re.compile(
    r"(?:in\s+)?(\d+)\s*(?:mins?|minutes?|m\b|分钟)",
    re.IGNORECASE,
)
_TIME_ONLY_RE = re.compile(
    r"(上午|下午|晚上)?\s*(\d{1,2}):(\d{2})(?:\s*(AM|PM))?",
    re.IGNORECASE,
)


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def detect_quota_signal(text: str) -> str:
    raw = str(text or "")
    sample = raw if len(raw) <= 2400 else f"{raw[:1200]}\n{raw[-1200:]}"
    match = _QUOTA_SIGNAL_RE.search(sample)
    return match.group(0) if match else ""

def extract_usage_pct(usage: Optional[dict], key: str) -> Optional[float]:
    raw = usage.get(key) if isinstance(usage, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return max(0.0, min(100.0, float(raw)))

def _parse_clock_hm(hour_s: str, min_s: str, meridiem: str = "") -> Optional[tuple]:
    hour, minute, mer = int(hour_s), int(min_s), str(meridiem or "").strip().lower()
    if mer in ("pm", "下午", "晚上") and 1 <= hour <= 11:
        hour += 12
    elif mer in ("am", "上午") and hour == 12:
        hour = 0
    return (hour, minute) if (0 <= hour <= 23 and 0 <= minute <= 59) else None

def _resolve_month_day_dt(now_dt: datetime.datetime, month: int, day: int, hm: tuple) -> Optional[datetime.datetime]:
    hour, minute = hm
    best, best_abs = None, None
    for year in (now_dt.year - 1, now_dt.year, now_dt.year + 1):
        try:
            cand = datetime.datetime(year, month, day, hour, minute)
        except ValueError:
            continue
        diff = abs((cand - now_dt).total_seconds())
        if best_abs is None or diff < best_abs:
            best, best_abs = cand, diff
    return best


def _parse_md_reset(raw: str, now_dt: datetime.datetime) -> Optional[datetime.datetime]:
    m_en = _EN_MD_TIME_RE.search(raw)
    if m_en:
        hm = _parse_clock_hm(m_en.group(3), m_en.group(4), m_en.group(5) or "")
        return _resolve_month_day_dt(now_dt, _EN_MONTHS[m_en.group(1).lower()[:3]], int(m_en.group(2)), hm) if hm else None
    m_zh = _ZH_MD_TIME_RE.search(raw)
    if m_zh:
        hm = _parse_clock_hm(m_zh.group(4), m_zh.group(5), m_zh.group(3) or "")
        return _resolve_month_day_dt(now_dt, int(m_zh.group(1)), int(m_zh.group(2)), hm) if hm else None
    return None


def _parse_time_only_reset(
    raw: str, anchor_dt: datetime.datetime, max_forward_sec: Optional[float] = None
) -> Optional[datetime.datetime]:
    m_tm = _TIME_ONLY_RE.search(raw)
    if not m_tm:
        return None
    hm = _parse_clock_hm(m_tm.group(2), m_tm.group(3), m_tm.group(4) or m_tm.group(1) or "")
    if not hm:
        return None
    cand = anchor_dt.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    if (cand - anchor_dt).total_seconds() < -900:
        nxt = cand + datetime.timedelta(days=1)
        if max_forward_sec is None or (nxt - anchor_dt).total_seconds() <= max_forward_sec:
            cand = nxt
    return cand

def _parse_reset_datetime(
    text: str, anchor_dt: datetime.datetime, max_forward_sec: Optional[float] = None
) -> Optional[datetime.datetime]:
    raw = str(text or "").strip()
    if not raw:
        return None
    md_dt = _parse_md_reset(raw, anchor_dt)
    if md_dt is not None:
        return md_dt
    m_rel = _REL_HOURS_RE.search(raw)
    if m_rel:
        return anchor_dt + datetime.timedelta(hours=int(m_rel.group(1)), minutes=int(m_rel.group(2) or 0))
    m_min = _REL_MINS_RE.search(raw)
    if m_min:
        return anchor_dt + datetime.timedelta(minutes=int(m_min.group(1)))
    return _parse_time_only_reset(raw, anchor_dt, max_forward_sec=max_forward_sec)

def _usage_anchor_dt(usage: dict, ts_now: float) -> datetime.datetime:
    fetched = usage.get("fetched_at")
    if isinstance(fetched, (int, float)) and not isinstance(fetched, bool) and fetched > 0:
        return datetime.datetime.fromtimestamp(float(fetched))
    return datetime.datetime.fromtimestamp(ts_now)

def iso_from_ts(ts: float) -> str:
    return _iso_from_ts(ts)

def minutes_until_5h_reset(usage: Optional[dict], now_ts: Optional[float] = None) -> Optional[float]:
    if not isinstance(usage, dict):
        return None
    ts_now = time.time() if now_ts is None else float(now_ts)
    raw_ts = usage.get("current_reset_ts")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return round((float(raw_ts) - ts_now) / 60.0, 1)
    now_dt = datetime.datetime.fromtimestamp(ts_now)
    anchor_dt = _usage_anchor_dt(usage, ts_now)
    target = _parse_reset_datetime(str(usage.get("current_reset") or ""), anchor_dt, max_forward_sec=WINDOW_5H_SEC + 1800)
    return None if target is None else round((target - now_dt).total_seconds() / 60.0, 1)

def is_5h_usage_reset(usage: Optional[dict], now_ts: Optional[float] = None) -> bool:
    mins = minutes_until_5h_reset(usage, now_ts=now_ts)
    return mins is not None and mins <= 0.0


def next_5h_reset_ts(usage: Optional[dict], now_ts: Optional[float] = None) -> Optional[float]:
    ts_now = time.time() if now_ts is None else float(now_ts)
    mins = minutes_until_5h_reset(usage, now_ts=ts_now)
    if mins is None or mins <= 0:
        return None
    return round(ts_now + mins * 60.0, 1)


def is_5h_reset_imminent(usage: Optional[dict], now_ts: Optional[float] = None, window_minutes: float = RESET_5H_IMMINENT_MINUTES) -> bool:
    mins = minutes_until_5h_reset(usage, now_ts=now_ts)
    return mins is not None and -5.0 <= mins <= float(window_minutes)

def hours_until_weekly_reset(usage: Optional[dict], now_ts: Optional[float] = None) -> Optional[float]:
    if not isinstance(usage, dict):
        return None
    ts_now = time.time() if now_ts is None else float(now_ts)
    raw_ts = usage.get("weekly_reset_ts")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return round((float(raw_ts) - ts_now) / 3600.0, 2)
    now_dt = datetime.datetime.fromtimestamp(ts_now)
    target = _parse_reset_datetime(str(usage.get("weekly_reset") or ""), now_dt)
    return None if target is None else round((target - now_dt).total_seconds() / 3600.0, 2)

def is_weekly_reset_imminent(usage: Optional[dict], now_ts: Optional[float] = None, window_hours: float = WEEKLY_RESET_IMMINENT_HOURS) -> bool:
    hrs = hours_until_weekly_reset(usage, now_ts=now_ts)
    return hrs is not None and -0.25 <= hrs <= float(window_hours)


def should_downshift_model(
    usage: Optional[dict],
    model: str,
    now_ts: Optional[float] = None,
) -> tuple:
    """ADR-010: quota-driven silent model downshifting is disabled."""
    _ = usage, now_ts
    return str(model or "").strip().lower(), ""


def _extract_cost_delta(row: object, tier_weights: Optional[dict] = None) -> Optional[tuple]:
    if not isinstance(row, dict) or row.get("reset_crossed_5h"):
        return None
    if row.get("saturated_100pct") or row.get("cache_stale"):
        return None
    raw = row.get("attributed_delta_5h_pct")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raw = row.get("delta_5h_pct")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return None
    model = str(row.get("model") or "").strip().lower()
    if not model:
        return None
    weight = resolve_tier_weight(
        str(row.get("account") or ""),
        configured=row.get("tier_weight"),
        tier_weights=tier_weights,
    )
    return (model, float(raw) * weight)


def estimate_model_5h_costs(mission_roi_rows: list, tier_weights: Optional[dict] = None) -> dict:
    """Estimate per-model 5h burn in pro-equivalent % units across heterogeneous account tiers."""
    costs = dict(DEFAULT_MODEL_5H_COST)
    buckets: dict = {}
    for row in mission_roi_rows or []:
        item = _extract_cost_delta(row, tier_weights=tier_weights)
        if item is not None:
            buckets.setdefault(item[0], []).append(item[1])
    for model, vals in buckets.items():
        avg = sum(vals) / len(vals)
        costs[model] = round(max(MIN_MODEL_5H_COST, min(MAX_MODEL_5H_COST, avg)), 2)
    return costs


def _calc_pct_delta(start_pct: Optional[float], end_pct: Optional[float]) -> tuple:
    if start_pct is None or end_pct is None:
        return None, False
    if end_pct < start_pct:
        return None, True
    return round(end_pct - start_pct, 2), False


def _empty_quota_doc() -> dict:
    return {"version": QUOTA_VERSION, "dispatches": [], "cooldowns": {}, "mission_starts": {}, "mission_roi": [], "last_usage": {}}


def _read_quota_doc(path: pathlib.Path) -> dict:
    if not path.exists():
        return _empty_quota_doc()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_quota_doc()
    if not isinstance(data, dict):
        return _empty_quota_doc()
    return {
        "version": QUOTA_VERSION,
        "dispatches": data.get("dispatches") if isinstance(data.get("dispatches"), list) else [],
        "cooldowns": data.get("cooldowns") if isinstance(data.get("cooldowns"), dict) else {},
        "mission_starts": data.get("mission_starts") if isinstance(data.get("mission_starts"), dict) else {},
        "mission_roi": data.get("mission_roi") if isinstance(data.get("mission_roi"), list) else [],
        "last_usage": data.get("last_usage") if isinstance(data.get("last_usage"), dict) else {},
    }


def _prune_doc(doc: dict, now_ts: float) -> None:
    cutoff = now_ts - WINDOW_5H_SEC
    doc["dispatches"] = [d for d in doc["dispatches"] if isinstance(d, dict) and float(d.get("ts") or 0) >= cutoff]
    doc["cooldowns"] = {k: v for k, v in doc["cooldowns"].items() if isinstance(v, dict) and float(v.get("until_ts") or 0) > now_ts}
    doc["mission_starts"] = {k: v for k, v in doc["mission_starts"].items() if isinstance(v, dict) and float(v.get("start_ts") or 0) >= cutoff}
    doc["mission_roi"] = [r for r in doc["mission_roi"] if isinstance(r, dict)][-MAX_MISSION_ROI_RECORDS:]


def _active_cooldown(cooldowns: dict, account: str, model: str, now_ts: float) -> Optional[dict]:
    for key in (f"{account}:*", f"{account}:{model}"):
        entry = cooldowns.get(key)
        if isinstance(entry, dict) and float(entry.get("until_ts") or 0) > now_ts:
            return dict(entry, key=key, remaining_min=max(1, int((float(entry["until_ts"]) - now_ts) / 60) + 1))
    return None


def _avg_or_none(vals: list) -> Optional[float]:
    return round(sum(vals) / len(vals), 2) if vals else None


def _has_roi_record(rows: list, mission_id: str, attempt: int) -> bool:
    return any(r.get("mission_id") == mission_id and int(r.get("attempt") or 1) == attempt for r in rows)


def _extract_start_pct(started: dict, primary_key: str, fallback_key: str) -> Optional[float]:
    val = extract_usage_pct(started, primary_key)
    return val if val is not None else extract_usage_pct(started, fallback_key)


def _classify_roi_flags(
    start_5h: Optional[float],
    end_5h: Optional[float],
    d5: Optional[float],
    r5: bool,
    end_usage: Optional[dict],
) -> tuple:
    sat = (start_5h is not None and start_5h >= 100.0) or (end_5h is not None and end_5h >= 100.0)
    stale_hint = isinstance(end_usage, dict) and end_usage.get("stale") is True
    missing = start_5h is None or end_5h is None
    zero_unsat = d5 == 0.0 and not sat and not r5
    cache_stale = bool(missing or stale_hint or zero_unsat)
    return bool(sat), cache_stale


def _build_mission_roi_record(
    mission_id: str,
    account: str,
    started: dict,
    end_usage: Optional[dict],
    meta: dict,
) -> dict:
    start_5h = _extract_start_pct(started, "start_5h_pct", "current_pct")
    start_wk = _extract_start_pct(started, "start_weekly_pct", "weekly_pct")
    end_5h = extract_usage_pct(end_usage, "current_pct")
    end_wk = extract_usage_pct(end_usage, "weekly_pct")
    d5, r5 = _calc_pct_delta(start_5h, end_5h)
    dwk, rwk = _calc_pct_delta(start_wk, end_wk)
    ts = float(meta["ts"])
    sat, cache_stale = _classify_roi_flags(start_5h, end_5h, d5, r5, end_usage)
    eff_acct = str(account or started.get("account") or "")
    return {
        "mission_id": mission_id,
        "attempt": int(meta["attempt"]),
        "account": eff_acct,
        "tier_weight": resolve_tier_weight(eff_acct, configured=meta.get("tier_weight")),
        "model": str(meta.get("model") or started.get("model") or ""),
        "start_ts": int(started.get("start_ts") or ts),
        "completed_at": _iso_from_ts(ts),
        "completed_ts": int(ts),
        "start_5h_pct": start_5h,
        "end_5h_pct": end_5h,
        "delta_5h_pct": d5,
        "attributed_delta_5h_pct": None if (d5 is None or cache_stale) else d5,
        "saturated_100pct": sat,
        "cache_stale": cache_stale,
        "overlap_ids": list(meta.get("overlap_ids") or []),
        "reset_crossed_5h": r5,
        "start_weekly_pct": start_wk,
        "end_weekly_pct": end_wk,
        "delta_weekly_pct": dwk,
        "reset_crossed_weekly": rwk,
    }


def _is_normalizable_roi_row(row: dict, account: str) -> bool:
    if not isinstance(row, dict) or str(row.get("account") or "") != account:
        return False
    if row.get("reset_crossed_5h") or row.get("cache_stale"):
        return False
    s5, e5 = row.get("start_5h_pct"), row.get("end_5h_pct")
    return isinstance(s5, (int, float)) and isinstance(e5, (int, float))


def _row_time_bounds(rec: dict) -> tuple:
    end_ts = float(rec.get("completed_ts") or 0)
    start_ts = float(rec.get("start_ts") or end_ts)
    return start_ts, end_ts


def _peer_linked(rec_a: dict, rec_b: dict) -> bool:
    mid_a = str(rec_a.get("mission_id") or "")
    mid_b = str(rec_b.get("mission_id") or "")
    return (bool(mid_b) and mid_b in (rec_a.get("overlap_ids") or ())) or (
        bool(mid_a) and mid_a in (rec_b.get("overlap_ids") or ())
    )


def _roi_rows_overlap(rec_a: dict, rec_b: dict) -> bool:
    if _peer_linked(rec_a, rec_b):
        return True
    a0, a1 = _row_time_bounds(rec_a)
    b0, b1 = _row_time_bounds(rec_b)
    return a0 < b1 and b0 < a1


def _roi_weight(rec: dict, fallback_end_ts: Optional[float] = None) -> float:
    s = float(rec.get("start_ts") or rec.get("completed_ts") or 0)
    e = float(rec.get("completed_ts") if rec.get("completed_ts") is not None else (fallback_end_ts or s))
    dur = max(1.0, e - s)
    model = str(rec.get("model") or "neon").strip().lower()
    return dur * float(DEFAULT_MODEL_5H_COST.get(model, 12.0))


def _collect_overlap_clusters(rows: list, account: str) -> list:
    idxs = [i for i, r in enumerate(rows) if _is_normalizable_roi_row(r, account)]
    visited = set()
    clusters = []
    for start_i in idxs:
        if start_i in visited:
            continue
        stack = [start_i]
        comp = []
        visited.add(start_i)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in idxs:
                if nxt not in visited and _roi_rows_overlap(rows[cur], rows[nxt]):
                    visited.add(nxt)
                    stack.append(nxt)
        clusters.append(sorted(comp))
    return clusters


def _active_peer_weight(active_peers: list, c_end: float) -> float:
    total = 0.0
    for peer in active_peers:
        p_start = float(peer.get("start_ts") or 0)
        if p_start <= c_end:
            total += _roi_weight(peer, fallback_end_ts=max(c_end, p_start))
    return total


def _apply_cluster_attribution(rows: list, cluster: list, active_peers: list) -> None:
    min_start = min(float(rows[i]["start_5h_pct"]) for i in cluster)
    max_end = max(float(rows[i]["end_5h_pct"]) for i in cluster)
    acct_delta = max(0.0, round(max_end - min_start, 2))
    c_end = max(float(rows[i]["completed_ts"]) for i in cluster)
    weights = {i: _roi_weight(rows[i]) for i in cluster}
    active_w = _active_peer_weight(active_peers, c_end)
    total_w = sum(weights.values()) + active_w
    if total_w <= 0:
        return
    running_sum = 0.0
    last_pos = len(cluster) - 1
    for pos, idx in enumerate(cluster):
        is_tail = active_w == 0.0 and last_pos > 0 and pos == last_pos
        share = max(0.0, round(acct_delta - running_sum, 2)) if is_tail else round(acct_delta * (weights[idx] / total_w), 2)
        running_sum += share
        rows[idx]["attributed_delta_5h_pct"] = share


def _normalize_account_roi_overlaps(doc: dict, account: str) -> None:
    if not account:
        return
    rows = doc.get("mission_roi") or []
    starts = doc.get("mission_starts") or {}
    active_peers = [
        v for v in starts.values()
        if isinstance(v, dict) and str(v.get("account") or "") == account
    ]
    for cluster in _collect_overlap_clusters(rows, account):
        _apply_cluster_attribution(rows, cluster, active_peers)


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

    def record_mission_start(
        self,
        mission_id: str,
        account: str,
        model: str,
        usage: Optional[dict] = None,
        now_ts: Optional[float] = None,
    ) -> dict:
        ts = time.time() if now_ts is None else float(now_ts)
        mid = str(mission_id or "").strip()
        entry = {
            "mission_id": mid,
            "account": str(account or ""),
            "model": str(model or "helium"),
            "started_at": _iso_from_ts(ts),
            "start_ts": int(ts),
            "start_5h_pct": extract_usage_pct(usage, "current_pct"),
            "start_weekly_pct": extract_usage_pct(usage, "weekly_pct"),
        }
        if not mid:
            return entry
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            doc["mission_starts"][mid] = entry
            write_json_atomic(self.path, doc)
        return entry

    def record_mission_done(
        self,
        mission_id: str,
        account: str,
        end_usage: Optional[dict] = None,
        opts: Optional[dict] = None,
    ) -> Optional[dict]:
        cfg = opts if isinstance(opts, dict) else {}
        ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
        mid = str(mission_id or "").strip()
        attempt = int(cfg.get("attempt") or 1)
        if not mid:
            return None
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            if _has_roi_record(doc["mission_roi"], mid, attempt):
                doc["mission_starts"].pop(mid, None)
                write_json_atomic(self.path, doc)
                return None
            started = _resolve_started_entry(doc["mission_starts"].pop(mid, None), cfg)
            eff_acct = str(account or started.get("account") or "")
            meta = {
                "attempt": attempt,
                "model": cfg.get("model"),
                "tier_weight": resolve_account_tier_weight(self.root, eff_acct),
                "ts": ts,
                "overlap_ids": _collect_active_overlap_ids(doc["mission_starts"], eff_acct),
            }
            rec = _build_mission_roi_record(mid, eff_acct, started, end_usage, meta)
            doc["mission_roi"].append(rec)
            _normalize_account_roi_overlaps(doc, eff_acct)
            doc["mission_roi"] = doc["mission_roi"][-MAX_MISSION_ROI_RECORDS:]
            write_json_atomic(self.path, doc)
            return rec

    def record_mission_roi(
        self,
        mission_id: str,
        account: str,
        end_usage: Optional[dict] = None,
        opts: Optional[dict] = None,
    ) -> Optional[dict]:
        return self.record_mission_done(mission_id, account, end_usage=end_usage, opts=opts)

    def estimate_model_5h_costs(self, now_ts: Optional[float] = None) -> dict:
        doc = self.load(now_ts)
        return estimate_model_5h_costs(doc["mission_roi"], tier_weights=load_account_tier_weights(self.root))

    def summarize_mission_roi(self, account: str = "", now_ts: Optional[float] = None) -> dict:
        doc = self.load(now_ts)
        rows = [r for r in doc["mission_roi"] if not account or r.get("account") == account]
        d5_vals = _numeric_field_values(rows, "delta_5h_pct")
        attr_vals = _numeric_field_values(rows, "attributed_delta_5h_pct")
        dwk_vals = _numeric_field_values(rows, "delta_weekly_pct")
        return {
            "completed": len(rows),
            "avg_delta_5h_pct": _avg_or_none(d5_vals),
            "avg_attributed_delta_5h_pct": _avg_or_none(attr_vals),
            "avg_delta_weekly_pct": _avg_or_none(dwk_vals),
            "total_delta_5h_pct": round(sum(d5_vals), 2) if d5_vals else 0.0,
            "total_attributed_delta_5h_pct": round(sum(attr_vals), 2) if attr_vals else 0.0,
            "total_delta_weekly_pct": round(sum(dwk_vals), 2) if dwk_vals else 0.0,
            "saturated_count": sum(1 for r in rows if r.get("saturated_100pct")),
            "cache_stale_count": sum(1 for r in rows if r.get("cache_stale")),
            "recent": rows[-10:],
        }

    def mark_cooldown(self, account: str, model: str, minutes: int = DEFAULT_COOLDOWN_MINUTES, reason: str = "quota_5h") -> dict:
        eff_model = str(model or "*")
        eff_reason = str(reason or "quota_5h")
        if is_captcha_cooldown_reason(eff_reason):
            return {"account": str(account), "model": eff_model, "reason": eff_reason, "skipped": True, "live_gated": True}
        ts = time.time()
        mins = max(1, int(minutes))
        until_ts = ts + mins * 60
        key = f"{account}:{eff_model}"
        entry = {
            "account": str(account),
            "model": eff_model,
            "reason": eff_reason,
            "until_ts": int(until_ts),
            "until_iso": _iso_from_ts(until_ts),
        }
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            doc["cooldowns"][key] = entry
            write_json_atomic(self.path, doc)
        return dict(entry, key=key)

    def clear_captcha_cooldowns(self, account: str = "") -> list:
        ts = time.time()
        removed = []
        prefix = f"{account}:" if account else ""
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            _prune_doc(doc, ts)
            for key, entry in list(doc["cooldowns"].items()):
                if prefix and not key.startswith(prefix):
                    continue
                if isinstance(entry, dict) and is_captcha_cooldown_reason(entry.get("reason")):
                    doc["cooldowns"].pop(key, None)
                    removed.append(key)
            if removed:
                write_json_atomic(self.path, doc)
        return removed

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
        roi = self.summarize_mission_roi(account, now_ts=ts)
        try:
            lease_map = classify_account_leases(TaskStore(root=self.root).list_tasks(), account=account)
        except Exception:
            lease_map = {}
        lm = lease_map.get(account) or {}
        return {
            "turns_5h": counts, "cooldowns": active_cds, "mission_roi": roi,
            "tier_weight": resolve_account_tier_weight(self.root, account),
            "active_worker_leases": int(lm.get("active_worker_leases", 0)),
            "active_control_leases": int(lm.get("active_control_leases", 0)),
        }

    def get_last_usage(self, account: str) -> Optional[dict]:
        val = _read_quota_doc(self.path)["last_usage"].get(str(account or "").strip())
        return dict(val) if isinstance(val, dict) else None

    def record_account_usage(self, account: str, usage: dict) -> None:
        acct = str(account or "").strip()
        if not acct or not isinstance(usage, dict):
            return
        with _FileLock(self.lock_path):
            doc = _read_quota_doc(self.path)
            prev = doc["last_usage"].get(acct)
            if isinstance(prev, dict) and prev.get("fetched_at") == usage.get("fetched_at") and prev.get("current_pct") == usage.get("current_pct"):
                return
            doc["last_usage"][acct] = dict(usage)
            write_json_atomic(self.path, doc)


def _resolve_started_entry(popped: object, cfg: dict) -> dict:
    fallback = cfg.get("start_usage")
    return popped if isinstance(popped, dict) else (fallback if isinstance(fallback, dict) else {})

def _collect_active_overlap_ids(starts: dict, account: str) -> list:
    return [str(k) for k, v in starts.items() if isinstance(v, dict) and str(v.get("account") or "") == account]

def _numeric_field_values(rows: list, key: str) -> list:
    return [float(r[key]) for r in rows if not isinstance(r.get(key), bool) and isinstance(r.get(key), (int, float))]

def record_mission_roi(store_or_root: object, mission_id: str, account: str, end_usage: Optional[dict] = None, opts: Optional[dict] = None) -> Optional[dict]:
    qstore = store_or_root if isinstance(store_or_root, QuotaStore) else QuotaStore(root=store_or_root)
    return qstore.record_mission_roi(mission_id, account, end_usage=end_usage, opts=opts)
