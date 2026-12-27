import json
import pathlib
import subprocess
import tempfile
import unittest

from task.critic_fanout import plan_critic_fanout
from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    derive_lock_key,
    evaluate_wake_triggers,
    locks_conflict,
    normalize_lock_scope,
)
from task.dispatcher import DISPATCHER_STATE_FILE, DispatcherConfig, _save_dispatcher_state, dispatch_once, dispatch_wake_events
from task.integrator import integrate_verified_mission
from task.lifecycle import saturated_account_reason
from task.memory import PLAYBOOKS_FILE, memory_dir_path, record_episode
from task.meta_audit import (
    _mission_lock_key,
    _row_running_count as meta_row_running_count,
    compute_l3_batch_metrics,
    trigger_critic,
)
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, cmd_mission, read_missions
from task.parity import PARITY_STATE_FILE, evaluate_sandbox_readiness, run_idle_parity_gate
from task.router import _resolve_lease_breakdown, build_account_budget, is_usage_fresh
from task.sentinel import (
    _row_running_count as sentinel_row_running_count,
    count_all_done_missions,
    should_trigger_mini_observer,
)
from task.snapshot import write_snapshot_file
from task.store import TaskStore, write_json_atomic
from task.tier_quota import compute_pacing_state, has_projected_headroom
from task.vnc_ux import VNC_UX_STATE_FILE, reconcile_challenge_vnc
from tests.test_dispatcher import _setup_sandbox_root


def _git(cwd: pathlib.Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
    }
    proc = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, env=env)
    return proc.stdout.strip()


