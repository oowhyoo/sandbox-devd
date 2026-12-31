import json
import pathlib
import random
import sys
import time
from typing import Callable, Optional

from history.client import CHAT_ID_RE, HistoryClient, HistoryError
from history.store import HistoryStore, utc_stamp

BREAKER_CODES = {"ERR_AUTH_REQUIRED", "ERR_CAPTCHA_HALT", "ERR_CAPTCHA_CHALLENGE"}
MAX_CONSECUTIVE_FAILS = 3


def parse_delay_range(spec: str, default: tuple) -> tuple:
    if not spec:
        return default
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 2:
        raise HistoryError("ERR_INVALID_INPUT", f"invalid --delay-range (expected min,max): {spec}", 400)
    try:
        lo, hi = float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise HistoryError("ERR_INVALID_INPUT", f"invalid --delay-range numbers: {spec}", 400) from exc
    if lo < 0 or hi < lo:
        raise HistoryError("ERR_INVALID_INPUT", f"invalid --delay-range bounds: {spec}", 400)
    return lo, hi


def _extract_error(status: int, doc: dict) -> tuple:
    err = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(err, dict):
        return status, str(err.get("code") or "ERR_RPC_FAILED"), str(err.get("message") or "request failed")
    return status, "ERR_RPC_FAILED", f"HTTP {status}"


def _breaker_reason(status: int, code: str, consec_fails: int) -> str:
    if status in (401, 429) or code in BREAKER_CODES:
        return code
    if consec_fails >= MAX_CONSECUTIVE_FAILS:
        return "ERR_CONSECUTIVE_FAILURES"
    return ""


def _sleep_jitter(delay_range: tuple, sleep_fn: Callable[[float], None]) -> None:
    lo, hi = delay_range
    if hi > 0:
        sleep_fn(random.uniform(lo, hi))


def validate_chat_ids(raw_ids: list) -> list:
    out, seen = [], set()
    for raw in raw_ids:
        cid = str(raw or "").strip()
        if not cid:
            continue
        if not CHAT_ID_RE.match(cid):
            raise HistoryError("ERR_INVALID_INPUT", f"invalid chat_id: {cid}", 400)
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def run_list(client: HistoryClient, store: HistoryStore, opts: dict) -> dict:
    delay_range = parse_delay_range(opts.get("delay_range") or "", (0.5, 1.0))
    scroll_ms = int(((delay_range[0] + delay_range[1]) / 2.0) * 1000)
    max_items = int(opts.get("max_items") or 0)
    if max_items < 0:
        raise HistoryError("ERR_INVALID_INPUT", "--max must be >= 0", 400)
    with store.lock():
        status, doc = client.list_chats(max_items=max_items, scroll_delay_ms=max(120, scroll_ms))
        if status != 200 or not doc.get("ok"):
            st, code, msg = _extract_error(status, doc)
            raise HistoryError(code, msg, st)
        items = doc.get("items") or []
        store.merge_listed_items(items)
        return {"ok": True, "total": len(items), "complete": bool(doc.get("complete", True)), "items": items}


def _resolve_export_ids(store: HistoryStore, opts: dict) -> list:
    ids = []
    if opts.get("ids"):
        ids.extend([x.strip() for x in str(opts["ids"]).split(",") if x.strip()])
    if opts.get("ids_file"):
        p = pathlib.Path(opts["ids_file"])
        if not p.is_file():
            raise HistoryError("ERR_INVALID_INPUT", f"ids file not found: {p}", 400)
        ids.extend([ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()])
    if opts.get("all_records"):
        for cid, rec in store.load_index().get("records", {}).items():
            if not rec.get("deleted_at") and rec.get("status") != "deleted":
                ids.append(cid)
    return validate_chat_ids(ids)


def _log_progress(enabled: bool, line: str) -> None:
    if enabled:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


def _export_one(client: HistoryClient, store: HistoryStore, cid: str, cfg: dict) -> tuple:
    status, doc = client.export_chat(cid, scroll_timeout_ms=cfg["scroll_timeout_ms"])
    if status == 200 and doc.get("ok") and isinstance(doc.get("chat"), dict):
        chat = dict(doc["chat"])
        chat["chat_id"] = cid
        turns = chat.get("turns")
        if not isinstance(turns, list) or len(turns) == 0:
            return False, 422, "ERR_EMPTY_EXPORT", f"chat {cid} exported with 0 turns (empty DOM scrape)", {}
        store.save_exported_chat(chat, include_thoughts=cfg["inc_thoughts"])
        meta = {"turns": len(turns), "complete": bool(chat.get("complete", True)), "title": str(chat.get("title") or cid)[:36]}
        return True, 200, "", "", meta
    st, code, msg = _extract_error(status, doc)
    return False, st, code, msg, {}


