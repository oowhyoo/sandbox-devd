import datetime
import json
import pathlib
import subprocess
import tempfile
import unittest

from task.dag_kernel import _efficiency_alert_active
from task.meta_audit import (
    AGENT_DOC_AUDIT_ITEMS,
    CRITIC_ROLE,
    _build_meta_prompt,
    build_critic_prompt,
    cmd_meta_audit,
    compute_system_efficiency_metrics,
    detect_modified_agent_docs,
    detect_sandbox_devd_gap,
    extract_opening_turn_signals,
    run_trajectory_audit,
    sample_recent_done_tasks,
    should_trigger_critic,
    summarize_devd_audit,
    trigger_critic,
)
from task.store import TaskStore


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_state(root: pathlib.Path, rows: list, missions: list) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "patrol_log.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )
    (root / "missions.json").write_text(
        json.dumps({"missions": missions}),
        encoding="utf-8",
    )


class TestMetaAuditEfficiency(unittest.TestCase):
    def test_single_repo_serialized_wave_does_not_alert_at_concurrency_one(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            ts = _now_iso()
            rows = [
                {"ts": ts, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 10}]},
                {"ts": ts, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 11}]},
                {"ts": ts, "runnable_demand": 1, "active_tasks": [{"task_id": "t_2", "status": "RUNNING"}], "accounts": [{"name": "pro", "turns_5h": 12}]},
            ]
            missions = [
                {"id": "M1", "status": "IN_PROGRESS", "repo": "~/projects/app", "lock_key": "repo:~/projects/app"},
                {"id": "M2", "status": "PENDING", "repo": "~/projects/app/"},
            ]
            _write_state(root, rows, missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["distinct_runnable_repos"], 1)
            self.assertEqual(metrics["effective_min_concurrency"], 1.0)
            self.assertEqual(metrics["demand_avg_concurrency"], 1.0)
            self.assertEqual(metrics["demand_idle_ratio"], 0.0)
            self.assertEqual(metrics["unknown_samples"], 0)
            self.assertFalse(metrics["efficiency_alert"])
            self.assertFalse(_efficiency_alert_active(metrics, has_demand=True))
            prompt = _build_meta_prompt(root, 15, metrics=metrics)
            self.assertIn("target>=1.0, distinct_repos=1", prompt)
            self.assertIn("unknown_samples=0", prompt)

    def test_single_repo_serialized_wave_still_alerts_when_idle(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            ts = _now_iso()
            rows = [
                {"ts": ts, "runnable_demand": 1, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
                {"ts": ts, "runnable_demand": 1, "active_tasks": [], "accounts": []},
                {"ts": ts, "runnable_demand": 1, "active_tasks": [], "accounts": []},
            ]
            missions = [{"id": "M1", "status": "PENDING", "repo": "~/projects/app"}]
            _write_state(root, rows, missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["effective_min_concurrency"], 1.0)
            self.assertLess(metrics["demand_avg_concurrency"], 1.0)
            self.assertTrue(metrics["efficiency_alert"])
            self.assertTrue(_efficiency_alert_active(metrics, has_demand=True))

    def test_multi_repo_wave_uses_static_target_floor(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            ts = _now_iso()
            rows = [
                {"ts": ts, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
                {"ts": ts, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
                {"ts": ts, "runnable_demand": 2, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
            ]
            missions = [
                {"id": "M1", "status": "IN_PROGRESS", "repo": "~/projects/repo-a"},
                {"id": "M2", "status": "PENDING", "repo": "~/projects/repo-b"},
            ]
            _write_state(root, rows, missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["distinct_runnable_repos"], 2)
            self.assertEqual(metrics["effective_min_concurrency"], 1.5)
            self.assertEqual(metrics["demand_avg_concurrency"], 1.0)
            self.assertTrue(metrics["efficiency_alert"])

    def test_legacy_rows_without_runnable_demand_are_excluded_as_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            ts = _now_iso()
            rows = [
                {"ts": ts, "active_tasks": [], "accounts": []},
                {"ts": ts, "active_tasks": [], "accounts": []},
                {"ts": ts, "active_tasks": [{"task_id": "t_0", "status": "RUNNING"}], "accounts": []},
            ]
            missions = [{"id": "M1", "status": "PENDING", "repo": "~/projects/app"}]
            _write_state(root, rows, missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["samples"], 3)
            self.assertEqual(metrics["unknown_samples"], 3)
            self.assertEqual(metrics["demand_samples"], 0)
            self.assertEqual(metrics["drained_samples"], 0)
            self.assertEqual(metrics["demand_idle_ratio"], 0.0)
            self.assertEqual(metrics["drained_idle_ratio"], 0.0)
            self.assertFalse(metrics["efficiency_alert"])

    def test_mixed_legacy_drained_and_demand_rows_partition_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            ts = _now_iso()
            rows = [
                {"ts": ts, "active_tasks": [], "accounts": []},
                {"ts": ts, "runnable_demand": 0, "active_tasks": [], "accounts": []},
                {"ts": ts, "runnable_demand": 1, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
                {"ts": ts, "queue_demand": {"runnable_nodes": 1}, "active_tasks": [{"task_id": "t_1", "status": "RUNNING"}], "accounts": []},
                {"ts": ts, "runnable_demand": 1, "active_tasks": [{"task_id": "t_2", "status": "RUNNING"}], "accounts": []},
            ]
            missions = [{"id": "M1", "status": "IN_PROGRESS", "repo": "~/projects/app"}]
            _write_state(root, rows, missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["samples"], 5)
            self.assertEqual(metrics["unknown_samples"], 1)
            self.assertEqual(metrics["drained_samples"], 1)
            self.assertEqual(metrics["demand_samples"], 3)
            self.assertEqual(metrics["demand_avg_concurrency"], 1.0)
            self.assertEqual(metrics["demand_idle_ratio"], 0.0)
            self.assertEqual(metrics["drained_idle_ratio"], 0.2)
            self.assertFalse(metrics["efficiency_alert"])

    def test_empty_patrol_rows_return_zeroed_lock_aware_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            missions = [{"id": "M1", "status": "PENDING", "repo": "~/projects/app"}]
            _write_state(root, [], missions)
            metrics = compute_system_efficiency_metrics(root)
            self.assertEqual(metrics["samples"], 0)
            self.assertEqual(metrics["unknown_samples"], 0)
            self.assertEqual(metrics["distinct_runnable_repos"], 1)
            self.assertEqual(metrics["effective_min_concurrency"], 1.0)
            self.assertFalse(metrics["efficiency_alert"])


from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts


class TestL2CriticAndL3TrajectoryMiner(unittest.TestCase):
    def test_l2_critic_triggers_on_verify_pending_and_attempt_gte_2_and_skips_critic_skip(self):
        self.assertEqual(should_trigger_critic({"id": "M1", "status": "VERIFY_PENDING"}), (True, "verify_pending"))
        self.assertEqual(should_trigger_critic({"id": "M2", "status": "HALTED", "attempts": 2}), (True, "attempt_gte_2"))
        self.assertEqual(should_trigger_critic({"id": "M3", "status": "VERIFY_PENDING", "critic_skip": True}), (False, "critic_skip"))
        self.assertEqual(should_trigger_critic({"id": "M4", "status": "PENDING", "attempts": 1}), (False, "not_eligible"))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)

            # 1. critic_skip=True bypasses L2 Critic even on VERIFY_PENDING
            skipped = trigger_critic(
                store,
                {"id": "DOC-1", "status": "VERIFY_PENDING", "critic_skip": True, "repo": "~/repo"},
                client_factory=cf,
            )
            self.assertTrue(skipped["skipped"])
            self.assertEqual(skipped["reason"], "critic_skip")
            self.assertEqual(len(stubs["pro"].created), 0)

            # 2. VERIFY_PENDING triggers unified Critic model (neon for code missions) with PASS|REJECT|PARK
            res_vp = trigger_critic(
                store,
                {"id": "FEAT-1", "status": "VERIFY_PENDING", "attempts": 1, "repo": "~/repo", "last_task_id": "t_abc123"},
                client_factory=cf,
            )
            self.assertTrue(res_vp["triggered"])
            self.assertEqual(res_vp["model"], "neon")
            self.assertEqual(res_vp["role"], CRITIC_ROLE)
            self.assertEqual(res_vp["verdicts"], ["PASS", "REJECT", "PARK"])
            prompt_vp = stubs["pro"].created[0][1]
            self.assertIn("git diff", prompt_vp)
            self.assertIn("gtask read t_abc123", prompt_vp)
            self.assertIn("PASS | REJECT | PARK", prompt_vp)
            self.assertIn("gtask mission done FEAT-1 --verified", prompt_vp)

            # 3. Duplicate call for same mission/attempt/reason is deduplicated
            dup = trigger_critic(
                store,
                {"id": "FEAT-1", "status": "VERIFY_PENDING", "attempts": 1, "repo": "~/repo", "last_task_id": "t_abc123"},
                client_factory=cf,
            )
            self.assertTrue(dup["skipped"])
            self.assertEqual(dup["reason"], "critic_already_dispatched")

            # 4. attempt>=2 failure triggers L2 Critic
            res_retry = trigger_critic(
                store,
                {"id": "FEAT-2", "status": "HALTED", "attempts": 2, "repo": "~/repo", "last_task_id": "t_def456"},
                client_factory=cf,
            )
            self.assertTrue(res_retry["triggered"])
            self.assertEqual(res_retry["reason"], "attempt_gte_2")
            self.assertEqual(len(stubs["pro"].created), 2)

    def test_l2_critic_injects_writing_for_agents_audit_only_on_agent_doc_diffs(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)

            # Non-doc diff omits AGENT-DOC AUDIT
            res_code = trigger_critic(
                store,
                {"id": "CODE-1", "status": "VERIFY_PENDING", "attempts": 1, "repo": td, "changed_files": ["task/meta_audit.py"]},
                client_factory=cf,
            )
            self.assertTrue(res_code["triggered"])
            self.assertFalse(res_code["agent_doc_audit"])
            self.assertEqual(res_code["modified_agent_docs"], [])
            self.assertNotIn("AGENT-DOC AUDIT", stubs["pro"].created[0][1])

            # Real Git repo on mission branch modifying SKILL.md and AGENTS.md triggers 6-item audit
            repo = pathlib.Path(td) / "repo"
            repo.mkdir()
            git_env = {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "checkout", "-b", "mission/doc-1"], cwd=str(repo), check=True, capture_output=True)
            (repo / "skill").mkdir()
            (repo / "skill" / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
            subprocess.run(["git", "add", "skill/SKILL.md"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add skill"], cwd=str(repo), check=True, capture_output=True, env=git_env)
            (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

            detected = detect_modified_agent_docs({"worktree_path": str(repo)})
            self.assertEqual(detected, ["AGENTS.md", "skill/SKILL.md"])

            res_doc = trigger_critic(
                store,
                {"id": "DOC-2", "status": "VERIFY_PENDING", "attempts": 1, "worktree_path": str(repo)},
                client_factory=cf,
            )
            self.assertTrue(res_doc["triggered"])
            self.assertTrue(res_doc["agent_doc_audit"])
            self.assertEqual(res_doc["modified_agent_docs"], ["AGENTS.md", "skill/SKILL.md"])
            prompt_doc = stubs["pro"].created[1][1]
            self.assertIn("AGENT-DOC AUDIT", prompt_doc)
            self.assertIn("writing-for-agents checklist", prompt_doc)
            self.assertIn("AGENTS.md, skill/SKILL.md", prompt_doc)
            for item in AGENT_DOC_AUDIT_ITEMS:
                self.assertIn(item, prompt_doc)

            # Direct build_critic_prompt with empty changed_files stays clean
            clean_prompt = build_critic_prompt({"id": "CLEAN-1", "repo": str(repo)}, root, changed_files=["app/bridge.py"])
            self.assertNotIn("AGENT-DOC AUDIT", clean_prompt)

    def test_l3_trajectory_miner_never_fires_on_idle_or_wall_clock_ticks(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            # 9 completed user missions + 5 completed META self-infra missions (below N=10 user batch)
            missions = [{"id": f"USR-{i}", "status": "DONE", "attempts": 1} for i in range(1, 10)]
            missions.extend({"id": f"META-{i}", "status": "DONE", "attempts": 1} for i in range(1, 6))
            _write_state(root, [], missions)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)

            # Idle / wall-clock tick with last_run_ts=0 and far-future now_ts must NOT fire
            res = run_trajectory_audit(store, opts={"now_ts": 9999999999}, client_factory=cf)
            self.assertFalse(res["triggered"])
            self.assertTrue(res["skipped"])
            self.assertEqual(res["reason"], "batch_threshold_not_met")
            self.assertEqual(len(stubs["pro"].created), 0)

            res_cmd = cmd_meta_audit(store, force=False, client_factory=cf)
            self.assertTrue(res_cmd["skipped"])
            self.assertEqual(len(stubs["pro"].created), 0)

    def test_l3_trajectory_miner_fires_on_batch_10_and_excludes_client_timing(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            missions = [{"id": f"USR-{i}", "status": "DONE", "attempts": 1, "last_task_id": f"t_{i:06x}"} for i in range(1, 11)]
            _write_state(root, [], missions)
            audit_path = root / "devd_audit.jsonl"
            audit_rows = [
                {"record_kind": "client_timing", "duration_ms": 12},
                {"record_kind": "client_timing", "duration_ms": 25},
                {"record_kind": "exec", "decision": "POLICY_DECISION_DENY", "exit_code": 1},
                {"record_kind": "tool", "tool": "edit_file", "exit_code": 1},
                {"record_kind": "tool", "tool": "read_file", "exit_code": 0},
            ]
            audit_path.write_text("\n".join(json.dumps(r) for r in audit_rows) + "\n", encoding="utf-8")
            parsed = summarize_devd_audit(audit_path)
            self.assertEqual(parsed["excluded_client_timing"], 2)
            self.assertEqual(parsed["records_analyzed"], 3)
            self.assertEqual(parsed["policy_denies"], 1)
            self.assertEqual(parsed["edit_failures"], 1)

            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            res = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res["triggered"])
            self.assertEqual(res["trigger"], "batch_10_user_missions")
            self.assertEqual(res["devd_audit"]["excluded_client_timing"], 2)
            prompt = stubs["pro"].created[0][1]
            self.assertIn("gtask snapshot --json", prompt)
            self.assertIn("gtask export", prompt)
            self.assertIn("client_timing", prompt)
            self.assertNotIn("PARADIGM-QUESTIONING MANDATE", prompt)
            self.assertIn("Autonomous Triage", prompt)

            # Second tick with same 10 completed missions must NOT fire again
            res2 = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["reason"], "batch_threshold_not_met")

    def test_l3_trajectory_miner_fires_when_first_pass_rate_below_70pct(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            missions = [
                {"id": "USR-1", "status": "DONE", "attempts": 1},
                {"id": "USR-2", "status": "DONE", "attempts": 2},
                {"id": "USR-3", "status": "HALTED", "attempts": 2},
            ]
            _write_state(root, [], missions)
            store = TaskStore(root=root)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            res = run_trajectory_audit(store, client_factory=cf)
            self.assertTrue(res["triggered"])
            self.assertEqual(res["trigger"], "first_pass_rate_below_threshold")
            self.assertLess(res["l3_metrics"]["first_pass_rate"], 0.70)


    def test_l3_audit_report_isolated_outside_git_repo_and_reactive_backoff(self):
        from task.meta_audit import META_REPORT_REL, _compute_reactive_cooldown
        self.assertIn(".local/share/gemini-auto/audits/", META_REPORT_REL)
        self.assertNotIn("projects/sandbox-devd", META_REPORT_REL)
        # First fire: base 900s; 2nd identical trigger: 3600s; 3rd+: 14400s; new trigger resets to 900s
        s0 = {"reactive_cooldown_sec": 900, "last_reactive_trigger": "", "reactive_repeat_count": 0}
        self.assertEqual(_compute_reactive_cooldown(s0, "supervised_all_missions_repo_blocked"), 900)
        s1 = {"reactive_cooldown_sec": 900, "last_reactive_trigger": "supervised_all_missions_repo_blocked", "reactive_repeat_count": 1}
        self.assertEqual(_compute_reactive_cooldown(s1, "supervised_all_missions_repo_blocked"), 3600)
        s2 = {"reactive_cooldown_sec": 900, "last_reactive_trigger": "supervised_all_missions_repo_blocked", "reactive_repeat_count": 2}
        self.assertEqual(_compute_reactive_cooldown(s2, "supervised_all_missions_repo_blocked"), 14400)
        self.assertEqual(_compute_reactive_cooldown(s2, "anomaly_auth_required_detected"), 900)


class TestSilentFrictionAndDoneSampling(unittest.TestCase):
    def test_detect_sandbox_devd_gap_flags_hidden_early_exits_and_excludes_client_timing(self):
        chat = {
            "chat_id": "abc123def4560001",
            "sid": "be29348840439d99",
            "turns": [
                {"turn_index": 0, "role": "user", "markdown": "Execute Mission USR-1"},
                {
                    "turn_index": 1,
                    "role": "model",
                    "markdown": "Probing devctl path in /working_dir/c_be29348840439d99",
                    "tool_calls": [
                        {"tool": "execute_bash", "command": "devctl -- git status", "exit_code": 127, "stderr": "devctl: command not found"},
                        {"tool": "execute_bash", "command": "which devctl", "exit_code": 1, "stderr": ""},
                        {"tool": "execute_bash", "command": "ls ~/.local/bin", "exit_code": 0, "output": "devctl"},
                        {"tool": "execute_bash", "command": "~/.local/bin/devctl -- git status", "exit_code": 0},
                    ],
                },
            ],
        }
        audit_records = [
            {"sid": "be29348840439d99", "record_kind": "client_timing", "op": "run-argv", "exit_code": 0},
            {"sid": "be29348840439d99", "record_kind": "client_timing", "op": "run-argv", "exit_code": 0},
            {"sid": "be29348840439d99", "op": "run-argv", "cmd_head": "git status", "exit_code": 0},
            {"sid": "other000000000000", "op": "run-argv", "cmd_head": "git status", "exit_code": 0},
        ]
        gap = detect_sandbox_devd_gap(chat, audit_records)
        self.assertTrue(gap["flagged"])
        self.assertEqual(gap["sandbox_tool_calls"], 4)
        self.assertEqual(gap["devd_hits"], 1)
        self.assertEqual(gap["telemetry_gap"], 3)
        self.assertGreaterEqual(gap["gap_ratio"], 2.0)
        self.assertEqual(gap["early_nonzero_exits"], 2)
        self.assertIn("missing_path_devctl", gap["warmup_patterns"])
        self.assertIn("early_nonzero_exits_hidden_from_devd", gap["reasons"])
        self.assertIn("tool_calls_exceed_devd_hits", gap["reasons"])

    def test_detect_sandbox_devd_gap_clean_session_is_not_flagged_and_respects_max_turns(self):
        chat = {
            "chat_id": "clean00000000001",
            "sid": "1111222233334444",
            "turns": [
                {"turn_index": 0, "role": "user", "markdown": "Run tests"},
                {
                    "turn_index": 1,
                    "role": "model",
                    "markdown": "Running tests via devctl",
                    "tool_calls": [
                        {"tool": "execute_bash", "command": "~/.local/bin/devctl read_file AGENTS.md", "exit_code": 0},
                        {"tool": "execute_bash", "command": "~/.local/bin/devctl -- python3 -m unittest", "exit_code": 0},
                    ],
                },
                {"turn_index": 2, "role": "model", "markdown": "All tests passed."},
                # Turn 4 (index 3) is outside the first 3 opening turns and must be ignored
                {
                    "turn_index": 3,
                    "role": "model",
                    "tool_calls": [
                        {"tool": "execute_bash", "command": "devctl --help", "exit_code": 127},
                        {"tool": "execute_bash", "command": "which devctl", "exit_code": 1},
                    ],
                },
            ],
        }
        audit_records = [
            {"sid": "1111222233334444", "op": "read_file", "exit_code": 0},
            {"sid": "1111222233334444", "op": "run-argv", "exit_code": 0},
        ]
        signals = extract_opening_turn_signals(chat, max_turns=3)
        self.assertEqual(signals["turns_inspected"], 3)
        self.assertEqual(signals["early_nonzero_exits"], 0)
        gap = detect_sandbox_devd_gap(chat, audit_records)
        self.assertFalse(gap["flagged"])
        self.assertEqual(gap["reasons"], [])
        self.assertEqual(gap["telemetry_gap"], 0)

    def test_markdown_only_export_extracts_sid_and_flags_text_friction(self):
        chat = {
            "chat_id": "mdonly0000000001",
            "turns": [
                {"turn_index": 0, "role": "user", "markdown": "Execute Mission USR-9"},
                {
                    "turn_index": 1,
                    "role": "model",
                    "markdown": (
                        "In /working_dir/c_deadbeef12345678 I ran execute_bash `devctl -- git status` "
                        "which exited with code 127 (devctl: command not found), then `which devctl` "
                        "exited with code 1, then `devctl --help` before running ~/.local/bin/devctl."
                    ),
                },
            ],
        }
        audit_records = [
            {"sid": "deadbeef12345678", "op": "run-argv", "exit_code": 0},
        ]
        gap = detect_sandbox_devd_gap(chat, audit_records)
        self.assertEqual(gap["detected_sid"], "deadbeef12345678")
        self.assertEqual(gap["devd_hits"], 1)
        self.assertTrue(gap["flagged"])
        self.assertIn("missing_path_devctl", gap["warmup_patterns"])
        self.assertIn("help_or_version_probe", gap["warmup_patterns"])

    def test_l3_done_task_sampling_detects_recurring_warmup_and_deduplicates_across_ticks(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            _setup_accounts(root, names=("pro",))
            store = TaskStore(root=root)

            # Seed 2 DONE user tasks + 1 DONE META task (META must be ignored)
            t1_chat_id = "aaaa1111bbbb2222"
            t2_chat_id = "cccc3333dddd4444"
            (root / "tasks.json").write_text(
                json.dumps({
                    "version": 1,
                    "tasks": {
                        "t_done01": {
                            "task_id": "t_done01",
                            "account": "pro",
                            "chat_url": f"https://gemini.google.com/app/{t1_chat_id}",
                            "status": "RELEASED",
                            "created_at": "2026-12-27T01:00:00Z",
                            "updated_at": "2026-12-27T01:05:00Z",
                        },
                        "t_done02": {
                            "task_id": "t_done02",
                            "account": "pro",
                            "chat_url": f"https://gemini.google.com/app/{t2_chat_id}",
                            "status": "RELEASED",
                            "created_at": "2026-12-27T02:00:00Z",
                            "updated_at": "2026-12-27T02:05:00Z",
                        },
                    },
                }),
                encoding="utf-8",
            )
            chats_dir = root / "accounts" / "pro" / "history" / "chats"
            chats_dir.mkdir(parents=True, exist_ok=True)
            for cid, sid in ((t1_chat_id, "aa11bb22cc33dd44"), (t2_chat_id, "ee55ff66aa77bb88")):
                (chats_dir / f"{cid}.json").write_text(
                    json.dumps({
                        "chat_id": cid,
                        "sid": sid,
                        "turns": [
                            {"turn_index": 0, "role": "user", "markdown": "Execute mission"},
                            {
                                "turn_index": 1,
                                "role": "model",
                                "markdown": "Cold-start warmup",
                                "tool_calls": [
                                    {"tool": "execute_bash", "command": "devctl -- git status", "exit_code": 127, "stderr": "devctl: command not found"},
                                    {"tool": "execute_bash", "command": "which devctl", "exit_code": 1},
                                    {"tool": "execute_bash", "command": "ls ~/.local/bin", "exit_code": 0},
                                    {"tool": "execute_bash", "command": "~/.local/bin/devctl -- git status", "exit_code": 0},
                                ],
                            },
                        ],
                    }),
                    encoding="utf-8",
                )

            missions = [
                {"id": "USR-1", "status": "DONE", "attempts": 1, "last_task_id": "t_done01", "completed_at": "2026-12-27T01:05:00Z"},
                {"id": "USR-2", "status": "DONE", "attempts": 1, "last_task_id": "t_done02", "completed_at": "2026-12-27T02:05:00Z"},
                {"id": "META-9", "status": "DONE", "attempts": 1, "last_task_id": "t_meta09", "completed_at": "2026-12-27T02:10:00Z"},
            ]
            _write_state(root, [], missions)
            audit_path = root / "devd_audit.jsonl"
            audit_path.write_text(
                "\n".join([
                    json.dumps({"sid": "aa11bb22cc33dd44", "op": "run-argv", "exit_code": 0}),
                    json.dumps({"sid": "ee55ff66aa77bb88", "op": "run-argv", "exit_code": 0}),
                ]) + "\n",
                encoding="utf-8",
            )

            sample = sample_recent_done_tasks(root, opts={"devd_audit_path": str(audit_path)})
            self.assertEqual(sample["sampled_count"], 2)
            self.assertEqual(sample["flagged_count"], 2)
            self.assertTrue(sample["silent_friction_alert"])
            self.assertIn("missing_path_devctl", sample["recurring_warmup_patterns"])
            self.assertTrue(sample["proposed_fixes"])
            self.assertTrue(all(len(f) <= 120 for f in sample["proposed_fixes"]))

            # L3 fires on silent_friction_detected even with only 2 DONE missions (below batch=10, 100% first-pass)
            stubs = {"pro": _AcctStub("pro")}
            cf = _FakeClient(stubs)
            res = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res["triggered"])
            self.assertEqual(res["trigger"], "silent_friction_detected")
            self.assertEqual(res["silent_friction"]["flagged_count"], 2)
            prompt = stubs["pro"].created[0][1]
            self.assertIn("SILENT_FRICTION_DONE_SAMPLE", prompt)
            self.assertIn("sample 1-2 recent DONE tasks (first 3 turns)", prompt)
            self.assertIn("minimal concise SKILL.md / bootstrap fixes", prompt)

            # Next tick must NOT re-trigger on the already-sampled DONE tasks
            res2 = run_trajectory_audit(store, opts={"devd_audit_path": str(audit_path)}, client_factory=cf)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["reason"], "batch_threshold_not_met")

class TestL3UnlimitedCaps(unittest.TestCase):
    def test_defaults_are_unlimited_zero(self):
        from task.meta_audit import DEFAULT_MAX_RUNS, _default_state
        from task.meta_efficacy import DEFAULT_MAX_BATCH_RUNS_24H, DEFAULT_MAX_REACTIVE_RUNS_24H

        self.assertEqual(DEFAULT_MAX_BATCH_RUNS_24H, 0)
        self.assertEqual(DEFAULT_MAX_REACTIVE_RUNS_24H, 0)
        self.assertEqual(DEFAULT_MAX_RUNS, 0)
        st = _default_state()
        self.assertEqual(st["max_runs"], 0)
        self.assertEqual(st["max_batch_runs_24h"], 0)
        self.assertEqual(st["max_reactive_runs_24h"], 0)

    def test_check_rolling_budget_zero_and_negative_mean_unlimited_while_positive_enforces(self):
        from task.meta_efficacy import check_rolling_budget

        now_ts = 1_800_000_000.0
        many_ts = [int(now_ts - i * 60) for i in range(1, 31)]

        for kind, max_key, ts_key, expected_reason in (
            ("batch", "max_batch_runs_24h", "batch_run_timestamps", "rolling_24h_budget_exhausted"),
            ("reactive", "max_reactive_runs_24h", "reactive_run_timestamps", "reactive_24h_budget_exhausted"),
        ):
            for unlimited_val in (None, 0, -1):
                st = {ts_key: many_ts}
                if unlimited_val is not None:
                    st[max_key] = unlimited_val
                ok, info = check_rolling_budget(st, kind, now_ts)
                self.assertTrue(ok, f"{kind} with {max_key}={unlimited_val} should be unlimited")
                self.assertEqual(info["runs_24h"], 30)
                self.assertEqual(info["max_runs_24h"], 0)

            ok_pos, info_pos = check_rolling_budget({ts_key: many_ts, max_key: 5}, kind, now_ts)
            self.assertFalse(ok_pos)
            self.assertEqual(info_pos["reason"], expected_reason)
            self.assertEqual(info_pos["runs_24h"], 30)
            self.assertEqual(info_pos["max_runs_24h"], 5)

            ok_under, info_under = check_rolling_budget({ts_key: many_ts[:2], max_key: 5}, kind, now_ts)
            self.assertTrue(ok_under)
            self.assertEqual(info_under["runs_24h"], 2)
            self.assertEqual(info_under["max_runs_24h"], 5)


class TestPrepareSentinelFlagGuard(unittest.TestCase):
    def _seed_sentinel(self, root: pathlib.Path, created_at: str, chat_id: str, status_doc: dict):
        _setup_accounts(root, names=("pro",))
        chat_url = f"https://gemini.google.com/app/{chat_id}"
        store = TaskStore(root=root)
        (root / "tasks.json").write_text(
            json.dumps({
                "version": 1,
                "tasks": {
                    "t_sent01": {
                        "task_id": "t_sent01",
                        "account": "pro",
                        "lease_id": "ls_sent01",
                        "chat_url": chat_url,
                        "role": "meta_audit",
                        "title": "GTask L3 Trajectory Miner",
                        "status": "ACTIVE",
                        "created_at": created_at,
                        "updated_at": created_at,
                    },
                },
            }),
            encoding="utf-8",
        )
        (root / "meta_audit_state.json").write_text(
            json.dumps({"last_task_id": "t_sent01"}),
            encoding="utf-8",
        )
        status_path = root / "accounts" / "pro" / "state" / "status.json"
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text(json.dumps(status_doc), encoding="utf-8")
        stubs = {
            "pro": _AcctStub(
                "pro",
                leases={
                    "ls_sent01": {
                        "lease_id": "ls_sent01",
                        "chat_url": chat_url,
                        "status": "TURN_COMPLETED",
                        "turn_seq": 1,
                    },
                },
            ),
        }
        return store, stubs, _FakeClient(stubs)

    def test_skips_flagged_or_waiting_sentinel_within_max_age(self):
        from task.meta_audit import _prepare_sentinel

        chat_id = "aaaa1111bbbb2222"
        chat_url = f"https://gemini.google.com/app/{chat_id}"
        fresh_ts = _now_iso()
        cases = (
            ("sidebar_hot", {"sidebar_hot": [{"chat_id": chat_id, "priority": 2}]}),
            ("waiting_approval", {"tabs": [{"url": chat_url, "state": "WAITING_APPROVAL"}]}),
            ("stale_flag", {"tabs": [{"intended_url": chat_url, "state": "STALE_FLAG"}]}),
        )
        for label, status_doc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td) / "state"
                root.mkdir(parents=True)
                store, stubs, cf = self._seed_sentinel(root, fresh_ts, chat_id, status_doc)
                busy, rotated = _prepare_sentinel(store, cf)
                self.assertEqual(
                    busy,
                    {"ok": True, "skipped": True, "reason": "sentinel_still_running", "task_id": "t_sent01"},
                )
                self.assertFalse(rotated)
                self.assertEqual(stubs["pro"].released, [])

    def test_rotates_flagged_or_waiting_sentinel_past_max_age(self):
        from task.meta_audit import DEFAULT_MAX_AGE_SEC, _prepare_sentinel

        chat_id = "cccc3333dddd4444"
        chat_url = f"https://gemini.google.com/app/{chat_id}"
        old_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=DEFAULT_MAX_AGE_SEC + 60)
        old_ts = old_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        cases = (
            ("sidebar_hot", {"sidebar_hot": [{"url": chat_url, "priority": 3}]}),
            ("waiting_approval", {"tabs": [{"chat_id": chat_id, "state": "WAITING_APPROVAL"}]}),
            ("stale_flag", {"tabs": [{"url": chat_url, "state": "STALE_FLAG"}]}),
        )
        for label, status_doc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td) / "state"
                root.mkdir(parents=True)
                store, stubs, cf = self._seed_sentinel(root, old_ts, chat_id, status_doc)
                busy, rotated = _prepare_sentinel(store, cf)
                self.assertIsNone(busy)
                self.assertTrue(rotated)
                self.assertEqual(stubs["pro"].released, ["ls_sent01"])

    def test_reuses_unflagged_sentinel_within_max_age(self):
        from task.meta_audit import _prepare_sentinel

        chat_id = "eeee5555ffff6666"
        status_doc = {
            "sidebar_hot": [
                {"chat_id": chat_id, "priority": 1},
                {"chat_id": "9999888877776666", "priority": 3},
            ],
            "tabs": [
                {"chat_id": chat_id, "state": "IDLE"},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "state"
            root.mkdir(parents=True)
            store, stubs, cf = self._seed_sentinel(root, _now_iso(), chat_id, status_doc)
            busy, rotated = _prepare_sentinel(store, cf)
            self.assertIsNone(busy)
            self.assertFalse(rotated)
            self.assertEqual(stubs["pro"].released, [])


if __name__ == "__main__":
    unittest.main()
