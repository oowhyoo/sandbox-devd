import json
import os
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.test_gtask_cli import GtaskCliBase


class Dx01ObservabilityTests(GtaskCliBase):
    def _run_gauto(self, *args):
        env = dict(os.environ)
        env["GAUTO_ROOT"] = str(self.root)
        env.pop("GAUTO_ACCOUNT", None)
        return subprocess.run(
            [sys.executable, str(ROOT / "gauto"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def _seed_full_world(self):
        pro_status = {
            "running": True,
            "mode": "guard",
            "ws_connected": True,
            "auth_state": "OK",
            "signed_in_account": "Alice Pro",
            "ext_version": "4.0.19",
            "active_leases": 1,
            "updated_at": "2026-12-26T15:40:00+0800",
            "usage": {
                "plan": "PRO",
                "current_pct": 42,
                "current_reset": "Resets at 6:00 PM",
                "weekly_pct": 55,
                "weekly_reset": "Resets Dec 30",
                "fetched_at": 1798270000,
            },
            "tabs": [
                {
                    "role": "HUB",
                    "is_hub": True,
                    "title": "Gemini",
                    "url": "https://gemini.google.com/app",
                    "dom_state": "IDLE",
                    "state": "WATCHING",
                    "lease_id": None,
                    "sample_age_s": 5,
                    "sidebar_total": 12,
                    "sidebar_hot": [],
                },
                {
                    "role": "PASSIVE",
                    "is_hub": False,
                    "title": "Passive Chat",
                    "url": "https://gemini.google.com/app/pass001",
                    "dom_state": "IDLE",
                    "state": "WATCHING",
                    "lease_id": None,
                },
                {
                    "role": "LEASED",
                    "is_hub": False,
                    "title": "Mission DX-01",
                    "url": "https://gemini.google.com/app/chat001",
                    "dom_state": "THINKING",
                    "state": "REMOTE_THINKING",
                    "lease_id": "ls_dx01",
                    "is_task_chat": True,
                    "active_streams": 1,
                },
            ],
        }
        self._add_sandbox("pro", status=pro_status, start_server=True)
        self.servers["pro"].leases["ls_dx01"] = {
            "lease_id": "ls_dx01",
            "chat_url": "https://gemini.google.com/app/chat001",
            "status": "RUNNING",
            "turn_seq": 2,
            "title": "Mission DX-01",
            "model": "neon",
        }
        self.servers["pro"].usage_doc = {
            "plan": "PRO",
            "current_pct": 45,
            "current_reset": "Resets at 6:00 PM",
            "weekly_pct": 56,
            "fetched_at": 1798270500,
        }
        self._add_sandbox(
            "idle01",
            status={"running": False, "mode": "stopped", "auth_state": "OK", "tabs": []},
            start_server=False,
        )
        (self.root / "tasks.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tasks": {
                        "t_dx0001": {
                            "task_id": "t_dx0001",
                            "account": "pro",
                            "lease_id": "ls_dx01",
                            "role": "worker",
                            "model": "neon",
                            "status": "ACTIVE",
                            "title": "Mission DX-01",
                            "requested_title": "Mission DX-01",
                            "chat_url": "https://gemini.google.com/app/chat001",
                            "turn_seq": 2,
                            "created_at": "2026-12-26T07:40:00Z",
                            "updated_at": "2026-12-26T07:42:00Z",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.root / "missions.json").write_text(
            json.dumps(
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M01", "priority": 10, "status": "DONE", "title": "Done mission"},
                        {
                            "id": "DX-01",
                            "priority": 23,
                            "status": "IN_PROGRESS",
                            "title": "CLI Transparency",
                            "last_account": "pro",
                            "last_task_id": "t_dx0001",
                        },
                        {"id": "M06", "priority": 60, "status": "PENDING", "title": "Polish"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "dispatcher_state.json").write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-26T07:05:00Z",
                    "total_cycles": 19,
                    "last_projected_concurrency": 2,
                    "last_dispatched_count": 1,
                    "last_wake_count": 0,
                    "pacing": {"state": "normal", "effective_concurrency": 3, "target_concurrency": 3, "reason": "healthy_headroom"},
                    "deferred_missions": [],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "patrol_status.json").write_text(
            json.dumps(
                {
                    "ts": "2026-12-26T07:06:00Z",
                    "health_anomalies": [{"account": "pro", "kind": "dead_stream_stall", "count": 1}],
                    "quota_alerts": [{"account": "pro", "model": "neon", "reason": "5h_high"}],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "meta_audit_state.json").write_text(
            json.dumps(
                {
                    "enabled": True,
                    "runs_completed": 4,
                    "max_runs": 24,
                    "last_run_at": "2026-12-26T07:00:00Z",
                    "last_reason": "scheduled_30m",
                    "last_task_id": "",
                }
            ),
            encoding="utf-8",
        )
        (self.root / "tasks.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tasks": {
                        "t_dx0001": {
                            "task_id": "t_dx0001",
                            "account": "pro",
                            "lease_id": "ls_dx01",
                            "chat_url": "https://gemini.google.com/app/aaa111",
                            "title": "DX-01",
                            "requested_title": "DX-01",
                            "role": "worker",
                            "model": "neon",
                            "status": "ACTIVE",
                            "turn_seq": 1,
                        },
                        "t_meta01": {
                            "task_id": "t_meta01",
                            "account": "pro01",
                            "lease_id": "ls_meta01",
                            "chat_url": "https://gemini.google.com/app/meta01",
                            "title": "Renamed Audit Tab",
                            "requested_title": "Renamed Audit Tab",
                            "role": "meta_audit",
                            "model": "helium",
                            "status": "ACTIVE",
                            "turn_seq": 1,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_gtask_snapshot_one_shot_json_and_text(self):
        self._seed_full_world()
        proc = self._run_gtask("snapshot", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["summary"]["sandboxes_total"], 2)
        self.assertEqual(doc["summary"]["sandboxes_running"], 1)
        self.assertEqual(doc["summary"]["tabs_total"], 3)
        self.assertEqual(doc["summary"]["active_tasks"], 2)
        self.assertEqual(doc["summary"]["missions_done"], 1)
        self.assertEqual(doc["summary"]["missions_in_progress"], 1)
        self.assertEqual(doc["summary"]["missions_pending"], 1)

        by_name = {s["name"]: s for s in doc["sandboxes"]}
        self.assertEqual(by_name["pro"]["ext_version"], "4.0.19")
        self.assertTrue(by_name["pro"]["ws_connected"])
        self.assertEqual(by_name["pro"]["usage"]["current_pct"], 42)
        self.assertEqual(by_name["pro"]["role_counts"], {"HUB": 1, "PASSIVE": 1, "LEASED": 1})
        self.assertEqual(len(doc["tabs"]), 3)
        leased_tab = [t for t in doc["tabs"] if t["role"] == "LEASED"][0]
        self.assertEqual(leased_tab["dom_state"], "THINKING")
        self.assertEqual(leased_tab["lease_id"], "ls_dx01")
        self.assertEqual(doc["tasks"][0]["task_id"], "t_dx0001")
        self.assertNotIn("commander", doc)
        self.assertTrue(doc["dispatcher"]["configured"])
        self.assertEqual(doc["dispatcher"]["total_cycles"], 19)
        self.assertEqual(doc["dispatcher"]["updated_at"], "2026-12-26T07:05:00Z")
        self.assertTrue(doc["patrol"]["configured"])
        self.assertEqual(len(doc["patrol"]["health_anomalies"]), 1)
        self.assertIn("efficiency", doc["patrol"])
        self.assertEqual(len(doc["patrol"]["quota_alerts"]), 1)
        self.assertTrue(doc["meta_triage"]["enabled"])
        self.assertEqual(doc["meta_triage"]["runs_completed"], 4)
        self.assertEqual(doc["meta_triage"]["active_session"]["task_id"], "t_meta01")
        self.assertLess(len(proc.stdout.encode("utf-8")), 12288)

        txt = self._run_gtask("snapshot")
        self.assertEqual(txt.returncode, 0, txt.stderr)
        self.assertIn("[gtask] Snapshot", txt.stdout)
        self.assertIn("[LEASED] ls_dx01 THINKING", txt.stdout)
        self.assertIn("DX-01(t_dx0001)", txt.stdout)
        self.assertIn("dispatcher=cycles:19", txt.stdout)
        self.assertIn("patrol=anomalies:1", txt.stdout)
        self.assertIn("meta-triage=ON", txt.stdout)

    def test_gtask_snapshot_account_filter(self):
        self._seed_full_world()
        proc = self._run_gtask("snapshot", "-a", "pro", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual([s["name"] for s in doc["sandboxes"]], ["pro"])
        self.assertEqual(len(doc["tabs"]), 3)

    def test_gauto_tabs_all_and_filtered(self):
        self._seed_full_world()
        proc_all = self._run_gauto("tabs", "--json")
        self.assertEqual(proc_all.returncode, 0, proc_all.stderr)
        doc_all = json.loads(proc_all.stdout)
        self.assertTrue(doc_all["ok"])
        self.assertEqual(doc_all["sandbox_count"], 2)
        self.assertEqual(doc_all["tab_count"], 3)

        proc_pos = self._run_gauto("tabs", "pro", "--json")
        self.assertEqual(proc_pos.returncode, 0, proc_pos.stderr)
        doc_pos = json.loads(proc_pos.stdout)
        self.assertEqual([s["name"] for s in doc_pos["sandboxes"]], ["pro"])
        self.assertEqual(doc_pos["tab_count"], 3)

        proc_flag = self._run_gauto("tabs", "-a", "pro")
        self.assertEqual(proc_flag.returncode, 0, proc_flag.stderr)
        self.assertIn("[HUB]", proc_flag.stdout)
        self.assertIn("[PASSIVE]", proc_flag.stdout)
        self.assertIn("[LEASED] ls_dx01 THINKING", proc_flag.stdout)

        proc_conflict = self._run_gauto("tabs", "pro", "-a", "idle01")
        self.assertEqual(proc_conflict.returncode, 2)

        proc_missing = self._run_gauto("tabs", "nope", "--json")
        self.assertEqual(proc_missing.returncode, 1)
        err = json.loads(proc_missing.stdout)
        self.assertFalse(err["ok"])

    def test_capabilities_manifests_zero_drift(self):
        p_gtask = self._run_gtask("capabilities", "--json")
        self.assertEqual(p_gtask.returncode, 0, p_gtask.stderr)
        g_doc = json.loads(p_gtask.stdout)
        self.assertTrue(g_doc["ok"])
        self.assertEqual(g_doc["cli"], "gtask")
        self.assertEqual(g_doc["schema_version"], 1)
        self.assertIn("snapshot", g_doc["commands"])
        self.assertIn("capabilities", g_doc["commands"])
        self.assertIn("ls", g_doc["commands"])

        p_gauto = self._run_gauto("capabilities", "--json")
        self.assertEqual(p_gauto.returncode, 0, p_gauto.stderr)
        a_doc = json.loads(p_gauto.stdout)
        self.assertTrue(a_doc["ok"])
        self.assertEqual(a_doc["cli"], "gauto")
        self.assertIn("tabs", a_doc["commands"])
        self.assertIn("capabilities", a_doc["commands"])
        self.assertIn("subcommands", a_doc["commands"]["account"])
        self.assertIn("ls", a_doc["commands"]["account"]["subcommands"])

    def test_self_guiding_cli_errors(self):
        p1 = self._run_gtask("status")
        self.assertEqual(p1.returncode, 2)
        self.assertIn("Hint:", p1.stderr)
        self.assertIn("gtask snapshot", p1.stderr)

        p2 = self._run_gtask("snapshot", "--sandbox", "pro", "--json")
        self.assertEqual(p2.returncode, 2)
        err2 = json.loads(p2.stdout)
        self.assertFalse(err2["ok"])
        self.assertEqual(err2["error"]["code"], "ERR_CLI_USAGE")
        self.assertIn("-a / --account", err2["error"]["hint"])

        p3 = self._run_gtask("--json", "snapshot")
        self.assertEqual(p3.returncode, 2)
        err3 = json.loads(p3.stdout)
        self.assertIn("after the subcommand", err3["error"]["hint"])

        p4 = self._run_gauto("tab")
        self.assertEqual(p4.returncode, 2)
        self.assertIn("Hint:", p4.stderr)
        self.assertIn("gauto tabs", p4.stderr)

        p5 = self._run_gauto("tabs", "--sandbox", "pro", "--json")
        self.assertEqual(p5.returncode, 2)
        err5 = json.loads(p5.stdout)
        self.assertEqual(err5["error"]["code"], "ERR_CLI_USAGE")
        self.assertIn("-a / --account", err5["error"]["hint"])


if __name__ == "__main__":
    unittest.main()
