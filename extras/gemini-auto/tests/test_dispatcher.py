import importlib.machinery
import importlib.util
import io
import json
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from account_ctx import add_account
from task.dag_kernel import WakeTrigger
from tests.benchmark_adr009 import run_benchmark
from task.dispatcher import (
    DISPATCHER_STATE_FILE,
    DispatcherConfig,
    LeaseEventWatcher,
    cmd_dispatch,
    dispatch_once,
    run_event_loop,
)
from task.memory import EPISODES_FILE, PLAYBOOKS_FILE, memory_dir_path, record_episode
from task.meta_audit import cmd_meta_audit
from task.patrol import cmd_patrol
from task.store import TaskError, TaskStore, write_json_atomic

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_gtask_module():
    loader = importlib.machinery.SourceFileLoader("gtask_cli_mod", str(ROOT / "gtask"))
    spec = importlib.util.spec_from_loader("gtask_cli_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeLeaseClient:
    """In-memory UnixLeaseClient double for deterministic dispatcher integration tests."""

    def __init__(self, sock_path, state: dict):
        self.sock_path = pathlib.Path(sock_path)
        self.acct = self.sock_path.parent.parent.name
        self.state = state

    def health(self):
        info = self.state["accounts"].get(self.acct, {})
        if not info.get("running", True):
            return 503, {"ok": False, "error": {"code": "ERR_SUPERVISOR_OFFLINE"}}
        return 200, {
            "ok": True,
            "auth_state": info.get("auth_state", "OK"),
            "active_leases": len(self.state["leases"].get(self.acct, {})),
            "ext_version": "4.2.0",
        }

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model, prompt, *, title="", request_id="", idle_timeout_sec=None, files=None):
        self.state["seq"] += 1
        lid = f"lease_{self.acct}_{self.state['seq']}"
        rec = {
            "lease_id": lid,
            "account": self.acct,
            "model": model,
            "title": title,
            "prompt": prompt,
            "status": "RUNNING",
            "chat_url": f"https://gemini.google.com/app/{lid}",
            "turn_seq": 1,
        }
        self.state["leases"].setdefault(self.acct, {})[lid] = rec
        self.state["spawned"].append(rec)
        return 200, {"ok": True, "lease_id": lid, "chat_url": rec["chat_url"], "desired_title": title, "model": model}

    def get_lease(self, lease_id):
        rec = self.state["leases"].get(self.acct, {}).get(lease_id)
        if not rec:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND"}}
        return 200, {"ok": True, "lease": dict(rec)}

    def list_leases(self):
        return 200, {"ok": True, "leases": list(self.state["leases"].get(self.acct, {}).values())}

    def release_lease(self, lease_id):
        removed = self.state["leases"].get(self.acct, {}).pop(lease_id, None)
        self.state["released"].append((self.acct, lease_id))
        if removed is None:
            return 404, {"ok": False}
        return 200, {"ok": True, "released": True}


def _setup_sandbox_root(tmp: pathlib.Path, accounts_cfg: dict) -> tuple:
    state = {"seq": 0, "accounts": accounts_cfg, "leases": {}, "spawned": [], "released": []}
    for name, info in accounts_cfg.items():
        ctx = add_account(name, root=tmp)
        status_doc = {
            "running": info.get("running", True),
            "auth_state": info.get("auth_state", "OK"),
            "leases": [],
            "usage": info.get("usage", {"current_pct": 10, "weekly_pct": 20}),
        }
        write_json_atomic(ctx.status_file, status_doc)

    def _factory(sock_path):
        return _FakeLeaseClient(sock_path, state)

    return TaskStore(root=tmp), state, _factory


