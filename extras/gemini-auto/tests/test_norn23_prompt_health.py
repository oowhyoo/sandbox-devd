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
        self.assertEqual(conflict_ids, {"PB-01", "PB-03"})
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
        # Mission / Objective / Done Criteria come BEFORE Constraints and Playbooks
        idx_obj = prompt.index("Objective:")
        idx_done = prompt.index("Done Criteria")
        idx_constraints = prompt.index("Constraints")
        idx_playbooks = prompt.index("Playbooks:")
        self.assertLess(idx_obj, idx_done)
        self.assertLess(idx_done, idx_constraints)
        self.assertLess(idx_constraints, idx_playbooks)
        # No hardcoded sandbox-devd unittest example
        self.assertNotIn("python3 -m unittest", prompt)
        # Deduplicated --no-verify (appears at most once)
        self.assertLessEqual(prompt.count("--no-verify"), 1)
        # commit_deferred playbook suppressed when commit_contract is active
        self.assertIn("commit_contract", prompt)
        self.assertNotIn("commit_deferred", prompt)
        self.assertNotIn("PB-03", prompt)
        self.assertIn("PB-02", prompt)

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
        line = format_prompt_health_summary(summary)
        self.assertIn("PROMPT_HEALTH:", line)
        self.assertIn("memory_truncated_count=1", line)

        meta_prompt = _build_meta_prompt_bundle(self.root, run_no=1, reason="batch_l3", bundle={})
        self.assertIn("PROMPT_HEALTH:", meta_prompt)
        self.assertIn("memory_truncated_count=1", meta_prompt)
        self.assertIn("instruction_conflict_hits=", meta_prompt)
        self.assertIn("alert=True", meta_prompt)


