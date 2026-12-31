import asyncio
import json
import pathlib
import random
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

from app.bridge import BridgeConfig, ExtensionBridge
from task.anomalies import _card_skip_is_transient, _find_halt_anomaly
from task.service import _apply_lease_update, _apply_send_metadata
from task.store import TaskStore, merge_chat_url


class TestM02CardSkippedAudit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = pathlib.Path(self._tmp.name)
        self.ctx = SimpleNamespace(
            state_dir=self.state_dir,
            events_file=self.state_dir / "events.jsonl",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_historical_approved_card_reemit_after_reload_does_not_halt(self):
        chat_url = "https://gemini.google.com/app/24928a82f56c6764"
        snippet = "Injecting P18 structural card M01c into missions.json"
        self.ctx.events_file.write_text(
            json.dumps({
                "kind": "auto_approved",
                "url": chat_url,
                "epoch": 1798247900.208,
                "snippet": snippet,
            }) + "\n",
            encoding="utf-8",
        )
        (self.state_dir / "diagnostics.jsonl").write_text(
            json.dumps({
                "kind": "card_skipped",
                "reason": "button_disabled",
                "chat_id": "24928a82f56c6764",
                "epoch": 1798248983.814,
                "snippet": snippet,
            }) + "\n",
            encoding="utf-8",
        )
        lease = {"status": "RUNNING", "has_pending_card": False, "is_generating": False, "active_streams": 0}
        self.assertEqual(_find_halt_anomaly(self.ctx, chat_url, lease=lease), {})

    def test_different_unapproved_card_still_halts(self):
        chat_url = "https://gemini.google.com/app/24928a82f56c6764"
        self.ctx.events_file.write_text(
            json.dumps({
                "kind": "auto_approved",
                "url": chat_url,
                "epoch": 1798247900.208,
                "snippet": "Approved earlier card A",
            }) + "\n",
            encoding="utf-8",
        )
        (self.state_dir / "diagnostics.jsonl").write_text(
            json.dumps({
                "kind": "card_skipped",
                "reason": "button_disabled",
                "chat_id": "24928a82f56c6764",
                "epoch": 1798248983.814,
                "snippet": "New genuinely stuck card B",
            }) + "\n",
            encoding="utf-8",
        )
        lease = {"status": "RUNNING", "has_pending_card": False, "is_generating": False, "active_streams": 0}
        hit = _find_halt_anomaly(self.ctx, chat_url, lease=lease)
        self.assertEqual(hit.get("kind"), "card_skipped")
        self.assertEqual(hit.get("reason"), "card_skipped (button_disabled)")

    def test_active_generation_suppresses_stale_button_disabled(self):
        row = {"kind": "card_skipped", "reason": "button_disabled", "epoch": 100.0, "snippet": "Old card"}
        lease_gen = {"status": "RUNNING", "has_pending_card": False, "is_generating": True, "active_streams": 0}
        lease_stream = {"status": "RUNNING", "has_pending_card": False, "is_generating": False, "active_streams": 1}
        self.assertTrue(_card_skip_is_transient(row, 0.0, lease_gen))
        self.assertTrue(_card_skip_is_transient(row, 0.0, lease_stream))


class TestM02BareUrlMonotonicity(unittest.TestCase):
    def test_merge_chat_url_monotonic(self):
        bare = "https://gemini.google.com/app"
        canon = "https://gemini.google.com/app/371cd0830d2034db"
        self.assertEqual(merge_chat_url(bare, canon), canon)
        self.assertEqual(merge_chat_url(canon, bare), canon)
        self.assertEqual(merge_chat_url(canon, ""), canon)
        self.assertEqual(merge_chat_url("", bare), bare)

    def test_reconcile_and_metadata_backfill_bare_app_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(root=pathlib.Path(tmp))
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_1",
                "chat_url": "https://gemini.google.com/app",
                "status": "ACTIVE",
            })
            canon = "https://gemini.google.com/app/570227d88a8a66af"
            released = store.reconcile_account("pro", {"ls_1"}, live_urls={"ls_1": canon})
            self.assertEqual(released, [])
            self.assertEqual(store.get_task(rec["task_id"])["chat_url"], canon)

            # Never downgrade canonical back to bare /app
            store.reconcile_account("pro", {"ls_1"}, live_urls={"ls_1": "https://gemini.google.com/app"})
            self.assertEqual(store.get_task(rec["task_id"])["chat_url"], canon)

            item = {"chat_url": "https://gemini.google.com/app", "steer_count": 0}
            _apply_send_metadata(item, {"chat_url": canon}, "", "")
            self.assertEqual(item["chat_url"], canon)
            _apply_lease_update(item, {"chat_url": "https://gemini.google.com/app"}, "RUNNING", "")
            self.assertEqual(item["chat_url"], canon)

    def test_apply_lease_update_preserves_last_activity_at_on_idle_running_poll(self):
        old_ts = "2026-01-01T00:00:00Z"

        # Idle RUNNING poll (no turn advance, no status change, not busy) -> preserves last_activity_at
        idle_item = {
            "chat_url": "https://gemini.google.com/app/570227d88a8a66af",
            "lease_status": "RUNNING",
            "turn_seq": 2,
            "last_activity_at": old_ts,
            "turn_completed_at": "",
        }
        _apply_lease_update(
            idle_item,
            {"turn_seq": 2, "is_generating": False, "has_pending_card": False, "active_streams": 0},
            "RUNNING",
            "",
        )
        self.assertEqual(idle_item["last_activity_at"], old_ts)

        # Busy RUNNING poll (is_generating=True) -> refreshes last_activity_at
        gen_item = dict(idle_item)
        _apply_lease_update(
            gen_item,
            {"turn_seq": 2, "is_generating": True, "has_pending_card": False, "active_streams": 0},
            "RUNNING",
            "",
        )
        self.assertNotEqual(gen_item["last_activity_at"], old_ts)

        # Busy RUNNING poll (has_pending_card=True) -> refreshes last_activity_at
        card_item = dict(idle_item)
        _apply_lease_update(
            card_item,
            {"turn_seq": 2, "is_generating": False, "has_pending_card": True, "active_streams": 0},
            "RUNNING",
            "",
        )
        self.assertNotEqual(card_item["last_activity_at"], old_ts)

        # Busy RUNNING poll (active_streams=1) -> refreshes last_activity_at
        stream_item = dict(idle_item)
        _apply_lease_update(
            stream_item,
            {"turn_seq": 2, "is_generating": False, "has_pending_card": False, "active_streams": 1},
            "RUNNING",
            "",
        )
        self.assertNotEqual(stream_item["last_activity_at"], old_ts)

        # Turn advances on non-busy RUNNING poll -> refreshes last_activity_at
        turn_item = dict(idle_item)
        _apply_lease_update(
            turn_item,
            {"turn_seq": 3, "is_generating": False, "has_pending_card": False, "active_streams": 0},
            "RUNNING",
            "",
        )
        self.assertNotEqual(turn_item["last_activity_at"], old_ts)

        # Status advances (STARTING -> RUNNING) on non-busy poll -> refreshes last_activity_at
        status_item = dict(idle_item, lease_status="STARTING")
        _apply_lease_update(
            status_item,
            {"turn_seq": 2, "is_generating": False, "has_pending_card": False, "active_streams": 0},
            "RUNNING",
            "",
        )
        self.assertNotEqual(status_item["last_activity_at"], old_ts)