class LeaseEventWatcherTest(unittest.TestCase):
    def test_inotify_wakes_immediately_on_lease_state_file_write(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td) / "state"
            state_dir.mkdir(parents=True)
            with LeaseEventWatcher([state_dir]) as watcher:
                if not watcher.has_inotify:
                    self.skipTest("Linux inotify unavailable in this environment")

                def _touch():
                    time.sleep(0.04)
                    (state_dir / "status.json").write_text('{"status":"TURN_COMPLETED"}\n', encoding="utf-8")

                t = threading.Thread(target=_touch, daemon=True)
                t.start()
                t0 = time.monotonic()
                reason = watcher.wait_for_event(timeout_sec=5.0)
                elapsed = time.monotonic() - t0
                t.join(timeout=2.0)

            self.assertEqual(reason, "fs_event")
            self.assertLess(elapsed, 1.5)

    def test_notify_and_bounded_fallback_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            with LeaseEventWatcher([pathlib.Path(td)]) as watcher:
                t0 = time.monotonic()
                reason_to = watcher.wait_for_event(timeout_sec=0.05)
                dt_to = time.monotonic() - t0
                self.assertEqual(reason_to, "timeout")
                self.assertLess(dt_to, 0.5)

                def _wake():
                    time.sleep(0.03)
                    watcher.notify()

                t = threading.Thread(target=_wake, daemon=True)
                t.start()
                t1 = time.monotonic()
                reason_n = watcher.wait_for_event(timeout_sec=5.0)
                dt_n = time.monotonic() - t1
                t.join(timeout=2.0)
                self.assertEqual(reason_n, "notify")
                self.assertLess(dt_n, 1.5)

    def test_event_loop_reacts_to_transition_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": []})
            watcher = LeaseEventWatcher([root])

            def _trigger():
                time.sleep(0.04)
                watcher.notify()
                time.sleep(0.04)
                watcher.stop()

            t = threading.Thread(target=_trigger, daemon=True)
            t.start()
            res = run_event_loop(
                store,
                cfg=DispatcherConfig(fallback_timeout_sec=2.0),
                watcher=watcher,
                client_factory=factory,
                max_cycles=5,
            )
            t.join(timeout=2.0)
            watcher.close()

            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["cycles"], 2)
            self.assertGreaterEqual(res["event_wakeups"], 1)
            self.assertEqual(res["scheduling_llm_turns"], 0)