class TestNorn19ArchiveAndLifecycleSeams(unittest.TestCase):
    def test_archive_over_256kb_does_not_stall_done_count_or_l3_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": []})
            archive = root / DEFAULT_MISSIONS_ARCHIVE_FILE
            # Write 110 DONE user missions with ~3KB payload each (~330KB > 262144B tail cap)
            pad = "x" * 2800
            lines = []
            for idx in range(110):
                rec = {
                    "id": f"FEAT-{idx:03d}",
                    "status": "DONE",
                    "attempts": 1,
                    "last_task_id": f"t_{idx:03d}",
                    "notes": pad,
                }
                lines.append(json.dumps(rec))
            archive.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreater(archive.stat().st_size, 262144)

            self.assertEqual(count_all_done_missions(root), 110)
            due, reason, info = should_trigger_mini_observer(
                root,
                {"enabled": True, "last_mini_observer_done_count": 109},
                now_ts=100000.0,
            )
            self.assertTrue(due, msg=f"expected mini-observer due, got reason={reason} info={info}")
            self.assertEqual(info["total_done"], 110)
            self.assertEqual(info["done_delta"], 1)

            metrics = compute_l3_batch_metrics(root, state={"last_l3_user_done_count": 100})
            self.assertEqual(metrics["user_done_count"], 110)
            self.assertEqual(metrics["user_done_delta"], 10)
            self.assertTrue(metrics["due"])

    def test_non_readonly_worker_done_routes_to_verify_pending_and_defers_memory(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 15}}},
            )
            promoted = record_episode(
                {
                    "kind": "policy_deny",
                    "repo": "~/repo-norn19",
                    "summary": "Avoid && chains in devctl commands",
                    "tags": ["devctl"],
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
                            "id": "CODE-99",
                            "priority": 10,
                            "repo": "~/repo-norn19",
                            "title": "Non-worktree code mission",
                            "status": "IN_PROGRESS",
                            "model": "neon",
                            "memory_playbook_ids": [pb_id],
                            "memory_outcome_recorded": False,
                        },
                        {
                            "id": "DOC-RO",
                            "priority": 20,
                            "repo": "~/repo-norn19",
                            "title": "Read-only audit mission",
                            "status": "IN_PROGRESS",
                            "read_only": True,
                            "model": "helium",
                        },
                    ],
                },
            )

            # Worker (unverified) calling mission done on non-read-only mission must route to VERIFY_PENDING
            res_worker = cmd_mission(store, "done", {"id": "CODE-99", "notes": "worker finished"}, client_factory=factory)
            self.assertEqual(res_worker["status"], "VERIFY_PENDING")
            self.assertTrue(res_worker.get("needs_verification"))

            # Dispatcher tick must NOT record positive playbook outcome before L2 Critic verdict
            dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            pb_pending = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"][0]
            self.assertEqual(pb_pending["helped"], 0)

            # L2 Critic passes with --verified -> transitions to DONE and records helped=1
            res_verified = cmd_mission(
                store, "done", {"id": "CODE-99", "verified": True, "notes": "critic PASS"}, client_factory=factory
            )
            self.assertEqual(res_verified["status"], "DONE")
            pb_done = json.loads((memory_dir_path(root) / PLAYBOOKS_FILE).read_text(encoding="utf-8"))["playbooks"][0]
            self.assertEqual(pb_done["helped"], 1)

            # Read-only worker completion can still close directly to DONE
            res_ro = cmd_mission(store, "done", {"id": "DOC-RO", "notes": "audit done"}, client_factory=factory)
            self.assertEqual(res_ro["status"], "DONE")

    def test_integrator_cleans_worktree_on_clean_no_changes(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = base / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")

            wt = base / "wt-noop"
            _git(repo, "worktree", "add", "-b", "mission/noop-1", str(wt), "main")
            self.assertTrue(wt.is_dir())

            res = integrate_verified_mission(
                {
                    "id": "NOOP-1",
                    "repo": str(repo),
                    "worktree_path": str(wt),
                    "worktree_branch": "mission/noop-1",
                }
            )
            self.assertEqual(res["status"], "NO_CHANGES")
            self.assertTrue(res.get("worktree_cleaned"))
            self.assertFalse(wt.exists())

            # Also verify epic integration_branch NO_CHANGES path cleans worktree
            wt_epic = base / "wt-epic-noop"
            _git(repo, "branch", "epic/e-noop", "main")
            _git(repo, "worktree", "add", "-b", "mission/noop-2", str(wt_epic), "epic/e-noop")
            self.assertTrue(wt_epic.is_dir())

            res_epic = integrate_verified_mission(
                {
                    "id": "NOOP-2",
                    "repo": str(repo),
                    "worktree_path": str(wt_epic),
                    "worktree_branch": "mission/noop-2",
                    "integration_branch": "epic/e-noop",
                }
            )
            self.assertEqual(res_epic["status"], "NO_CHANGES")
            self.assertTrue(res_epic.get("worktree_cleaned"))
            self.assertFalse(wt_epic.exists())


class TestNorn19LockScopePostAccountsAndDualGates(unittest.TestCase):
    def test_normalize_lock_scope_collapses_dotdot_and_detects_overlap(self):
        self.assertEqual(normalize_lock_scope("task/sub/../router.py"), "task/router.py")
        self.assertEqual(normalize_lock_scope("task/sub/.."), "task")
        self.assertEqual(normalize_lock_scope("./docs/./a/../guide.md"), "docs/guide.md")

        lk_a = derive_lock_key(MissionNode(id="M1", repo="~/repo", lock_scope="task/sub/../router.py"))
        lk_b = derive_lock_key(MissionNode(id="M2", repo="~/repo", lock_scope="task/router.py"))
        lk_parent = derive_lock_key(MissionNode(id="M3", repo="~/repo", lock_scope="task/sub/.."))
        self.assertEqual(lk_a, lk_b)
        self.assertTrue(locks_conflict(lk_a, lk_b))
        self.assertTrue(locks_conflict(lk_parent, lk_b))

        # meta_audit._mission_lock_key matches derive_lock_key
        m_dict = {"id": "M1", "repo": "~/repo", "lock_scope": "task/sub/../router.py"}
        self.assertEqual(_mission_lock_key(m_dict, 0), lk_a)

        # mission add normalizes lock_scope
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            write_json_atomic(root / "missions.json", {"config": {"enabled": True}, "missions": []})
            cmd_mission(store, "add", {"id": "M-NORM", "repo": "~/repo", "lock_scope": "task/sub/../router.py", "title": "Norm"})
            saved = read_missions(root / "missions.json")["missions"][0]
            self.assertEqual(saved["lock_scope"], "task/router.py")

    def test_post_critic_accounts_consumed_before_dispatch_wake_events(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Single account at 88% 5h: neon critic consumes +12% -> 100%, so subsequent neon wake must see quota_unavailable
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 88, "weekly_pct": 10}}},
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "WT-CRITIC",
                            "priority": 10,
                            "repo": "~/r1",
                            "worktree_path": "/tmp/wt/critic-1",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                        {
                            "id": "SHARED-VP",
                            "priority": 20,
                            "repo": "~/r2",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                        },
                    ],
                },
            )
            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(res["critics_dispatched"]), 1)
            self.assertTrue(res["critics_dispatched"][0]["triggered"])
            # The subsequent wake for SHARED-VP must see the slot consumed by WT-CRITIC
            self.assertEqual(len(res["wakes_dispatched"]), 1)
            self.assertTrue(res["wakes_dispatched"][0].get("skipped"))
            self.assertEqual(res["wakes_dispatched"][0].get("reason"), "quota_unavailable")

    def test_lifecycle_captcha_cooldown_parity_and_budget_policy_hard_5h_pct(self):
        captcha_snap = {
            "running": True,
            "auth_state": "OK",
            "usage": {"current_pct": 20.0},
            "quota": {"cooldowns": [{"model": "*", "reason": "captcha_challenge"}]},
        }
        self.assertEqual(saturated_account_reason(captcha_snap, task_model="neon"), "")

        quota_cd_snap = {
            "running": True,
            "auth_state": "OK",
            "usage": {"current_pct": 20.0},
            "quota": {"cooldowns": [{"model": "neon", "reason": "quota_exhausted"}]},
        }
        self.assertIn("cooldown:neon", saturated_account_reason(quota_cd_snap, task_model="neon"))

        custom_pol_snap = {"running": True, "auth_state": "OK", "usage": {"current_pct": 91.0}}
        self.assertEqual(saturated_account_reason(custom_pol_snap, policy=BudgetPolicy(hard_5h_pct=95.0)), "")
        self.assertEqual(saturated_account_reason(custom_pol_snap, policy=BudgetPolicy(hard_5h_pct=90.0)), "quota_5h_pct:91")

    def test_parity_requires_warm_pool_ready_not_just_present(self):
        snap_not_ready = {
            "account": "pro",
            "running": True,
            "auth_state": "OK",
            "ext_version": "1.2.3",
            "warm_pool": {"ready": False, "warm_count": 0},
        }
        res_not_ready = evaluate_sandbox_readiness(snap_not_ready, latest_ext=(1, 2, 3))
        self.assertTrue(res_not_ready["warm_pool_present"])
        self.assertFalse(res_not_ready["warm_pool_ready"])
        self.assertFalse(res_not_ready["parity_ready"])

        snap_ready = {
            "account": "pro",
            "running": True,
            "auth_state": "OK",
            "ext_version": "1.2.3",
            "warm_pool": {"ready": True, "warm_count": 1},
        }
        res_ready = evaluate_sandbox_readiness(snap_ready, latest_ext=(1, 2, 3))
        self.assertTrue(res_ready["parity_ready"])

    def test_unified_critic_model_selection_and_row_running_count(self):
        accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=10.0)]
        code_m = {"id": "FEAT-9", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/f9", "lock_scope": "task/a.py", "attempts": 1}
        doc_m = {"id": "M-DOC", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/d9", "tags": ["docs"], "attempts": 1}

        # 1. critic_fanout uses unified select_critic_model (neon for code, helium for doc-tagged)
        planned = plan_critic_fanout([code_m, doc_m], accts)
        by_id = {p["mission_id"]: p["model"] for p in planned}
        self.assertEqual(by_id["FEAT-9"], "neon")
        self.assertEqual(by_id["M-DOC"], "helium")

        # 2. dag_kernel evaluate_wake_triggers agrees with select_critic_model (including tags)
        wakes = evaluate_wake_triggers([
            MissionNode(id="FEAT-9", status="VERIFY_PENDING", lock_scope="task/a.py"),
            MissionNode(id="M-DOC", status="VERIFY_PENDING", tags=("docs",)),
        ], (), {})
        wake_models = {w.mission_ids[0]: w.recommended_model for w in wakes}
        self.assertEqual(wake_models["FEAT-9"], "neon")
        self.assertEqual(wake_models["M-DOC"], "helium")

        # 3. trigger_critic agrees without needing auto_model flag
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(root, {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}}})
            r_code = trigger_critic(store, code_m, client_factory=factory)
            r_doc = trigger_critic(store, doc_m, client_factory=factory)
            self.assertEqual(r_code["model"], "neon")
            self.assertEqual(r_doc["model"], "helium")

        # 4. _row_running_count unified across meta_audit and sentinel
        self.assertEqual(meta_row_running_count({"running": 3}), 3)
        self.assertEqual(sentinel_row_running_count({"running": 3}), 3)
        self.assertEqual(meta_row_running_count({"active_tasks": [{"status": "RUNNING"}, {"status": "DONE"}]}), 1)
        self.assertIs(meta_row_running_count, sentinel_row_running_count)


