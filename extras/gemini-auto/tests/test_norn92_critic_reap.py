import datetime
import pathlib
import tempfile
import unittest
from unittest import mock

from account_ctx import load_account
from task.critic import CRITIC_MAX_DISPATCHES, critic_dedup_key
from task.critic_fanout import dispatch_critic_fanout
from task.dag_kernel import AccountBudget
from task.dispatcher import DispatcherConfig
from task.meta_audit import META_STATE_FILE, _is_dead_critic_retryable
from task.store import TaskStore, write_json_atomic
from tests.test_dispatcher import _setup_sandbox_root


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()


def _seed_active_critic(
    store: TaskStore,
    state: dict,
    mission: dict,
    *,
    task_id: str,
    lease_id: str,
    account: str,
    chat_url: str,
    created_ts: float,
    dispatch_ts: float,
    dispatches: int = 1,
    tabs: list | None = None,
) -> tuple[pathlib.Path, dict]:
    title = f"GTask L2 Critic: {mission['id']}"
    store.create_task({
        "task_id": task_id,
        "lease_id": lease_id,
        "account": account,
        "model": "neon",
        "role": "critic",
        "title": title,
        "status": "ACTIVE",
        "chat_url": chat_url,
        "created_at": _iso_from_ts(created_ts),
    })
    state["leases"].setdefault(account, {})[lease_id] = {
        "lease_id": lease_id,
        "account": account,
        "model": "neon",
        "title": title,
        "status": "RUNNING",
        "chat_url": chat_url,
    }
    if tabs is not None:
        ctx = load_account(account, root=store.root)
        write_json_atomic(ctx.status_file, {
            "running": True,
            "auth_state": "OK",
            "leases": [],
            "tabs": tabs,
            "usage": {"current_pct": 10, "weekly_pct": 20},
        })
    key = critic_dedup_key(mission, "verify_pending")
    entry = {"task_id": task_id, "ts": int(dispatch_ts), "reason": "verify_pending", "model": "neon", "dispatches": dispatches}
    spath = store.root / META_STATE_FILE
    write_json_atomic(spath, {"critic_history": {key: entry}})
    return spath, entry