class DeterministicDispatchAndConcurrencyTest(unittest.TestCase):
    def test_maintains_3_concurrent_non_conflicting_workers_with_zero_llm_overhead(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {
                    "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 25}},
                    "pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 5}},
                },
            )
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M1", "priority": 10, "repo": "~/repo-a", "lock_scope": "arch-02", "status": "PENDING", "model": "neon"},
                    {"id": "M2", "priority": 12, "repo": "~/repo-a", "lock_scope": "meta-03", "status": "PENDING", "model": "neon"},
                    {"id": "M3", "priority": 14, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},  # whole-repo conflicts with M1/M2
                    {"id": "M4", "priority": 16, "repo": "~/repo-b", "status": "PENDING", "model": "neon"},
                    {"id": "M5", "priority": 5, "repo": "~/repo-c", "depends_on": ["M1"], "status": "PENDING", "model": "neon"},
                ],
            }
            write_json_atomic(root / "missions.json", missions_doc)

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=3), client_factory=factory)

            self.assertTrue(res["ok"])
            self.assertEqual(res["scheduling_llm_turns"], 0)
            self.assertEqual([d["mission_id"] for d in res["dispatched"]], ["M1", "M2", "M4"])
            self.assertEqual(res["projected_concurrency"], 3)
            self.assertEqual(res["wakes_dispatched"], [])
            skip_map = {s["mission_id"]: s["reason"] for s in res["plan"]["skipped"]}
            self.assertEqual(skip_map["M3"], "lock_conflict")
            self.assertEqual(skip_map["M5"], "waiting_dependency")
            accounts_used = {d["account"] for d in res["dispatched"]}
            self.assertEqual(accounts_used, {"pro", "pro01"})

            persisted = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in persisted["missions"]}
            self.assertEqual(by_id["M1"]["status"], "IN_PROGRESS")
            self.assertEqual(by_id["M3"]["status"], "PENDING")
            self.assertTrue((root / DISPATCHER_STATE_FILE).is_file())

    def test_no_downshift_under_pressure_and_pacing_in_dispatch_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 68, "current_reset": "in 180m", "weekly_pct": 40}}},
            )
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M_FIRST", "priority": 10, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                    {"id": "M_SECOND", "priority": 20, "repo": "~/repo-b", "status": "PENDING", "model": "neon"},
                ],
            }
            write_json_atomic(root / "missions.json", missions_doc)

            status_res = cmd_dispatch(store, action="status", opts={"target_concurrency": 2}, client_factory=factory)
            self.assertEqual(status_res["pacing"]["state"], "paced")
            self.assertEqual(status_res["pacing"]["effective_concurrency"], 1)
            self.assertEqual(status_res["accounts"][0]["projected_5h_pct"], 68.0)
            self.assertIsNotNone(status_res["accounts"][0]["mins_to_5h_reset"])

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual(len(res["dispatched"]), 1)
            self.assertEqual(res["dispatched"][0]["mission_id"], "M_FIRST")
            self.assertEqual(res["dispatched"][0]["model"], "neon")
            self.assertFalse(res["dispatched"][0]["downshifted"])
            skip_map = {s["mission_id"]: s["reason"] for s in res["plan"]["skipped"]}
            self.assertEqual(skip_map["M_SECOND"], "concurrency_cap_reached")

    def test_deferred_quota_wait_post_refresh_and_patrol_surfacing(self):
        from task.patrol import cmd_patrol

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 96, "current_reset": "in 25m", "weekly_pct": 40}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_WAIT", "priority": 10, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                    ],
                },
            )

            deferred = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual(deferred["dispatched"], [])
            self.assertEqual(deferred["pacing"]["state"], "deferred")
            self.assertEqual(deferred["plan"]["skipped"][0]["reason"], "DEFERRED_QUOTA_WAIT")
            self.assertTrue(deferred["plan"]["skipped"][0]["next_refresh_at"].endswith("Z"))

            pat = cmd_patrol(store, opts={"supervise": False}, client_factory=factory)
            self.assertEqual(pat["pacing"]["state"], "deferred")
            self.assertEqual(pat["accounts"][0]["projected_5h_pct"], 96.0)
            self.assertIsNotNone(pat["accounts"][0]["mins_to_5h_reset"])
            self.assertEqual(pat["routing_deferrals"][0]["reason"], "DEFERRED_QUOTA_WAIT")

            # After 5h window refreshes to 0%, dispatch immediately succeeds with fixed neon model
            write_json_atomic(
                root / "accounts" / "pro" / "state" / "status.json",
                {"running": True, "auth_state": "OK", "usage": {"current_pct": 0, "current_reset": "in 295m", "weekly_pct": 40}},
            )
            resumed = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual(len(resumed["dispatched"]), 1)
            self.assertEqual(resumed["dispatched"][0]["mission_id"], "M_WAIT")
            self.assertEqual(resumed["dispatched"][0]["model"], "neon")
            self.assertFalse(resumed["dispatched"][0]["downshifted"])

    def test_reconcile_completed_lease_releases_slot_wakes_verifier_and_backfills(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 15, "weekly_pct": 20}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M1", "priority": 10, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                        {"id": "M2", "priority": 20, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                    ],
                },
            )
            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual([d["mission_id"] for d in first["dispatched"]], ["M1"])
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"

            second = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual(len(second["transitions"]), 1)
            self.assertEqual(second["transitions"][0]["to"], "VERIFY_PENDING")
            self.assertIn(("pro", lid), state["released"])
            self.assertEqual([d["mission_id"] for d in second["dispatched"]], ["M2"])
            self.assertEqual([w["trigger"] for w in second["wakes_dispatched"]], [WakeTrigger.ANTI_LAZINESS_VERIFICATION.value])