class TestNorn23WorkerPromptAndMetaHealth(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_worker_prompt_objective_first_multiline_and_deduplicated(self):
        from task.mission import _build_worker_prompt

        mission = {
            "id": "NORN-23",
            "title": "Refactor worker prompt",
            "repo": "~/projects/other-go-repo",
            "objective": "Put objective first and remove hardcoded unittest boilerplate.",
            "done_criteria": "Go test suite passes cleanly.",
        }
        wt = {"target_path": "/tmp/wt/other-go-repo", "branch": "mission/norn-23"}
        mem_block = (
            "[Memory Top-2] PB-03 (Harness Guard): Under commit_deferred leave uncommitted. "
            "| PB-01 (Atomic devctl): Use single atomic devctl calls without && chains."
        )
        prompt = _build_worker_prompt(
            mission, self.root, worktree=wt, repo_state={"commit_deferred": False}, memory_block=mem_block
        )
        self.assertIn("\n\n", prompt)
        self.assertLess(prompt.index("Objective:"), prompt.index("Done Criteria"))
        self.assertLess(prompt.index("Done Criteria"), prompt.index("[commit_contract:"))
        self.assertLess(prompt.index("Done Criteria"), prompt.index("PB-01"))
        self.assertNotIn("python3 -m unittest", prompt)
        self.assertNotIn("PB-03", prompt)
        self.assertNotIn("commit_deferred", prompt)
        self.assertIn("batch cohesive multi-hunk edits", prompt)
        self.assertIn("invoke_subagent", prompt)
        self.assertIn("gtask mission done NORN-23", prompt)

    def test_prompt_health_dispatch_and_meta_prompt_bundle_surface(self):
        from task.meta_audit import _build_meta_prompt_bundle
        from task.silent_friction import record_prompt_health_dispatch, summarize_prompt_health

        mission = {
            "id": "NORN-23",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "title": "Prompt health test",
            "objective": "Verify prompt health telemetry.",
            "done_criteria": "All tests pass.",
        }
        mem = {
            "truncated_count": 1,
            "conflicts": [{"signal": "playbook_conflict", "playbook_id": "PB-01", "target": "verify-harness.sh"}],
        }
        rec = record_prompt_health_dispatch(
            self.root,
            mission,
            "Execute Mission NORN-23\n\n" + ("boiler " * 400) + "[Memory Top-1] PB-01 (Atomic): Cut...",
            memory_meta=mem,
            commit_contract_active=True,
        )
        self.assertGreater(rec["prompt_chars"], 2400)
        self.assertGreaterEqual(rec["memory_truncated_count"], 1)
        self.assertGreaterEqual(rec["instruction_conflict_hits"], 1)

        summary = summarize_prompt_health(self.root)
        self.assertEqual(summary["samples"], 1)
        self.assertTrue(summary["prompt_health_alert"])

        meta_prompt = _build_meta_prompt_bundle(self.root, 1, "batch_l3", {"prompt_health": summary})
        self.assertIn("PROMPT_HEALTH:", meta_prompt)
        self.assertIn("memory_truncated_count=1", meta_prompt)
        self.assertIn("instruction_conflict_hits=", meta_prompt)
        self.assertIn("alert=True", meta_prompt)


    def test_worker_prompt_orders_objective_first_deduplicates_and_suppresses_commit_deferred(self):
        from task.mission import _build_worker_prompt

        mission = {
            "id": "NORN-23",
            "title": "Refactor worker prompt assembly",
            "repo": "~/projects/other-go-repo",
            "objective": "Put objective and done criteria first.",
            "done_criteria": "All repository tests pass.",
        }
        wt = {"target_path": "/tmp/wt/other-go-repo", "branch": "mission/norn-23"}
        mem_block = (
            "[Memory Top-2] PB-03 (Harness Guard): Under commit_deferred leave changes uncommitted. "
            "| PB-01 (Zero-Deny Atomic devctl Commands): Avoid &&-chained devctl calls."
        )
        prompt = _build_worker_prompt(
            mission,
            self.root,
            worktree=wt,
            repo_state={"commit_deferred": False},
            memory_block=mem_block,
        )
        self.assertIn("\n\n", prompt)
        idx_obj = prompt.index("Objective:")
        idx_done = prompt.index("Done Criteria")
        idx_cc = prompt.index("[commit_contract:")
        idx_mem = prompt.index("PB-01")
        self.assertLess(idx_obj, idx_done)
        self.assertLess(idx_done, idx_cc)
        self.assertLess(idx_done, idx_mem)
        self.assertNotIn("python3 -m unittest", prompt)
        self.assertNotIn("PB-03", prompt)
        self.assertNotIn("commit_deferred", prompt)
        self.assertEqual(prompt.count("--no-verify"), 1)

    def test_prompt_health_dispatch_recorded_and_surfaced_in_l3_meta_prompt(self):
        from task.meta_audit import _build_meta_prompt_bundle
        from task.silent_friction import record_prompt_health_dispatch, summarize_prompt_health

        mission = {
            "id": "NORN-23",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "title": "Prompt health check",
            "objective": "Verify prompt health telemetry.",
            "done_criteria": "Tests pass.",
        }
        mem_meta = {
            "text": "[Memory Top-1] PB-01 (Atomic): Truncated...",
            "playbook_ids": ["PB-01"],
            "truncated_count": 1,
            "conflicts": [{"signal": "playbook_conflict", "playbook_id": "PB-03", "target": "commit_deferred"}],
        }
        bloated_prompt = (
            "Execute Mission NORN-23: Prompt health check.\n\n"
            + ("boilerplate " * 250)
            + "\n\n"
            + mem_meta["text"]
        )
        rec = record_prompt_health_dispatch(
            self.root, mission, bloated_prompt, memory_meta=mem_meta, commit_contract_active=True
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

        meta_prompt = _build_meta_prompt_bundle(self.root, 1, "batch_l3", {"prompt_health": summary})
        self.assertIn("PROMPT_HEALTH:", meta_prompt)
        self.assertIn("memory_truncated_count=1", meta_prompt)
        self.assertIn("instruction_conflict_hits=1", meta_prompt)
        self.assertIn("alert=True", meta_prompt)


if __name__ == "__main__":
    unittest.main()
