import json
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from task.read_fallback import annotate_empty_response

ROOT = pathlib.Path(__file__).resolve().parent.parent


class DriftHealAndEmptyReadTests(unittest.TestCase):
    def test_bg_lease_guard_detects_bare_app_drift_and_auto_heals_with_cooldown(self) -> None:
        script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

let now = 1000000;
const updates = [];
const diags = [];
const FakeDate = { now: () => now };
const selfObj = {};
const ctx = vm.createContext({
  self: selfObj,
  Date: FakeDate,
  URL,
  Number, String, Boolean, Array, RegExp, Math,
  chrome: {
    tabs: {
      update: async (tabId, props) => { updates.push({ tabId, props }); }
    }
  }
});
const src = fs.readFileSync(process.argv[1], "utf8");
vm.runInContext(src, ctx, { filename: "extension/bg_lease_guard.js" });
const g = selfObj.GautoLeaseGuard;

const dBare = g.detectLeaseDrift("https://gemini.google.com/app/3e74b8f7aff3b434", "https://gemini.google.com/app");
assert.strictEqual(dBare.drifted, true, "bare /app must be detected as drift");
assert.strictEqual(dBare.bareApp, true);

const dSame = g.detectLeaseDrift("https://gemini.google.com/app/3e74b8f7aff3b434", "https://gemini.google.com/app/3e74b8f7aff3b434");
assert.strictEqual(dSame.drifted, false);

const dOther = g.detectLeaseDrift("https://gemini.google.com/app/3e74b8f7aff3b434", "https://gemini.google.com/app/aaaa1111bbbb2222");
assert.strictEqual(dOther.drifted, true);
assert.strictEqual(dOther.bareApp, false);

const lease = { chatUrl: "https://gemini.google.com/app/3e74b8f7aff3b434", dispatching: false, drifted: false };
const mockCtx = {
  emitDiag: (kind, sev, fields) => diags.push({ kind, sev, fields }),
  markDirty: () => {}
};

assert.strictEqual(g.noteLeaseDrift(mockCtx, () => {}, "ls_1", lease, 42, "https://gemini.google.com/app"), true);
assert.strictEqual(updates.length, 1, "bare /app drift must trigger tabs.update back to canonical chatUrl");
assert.strictEqual(updates[0].props.url, "https://gemini.google.com/app/3e74b8f7aff3b434");
assert.strictEqual(diags.length, 1);
assert.strictEqual(diags[0].fields.bare_app, true);
assert.strictEqual(diags[0].fields.auto_heal, true);

// Within 15s cooldown: no second update
now += 5000;
g.noteLeaseDrift(mockCtx, () => {}, "ls_1", lease, 42, "https://gemini.google.com/app");
assert.strictEqual(updates.length, 1);

// After cooldown: second auto-heal allowed, then capped at 2
now += 16000;
g.noteLeaseDrift(mockCtx, () => {}, "ls_1", lease, 42, "https://gemini.google.com/app");
assert.strictEqual(updates.length, 2);
now += 20000;
g.noteLeaseDrift(mockCtx, () => {}, "ls_1", lease, 42, "https://gemini.google.com/app");
assert.strictEqual(updates.length, 2, "auto-heal must be capped at 2");
"""
        proc = subprocess.run(
            ["node", "-e", script, str(ROOT / "extension" / "bg_lease_guard.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_annotate_empty_response_classifies_bare_app_and_preserves_valid_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = pathlib.Path(td) / "status.json"
            sp.write_text(
                json.dumps({
                    "tabs": [
                        {"role": "LEASED", "url": "https://gemini.google.com/app", "dom_state": "IDLE"},
                    ]
                }),
                encoding="utf-8",
            )
            ctx = SimpleNamespace(status_path=sp)
            empty_payload = {
                "ok": True,
                "status": "TURN_COMPLETED",
                "turn_seq": 1,
                "chat_url": "https://gemini.google.com/app/3e74b8f7aff3b434",
                "latest_response": "",
                "anomaly": None,
            }
            out = annotate_empty_response(empty_payload, ctx)
            self.assertEqual(out["empty_reason"], "LEASE_TAB_ON_BARE_APP")
            self.assertEqual(out["anomaly"], {"kind": "EMPTY_RESPONSE", "reason": "LEASE_TAB_ON_BARE_APP"})

            ok_payload = {
                "ok": True,
                "status": "TURN_COMPLETED",
                "turn_seq": 1,
                "chat_url": "https://gemini.google.com/app/3e74b8f7aff3b434",
                "latest_response": "actual reply",
                "anomaly": None,
            }
            out_ok = annotate_empty_response(ok_payload, ctx)
            self.assertNotIn("empty_reason", out_ok)
            self.assertIsNone(out_ok["anomaly"])


if __name__ == "__main__":
    unittest.main()
