import datetime
import json
import pathlib
import subprocess
import tempfile
import unittest

from account_ctx import add_account
from task.dispatcher import DispatcherConfig, dispatch_once
from task.lifecycle import cmd_prune
from task.patrol import _should_reclaim_completed_control, cmd_patrol
from task.service import cmd_new
from task.store import TaskStore, utc_now_iso, write_json_atomic


def _iso_ago(seconds: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _RecordingLeaseClient:
    def __init__(self, state: dict, acct_name: str):
        self._state = state
        self._acct = acct_name

    def _leases(self) -> dict:
        return self._state["leases"].setdefault(self._acct, {})

    def health(self):
        return 200, {
            "ok": True,
            "auth_state": "OK",
            "active_leases": len(self._leases()),
            "ext_version": "4.2.0",
        }

    def wake_supervisor(self):
        return 200, {"ok": True}

    def create_lease(self, model, prompt, title="", request_id="", idle_timeout_sec=600, files=None):
        _ = (prompt, request_id, files)
        self._state["seq"] += 1
        seq = self._state["seq"]
        lid = f"lease_{self._acct}_{seq}"
        url = f"https://gemini.google.com/app/chat_{lid}"
        now = utc_now_iso()
        self._leases()[lid] = {
            "lease_id": lid,
            "chat_url": url,
            "title": title or f"Chat {lid}",
            "model": model,
            "status": "RUNNING",
            "turn_seq": 1,
            "approvals": 0,
            "is_generating": True,
            "has_pending_card": False,
            "active_streams": 1,
            "last_activity_at": now,
            "idle_timeout_sec": int(idle_timeout_sec or 600),
            "latest_response": "",
        }
        self._state["ops"].append(("create_lease", self._acct, lid))
        return 201, {"ok": True, "lease_id": lid, "chat_url": url, "model": model, "desired_title": title}

    def list_leases(self):
        return 200, {"ok": True, "leases": [dict(v) for v in self._leases().values()]}

    def get_lease(self, lease_id):
        lease = self._leases().get(lease_id)
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        return 200, {"ok": True, "lease": dict(lease)}

    def stop_turn(self, lease_id):
        lease = self._leases().get(lease_id)
        self._state["ops"].append(("stop_turn", self._acct, lease_id))
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        lease["is_generating"] = False
        lease["active_streams"] = 0
        lease["status"] = "TURN_COMPLETED"
        return 200, {"ok": True, "lease_id": lease_id, "stopped": True}

    def release_lease(self, lease_id):
        self._state["ops"].append(("release_lease", self._acct, lease_id))
        lease = self._leases().pop(lease_id, None)
        if lease is None:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "missing"}}
        return 200, {"ok": True, "lease_id": lease_id, "chat_url": lease.get("chat_url", "")}


def _setup_fleet(root: pathlib.Path, accounts_cfg: dict) -> tuple:
    state = {"seq": 0, "leases": {}, "ops": []}
    sock_to_acct = {}
    for name, cfg in accounts_cfg.items():
        ctx = add_account(name, root=root)
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            ctx.status_file,
            {
                "running": bool(cfg.get("running", True)),
                "auth_state": str(cfg.get("auth_state") or "OK"),
                "mode": "guard",
                "ext_version": "4.2.0",
                "usage": cfg.get("usage", {"current_pct": 15, "weekly_pct": 10}),
            },
        )
        sock_to_acct[str(ctx.sock_path)] = name
        state["leases"][name] = {}

    def _factory(sock_path):
        return _RecordingLeaseClient(state, sock_to_acct[str(sock_path)])

    return TaskStore(root=root), state, _factory


def _init_git_repo(repo_dir: pathlib.Path) -> pathlib.Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True, env=env)
    return repo_dir


def _mark_turn1_completed(state: dict, acct: str, lid: str, text: str = "I am investigating the patrol and dispatcher modules in parallel.") -> None:
    state["leases"][acct][lid].update({
        "status": "TURN_COMPLETED",
        "turn_seq": 1,
        "is_generating": False,
        "has_pending_card": False,
        "active_streams": 0,
        "turn_completed_at": utc_now_iso(),
        "latest_response": text,
    })


