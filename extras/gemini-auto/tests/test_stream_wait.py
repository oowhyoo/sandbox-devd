"""Unit tests for streaming wait, approval/modal anti-interference, and --timeout 0."""

from __future__ import annotations

import io
import json
import pathlib
import subprocess
import unittest

from task.lifecycle import parse_wait_timeout, wait_for_tasks
from task.store import TaskError, TaskStore
from task.stream_wait import run_streaming_wait

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class StreamWaitTests(unittest.TestCase):
    def test_parse_wait_timeout_supports_zero_infinite(self) -> None:
        for spec in ("0", "0s", "0m", "inf", "infinite", "none"):
            self.assertIsNone(parse_wait_timeout(spec))
        self.assertEqual(parse_wait_timeout("30s"), 30)

    def test_streaming_wait_ignores_approvals_pending_cards_and_flicker(self) -> None:
        clock = _FakeClock()
        out = io.StringIO()
        err = io.StringIO()
        frames = [
            # 1. Thinking, no text yet
            {"task_id": "t_1", "account": "ultra", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 0, "latest_response": ""},
            # 2. Intermediate text appears
            {"task_id": "t_1", "account": "ultra", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 0, "latest_response": "Step 1 done."},
            # 3. Approval card pops up AND status momentarily flickers TURN_COMPLETED with has_pending_card=True -> MUST NOT terminate!
            {"task_id": "t_1", "account": "ultra", "status": "TURN_COMPLETED", "is_generating": False, "has_pending_card": True, "active_streams": 0, "approvals": 0, "latest_response": "Step 1"},
            # 4. Approval clicked (approvals=1), still waiting silently for 20s -> emits heartbeat to stderr only
            {"task_id": "t_1", "account": "ultra", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 1, "latest_response": "Step 1 done."},
            # 5. Continuation arrives monotonically
            {"task_id": "t_1", "account": "ultra", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 1, "latest_response": "Step 1 done.\nStep 2 done."},
            # 6. Clean terminal completion
            {"task_id": "t_1", "account": "ultra", "status": "TURN_COMPLETED", "is_generating": False, "has_pending_card": False, "active_streams": 0, "approvals": 1, "latest_response": "Step 1 done.\nStep 2 done."},
        ]
        idx = {"i": 0}

        def fake_read(_store, _tid):
            i = min(idx["i"], len(frames) - 1)
            if i == 3:
                clock.advance(20.0)
            else:
                clock.advance(1.0)
            idx["i"] += 1
            return dict(frames[i])

        def fake_cmd_wait(store, task_ids, timeout_spec="0", wait_opts=None):
            return wait_for_tasks(store, task_ids, read_fn=fake_read, timeout_spec=timeout_spec, opts={**(wait_opts or {}), "max_poll_sec": 0.01})

        rc = run_streaming_wait(
            TaskStore(root=REPO_ROOT),
            ["t_1"],
            cmd_wait_fn=fake_cmd_wait,
            timeout_spec="0",
            heartbeat_spec="15s",
            as_json=False,
            out_stream=out,
            err_stream=err,
            clock=clock,
        )
        self.assertEqual(rc, 0)
        # stdout must contain ONLY clean monotonic text, zero approval/heartbeat noise
        self.assertEqual(out.getvalue(), "Step 1 done.\nStep 2 done.\n")
        # stderr must contain the heartbeat with approvals=1
        self.assertIn("approvals=1", err.getvalue())
        self.assertEqual(idx["i"], len(frames))

    def test_streaming_wait_ndjson_events_and_halted_error(self) -> None:
        clock = _FakeClock()
        out = io.StringIO()
        err = io.StringIO()

        def fake_cmd_wait_ok(store, task_ids, timeout_spec="0", wait_opts=None):
            cb = (wait_opts or {}).get("on_snapshot")
            cb([{"task_id": "t_2", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 0, "latest_response": "Hi"}])
            clock.advance(16.0)
            cb([{"task_id": "t_2", "status": "ACTIVE", "is_generating": True, "has_pending_card": False, "active_streams": 1, "approvals": 2, "latest_response": "Hi"}])
            done_snap = {"task_id": "t_2", "status": "TURN_COMPLETED", "is_generating": False, "has_pending_card": False, "active_streams": 0, "approvals": 2, "latest_response": "Hi there"}
            cb([done_snap])
            return {"ok": True, "outcome": "COMPLETED", "sessions": [done_snap], "completed_ids": ["t_2"], "halted_ids": [], "pending_ids": []}

        rc = run_streaming_wait(
            TaskStore(root=REPO_ROOT),
            ["t_2"],
            cmd_wait_fn=fake_cmd_wait_ok,
            timeout_spec="0",
            heartbeat_spec="15s",
            as_json=True,
            out_stream=out,
            err_stream=err,
            clock=clock,
        )
        self.assertEqual(rc, 0)
        events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual([e["event"] for e in events], ["delta", "heartbeat", "delta", "done"])
        self.assertEqual(events[0]["delta"], "Hi")
        self.assertEqual(events[1]["tasks"][0]["approvals"], 2)
        self.assertEqual(events[2]["delta"], " there")
        self.assertEqual(events[3]["sessions"][0]["latest_response"], "Hi there")

        # Halted error must emit error NDJSON event and return exit_code=1
        out_err = io.StringIO()

        def fake_cmd_wait_halt(_store, _ids, timeout_spec="0", wait_opts=None):
            raise TaskError("ERR_TASK_HALTED", "Task halted: captcha", 1, extra={"halted_ids": ["t_3"]})

        rc_err = run_streaming_wait(
            TaskStore(root=REPO_ROOT),
            ["t_3"],
            cmd_wait_fn=fake_cmd_wait_halt,
            timeout_spec="0",
            as_json=True,
            out_stream=out_err,
            err_stream=io.StringIO(),
            clock=clock,
        )
        self.assertEqual(rc_err, 1)
        err_ev = json.loads(out_err.getvalue().strip())
        self.assertEqual(err_ev["event"], "error")
        self.assertEqual(err_ev["error"]["code"], "ERR_TASK_HALTED")

    def test_extension_modal_handles_alertdialog_and_extract_strips_dialogs(self) -> None:
        js = r"""
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const modalSrc = fs.readFileSync(path.join(process.argv[1], 'extension/content_modal.js'), 'utf8');
let clicked = 0;
const btn = { textContent: 'Got it', disabled: false };
const dlg = {
  role: 'alertdialog',
  textContent: 'Time to take a break',
  querySelector: () => null,
  querySelectorAll: () => [btn],
};
const ctx = {
  location: { href: 'https://gemini.google.com/app/abc12345', pathname: '/app/abc12345' },
  document: {
    title: 'Gemini',
    querySelectorAll: (sel) => sel.includes('alertdialog') ? [dlg] : [],
    querySelector: () => null,
  },
  Date,
  window: {},
};
ctx.window = ctx;
ctx.window.__GeminiReflexCore = {
  isShown: () => true,
  isButtonEnabled: () => true,
  extractText: (el) => el.textContent || '',
  dispatchSyntheticClick: () => { clicked += 1; },
};
vm.runInNewContext(modalSrc, ctx);
const res = ctx.window.__GeminiModalGuard.dismissBenignInfoModal({ cooldownMs: 10000 });
assert.strictEqual(res.dismissed, true, 'Single-button alertdialog rest reminder must be dismissed');
assert.strictEqual(clicked, 1);

const leaseSrc = fs.readFileSync(path.join(process.argv[1], 'extension/content_lease.js'), 'utf8');
assert.ok(leaseSrc.includes('[role="alertdialog"]'), 'extractLatestResponse must strip alertdialog');
assert.ok(leaseSrc.includes('remy-confirmation-card-v2'), 'extractLatestResponse must strip confirmation cards');
console.log('JS_MODAL_AND_EXTRACT_OK');
"""
        proc = subprocess.run(["node", "-e", js, str(REPO_ROOT)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("JS_MODAL_AND_EXTRACT_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