class TestNorn19DriftClean01Seams(unittest.TestCase):
    def test_is_usage_fresh_rejects_missing_none_bool_non_numeric_and_non_positive(self):
        now_ts = 1_700_000_000.0
        for bad_fetched in (None, False, True, "1700000000", 0, -5, float("inf"), float("-inf"), float("nan")):
            self.assertFalse(
                is_usage_fresh({"current_pct": 10.0, "fetched_at": bad_fetched}, now_ts=now_ts),
                msg=f"fetched_at={bad_fetched!r} must not be treated as fresh",
            )
        for bad_cur in (float("inf"), float("-inf"), float("nan")):
            self.assertFalse(is_usage_fresh({"current_pct": bad_cur, "fetched_at": now_ts - 10}, now_ts=now_ts))
            self.assertEqual(
                saturated_account_reason({"running": True, "auth_state": "OK", "usage": {"current_pct": bad_cur}}),
                "",
            )
        self.assertFalse(is_usage_fresh({"current_pct": 10.0}, now_ts=now_ts))
        self.assertTrue(is_usage_fresh({"current_pct": 10.0, "fetched_at": now_ts - 60}, now_ts=now_ts))
        self.assertFalse(is_usage_fresh({"current_pct": 10.0, "fetched_at": now_ts - 3600}, now_ts=now_ts))

        # Stale/missing fetched_at cannot bypass DEFAULT_MAX_TURNS_5H=40
        budget = build_account_budget(
            {
                "account": "pro",
                "running": True,
                "auth_state": "OK",
                "active_leases": 0,
                "max_leases": 5,
                "usage": {"current_pct": 5.0, "weekly_pct": 10.0},
                "quota": {"turns_5h": {"total": 45}},
            },
            now_ts=now_ts,
        )
        self.assertFalse(budget.usage_fresh)
        self.assertFalse(has_projected_headroom(budget, "neon", BudgetPolicy()))

    def test_elastic_boosted_cap_bounded_by_quota_derived_slot_limits(self):
        pol = BudgetPolicy(target_concurrency=2, max_concurrency=2)
        challenged_elastic = AccountBudget(
            name="pro",
            max_leases=5,
            current_pct=20.0,
            mins_to_5h_reset=30.0,
            weekly_pct=10.0,
            recently_challenged=True,
        )
        pacing = compute_pacing_state([challenged_elastic], pol)
        self.assertEqual(pacing.state, "elastic_burn")
        self.assertEqual(pacing.effective_concurrency, 1)

    def test_resolve_lease_breakdown_reconciles_live_supervisor_vs_task_store(self):
        # Unrecorded live leases cannot slip past worker_leases slot caps
        unrecorded = _resolve_lease_breakdown(
            {"active_leases": 3},
            {},
            (),
            {"active_worker_leases": 1, "active_control_leases": 0, "all_models": ("neon",), "control_models": ()},
        )
        self.assertEqual(unrecorded["active_leases"], 3)
        self.assertEqual(unrecorded["active_worker_leases"], 3)

        # Stale ACTIVE rows in TaskStore cannot falsely block admission when supervisor has 0 live leases
        stale = _resolve_lease_breakdown(
            {"active_leases": 0},
            {},
            (),
            {"active_worker_leases": 2, "active_control_leases": 0, "all_models": ("neon", "neon"), "control_models": ()},
        )
        self.assertEqual(stale["active_leases"], 0)
        self.assertEqual(stale["active_worker_leases"], 0)
        self.assertEqual(stale["active_control_leases"], 0)
        self.assertEqual(stale["in_flight_models"], ())
        self.assertEqual(stale["control_in_flight_models"], ())

        # Mixed live worker + control leases preserved cleanly
        mixed = _resolve_lease_breakdown(
            {"active_leases": 2},
            {},
            (),
            {"active_worker_leases": 1, "active_control_leases": 1, "all_models": ("neon", "helium"), "control_models": ("helium",)},
        )
        self.assertEqual(mixed["active_worker_leases"], 1)
        self.assertEqual(mixed["active_control_leases"], 1)

    def test_pb08_filelock_guards_on_dispatcher_parity_vnc_and_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, _state, factory = _setup_sandbox_root(
                root,
                {"pro": {"running": True, "usage": {"current_pct": 10, "weekly_pct": 10}}},
            )

            # 1. parity_state.json lock
            run_idle_parity_gate(
                root,
                [{"name": "pro", "running": True, "auth_state": "OK", "ext_version": "1.0.0", "active_leases": 0, "warm_pool": {"ready": True}}],
                opts={"disk_version": (2, 0, 0), "auto_reload": True, "restart_fn": lambda _a: (True, "restarted"), "now_ts": 5000.0},
            )
            self.assertTrue((root / ".parity_state.lock").exists())
            self.assertTrue((root / PARITY_STATE_FILE).exists())

            # 2. dispatcher_state.json lock
            _save_dispatcher_state(root, {"projected_concurrency": 1, "dispatched": [], "critics_dispatched": [], "wakes_dispatched": []})
            dispatch_wake_events(store, [], [], DispatcherConfig(dry_run=False), client_factory=factory)
            self.assertTrue((root / ".dispatcher_state.lock").exists())
            self.assertTrue((root / DISPATCHER_STATE_FILE).exists())

            # 3. vnc_ux_state.json lock
            reconcile_challenge_vnc(
                root,
                [{"name": "pro", "running": True, "auth_state": "AUTH_REQUIRED"}],
                opts={"now_ts": 5000.0, "vnc_toggle_fn": lambda _a, _on: {"ok": True, "url": "http://127.0.0.1:6080"}},
            )
            self.assertTrue((root / ".vnc_ux_state.lock").exists())
            self.assertTrue((root / VNC_UX_STATE_FILE).exists())

            # 4. snapshot.json lock
            write_snapshot_file(store, client_factory=factory)
            self.assertTrue((root / ".snapshot.lock").exists())

            # 5. parity_state re-read/merge preserves concurrent updates to untouched accounts
            (root / PARITY_STATE_FILE).write_text(
                json.dumps({"auto_reload": True, "last_attempts": {"other": {"ts": 100.0, "ok": True}}}),
                encoding="utf-8",
            )

            def _reload_with_concurrent_write(_acct):
                (root / PARITY_STATE_FILE).write_text(
                    json.dumps({"auto_reload": True, "last_attempts": {"other": {"ts": 9999.0, "ok": True}}}),
                    encoding="utf-8",
                )
                return True, "restarted"

            run_idle_parity_gate(
                root,
                [{"name": "pro", "running": True, "auth_state": "OK", "ext_version": "1.0.0", "active_leases": 0, "warm_pool": {"ready": True}}],
                opts={"disk_version": (2, 0, 0), "auto_reload": True, "restart_fn": _reload_with_concurrent_write, "now_ts": 6000.0},
            )
            merged_parity = json.loads((root / PARITY_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(merged_parity["last_attempts"]["other"]["ts"], 9999.0)
            self.assertEqual(merged_parity["last_attempts"]["pro"]["ts"], 6000.0)

            # 6. exception_wake._record_wake_state uses the same .dispatcher_state.lock
            from task.exception_wake import _record_wake_state

            ew_dir = root / "ew_sub"
            ew_dir.mkdir()
            ew_state = ew_dir / "dispatcher_state.json"
            _record_wake_state(
                ew_state,
                {"now_ts": 7000.0, "triggers": ["test"], "model": "helium", "task_id": "t-1", "blocker_type": "x", "fingerprint": "fp1"},
            )
            self.assertTrue((ew_dir / ".dispatcher_state.lock").exists())


if __name__ == "__main__":
    unittest.main()