class StrictFourWakeTriggersTest(unittest.TestCase):
    def test_wakes_strictly_on_exact_four_adr009_triggers_with_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {
                    "pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 20}},
                    "pro01": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}},
                },
            )
            write_json_atomic(
                root / "patrol_status.json",
                {"efficiency": {"samples": 12, "avg_concurrency": 0.91, "idle_ratio": 0.59, "efficiency_alert": True}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "EPIC-1", "priority": 10, "repo": "~/r1", "status": "PENDING", "needs_decomposition": True},
                        {"id": "DONE-1", "priority": 15, "repo": "~/r2", "status": "VERIFY_PENDING"},
                        {"id": "DEAD-1", "priority": 20, "repo": "~/r3", "status": "HALTED"},
                    ],
                },
            )

            first = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300), client_factory=factory)
            wakes_by_trig = {w["trigger"]: w for w in first["wakes_dispatched"]}
            self.assertEqual(set(wakes_by_trig.keys()), {t.value for t in WakeTrigger})
            self.assertEqual(wakes_by_trig["dag_decomposition"]["model"], "neon")
            self.assertEqual(wakes_by_trig["anti_laziness_verification"]["model"], "neon")
            self.assertEqual(wakes_by_trig["deadlock_exception"]["model"], "neon")
            self.assertEqual(wakes_by_trig["paradigm_rfc_reflection"]["model"], "helium")
            self.assertTrue(all(w.get("task_id") for w in wakes_by_trig.values()))

            # Second immediate call deduplicates via wake cooldown (zero extra LLM brain wakes)
            second = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300), client_factory=factory)
            self.assertTrue(all(w.get("skipped") and w.get("reason") == "wake_cooldown" for w in second["wakes_dispatched"]))

            # Forced call overrides cooldown
            forced = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300, force=True), client_factory=factory)
            self.assertTrue(all(not w.get("skipped") for w in forced["wakes_dispatched"]))


class BenchmarkAndCliHookTest(unittest.TestCase):
    def test_before_vs_after_benchmark_proves_adr009_gains(self):
        res = run_benchmark(target_concurrency=3)
        self.assertTrue(res["ok"])
        before = res["before_commander_polling"]
        after = res["after_hybrid_dispatcher"]
        comp = res["comparison"]

        self.assertEqual(before["missions_done"], res["workload_size"])
        self.assertEqual(after["missions_done"], res["workload_size"])
        self.assertLess(before["avg_concurrency"], 1.5)
        self.assertTrue(before["efficiency_alert"])

        self.assertGreaterEqual(after["avg_concurrency"], 2.0)
        self.assertLessEqual(after["idle_ratio"], 0.25)
        self.assertEqual(after["scheduling_llm_turns"], 0)
        self.assertGreater(before["scheduling_llm_turns"], 0)
        self.assertLess(after["llm_turns_per_done"], before["llm_turns_per_done"])
        self.assertLess(after["mean_dispatch_latency_sec"], 5.0)
        self.assertFalse(after["efficiency_alert"])
        self.assertTrue(comp["adr009_targets_met"])

    def test_gtask_cli_dispatch_subcommand_hook(self):
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(root=pathlib.Path(td))
            with self.assertRaises(TaskError) as ctx:
                cmd_dispatch(store, action="benchmark")
            self.assertEqual(ctx.exception.code, "ERR_INVALID_ARGS")
            with self.assertRaises(TaskError) as ctx2:
                cmd_dispatch(store, action="invalid_action")
            self.assertEqual(ctx2.exception.code, "ERR_INVALID_ARGS")
            res = cmd_dispatch(store, action="status")
            self.assertEqual(res["action"], "status")