class Norn25WorkerReclaimGuardTests(unittest.TestCase):
    def test_in_progress_worker_with_auto_release_never_reclaimed_on_turn1_completed(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store, state, factory = _setup_fleet(
                root,
                {"pro01": {"usage": {"current_pct": 96, "weekly_pct": 25}}},
            )
            worker = cmd_new(
                store,
                {
                    "account": "pro01",
                    "model": "neon",
                    "title": "Mission NORN-23: Prompt health",
                    "role": "worker",
                    "auto_release": True,
                    "idle": "10m",
                    "prompt": "Execute mission",
                },
                client_factory=factory,
            )
            obs = cmd_new(
                store,
                {"account": "pro01", "model": "helium", "role": "observer", "auto_release": True, "prompt": "Obs"},
                client_factory=factory,
            )
            oneshot = cmd_new(
                store,
                {"account": "pro01", "model": "helium", "auto_release": True, "prompt": "Ad-hoc oneshot"},
                client_factory=factory,
            )
            write_json_atomic(
                root / "missions.json",
                {
                    "config": {"enabled": True},
                    "missions": [
                        {
                            "id": "NORN-23",
                            "priority": 10,
                            "status": "IN_PROGRESS",
                            "repo": "~/repo",
                            "model": "neon",
                            "attempts": 1,
                            "last_task_id": worker["task_id"],
                        }
                    ],
                },
            )
            for rec in (worker, obs, oneshot):
                _mark_turn1_completed(state, "pro01", rec["lease_id"])

            worker_rec = store.get_task(worker["task_id"])
            self.assertFalse(_should_reclaim_completed_control("", worker_rec, {"in_progress_workers": {worker["task_id"]}}))

            pat = cmd_patrol(store, opts={"idle": "10m"}, client_factory=factory)
            self.assertNotIn(worker["task_id"], pat["control_reclaimed_ids"])
            self.assertNotIn(worker["task_id"], pat["saturated_reclaimed_ids"])
            self.assertNotIn(worker["task_id"], pat["reclaimed_ids"])
            self.assertEqual(store.get_task(worker["task_id"])["status"], "ACTIVE")
            self.assertIn(worker["lease_id"], state["leases"]["pro01"])

            # Control and oneshot tasks are still reclaimed normally
            self.assertIn(obs["task_id"], pat["control_reclaimed_ids"])
            self.assertIn(oneshot["task_id"], pat["control_reclaimed_ids"])

            # Explicit cmd_prune also must not reclaim fresh worker even with auto_release=True
            pruned = cmd_prune(store, idle_spec="10m", client_factory=factory)
            self.assertNotIn(worker["task_id"], pruned["reclaimed_ids"])
            self.assertEqual(store.get_task(worker["task_id"])["status"], "ACTIVE")

    def test_subagent_park_and_active_worktree_grace_before_reconciling_turn_completed(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = _init_git_repo(root / "repo")
            store, state, factory = _setup_fleet(
                root,
                {"pro01": {"usage": {"current_pct": 15, "weekly_pct": 10}}},
            )
            mpath = root / "missions.json"
            write_json_atomic(
                mpath,
                {
                    "config": {"enabled": True, "use_worktrees": True},
                    "missions": [
                        {
                            "id": "NORN-25-WT",
                            "priority": 10,
                            "status": "PENDING",
                            "repo": str(repo),
                            "model": "neon",
                            "title": "Worktree worker",
                        }
                    ],
                },
            )
            r1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(r1["dispatched"]), 1)
            tid = r1["dispatched"][0]["task_id"]
            lid = store.get_task(tid)["lease_id"]
            self.assertFalse(store.get_task(tid).get("auto_release"))

            # Turn-1 TURN_COMPLETED while parked on async subagent -> must stay IN_PROGRESS within grace
            _mark_turn1_completed(state, "pro01", lid, text="I am investigating patrol and dispatcher in parallel.")
            r2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(r2["transitions"], [])
            self.assertEqual(r2["dispatched"], [])
            self.assertEqual(json.loads(mpath.read_text(encoding="utf-8"))["missions"][0]["status"], "IN_PROGRESS")
            self.assertIn(lid, state["leases"]["pro01"])

            # Terse Turn-1 TURN_COMPLETED in active worktree within grace -> still protected
            _mark_turn1_completed(state, "pro01", lid, text="Waiting.")
            r3 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(r3["transitions"], [])
            self.assertEqual(json.loads(mpath.read_text(encoding="utf-8"))["missions"][0]["status"], "IN_PROGRESS")

            # Worker committed work in worktree; once idle past grace window without mission done -> VERIFY_PENDING
            wt_dir = pathlib.Path(json.loads(mpath.read_text(encoding="utf-8"))["missions"][0]["worktree_path"])
            (wt_dir / "work.txt").write_text("done\n", encoding="utf-8")
            subprocess.run(["git", "add", "work.txt"], cwd=str(wt_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: worker output"], cwd=str(wt_dir), check=True, capture_output=True)
            old_ts = _iso_ago(700)
            state["leases"]["pro01"][lid]["turn_completed_at"] = old_ts
            store.update_task(tid, lambda item: item.update({"turn_completed_at": old_ts, "last_activity_at": old_ts}))
            r4 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(r4["transitions"]), 1)
            self.assertEqual(r4["transitions"][0]["to"], "VERIFY_PENDING")
            self.assertNotIn(lid, state["leases"]["pro01"])

    def test_superseded_worktree_worker_is_stopped_and_released_before_redispatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = _init_git_repo(root / "repo")
            store, state, factory = _setup_fleet(
                root,
                {
                    "pro01": {"usage": {"current_pct": 10, "weekly_pct": 10}},
                    "pro02": {"usage": {"current_pct": 20, "weekly_pct": 10}},
                },
            )
            mpath = root / "missions.json"
            write_json_atomic(
                mpath,
                {
                    "config": {"enabled": True, "use_worktrees": True},
                    "missions": [
                        {
                            "id": "NORN-25-RETRY",
                            "priority": 10,
                            "status": "PENDING",
                            "repo": str(repo),
                            "model": "helium",
                            "title": "Worktree retry",
                        }
                    ],
                },
            )
            r1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            t1 = r1["dispatched"][0]["task_id"]
            a1 = r1["dispatched"][0]["account"]
            l1 = store.get_task(t1)["lease_id"]

            # Re-queue mission while t1 is STILL RUNNING in the same worktree
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"][0]["status"] = "PENDING"
            write_json_atomic(mpath, doc)
            state["ops"].clear()

            r2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=1), client_factory=factory)
            self.assertEqual(len(r2["dispatched"]), 1)
            t2 = r2["dispatched"][0]["task_id"]
            a2 = r2["dispatched"][0]["account"]
            l2 = store.get_task(t2)["lease_id"]
            self.assertNotEqual(t1, t2)
            self.assertEqual(store.get_task(t1)["status"], "RELEASED")
            self.assertNotIn(l1, state["leases"][a1])

            stop_idx = state["ops"].index(("stop_turn", a1, l1))
            rel_idx = state["ops"].index(("release_lease", a1, l1))
            new_idx = state["ops"].index(("create_lease", a2, l2))
            self.assertLess(stop_idx, rel_idx)
            self.assertLess(rel_idx, new_idx)

    def test_duplicate_concurrent_worker_blocked_for_same_active_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = _init_git_repo(root / "repo")
            store, state, factory = _setup_fleet(
                root,
                {
                    "pro01": {"usage": {"current_pct": 10, "weekly_pct": 10}},
                    "pro02": {"usage": {"current_pct": 15, "weekly_pct": 10}},
                },
            )
            mpath = root / "missions.json"
            write_json_atomic(
                mpath,
                {
                    "config": {"enabled": True, "use_worktrees": True},
                    "missions": [
                        {
                            "id": "M-WT-1",
                            "priority": 10,
                            "status": "PENDING",
                            "repo": str(repo),
                            "model": "helium",
                            "title": "First worktree worker",
                        }
                    ],
                },
            )
            r1 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            t1 = r1["dispatched"][0]["task_id"]
            wt_path = r1["dispatched"][0]["worktree_path"]

            # Add a second PENDING mission whose worktree_path collides with the active worktree
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["missions"].append({
                "id": "M-WT-DUP",
                "priority": 15,
                "status": "PENDING",
                "repo": str(repo),
                "model": "helium",
                "title": "Duplicate worktree worker",
                "worktree_path": wt_path,
            })
            write_json_atomic(mpath, doc)
            state["ops"].clear()

            r2 = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=factory)
            self.assertEqual(r2["dispatched"], [])
            self.assertTrue(any(b.get("mission_id") == "M-WT-DUP" and b.get("reason") == "worktree_busy" for b in r2["repo_blocked"]))
            self.assertEqual(store.get_task(t1)["status"], "ACTIVE")
            self.assertFalse(any(op[0] == "create_lease" for op in state["ops"]))


if __name__ == "__main__":
    unittest.main()
