import json
import pathlib
import tempfile
import unittest
from unittest import mock

from history.store import HistoryStore
from task.meta_audit import META_STATE_FILE
from task.patrol import cmd_patrol
from task.prompt_health import analyze_prompt_health, record_prompt_health_dispatch
from task.service import cmd_export
from task.silent_friction import summarize_prompt_health
from task.store import TaskStore


class _FakeHistoryClient:
    def __init__(self, payload: dict):
        self._payload = payload

    def export_chat(self, chat_id: str, timeout_ms: int = 15000, scroll_timeout_ms: int = 360000):
        return 200, self._payload


class TestNorn40SentinelPromptExport(unittest.TestCase):
    def _seed_account(self, root: pathlib.Path, name: str = "pro") -> None:
        (root / "accounts" / name).mkdir(parents=True, exist_ok=True)
        (root / "accounts" / name / "account.json").write_text(
            json.dumps({"name": name, "vnc_port": 6081}), encoding="utf-8"
        )
        (root / "config.json").write_text(
            json.dumps({"default_account": name, "accounts": {name: {"vnc_port": 6081}}}),
            encoding="utf-8",
        )

    def test_cmd_patrol_same_tick_critic_dispatch_suppresses_verify_pending_deadlock(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            store.create_task({"task_id": "t_dead", "status": "RELEASED", "role": "critic", "account": "pro"})
            (root / "missions.json").write_text(
                json.dumps({
                    "missions": [
                        {"id": "M-STALL", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": "2020-01-01T00:00:00Z"},
                    ]
                }),
                encoding="utf-8",
            )
            (root / META_STATE_FILE).write_text(
                json.dumps({"critic_history": {"M-STALL:1:verify_pending": {"task_id": "t_dead", "ts": 1000}}}),
                encoding="utf-8",
            )

            seen_sentinels = []

            def _fake_reactive(_store, _supervised, _anoms, client_factory=None, sentinel=None):
                seen_sentinels.append(sentinel)
                if isinstance(sentinel, dict) and sentinel.get("triggered"):
                    return {"triggered": True, "reason": sentinel.get("trigger_reason")}
                return {"triggered": False, "skipped": True, "reason": "no_trigger"}

            fake_supervised = {
                "ok": True,
                "dispatched": [],
                "critics_dispatched": [
                    {
                        "mission_id": "M-STALL",
                        "triggered": True,
                        "skipped": False,
                        "ok": True,
                        "task_id": "t_fresh_critic",
                    }
                ],
                "wakes_dispatched": [],
            }

            with mock.patch("task.patrol.reconcile_live_leases", return_value={"reaped_task_ids": []}), \
                mock.patch("task.patrol.list_account_snapshots", return_value=[]), \
                mock.patch("task.patrol.reconcile_challenge_vnc", return_value={"by_account": {}, "needs_human_action": False, "actions": []}), \
                mock.patch("task.patrol._inspect_active_tasks", return_value=([], [])), \
                mock.patch("task.patrol.cmd_prune", return_value={"reclaimed_ids": []}), \
                mock.patch("task.patrol.run_mission_tick", return_value=fake_supervised), \
                mock.patch("task.patrol.maybe_trigger_reactive_meta_audit", side_effect=_fake_reactive), \
                mock.patch("task.sentinel.poll_mini_observer_and_escalate", return_value=None), \
                mock.patch("task.sentinel.trigger_mini_observer", return_value={"triggered": False, "skipped": True}), \
                mock.patch("task.patrol.write_snapshot_file", return_value=None):
                res = cmd_patrol(store, opts={"supervise": True}, client_factory=lambda *a, **k: object())

            self.assertFalse(res["sentinel"]["triggered"])
            self.assertEqual(res["sentinel"]["trigger_reason"], "")
            self.assertEqual(res["sentinel"]["findings"], [])
            self.assertEqual(len(seen_sentinels), 1)
            self.assertFalse(seen_sentinels[0]["triggered"])
            self.assertFalse(res["reactive_meta"]["triggered"])

    def test_cmd_patrol_partial_critic_dispatch_retains_unhandled_deadlock_missions(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            (root / "missions.json").write_text(
                json.dumps({
                    "missions": [
                        {"id": "M-FRESH", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": "2020-01-01T00:00:00Z"},
                        {"id": "M-STILL", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": "2020-01-01T00:00:00Z"},
                    ]
                }),
                encoding="utf-8",
            )
            fake_supervised = {
                "ok": True,
                "dispatched": [],
                "critics_dispatched": [
                    {"mission_id": "M-FRESH", "triggered": True, "skipped": False, "ok": True, "task_id": "t_c1"},
                    {"mission_id": "M-STILL", "skipped": True, "reason": "quota_unavailable"},
                ],
                "wakes_dispatched": [],
            }
            with mock.patch("task.patrol.reconcile_live_leases", return_value={"reaped_task_ids": []}), \
                mock.patch("task.patrol.list_account_snapshots", return_value=[]), \
                mock.patch("task.patrol.reconcile_challenge_vnc", return_value={"by_account": {}, "needs_human_action": False, "actions": []}), \
                mock.patch("task.patrol._inspect_active_tasks", return_value=([], [])), \
                mock.patch("task.patrol.cmd_prune", return_value={"reclaimed_ids": []}), \
                mock.patch("task.patrol.run_mission_tick", return_value=fake_supervised), \
                mock.patch("task.patrol.maybe_trigger_reactive_meta_audit", return_value={"triggered": False}), \
                mock.patch("task.sentinel.poll_mini_observer_and_escalate", return_value=None), \
                mock.patch("task.sentinel.trigger_mini_observer", return_value={"triggered": False, "skipped": True}), \
                mock.patch("task.patrol.write_snapshot_file", return_value=None):
                res = cmd_patrol(store, opts={"supervise": True}, client_factory=lambda *a, **k: object())

            self.assertTrue(res["sentinel"]["triggered"])
            self.assertEqual(res["sentinel"]["trigger_reason"], "l05_sentinel:verify_pending_critic_deadlock")
            self.assertEqual(res["sentinel"]["findings"][0]["mission_ids"], ["M-STILL"])
            self.assertEqual(res["sentinel"]["findings"][0]["count"], 1)

    def test_prompt_health_ignores_non_injected_playbooks_like_pb03(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mission = {
                "id": "M-N40",
                "title": "Fix PB-03 false positive",
                "objective": "Scope prompt_health so excluded playbooks like PB-03 do not alert under commit_contract.",
                "done_criteria": "Regression tests pass.",
                "memory_playbook_ids": ["PB-08", "PB-10", "PB-02"],
            }
            prompt = (
                "Execute Mission M-N40: Fix PB-03 false positive\n\n"
                "Objective: Scope prompt_health so excluded playbooks like PB-03 do not alert under commit_contract.\n\n"
                "Contract:\n"
                "- [commit_contract: commit verified changes on mission/norn-40 (keep hooks; no --no-verify)].\n\n"
                "Playbooks:\n"
                "[Memory Top-3] PB-08 (Atomic JSONL): Use file lock. | "
                "PB-10 (Priority Queue): Avoid head-of-line blocking. | "
                "PB-02 (Quill Safety): Use paragraph nodes."
            )
            mem_meta = {
                "playbook_ids": ["PB-08", "PB-10", "PB-02"],
                "truncated_count": 0,
                "conflicts": [
                    {
                        "signal": "playbook_conflict",
                        "playbook_id": "PB-03",
                        "reason": "commit_deferred_vs_commit_contract",
                        "target": "commit_deferred",
                    }
                ],
            }
            health = analyze_prompt_health(prompt, mission, memory_meta=mem_meta, commit_contract_active=True)
            self.assertEqual(health["playbook_conflict_ids"], [])
            self.assertEqual(health["instruction_conflict_hits"], 0)
            self.assertNotIn("instruction_conflict", health["alerts"])

            record_prompt_health_dispatch(root, mission, prompt, memory_meta=mem_meta, commit_contract_active=True)
            summary = summarize_prompt_health(root)
            self.assertEqual(summary["instruction_conflict_hits"], 0)
            self.assertEqual(summary["playbook_conflict_count"], 0)
            self.assertNotIn("instruction_conflict", summary["alert_reasons"])

            # When PB-03 IS actually injected in memory_playbook_ids / prompt text, conflict MUST fire
            injected_prompt = (
                prompt.split("Playbooks:\n")[0]
                + "Playbooks:\n[Memory Top-1] PB-03 (Harness Guard): Under commit_deferred, leave changes for human commit."
            )
            injected_meta = {
                "playbook_ids": ["PB-03"],
                "truncated_count": 0,
                "conflicts": mem_meta["conflicts"],
            }
            bad_health = analyze_prompt_health(
                injected_prompt,
                {**mission, "memory_playbook_ids": ["PB-03"]},
                memory_meta=injected_meta,
                commit_contract_active=True,
            )
            self.assertEqual(bad_health["playbook_conflict_ids"], ["PB-03"])
            self.assertGreaterEqual(bad_health["instruction_conflict_hits"], 1)
            self.assertIn("instruction_conflict", bad_health["alerts"])

    def test_prompt_health_prompt_text_only_extracts_first_playbook_id_on_memory_line(self):
        mission = {
            "id": "M-N40-PROMPT-ONLY",
            "title": "Prompt-text-only playbook detection",
            "objective": "Verify first playbook on [Memory Top-N] line is parsed even when memory_playbook_ids is absent.",
            "done_criteria": "Regression tests pass.",
        }
        mem_meta = {
            "truncated_count": 0,
            "conflicts": [
                {
                    "signal": "playbook_conflict",
                    "playbook_id": "PB-03",
                    "reason": "commit_deferred_vs_commit_contract",
                    "target": "commit_deferred",
                }
            ],
        }
        prompt_with_first_pb03 = (
            "Execute Mission M-N40-PROMPT-ONLY\n\n"
            "Contract:\n"
            "- [commit_contract: commit verified changes on mission/norn-40].\n\n"
            "Playbooks:\n"
            "[Memory Top-2] PB-03 (Harness Guard): Leave edits uncommitted. | "
            "PB-08 (Atomic JSONL): Use file lock."
        )
        health = analyze_prompt_health(
            prompt_with_first_pb03,
            mission,
            memory_meta=mem_meta,
            commit_contract_active=True,
        )
        self.assertEqual(health["playbook_conflict_ids"], ["PB-03"])
        self.assertGreaterEqual(health["instruction_conflict_hits"], 1)
        self.assertIn("instruction_conflict", health["alerts"])

        prompt_without_pb03 = (
            "Execute Mission M-N40-PROMPT-ONLY\n\n"
            "Contract:\n"
            "- [commit_contract: commit verified changes on mission/norn-40].\n\n"
            "Playbooks:\n"
            "[Memory Top-2] PB-08 (Atomic JSONL): Use file lock. | "
            "PB-10 (Priority Queue): Avoid head-of-line blocking."
        )
        clean_health = analyze_prompt_health(
            prompt_without_pb03,
            mission,
            memory_meta=mem_meta,
            commit_contract_active=True,
        )
        self.assertEqual(clean_health["playbook_conflict_ids"], [])
        self.assertEqual(clean_health["instruction_conflict_hits"], 0)
        self.assertNotIn("instruction_conflict", clean_health["alerts"])

    def test_gtask_export_rejects_zero_turn_stub_instead_of_reporting_exported(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._seed_account(root)
            store = TaskStore(root=root)
            cid = "0123456789abcdef"
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_001",
                "chat_url": f"https://gemini.google.com/app/{cid}",
                "status": "ACTIVE",
            })

            empty_payload = {
                "ok": True,
                "chat": {"chat_id": cid, "title": "Empty DOM stub", "turns": [], "complete": True},
            }
            res = cmd_export(
                store,
                rec["task_id"],
                opts={"delay_range": "0,0"},
                history_client_factory=lambda *a: _FakeHistoryClient(empty_payload),
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["exported"], [])
            self.assertEqual(len(res["failed"]), 1)
            self.assertEqual(res["failed"][0]["chat_id"], cid)
            self.assertEqual(res["failed"][0]["code"], "ERR_EMPTY_EXPORT")

            hstore = HistoryStore(root / "accounts" / "pro" / "history")
            self.assertFalse(hstore.is_exported(cid))
            self.assertIsNone(hstore.load_exported_chat(cid))

            # Pre-existing 0-turn stub on disk must NOT be skipped as exported
            hstore.save_exported_chat({"chat_id": cid, "title": "Stale stub", "turns": [], "complete": True})
            self.assertFalse(hstore.is_exported(cid))

            # Non-empty export succeeds normally
            good_payload = {
                "ok": True,
                "chat": {
                    "chat_id": cid,
                    "title": "Real chat",
                    "turns": [{"turn_index": 0, "role": "user", "markdown": "hello"}],
                    "complete": True,
                },
            }
            res_ok = cmd_export(
                store,
                rec["task_id"],
                opts={"delay_range": "0,0"},
                history_client_factory=lambda *a: _FakeHistoryClient(good_payload),
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["exported"], [cid])
            self.assertEqual(res_ok["failed"], [])
            self.assertTrue(hstore.is_exported(cid))


if __name__ == "__main__":
    unittest.main()
