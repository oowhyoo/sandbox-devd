import json
import pathlib
import subprocess
import tempfile
import unittest

from account_ctx import add_account
from task.blocker_routing import (
    HUMAN_AUTHORITY_BLOCKERS,
    _ACTION_HINTS,
    classify_human_authority_blocker,
    collect_needs_human_action,
    compute_blocker_fingerprint,
    compute_exception_fingerprint,
    is_human_authority_blocker,
)
from task.dag_kernel import AccountBudget, MissionNode, WakeTrigger, plan_dispatch
from task.meta_audit import _build_meta_prompt, _detect_reactive_trigger, _sentinel_reactive_trigger
from task.dispatcher import DISPATCHER_STATE_FILE, DispatcherConfig, dispatch_once
from task.exception_wake import collect_exception_triggers, wake_exception_handler
from task.patrol import cmd_patrol
from task.snapshot import cmd_snapshot, format_snapshot_text
from task.store import TaskStore, write_json_atomic


class _StubClient:
    def __init__(self, state_by_acct: dict, sock_path: pathlib.Path):
        self.acct = pathlib.Path(sock_path).parent.parent.name
        self.state = state_by_acct[self.acct]

    def _entry(self):
        return self.state

    def health(self):
        st = self._entry()
        return 200, {"ok": True, "auth_state": st.get("auth_state", "OK"), "active_leases": len(st["leases"]), "ext_version": "4.2.0"}

    def list_leases(self):
        return 200, {"ok": True, "leases": list(self._entry()["leases"].values())}

    def get_usage(self, force=False, max_age_sec=300):
        _ = (force, max_age_sec)
        return 200, {"ok": True, "usage": self._entry().get("usage") or {}}

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model="neon", prompt="", **kwargs):
        st = self._entry()
        if st.get("auth_state") in ("AUTH_REQUIRED", "CAPTCHA_HALT"):
            code = "ERR_CAPTCHA_HALT" if st["auth_state"] == "CAPTCHA_HALT" else "ERR_AUTH_REQUIRED"
            return 503, {"ok": False, "error": {"code": code, "message": st["auth_state"]}}
        st["seq"] += 1
        lid = f"l_{self.acct}_{st['seq']}"
        st["created"].append({"model": model, "prompt": prompt, **kwargs})
        st["leases"][lid] = {"lease_id": lid, "status": "RUNNING", "is_generating": False, "turn_seq": 1}
        return 200, {"ok": True, "lease_id": lid, "chat_url": f"https://gemini.google.com/app/{lid}", "model": model}

    def send_lease(self, lease_id, **kwargs):
        self._entry()["sent"].append((lease_id, kwargs))
        return 200, {"ok": True, "lease_id": lease_id, "turn_seq": 1}

    def get_lease(self, lease_id):
        rec = self._entry()["leases"].get(lease_id)
        if not rec:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        return 200, {"ok": True, "lease": dict(rec)}

    def release_lease(self, lease_id):
        self._entry()["leases"].pop(lease_id, None)
        return 200, {"ok": True, "released": True}


def _setup_root(root: pathlib.Path, accounts: dict) -> tuple:
    state_by_acct = {}
    for name, meta in accounts.items():
        ctx = add_account(name, root=root)
        auth = meta.get("auth_state", "OK")
        usage = meta.get("usage", {"current_pct": 10, "weekly_pct": 15})
        status_doc = {"running": meta.get("running", True), "auth_state": auth, "active_leases": 0, "usage": usage, "tabs": []}
        if meta.get("stop_reason"):
            status_doc["stop_reason"] = meta["stop_reason"]
        write_json_atomic(ctx.status_file, status_doc)
        state_by_acct[name] = {"auth_state": auth, "usage": usage, "leases": {}, "created": [], "sent": [], "seq": 0}
    return TaskStore(root=root), state_by_acct, lambda sock: _StubClient(state_by_acct, sock)


def _init_dirty_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("dirty wip\n", encoding="utf-8")