class TestNorn92CriticReapAndRedispatch(unittest.TestCase):
    def test_blank_active_critic_within_grace_is_not_reaped_or_retried(self):
        now = 1767000000.0
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_blank_fresh",
                lease_id="ls_blank_fresh",
                account="pro",
                chat_url="https://gemini.google.com/app",
                created_ts=now - 300,
                dispatch_ts=now - 300,
            )
            self.assertFalse(_is_dead_critic_retryable(spath, entry, now))
            accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=20.0)]
            with mock.patch("task.critic_fanout.time.time", return_value=now):
                out = dispatch_critic_fanout(store, [mission], accts, DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["skipped"])
            self.assertEqual(out[0]["reason"], "critic_already_dispatched")
            self.assertEqual(state["released"], [])
            self.assertEqual(store.get_task("t_blank_fresh")["status"], "ACTIVE")

    def test_blank_active_critic_past_600s_is_released_and_redispatched(self):
        now = 1767000000.0
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_830db4",
                lease_id="ls_c2f49ca3ee56",
                account="pro",
                chat_url="",
                created_ts=now - 660,
                dispatch_ts=now - 660,
            )
            self.assertTrue(_is_dead_critic_retryable(spath, entry, now))
            accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=20.0)]
            with mock.patch("task.critic_fanout.time.time", return_value=now):
                out = dispatch_critic_fanout(store, [mission], accts, DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["triggered"])
            self.assertFalse(out[0]["skipped"])
            self.assertEqual(out[0]["reaped_task_id"], "t_830db4")
            self.assertIn(("pro", "ls_c2f49ca3ee56"), state["released"])
            self.assertEqual(store.get_task("t_830db4")["status"], "RELEASED")

    def test_stranded_idle_app_tab_with_intended_sid_is_released_and_redispatched(self):
        now = 1767000000.0
        sid_url = "https://gemini.google.com/app/0123456789abcdef"
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_stranded",
                lease_id="ls_stranded",
                account="pro",
                chat_url=sid_url,
                created_ts=now - 240,
                dispatch_ts=now - 240,
                tabs=[{
                    "role": "LEASED",
                    "lease_id": "ls_stranded",
                    "url": "https://gemini.google.com/app",
                    "intended_url": sid_url,
                    "dom_state": "IDLE",
                }],
            )
            self.assertTrue(_is_dead_critic_retryable(spath, entry, now))
            accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=20.0)]
            with mock.patch("task.critic_fanout.time.time", return_value=now):
                out = dispatch_critic_fanout(store, [mission], accts, DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0]["triggered"])
            self.assertEqual(out[0]["reaped_task_id"], "t_stranded")
            self.assertIn(("pro", "ls_stranded"), state["released"])
            self.assertEqual(store.get_task("t_stranded")["status"], "RELEASED")

    def test_healthy_active_critic_with_sid_or_thinking_tab_is_not_reaped(self):
        now = 1767000000.0
        sid_url = "https://gemini.google.com/app/0123456789abcdef"
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_healthy",
                lease_id="ls_healthy",
                account="pro",
                chat_url=sid_url,
                created_ts=now - 900,
                dispatch_ts=now - 900,
                tabs=[{
                    "role": "LEASED",
                    "lease_id": "ls_healthy",
                    "url": "https://gemini.google.com/app",
                    "intended_url": sid_url,
                    "dom_state": "THINKING",
                }],
            )
            self.assertFalse(_is_dead_critic_retryable(spath, entry, now))

    def test_blank_active_critic_at_max_dispatches_is_not_retried(self):
        now = 1767000000.0
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_maxed",
                lease_id="ls_maxed",
                account="pro",
                chat_url="",
                created_ts=now - 900,
                dispatch_ts=now - 900,
                dispatches=CRITIC_MAX_DISPATCHES,
            )
            self.assertFalse(_is_dead_critic_retryable(spath, entry, now))

    def test_force_true_does_not_reap_healthy_active_critic(self):
        now = 1767000000.0
        sid_url = "https://gemini.google.com/app/0123456789abcdef"
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            _seed_active_critic(
                store, state, mission,
                task_id="t_healthy_force",
                lease_id="ls_healthy_force",
                account="pro",
                chat_url=sid_url,
                created_ts=now - 300,
                dispatch_ts=now - 300,
            )
            accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=20.0)]
            with mock.patch("task.critic_fanout.time.time", return_value=now):
                out = dispatch_critic_fanout(
                    store, [mission], accts, DispatcherConfig(target_concurrency=1, force=True), client_factory=factory,
                )
            self.assertEqual(len(out), 1)
            self.assertNotIn("reaped_task_id", out[0])
            self.assertEqual(state["released"], [])
            self.assertEqual(store.get_task("t_healthy_force")["status"], "ACTIVE")

    def test_failed_reap_aborts_redispatch_for_wedged_critic(self):
        now = 1767000000.0
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            _seed_active_critic(
                store, state, mission,
                task_id="t_wedged_reap_fail",
                lease_id="ls_wedged_reap_fail",
                account="pro",
                chat_url="",
                created_ts=now - 660,
                dispatch_ts=now - 660,
            )
            accts = [AccountBudget(name="pro", current_pct=10.0, weekly_pct=20.0)]
            with (
                mock.patch("task.critic_fanout.time.time", return_value=now),
                mock.patch("task.critic_fanout.release_task_lease_quietly", return_value=False),
            ):
                out = dispatch_critic_fanout(store, [mission], accts, DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(out), 1)
            self.assertFalse(out[0]["ok"])
            self.assertFalse(out[0]["triggered"])
            self.assertTrue(out[0]["skipped"])
            self.assertEqual(out[0]["reason"], "critic_reap_failed")
            self.assertEqual(out[0]["task_id"], "t_wedged_reap_fail")
            self.assertEqual(store.get_task("t_wedged_reap_fail")["status"], "ACTIVE")

    def test_non_leased_tab_is_not_treated_as_stranded_critic_tab(self):
        now = 1767000000.0
        sid_url = "https://gemini.google.com/app/0123456789abcdef"
        mission = {"id": "NORN-EVO-05", "status": "VERIFY_PENDING", "worktree_path": "/tmp/wt/evo5", "attempts": 1}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, _factory = _setup_sandbox_root(root, {"pro": {"running": True}})
            spath, entry = _seed_active_critic(
                store, state, mission,
                task_id="t_non_leased",
                lease_id="ls_non_leased",
                account="pro",
                chat_url=sid_url,
                created_ts=now - 240,
                dispatch_ts=now - 240,
                tabs=[{
                    "role": "STANDBY",
                    "lease_id": "ls_non_leased",
                    "url": "https://gemini.google.com/app",
                    "intended_url": sid_url,
                    "dom_state": "IDLE",
                }],
            )
            self.assertFalse(_is_dead_critic_retryable(spath, entry, now))


if __name__ == "__main__":
    unittest.main()
