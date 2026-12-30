"""Streaming wait tracker for `gtask wait --stream`.

Separates model response deltas from heartbeat/status progress so tool
approvals (WAITING_APPROVAL / has_pending_card) and transient UI modals
never terminate waiting early or pollute stdout.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Callable, Optional, TextIO

from task.lifecycle import DEFAULT_WAIT_TIMEOUT, _is_snapshot_terminal
from task.store import TaskError, TaskStore, parse_duration

DEFAULT_HEARTBEAT_SPEC = "15s"
STREAM_MAX_POLL_SEC = 2.0


def _fmt_elapsed(elapsed_s: float) -> float:
    return round(max(0.0, elapsed_s), 1)


def _compact_task_status(snap: dict) -> dict:
    return {
        "task_id": str(snap.get("task_id") or ""),
        "status": str(snap.get("status") or ""),
        "is_generating": bool(snap.get("is_generating")),
        "has_pending_card": bool(snap.get("has_pending_card")),
        "active_streams": int(snap.get("active_streams") or 0),
        "approvals": int(snap.get("approvals") or 0),
        "chars": len(str(snap.get("latest_response") or "")),
    }


def _emit_ndjson(stream: TextIO, payload: dict) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


class StreamWaitTracker:
    """Tracks monotonic text deltas and throttled heartbeats across polls."""

    def __init__(
        self,
        task_ids: list,
        *,
        heartbeat_sec: float = 15.0,
        as_json: bool = False,
        out_stream: Optional[TextIO] = None,
        err_stream: Optional[TextIO] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.task_ids = list(task_ids)
        self.multi = len(self.task_ids) > 1
        self.heartbeat_sec = max(1.0, float(heartbeat_sec))
        self.as_json = bool(as_json)
        self.out = out_stream if out_stream is not None else sys.stdout
        self.err = err_stream if err_stream is not None else sys.stderr
        self.clock = clock
        self.started_at = clock()
        self.last_emit_at = self.started_at
        self.emitted: dict[str, str] = {tid: "" for tid in self.task_ids}
        self.wrote_stdout_text = False

    def elapsed_s(self) -> float:
        return _fmt_elapsed(self.clock() - self.started_at)

    def _emit_delta(self, tid: str, chunk: str, total_chars: int) -> None:
        if not chunk:
            return
        self.last_emit_at = self.clock()
        if self.as_json:
            _emit_ndjson(self.out, {
                "event": "delta",
                "task_id": tid,
                "delta": chunk,
                "chars": total_chars,
                "elapsed_s": self.elapsed_s(),
            })
            return
        prefix = f"[{tid}] " if self.multi else ""
        self.out.write(prefix + chunk)
        self.out.flush()
        self.wrote_stdout_text = True

    def _emit_heartbeat(self, snapshots: list) -> None:
        now = self.clock()
        self.last_emit_at = now
        elapsed = self.elapsed_s()
        items = [_compact_task_status(s) for s in snapshots]
        if self.as_json:
            _emit_ndjson(self.out, {
                "event": "heartbeat",
                "elapsed_s": elapsed,
                "tasks": items,
            })
            return
        parts = [
            f"{it['task_id']}={it['status']}(chars={it['chars']},approvals={it['approvals']})"
            for it in items
        ]
        self.err.write(f"[gtask] waiting elapsed={elapsed}s " + " ".join(parts) + "\n")
        self.err.flush()

    def _process_snapshot(self, snap: dict) -> bool:
        tid = str(snap.get("task_id") or "")
        text = str(snap.get("latest_response") or "")
        prev = self.emitted.get(tid, "")
        if not text:
            return False
        if not prev:
            self.emitted[tid] = text
            self._emit_delta(tid, text, len(text))
            return True
        if text.startswith(prev) and len(text) > len(prev):
            delta = text[len(prev):]
            self.emitted[tid] = text
            self._emit_delta(tid, delta, len(text))
            return True
        return False

    def on_snapshots(self, snapshots: list) -> None:
        emitted_any = False
        for snap in snapshots:
            if self._process_snapshot(snap):
                emitted_any = True
        if emitted_any:
            return
        if all(_is_snapshot_terminal(s) for s in snapshots):
            return
        if (self.clock() - self.last_emit_at) >= self.heartbeat_sec:
            self._emit_heartbeat(snapshots)

    def _emit_fallback_text(self, snap: dict) -> None:
        tid = str(snap.get("task_id") or "")
        final_text = str(snap.get("latest_response") or "")
        prev = self.emitted.get(tid, "")
        if not final_text or final_text == prev or final_text.startswith(prev):
            return
        prefix = f"\n[{tid}] " if self.multi else ("\n" if self.wrote_stdout_text else "")
        self.out.write(prefix + final_text)
        self.wrote_stdout_text = True

    def emit_done(self, result: dict) -> None:
        sessions = result.get("sessions") or []
        for snap in sessions:
            self._process_snapshot(snap)
        if self.as_json:
            _emit_ndjson(self.out, {"event": "done", "elapsed_s": self.elapsed_s(), **result})
            return
        for snap in sessions:
            self._emit_fallback_text(snap)
        if self.wrote_stdout_text:
            self.out.write("\n")
            self.out.flush()

    def emit_error(self, exc: TaskError) -> None:
        code = getattr(exc, "code", "ERR_TASK")
        extra = exc.extra if isinstance(getattr(exc, "extra", None), dict) else {}
        if self.as_json:
            _emit_ndjson(self.out, {
                "event": "error",
                "ok": False,
                "elapsed_s": self.elapsed_s(),
                "error": {"code": code, "message": str(exc), **extra},
            })
            return
        self.err.write(f"[gtask] ERROR ({code}): {exc}\n")
        self.err.flush()


def run_streaming_wait(
    store: TaskStore,
    task_ids: list,
    *,
    cmd_wait_fn: Callable,
    timeout_spec: str = DEFAULT_WAIT_TIMEOUT,
    heartbeat_spec: str = DEFAULT_HEARTBEAT_SPEC,
    any_done: bool = False,
    partial: bool = False,
    as_json: bool = False,
    out_stream: Optional[TextIO] = None,
    err_stream: Optional[TextIO] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    heartbeat_sec = parse_duration(heartbeat_spec or DEFAULT_HEARTBEAT_SPEC)
    tracker = StreamWaitTracker(
        task_ids,
        heartbeat_sec=heartbeat_sec,
        as_json=as_json,
        out_stream=out_stream,
        err_stream=err_stream,
        clock=clock,
    )
    wait_opts = {
        "any": any_done,
        "partial": partial,
        "on_snapshot": tracker.on_snapshots,
        "max_poll_sec": STREAM_MAX_POLL_SEC,
    }
    try:
        res = cmd_wait_fn(store, task_ids, timeout_spec=timeout_spec, wait_opts=wait_opts)
    except TaskError as exc:
        tracker.emit_error(exc)
        return getattr(exc, "exit_code", 1)
    tracker.emit_done(res)
    return 0


def handle_wait_cli(args, cmd_wait_fn: Callable, emit_fn: Callable, format_fn: Callable) -> int:
    store = TaskStore()
    if getattr(args, "stream", False):
        return run_streaming_wait(
            store, args.task_ids, cmd_wait_fn=cmd_wait_fn,
            timeout_spec=args.timeout, heartbeat_spec=args.heartbeat,
            any_done=args.any_done, partial=args.partial, as_json=args.json,
        )
    res = cmd_wait_fn(store, args.task_ids, timeout_spec=args.timeout, wait_opts={"any": args.any_done, "partial": args.partial})
    emit_fn(res, args.json, format_fn(res))
    return 0