class TestM02SpawnPacing(unittest.TestCase):
    def test_per_sandbox_spawn_pacing_with_jitter_and_isolation(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp)
                cfg_a = BridgeConfig(
                    state_dir=base / "a",
                    ws_token="tok",
                    spawn_min_interval_sec=4.0,
                    spawn_jitter_max_sec=3.0,
                )
                cfg_b = BridgeConfig(
                    state_dir=base / "b",
                    ws_token="tok",
                    spawn_min_interval_sec=4.0,
                    spawn_jitter_max_sec=3.0,
                )
                bridge_a = ExtensionBridge(cfg_a)
                bridge_b = ExtensionBridge(cfg_b)
                now_a = [1000.0]
                sleeps_a = []
                sleeps_b = []

                async def fake_sleep_a(sec):
                    sleeps_a.append(sec)

                async def fake_sleep_b(sec):
                    sleeps_b.append(sec)

                bridge_a._mono_clock = lambda: now_a[0]
                bridge_a._async_sleep = fake_sleep_a
                bridge_a._spawn_rng = random.Random(42)

                bridge_b._mono_clock = lambda: 1000.0
                bridge_b._async_sleep = fake_sleep_b
                bridge_b._spawn_rng = random.Random(42)

                # Concurrent burst of 3 spawns on sandbox A + 1 on sandbox B
                w1, w2, w3, wb = await asyncio.gather(
                    bridge_a._pace_spawn(),
                    bridge_a._pace_spawn(),
                    bridge_a._pace_spawn(),
                    bridge_b._pace_spawn(),
                )
                self.assertEqual(w1, 0.0)
                self.assertEqual(wb, 0.0)
                self.assertEqual(sleeps_b, [])
                self.assertGreaterEqual(w2, 4.0)
                self.assertLessEqual(w2, 7.0)
                self.assertGreaterEqual(w3 - w2, 4.0)
                self.assertLessEqual(w3 - w2, 7.0)
                self.assertEqual(len(sleeps_a), 2)

        asyncio.run(run())

    def test_idempotent_retry_skips_spawn_pacing(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                cfg = BridgeConfig(
                    state_dir=pathlib.Path(tmp),
                    ws_token="tok",
                    spawn_min_interval_sec=5.0,
                    spawn_jitter_max_sec=0.0,
                )
                bridge = ExtensionBridge(cfg)
                pace_calls = []

                async def fake_require_ws(wake=True, renew=False):
                    return False

                async def fake_pace():
                    pace_calls.append(1)
                    return 0.0

                bridge._require_ws_and_env = fake_require_ws
                bridge._pace_spawn = fake_pace
                bridge.idem_cache["create:req-1"] = (201, {"ok": True, "lease_id": "ls_cached"})
                st, doc = await bridge._dispatch_create_lease({"request_id": "req-1", "prompt": "hi"})
                self.assertEqual(st, 201)
                self.assertEqual(doc["lease_id"], "ls_cached")
                self.assertEqual(pace_calls, [])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