class MemoryWiringAndConvergenceTest(unittest.TestCase):
    def test_dispatch_injects_memory_block_and_records_hits(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            promoted = record_episode(
                {
                    "kind": "policy_deny",
                    "repo": "~/repo-mem",
                    "summary": "POLICY_DECISION_DENY on && verify-harness.sh",
                    "detail": "Run single atomic devctl unittest commands without && chains.",
                    "tags": ["devctl", "unittest", "policy"],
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
                            "id": "M_MEM",
                            "priority": 10,
                            "repo": "~/repo-mem",
                            "title": "Run devctl unittest convergence",
                            "prompt": "Verify policy and unittest gates via devctl.",
                            "status": "PENDING",
                            "model": "neon",
                        }
                    ],
                },
            )

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(res["dispatched"]), 1)
            self.assertEqual(res["dispatched"][0]["memory_playbook_ids"], [pb_id])
            spawned_prompt = state["spawned"][0]["prompt"]
            self.assertIn("[Memory Top-1]", spawned_prompt)
            self.assertIn("Zero-Deny Atomic devctl Commands", spawned_prompt)

            persisted = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            m_rec = persisted["missions"][0]
            self.assertEqual(m_rec["memory_playbook_ids"], [pb_id])
            self.assertFalse(m_rec["memory_outcome_recorded"])

            pb_doc = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(pb_doc["playbooks"][0]["hits"], 1)

    def test_completion_and_external_done_record_helped_idempotently(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            promoted = record_episode(
                {
                    "kind": "task_failure",
                    "repo": "~/repo-ok",
                    "summary": "Quill multiline insertText dropped newlines in content_lease",
                    "detail": "Use paragraph nodes for multiline prompts.",
                    "tags": ["quill", "prompt"],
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
                            "id": "M_OK",
                            "priority": 10,
                            "repo": "~/repo-ok",
                            "title": "Fix quill prompt",
                            "status": "PENDING",
                            "model": "neon",
                        },
                        {
                            "id": "M_EXT_DONE",
                            "priority": 20,
                            "repo": "~/repo-ok",
                            "title": "Already externally done",
                            "status": "DONE",
                            "memory_playbook_ids": [pb_id],
                            "memory_outcome_recorded": False,
                        },
                    ],
                },
            )

            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"

            # M_EXT_DONE was already recorded on first tick (helped == 1).
            pb_after_first = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(pb_after_first["playbooks"][0]["helped"], 1)

            # Second tick reconciles M_OK -> VERIFY_PENDING and MUST defer helped=True until verified DONE.
            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            pb_after_second = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(pb_after_second["playbooks"][0]["helped"], 1)

            # Transition M_OK to verified DONE; next tick credits helped once (helped == 2).
            mdoc = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            for item in mdoc["missions"]:
                if item.get("id") == "M_OK":
                    item["status"] = "DONE"
                    item["verified"] = True
            write_json_atomic(root / "missions.json", mdoc)

            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            pb_after_third = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(pb_after_third["playbooks"][0]["helped"], 2)

            # Fourth tick must not double-count.
            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            pb_after_fourth = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertEqual(pb_after_fourth["playbooks"][0]["helped"], 2)

    def test_failure_records_episode_and_distills_avoidance_playbook(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "M_FAIL",
                            "priority": 10,
                            "repo": "~/repo-fail",
                            "title": "Trigger policy deny failure",
                            "status": "PENDING",
                            "model": "neon",
                            "max_attempts": 1,
                        }
                    ],
                },
            )

            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "HALTED"
            state["leases"]["pro"][lid]["halt_reason"] = "POLICY_DECISION_DENY on && verify-harness.sh"

            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)

            ep_path = memory_dir_path(root) / EPISODES_FILE
            self.assertTrue(ep_path.is_file())
            episodes = [json.loads(line) for line in ep_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e.get("mission_id") == "M_FAIL" for e in episodes))

            pb_doc = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(pb_doc["playbooks"]), 1)
            self.assertTrue(any(p.get("active") for p in pb_doc["playbooks"]))

    def test_patrol_and_meta_audit_run_memory_maintenance_and_surface_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            record_episode(
                {
                    "kind": "policy_deny",
                    "repo": "*",
                    "summary": "POLICY_DECISION_DENY on && verify-harness.sh",
                    "tags": ["unittest"],
                },
                root=root,
                promote=True,
            )
            stale_promoted = record_episode(
                {
                    "kind": "task_failure",
                    "repo": "*",
                    "summary": "Quill multiline insertText dropped newlines",
                    "tags": ["stale"],
                },
                root=root,
                promote=True,
            )
            stale_pb_id = stale_promoted["promoted_playbook_id"]
            pb_path = memory_dir_path(root) / PLAYBOOKS_FILE
            pb_doc = json.loads(pb_path.read_text(encoding="utf-8"))
            for item in pb_doc["playbooks"]:
                if item["id"] == stale_pb_id:
                    item["hits"] = 6
                    item["helped"] = 0
            write_json_atomic(pb_path, pb_doc)

            patrol_res = cmd_patrol(store, opts={"supervise": False}, client_factory=factory)
            self.assertIn(stale_pb_id, patrol_res["memory"]["pruned_ids"])
            self.assertEqual(patrol_res["memory"]["playbooks_active"], 1)
            status_doc = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status_doc["memory"]["playbooks_active"], 1)

            audit_res = cmd_meta_audit(store, force=True, client_factory=factory)
            self.assertEqual(audit_res["memory"]["playbooks_active"], 1)
            self.assertIn("memory_maintenance", audit_res)
            self.assertTrue(any("MEMORY_3TIER" in s.get("prompt", "") for s in state["spawned"]))

    def test_cmd_dispatch_status_is_strictly_read_only_even_with_dry_run_false(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            missions_path = root / "missions.json"
            missions_doc = {
                "config": {"enabled": True},
                "missions": [
                    {
                        "id": "DDZ-03",
                        "priority": 10,
                        "repo": "~/repo-ddz",
                        "title": "Settling mission must not transition on status",
                        "status": "IN_PROGRESS",
                        "last_task_id": "t_missing",
                        "attempts": 1,
                        "max_attempts": 3,
                    },
                    {
                        "id": "W3-99",
                        "priority": 20,
                        "repo": "~/repo-other",
                        "title": "Pending mission must not spawn on status",
                        "status": "PENDING",
                        "model": "helium",
                    },
                ],
            }
            write_json_atomic(missions_path, missions_doc)
            before_bytes = missions_path.read_bytes()

            res = cmd_dispatch(store, action="status", opts={"dry_run": False}, client_factory=factory)

            self.assertEqual(res["action"], "status")
            self.assertTrue(res["dry_run"])
            self.assertEqual(state["spawned"], [])
            self.assertEqual(state["released"], [])
            self.assertEqual(missions_path.read_bytes(), before_bytes)
            self.assertFalse((root / DISPATCHER_STATE_FILE).exists())
            self.assertFalse((root / ".missions.lock").exists())

    def test_gtask_cli_dispatch_status_never_overrides_dry_run_or_mutates_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            missions_path = root / "missions.json"
            write_json_atomic(
                missions_path,
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "DDZ-03",
                            "priority": 10,
                            "repo": "~/repo-ddz",
                            "title": "Pending mission must stay untouched",
                            "status": "PENDING",
                            "model": "helium",
                        }
                    ],
                },
            )
            before_bytes = missions_path.read_bytes()
            captured_opts = []
            gtask_mod = _load_gtask_module()

            def _wrapped_cmd_dispatch(s, action="status", opts=None):
                captured_opts.append(dict(opts or {}))
                return cmd_dispatch(s, action=action, opts=opts, client_factory=factory)

            buf = io.StringIO()
            with mock.patch.object(gtask_mod, "TaskStore", return_value=store), mock.patch.object(
                gtask_mod, "cmd_dispatch", side_effect=_wrapped_cmd_dispatch
            ), mock.patch("sys.stdout", buf):
                rc = gtask_mod.main(["dispatch", "status", "--json"])

            self.assertEqual(rc, 0)
            self.assertEqual(len(captured_opts), 1)
            self.assertNotIn("dry_run", captured_opts[0])
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["action"], "status")
            self.assertTrue(payload["dry_run"])
            self.assertEqual(state["spawned"], [])
            self.assertEqual(missions_path.read_bytes(), before_bytes)
            self.assertFalse((root / DISPATCHER_STATE_FILE).exists())
            self.assertFalse((root / ".missions.lock").exists())


