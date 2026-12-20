import http.server
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
GSWARM_BIN = REPO_DIR / "gswarm"
WT_RE = re.compile(r"(?:宿主机独立工作区\s+|工作区[:：\s]+)([^\s，（）]+)|结合\s+([^\s]+)/\.swarm/task\.md")


class _StubUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakeSupervisorSocket:
    """Local supervisor.sock stub simulating up to 5 concurrent Worker Leases modifying real Git worktrees."""

    def __init__(self, sock_path: pathlib.Path, worker_fn):
        self.sock_path = sock_path
        self.worker_fn = worker_fn
        self.lock = threading.Lock()
        self.leases = {}
        self.max_active_seen = 0
        self.history = []
        self._seq = 0
        self._srv = None

    def start(self):
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _reply(self, code: int, doc: dict):
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                code, doc = stub.handle_post(self.path, body)
                self._reply(code, doc)

            def do_GET(self):
                code, doc = stub.handle_get(self.path)
                self._reply(code, doc)

            def do_DELETE(self):
                lid = self.path.rstrip("/").split("/")[-1]
                with stub.lock:
                    ok = stub.leases.pop(lid, None) is not None
                self._reply(200 if ok else 404, {"ok": ok})

        self._srv = _StubUnixServer(str(self.sock_path), Handler)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self):
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()

    def _extract_wt(self, prompt: str) -> pathlib.Path:
        m = WT_RE.search(prompt)
        raw = (m.group(1) or m.group(2)) if m else ""
        return pathlib.Path(raw)

    def handle_post(self, path: str, body: dict) -> tuple:
        clean = path.rstrip("/")
        if clean == "/v1/leases":
            with self.lock:
                if len(self.leases) >= 5:
                    return 429, {"ok": False, "error": {"code": "ERR_LEASE_CAPACITY", "message": "full"}}
                self._seq += 1
                lid = f"ls_stub_{self._seq}"
                rec = {
                    "lease_id": lid,
                    "difficulty": body.get("difficulty", "standard"),
                    "prompt": body.get("prompt", ""),
                    "turn_seq": 1,
                    "polls": 0,
                    "latest_response": "",
                }
                self.leases[lid] = rec
                self.max_active_seen = max(self.max_active_seen, len(self.leases))
                self.history.append(("create", lid, rec["difficulty"], rec["prompt"]))
            rec["latest_response"] = self.worker_fn(self._extract_wt(rec["prompt"]), rec["difficulty"], 1, False)
            return 201, {"ok": True, "lease_id": lid, "chat_url": f"https://gemini.google.com/app/{lid}", "turn_seq": 1}
        parts = [p for p in clean.split("/") if p]
        if len(parts) == 4 and parts[3] == "send":
            lid = parts[2]
            with self.lock:
                rec = self.leases.get(lid)
                if not rec:
                    return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND"}}
                if body.get("difficulty"):
                    rec["difficulty"] = body["difficulty"]
                rec["turn_seq"] += 1
                rec["polls"] = 0
                interrupt = bool(body.get("interrupt"))
                self.history.append(("send", lid, rec["difficulty"], interrupt, body.get("prompt", "")))
            rec["latest_response"] = self.worker_fn(self._extract_wt(body["prompt"]), rec["difficulty"], rec["turn_seq"], interrupt)
            return 200, {"ok": True, "lease_id": lid, "turn_seq": rec["turn_seq"], "difficulty": rec["difficulty"]}
        return 200, {"ok": True}

    def handle_get(self, path: str) -> tuple:
        lid = path.rstrip("/").split("/")[-1]
        with self.lock:
            rec = self.leases.get(lid)
            if not rec:
                return 404, {"ok": False}
            rec["polls"] += 1
            status = "RUNNING" if rec["polls"] == 1 else "TURN_COMPLETED"
            return 200, {"ok": True, "lease": {**rec, "status": status}}


class GswarmGitRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gswarm-test-"))
        self.state_dir = self.tmp / "state_root"
        self.sock_path = self.tmp / "supervisor.sock"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init", "-b", "main")
        self._git(self.repo, "config", "user.email", "dev@example.test")
        self._git(self.repo, "config", "user.name", "Dev")
        (self.repo / "base.txt").write_text("committed-v1\n", encoding="utf-8")
        self._git(self.repo, "add", "base.txt")
        self._git(self.repo, "commit", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, cwd: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    def _run_cli(self, *args: str, expect_ok: bool = True, stdin_text: str = None):
        cmd = ["python3", str(GSWARM_BIN), *args, "--state-dir", str(self.state_dir), "--sock", str(self.sock_path)]
        proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True)
        if expect_ok and proc.returncode != 0:
            self.fail(f"gswarm {args} failed ({proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}")
        raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
        return proc.returncode, json.loads(raw)

    def test_non_git_directory_rejected_cleanly(self):
        non_git = self.tmp / "plain_dir"
        non_git.mkdir()
        code, err = self._run_cli("init", "--repo", str(non_git), expect_ok=False)
        self.assertEqual(code, 2)
        self.assertEqual(err["error"]["code"], "ERR_NOT_GIT_REPO")

    def test_dirty_baseline_seven_task_wave_queue_and_carbon_repair_escalation(self):
        # Uncommitted tracked edit in user's main checkout must be inherited without mutating user's index/tree
        (self.repo / "base.txt").write_text("committed-v1\ndirty-local-line\n", encoding="utf-8")
        _, init_doc = self._run_cli("init", "--repo", str(self.repo), "--run-id", "r_wave")
        self.assertTrue(init_doc["has_dirty_baseline"])
        self.assertNotEqual(init_doc["orig_head_sha"], init_doc["baseline_sha"])
        self.assertIn("dirty-local-line", (self.repo / "base.txt").read_text(encoding="utf-8"))
        self.assertEqual(self._git(self.repo, "diff", "--cached", "--name-only"), "")

        def worker_fn(wt_dir: pathlib.Path, difficulty: str, turn_seq: int, _interrupt: bool) -> str:
            tid = wt_dir.name
            self.assertIn("dirty-local-line", (wt_dir / "base.txt").read_text(encoding="utf-8"))
            if tid == "t7" and difficulty != "hard":
                # Simulate missing result.json / failed attempt until escalated to Carbon ('hard')
                return f"stuck on {tid} with {difficulty} at turn {turn_seq}"
            (wt_dir / f"{tid}.txt").write_text(f"done by {tid} ({difficulty})\n", encoding="utf-8")
            (wt_dir / ".swarm" / "result.json").write_text(
                json.dumps({"status": "done", "summary": f"completed {tid}"}),
                encoding="utf-8",
            )
            return f"finished {tid}"

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        stub.start()
        self.addCleanup(stub.close)

        tasks = [
            {
                "task_id": f"t{i}",
                "title": f"Slice {i}",
                "difficulty": "simple" if i <= 2 else "standard",
                "depends_on": ["t1"] if i == 7 else [],
                "verify_cmd": f"test -f t{i}.txt",
                "instructions": f"Create t{i}.txt",
            }
            for i in range(1, 8)
        ]
        plan_file = self.tmp / "plan.json"
        plan_file.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")

        _, run_doc = self._run_cli("run", "--run", "r_wave", "--plan", str(plan_file), "--poll-interval", "0.02")
        self.assertLessEqual(stub.max_active_seen, 5)
        self.assertEqual(run_doc["state"], "NEEDS_ATTENTION")
        self.assertEqual(run_doc["counts"]["VERIFIED"], 6)
        self.assertEqual(run_doc["counts"]["NEEDS_REPAIR"], 1)
        t7 = next(t for t in run_doc["tasks"] if t["task_id"] == "t7")
        self.assertIn("stuck on t7", t7["latest_response"])
        self.assertTrue(all(item[3].startswith("@devctl") for item in stub.history if item[0] == "create"))

        # Targeted repair with in-place escalation to Carbon (--difficulty hard --interrupt)
        _, steered = self._run_cli(
            "steer", "--run", "r_wave", "--task", "t7",
            "--message", " Escalate and complete t7.txt ", "--difficulty", "hard",
            "--interrupt", "--poll-interval", "0.02",
        )
        self.assertEqual(steered["state"], "ALL_VERIFIED")
        self.assertEqual(steered["counts"]["VERIFIED"], 7)
        send_events = [h for h in stub.history if h[0] == "send"]
        self.assertEqual(len(send_events), 1)
        self.assertEqual(send_events[0][2], "hard")
        self.assertTrue(send_events[0][3])
        self.assertEqual(len(stub.leases), 0)

        # Verify .swarm/ was never committed into task branch git history
        t1_wt = self.state_dir / "swarms" / "r_wave" / "wt" / "t1"
        tracked_files = self._git(t1_wt, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        self.assertIn("t1.txt", tracked_files)
        self.assertFalse(any(f.startswith(".swarm") for f in tracked_files))


    def test_all_green_gate_soft_ownership_dirty_reparent_and_zero_git_push(self):
        bare_remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
        self._git(self.repo, "remote", "add", "origin", str(bare_remote))
        self._git(self.repo, "push", "-u", "origin", "main")
        remote_before = self._git(self.repo, "ls-remote", "origin", "refs/heads/main")

        # Dirty tracked file in main checkout prior to init
        (self.repo / "base.txt").write_text("committed-v1\nuser-dirty-kept\n", encoding="utf-8")
        _, init_doc = self._run_cli("init", "--repo", str(self.repo), "--run-id", "r_int")

        def worker_fn(wt_dir: pathlib.Path, difficulty: str, _turn_seq: int, _intr: bool) -> str:
            tid = wt_dir.name
            if tid == "t_alpha":
                (wt_dir / "alpha").mkdir(exist_ok=True)
                (wt_dir / "alpha" / "a.py").write_text("A = 1\n", encoding="utf-8")
                # Incidental cross-file edit outside advisory ownership ["alpha/"]
                (wt_dir / "shared").mkdir(exist_ok=True)
                (wt_dir / "shared" / "helper.py").write_text("HELPER = True\n", encoding="utf-8")
                (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "alpha ok"}), encoding="utf-8")
            elif tid == "t_beta":
                if difficulty != "hard":
                    (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "blocked", "summary": "need carbon"}), encoding="utf-8")
                    return "beta blocked"
                (wt_dir / "beta").mkdir(exist_ok=True)
                (wt_dir / "beta" / "b.py").write_text("B = 2\n", encoding="utf-8")
                (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "beta ok"}), encoding="utf-8")
            return "ok"

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        stub.start()
        self.addCleanup(stub.close)

        plan_file = self.tmp / "plan_int.json"
        plan_file.write_text(json.dumps({"tasks": [
            {"task_id": "t_alpha", "ownership": ["alpha/"], "verify_cmd": "test -f alpha/a.py", "instructions": "build alpha"},
            {"task_id": "t_beta", "ownership": ["beta/"], "verify_cmd": "test -f beta/b.py", "instructions": "build beta"},
        ]}), encoding="utf-8")

        self._run_cli("run", "--run", "r_int", "--plan", str(plan_file), "--poll-interval", "0.02")
        code, blocked_err = self._run_cli("integrate", "--run", "r_int", expect_ok=False)
        self.assertNotEqual(code, 0)
        self.assertEqual(blocked_err["error"]["code"], "ERR_TASKS_NOT_GREEN")

        self._run_cli("steer", "--run", "r_int", "--task", "t_beta", "--message", "finish beta", "--difficulty", "hard", "--poll-interval", "0.02")
        _, int_doc = self._run_cli("integrate", "--run", "r_int", "--verify-cmd", "test -f alpha/a.py && test -f shared/helper.py && test -f beta/b.py")
        self.assertEqual(int_doc["status"], "INTEGRATED")
        self.assertTrue((self.repo / "alpha" / "a.py").exists())
        self.assertTrue((self.repo / "shared" / "helper.py").exists())
        self.assertTrue((self.repo / "beta" / "b.py").exists())
        self.assertIn("user-dirty-kept", (self.repo / "base.txt").read_text(encoding="utf-8"))

        log_subjects = self._git(self.repo, "log", "--format=%s")
        self.assertNotIn("swarm-baseline:", log_subjects)
        self.assertEqual(self._git(self.repo, "rev-parse", "HEAD~1"), init_doc["orig_head_sha"])
        self.assertEqual(self._git(self.repo, "ls-remote", "origin", "refs/heads/main"), remote_before)

    def test_overlapping_conflict_finalize_and_concurrent_checkout_edit_guard(self):
        self._git(self.repo, "checkout", "-f", "HEAD")
        (self.repo / "conflict.txt").write_text("line-0\n", encoding="utf-8")
        self._git(self.repo, "add", "conflict.txt")
        self._git(self.repo, "commit", "-m", "add conflict target")

        self._run_cli("init", "--repo", str(self.repo), "--run-id", "r_conf")

        def worker_fn(wt_dir: pathlib.Path, _diff: str, _seq: int, _intr: bool) -> str:
            tid = wt_dir.name
            (wt_dir / "conflict.txt").write_text(f"change-from-{tid}\n", encoding="utf-8")
            (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": tid}), encoding="utf-8")
            return "ok"

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        stub.start()
        self.addCleanup(stub.close)

        plan_file = self.tmp / "plan_conf.json"
        plan_file.write_text(json.dumps({"tasks": [
            {"task_id": "c1", "instructions": "edit conflict.txt"},
            {"task_id": "c2", "instructions": "edit conflict.txt"},
        ]}), encoding="utf-8")
        self._run_cli("run", "--run", "r_conf", "--plan", str(plan_file), "--poll-interval", "0.02")

        code, conf_doc = self._run_cli("integrate", "--run", "r_conf", "--verify-cmd", "grep -q resolved conflict.txt", expect_ok=False)
        self.assertEqual(code, 1)
        self.assertEqual(conf_doc["status"], "CONFLICT")
        self.assertIn("conflict.txt", conf_doc["conflicts"])

        # Hub resolves conflict inside Integration Worktree while user concurrently edits conflict.txt in main checkout
        int_wt = pathlib.Path(conf_doc["integration_worktree"])
        (int_wt / "conflict.txt").write_text("resolved-c1-and-c2\n", encoding="utf-8")
        (self.repo / "conflict.txt").write_text("user-concurrent-unsaved-edit\n", encoding="utf-8")

        _, fin_doc = self._run_cli("finalize", "--run", "r_conf")
        self.assertEqual(fin_doc["status"], "READY_BRANCH_SAVED")
        self.assertEqual(fin_doc["ready_branch"], "swarm/ready/r_conf")
        self.assertEqual((self.repo / "conflict.txt").read_text(encoding="utf-8"), "user-concurrent-unsaved-edit\n")
        saved_content = self._git(self.repo, "show", "swarm/ready/r_conf:conflict.txt")
        self.assertEqual(saved_content, "resolved-c1-and-c2")


    def test_atomic_launch_stdin_auto_wakes_standby_rolls_back_bad_preflight_and_caps_logs(self):
        ctl_dir = self.state_dir / "state"
        ctl_dir.mkdir(parents=True, exist_ok=True)
        ctl_file = ctl_dir / "control.json"
        ctl_file.write_text(json.dumps({"mode": "standby", "ttl_sec": 36000, "idle_sec": 0, "max_tabs": 8, "started_at": 10.0}), encoding="utf-8")
        (ctl_dir / "status.json").write_text(json.dumps({"mode": "standby", "stop_reason": "ttl_expired"}), encoding="utf-8")

        # Stale empty INITIALIZED shell (>30m old) should be auto-pruned on next init/launch
        stale_dir = self.state_dir / "swarms" / "run_stale_empty"
        stale_dir.mkdir(parents=True, exist_ok=True)
        (stale_dir / "manifest.json").write_text(json.dumps({
            "run_id": "run_stale_empty", "repo": str(self.repo), "state": "INITIALIZED",
            "created_at": 10.0, "updated_at": 10.0, "tasks": {},
        }), encoding="utf-8")

        # Offline supervisor or invalid schema during launch must leave zero new run directories
        bad_plan = json.dumps({"tasks": [{"task_id": "dup"}, {"task_id": "dup"}]})
        code, err = self._run_cli("launch", "--repo", str(self.repo), "--run-id", "r_bad", "--plan", "-", expect_ok=False, stdin_text=bad_plan)
        self.assertEqual(code, 2)
        self.assertEqual(err["error"]["code"], "ERR_DUPLICATE_TASK_ID")
        self.assertFalse((self.state_dir / "swarms" / "r_bad").exists())

        good_plan = json.dumps({"tasks": [
            {
                "task_id": "t_noisy",
                "title": "Noisy verify",
                "difficulty": "simple",
                "verify_cmd": "python3 -c 'print(\"X\" * 2500)'",
                "instructions": "LONG_INSTRUCTIONS_OMITTED_FROM_SUMMARY " * 30,
            }
        ]})
        code, err_off = self._run_cli("launch", "--repo", str(self.repo), "--run-id", "r_off", "--plan", "-", expect_ok=False, stdin_text=good_plan)
        self.assertEqual(code, 2)
        self.assertEqual(err_off["error"]["code"], "ERR_SUPERVISOR_OFFLINE")
        self.assertFalse((self.state_dir / "swarms" / "r_off").exists())

        def worker_fn(wt_dir: pathlib.Path, _diff: str, _seq: int, _intr: bool) -> str:
            (wt_dir / "noisy.txt").write_text("ok\n", encoding="utf-8")
            (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "noisy ok"}), encoding="utf-8")
            return "R" * 1500

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        stub.start()
        self.addCleanup(stub.close)

        code, doc = self._run_cli(
            "launch", "--repo", str(self.repo), "--run-id", "r_launch",
            "--parent-title", "Atomic Suite", "--plan", "-", "--poll-interval", "0.02",
            stdin_text=good_plan,
        )
        self.assertEqual(code, 0)
        self.assertEqual(doc["state"], "ALL_VERIFIED")
        self.assertFalse(stale_dir.exists())

        woken_ctl = json.loads(ctl_file.read_text(encoding="utf-8"))
        self.assertEqual(woken_ctl["mode"], "guard")
        self.assertGreater(woken_ctl["started_at"], 1000.0)

        # VERIFIED task must return slim final report only (no diagnostic noise)
        t_out = doc["tasks"][0]
        self.assertEqual(
            set(t_out.keys()),
            {"task_id", "title", "status", "difficulty", "branch", "commit_sha", "summary", "chat_url"},
        )
        self.assertEqual(t_out["summary"], "noisy ok")
        self.assertTrue(t_out["commit_sha"])
        # Full verify.log must still be persisted on disk for audit
        full_log = (self.state_dir / "swarms" / "r_launch" / "wt" / "t_noisy" / ".swarm" / "verify.log").read_text(encoding="utf-8").strip()
        self.assertEqual(len(full_log), 2500)

    def test_state_aware_middle_out_artifacts_on_repair_integrate_and_cancel(self):
        def worker_fn(wt_dir: pathlib.Path, _diff: str, _seq: int, _intr: bool) -> str:
            tid = wt_dir.name
            if tid == "t_pass":
                (wt_dir / "pass.txt").write_text("ok\n", encoding="utf-8")
                (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "pass report"}), encoding="utf-8")
                return "P" * 1500
            if tid == "t_fail_multiline":
                (wt_dir / "fail.txt").write_text("bad\n", encoding="utf-8")
                (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "claimed done"}), encoding="utf-8")
                return "\n".join([f"RESP_LINE_{i}" for i in range(1, 51)])
            if tid == "t_fail_oneline":
                (wt_dir / "one.txt").write_text("bad\n", encoding="utf-8")
                (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "one line"}), encoding="utf-8")
                return "SINGLE_RESP_OK"
            # t_no_result: omits .swarm/result.json with 40-line response
            return "\n".join(["HEAD_DIAG_REASON"] + [f"MID_{i}" for i in range(2, 40)] + ["TAIL_DIAG_CONCLUSION"])

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        stub.start()
        self.addCleanup(stub.close)

        multi_cmd = 'python3 -c "import sys; print(\'ROOT_CAUSE_LINE_1\'); [print(f\'noise_{i}\') for i in range(2, 80)]; print(\'FINAL_TAIL_LINE_80\'); sys.exit(1)"'
        one_cmd = 'python3 -c "import sys; print(\'HEAD_MARK_\' + \'E\' * 2400 + \'_TAIL_MARK\'); sys.exit(1)"'
        plan = json.dumps({"tasks": [
            {"task_id": "t_pass", "title": "Pass slice", "difficulty": "simple", "verify_cmd": 'python3 -c "print(\'G\' * 2000)"', "instructions": "pass"},
            {"task_id": "t_fail_multiline", "title": "Multi-line fail", "difficulty": "standard", "verify_cmd": multi_cmd, "instructions": "fail multi"},
            {"task_id": "t_fail_oneline", "title": "One-line fail", "difficulty": "standard", "verify_cmd": one_cmd, "instructions": "fail one"},
            {"task_id": "t_no_result", "title": "Missing result", "difficulty": "standard", "instructions": "missing"},
            {"task_id": "t_blocked_dep", "title": "Queued dep", "depends_on": ["t_fail_multiline"], "instructions": "dep"},
        ]})

        code, doc = self._run_cli("launch", "--repo", str(self.repo), "--run-id", "r_diag", "--plan", "-", "--poll-interval", "0.02", stdin_text=plan)
        self.assertEqual(code, 0)
        self.assertEqual(doc["state"], "NEEDS_ATTENTION")
        by_id = {t["task_id"]: t for t in doc["tasks"]}

        # 1. VERIFIED & QUEUED stay strictly slim
        for tid in ("t_pass", "t_blocked_dep"):
            self.assertNotIn("verify_output", by_id[tid])
            self.assertNotIn("latest_response", by_id[tid])
            self.assertNotIn("worktree", by_id[tid])
            self.assertNotIn("response_log", by_id[tid])
        self.assertEqual(by_id["t_pass"]["summary"], "pass report")

        # 2. Multi-line verify failure preserves BOTH head (ROOT_CAUSE_LINE_1) and tail (FINAL_TAIL_LINE_80)
        fm = by_id["t_fail_multiline"]
        self.assertEqual(fm["status"], "NEEDS_REPAIR")
        self.assertEqual(fm["verify_lines"], 80)
        self.assertIn("ROOT_CAUSE_LINE_1", fm["verify_output"])
        self.assertIn("FINAL_TAIL_LINE_80", fm["verify_output"])
        self.assertIn("omitted 35 lines (80 total)", fm["verify_output"])
        self.assertIn(fm["verify_log"], fm["verify_output"])
        self.assertEqual(len(pathlib.Path(fm["verify_log"]).read_text(encoding="utf-8").splitlines()), 80)

        # 3. Single-line huge dump uses single-line middle-out while full raw line is on disk
        fo = by_id["t_fail_oneline"]
        self.assertIn("HEAD_MARK_", fo["verify_output"])
        self.assertIn("_TAIL_MARK", fo["verify_output"])
        self.assertIn("...[omitted ", fo["verify_output"])
        self.assertEqual(len(pathlib.Path(fo["verify_log"]).read_text(encoding="utf-8").strip()), 2420)

        # 4. Missing result.json offloads full latest_response to last_response.txt with Middle-Out preview
        nr = by_id["t_no_result"]
        self.assertEqual(nr["status"], "NEEDS_REPAIR")
        self.assertIn("HEAD_DIAG_REASON", nr["latest_response"])
        self.assertIn("TAIL_DIAG_CONCLUSION", nr["latest_response"])
        self.assertIn("omitted 15 lines (40 total)", nr["latest_response"])
        self.assertEqual(len(pathlib.Path(nr["response_log"]).read_text(encoding="utf-8").splitlines()), 40)
        self.assertNotIn("verify_log", nr)

        # 5. CANCELED stays strictly slim
        _, canceled = self._run_cli("cancel", "--run", "r_diag")
        for t in canceled["tasks"]:
            self.assertNotIn("verify_output", t)
            self.assertNotIn("latest_response", t)
            self.assertNotIn("worktree", t)

        # 6. Integration verify failure also uses line-boundary Middle-Out + verify_log
        p_int = json.dumps({"tasks": [{"task_id": "t_pass", "title": "Pass", "instructions": "pass"}]})
        self._run_cli("launch", "--repo", str(self.repo), "--run-id", "r_int_fail", "--plan", "-", "--poll-interval", "0.02", stdin_text=p_int)
        code, fail_doc = self._run_cli("integrate", "--run", "r_int_fail", "--verify-cmd", multi_cmd, expect_ok=False)
        self.assertEqual(code, 1)
        self.assertEqual(fail_doc["status"], "VERIFY_FAILED")
        self.assertEqual(fail_doc["verify_lines"], 80)
        self.assertIn("ROOT_CAUSE_LINE_1", fail_doc["verify_output"])
        self.assertIn("FINAL_TAIL_LINE_80", fail_doc["verify_output"])
        self.assertIn("omitted 35 lines (80 total)", fail_doc["verify_output"])
        self.assertEqual(len(pathlib.Path(fail_doc["verify_log"]).read_text(encoding="utf-8").splitlines()), 80)


    def test_early_settlement_triggers_immediately_when_result_json_ready_and_idle(self):
        def worker_fn(wt_dir: pathlib.Path, _diff: str, _seq: int, _intr: bool) -> str:
            (wt_dir / "fast.txt").write_text("fast\n", encoding="utf-8")
            (wt_dir / ".swarm" / "result.json").write_text(json.dumps({"status": "done", "summary": "fast.txt added"}), encoding="utf-8")
            return "done"

        stub = FakeSupervisorSocket(self.sock_path, worker_fn)
        orig_get = stub.handle_get

        def idle_settling_get(path: str):
            code, doc = orig_get(path)
            if code == 200 and "lease" in doc:
                doc["lease"].update({"status": "SETTLING", "is_generating": False, "has_pending_card": False, "active_streams": 0})
            return code, doc

        stub.handle_get = idle_settling_get
        stub.start()
        self.addCleanup(stub.close)

        plan = json.dumps({"tasks": [{"task_id": "t_fast", "title": "Fast", "verify_cmd": "test -f fast.txt", "instructions": "fast"}]})
        code, doc = self._run_cli("launch", "--repo", str(self.repo), "--run-id", "r_fast", "--plan", "-", "--poll-interval", "0.02", stdin_text=plan)
        self.assertEqual(code, 0)
        self.assertEqual(doc["state"], "ALL_VERIFIED")
        self.assertEqual(len(stub.leases), 0)




class GswarmAccountResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gswarm-acct-"))
        self.root = self.tmp / "gauto_root"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(self.repo), check=True, capture_output=True)
        (self.repo / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=str(self.repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.repo), check=True, capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_raw(self, *args: str, env_extra=None):
        env = dict(os.environ)
        for k in ("GAUTO_ACCOUNT", "GSWARM_STATE_DIR", "GSWARM_SOCK"):
            env.pop(k, None)
        env["GAUTO_ROOT"] = str(self.root)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(["python3", str(GSWARM_BIN), *args], capture_output=True, text=True, env=env)
        raw = proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()
        return proc.returncode, json.loads(raw)

    def test_account_resolution_precedence_cli_and_overrides(self):
        import sys
        if str(REPO_DIR) not in sys.path:
            sys.path.insert(0, str(REPO_DIR))
        import account_ctx

        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)

        # default_account -> alpha
        rc, doc = self._run_raw("init", "--repo", str(self.repo), "--run-id", "r_def")
        self.assertEqual(rc, 0)
        self.assertTrue((alpha.swarms_dir / "r_def" / "manifest.json").is_file())

        # GAUTO_ACCOUNT=beta -> beta
        rc, doc = self._run_raw("init", "--repo", str(self.repo), "--run-id", "r_env", env_extra={"GAUTO_ACCOUNT": "beta"})
        self.assertEqual(rc, 0)
        self.assertTrue((beta.swarms_dir / "r_env" / "manifest.json").is_file())

        # -a alpha overrides GAUTO_ACCOUNT=beta
        rc, doc = self._run_raw("init", "-a", "alpha", "--repo", str(self.repo), "--run-id", "r_flag", env_extra={"GAUTO_ACCOUNT": "beta"})
        self.assertEqual(rc, 0)
        self.assertTrue((alpha.swarms_dir / "r_flag" / "manifest.json").is_file())

        # Orchestrator env overrides take precedence over default_account
        from swarm.orchestrator import SwarmOrchestrator
        custom_state = self.tmp / "custom_state"
        custom_sock = self.tmp / "custom.sock"
        saved = {k: os.environ.get(k) for k in ("GAUTO_ROOT", "GAUTO_ACCOUNT", "GSWARM_STATE_DIR", "GSWARM_SOCK")}
        try:
            os.environ["GAUTO_ROOT"] = str(self.root)
            os.environ["GSWARM_STATE_DIR"] = str(custom_state)
            os.environ["GSWARM_SOCK"] = str(custom_sock)
            orch = SwarmOrchestrator()
            self.assertEqual(orch.state_root, custom_state.resolve())
            self.assertEqual(orch.sock_path, custom_sock.resolve())
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_no_account_returns_err_no_account_and_explicit_overrides_work(self):
        rc, err = self._run_raw("init", "--repo", str(self.repo), "--run-id", "r_none")
        self.assertEqual(rc, 2)
        self.assertEqual(err["error"]["code"], "ERR_NO_ACCOUNT")

        custom_state = self.tmp / "override_state"
        custom_sock = self.tmp / "override.sock"
        rc_ok, _ = self._run_raw(
            "init", "--repo", str(self.repo), "--run-id", "r_ovr",
            "--state-dir", str(custom_state), "--sock", str(custom_sock),
        )
        self.assertEqual(rc_ok, 0)
        self.assertTrue((custom_state / "swarms" / "r_ovr" / "manifest.json").is_file())


if __name__ == "__main__":
    unittest.main()
