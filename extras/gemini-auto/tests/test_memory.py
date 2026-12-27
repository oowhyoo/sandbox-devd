import datetime
import json
import pathlib
import tempfile
import time
import unittest

from task.memory import (
    DEFAULT_MAX_INJECT_CHARS,
    MemoryStore,
    build_prompt_memory_block,
    distill_avoidance_rule,
    format_recall_block,
    get_memory_summary,
    normalize_repo_path,
    recall_playbooks,
    record_episode,
    record_mission_outcome,
    run_memory_maintenance,
)


def _seed_verified_playbooks(store: MemoryStore) -> list:
    now_iso = "2026-12-26T06:00:00Z"
    playbooks = [
        {
            "id": "PB-01",
            "repos": ["*"],
            "tags": ["devctl", "policy", "unittest", "edit", "atomic"],
            "title": "Zero-Deny Atomic devctl Commands",
            "rule": "Avoid &&-chained devctl calls, ./ops/verify-harness.sh, /tmp/ script execution, and unittest discover -p.",
            "category": "policy_deny",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-02",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["extension", "prompt", "quill", "content_lease", "multiline"],
            "title": "Gemini Web Quill Composer Multi-Line Safety",
            "rule": "Bypass execCommand('insertText') for multi-line prompts via Quill <p> fragments and verify textContent.",
            "category": "composer_safety",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-03",
            "repos": ["~/projects/sandbox-devd", "~/projects/doudizhu-assist", "~/projects/leigod-auto-pause"],
            "tags": ["git", "harness", "commit_deferred", "wip", "pre-commit"],
            "title": "Two-Tier Harness Guard & User WIP Preservation",
            "rule": "Never bypass pre-commit hooks (--no-verify); respect commit_deferred and preserve user WIP untouched.",
            "category": "harness_guard",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-04",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["docker", "sandbox", "reload", "extension", "lease"],
            "title": "Alternate-Sandbox-Only Container Reload",
            "rule": "Never restart the Docker container hosting your active session or active_leases > 0; reload alternate idle sandbox.",
            "category": "sandbox_safety",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-05",
            "repos": ["*"],
            "tags": ["quota", "routing", "model", "efficiency", "weekly"],
            "title": "Model Tiering & Reset-Window Quota ROI",
            "rule": "Route doc sync and sentinel checks to helium; reserve neon for complex debugging and burn expiring weekly headroom.",
            "category": "quota_roi",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-06",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["lease", "reuse", "commander", "observer", "store", "title"],
            "title": "Immutable Role & Tracked Task ID Reuse",
            "rule": "Persist requested_title + role and resolve active control-plane sessions via tracked task_id before title.",
            "category": "lease_identity",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-07",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["extension", "sidenav", "hub", "backoff", "bg_pool"],
            "title": "Persistent SW Backoff & Hydration Grace Window",
            "rule": "Persist sidenav backoff in chrome.storage.session, add 12s hydration grace, and widen healthy idle hub reload.",
            "category": "extension_stability",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-08",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["concurrency", "lock", "atomic", "jsonl", "patrol", "missions"],
            "title": "File-Locked Re-Read Merge & Bounded Atomic JSONL",
            "rule": "Guard shared JSON mutations with _FileLock + re-read/merge and cap JSONL tails with write_text_atomic.",
            "category": "state_integrity",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-09",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["bridge", "guard", "idle_timeout", "ttl", "keepalive"],
            "title": "Refresh last_activity_ts on Guard Wake & Proactive TTL Renewal",
            "rule": "Refresh both mode_started_ts and last_activity_ts on wake/reload and proactively renew guard TTL.",
            "category": "bridge_reliability",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
        {
            "id": "PB-10",
            "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
            "tags": ["queue", "dag", "scheduling", "missions", "starvation"],
            "title": "Non-Starving Priority Queue & Single-Source-of-Truth State",
            "rule": "Iterate past repo-blocked missions in priority order and treat missions.json as single source of truth.",
            "category": "orchestration",
            "hits": 0,
            "helped": 0,
            "active": True,
            "created_at": now_iso,
            "updated_at": now_iso,
        },
    ]
    store.dir.mkdir(parents=True, exist_ok=True)
    doc = {"version": 1, "updated_at": now_iso, "playbooks": playbooks}
    store.playbooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return playbooks


class MemorySystemUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = MemoryStore(root=self.root)
        _seed_verified_playbooks(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def test_deterministic_top3_recall_and_budget_cap(self):
        mission = {
            "id": "M_TEST",
            "repo": "~/projects/sandbox-devd/extras/gemini-auto",
            "tags": ["extension", "sidenav", "backoff"],
            "title": "Fix hub reload sidenav storm",
            "objective": "Persist backoff in chrome.storage.session and avoid restarting own docker container.",
            "done_criteria": "Run atomic unittest via devctl without policy deny.",
        }
        first = recall_playbooks(
            repo=mission["repo"],
            tags=mission["tags"],
            query_text=mission["title"] + " " + mission["objective"],
            top_k=3,
            root=self.root,
        )
        second = recall_playbooks(
            repo=mission["repo"],
            tags=mission["tags"],
            query_text=mission["title"] + " " + mission["objective"],
            top_k=3,
            root=self.root,
        )
        self.assertEqual([p["id"] for p in first], [p["id"] for p in second])
        self.assertEqual(len(first), 3)
        self.assertEqual(first[0]["id"], "PB-07")

        block = build_prompt_memory_block(mission, root=self.root, top_k=3, max_chars=420, mark_hits=True)
        self.assertGreaterEqual(block["count"], 1)
        self.assertLessEqual(block["count"], 3)
        self.assertLessEqual(block["chars"], 420)
        self.assertNotIn("\n", block["text"])
        self.assertNotIn("...", block["text"])
        self.assertTrue(block["text"].startswith(f"[Memory Top-{block['count']}] "))

        # Verify hits incremented atomically for recalled playbooks only
        doc = self.store.load_playbooks()
        hits_by_id = {p["id"]: p["hits"] for p in doc["playbooks"]}
        for pid in block["playbook_ids"]:
            self.assertEqual(hits_by_id[pid], 1)

    def test_repo_normalization_and_parent_matching(self):
        home_sub = str(pathlib.Path.home() / "projects" / "doudizhu-assist")
        self.assertEqual(normalize_repo_path(home_sub), "~/projects/doudizhu-assist")
        recalled = recall_playbooks(
            repo=home_sub,
            tags=["git", "wip", "commit_deferred"],
            top_k=3,
            root=self.root,
        )
        ids = [p["id"] for p in recalled]
        self.assertIn("PB-03", ids)
        self.assertNotIn("PB-02", ids)
        self.assertNotIn("PB-07", ids)

    def test_reflexion_recorder_distills_deduplicates_and_caps_episodes(self):
        res1 = record_episode(
            {
                "kind": "policy_deny",
                "mission_id": "M99",
                "task_id": "t_abc123",
                "repo": "*",
                "summary": "Blocked with POLICY_DECISION_DENY when running &&-chained devctl command.",
                "tags": ["devctl", "policy"],
            },
            root=self.root,
            promote=True,
        )
        self.assertTrue(res1["created"])
        pb_id = res1["promoted_playbook_id"]
        self.assertTrue(pb_id.startswith("PB-R"))

        # Recording same failure again deduplicates and bumps recurrence instead of duplicating playbook
        res2 = record_episode(
            {
                "kind": "policy_deny",
                "mission_id": "M100",
                "task_id": "t_def456",
                "repo": "*",
                "summary": "POLICY_DECISION_DENY on &&-chained devctl invocation again.",
                "tags": ["devctl"],
            },
            root=self.root,
            promote=True,
        )
        self.assertFalse(res2["created"])
        self.assertEqual(res2["promoted_playbook_id"], pb_id)

        doc = self.store.load_playbooks()
        promoted = next(p for p in doc["playbooks"] if p["id"] == pb_id)
        self.assertEqual(promoted["recurrence"], 2)

        # Verify episode ring-buffer cap via atomic write
        for i in range(12):
            self.store.record_episode(
                {"kind": "task_failure", "repo": "*", "summary": f"Synthetic error {i}", "avoidance_rule": f"Avoid synthetic {i}"},
                promote=False,
                max_episodes=5,
            )
        eps = self.store.load_episodes(limit=20)
        self.assertEqual(len(eps), 5)
        self.assertIn("Synthetic error 11", eps[-1]["summary"])

    def test_hit_helped_tracking_and_pruning_ineffective_and_stale(self):
        # Make PB-09 ineffective: 6 hits, 0 helped (0% < 20%)
        for _ in range(6):
            self.store.record_hits(["PB-09"])
        # Make PB-05 helpful: 5 hits, 4 helped (80% >= 20%)
        for _ in range(5):
            self.store.record_hits(["PB-05"])
        for _ in range(4):
            record_mission_outcome(["PB-05"], helped=True, root=self.root)

        # Make PB-02 stale: 45 days old with 0 helped
        stale_ts = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=45)
        ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        doc = self.store.load_playbooks()
        for pb in doc["playbooks"]:
            if pb["id"] == "PB-02":
                pb["created_at"] = stale_ts
                pb["updated_at"] = stale_ts
                pb.pop("last_hit_at", None)
        self.store.playbooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        dry = run_memory_maintenance(root=self.root, dry_run=True)
        self.assertIn("PB-09", dry["prune"]["pruned_ids"])
        self.assertIn("PB-02", dry["prune"]["pruned_ids"])
        self.assertNotIn("PB-05", dry["prune"]["pruned_ids"])

        applied = run_memory_maintenance(root=self.root, dry_run=False)
        self.assertEqual(set(applied["prune"]["pruned_ids"]), {"PB-02", "PB-09"})
        self.assertEqual(applied["prune"]["active_remaining"], 8)

        # Pruned playbooks are excluded from future Top-3 recall
        recalled = recall_playbooks(
            repo="~/projects/sandbox-devd/extras/gemini-auto",
            tags=["bridge", "idle_timeout", "ttl", "quill"],
            top_k=5,
            root=self.root,
        )
        recalled_ids = {p["id"] for p in recalled}
        self.assertNotIn("PB-09", recalled_ids)
        self.assertNotIn("PB-02", recalled_ids)

        summary = get_memory_summary(root=self.root)
        self.assertEqual(summary["playbooks_active"], 8)
        self.assertEqual(summary["playbooks_inactive"], 2)

    def test_distill_reopened_custom_rule(self):
        distilled = distill_avoidance_rule({
            "kind": "reopened",
            "repo": "~/projects/doudizhu-assist",
            "summary": "PR reopened because _BID_BTNS label set diverged from vision/decoder.py",
            "tags": ["vision", "autopilot"],
        })
        self.assertEqual(distilled["repo"], "~/projects/doudizhu-assist")
        self.assertIn("vision", distilled["tags"])
        self.assertIn("Avoid repeating reopened", distilled["rule"])

    def test_format_recall_block_never_dumps_raw_logs(self):
        huge_pb = [{
            "id": "PB-X",
            "title": "Very Long Rule",
            "rule": "X " * 2000,
        }]
        text = format_recall_block(huge_pb, max_chars=200)
        self.assertLessEqual(len(text), 200)
        self.assertNotIn("...", text)


class MemoryHeldOutRegressionEvalTests(unittest.TestCase):
    """Held-out regression eval measuring delta-J recall & avoidance improvement."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = MemoryStore(root=self.root)
        _seed_verified_playbooks(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def test_held_out_eval_measurable_delta_j_over_baseline(self):
        # Held-out benchmark with paraphrased real operational scenarios
        # (no verbatim playbook title copies) across multiple repos.
        held_out_cases = [
            {
                "name": "atomic_devctl_unittest",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["unittest", "policy"],
                "query": "Execute regression suite without triggering devctl command block",
                "expected_ids": {"PB-01"},
            },
            {
                "name": "quill_multiline_delivery",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["quill", "prompt"],
                "query": "Ensure multi-line worker instructions survive browser text insertion",
                "expected_ids": {"PB-02"},
            },
            {
                "name": "wip_preserved_commit_deferred",
                "repo": "~/projects/doudizhu-assist",
                "tags": ["git", "wip"],
                "query": "Sync architecture docs while keeping pre-existing local edits intact under pre-commit drift",
                "expected_ids": {"PB-03"},
            },
            {
                "name": "safe_sandbox_reload",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["docker", "reload"],
                "query": "Activate newly bumped extension without killing own active session container",
                "expected_ids": {"PB-04"},
            },
            {
                "name": "quota_model_tiering",
                "repo": "~",
                "tags": ["quota", "routing"],
                "query": "Balance helium vs neon selection and use expiring weekly capacity",
                "expected_ids": {"PB-05"},
            },
            {
                "name": "control_plane_title_rename",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["commander", "lease"],
                "query": "Prevent duplicate observer or commander spawns when Gemini renames tab headers",
                "expected_ids": {"PB-06"},
            },
            {
                "name": "sidenav_hydration_storm",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["sidenav", "bg_pool"],
                "query": "Stop repeated menu expand failures after idle hub tab refresh",
                "expected_ids": {"PB-07"},
            },
            {
                "name": "atomic_locked_jsonl",
                "repo": "~/projects/sandbox-devd/extras/gemini-auto",
                "tags": ["lock", "jsonl"],
                "query": "Prevent lost updates on shared state and bound growing patrol log size",
                "expected_ids": {"PB-08"},
            },
        ]

        # Baseline: empty memory store (no recall)
        empty_root = self.root / "empty_baseline"
        baseline_hits = 0
        mem_hits = 0
        max_block_chars = 0

        for case in held_out_cases:
            base_recalled = recall_playbooks(
                repo=case["repo"], tags=case["tags"], query_text=case["query"], top_k=3, root=empty_root
            )
            if any(p["id"] in case["expected_ids"] for p in base_recalled):
                baseline_hits += 1

            mem_recalled = recall_playbooks(
                repo=case["repo"], tags=case["tags"], query_text=case["query"], top_k=3, root=self.root
            )
            if any(p["id"] in case["expected_ids"] for p in mem_recalled):
                mem_hits += 1

            block = format_recall_block(mem_recalled, max_chars=DEFAULT_MAX_INJECT_CHARS)
            max_block_chars = max(max_block_chars, len(block))

        j_base = baseline_hits / len(held_out_cases)
        j_mem = mem_hits / len(held_out_cases)
        delta_j = j_mem - j_base

        self.assertEqual(j_base, 0.0)
        self.assertGreaterEqual(j_mem, 0.875, msg=f"Expected >=87.5% recall@3, got {j_mem:.3f}")
        self.assertGreaterEqual(delta_j, 0.875, msg=f"Expected delta-J >= 0.875, got {delta_j:.3f}")
        self.assertLessEqual(max_block_chars, DEFAULT_MAX_INJECT_CHARS)

    def test_reflexion_closed_loop_delta_j_on_unseen_failure(self):
        # Unseen failure in leigod-auto-pause before Reflexion recording
        unseen_mission = {
            "id": "M_LEIGOD_EVAL",
            "repo": "~/projects/leigod-auto-pause",
            "tags": ["wmi", "tray", "process_watcher"],
            "title": "Fix Windows WMI process watcher handle leak",
            "objective": "Avoid leaking COM handles during high-frequency game polling.",
        }
        before = recall_playbooks(
            repo=unseen_mission["repo"],
            tags=unseen_mission["tags"],
            query_text=unseen_mission["title"] + " " + unseen_mission["objective"],
            top_k=3,
            root=self.root,
        )
        j_before = 1.0 if any("wmi" in (p.get("tags") or []) for p in before) else 0.0
        self.assertEqual(j_before, 0.0)

        # Record a reopened/failure episode and verify closed-loop promotion
        ep_res = record_mission_outcome(
            playbook_ids=[],
            helped=False,
            root=self.root,
            failure_event={
                "kind": "reopened",
                "mission_id": "M_LEIGOD_EVAL",
                "repo": "~/projects/leigod-auto-pause",
                "tags": ["wmi", "tray", "process_watcher"],
                "summary": "WMI polling leaked COM handles under rapid game exit/relaunch",
                "avoidance_rule": "Always release WMI enumerator handles in defer/finally and coalesce rapid process polling events.",
            },
        )
        promoted_id = ep_res["episode"]["promoted_playbook_id"]
        self.assertTrue(promoted_id)

        after = recall_playbooks(
            repo=unseen_mission["repo"],
            tags=unseen_mission["tags"],
            query_text=unseen_mission["title"] + " " + unseen_mission["objective"],
            top_k=3,
            root=self.root,
        )
        j_after = 1.0 if any(p["id"] == promoted_id for p in after) else 0.0
        delta_j = j_after - j_before
        self.assertEqual(j_after, 1.0)
        self.assertEqual(delta_j, 1.0)

    def test_pruning_noise_improves_top3_precision_delta_j(self):
        # Inject 3 noisy ineffective playbooks into gemini-auto that share common tags
        now_iso = "2026-12-26T06:00:00Z"
        doc = self.store.load_playbooks()
        for idx in range(1, 4):
            doc["playbooks"].append({
                "id": f"PB-NOISE-{idx}",
                "repos": ["~/projects/sandbox-devd/extras/gemini-auto"],
                "tags": ["extension", "sidenav", "bg_pool", "backoff"],
                "title": f"Noisy Unhelpful Rule {idx}",
                "rule": f"Unhelpful generic tip {idx} that never prevented failures.",
                "hits": 8,
                "helped": 0,
                "active": True,
                "created_at": now_iso,
                "updated_at": now_iso,
            })
        self.store.playbooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        # Mark PB-07 as proven helpful so it competes, then prune noisy entries
        before = recall_playbooks(
            repo="~/projects/sandbox-devd/extras/gemini-auto",
            tags=["extension", "sidenav", "bg_pool", "backoff"],
            top_k=3,
            root=self.root,
        )
        noise_before = sum(1 for p in before if p["id"].startswith("PB-NOISE-"))
        self.assertGreaterEqual(noise_before, 1)

        maint = run_memory_maintenance(root=self.root, now_ts=time.time(), dry_run=False)
        self.assertEqual(
            {"PB-NOISE-1", "PB-NOISE-2", "PB-NOISE-3"}.issubset(set(maint["prune"]["pruned_ids"])),
            True,
        )

        after = recall_playbooks(
            repo="~/projects/sandbox-devd/extras/gemini-auto",
            tags=["extension", "sidenav", "bg_pool", "backoff"],
            top_k=3,
            root=self.root,
        )
        noise_after = sum(1 for p in after if p["id"].startswith("PB-NOISE-"))
        self.assertEqual(noise_after, 0)
        self.assertEqual(after[0]["id"], "PB-07")
        self.assertGreater(noise_before - noise_after, 0)

    def test_delayed_outcome_rehabilitation_hysteresis(self):
        doc = self.store.load_playbooks()
        for pb in doc["playbooks"]:
            if pb["id"] == "PB-05":
                pb.update({"active": False, "hits": 6, "helped": 1, "pruned_reason": "low_help_rate (1/6)", "pruned_at": "2026-12-26T08:29:02Z"})
            elif pb["id"] == "PB-02":
                pb.update({"active": False, "hits": 3, "helped": 2, "pruned_reason": "low_help_rate (0/3)"})
            elif pb["id"] == "PB-09":
                pb.update({"active": False, "hits": 6, "helped": 5})
                pb.pop("pruned_reason", None)
        self.store.playbooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        # 2/6 = 0.333 < 0.50 -> stays pruned; PB-02 hits=3 < 4 -> stays pruned; PB-09 has no pruned_reason -> stays inactive
        record_mission_outcome(["PB-05"], helped=True, root=self.root)
        mid = run_memory_maintenance(root=self.root, dry_run=False)
        self.assertEqual(mid["prune"]["rehabilitated_ids"], [])

        # 3/6 = 0.50 >= 0.50 with hits=6 >= 4 -> dry_run previews, real run reactivates PB-05 only
        record_mission_outcome(["PB-05"], helped=True, root=self.root)
        dry = run_memory_maintenance(root=self.root, dry_run=True)
        self.assertEqual(dry["prune"]["rehabilitated_ids"], ["PB-05"])
        self.assertFalse(next(p for p in self.store.load_playbooks()["playbooks"] if p["id"] == "PB-05")["active"])

        applied = run_memory_maintenance(root=self.root, dry_run=False)
        self.assertEqual(applied["prune"]["rehabilitated_ids"], ["PB-05"])
        self.assertEqual(applied["prune"]["rehabilitated_reasons"]["PB-05"], "delayed_help_rate (3/6)")
        pb5 = next(p for p in self.store.load_playbooks()["playbooks"] if p["id"] == "PB-05")
        self.assertTrue(pb5["active"])
        self.assertNotIn("pruned_reason", pb5)
        self.assertNotIn("pruned_at", pb5)

        # Hysteresis: immediate re-run does not re-prune rehabilitated playbook, and recall includes PB-05
        again = run_memory_maintenance(root=self.root, dry_run=False)
        self.assertNotIn("PB-05", again["prune"]["pruned_ids"])
        recalled_ids = [p["id"] for p in recall_playbooks(repo="*", tags=["quota", "routing"], top_k=3, root=self.root)]
        self.assertIn("PB-05", recalled_ids)


if __name__ == "__main__":
    unittest.main()