class VNextCompactionTest(unittest.TestCase):
    def test_archive_43_done_missions_shrinks_and_preserves_depends_on(self):
        from task.dag_kernel import mission_from_dict, resolve_ready_missions
        from task.mission import (
            DEFAULT_MISSIONS_ARCHIVE_FILE,
            DEFAULT_MISSIONS_FILE,
            _build_worker_prompt,
            build_done_id_stubs,
            write_missions_compacted,
        )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mpath = root / DEFAULT_MISSIONS_FILE
            done_cards = [
                {
                    "id": f"M-{i:02d}",
                    "priority": 10 + i,
                    "status": "DONE",
                    "repo": "~/repo-a",
                    "title": f"Completed mission {i}",
                    "objective": "x" * 2400,
                    "notes": "y" * 400,
                }
                for i in range(43)
            ]
            pending_card = {
                "id": "M-NEXT",
                "priority": 5,
                "status": "PENDING",
                "repo": "~/repo-a",
                "title": "Follow-up",
                "depends_on": ["M-00", "M-42"],
            }
            doc = {"config": {"enabled": True}, "missions": done_cards + [pending_card]}
            write_json_atomic(mpath, doc)
            before_size = mpath.stat().st_size
            self.assertGreater(before_size, 100 * 1024)

            archived = write_missions_compacted(mpath, doc)
            after_size = mpath.stat().st_size
            self.assertEqual(archived, 43)
            self.assertLess(after_size, 5 * 1024)
            self.assertTrue((root / DEFAULT_MISSIONS_ARCHIVE_FILE).is_file())

            reloaded = json.loads(mpath.read_text(encoding="utf-8"))
            all_nodes = [mission_from_dict(m) for m in reloaded["missions"]]
            all_nodes.extend(mission_from_dict(s) for s in build_done_id_stubs(reloaded))
            ready, skipped = resolve_ready_missions(all_nodes)
            self.assertEqual([n.id for n in ready], ["M-NEXT"])
            self.assertEqual(skipped, [])

            prompt = _build_worker_prompt(pending_card, root)
            self.assertIn("gtask mission done M-NEXT", prompt)
            self.assertIn("Contract:", prompt)
            self.assertIn("File-Spool", prompt)