def _exported_md_files(store: HistoryStore, cids: list) -> list:
    paths = []
    for cid in cids:
        _, md_path = store.chat_paths(cid)
        if md_path.is_file():
            paths.append(str(md_path))
    return paths


def _run_export_loop(client: HistoryClient, store: HistoryStore, target_ids: list, cfg: dict, sleep_fn) -> dict:
    exported, skipped, failed, incomplete = [], [], [], []
    consec_fails, aborted_reason, remaining, total = 0, "", [], len(target_ids)
    index_doc = store.load_index()
    for idx, cid in enumerate(target_ids):
        if not cfg["force"] and store.is_exported(cid, index_doc=index_doc):
            skipped.append(cid)
            continue
        t0 = time.monotonic()
        ok, st, code, msg, meta = _export_one(client, store, cid, cfg)
        dt = time.monotonic() - t0
        if ok:
            exported.append(cid)
            consec_fails = 0
            if not meta.get("complete", True):
                incomplete.append(cid)
            _log_progress(cfg["progress"], f"[ghistory] [{idx + 1}/{total}] OK {cid} turns={meta.get('turns', 0)} complete={meta.get('complete', True)} ({dt:.1f}s) | {meta.get('title', '')}")
        else:
            failed.append({"chat_id": cid, "code": code, "message": msg})
            consec_fails += 1
            _log_progress(cfg["progress"], f"[ghistory] [{idx + 1}/{total}] FAIL {cid} {code}: {msg} ({dt:.1f}s)")
            aborted_reason = _breaker_reason(st, code, consec_fails)
            if aborted_reason:
                remaining = target_ids[idx + 1 :]
                _log_progress(cfg["progress"], f"[ghistory] ABORT {aborted_reason} remaining={len(remaining)}")
                break
        if idx + 1 < len(target_ids):
            _sleep_jitter(cfg["delay_range"], sleep_fn)
    return {
        "ok": not aborted_reason, "attempted": len(target_ids),
        "exported": exported, "skipped": skipped, "failed": failed, "incomplete": incomplete,
        "exported_files": _exported_md_files(store, exported + skipped),
        "aborted_reason": aborted_reason or None, "remaining_ids": remaining,
    }


def run_export(client: HistoryClient, store: HistoryStore, opts: dict, sleep_fn: Callable[[float], None] = time.sleep) -> dict:
    scroll_sec = max(5, min(1200, int(opts.get("scroll_timeout_sec") or 360)))
    cfg = {
        "delay_range": parse_delay_range(opts.get("delay_range") or "", (0.8, 1.5)),
        "force": bool(opts.get("force")),
        "inc_thoughts": bool(opts.get("include_thoughts_md")),
        "scroll_timeout_ms": scroll_sec * 1000,
        "progress": bool(opts.get("progress")),
    }
    target_ids = _resolve_export_ids(store, opts)
    if not cfg["force"] and target_ids:
        index_doc = store.load_index()
        if all(store.is_exported(cid, index_doc=index_doc) for cid in target_ids):
            return {
                "ok": True, "attempted": len(target_ids),
                "exported": [], "skipped": list(target_ids), "failed": [], "incomplete": [],
                "exported_files": _exported_md_files(store, target_ids),
                "aborted_reason": None, "remaining_ids": [],
            }
    lock_wait_sec = max(0.0, float(opts.get("lock_wait_sec") or 0.0))
    with store.lock(wait_timeout_sec=lock_wait_sec):
        return _run_export_loop(client, store, target_ids, cfg, sleep_fn)


def _read_plan_ids(plan_file: str) -> list:
    p = pathlib.Path(plan_file)
    if not p.is_file():
        raise HistoryError("ERR_INVALID_INPUT", f"plan file not found: {p}", 400)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HistoryError("ERR_INVALID_INPUT", f"malformed plan JSON: {exc}", 400) from exc
    targets = doc.get("targets") if isinstance(doc, dict) else None
    if not isinstance(targets, list):
        raise HistoryError("ERR_INVALID_INPUT", "plan JSON must contain a targets list", 400)
    return [item["chat_id"] for item in targets if isinstance(item, dict) and item.get("chat_id")]


def _load_delete_targets(opts: dict) -> list:
    raw_ids = _read_plan_ids(opts["plan_file"]) if opts.get("plan_file") else []
    if opts.get("ids"):
        raw_ids.extend([x.strip() for x in str(opts["ids"]).split(",") if x.strip()])
    return validate_chat_ids(raw_ids)


