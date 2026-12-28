import pathlib
import time
from typing import Optional

SUBMIT_UNCONFIRMED_WINDOW_SEC = 3600
SUBMIT_UNCONFIRMED_THRESHOLD = 3


def _classify_submit_unconfirmed_rec(rec: object) -> str:
    if not isinstance(rec, dict):
        return ""
    kind = str(rec.get("kind") or "").strip().lower()
    reason = str(rec.get("reason") or "").strip().lower()
    if kind == "submit_not_confirmed" or reason == "submit_not_confirmed":
        return "submit_not_confirmed"
    if kind.startswith("zombie_blank_tab_") or reason.startswith("zombie_blank_tab_"):
        return "zombie_blank_tab"
    return ""


def _tally_submit_unconfirmed_rows(acct_name: str, rows: list, seen: set, counts: dict) -> None:
    for idx, rec in enumerate(rows or ()):
        bucket = _classify_submit_unconfirmed_rec(rec)
        if not bucket:
            continue
        lid = str(rec.get("lease_id") or "").strip()
        dedup_key = (acct_name, bucket, lid) if lid else (acct_name, bucket, str(rec.get("epoch") or rec.get("ts") or idx))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        counts[bucket] += 1
        if acct_name:
            counts["accounts"].add(acct_name)


def detect_repeated_submit_unconfirmed(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    threshold: int = SUBMIT_UNCONFIRMED_THRESHOLD,
    window_sec: int = SUBMIT_UNCONFIRMED_WINDOW_SEC,
    extra_events: Optional[list] = None,
) -> Optional[dict]:
    """Scan recent diagnostics/events for >=3 submit_not_confirmed or zombie_blank_tab_* hits within 1h."""
    from account_ctx import list_accounts
    from app.diag_store import LogQuery, query_logs

    ts_now = time.time() if now_ts is None else float(now_ts)
    win = max(60, int(window_sec))
    seen: set = set()
    counts = {"submit_not_confirmed": 0, "zombie_blank_tab": 0, "accounts": set()}
    for acct in list_accounts(root=pathlib.Path(root)):
        rows = query_logs(acct.state_dir, LogQuery(since_sec=win, limit=500), now=ts_now)
        _tally_submit_unconfirmed_rows(acct.name, rows, seen, counts)
    for rec in extra_events or ():
        acct_name = str(rec.get("account") or "").strip() if isinstance(rec, dict) else ""
        _tally_submit_unconfirmed_rows(acct_name, [rec], seen, counts)
    sub_cnt = counts["submit_not_confirmed"]
    zom_cnt = counts["zombie_blank_tab"]
    total = sub_cnt + zom_cnt
    if total < max(1, int(threshold)):
        return None
    accounts = sorted(counts["accounts"])
    return {
        "kind": "repeated_submit_unconfirmed",
        "count": total,
        "submit_not_confirmed_count": sub_cnt,
        "zombie_blank_tab_count": zom_cnt,
        "accounts": accounts,
        "window_sec": win,
        "detail": (
            f"{total} unconfirmed submit / blank-tab zombie event(s) in {win}s "
            f"(submit_not_confirmed={sub_cnt}, zombie_blank_tab={zom_cnt}, accounts={accounts})"
        ),
    }