class QuotaHitRequeueTest(unittest.TestCase):
    def test_quota_5h_hit_turn_completed_requeues_pending_without_critic(self):
        from task.quota import QuotaStore

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 15, "weekly_pct": 20}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_QUOTA", "priority": 10, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                    ],
                },
            )
            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual([d["mission_id"] for d in first["dispatched"]], ["M_QUOTA"])
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"
            state["leases"]["pro"][lid]["latest_response"] = "Try again later"

            second = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(second["transitions"]), 1)
            tr = second["transitions"][0]
            self.assertEqual(tr["from"], "IN_PROGRESS")
            self.assertEqual(tr["to"], "PENDING")
            self.assertEqual(tr["reopen_reason"], "quota_5h_hit")
            self.assertIn(("pro", lid), state["released"])
            self.assertEqual(second["wakes_dispatched"], [])

            quota_doc = json.loads((root / "quota_state.json").read_text(encoding="utf-8"))
            self.assertIn("pro:neon", quota_doc["cooldowns"])
            self.assertTrue(quota_doc["cooldowns"]["pro:neon"]["reason"].startswith("quota_5h:"))

            persisted = json.loads((root / "missions.json").read_text(encoding="utf-8"))
            m = persisted["missions"][0]
            self.assertEqual(m["status"], "PENDING")
            self.assertFalse(m["needs_verification"])
            self.assertEqual(m["reopen_reason"], "quota_5h_hit")

            # After cooldown clears, a normal completed turn still promotes to VERIFY_PENDING
            QuotaStore(root=root).clear_cooldown("pro", "neon")
            third = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual([d["mission_id"] for d in third["dispatched"]], ["M_QUOTA"])
            tid2 = third["dispatched"][0]["task_id"]
            lid2 = store.get_task(tid2)["lease_id"]
            state["leases"]["pro"][lid2]["status"] = "TURN_COMPLETED"
            state["leases"]["pro"][lid2]["latest_response"] = "All checks passed cleanly."

            fourth = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(fourth["transitions"][0]["to"], "VERIFY_PENDING")
            self.assertEqual([w["trigger"] for w in fourth["wakes_dispatched"]], [WakeTrigger.ANTI_LAZINESS_VERIFICATION.value])

    def test_quota_5h_hit_dry_run_skips_cooldown_and_release(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 15, "weekly_pct": 20}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {"id": "M_DRY", "priority": 10, "repo": "~/repo-a", "status": "PENDING", "model": "neon"},
                    ],
                },
            )
            first = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            tid = first["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            state["leases"]["pro"][lid]["status"] = "TURN_COMPLETED"
            state["leases"]["pro"][lid]["latest_response"] = "You have reached your usage limit. Try again later."

            second = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1, dry_run=True), client_factory=factory)
            self.assertEqual(second["transitions"][0]["to"], "PENDING")
            self.assertEqual(second["transitions"][0]["reopen_reason"], "quota_5h_hit")
            self.assertNotIn(("pro", lid), state["released"])
            quota_doc = json.loads((root / "quota_state.json").read_text(encoding="utf-8")) if (root / "quota_state.json").exists() else {"cooldowns": {}}
            self.assertEqual(quota_doc.get("cooldowns") or {}, {})


if __name__ == "__main__":
    unittest.main()