def _check_host_guard(cid: str, index_recs: dict, active_guards: dict, include_pinned: bool) -> Optional[str]:
    if cid in active_guards:
        return active_guards[cid]
    rec = index_recs.get(cid) or {}
    return "pinned" if (rec.get("pinned") and not include_pinned) else None


def _ensure_trash_backup(client: HistoryClient, store: HistoryStore, cid: str, stamp: str) -> tuple:
    chat = store.load_exported_chat(cid)
    if not chat:
        status, doc = client.export_chat(cid)
        if status != 200 or not doc.get("ok") or not isinstance(doc.get("chat"), dict):
            st, code, msg = _extract_error(status, doc)
            return False, st, code, msg
        chat = dict(doc["chat"])
        chat["chat_id"] = cid
    try:
        store.write_trash_backup(chat, stamp, include_thoughts=True)
        return True, 200, "", ""
    except Exception as exc:
        return False, 500, "ERR_BACKUP_FAILED", str(exc)


def _init_delete_report(mode: str, attempted: int) -> dict:
    return {
        "ok": True, "mode": mode, "attempted": attempted,
        "planned": [], "deleted": [], "skipped_guard": [],
        "skipped_backup_failed": [], "failed": [],
        "aborted_reason": None, "remaining_ids": [],
    }


def _run_delete_dry(target_ids: list, index_recs: dict, active_guards: dict, include_pinned: bool) -> dict:
    report = _init_delete_report("dry_run", len(target_ids))
    for cid in target_ids:
        reason = _check_host_guard(cid, index_recs, active_guards, include_pinned)
        if reason:
            report["skipped_guard"].append({"chat_id": cid, "reason": reason})
        else:
            title = str((index_recs.get(cid) or {}).get("title") or cid)
            report["planned"].append({"chat_id": cid, "title": title})
    return report


def _delete_single(client: HistoryClient, store: HistoryStore, cid: str, ctx: dict) -> tuple:
    report = ctx["report"]
    reason = _check_host_guard(cid, ctx["index_recs"], ctx["active_guards"], ctx["include_pinned"])
    if reason:
        report["skipped_guard"].append({"chat_id": cid, "reason": reason})
        return "skip", 200, ""
    bak_ok, bst, bcode, bmsg = _ensure_trash_backup(client, store, cid, ctx["stamp"])
    if not bak_ok:
        report["skipped_backup_failed"].append({"chat_id": cid, "code": bcode, "message": bmsg})
        return "fail", bst, bcode
    status, doc = client.delete_chat(cid, allow_pinned=ctx["include_pinned"])
    if status == 200 and doc.get("ok"):
        store.mark_deleted(cid)
        report["deleted"].append(cid)
        return "ok", 200, ""
    st, code, msg = _extract_error(status, doc)
    if st == 409 and code == "ERR_PROTECTED_CHAT":
        report["skipped_guard"].append({"chat_id": cid, "reason": msg})
        return "skip", st, code
    report["failed"].append({"chat_id": cid, "code": code, "message": msg})
    return "fail", st, code


def _run_delete_loop(client: HistoryClient, store: HistoryStore, target_ids: list, ctx: dict, sleep_fn) -> dict:
    report = ctx["report"]
    consec_fails = 0
    for idx, cid in enumerate(target_ids):
        outcome, st, code = _delete_single(client, store, cid, ctx)
        if outcome == "ok":
            consec_fails = 0
            if idx + 1 < len(target_ids):
                _sleep_jitter(ctx["delay_range"], sleep_fn)
            continue
        if outcome != "fail":
            continue
        consec_fails += 1
        reason = _breaker_reason(st, code, consec_fails)
        if reason:
            report["aborted_reason"] = reason
            report["remaining_ids"] = target_ids[idx + 1 :]
            break
    report["ok"] = report["aborted_reason"] is None
    store.write_delete_report(report)
    return report


def run_delete(client: HistoryClient, store: HistoryStore, opts: dict, sleep_fn: Callable[[float], None] = time.sleep) -> dict:
    delay_range = parse_delay_range(opts.get("delay_range") or "", (1.5, 2.5))
    target_ids = _load_delete_targets(opts)
    include_pinned = bool(opts.get("include_pinned"))

    with store.lock():
        index_recs = store.load_index().get("records", {})
        active_guards = client.read_active_guards()
        if not opts.get("execute"):
            return _run_delete_dry(target_ids, index_recs, active_guards, include_pinned)
        report = _init_delete_report("execute", len(target_ids))
        ctx = {
            "report": report, "index_recs": index_recs, "active_guards": active_guards,
            "include_pinned": include_pinned, "stamp": utc_stamp(), "delay_range": delay_range,
        }
        return _run_delete_loop(client, store, target_ids, ctx, sleep_fn)
