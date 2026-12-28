import pathlib
import tempfile
import unittest

from task.memory import (
    DEFAULT_MAX_INJECT_CHARS,
    MemoryStore,
    build_prompt_memory_block,
    format_recall_block,
    recall_playbooks,
    record_mission_outcome,
)


def _write_pb_doc(store: MemoryStore, playbooks: list) -> None:
    store.dir.mkdir(parents=True, exist_ok=True)
    import json
    store.playbooks_path.write_text(
        json.dumps({"version": 1, "updated_at": "2026-12-27T00:00:00Z", "playbooks": playbooks}, indent=2),
        encoding="utf-8",
    )


class TestNorn23MemoryPackingAndConflicts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = MemoryStore(root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_greedy_whole_item_packing_zero_ellipsis_truncation(self):
        pbs = [
            {
                "id": "PB-A",
                "title": "First Rule",
                "summary": "Always verify contract seams before refactoring core dispatcher loops.",
                "rule": "Always verify contract seams before refactoring core dispatcher loops. " + ("extra " * 50),
            },
            {
                "id": "PB-B",
                "title": "Second Rule",
                "summary": "Use atomic devctl edit_file calls instead of chained shell redirects.",
                "rule": "Use atomic devctl edit_file calls instead of chained shell redirects. " + ("extra " * 50),
            },
            {
                "id": "PB-C",
                "title": "Third Rule",
                "summary": "Keep extension manifest versions bumped on every JS update.",
                "rule": "Keep extension manifest versions bumped on every JS update. " + ("extra " * 50),
            },
        ]
        # Tight budget that can fit only 1 or 2 whole items, never 3
        tight = format_recall_block(pbs, max_chars=230)
        self.assertTrue(tight.startswith("[Memory Top-2] ") or tight.startswith("[Memory Top-1] "))
        self.assertLessEqual(len(tight), 230)
        self.assertNotIn("...", tight)
        self.assertIn("PB-A", tight)
        self.assertNotIn("PB-C", tight)

        # Standard budget fits all 3 compact <=180-char summaries cleanly without ellipsis
        normal = format_recall_block(pbs, max_chars=DEFAULT_MAX_INJECT_CHARS)
        self.assertTrue(normal.startswith("[Memory Top-3] "))
        self.assertNotIn("...", normal)
        for pid in ("PB-A", "PB-B", "PB-C"):
            self.assertIn(pid, normal)

    def test_wildcard_recall_tightened_against_incidental_overlap(self):
        _write_pb_doc(self.store, [
            {
                "id": "PB-WILD",
                "repos": ["*"],
                "tags": ["quota", "routing"],
                "title": "Wildcard Quota Heuristic",
                "rule": "Balance worker accounts using weighted quota headroom across pools.",
                "active": True,
                "hits": 10,
                "helped": 5,
            },
            {
                "id": "PB-REPO",
                "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
                "tags": ["mission", "prompt"],
                "title": "Repo Prompt Rule",
                "rule": "Keep worker prompt sections cleanly separated.",
                "active": True,
                "hits": 4,
                "helped": 3,
            },
        ])
        # Query shares only one incidental word ("worker") with PB-WILD and zero tags
        recalled = recall_playbooks(
            repo="~/projects/sandbox-devd/extras/gemini-auto",
            tags=["prompt"],
            query_text="Refactor worker prompt formatting",
            top_k=3,
            root=self.root,
        )
        ids = [p["id"] for p in recalled]
        self.assertIn("PB-REPO", ids)
        self.assertNotIn("PB-WILD", ids)

    def test_conflict_filter_skips_avoid_x_when_objective_requires_x(self):
        _write_pb_doc(self.store, [
            {
                "id": "PB-01",
                "repos": ["*"],
                "tags": ["devctl", "harness", "verify"],
                "title": "Zero-Deny Atomic devctl Commands",
                "rule": "Avoid &&-chained devctl calls, ./ops/verify-harness.sh, and /tmp/ script execution.",
                "active": True,
                "hits": 10,
                "helped": 5,
            },
            {
                "id": "PB-03",
                "repos": ["~/projects/sandbox-devd"],
                "tags": ["git", "harness", "commit_deferred"],
                "title": "Two-Tier Harness Guard",
                "rule": "Under commit_deferred, leave verified changes ready for human commit.",
                "active": True,
                "hits": 10,
                "helped": 5,
            },
        ])
        mission = {
            "id": "M-CONF",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "tags": ["devctl", "harness", "git"],
            "title": "Verify harness script and commit",
            "objective": "Run ./ops/verify-harness.sh and fix any failing harness gate.",
            "done_criteria": "Run ./ops/verify-harness.sh with zero errors.",
            "commit_contract_active": True,
        }
        mem = build_prompt_memory_block(
            mission, root=self.root, top_k=3, max_chars=900, mark_hits=True
        )
        self.assertNotIn("PB-01", mem["playbook_ids"])
        self.assertNotIn("PB-03", mem["playbook_ids"])
        self.assertEqual(mem["text"], "")
        conflicts = mem.get("conflicts") or []
        conflict_ids = {c["playbook_id"] for c in conflicts}
        self.assertEqual(conflict_ids, {"PB-01"})
        self.assertTrue(all(c["signal"] == "playbook_conflict" for c in conflicts))

    def test_wildcard_helped_attribution_scoped_prevents_freeriding_above_prune_threshold(self):
        _write_pb_doc(self.store, [
            {
                "id": "PB-WILD-IRREL",
                "repos": ["*"],
                "tags": ["quota", "billing"],
                "title": "Quota Pool Rule",
                "rule": "Watch 5h quota pools before spawning heavy models.",
                "active": True,
                "hits": 5,
                "helped": 0,
            },
            {
                "id": "PB-REPO-REL",
                "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
                "tags": ["prompt"],
                "title": "Prompt Structure Rule",
                "rule": "Place objective before constraints.",
                "active": True,
                "hits": 5,
                "helped": 2,
            },
        ])
        unrelated_mission = {
            "id": "M-UI",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "tags": ["prompt"],
            "title": "Refactor prompt layout",
            "objective": "Put objective first in worker prompt.",
            "done_criteria": "Unit tests pass.",
        }
        res = record_mission_outcome(
            ["PB-WILD-IRREL", "PB-REPO-REL"],
            helped=True,
            root=self.root,
            mission=unrelated_mission,
        )
        doc = self.store.load_playbooks()
        by_id = {p["id"]: p for p in doc["playbooks"]}
        # Repo-scoped playbook gets helped credit; irrelevant wildcard does not
        self.assertEqual(by_id["PB-REPO-REL"]["helped"], 3)
        self.assertEqual(by_id["PB-WILD-IRREL"]["helped"], 0)
        self.assertIn("PB-WILD-IRREL", res.get("skipped_wildcard_ids", []))
        # Prune now removes the free-riding wildcard (0/5 < 0.20)
        pruned = self.store.prune()
        self.assertIn("PB-WILD-IRREL", pruned["pruned_ids"])


class TestNorn23WorkerPromptAndL3Telemetry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_worker_prompt_puts_objective_first_deduplicates_and_suppresses_commit_deferred(self):
        from task.mission import _build_worker_prompt

        mission = {
            "id": "M-STRUCT",
            "title": "Refactor worker prompt",
            "repo": "/tmp/demo-repo",
            "objective": "Put objective first and remove boilerplate.",
            "done_criteria": "Regression tests and harness pass.",
        }
        wt = {"target_path": "/tmp/wt-m-struct", "branch": "mission/m-struct", "worktree_path": "/tmp/wt-m-struct"}
        mem_block = (
            "[Memory Top-2] "
            "PB-03 (Harness Guard): Under commit_deferred, leave verified changes ready for human commit. | "
            "PB-02 (Quill Safety): Use Quill paragraph nodes for multiline prompts."
        )
        prompt = _build_worker_prompt(
            mission, self.root, worktree=wt, repo_state={"commit_deferred": False}, memory_block=mem_block
        )
        # Clean multiline section breaks
        self.assertIn("\n\n", prompt)
        # Mission / Objective / Done Criteria come BEFORE Contract and Playbooks
        idx_obj = prompt.index("Objective:")
        idx_done = prompt.index("Done Criteria")
        idx_contract = prompt.index("Contract:")
        idx_playbooks = prompt.index("Playbooks:")
        self.assertLess(idx_obj, idx_done)
        self.assertLess(idx_done, idx_contract)
        self.assertLess(idx_contract, idx_playbooks)
        # No hardcoded sandbox-devd unittest example or deleted out-of-scope boilerplate
        for banned in (
            "python3 -m unittest",
            "CAPTCHA",
            "sidebar",
            "devd",
            "restart own container",
            "delete data",
            "invoke_subagent",
            "batch cohesive multi-hunk edits",
            "no `&&`",
        ):
            self.assertNotIn(banned, prompt)
        # Deduplicated --no-verify (appears once) and positive Contract preserved
        self.assertEqual(prompt.count("--no-verify"), 1)
        self.assertIn("gtask mission done M-STRUCT", prompt)
        self.assertIn("File-Spool", prompt)
        # commit_deferred playbook suppressed when commit_contract is active
        self.assertIn("commit_contract", prompt)
        self.assertNotIn("commit_deferred", prompt)
        self.assertNotIn("PB-03", prompt)
        self.assertIn("PB-02", prompt)

    def test_compact_summary_avoids_unclosed_parens_and_dangling_prepositions(self):
        from task.prompt_health import clean_compact_text, compact_playbooks_doc

        # Long rule with parenthetical near the 180-char boundary (mirrors PB-11/PB-19)
        paren_rule = (
            "Match agent topology to task structure and keep worker prompts focused on primary verification "
            "while avoiding centralized validation bottlenecks across independent modules (e.g. parallel read-only "
            "subagents for multi-module audits and atomic commits)."
        )
        compact_paren = clean_compact_text(paren_rule, 180)
        self.assertLessEqual(len(compact_paren), 180)
        self.assertEqual(compact_paren.count("("), compact_paren.count(")"))
        self.assertFalse(compact_paren.endswith("(e.g."))

        # Long rule whose word-boundary cut would otherwise end on a dangling preposition (mirrors PB-10)
        prep_rule = (
            "Enforce non-starving priority queuing across isolated mission worktrees and treat the primary "
            "atomic mission store combined with live supervisor status as state authority over stale cache snapshots."
        )
        compact_prep = clean_compact_text(prep_rule, 180)
        self.assertLessEqual(len(compact_prep), 180)
        self.assertNotIn(compact_prep.split()[-1].lower(), {"over", "and", "for", "with", "of", "to"})

        # compact_playbooks_doc repairs existing broken summaries even when <= 180 chars
        doc = {
            "playbooks": [
                {"id": "PB-11", "rule": paren_rule, "summary": "Broken existing summary ending mid-paren (e.g."},
                {"id": "PB-10", "rule": prep_rule, "summary": "Existing summary ending on dangling over"},
            ]
        }
        updated = compact_playbooks_doc(doc)
        self.assertEqual(updated, ["PB-11", "PB-10"])
        self.assertEqual(doc["playbooks"][0]["summary"].count("("), doc["playbooks"][0]["summary"].count(")"))
        self.assertNotEqual(doc["playbooks"][1]["summary"].split()[-1].lower(), "over")

    def test_l3_meta_prompt_bundle_surfaces_prompt_health_metrics_and_alerts(self):
        from task.meta_audit import _build_meta_prompt_bundle
        from task.prompt_health import record_prompt_health_dispatch
        from task.silent_friction import format_prompt_health_summary, summarize_prompt_health

        mission = {
            "id": "M-HEALTH",
            "title": "Short title",
            "objective": "Run ./ops/verify-harness.sh",
            "done_criteria": "All tests pass.",
        }
        bloated_prompt = (
            "Mission M-HEALTH: Short title\n"
            "[Memory Top-1] PB-01 (Rule): Avoid ./ops/verify-harness.sh and truncated...\n"
            + ("boilerplate " * 250)
        )
        rec = record_prompt_health_dispatch(
            self.root,
            mission=mission,
            prompt=bloated_prompt,
            memory_meta={"truncated_count": 1, "conflicts": [{"playbook_id": "PB-01", "signal": "playbook_conflict"}]},
            commit_contract_active=True,
        )
        self.assertGreater(rec["prompt_chars"], 2400)
        self.assertGreater(rec["boilerplate_ratio"], 0.75)
        self.assertGreaterEqual(rec["memory_truncated_count"], 1)
        self.assertGreaterEqual(rec["instruction_conflict_hits"], 1)

        summary = summarize_prompt_health(self.root)
        self.assertEqual(summary["samples"], 1)
        self.assertTrue(summary["prompt_health_alert"])
        self.assertIn("prompt_bloat", summary["alert_reasons"])
        self.assertIn("memory_truncation", summary["alert_reasons"])
        self.assertIn("instruction_conflict", summary["alert_reasons"])
        line = format_prompt_health_summary(summary)
        self.assertIn("PROMPT_HEALTH:", line)
        self.assertIn("memory_truncated_count=1", line)
        self.assertIn("playbook_conflicts=1", line)

        meta_prompt = _build_meta_prompt_bundle(self.root, run_no=1, reason="batch_l3", bundle={})
        self.assertIn("PROMPT_HEALTH:", meta_prompt)
        self.assertIn("memory_truncated_count=1", meta_prompt)
        self.assertIn("instruction_conflict_hits=", meta_prompt)
        self.assertIn("playbook_conflicts=1", meta_prompt)
        self.assertIn("alert=True", meta_prompt)

    def test_pb03_skipped_during_recall_under_commit_contract_and_kept_for_commit_deferred(self):
        from task.prompt_health import analyze_prompt_health
        from task.worker_prompt import _build_worker_prompt

        store = MemoryStore(root=self.root)
        _write_pb_doc(store, [
            {
                "id": "PB-03",
                "repos": ["~/projects/sandbox-devd"],
                "tags": ["git", "harness", "commit_deferred"],
                "title": "Two-Tier Harness Guard",
                "rule": "Under commit_deferred, leave verified changes ready for human commit.",
                "active": True,
                "hits": 10,
                "helped": 5,
            },
            {
                "id": "PB-02",
                "repos": ["~/projects/sandbox-devd"],
                "tags": ["git", "harness"],
                "title": "Quill Safety",
                "rule": "Use Quill paragraph nodes for multiline prompts.",
                "active": True,
                "hits": 8,
                "helped": 6,
            },
        ])
        base_mission = {
            "id": "M-PB03",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "tags": ["git", "harness"],
            "title": "Verify harness and commit",
            "objective": "Fix git harness check and commit verified changes.",
            "done_criteria": "All tests pass.",
        }
        mem_contract = build_prompt_memory_block(
            {**base_mission, "commit_contract_active": True}, root=self.root, mark_hits=False
        )
        self.assertNotIn("PB-03", mem_contract["playbook_ids"])
        self.assertIn("PB-02", mem_contract["playbook_ids"])
        self.assertEqual(mem_contract["conflicts"], [])
        wt = {"target_path": "/tmp/wt/m-pb03", "branch": "mission/m-pb03", "worktree_path": "/tmp/wt/m-pb03"}
        prompt = _build_worker_prompt(
            base_mission, self.root, worktree=wt, repo_state={"commit_deferred": False}, memory_block=mem_contract["text"]
        )
        health = analyze_prompt_health(prompt, base_mission, memory_meta=mem_contract, commit_contract_active=True)
        self.assertEqual(health["instruction_conflict_hits"], 0)

        # commit_deferred is retired: PB-03 is always suppressed even without commit_contract_active
        mem_deferred = build_prompt_memory_block(
            {**base_mission, "commit_contract_active": False}, root=self.root, mark_hits=False
        )
        self.assertNotIn("PB-03", mem_deferred["playbook_ids"])

    def test_worker_prompt_deduplicates_conflict_retry_and_repair_headers_and_trims_boilerplate(self):
        from task.prompt_health import analyze_prompt_health
        from task.worker_prompt import _build_worker_prompt

        mission = {
            "id": "M-DEDUP",
            "title": "Fix critic dedup deadlock, PB-03 recall conflict, and prompt bloat",
            "repo": "/tmp/demo-repo",
            "objective": (
                "Include completed_at in _critic_dedup_key so post-repair mission done gets a fresh Critic dispatch budget; "
                "stop filter_wakes_for_critics from marking exhausted dead critics as handled and transition exhausted "
                "VERIFY_PENDING cards to bounded HALTED/critic_exhausted; skip commit_deferred playbooks during Top-3 recall "
                "under commit_contract_active; deduplicate repair vs merge-conflict headers and trim static worker boilerplate."
            ),
            "done_criteria": (
                "Regression tests cover post-repair Critic dedup reset, critic_exhausted exit and runnable_demand exclusion, "
                "PB-03 recall suppression under commit_contract_active, single deduplicated conflict/repair header, and "
                "control-plane.md systemd alignment; full unittest suite, tests.test_harness_gates, and ./ops/verify-harness.sh PASS."
            ),
            "conflict_context": {
                "integration_branch": "epic/e1",
                "conflicts": ["task/a.py"],
                "retry": 1,
            },
            "repair_context": {
                "round": 1,
                "max_rounds": 2,
                "instructions": "Integration into epic/e1 hit cherry_pick_conflict on task/a.py. Rebase and re-verify.",
            },
        }
        wt = {"target_path": "/tmp/wt/m-dedup", "branch": "mission/m-dedup", "worktree_path": "/tmp/wt/m-dedup"}
        prompt_both = _build_worker_prompt(mission, self.root, worktree=wt, repo_state={"commit_deferred": False})
        self.assertIn("[Integration Repair Round 1/2:", prompt_both)
        self.assertNotIn("[Merge Conflict Retry #1:", prompt_both)

        # Without repair_context, legacy conflict_context header still renders
        mission_conflict_only = {k: v for k, v in mission.items() if k != "repair_context"}
        prompt_conflict_only = _build_worker_prompt(mission_conflict_only, self.root, worktree=wt, repo_state={"commit_deferred": False})
        self.assertIn("[Merge Conflict Retry #1:", prompt_conflict_only)
        self.assertNotIn("[Integration Repair Round", prompt_conflict_only)

        # Standard mission without repair/conflict context stays under 450 fixed overhead chars
        clean_mission = {
            **{k: v for k, v in mission.items() if k not in ("repair_context", "conflict_context")},
            "task_type": "audit",
        }
        prompt_clean = _build_worker_prompt(clean_mission, self.root, worktree=wt, repo_state={"commit_deferred": False})
        health = analyze_prompt_health(
            prompt_clean, clean_mission, memory_meta={"conflicts": [], "truncated_count": 0}, commit_contract_active=True
        )
        self.assertLess(health["boilerplate_ratio"], 0.45)
        self.assertLessEqual(health["fixed_overhead_chars"], 450)
        self.assertNotIn("prompt_bloat", health["alerts"])

    def test_fixed_overhead_chars_gates_bloat_without_false_flagging_short_tasks(self):
        from task.prompt_health import (
            analyze_prompt_health,
            format_prompt_health_summary,
            record_prompt_health_dispatch,
            summarize_prompt_health,
        )
        from task.worker_prompt import _build_worker_prompt

        short_mission = {
            "id": "M-SHORT",
            "task_type": "doc",
            "title": "Fix typo",
            "repo": "/tmp/demo-repo",
            "objective": "Fix typo in README.",
            "done_criteria": "README updated.",
        }
        wt = {"target_path": "/tmp/wt/m-short", "branch": "mission/m-short", "worktree_path": "/tmp/wt/m-short"}
        mem_block = "[Memory Top-1] PB-02 (Quill Safety): Use Quill paragraph nodes for multiline prompts."
        prompt = _build_worker_prompt(
            short_mission,
            self.root,
            worktree=wt,
            repo_state={"commit_deferred": False},
            memory_block=mem_block,
        )
        health = analyze_prompt_health(prompt, short_mission, commit_contract_active=True)
        # Even though ratio > 0.75 on a tiny task, fixed_overhead_chars <= 450 so prompt_bloat does NOT fire
        self.assertGreater(health["boilerplate_ratio"], 0.75)
        self.assertLessEqual(health["fixed_overhead_chars"], 450)
        self.assertNotIn("prompt_bloat", health["alerts"])

        rec = record_prompt_health_dispatch(self.root, short_mission, prompt, commit_contract_active=True)
        self.assertEqual(rec["fixed_overhead_chars"], health["fixed_overhead_chars"])
        summary = summarize_prompt_health(self.root)
        self.assertEqual(summary["avg_fixed_overhead_chars"], health["fixed_overhead_chars"])
        self.assertEqual(summary["max_fixed_overhead_chars"], health["fixed_overhead_chars"])
        self.assertFalse(summary["prompt_health_alert"])
        self.assertIn(f"fixed_overhead={health['fixed_overhead_chars']}", format_prompt_health_summary(summary))

        # Slimmed baseline overhead (818-939 chars, <= 1000) does NOT trigger prompt_bloat
        baseline_template = prompt + "\n\n" + ("static_pad " * 45)
        baseline_health = analyze_prompt_health(baseline_template, short_mission, commit_contract_active=True)
        self.assertGreater(baseline_health["fixed_overhead_chars"], 800)
        self.assertLessEqual(baseline_health["fixed_overhead_chars"], 1000)
        self.assertNotIn("prompt_bloat", baseline_health["alerts"])

        # Static overhead > 1000 chars still triggers prompt_bloat even when total chars <= 2400
        bloated_template = prompt + "\n\n" + ("static_pad " * 65)
        bloated_health = analyze_prompt_health(bloated_template, short_mission, commit_contract_active=True)
        self.assertGreater(bloated_health["fixed_overhead_chars"], 1000)
        self.assertIn("prompt_bloat", bloated_health["alerts"])


if __name__ == "__main__":
    unittest.main()
