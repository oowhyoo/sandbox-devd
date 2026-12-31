import datetime
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from task.dispatcher import DispatcherConfig, dispatch_once
from task.memory import (
    EPISODES_FILE,
    PLAYBOOKS_FILE,
    MemoryStore,
    is_external_infra_halt,
    memory_dir_path,
    record_episode,
    record_mission_outcome,
)
from task.meta_audit import (
    EFFICACY_VERIFY_DELAY_SEC,
    L3_ROLLING_WINDOW_SEC,
    META_STATE_FILE,
    enqueue_or_enrich_infra_finding,
    evaluate_post_merge_efficacy,
    maybe_trigger_reactive_meta_audit,
    record_pre_merge_baseline,
    run_trajectory_audit,
)
from task.mission import cmd_mission
from task.patrol import cmd_patrol
from task.skills_sync import SKILLS_SYNC_STATE_FILE, auto_sync_idle_sandboxes, pack_skills_bundle
from task.store import TaskStore, write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root
from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


def _iso_at(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestNorn14Calibration(unittest.TestCase):
    def test_helped_deferred_until_verified_done_and_mission_done_verified(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            promoted = record_episode(
                {
                    "kind": "policy_deny",
                    "repo": "~/repo-norn14",
                    "summary": "POLICY_DECISION_DENY on && verify-harness.sh",
                    "tags": ["devctl", "unittest"],
                },
                root=root,
                promote=True,
            )
            pb_id = promoted["promoted_playbook_id"]
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "M_VERIFY",
                            "priority": 10,
                            "repo": "~/repo-norn14",
                            "title": "Run devctl unittest cleanly",
                            "status": "PENDING",
                            "model": "helium",
                        }
                    ],
                },
            )
            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"

            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            pb_vp = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"][0]
            self.assertEqual(pb_vp["id"], pb_id)
            self.assertEqual(pb_vp["hits"], 1)
            self.assertEqual(pb_vp["helped"], 0)

            res_done = cmd_mission(
                store,
                "done",
                {"id": "M_VERIFY", "verified": True, "notes": "critic PASS"},
                client_factory=factory,
            )
            self.assertEqual(res_done["status"], "DONE")
            pb_done = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"][0]
            self.assertEqual(pb_done["helped"], 1)

    def test_external_infra_halts_exempt_from_penalty_and_promotion(self):
        for reason in ("captcha_challenge", "auth_required", "bridge_ws_disconnected"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                self.assertTrue(is_external_infra_halt(reason))
                store, state, factory = _setup_sandbox_root(
                    root,
                    {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
                )
                promoted = record_episode(
                    {
                        "kind": "policy_deny",
                        "repo": "~/repo-halt",
                        "summary": "POLICY_DECISION_DENY on && verify-harness.sh",
                        "tags": ["devctl", "unittest"],
                    },
                    root=root,
                    promote=True,
                )
                pb_id = promoted["promoted_playbook_id"]
                write_json_atomic(
                    root / "missions.json",
                    {
                        "config": {"enabled": True},
                        "missions": [
                            {
                                "id": "M_HALT",
                                "priority": 10,
                                "repo": "~/repo-halt",
                                "title": "Run devctl unittest",
                                "status": "PENDING",
                                "model": "helium",
                                "max_attempts": 1,
                            }
                        ],
                    },
                )
                first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
                tid = first["dispatched"][0]["task_id"]
                lid = store.get_task(tid)["lease_id"]
                pb_mid = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"]
                self.assertEqual(pb_mid[0]["hits"], 1)

                state["leases"]["pro"][lid]["status"] = "HALTED"
                state["leases"]["pro"][lid]["halt_reason"] = reason
                dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)

                pb_after = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"]
                self.assertEqual(len(pb_after), 1)
                self.assertEqual(pb_after[0]["id"], pb_id)
                self.assertEqual(pb_after[0]["hits"], 0)
                self.assertEqual(pb_after[0]["helped"], 0)

                episodes = [
                    json.loads(line)
                    for line in (memory_dir_path(root) / EPISODES_FILE).read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                halt_eps = [e for e in episodes if e.get("mission_id") == "M_HALT"]
                self.assertEqual(len(halt_eps), 1)
                self.assertTrue(halt_eps[0].get("external_infra_halt"))

    def test_pruned_playbook_never_auto_reactivates_on_recurrence(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mstore = MemoryStore(root=root)
            ev = {
                "kind": "task_failure",
                "repo": "~/repo-prune",
                "summary": "Quill multiline insertText dropped newlines in content_lease",
                "tags": ["quill", "prompt"],
            }
            first = mstore.record_episode(ev, promote=True)
            pb_id = first["promoted_playbook_id"]
            doc = mstore.load_playbooks()
            doc["playbooks"][0]["hits"] = 6
            doc["playbooks"][0]["helped"] = 0
            write_json_atomic(mstore.playbooks_path, doc)

            pruned = mstore.prune()
            self.assertEqual(pruned["pruned_ids"], [pb_id])
            pb_pruned = mstore.load_playbooks()["playbooks"][0]
            self.assertFalse(pb_pruned["active"])
            self.assertIn("low_help_rate", pb_pruned["pruned_reason"])

            # Recurrence must increment recurrence but MUST NOT reactivate active=True or clear pruned_reason.
            again = mstore.record_episode(ev, promote=True)
            self.assertEqual(again["promoted_playbook_id"], pb_id)
            self.assertFalse(again["created"])
            pb_after = mstore.load_playbooks()["playbooks"][0]
            self.assertFalse(pb_after["active"])
            self.assertEqual(pb_after["recurrence"], 2)
            self.assertIn("low_help_rate", pb_after["pruned_reason"])

    def test_l3_rolling_24h_budget_never_disables_and_separates_batch_from_reactive(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            base_ts = 1_800_000_000.0
            missions = [{"id": f"USR-{i}", "status": "DONE", "attempts": 1} for i in range(1, 25)]
            write_json_atomic(root / "missions.json", {"missions": missions})
            write_json_atomic(
                root / META_STATE_FILE,
                {
                    "enabled": True,
                    "max_runs": 2,
                    "max_batch_runs_24h": 2,
                    "max_reactive_runs_24h": 1,
                    "runs_completed": 25,
                    "last_l3_user_done_count": 0,
                    "reactive_cooldown_sec": 0,
                },
            )
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)

            # Batch run 1 succeeds even though lifetime runs_completed (25) > max_runs (2)
            r1 = run_trajectory_audit(store, opts={"batch_size": 10, "now_ts": base_ts}, client_factory=cf)
            self.assertTrue(r1["triggered"])
            st1 = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertTrue(st1["enabled"])
            self.assertEqual(len(st1["batch_run_timestamps"]), 1)

            # Add 10 more user missions -> batch run 2 succeeds
            missions.extend({"id": f"USR-{i}", "status": "DONE", "attempts": 1} for i in range(25, 35))
            write_json_atomic(root / "missions.json", {"missions": missions})
            r2 = run_trajectory_audit(store, opts={"batch_size": 10, "now_ts": base_ts + 600}, client_factory=cf)
            self.assertTrue(r2["triggered"])
            st2 = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertTrue(st2["enabled"])
            self.assertEqual(len(st2["batch_run_timestamps"]), 2)

            # Add 10 more user missions -> batch run 3 hits 24h rolling cap (enabled stays True)
            missions.extend({"id": f"USR-{i}", "status": "DONE", "attempts": 1} for i in range(35, 45))
            write_json_atomic(root / "missions.json", {"missions": missions})
            r3 = run_trajectory_audit(store, opts={"batch_size": 10, "now_ts": base_ts + 1200}, client_factory=cf)
            self.assertTrue(r3["skipped"])
            self.assertEqual(r3["reason"], "rolling_24h_budget_exhausted")
            st3 = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertTrue(st3["enabled"])

            # Reactive trigger has its own separate 24h budget and still fires even when batch budget is full
            with mock.patch("task.meta_audit.time.time", return_value=base_ts + 1800):
                reac1 = maybe_trigger_reactive_meta_audit(
                    store,
                    {"skipped": True, "reason": "all_missions_repo_blocked"},
                    [],
                    client_factory=cf,
                )
            self.assertTrue(reac1["triggered"])
            st_reac = json.loads((root / META_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(len(st_reac["reactive_run_timestamps"]), 1)
            self.assertEqual(len(st_reac["batch_run_timestamps"]), 2)
            self.assertEqual(st_reac["last_l3_user_done_count"], 34)

            # Second reactive trigger in same 24h window hits reactive_24h_budget_exhausted
            with mock.patch("task.meta_audit.time.time", return_value=base_ts + 2400):
                reac2 = maybe_trigger_reactive_meta_audit(
                    store,
                    {"skipped": True, "reason": "all_missions_repo_blocked"},
                    [],
                    client_factory=cf,
                )
            self.assertTrue(reac2["skipped"])
            self.assertEqual(reac2["reason"], "reactive_24h_budget_exhausted")

            # After 24h rolling window expires, batch L3 fires again automatically
            r4 = run_trajectory_audit(
                store,
                opts={"batch_size": 10, "now_ts": base_ts + L3_ROLLING_WINDOW_SEC + 1000},
                client_factory=cf,
            )
            self.assertTrue(r4["triggered"])

    def test_capped_self_infra_enriches_matching_pending_card_with_l3_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "USR-1",
                            "status": "PENDING",
                            "priority": 10,
                            "repo": "~/projects/app",
                            "title": "User feature",
                        },
                        {
                            "id": "META-10",
                            "status": "PENDING",
                            "priority": 25,
                            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                            "title": "Reduce dispatcher lease churn",
                            "objective": "Optimize lease_gc and patrol wake latency",
                        },
                    ],
                },
            )
            # Matching PENDING infra card is enriched via dedup (without relying on a 20% cap)
            res = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "META-11",
                    "priority": 30,
                    "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                    "title": "Lease churn spike in patrol",
                    "objective": "Observed 14 stale lease reaps during patrol ticks",
                },
                now_iso="2026-12-27T10:00:00Z",
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res.get("capped", False))
            self.assertEqual(res["action"], "enriched")
            self.assertEqual(res["enriched_mission_id"], "META-10")
            self.assertEqual(res["l3_evidence_count"], 1)

            # Duplicate finding is deduplicated
            dup = enqueue_or_enrich_infra_finding(
                root,
                {
                    "id": "META-11",
                    "priority": 30,
                    "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                    "title": "Lease churn spike in patrol",
                    "objective": "Observed 14 stale lease reaps during patrol ticks",
                },
                now_iso="2026-12-27T10:05:00Z",
            )
            self.assertTrue(dup["deduped"])
            self.assertEqual(dup["l3_evidence_count"], 1)

            doc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            meta10 = next(m for m in doc["missions"] if m["id"] == "META-10")
            self.assertEqual(len(meta10["l3_evidence"]), 1)
            self.assertIn("14 stale lease reaps", meta10["l3_evidence"][0]["note"])

            # Non-matching infra finding enqueues cleanly even with 0 user missions in queue
            solo_root = pathlib.Path(td) / "solo_state"
            solo_root.mkdir(parents=True)
            solo = enqueue_or_enrich_infra_finding(
                solo_root,
                {
                    "id": "META-12",
                    "priority": 25,
                    "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                    "title": "Add telemetry regression check",
                    "objective": "Verify telemetry schema stability",
                },
                now_iso="2026-12-27T10:10:00Z",
            )
            self.assertTrue(solo["ok"])
            self.assertEqual(solo["action"], "enqueued")
            self.assertEqual(solo["id"], "META-12")

    def test_post_merge_efficacy_delta_records_baseline_and_evaluates_after_2h(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            t0 = 1_800_000_000.0
            audit_path = root / "devd_audit.jsonl"

            # Pre-merge: 50% devd error rate, 2 wakes, 0.67 demand_idle_ratio
            audit_path.write_text(
                "\n".join([
                    json.dumps({"record_kind": "exec", "decision": "POLICY_DECISION_DENY", "exit_code": 1}),
                    json.dumps({"record_kind": "tool", "tool": "read_file", "exit_code": 0}),
                ]) + "\n",
                encoding="utf-8",
            )
            write_json_atomic(root / "dispatcher_state.json", {"last_wake_ts": {"w1": int(t0 - 100), "w2": int(t0 - 50)}})
            (root / "patrol_log.jsonl").write_text(
                "\n".join([
                    json.dumps({"ts": _iso_at(t0 - 300), "runnable_demand": 1, "active_tasks": []}),
                    json.dumps({"ts": _iso_at(t0 - 200), "runnable_demand": 1, "active_tasks": []}),
                    json.dumps({"ts": _iso_at(t0 - 100), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            write_json_atomic(root / "missions.json", {"missions": [{"id": f"USR-{i}", "status": "DONE", "attempts": 1} for i in range(1, 11)]})

            baseline = record_pre_merge_baseline(
                root,
                "NORN-14",
                integrated_sha="abc1234",
                opts={"now_ts": t0, "devd_audit_path": audit_path},
            )
            self.assertEqual(baseline["verdict"], "PENDING")
            self.assertEqual(baseline["pre_merge"]["devd_error_rate"], 0.5)
            self.assertEqual(baseline["pre_merge"]["wake_count"], 2)
            self.assertEqual(baseline["pre_merge"]["demand_idle_ratio"], 0.67)

            # Before 2h elapsed: stays PENDING
            early = evaluate_post_merge_efficacy(root, now_ts=t0 + 3600, devd_audit_path=audit_path)
            self.assertEqual(early["evaluated"], [])
            self.assertEqual(early["pending_count"], 1)

            # Post-merge at t0 + 2h: 0% error rate, 0 wakes, 0.0 demand_idle_ratio
            t2 = t0 + EFFICACY_VERIFY_DELAY_SEC
            audit_path.write_text(
                json.dumps({"record_kind": "tool", "tool": "read_file", "exit_code": 0}) + "\n",
                encoding="utf-8",
            )
            (root / "patrol_log.jsonl").write_text(
                "\n".join([
                    json.dumps({"ts": _iso_at(t2 - 300), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]}),
                    json.dumps({"ts": _iso_at(t2 - 200), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]}),
                    json.dumps({"ts": _iso_at(t2 - 100), "runnable_demand": 1, "active_tasks": [{"status": "RUNNING"}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            l3 = run_trajectory_audit(store, opts={"now_ts": t2, "devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(l3["triggered"])
            self.assertEqual(l3["efficacy"]["improved_count"], 1)
            self.assertEqual(l3["efficacy"]["pending_count"], 0)
            ev = l3["efficacy"]["evaluated"][0]
            self.assertEqual(ev["verdict"], "IMPROVED")
            self.assertEqual(ev["delta"]["devd_error_rate_delta"], -0.5)
            self.assertEqual(ev["delta"]["wake_count_delta"], -2)
            self.assertEqual(ev["delta"]["demand_idle_ratio_delta"], -0.67)
            self.assertIn("EFFICACY_2H: evaluated=1 improved=1", stubs["pro"].created[0][1])

    def test_patrol_auto_syncs_newer_skills_bundle_to_idle_healthy_sandboxes_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            mirror = root / "skills-mirror"
            (mirror / "devctl").mkdir(parents=True)
            (mirror / "devctl" / "SKILL.md").write_text("---\nname: devctl\n---\n# v1\n", encoding="utf-8")
            packed = pack_skills_bundle(mirror)
            self.assertTrue(packed["bundle_sha256"])

            snaps = [
                {"name": "pro", "running": True, "auth_state": "OK", "active_leases": 0},
                {"name": "pro01", "running": True, "auth_state": "OK", "active_leases": 1},
                {"name": "ultra", "running": True, "auth_state": "OK", "active_leases": 0, "stop_reason": "captcha_challenge"},
                {"name": "main", "running": False, "auth_state": "UNKNOWN", "active_leases": 0},
            ]
            spawned = []
            task_status = {"t_sync1": "RUNNING"}

            def _fake_new(s, opts, client_factory=None):
                spawned.append(opts)
                return {"ok": True, "task_id": f"t_sync{len(spawned)}", "account": opts["account"]}

            def _fake_read(s, tid, full=False, client_factory=None):
                return {"task_id": tid, "lease_status": task_status.get(tid, "RUNNING")}

            with (
                mock.patch("task.skills_sync.cmd_new", side_effect=_fake_new),
                mock.patch("task.skills_sync.cmd_read", side_effect=_fake_read),
            ):
                # Tick 1: only healthy idle unchallenged `pro` triggers
                r1 = auto_sync_idle_sandboxes(store, snaps, opts={"sync_local": False})
                self.assertEqual([t["account"] for t in r1["triggered"]], ["pro"])
                self.assertEqual(spawned[0]["role"], "sync_skills")
                self.assertEqual(spawned[0]["files"], [packed["bundle_path"]])
                reasons = {s["account"]: s["reason"] for s in r1["skipped_accounts"]}
                self.assertEqual(reasons["pro01"], "busy")
                self.assertEqual(reasons["ultra"], "challenged")
                self.assertEqual(reasons["main"], "offline_or_unauth")

                # Tick 2 while still running: no duplicate spawn
                r2 = auto_sync_idle_sandboxes(store, snaps, opts={"sync_local": False})
                self.assertEqual(r2["triggered"], [])
                reasons2 = {s["account"]: s["reason"] for s in r2["skipped_accounts"]}
                self.assertEqual(reasons2["pro"], "sync_in_flight")

                # Tick 3 after TURN_COMPLETED: reconciles synced digest and marks up_to_date
                task_status["t_sync1"] = "TURN_COMPLETED"
                r3 = auto_sync_idle_sandboxes(store, snaps, opts={"sync_local": False})
                self.assertEqual(len(r3["completed"]), 1)
                self.assertEqual(r3["completed"][0]["account"], "pro")
                self.assertEqual(r3["triggered"], [])
                st = json.loads((root / SKILLS_SYNC_STATE_FILE).read_text(encoding="utf-8"))
                self.assertEqual(st["accounts"]["pro"]["synced_sha256"], packed["bundle_sha256"])

                # Update bundle -> newer digest triggers push again
                (mirror / "devctl" / "SKILL.md").write_text("---\nname: devctl\n---\n# v2\n", encoding="utf-8")
                packed2 = pack_skills_bundle(mirror)
                self.assertNotEqual(packed2["bundle_sha256"], packed["bundle_sha256"])
                r4 = auto_sync_idle_sandboxes(store, snaps, opts={"sync_local": False})
                self.assertEqual([t["account"] for t in r4["triggered"]], ["pro"])
                self.assertEqual(r4["triggered"][0]["bundle_sha256"], packed2["bundle_sha256"])

            # Verify cmd_patrol wires skills_sync into patrol output
            _setup_accounts(root, names=("pro",))
            stubs = {"pro": _AcctStub("pro")}
            pat = cmd_patrol(store, opts={"idle": "2h", "skills_sync_opts": {"dry_run": True}}, client_factory=_FakeClient(stubs))
            self.assertIn("skills_sync", pat)
            self.assertTrue(pat["skills_sync"]["ok"])


if __name__ == "__main__":
    unittest.main()
