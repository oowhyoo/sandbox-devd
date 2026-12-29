import pathlib
import subprocess
import unittest


class BgLeaseTest(unittest.TestCase):
    def test_bg_lease_regression_suite(self):
        harness = pathlib.Path(__file__).resolve().parent / "lease_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 21/21 passed", proc.stdout)

    def test_content_lease_multiline_composer(self):
        harness = pathlib.Path(__file__).resolve().parent / "content_lease_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 14/14 passed", proc.stdout)

    def test_cross_chat_navigation_preserves_canonical_lease_chat_url(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        script = f"""
const assert = require('assert');
const {{ createVirtualClock, createFakeChromeTabs, loadSwModule }} = require({str(tests_dir / 'sw_vm_common.js')!r});

(async () => {{
  const clock = createVirtualClock(3_000_000);
  const tabFake = createFakeChromeTabs({{
    initialTabs: [
      {{ id: 1, url: 'https://gemini.google.com/app', title: 'Hub', pinned: true, active: false }},
      {{ id: 42, url: 'https://gemini.google.com/app/canon123', title: 'Original Chat', pinned: false, active: false }}
    ],
    clock
  }});
  const chrome = {{
    storage: {{ session: {{ async get(d) {{ return {{ ...d, gautoLeases: {{}} }}; }}, async set() {{}} }} }},
    tabs: tabFake.api,
    debugger: {{ async attach() {{}}, async sendCommand() {{ return {{}}; }}, async detach() {{}} }}
  }};
  const sandbox = loadSwModule(['bg_lease_guard.js', 'bg_lease.js'], {{ clock, chrome }});
  const ctx = {{
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => false,
    getAuthState: () => 'OK',
    isTabCaptchaConfirmed: () => false,
    getPoolRec: () => ({{ url: 'https://gemini.google.com/app/canon123', title: 'Original Chat', turnSeq: 0, phase: 'COMPLETED', respCount: 1, activeStreams: new Set() }}),
    onContentReport: () => {{}},
    emitEvent: () => {{}},
    emitDiag: () => {{}},
    markDirty: () => {{}},
    ensureTabInjected: async () => {{}}
  }};
  const leaseCtl = sandbox.self.GautoLease.createLeaseController(ctx, {{ enqueue: (_p, fn) => Promise.resolve().then(fn) }});
  const origUrl = 'https://gemini.google.com/app/canon123';
  const otherUrl = 'https://gemini.google.com/app/hijack999';
  const created = await leaseCtl.handleRpc('attach_lease', {{ chat_url: origUrl }});
  const lid = created.data.lease_id;
  const tid = Number(created.data.target_id);
  leaseCtl.onTabUrlChanged(tid, otherUrl);
  leaseCtl.onLeaseReport(tid, {{ url: otherUrl, title: 'Other Chat', turnSeq: 0, phase: 'COMPLETED', activeStreams: new Set() }});
  assert.strictEqual(leaseCtl.getLeaseChatUrlForTab(tid), origUrl, 'onTabUrlChanged/onLeaseReport must preserve established canonical chatUrl');
  const got = await leaseCtl.handleRpc('get_lease', {{ lease_id: lid }});
  assert.strictEqual(got.data.lease.chat_url, origUrl, 'get_lease must return original canonical chat_url');
  const rel = await leaseCtl.handleRpc('release_lease', {{ lease_id: lid }});
  assert.strictEqual(rel.data.chat_url, origUrl, 'release_lease must return original canonical chat_url');
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
