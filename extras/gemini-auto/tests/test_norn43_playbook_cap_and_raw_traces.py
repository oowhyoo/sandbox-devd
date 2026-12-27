import json
import pathlib
import tempfile
import unittest

import task.memory as memory_mod
from task.memory import (
    MemoryStore,
    get_memory_summary,
    record_episode,
    run_memory_maintenance,
)


def _make_pb(
    pb_id: str,
    hits: int = 0,
    helped: int = 0,
    created_at: str = "2026-12-20T00:00:00Z",
    last_helped_at: str = "",
    active: bool = True,
) -> dict:
    pb = {
        "id": pb_id,
        "repos": ["*"],
        "tags": [f"tag_{pb_id.lower()}"],
        "title": f"Playbook {pb_id}",
        "summary": f"Avoid {pb_id}",
        "rule": f"Avoid repeating issue {pb_id}.",
        "category": "general",
        "hits": hits,
        "helped": helped,
        "active": active,
        "created_at": created_at,
        "updated_at": created_at,
    }
    if last_helped_at:
        pb["last_helped_at"] = last_helped_at
    return pb


class TestNorn43PlaybookCap(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = MemoryStore(root=self.root)
        self.store.dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_playbooks(self, playbooks: list) -> None:
        doc = {"version": 1, "updated_at": "2026-12-26T00:00:00Z", "playbooks": playbooks}
        self.store.playbooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    def test_max_active_playbooks_constant_and_no_commit_deferred_distiller(self):
        self.assertEqual(getattr(memory_mod, "MAX_ACTIVE_PLAYBOOKS", None), 12)
        for needles, category, title, rule, tags in memory_mod._KNOWN_DISTILLERS:
            blob = " ".join([*needles, category, title, rule, *tags]).lower()
            self.assertNotIn("commit_deferred", blob)

    def test_promoting_13th_playbook_evicts_lowest_utility_with_cap_evicted_reason(self):
        playbooks = [
            _make_pb(f"PB-{i:02d}", hits=5, helped=4, created_at=f"2026-12-20T00:{i:02d}:00Z")
            for i in range(1, 12)
        ]
        # PB-LOW has lowest utility: (0 + 1) / (4 + 2) = 0.1667
        playbooks.append(_make_pb("PB-LOW", hits=4, helped=0, created_at="2026-12-25T00:00:00Z"))
        self._write_playbooks(playbooks)

        res = record_episode(
            {
                "kind": "task_failure",
                "repo": "~/projects/demo",
                "tags": ["unique_norn43"],
                "summary": "Novel failure requiring a 13th playbook",
                "avoidance_rule": "Always verify schema migrations before running tests.",
            },
            root=self.root,
            promote=True,
        )
        self.assertTrue(res["created"])
        promoted_id = res["promoted_playbook_id"]

        doc = self.store.load_playbooks()
        active = [pb for pb in doc["playbooks"] if pb.get("active", True)]
        self.assertEqual(len(active), 12)
        self.assertIn(promoted_id, {pb["id"] for pb in active})

        evicted = next(pb for pb in doc["playbooks"] if pb["id"] == "PB-LOW")
        self.assertFalse(evicted["active"])
        self.assertEqual(evicted["pruned_reason"], "cap_evicted")
        self.assertTrue(evicted.get("pruned_at"))

        summary = get_memory_summary(root=self.root)
        self.assertEqual(summary["playbooks_active"], 12)
        self.assertEqual(summary["playbooks_cap"], 12)
        self.assertEqual(summary["cap_evictions"], 1)

    def test_cap_eviction_tie_breaks_by_oldest_last_helped_or_created_at(self):
        # All 12 have equal utility: hits=2, helped=1 -> (1+1)/(2+2) = 0.5
        playbooks = [
            _make_pb(
                f"PB-{i:02d}",
                hits=2,
                helped=1,
                created_at=f"2026-12-20T00:{i:02d}:00Z",
                last_helped_at=f"2026-12-24T00:{i:02d}:00Z",
            )
            for i in range(1, 11)
        ]
        # PB-OLD-HELPED has oldest last_helped_at even though created_at is newer
        playbooks.append(
            _make_pb(
                "PB-OLD-HELPED",
                hits=2,
                helped=1,
                created_at="2026-12-25T00:00:00Z",
                last_helped_at="2026-12-19T00:00:00Z",
            )
        )
        # PB-NO-HELPED has no last_helped_at, falls back to created_at = 2026-12-21
        playbooks.append(
            _make_pb(
                "PB-NO-HELPED",
                hits=0,
                helped=0,
                created_at="2026-12-21T00:00:00Z",
            )
        )
        self._write_playbooks(playbooks)

        record_episode(
            {
                "kind": "reopened",
                "repo": "*",
                "tags": ["tiebreak_test"],
                "summary": "Tiebreak failure 1",
                "avoidance_rule": "Avoid tiebreak failure 1.",
            },
            root=self.root,
            promote=True,
        )
        doc = self.store.load_playbooks()
        pb_old = next(pb for pb in doc["playbooks"] if pb["id"] == "PB-OLD-HELPED")
        self.assertFalse(pb_old["active"])
        self.assertEqual(pb_old["pruned_reason"], "cap_evicted")

        # Next promotion should evict PB-NO-HELPED (created_at 2026-12-21 < 2026-12-24 last_helped_at)
        record_episode(
            {
                "kind": "reopened",
                "repo": "*",
                "tags": ["tiebreak_test_2"],
                "summary": "Tiebreak failure 2",
                "avoidance_rule": "Avoid tiebreak failure 2.",
            },
            root=self.root,
            promote=True,
        )
        doc2 = self.store.load_playbooks()
        pb_no_helped = next(pb for pb in doc2["playbooks"] if pb["id"] == "PB-NO-HELPED")
        self.assertFalse(pb_no_helped["active"])
        self.assertEqual(pb_no_helped["pruned_reason"], "cap_evicted")
        self.assertEqual(get_memory_summary(root=self.root)["cap_evictions"], 2)

    def test_rehabilitation_at_cap_evicts_lowest_utility_active(self):
        playbooks = [
            _make_pb(f"PB-{i:02d}", hits=5, helped=4, created_at=f"2026-12-20T00:{i:02d}:00Z")
            for i in range(1, 12)
        ]
        playbooks.append(_make_pb("PB-WEAK", hits=3, helped=0, created_at="2026-12-22T00:00:00Z"))
        rehab_cand = _make_pb("PB-REHAB", hits=6, helped=4, created_at="2026-12-20T00:00:00Z", active=False)
        rehab_cand["pruned_reason"] = "low_help_rate (1/6)"
        playbooks.append(rehab_cand)
        self._write_playbooks(playbooks)

        res = run_memory_maintenance(root=self.root, dry_run=False)
        self.assertIn("PB-REHAB", res["prune"]["rehabilitated_ids"])
        self.assertEqual(res["prune"]["active_remaining"], 12)
        doc = self.store.load_playbooks()
        weak = next(pb for pb in doc["playbooks"] if pb["id"] == "PB-WEAK")
        self.assertFalse(weak["active"])
        self.assertEqual(weak["pruned_reason"], "cap_evicted")


class TestNorn43RawFailureTraceBundle(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name) / "state"
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_collects_verbatim_traces_excludes_404_and_caps_at_five(self):
        from task.trace_bundle import MAX_RAW_TRACES, write_raw_failure_trace_bundle

        missions = [
            {
                "id": "M-REJECT",
                "status": "PENDING",
                "updated_at": "2026-12-27T10:05:00Z",
                "reopen_reason": "L2 Critic REJECT: SPEC_AXIS missing cap_evictions field in get_memory_summary()",
                "last_task_id": "t_rej1",
            },
            {
                "id": "M-INT",
                "status": "NEEDS_MERGE",
                "updated_at": "2026-12-27T10:04:00Z",
                "integration": {
                    "status": "NEEDS_MERGE",
                    "reason": "cherry_pick_conflict",
                    "conflicts": ["task/memory.py"],
                    "error": "error: could not apply 9f1a2b3... CONFLICT (content): Merge conflict in task/memory.py",
                },
            },
            {
                "id": "M-HALT",
                "status": "HALTED",
                "updated_at": "2026-12-27T10:03:00Z",
                "last_halt_reason": "CARD_BLOCKED: unapproved confirmation card on turn 4",
                "last_task_id": "t_halt1",
            },
            {
                "id": "M-OLD-HALT",
                "status": "HALTED",
                "updated_at": "2026-12-27T08:00:00Z",
                "last_halt_reason": "OLD_HALT_SHOULD_BE_DROPPED_BY_TOP5_CAP",
            },
        ]
        (self.root / "missions.json").write_text(json.dumps({"missions": missions}), encoding="utf-8")
        (self.root / "tasks.json").write_text(
            json.dumps({
                "tasks": {
                    "t_task_halt": {
                        "task_id": "t_task_halt",
                        "status": "HALTED",
                        "updated_at": "2026-12-27T10:02:00Z",
                        "halt_reason": "AUTH_REQUIRED: session cookie expired on sandbox-beta",
                    }
                }
            }),
            encoding="utf-8",
        )
        audit_path = self.root / "devd_audit.jsonl"
        audit_rows = [
            {"ts": "2026-12-27T10:06:00Z", "record_kind": "client_timing", "decision": "DENY", "err": "ignored timing"},
            {"ts": "2026-12-27T10:06:01Z", "op": "read_file", "decision": "POLICY_DECISION_DENY", "http_status": 404, "path": "spool/outbox/x.json", "err": "404 file not found"},
            {"ts": "2026-12-27T10:06:02Z", "op": "exec", "decision": "POLICY_DECISION_DENY", "http_status": 403, "cmd_head": "bash -c 'a && b'", "err": "chained shell denied by devd policy"},
            {"ts": "2026-12-27T10:01:00Z", "op": "exec", "decision": "POLICY_DECISION_DENY", "http_status": 403, "cmd_head": "rm -rf /tmp/x", "err": "older deny kept as 5th"},
        ]
        audit_path.write_text("\n".join(json.dumps(r) for r in audit_rows) + "\n", encoding="utf-8")

        res = write_raw_failure_trace_bundle(self.root, devd_audit_path=audit_path)
        out_path = self.root / "audits" / "latest_raw_traces.json"
        self.assertTrue(out_path.is_file())
        self.assertEqual(pathlib.Path(res["path"]), out_path)
        doc = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["trace_count"], MAX_RAW_TRACES)
        self.assertEqual(len(doc["traces"]), 5)

        joined = json.dumps(doc)
        self.assertIn("L2 Critic REJECT: SPEC_AXIS missing cap_evictions field in get_memory_summary()", joined)
        self.assertIn("CONFLICT (content): Merge conflict in task/memory.py", joined)
        self.assertIn("CARD_BLOCKED: unapproved confirmation card on turn 4", joined)
        self.assertIn("AUTH_REQUIRED: session cookie expired on sandbox-beta", joined)
        self.assertIn("chained shell denied by devd policy", joined)
        self.assertNotIn("ignored timing", joined)
        self.assertNotIn("404 file not found", joined)
        self.assertNotIn("OLD_HALT_SHOULD_BE_DROPPED_BY_TOP5_CAP", joined)

    def test_raw_trace_bundle_enforces_12kb_byte_cap_without_paraphrasing(self):
        from task.trace_bundle import MAX_RAW_TRACE_BYTES, write_raw_failure_trace_bundle

        huge_stderr = "STDERR_LINE_" + ("A1B2C3D4" * 2000) + "_TAIL_MARKER"
        missions = [
            {
                "id": f"M-BIG-{i}",
                "status": "NEEDS_MERGE",
                "updated_at": f"2026-12-27T10:0{i}:00Z",
                "integration": {"status": "NEEDS_MERGE", "reason": "cherry_pick_conflict", "error": huge_stderr},
            }
            for i in range(1, 6)
        ]
        (self.root / "missions.json").write_text(json.dumps({"missions": missions}), encoding="utf-8")

        res = write_raw_failure_trace_bundle(self.root, devd_audit_path=self.root / "missing.jsonl")
        out_path = self.root / "audits" / "latest_raw_traces.json"
        raw_bytes = out_path.read_bytes()
        self.assertLessEqual(len(raw_bytes), MAX_RAW_TRACE_BYTES)
        self.assertEqual(res["byte_size"], len(raw_bytes))
        doc = json.loads(raw_bytes.decode("utf-8"))
        self.assertGreaterEqual(len(doc["traces"]), 1)
        # Verbatim slice from original stderr (no lossy paraphrasing)
        first_raw = doc["traces"][0]["raw"]
        self.assertIn(first_raw, huge_stderr)

    def test_l3_meta_audit_writes_raw_traces_and_references_in_stage1_prompt(self):
        from task.meta_audit import _build_meta_prompt_bundle, run_trajectory_audit
        from task.store import TaskStore

        prompt = _build_meta_prompt_bundle(self.root, 1, "manual_force", {})
        self.assertIn("STAGE 1", prompt)
        self.assertIn("latest_raw_traces.json", prompt)
        self.assertIn("snapshot.json", prompt)
        self.assertIn("devctl read_file", prompt)

        (self.root / "missions.json").write_text(
            json.dumps({
                "missions": [{
                    "id": "M-ERR",
                    "status": "HALTED",
                    "updated_at": "2026-12-27T11:00:00Z",
                    "last_halt_reason": "HALT_VERBATIM_CHECK_43",
                }]
            }),
            encoding="utf-8",
        )
        store = TaskStore(self.root)
        captured = {}

        def _fake_cmd_new(_store, task_opts, client_factory=None):
            captured["prompt"] = task_opts["prompt"]
            return {"task_id": "t_l3_test", "account": "acct-a", "model": "neon", "reused": False}

        import unittest.mock as mock
        with mock.patch("task.meta_audit.cmd_new", side_effect=_fake_cmd_new):
            out = run_trajectory_audit(
                store,
                opts={"force": True, "devd_audit_path": str(self.root / "no_audit.jsonl")},
            )
        self.assertTrue(out["ok"])
        self.assertTrue(out["triggered"])
        traces_file = self.root / "audits" / "latest_raw_traces.json"
        self.assertTrue(traces_file.is_file())
        self.assertIn("HALT_VERBATIM_CHECK_43", traces_file.read_text(encoding="utf-8"))
        self.assertIn("latest_raw_traces.json", captured["prompt"])


if __name__ == "__main__":
    unittest.main()
