import json
import pathlib
import tempfile
import unittest

from task.parity import build_parity_readiness_map, run_idle_parity_gate
from task.router import latest_ext_version, parse_ext_version

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestNorn18DiskManifestParity(unittest.TestCase):
    def test_manifest_version_bumped_and_disk_manifest_drives_ext_lagging(self):
        manifest = json.loads((REPO_ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
        disk_ver = parse_ext_version(manifest.get("version"))
        self.assertGreaterEqual(disk_ver, (4, 0, 23))

        # All running containers share older 4.0.22: disk manifest (4.0.25+) must still flag ext_lagging=True
        snaps = [
            {
                "name": "pro",
                "running": True,
                "auth_state": "OK",
                "ext_version": "4.0.22",
                "active_leases": 0,
                "warm_pool": {"ready": True, "hits": 1, "misses": 0},
            },
            {
                "name": "pro01",
                "running": True,
                "auth_state": "OK",
                "ext_version": "4.0.22",
                "active_leases": 0,
                "warm_pool": {"ready": True, "hits": 0, "misses": 0},
            },
            {
                "name": "main",
                "running": False,
                "auth_state": "OK",
                "ext_version": "",
                "active_leases": 0,
                "warm_pool": None,
            },
        ]
        self.assertEqual(latest_ext_version(snaps), disk_ver)
        rmap = build_parity_readiness_map(snaps)
        self.assertTrue(rmap["pro"]["ext_lagging"])
        self.assertFalse(rmap["pro"]["parity_ready"])
        self.assertIn("ext_version_lagging", rmap["pro"]["readiness_reasons"])
        self.assertTrue(rmap["pro01"]["ext_lagging"])
        # Dormant stopped sandbox is not flagged as ext_lagging
        self.assertFalse(rmap["main"]["ext_lagging"])

        # Authoritative disk manifest wins over running snap ahead of disk (e.g. post-revert)
        snaps_ahead = [
            {"name": "pro", "running": True, "auth_state": "OK", "ext_version": "9.9.9", "active_leases": 0},
        ]
        self.assertEqual(latest_ext_version(snaps_ahead), disk_ver)
        # Fallback to max(running_snaps) only when disk_version=()
        self.assertEqual(latest_ext_version(snaps_ahead, disk_version=()), (9, 9, 9))

    def test_post_revert_disk_ver_keeps_aligned_ready_and_reloads_stale_ahead(self):
        from task.router import detect_ext_version_drift

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            restarts = []

            def fake_restart(acct_name):
                restarts.append(acct_name)
                return True, "restarted"

            snaps = [
                {
                    "name": "ultra",
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.38",
                    "active_leases": 0,
                    "warm_pool": {"ready": True, "hits": 1, "misses": 0},
                },
                {
                    "name": "pro01",
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.39",
                    "active_leases": 0,
                    "warm_pool": {"ready": True, "hits": 1, "misses": 0},
                },
            ]
            disk_ver = (4, 0, 38)
            self.assertEqual(latest_ext_version(snaps, disk_version=disk_ver), disk_ver)
            self.assertEqual(latest_ext_version(snaps, disk_version=()), (4, 0, 39))

            rmap = build_parity_readiness_map(snaps, disk_version=disk_ver)
            self.assertFalse(rmap["ultra"]["ext_lagging"])
            self.assertTrue(rmap["ultra"]["parity_ready"])
            self.assertEqual(rmap["ultra"]["readiness_reason"], "ok")
            self.assertTrue(rmap["pro01"]["ext_lagging"])
            self.assertFalse(rmap["pro01"]["parity_ready"])
            self.assertIn("ext_version_lagging", rmap["pro01"]["readiness_reasons"])

            drifts = detect_ext_version_drift(
                {"ultra": "4.0.38", "pro": "4.0.39", "pro01": "4.0.39"},
                disk_version=disk_ver,
            )
            self.assertEqual(len(drifts), 1)
            self.assertEqual(drifts[0]["latest_version"], "4.0.38")
            self.assertEqual(drifts[0]["lagging_accounts"], ["pro", "pro01"])

            fallback_drifts = detect_ext_version_drift(
                {"ultra": "4.0.38", "pro": "4.0.39"},
                disk_version=(),
            )
            self.assertEqual(len(fallback_drifts), 1)
            self.assertEqual(fallback_drifts[0]["latest_version"], "4.0.39")
            self.assertEqual(fallback_drifts[0]["lagging_accounts"], ["ultra"])

            gate = run_idle_parity_gate(
                root,
                snaps,
                opts={"disk_version": disk_ver, "self_account": "pro", "restart_fn": fake_restart, "now_ts": 2000},
            )
            self.assertEqual(gate["latest_ext_version"], "4.0.38")
            self.assertEqual(restarts, ["pro01"])
            self.assertEqual([c["account"] for c in gate["candidates"]], ["pro01"])

    def test_idle_parity_gate_defaults_auto_reload_true_and_caps_one_per_tick(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            restarts = []

            def fake_restart(acct_name):
                restarts.append(acct_name)
                return True, "restarted"

            snaps = [
                # Self sandbox: strictly protected even when idle
                {
                    "name": "pro",
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.22",
                    "active_leases": 0,
                    "warm_pool": {"ready": True},
                },
                # Challenged sandbox: strictly excluded even when auth_state says OK
                {
                    "name": "chal",
                    "running": True,
                    "auth_state": "OK",
                    "has_sorry_tab": True,
                    "ext_version": "4.0.22",
                    "active_leases": 0,
                    "warm_pool": {"ready": True},
                },
                # Two eligible idle lagging sandboxes: at most 1 reloaded per tick
                {
                    "name": "pro01",
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.22",
                    "active_leases": 0,
                    "warm_pool": {"ready": True},
                },
                {
                    "name": "ultra",
                    "running": True,
                    "auth_state": "OK",
                    "ext_version": "4.0.22",
                    "active_leases": 0,
                    "warm_pool": {"ready": True},
                },
            ]

            # Tick 1: auto_reload omitted -> defaults to True, restarts at most 1 (pro01)
            gate1 = run_idle_parity_gate(
                root,
                snaps,
                opts={"self_account": "pro", "restart_fn": fake_restart, "now_ts": 1000},
            )
            self.assertTrue(gate1["auto_reload"])
            self.assertEqual(restarts, ["pro01"])
            self.assertEqual(len(gate1["triggered"]), 1)
            self.assertEqual(gate1["triggered"][0]["account"], "pro01")

            # Tick 2 (within cooldown): pro01 is in cooldown, ultra is now restarted (1 per tick)
            gate2 = run_idle_parity_gate(
                root,
                snaps,
                opts={"self_account": "pro", "restart_fn": fake_restart, "now_ts": 1060},
            )
            self.assertEqual(restarts, ["pro01", "ultra"])
            self.assertEqual(len(gate2["triggered"]), 1)
            self.assertEqual(gate2["triggered"][0]["account"], "ultra")
            deferred_map = {d["account"]: d["action"] for d in gate2["deferred"]}
            self.assertEqual(deferred_map["pro"], "deferred_self_container")
            self.assertEqual(deferred_map["pro01"], "deferred_cooldown")
            self.assertNotIn("chal", restarts)


class TestNorn18ZeroDenyPrompts(unittest.TestCase):
    def test_l3_and_sentinel_prompts_use_static_snapshot_state_and_file_spool(self):
        from task.meta_audit import _build_meta_prompt
        from task.sentinel import build_mini_observer_prompt

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            l3_prompt = _build_meta_prompt(root, 7, reason="batch_l3")
            sentinel_prompt = build_mini_observer_prompt(root)

            for name, prompt in (("l3", l3_prompt), ("sentinel", sentinel_prompt)):
                self.assertIn("/home/ffmx_debian/.local/share/gemini-auto/snapshot.json", prompt, name)
                self.assertIn("meta_audit_state.json", prompt, name)
                self.assertIn("devctl read_file", prompt, name)
                self.assertIn("devctl write_file", prompt, name)
                self.assertIn("spool/inbox", prompt, name)
                self.assertIn("spool/outbox", prompt, name)
                self.assertIn("POLICY_DECISION_DENY", prompt, name)
                self.assertNotIn("meta-audit --status", prompt, name)
                self.assertNotIn("/tmp/", prompt, name)


class _DormantStubClient:
    def __init__(self, running_accounts):
        self._running = running_accounts

    def __call__(self, sock_path):
        acct_name = pathlib.Path(sock_path).parent.parent.name
        running = acct_name in self._running

        class _C:
            def health(self):
                if running:
                    return 200, {
                        "ok": True,
                        "auth_state": "OK",
                        "active_leases": 1,
                        "ext_version": ".".join(str(p) for p in latest_ext_version([])),
                        "warm_pool": {"ready": True, "hits": 1, "misses": 0},
                    }
                return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE"}}

            def list_leases(self):
                return (200, {"ok": True, "leases": []}) if running else (503, {"ok": False})

            def get_usage(self, force=False, max_age_sec=300):
                return 200, {"ok": True, "usage": None}

        return _C()


class TestNorn18DormantSandboxHygiene(unittest.TestCase):
    def test_dormant_stopped_sandbox_produces_zero_false_anomalies_in_patrol_and_snapshot(self):
        from task.patrol import cmd_patrol
        from task.snapshot import cmd_snapshot, format_snapshot_text
        from task.store import TaskStore

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "config.json").write_text(
                json.dumps({
                    "default_account": "pro",
                    "accounts": {
                        "main": {"vnc_port": 6080},
                        "pro": {"vnc_port": 6081},
                    },
                }),
                encoding="utf-8",
            )
            for idx, name in enumerate(("main", "pro")):
                (root / "accounts" / name / "state").mkdir(parents=True, exist_ok=True)
                (root / "accounts" / name / "account.json").write_text(
                    json.dumps({"name": name, "vnc_port": 6080 + idx}), encoding="utf-8"
                )
            # Dormant 'main' has stale status.json from before it was stopped
            (root / "accounts" / "main" / "state" / "status.json").write_text(
                json.dumps({
                    "running": False,
                    "mode": "guard",
                    "auth_state": "AUTH_REQUIRED",
                    "stop_reason": "captcha_challenge",
                    "active_leases": 0,
                    "tabs": [{"role": "HUB", "title": "Stale Hub", "url": "https://gemini.google.com/app"}],
                }),
                encoding="utf-8",
            )
            (root / "accounts" / "pro" / "state" / "status.json").write_text(
                json.dumps({
                    "running": True,
                    "mode": "guard",
                    "ws_connected": True,
                    "auth_state": "OK",
                    "ext_version": ".".join(str(p) for p in latest_ext_version([])),
                    "active_leases": 1,
                    "warm_pool": {"ready": True, "hits": 1, "misses": 0},
                    "tabs": [{"role": "HUB", "title": "Live Hub", "url": "https://gemini.google.com/app"}],
                }),
                encoding="utf-8",
            )
            (root / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")

            store = TaskStore(root=root)
            cf = _DormantStubClient(running_accounts={"pro"})

            pat = cmd_patrol(store, opts={"idle": "2h"}, client_factory=cf)
            self.assertEqual(pat["health_anomalies"], [])
            self.assertEqual(pat["sandbox_alerts"], [])
            self.assertEqual(pat["needs_human_action"], [])
            self.assertFalse(pat["sentinel"]["triggered"])
            by_acct = {a["name"]: a for a in pat["accounts"]}
            self.assertTrue(by_acct["main"]["dormant"])
            self.assertFalse(by_acct["main"]["ext_lagging"])
            self.assertEqual(by_acct["main"]["free_slots"], 0)
            self.assertEqual(by_acct["main"]["readiness_reason"], "dormant")
            self.assertFalse(by_acct["pro"]["dormant"])

            snap = cmd_snapshot(store, client_factory=cf)
            self.assertEqual(snap["summary"]["sandboxes_total"], 2)
            self.assertEqual(snap["summary"]["sandboxes_running"], 1)
            self.assertEqual(snap["summary"]["sandboxes_dormant"], 1)
            self.assertEqual(snap["summary"]["free_slots_total"], 4)
            self.assertEqual(snap["summary"]["tabs_total"], 1)
            self.assertEqual(snap["needs_human_action"], [])
            sb_by_name = {s["name"]: s for s in snap["sandboxes"]}
            self.assertTrue(sb_by_name["main"]["dormant"])
            self.assertEqual(sb_by_name["main"]["mode"], "dormant")
            self.assertEqual(sb_by_name["main"]["free_slots"], 0)
            self.assertEqual(sb_by_name["main"]["tab_count"], 0)
            self.assertFalse(sb_by_name["main"]["needs_human_action"])
            self.assertIn("main | dormant", format_snapshot_text(snap))


if __name__ == "__main__":
    unittest.main()