class BlockerRoutingAndDedupTest(unittest.TestCase):
    def test_authority_boundary_classification(self):
        # Technical blockers handled autonomously by Norn (NORN-30)
        self.assertEqual(classify_human_authority_blocker("repo_dirty"), "")
        self.assertEqual(classify_human_authority_blocker("repo_dirty_working_tree"), "")
        self.assertEqual(classify_human_authority_blocker("cherry_pick_conflict"), "")
        self.assertEqual(classify_human_authority_blocker("harness_gate_failed"), "")
        # True human-only boundaries
        self.assertEqual(classify_human_authority_blocker("AUTH_REQUIRED"), "AUTH_REQUIRED")
        self.assertEqual(classify_human_authority_blocker("auth_required_detected"), "AUTH_REQUIRED")
        self.assertEqual(classify_human_authority_blocker("", status="NEEDS_MERGE"), "NEEDS_MERGE")
        self.assertEqual(classify_human_authority_blocker("NEEDS_MERGE"), "NEEDS_MERGE")
        self.assertEqual(classify_human_authority_blocker("guarded_harness_files_touched"), "NEEDS_MERGE")
        self.assertEqual(classify_human_authority_blocker("repair_budget_exhausted"), "NEEDS_MERGE")
        self.assertEqual(classify_human_authority_blocker("plaintext_secret_detected"), "NEEDS_MERGE")
        # NORN-32: CAPTCHA must NOT be classified as a human-authority blocker
        self.assertNotIn("CAPTCHA_HALT", HUMAN_AUTHORITY_BLOCKERS)
        self.assertNotIn("CAPTCHA_HALT", _ACTION_HINTS)
        self.assertEqual(classify_human_authority_blocker("CAPTCHA_HALT"), "")
        self.assertEqual(classify_human_authority_blocker("captcha_challenge"), "")
        self.assertEqual(classify_human_authority_blocker("", status="CAPTCHA_HALT"), "")
        self.assertFalse(is_human_authority_blocker("CAPTCHA_HALT"))
        self.assertFalse(is_human_authority_blocker("captcha_challenge"))
        self.assertFalse(is_human_authority_blocker("bridge_ws_disconnected"))
        self.assertFalse(is_human_authority_blocker("reload_budget_exhausted"))
        self.assertFalse(is_human_authority_blocker("deadlock_exception"))

    def test_repeated_repo_dirty_auth_and_needs_merge_emit_zero_llm_wakes(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_root(root, {
                "pro01": {"running": True, "auth_state": "OK"},
                "pro02": {"running": True, "auth_state": "AUTH_REQUIRED"},
            })
            write_json_atomic(root / "meta_audit_state.json", {"enabled": True, "max_runs": 10, "runs_completed": 0, "reactive_cooldown_sec": 0})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [
                    {"id": "M-MERGE", "priority": 15, "repo": "~/r2", "status": "NEEDS_MERGE", "worktree_branch": "mission/m-merge", "title": "Guarded edit awaiting human merge", "integration": {"reason": "guarded_harness_files_touched"}},
                    {"id": "M-DOWNSTREAM", "priority": 20, "repo": "~/r2", "status": "PENDING", "depends_on": ["M-MERGE"], "title": "Depends on guarded merge"},
                    {"id": "M-AUTH", "priority": 30, "repo": "~/r4", "status": "HALTED", "last_halt_reason": "AUTH_REQUIRED", "title": "Halted on auth"},
                    {"id": "M-PARKED", "priority": 35, "repo": "~/r5", "status": "PARKED_NEEDS_DECISION", "title": "Product direction decision gate"},
                ],
            })

            # Run 3 repeated patrol --supervise ticks; ZERO LLM wakes should ever fire
            patrols = [cmd_patrol(store, opts={"idle": "2h", "supervise": True}, client_factory=factory) for _ in range(3)]
            for acct_state in state.values():
                self.assertEqual(acct_state["created"], [], "Human-authority blockers must emit 0 LLM wakes")
            for pat in patrols:
                self.assertIsNone(pat["exception_wake"])
                self.assertIsNone(pat["reactive_meta"])
                self.assertEqual(pat["supervised"]["wakes_dispatched"], [])
                types = {(item["blocker_type"], item["target"]) for item in pat["needs_human_action"]}
                self.assertIn(("AUTH_REQUIRED", "pro02"), types)
                self.assertIn(("NEEDS_MERGE", "M-MERGE"), types)
                # Verify each (blocker_type, target) surfaces only once (deduplicated)
                self.assertEqual(len(pat["needs_human_action"]), len(types))

            # Snapshot surfaces needs_human_action cleanly in both JSON and text
            snap = cmd_snapshot(store, client_factory=factory)
            self.assertGreaterEqual(snap["summary"]["needs_human_action_count"], 2)
            snap_types = {(item["blocker_type"], item["target"]) for item in snap["needs_human_action"]}
            self.assertIn(("AUTH_REQUIRED", "pro02"), snap_types)
            self.assertIn(("NEEDS_MERGE", "M-MERGE"), snap_types)
            self.assertIn("Needs Human Action", format_snapshot_text(snap))

    def test_captcha_does_not_suppress_l05_l3_and_decision_gates_stay_intact(self):
        # L0.5 sentinel concurrency_starvation must NOT be suppressed when reason is CAPTCHA_HALT
        sentinel = {"triggered": True, "reasons": ["concurrency_starvation"], "trigger_reason": "l05_sentinel"}
        trig = _sentinel_reactive_trigger({"dispatched": [], "reason": "CAPTCHA_HALT"}, sentinel)
        self.assertEqual(trig, "l05_sentinel:concurrency_starvation")

        # True human-authority blockers (e.g., AUTH_REQUIRED) still suppress concurrency_starvation
        suppressed = _sentinel_reactive_trigger({"dispatched": [], "reason": "AUTH_REQUIRED"}, sentinel)
        self.assertEqual(suppressed, "")

        # Reactive anomaly detector still fires on agent-actionable anomalies alongside captcha_challenge
        self.assertEqual(
            _detect_reactive_trigger({}, [{"kind": "captcha_challenge"}, {"kind": "bridge_ws_disconnected"}]),
            "anomaly_bridge_ws_disconnected",
        )

        # Feature/requirement/product change RFC escalation gate in L3 prompt remains intact
        with tempfile.TemporaryDirectory() as td:
            prompt = _build_meta_prompt(pathlib.Path(td), run_no=1, reason="l05_sentinel")
            self.assertIn("Escalate via RFC", prompt)
            self.assertIn("product direction", prompt)

    def test_dispatcher_deadlock_wake_deduplicates_by_state_fingerprint_and_rearms_on_change(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_root(root, {"pro": {"running": True, "auth_state": "OK"}})
            mpath = root / "missions.json"
            write_json_atomic(mpath, {
                "config": {"enabled": True},
                "missions": [{"id": "DEAD-1", "priority": 10, "repo": "~/r1", "status": "HALTED", "last_halt_reason": "tool_crash"}],
            })

            # Tick 1: agent-actionable deadlock fires once and persists fingerprint
            r1 = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=0), client_factory=factory)
            self.assertEqual(len(r1["wakes_dispatched"]), 1)
            self.assertFalse(r1["wakes_dispatched"][0].get("skipped"))
            fp1 = r1["wakes_dispatched"][0]["state_fingerprint"]
            self.assertTrue(fp1)
            self.assertEqual(len(state["pro"]["created"]), 1)
            dstate = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate["blocker_fingerprints"]["deadlock_exception"]["fingerprint"], fp1)

            # Tick 2 & 3: even with wake_cooldown_sec=0 (cooldown expired), unchanged fingerprint emits 0 wakes
            for _ in range(2):
                r_dup = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=0), client_factory=factory)
                self.assertEqual(len(r_dup["wakes_dispatched"]), 1)
                self.assertTrue(r_dup["wakes_dispatched"][0]["skipped"])
                self.assertEqual(r_dup["wakes_dispatched"][0]["reason"], "state_fingerprint_unchanged")
            self.assertEqual(len(state["pro"]["created"]), 1)

            # Tick 4: blocker state changes (new deadlocked mission added) -> fingerprint changes -> re-arms wake!
            write_json_atomic(mpath, {
                "config": {"enabled": True},
                "missions": [
                    {"id": "DEAD-1", "priority": 10, "repo": "~/r1", "status": "HALTED", "last_halt_reason": "tool_crash"},
                    {"id": "DEAD-2", "priority": 15, "repo": "~/r2", "status": "DEADLOCKED", "last_halt_reason": "cycle"},
                ],
            })
            r4 = dispatch_once(store, cfg=DispatcherConfig(wake_cooldown_sec=300), client_factory=factory)
            self.assertEqual(len(r4["wakes_dispatched"]), 1)
            self.assertFalse(r4["wakes_dispatched"][0].get("skipped"))
            fp2 = r4["wakes_dispatched"][0]["state_fingerprint"]
            self.assertNotEqual(fp1, fp2)
            self.assertEqual(len(state["pro"]["created"]), 2)

    def test_exception_wake_filters_human_authority_and_dedups_by_fingerprint(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_root(root, {"pro": {"running": True, "auth_state": "OK"}})

            # Human-authority triggers emit 0 wakes (CAPTCHA_HALT and repo_dirty are autonomous)
            for trig in (["auth_required_detected"], ["guarded_harness_files_touched"], ["NEEDS_MERGE"]):
                res = wake_exception_handler(store, trig, opts={"now_ts": 1000, "cooldown_sec": 0}, client_factory=factory)
                self.assertTrue(res["skipped"])
                self.assertEqual(res["reason"], "human_authority_only")
            self.assertEqual(state["pro"]["created"], [])

            # collect_exception_triggers ignores human-authority anomalies and skipped wakes
            trigs = collect_exception_triggers(
                [{"kind": "auth_required_detected"}, {"kind": "guarded_harness_files_touched"}],
                supervised={"reason": "guarded_harness_files_touched", "wakes_dispatched": [{"trigger": "deadlock_exception", "skipped": True}]},
            )
            self.assertEqual(trigs, [])

            # Agent-actionable wake fires once, then suppresses even after cooldown if only volatile fields change
            ctx_t1 = {"health_anomalies": [{"account": "pro", "kind": "bridge_ws_disconnected", "ts": "2026-12-27T01:00:00Z", "idle_sec": 12}]}
            ctx_t2 = {"health_anomalies": [{"account": "pro", "kind": "bridge_ws_disconnected", "ts": "2026-12-27T02:00:00Z", "idle_sec": 999}]}
            w1 = wake_exception_handler(store, ["bridge_ws_disconnected"], opts={"now_ts": 1000, "cooldown_sec": 60, "context": ctx_t1}, client_factory=factory)
            self.assertEqual(w1["action"], "spawned")
            w2 = wake_exception_handler(store, ["bridge_ws_disconnected"], opts={"now_ts": 5000, "cooldown_sec": 60, "context": ctx_t2}, client_factory=factory)
            self.assertTrue(w2["skipped"])
            self.assertEqual(w2["reason"], "state_fingerprint_unchanged")
            self.assertEqual(len(state["pro"]["created"]), 1)

            # State change (second account disconnects) changes fingerprint and re-arms wake
            ctx_t3 = {"health_anomalies": [
                {"account": "pro", "kind": "bridge_ws_disconnected"},
                {"account": "pro01", "kind": "bridge_ws_disconnected"},
            ]}
            w3 = wake_exception_handler(store, ["bridge_ws_disconnected"], opts={"now_ts": 5010, "cooldown_sec": 60, "context": ctx_t3}, client_factory=factory)
            self.assertEqual(w3["action"], "spawned")
            self.assertNotEqual(w1["state_fingerprint"], w3["state_fingerprint"])
            self.assertEqual(len(state["pro"]["created"]), 2)

    def test_dag_kernel_excludes_human_blocked_missions_and_downstream_from_deadlock(self):
        missions = [
            MissionNode(id="M1", status="NEEDS_MERGE"),
            MissionNode(id="M2", status="PENDING", depends_on=("M1",)),
            MissionNode(id="M3", status="HALTED", halt_reason="AUTH_REQUIRED"),
            MissionNode(id="M4", status="PARKED_NEEDS_DECISION"),
        ]
        accounts = [AccountBudget(name="pro", running=True, auth_state="OK")]
        plan = plan_dispatch(missions, accounts)
        self.assertEqual(plan.wake_events, ())

        # Unrecovered CAPTCHA_HALT mission is visible to DEADLOCK_EXCEPTION (not blinded)
        cap_plan = plan_dispatch([MissionNode(id="M-CAP", status="HALTED", halt_reason="CAPTCHA_HALT")], accounts)
        self.assertEqual([e.trigger for e in cap_plan.wake_events], [WakeTrigger.DEADLOCK_EXCEPTION])
        self.assertEqual(cap_plan.wake_events[0].mission_ids, ("M-CAP",))

        # Determinism check on fingerprints
        _, fp_a = compute_exception_fingerprint(["b", "a"], {"x": 1, "ts": "t1"})
        _, fp_b = compute_exception_fingerprint(["a", "b"], {"x": 1, "ts": "t2"})
        self.assertEqual(fp_a, fp_b)
        self.assertEqual(compute_blocker_fingerprint("t", {"a": 1, "idle_sec": 5}), compute_blocker_fingerprint("t", {"a": 1, "idle_sec": 99}))
        actions = collect_needs_human_action({"missions": [{"id": "M1", "status": "NEEDS_MERGE"}]})
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["blocker_type"], "NEEDS_MERGE")

    def test_patrol_supervise_deadlock_does_not_double_wake_or_ping_pong_fingerprints(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            store, state, factory = _setup_root(root, {"pro": {"running": True, "auth_state": "OK"}})
            write_json_atomic(root / "missions.json", {
                "config": {"enabled": True},
                "missions": [{"id": "DEAD-1", "priority": 10, "repo": "~/r1", "status": "HALTED", "last_halt_reason": "tool_crash"}],
            })

            # Tick 1: dispatcher spawns exactly 1 brain:deadlock_exception; patrol must NOT spawn a duplicate exception_wake
            pat1 = cmd_patrol(store, opts={"supervise": True}, client_factory=factory)
            self.assertEqual(len(pat1["supervised"]["wakes_dispatched"]), 1)
            self.assertFalse(pat1["supervised"]["wakes_dispatched"][0].get("skipped"))
            self.assertIsNone(pat1["exception_wake"])
            self.assertEqual(len(state["pro"]["created"]), 1)
            fp1 = pat1["supervised"]["wakes_dispatched"][0]["state_fingerprint"]
            dstate1 = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate1["blocker_fingerprints"]["deadlock_exception"]["fingerprint"], fp1)

            # Tick 2: unchanged deadlock emits 0 new wakes (no fingerprint ping-pong storm)
            pat2 = cmd_patrol(store, opts={"supervise": True}, client_factory=factory)
            self.assertTrue(pat2["supervised"]["wakes_dispatched"][0].get("skipped"))
            self.assertIsNone(pat2["exception_wake"])
            self.assertEqual(len(state["pro"]["created"]), 1)

            # Direct exception_wake with deadlock_exception must not clobber dispatcher deadlock_exception fingerprint
            w = wake_exception_handler(store, ["deadlock_exception"], opts={"now_ts": 2000, "cooldown_sec": 60}, client_factory=factory)
            self.assertEqual(w["action"], "spawned")
            dstate2 = json.loads((root / DISPATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(dstate2["blocker_fingerprints"]["deadlock_exception"]["fingerprint"], fp1)


if __name__ == "__main__":
    unittest.main()
