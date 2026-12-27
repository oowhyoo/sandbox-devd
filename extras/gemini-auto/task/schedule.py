"""Pure deterministic time-gating (`run_at`) and recurrence (`recur`) scheduling helpers.

Zero I/O, zero network, zero subprocesses, and zero global mutable state.
"""

import datetime
import re
import time
from typing import Optional

_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_WEEKDAY_INDEX = {name: idx for idx, name in enumerate(_WEEKDAYS)}
_DAILY_RE = re.compile(r"^daily@(\d{2}):(\d{2})$", re.IGNORECASE)
_WEEKLY_RE = re.compile(r"^weekly@([A-Za-z,]+)@(\d{2}):(\d{2})$", re.IGNORECASE)
_EVERY_RE = re.compile(r"^every:(\d+)([mhd])$", re.IGNORECASE)


def _format_iso(dt: datetime.datetime) -> str:
    clean = dt.replace(microsecond=0)
    if clean.utcoffset() == datetime.timedelta(0):
        return clean.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    return clean.isoformat()


def parse_run_at(raw: object) -> Optional[datetime.datetime]:
    """Parse an ISO-8601 timestamp with explicit timezone or UTC (`Z`)."""
    text = str(raw or "").strip()
    if not text:
        return None
    norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.datetime.fromisoformat(norm)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 run_at {text!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"run_at {text!r} must include a timezone offset or trailing 'Z'")
    return dt


def normalize_run_at(raw: object) -> str:
    """Validate and canonicalize an optional ISO-8601 `run_at` timestamp."""
    dt = parse_run_at(raw)
    return _format_iso(dt) if dt is not None else ""


def run_at_timestamp(raw: object) -> Optional[float]:
    """Return UTC epoch seconds for `run_at`, or None when unset or unparseable."""
    try:
        dt = parse_run_at(raw)
    except ValueError:
        return None
    return dt.timestamp() if dt is not None else None


def is_time_deferred(run_at: object, now_ts: Optional[float] = None) -> bool:
    """Return True when `run_at` is set and strictly in the future (`now < run_at`)."""
    target_ts = run_at_timestamp(run_at)
    if target_ts is None:
        return False
    ref_now = time.time() if now_ts is None else float(now_ts)
    return ref_now < target_ts


def _validate_hhmm(hour_str: str, min_str: str, raw: str) -> tuple:
    hour, minute = int(hour_str), int(min_str)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid HH:MM time in recur {raw!r}")
    return hour, minute


def _parse_weekdays(days_str: str, raw: str) -> tuple:
    tokens = [tok.strip().upper() for tok in days_str.split(",") if tok.strip()]
    if not tokens:
        raise ValueError(f"Missing weekday list in recur {raw!r}")
    indices = set()
    for tok in tokens:
        if tok not in _WEEKDAY_INDEX:
            raise ValueError(f"Invalid weekday {tok!r} in recur {raw!r} (expected MON..SUN)")
        indices.add(_WEEKDAY_INDEX[tok])
    return tuple(sorted(indices))


def parse_recur(raw: object) -> Optional[tuple]:
    """Parse recurrence specs: daily@HH:MM, weekly@MON,FRI@HH:MM, or every:Nm/Nh/Nd."""
    text = str(raw or "").strip()
    if not text:
        return None
    m_daily = _DAILY_RE.match(text)
    if m_daily:
        hour, minute = _validate_hhmm(m_daily.group(1), m_daily.group(2), text)
        return ("daily", hour, minute)
    m_weekly = _WEEKLY_RE.match(text)
    if m_weekly:
        days = _parse_weekdays(m_weekly.group(1), text)
        hour, minute = _validate_hhmm(m_weekly.group(2), m_weekly.group(3), text)
        return ("weekly", days, hour, minute)
    m_every = _EVERY_RE.match(text)
    if m_every:
        amount = int(m_every.group(1))
        if amount < 1:
            raise ValueError(f"Interval must be >= 1 in recur {text!r}")
        return ("every", amount, m_every.group(2).lower())
    raise ValueError(
        f"Invalid recur {text!r} (expected daily@HH:MM, weekly@MON,FRI@HH:MM, or every:Nh/Nd)"
    )


def normalize_recur(raw: object) -> str:
    """Validate and canonicalize an optional `recur` schedule specification."""
    parsed = parse_recur(raw)
    if parsed is None:
        return ""
    kind = parsed[0]
    if kind == "daily":
        return f"daily@{parsed[1]:02d}:{parsed[2]:02d}"
    if kind == "weekly":
        days_csv = ",".join(_WEEKDAYS[idx] for idx in parsed[1])
        return f"weekly@{days_csv}@{parsed[2]:02d}:{parsed[3]:02d}"
    return f"every:{parsed[1]}{parsed[2]}"


def _next_every(anchor: datetime.datetime, amount: int, unit: str) -> datetime.datetime:
    if unit == "m":
        return anchor + datetime.timedelta(minutes=amount)
    if unit == "h":
        return anchor + datetime.timedelta(hours=amount)
    return anchor + datetime.timedelta(days=amount)


def _next_daily(anchor: datetime.datetime, hour: int, minute: int) -> datetime.datetime:
    candidate = anchor.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= anchor:
        candidate += datetime.timedelta(days=1)
    return candidate


def _next_weekly(anchor: datetime.datetime, days: tuple, hour: int, minute: int) -> datetime.datetime:
    day_set = set(days)
    base_date = anchor.date()
    for delta in range(8):
        cand_date = base_date + datetime.timedelta(days=delta)
        if cand_date.weekday() not in day_set:
            continue
        candidate = datetime.datetime(
            cand_date.year, cand_date.month, cand_date.day, hour, minute, 0, tzinfo=anchor.tzinfo
        )
        if candidate > anchor:
            return candidate
    raise ValueError("Unable to compute next weekly occurrence")


def compute_next_run_at(
    recur: object,
    now_dt: Optional[datetime.datetime] = None,
    prev_run_at: object = "",
) -> str:
    """Compute the next ISO-8601 `run_at` strictly after `max(now, prev_run_at)`."""
    parsed = parse_recur(recur)
    if parsed is None:
        raise ValueError("recur schedule is required")
    prev_dt = None
    if str(prev_run_at or "").strip():
        try:
            prev_dt = parse_run_at(prev_run_at)
        except ValueError:
            prev_dt = None
    tz = prev_dt.tzinfo if prev_dt is not None else (
        now_dt.tzinfo if (now_dt is not None and now_dt.tzinfo is not None) else datetime.timezone.utc
    )
    ref_now = now_dt.astimezone(tz) if (now_dt is not None and now_dt.tzinfo is not None) else (
        now_dt.replace(tzinfo=tz) if now_dt is not None else datetime.datetime.now(tz)
    )
    anchor = max(ref_now, prev_dt.astimezone(tz)) if prev_dt is not None else ref_now
    kind = parsed[0]
    if kind == "every":
        nxt = _next_every(anchor, parsed[1], parsed[2])
    elif kind == "daily":
        nxt = _next_daily(anchor, parsed[1], parsed[2])
    else:
        nxt = _next_weekly(anchor, parsed[1], parsed[2], parsed[3])
    return _format_iso(nxt)
