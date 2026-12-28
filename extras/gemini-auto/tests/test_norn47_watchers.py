import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task.store import TaskError
from task.watchers import (
    MAX_WATCH_DELTA_CHARS,
    normalize_watch_spec,
    run_watch_probe,
)


def _init_git_repo(repo_dir: pathlib.Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("v1\n", encoding="utf-8")
    (repo_dir / "sub").mkdir(exist_ok=True)
    (repo_dir / "sub" / "a.txt").write_text("alpha\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


class TestWatchProbesSlice1(unittest.TestCase):
    def test_argv_probe_stdout_hash_change_and_exit_nonzero_and_privilege_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Privilege-escalation commands blocked (matching task/spool.py default-trust)
            with self.assertRaises(TaskError):
                normalize_watch_spec({"kind": "argv", "argv": ["sudo", "id"], "cwd": tmp})

            # stdout_hash_change: first probe -> DELTA, identical second probe -> NO_DELTA
            spec = normalize_watch_spec({
                "kind": "argv",
                "argv": [sys.executable, "-c", "print('hello-watch')"],
                "cwd": tmp,
                "trigger": "stdout_hash_change",
            })
            r1 = run_watch_probe(spec, prev_state={})
            self.assertEqual(r1["status"], "DELTA")
            self.assertIn("hello-watch", r1["delta"])
            r2 = run_watch_probe(spec, prev_state={"last_fingerprint": r1["fingerprint"]})
            self.assertEqual(r2["status"], "NO_DELTA")
            self.assertEqual(r2["delta"], "")

            # exit_nonzero: exit 0 -> NO_DELTA even on first run; exit 1 -> DELTA
            spec_ok = normalize_watch_spec({
                "kind": "argv",
                "argv": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "cwd": tmp,
                "trigger": "exit_nonzero",
            })
            self.assertEqual(run_watch_probe(spec_ok, prev_state={})["status"], "NO_DELTA")

            spec_fail = normalize_watch_spec({
                "kind": "argv",
                "argv": [sys.executable, "-c", "import sys; print('boom'); sys.exit(2)"],
                "cwd": tmp,
                "trigger": "exit_nonzero",
            })
            r_fail = run_watch_probe(spec_fail, prev_state={})
            self.assertEqual(r_fail["status"], "DELTA")
            self.assertIn("boom", r_fail["delta"])

            # Bounded <= 4096 chars delta
            spec_big = normalize_watch_spec({
                "kind": "argv",
                "argv": [sys.executable, "-c", "print('X' * 12000)"],
                "cwd": tmp,
                "trigger": "stdout_hash_change",
            })
            r_big = run_watch_probe(spec_big, prev_state={})
            self.assertEqual(r_big["status"], "DELTA")
            self.assertLessEqual(len(r_big["delta"]), MAX_WATCH_DELTA_CHARS)

    def test_git_head_probe_repo_and_optional_path_tree_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir()
            sha1 = _init_git_repo(repo)

            spec = normalize_watch_spec({"kind": "git_head", "cwd": str(repo)})
            r1 = run_watch_probe(spec, prev_state={})
            self.assertEqual(r1["status"], "DELTA")
            self.assertEqual(r1["fingerprint"], sha1)

            r2 = run_watch_probe(spec, prev_state={"last_fingerprint": sha1})
            self.assertEqual(r2["status"], "NO_DELTA")

            # Optional path tree-hash ignores commits outside path
            spec_sub = normalize_watch_spec({"kind": "git_head", "cwd": str(repo), "path": "sub"})
            rs1 = run_watch_probe(spec_sub, prev_state={})
            self.assertEqual(rs1["status"], "DELTA")

            (repo / "README.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "touch readme", "-q"], cwd=str(repo), check=True)
            # Whole repo HEAD changed -> DELTA
            r3 = run_watch_probe(spec, prev_state={"last_fingerprint": sha1})
            self.assertEqual(r3["status"], "DELTA")
            self.assertIn("touch readme", r3["delta"])
            # Subdir tree-hash unchanged -> NO_DELTA
            rs2 = run_watch_probe(spec_sub, prev_state={"last_fingerprint": rs1["fingerprint"]})
            self.assertEqual(rs2["status"], "NO_DELTA")

    def test_http_digest_probe_body_and_json_subset(self):
        payloads = [
            json.dumps({"meta": {"ts": 1}, "release": {"version": "1.0.0"}}),
            json.dumps({"meta": {"ts": 2}, "release": {"version": "1.0.0"}}),
            json.dumps({"meta": {"ts": 3}, "release": {"version": "1.1.0"}}),
        ]
        idx = {"n": 0}

        def fake_fetch(url: str, timeout_sec: int, headers: dict) -> str:
            out = payloads[idx["n"]]
            idx["n"] += 1
            return out

        spec = normalize_watch_spec({
            "kind": "http_digest",
            "url": "https://example.invalid/status.json",
            "json_path": "release.version",
        })
        r1 = run_watch_probe(spec, prev_state={}, fetcher=fake_fetch)
        self.assertEqual(r1["status"], "DELTA")
        # Volatile meta.ts changed, release.version unchanged -> NO_DELTA
        r2 = run_watch_probe(spec, prev_state={"last_fingerprint": r1["fingerprint"]}, fetcher=fake_fetch)
        self.assertEqual(r2["status"], "NO_DELTA")
        # release.version changed -> DELTA
        r3 = run_watch_probe(spec, prev_state={"last_fingerprint": r2["fingerprint"]}, fetcher=fake_fetch)
        self.assertEqual(r3["status"], "DELTA")
        self.assertIn("1.1.0", r3["delta"])

    def test_file_cursor_probe_tracks_size_mtime_and_tail_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            fpath = pathlib.Path(tmp) / "app.log"
            fpath.write_text("line1\nline2\n", encoding="utf-8")
            spec = normalize_watch_spec({"kind": "file_cursor", "path": str(fpath)})

            r1 = run_watch_probe(spec, prev_state={})
            self.assertEqual(r1["status"], "DELTA")
            self.assertIn("line2", r1["delta"])

            r2 = run_watch_probe(spec, prev_state={"last_fingerprint": r1["fingerprint"], "last_size": r1["meta"]["size"]})
            self.assertEqual(r2["status"], "NO_DELTA")

            with open(fpath, "a", encoding="utf-8") as fh:
                fh.write("ERROR: disk almost full\n")
            r3 = run_watch_probe(spec, prev_state={"last_fingerprint": r2["fingerprint"], "last_size": r2["meta"]["size"]})
            self.assertEqual(r3["status"], "DELTA")
            self.assertIn("disk almost full", r3["delta"])


if __name__ == "__main__":
    unittest.main()


from task.dispatcher import DispatcherConfig, dispatch_once
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, cmd_mission, read_missions
from task.store import TaskStore, write_json_atomic
from task.watchers import WATCHER_STATE_FILE
from tests.test_dispatcher import _setup_sandbox_root


class TestWatcherDispatcherSlice2(unittest.TestCase):
    def test_no_delta_advances_run_at_at_zero_tokens_without_archive_spam(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir(parents=True)
            sha1 = _init_git_repo(repo)
            store, state, cf = _setup_sandbox_root(root, {"acct1": {"running": True, "auth_state": "OK"}})

            # Seed watcher_state with current HEAD so next due tick is NO_DELTA
            write_json_atomic(root / WATCHER_STATE_FILE, {
                "version": 1,
                "watchers": {"W-DRIFT": {"kind": "git_head", "last_fingerprint": sha1, "zero_token_skips": 0}},
                "total_zero_token_skips": 0,
            })
            write_json_atomic(root / DEFAULT_MISSIONS_FILE, {
                "config": {"enabled": True, "target_concurrency": 2},
                "missions": [{
                    "id": "W-DRIFT",
                    "priority": 15,
                    "status": "PENDING",
                    "repo": str(repo),
                    "model": "helium",
                    "title": "Drift watch",
                    "objective": "Audit repo drift",
                    "done_criteria": "Clean or report",
                    "read_only": True,
                    "recur": "every:24h",
                    "run_at": "2026-01-01T00:00:00Z",
                    "watch": {"kind": "git_head", "cwd": str(repo)},
                }],
                "done_ids": [],
            })

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=cf)
            self.assertEqual(res["dispatched"], [])
            self.assertEqual(state["spawned"], [])
            self.assertFalse((root / "worktrees").exists())
            archive_path = root / DEFAULT_MISSIONS_ARCHIVE_FILE
            self.assertFalse(archive_path.exists())

            doc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m = doc["missions"][0]
            self.assertEqual(m["status"], "PENDING")
            self.assertGreater(m["run_at"], "2026-01-01T00:00:00Z")

            wstate = json.loads((root / WATCHER_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(wstate["total_zero_token_skips"], 1)
            self.assertEqual(wstate["watchers"]["W-DRIFT"]["zero_token_skips"], 1)
            self.assertEqual(wstate["watchers"]["W-DRIFT"]["last_fingerprint"], sha1)
            self.assertTrue(wstate["watchers"]["W-DRIFT"].get("last_probe_at"))

    def test_delta_dispatches_with_bounded_watch_delta_and_worktree_false_and_clears_on_rearm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir(parents=True)
            sha1 = _init_git_repo(repo)
            store, state, cf = _setup_sandbox_root(root, {"acct1": {"running": True, "auth_state": "OK"}})

            write_json_atomic(root / WATCHER_STATE_FILE, {
                "version": 1,
                "watchers": {"W-DRIFT": {"kind": "git_head", "last_fingerprint": sha1, "zero_token_skips": 2}},
                "total_zero_token_skips": 2,
            })
            (repo / "README.md").write_text("changed\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "feat: new change", "-q"], cwd=str(repo), check=True)

            write_json_atomic(root / DEFAULT_MISSIONS_FILE, {
                "config": {"enabled": True, "target_concurrency": 2, "use_worktrees": True},
                "missions": [{
                    "id": "W-DRIFT",
                    "priority": 15,
                    "status": "PENDING",
                    "repo": str(repo),
                    "model": "helium",
                    "title": "Drift watch",
                    "objective": "Audit repo drift",
                    "done_criteria": "Clean or report",
                    "recur": "every:24h",
                    "run_at": "2026-01-01T00:00:00Z",
                    "watch": {"kind": "git_head", "cwd": str(repo)},
                }],
                "done_ids": [],
            })

            res = dispatch_once(store, cfg=DispatcherConfig(target_concurrency=2), client_factory=cf)
            self.assertEqual(len(res["dispatched"]), 1)
            self.assertEqual(len(state["spawned"]), 1)
            self.assertFalse((root / "worktrees").exists())
            prompt = state["spawned"][0]["prompt"]
            self.assertIn("Watch Delta:", prompt)
            self.assertIn("feat: new change", prompt)

            doc = read_missions(root / DEFAULT_MISSIONS_FILE)
            m = doc["missions"][0]
            self.assertIs(m.get("worktree"), False)
            self.assertLessEqual(len(m.get("watch_delta") or ""), MAX_WATCH_DELTA_CHARS)

            done_res = cmd_mission(
                store,
                action="done",
                opts={"id": "W-DRIFT", "notes": "Clean pass after inspecting new commit", "verified": True},
                client_factory=cf,
            )
            self.assertTrue(done_res.get("rearmed"))
            doc_after = read_missions(root / DEFAULT_MISSIONS_FILE)
            rearmed = doc_after["missions"][0]
            self.assertNotIn("watch_delta", rearmed)


import contextlib
import io
from unittest import mock

from task.patrol import cmd_patrol
from tests.test_dispatcher import _load_gtask_module


class TestAmbientLogPatrolAndCliSlice3(unittest.TestCase):
    def test_ambient_patrol_log_fingerprint_dedup_and_patrol_status_summary(self):
        from task.watchers import (
            AMBIENT_PATROL_LOG_REL,
            append_ambient_patrol_log,
            build_watchers_summary,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            store, _state, cf = _setup_sandbox_root(root, {"acct1": {"running": True, "auth_state": "OK"}})
            write_json_atomic(root / WATCHER_STATE_FILE, {
                "version": 1,
                "watchers": {"W-1": {"kind": "git_head", "zero_token_skips": 7}},
                "total_zero_token_skips": 7,
            })

            # First write succeeds; identical second write is deduped by sha256 fingerprint
            r1 = append_ambient_patrol_log(root, "W-1", "clean", "No drift found", evidence="HEAD=abc")
            self.assertFalse(r1["deduped"])
            r2 = append_ambient_patrol_log(root, "W-1", "clean", "No drift found", evidence="HEAD=abc")
            self.assertTrue(r2["deduped"])
            self.assertEqual(r1["fingerprint"], r2["fingerprint"])

            # Add 6 more distinct entries so total = 7; summary must surface last 5
            for idx in range(6):
                outcome = ("clean", "auto_healed", "needs_decision")[idx % 3]
                append_ambient_patrol_log(root, f"W-{idx + 2}", outcome, f"Entry {idx}", evidence=f"ev-{idx}")

            log_path = root / AMBIENT_PATROL_LOG_REL
            lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 7)

            summary = build_watchers_summary(root)
            self.assertEqual(summary["total_zero_token_skips"], 7)
            self.assertEqual(len(summary["recent_ambient_patrol"]), 5)
            self.assertEqual(summary["recent_ambient_patrol"][-1]["summary"], "Entry 5")

            # cmd_patrol writes patrol_status.json with watchers_summary
            patrol_res = cmd_patrol(store, opts={"supervise": False}, client_factory=cf)
            self.assertEqual(patrol_res["watchers_summary"]["total_zero_token_skips"], 7)
            self.assertEqual(len(patrol_res["watchers_summary"]["recent_ambient_patrol"]), 5)
            pstatus = json.loads((root / "patrol_status.json").read_text(encoding="utf-8"))
            self.assertEqual(pstatus["watchers_summary"]["total_zero_token_skips"], 7)
            self.assertEqual(len(pstatus["watchers_summary"]["recent_ambient_patrol"]), 5)

    def test_watch_mission_done_auto_records_ambient_log_and_drift_migration(self):
        from task.watchers import AMBIENT_PATROL_LOG_REL, attach_drift_patrol_watcher

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir(parents=True)
            _init_git_repo(repo)
            store, _state, cf = _setup_sandbox_root(root, {"acct1": {"running": True, "auth_state": "OK"}})

            mpath = root / DEFAULT_MISSIONS_FILE
            write_json_atomic(mpath, {
                "config": {"enabled": True},
                "missions": [{
                    "id": "NORN-DRIFT-PATROL",
                    "priority": 15,
                    "status": "PENDING",
                    "repo": str(repo),
                    "model": "helium",
                    "title": "Drift Patrol",
                    "objective": "Check drift",
                    "done_criteria": "Clean",
                    "read_only": True,
                    "recur": "every:24h",
                }],
                "done_ids": [],
            })

            mig = attach_drift_patrol_watcher(mpath, cwd=str(repo))
            self.assertTrue(mig["ok"])
            self.assertTrue(mig["updated"])
            doc = read_missions(mpath)
            m = doc["missions"][0]
            self.assertEqual(m["watch"], {"kind": "git_head", "cwd": str(repo), "timeout_sec": 15})
            self.assertIs(m["worktree"], False)

            # Completing the watch mission auto-records to ambient_patrol.jsonl
            cmd_mission(store, action="done", opts={"id": "NORN-DRIFT-PATROL", "notes": "Clean pass, zero drift"}, client_factory=cf)
            log_path = root / AMBIENT_PATROL_LOG_REL
            self.assertTrue(log_path.is_file())
            rows = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["mission_id"], "NORN-DRIFT-PATROL")
            self.assertEqual(rows[0]["outcome"], "clean")

    def test_gtask_cli_watch_json_and_watch_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            root.mkdir(parents=True)
            gtask_mod = _load_gtask_module()
            watch_json = json.dumps({"kind": "git_head", "cwd": tmp})

            with mock.patch.object(gtask_mod, "TaskStore", side_effect=lambda: TaskStore(root=root)):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = gtask_mod.main([
                        "mission", "add",
                        "--id", "WATCH-CLI-1",
                        "--title", "Watch CLI test",
                        "--repo", tmp,
                        "--recur", "every:6h",
                        "--watch-json", watch_json,
                        "--json",
                    ])
                self.assertEqual(rc, 0)
                added = json.loads(buf.getvalue())
                self.assertEqual(added["mission"]["watch"]["kind"], "git_head")
                self.assertIs(added["mission"]["worktree"], False)

                # gtask watch log --add & gtask watch log --json
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = gtask_mod.main([
                        "watch", "log", "--add",
                        "--mission", "WATCH-CLI-1",
                        "--outcome", "auto_healed",
                        "--summary", "Restarted stale worker",
                        "--evidence", "pid=123",
                        "--json",
                    ])
                self.assertEqual(rc2, 0)
                buf3 = io.StringIO()
                with contextlib.redirect_stdout(buf3):
                    rc3 = gtask_mod.main(["watch", "log", "--json"])
                self.assertEqual(rc3, 0)
                log_out = json.loads(buf3.getvalue())
                self.assertEqual(len(log_out["entries"]), 1)
                self.assertEqual(log_out["entries"][0]["outcome"], "auto_healed")
