import http.server
import json
import os
import pathlib
import socketserver
import tempfile
import threading
import unittest

import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.lease_client import UnixLeaseClient


class _FakeBridgeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, status: int, doc: dict) -> None:
        raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        srv = self.server
        if self.path == "/v1/health":
            return self._send_json(200, dict(srv.health_doc))
        if self.path == "/v1/leases":
            return self._send_json(200, {"ok": True, "leases": list(srv.leases.values())})
        if self.path.startswith("/v1/leases/"):
            lid = self.path.split("/", 3)[3]
            if lid not in srv.leases:
                return self._send_json(404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "not found"}})
            return self._send_json(200, {"ok": True, "lease": srv.leases[lid]})
        return self._send_json(404, {"ok": False, "error": {"code": "ERR_NOT_FOUND", "message": self.path}})

    def do_POST(self):
        srv = self.server
        body = self._read_json()
        srv.requests.append(("POST", self.path, body))
        if callable(srv.on_post):
            srv.on_post(self.path, body)
        if self.path == "/v1/wake":
            if srv.wake_error:
                st, code, msg = srv.wake_error
                return self._send_json(st, {"ok": False, "error": {"code": code, "message": msg}})
            return self._send_json(200, dict(srv.health_doc, woke=True))
        if self.path == "/v1/leases/attach":
            chat_url = str(body.get("chat_url") or "")
            if not chat_url.startswith("https://gemini.google.com/app/"):
                return self._send_json(400, {"ok": False, "error": {"code": "ERR_INVALID_CHAT_URL", "message": "invalid chat url"}})
            rid = body.get("request_id") or ""
            if rid and rid in srv.idem:
                return self._send_json(201, srv.idem[rid])
            for existing_lid, rec in srv.leases.items():
                if rec.get("chat_url") == chat_url:
                    return self._send_json(409, {"ok": False, "error": {"code": "ERR_ALREADY_LEASED", "message": "already leased", "existing_lease_id": existing_lid}})
            srv.seq += 1
            lid = f"ls_{srv.seq:03d}"
            lease = {
                "lease_id": lid,
                "target_id": f"tab_{srv.seq}",
                "chat_url": chat_url,
                "title": "Attached Chat",
                "model": "neon",
                "status": "TURN_COMPLETED",
                "turn_seq": 0,
                "latest_response": "Existing answer preview text.",
            }
            srv.leases[lid] = lease
            resp = {
                "ok": True,
                "lease_id": lid,
                "target_id": lease["target_id"],
                "chat_url": chat_url,
                "title": lease["title"],
                "status": lease["status"],
                "latest_response": lease["latest_response"],
            }
            if rid:
                srv.idem[rid] = resp
            return self._send_json(201, resp)
        if self.path.endswith("/send") and self.path.startswith("/v1/leases/"):
            lid = self.path.split("/")[3]
            if lid not in srv.leases:
                return self._send_json(404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "not found"}})
            if srv.send_error:
                st, code, msg = srv.send_error
                return self._send_json(st, {"ok": False, "error": {"code": code, "message": msg}})
            lease = srv.leases[lid]
            lease["turn_seq"] = int(lease.get("turn_seq") or 0) + 1
            if body.get("model"):
                lease["model"] = body["model"]
            if body.get("title"):
                lease["title"] = body["title"]
            lease["status"] = "RUNNING"
            return self._send_json(200, {
                "ok": True,
                "lease_id": lid,
                "turn_seq": lease["turn_seq"],
                "model": lease["model"],
                "desired_title": lease.get("title") or "",
            })
        if self.path.endswith("/stop") and self.path.startswith("/v1/leases/"):
            lid = self.path.split("/")[3]
            if lid not in srv.leases:
                return self._send_json(404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "not found"}})
            srv.leases[lid]["status"] = "TURN_COMPLETED"
            return self._send_json(200, {"ok": True, "lease_id": lid, "stopped": True})
        if self.path == "/v1/leases":
            if srv.create_error:
                st, code, msg = srv.create_error
                return self._send_json(st, {"ok": False, "error": {"code": code, "message": msg}})
            rid = body.get("request_id") or ""
            if rid and rid in srv.idem:
                return self._send_json(201, srv.idem[rid])
            srv.seq += 1
            lid = f"ls_{srv.seq:03d}"
            chat_url = f"https://gemini.google.com/app/{srv.acct}_{srv.seq:03d}"
            lease = {
                "lease_id": lid,
                "target_id": f"tab_{srv.seq}",
                "chat_url": chat_url,
                "title": body.get("title") or "",
                "model": body.get("model") or "neon",
                "status": "STARTING",
                "turn_seq": 1,
            }
            srv.leases[lid] = lease
            resp = {
                "ok": True,
                "lease_id": lid,
                "target_id": lease["target_id"],
                "chat_url": chat_url,
                "model": lease["model"],
                "turn_seq": 1,
                "desired_title": lease["title"],
            }
            if rid:
                srv.idem[rid] = resp
            return self._send_json(201, resp)
        return self._send_json(404, {"ok": False, "error": {"code": "ERR_NOT_FOUND", "message": self.path}})

    def do_DELETE(self):
        srv = self.server
        srv.requests.append(("DELETE", self.path, {}))
        if self.path.startswith("/v1/leases/"):
            lid = self.path.split("/", 3)[3]
            if lid not in srv.leases:
                return self._send_json(404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND", "message": "not found"}})
            del srv.leases[lid]
            return self._send_json(200, {"ok": True, "lease_id": lid})
        return self._send_json(404, {"ok": False, "error": {"code": "ERR_NOT_FOUND", "message": self.path}})


class _UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True

    def __init__(self, sock_path: pathlib.Path, acct: str, auth_state: str = "OK"):
        if sock_path.exists():
            sock_path.unlink()
        self.acct = acct
        self.seq = 0
        self.leases = {}
        self.idem = {}
        self.requests = []
        self.wake_error = None
        self.create_error = None
        self.send_error = None
        self.on_post = None
        self.health_doc = {
            "ok": True,
            "mode": "guard",
            "auth_state": auth_state,
            "active_leases": 0,
        }
        super().__init__(str(sock_path), _FakeBridgeHandler)
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self.shutdown()
        self.server_close()


class LeaseClientExtensionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sock_path = pathlib.Path(self.tmp.name) / "supervisor.sock"
        self.srv = _UnixHTTPServer(self.sock_path, "acct1")
        self.addCleanup(self.srv.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_create_lease_passes_request_id_and_list_leases_returns_all(self):
        client = UnixLeaseClient(self.sock_path)
        st, doc = client.create_lease("neon", "hello", title="T1", request_id="req-123")
        self.assertEqual(st, 201)
        self.assertTrue(doc["ok"])
        self.assertEqual(self.srv.requests[-1][2].get("request_id"), "req-123")

        # Idempotent retry returns the same lease
        st2, doc2 = client.create_lease("neon", "hello", title="T1", request_id="req-123")
        self.assertEqual(st2, 201)
        self.assertEqual(doc2["lease_id"], doc["lease_id"])

        st3, listed = client.list_leases()
        self.assertEqual(st3, 200)
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["leases"]), 1)
        self.assertEqual(listed["leases"][0]["lease_id"], doc["lease_id"])

    def test_attach_lease_passes_url_idle_and_request_id(self):
        client = UnixLeaseClient(self.sock_path)
        st, doc = client.attach_lease("https://gemini.google.com/app/chat_x", idle_timeout_sec=1800, request_id="att-123")
        self.assertEqual(st, 201)
        self.assertTrue(doc["ok"])
        self.assertEqual(self.srv.requests[-1][1], "/v1/leases/attach")
        self.assertEqual(self.srv.requests[-1][2], {
            "chat_url": "https://gemini.google.com/app/chat_x",
            "idle_timeout_sec": 1800,
            "request_id": "att-123",
        })


import subprocess

from account_ctx import add_account


def _write_json(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class GtaskCliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.servers = {}
        self.accounts = {}

    def _add_sandbox(self, name: str, status: dict = None, start_server: bool = True, auth_state: str = "OK"):
        ctx = add_account(name, root=self.root)
        self.accounts[name] = ctx
        if status is not None:
            _write_json(ctx.status_file, status)
        if start_server:
            srv = _UnixHTTPServer(ctx.sock_path, name, auth_state=auth_state)
            self.servers[name] = srv
            self.addCleanup(srv.stop)
        return ctx

    def _run_gtask(self, *args: str):
        env = dict(os.environ)
        env["GAUTO_ROOT"] = str(self.root)
        env.pop("GAUTO_ACCOUNT", None)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "gtask"), *args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc


class GtaskAccountsTests(GtaskCliBase):
    def test_accounts_reports_all_registered_sandboxes(self):
        self._add_sandbox(
            "alpha",
            status={
                "running": True,
                "auth_state": "OK",
                "signed_in_account": "alpha@example.com",
                "active_leases": 2,
                "stop_reason": "",
            },
            auth_state="OK",
        )
        self.servers["alpha"].health_doc["active_leases"] = 2

        self._add_sandbox(
            "beta",
            status={
                "running": False,
                "auth_state": "AUTH_REQUIRED",
                "signed_in_account": "beta@example.com",
                "active_leases": 0,
                "stop_reason": "auth_required",
            },
            start_server=False,
        )

        proc = self._run_gtask("accounts", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        data = json.loads(proc.stdout)
        by_name = {item["name"]: item for item in data["accounts"]}
        self.assertEqual(set(by_name.keys()), {"alpha", "beta"})

        self.assertTrue(by_name["alpha"]["running"])
        self.assertEqual(by_name["alpha"]["auth_state"], "OK")
        self.assertEqual(by_name["alpha"]["signed_in_account"], "alpha@example.com")
        self.assertEqual(by_name["alpha"]["active_leases"], 2)
        self.assertEqual(by_name["alpha"]["free_slots"], 3)
        self.assertEqual(by_name["alpha"]["recent_halt_reason"], "")

        self.assertFalse(by_name["beta"]["running"])
        self.assertEqual(by_name["beta"]["auth_state"], "AUTH_REQUIRED")
        self.assertEqual(by_name["beta"]["signed_in_account"], "beta@example.com")
        self.assertEqual(by_name["beta"]["active_leases"], 0)
        self.assertEqual(by_name["beta"]["free_slots"], 5)
        self.assertEqual(by_name["beta"]["recent_halt_reason"], "auth_required")


import concurrent.futures
import re

from task.store import TaskStore


class GtaskLifecycleTests(GtaskCliBase):
    def test_new_defaults_to_default_account_persists_and_passes_request_id(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        proc = self._run_gtask("new", "-m", "carbon", "-t", "Research", "--max-steers", "7", "--idle", "90m", "Summarize X", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertRegex(res["task_id"], r"^t_[0-9a-f]{6}$")
        self.assertEqual(res["account"], "main")
        self.assertEqual(res["lease_id"], "ls_001")
        self.assertEqual(res["status"], "ACTIVE")
        self.assertEqual(res["model"], "carbon")
        self.assertEqual(res["max_steers"], 7)
        self.assertEqual(res["idle_timeout_sec"], 5400)

        create_reqs = [r for r in self.servers["main"].requests if r[1] == "/v1/leases"]
        self.assertEqual(len(create_reqs), 1)
        self.assertTrue(create_reqs[0][2].get("request_id"))

        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertIn(res["task_id"], saved["tasks"])
        self.assertEqual(saved["tasks"][res["task_id"]]["chat_url"], res["chat_url"])

    def test_new_explicit_account_and_auto_routing(self):
        # Stopped
        self._add_sandbox("stopped", status={"running": False, "auth_state": "OK", "active_leases": 0}, start_server=False)
        # AUTH_REQUIRED
        self._add_sandbox("needs_auth", status={"running": True, "auth_state": "AUTH_REQUIRED", "active_leases": 0}, auth_state="AUTH_REQUIRED")
        # CAPTCHA_HALT
        self._add_sandbox("captcha", status={"running": True, "auth_state": "CAPTCHA_HALT", "active_leases": 0}, auth_state="CAPTCHA_HALT")
        # Full (5/5)
        self._add_sandbox("full", status={"running": True, "auth_state": "OK", "active_leases": 5})
        self.servers["full"].health_doc["active_leases"] = 5
        # Busy (3/5)
        self._add_sandbox("busy", status={"running": True, "auth_state": "OK", "active_leases": 3})
        self.servers["busy"].health_doc["active_leases"] = 3
        # Least loaded (1/5)
        self._add_sandbox("light", status={"running": True, "auth_state": "OK", "active_leases": 1})
        self.servers["light"].health_doc["active_leases"] = 1

        proc = self._run_gtask("new", "--auto", "Do work", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertEqual(res["account"], "light")

        proc2 = self._run_gtask("new", "-a", "busy", "Target busy", "--json")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr} stdout={proc2.stdout}")
        self.assertEqual(json.loads(proc2.stdout)["account"], "busy")

    def test_auto_fails_cleanly_when_no_eligible_sandbox(self):
        self._add_sandbox("stopped", status={"running": False, "auth_state": "OK", "active_leases": 0}, start_server=False)
        self._add_sandbox("full", status={"running": True, "auth_state": "OK", "active_leases": 5})
        self.servers["full"].health_doc["active_leases"] = 5
        proc = self._run_gtask("new", "--auto", "Do work", "--json")
        self.assertNotEqual(proc.returncode, 0)
        res = json.loads(proc.stdout)
        self.assertEqual(res["error"]["code"], "ERR_NO_ELIGIBLE_SANDBOX")
        self.assertFalse((self.root / "tasks.json").exists())

    def test_validation_errors_exit_code_2_without_mutating_store(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        cases = [
            ("new", "   ", "--json"),
            ("new", "-d", "impossible", "hi", "--json"),
            ("new", "-a", "main", "--auto", "hi", "--json"),
            ("new", "-a", "ghost", "hi", "--json"),
        ]
        for args in cases:
            with self.subTest(args=args):
                proc = self._run_gtask(*args)
                self.assertEqual(proc.returncode, 2, msg=f"args={args} stdout={proc.stdout} stderr={proc.stderr}")
                self.assertFalse((self.root / "tasks.json").exists())

    def test_ls_empty_and_live_reconciliation_preserves_chat_url(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        empty = self._run_gtask("ls", "--json")
        self.assertEqual(empty.returncode, 0, msg=empty.stderr)
        self.assertEqual(json.loads(empty.stdout), [])

        r1 = json.loads(self._run_gtask("new", "Task 1", "--json").stdout)
        r2 = json.loads(self._run_gtask("new", "Task 2", "--json").stdout)
        # Simulate container restart / closed tab for Task 1
        del self.servers["main"].leases[r1["lease_id"]]

        ls_active = json.loads(self._run_gtask("ls", "--json").stdout)
        self.assertEqual([t["task_id"] for t in ls_active], [r2["task_id"]])

        ls_all = json.loads(self._run_gtask("ls", "--all", "--json").stdout)
        by_id = {t["task_id"]: t for t in ls_all}
        self.assertEqual(by_id[r1["task_id"]]["status"], "RELEASED")
        self.assertEqual(by_id[r1["task_id"]]["chat_url"], r1["chat_url"])
        self.assertEqual(by_id[r2["task_id"]]["status"], "ACTIVE")

    def test_rm_releases_lease_and_preserves_chat_url(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        r1 = json.loads(self._run_gtask("new", "Task to remove", "--json").stdout)
        proc = self._run_gtask("rm", r1["task_id"], "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertEqual(res["status"], "RELEASED")
        self.assertEqual(res["chat_url"], r1["chat_url"])
        self.assertNotIn(r1["lease_id"], self.servers["main"].leases)
        del_reqs = [r for r in self.servers["main"].requests if r[0] == "DELETE"]
        self.assertEqual(len(del_reqs), 1)
        self.assertEqual(del_reqs[0][1], f"/v1/leases/{r1['lease_id']}")

        ls_all = json.loads(self._run_gtask("ls", "--all", "--json").stdout)
        self.assertEqual(ls_all[0]["status"], "RELEASED")
        self.assertEqual(ls_all[0]["chat_url"], r1["chat_url"])

    def test_concurrent_flock_writes_do_not_drop_tasks(self):
        store = TaskStore(root=self.root)

        def write_one(idx: int) -> str:
            rec = store.create_task(
                {
                    "account": "main",
                    "lease_id": f"ls_{idx:03d}",
                    "chat_url": f"https://gemini.google.com/app/c_{idx:03d}",
                    "title": f"T{idx}",
                    "model": "neon",
                    "status": "ACTIVE",
                    "steer_count": 0,
                    "max_steers": 5,
                    "idle_timeout_sec": 7200,
                }
            )
            return rec["task_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(write_one, range(24)))

        self.assertEqual(len(set(ids)), 24)
        self.assertEqual(len(store.list_tasks()), 24)

    def test_attach_normalizes_id_and_url_and_persists_task(self):
        self._add_sandbox("pro01", status={"running": True, "auth_state": "OK", "active_leases": 0})
        proc = self._run_gtask("attach", "-a", "pro01", "--max-steers", "8", "--idle", "90m", "abc_123-XYZ", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["account"], "pro01")
        self.assertEqual(res["chat_url"], "https://gemini.google.com/app/abc_123-XYZ")
        self.assertEqual(res["status"], "ACTIVE")
        self.assertEqual(res["max_steers"], 8)
        self.assertEqual(res["idle_timeout_sec"], 5400)
        self.assertEqual(res["latest_response"], "Existing answer preview text.")
        stored = TaskStore(root=self.root).get_task(res["task_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["lease_id"], res["lease_id"])

    def test_attach_rejects_invalid_urls_with_exit_2(self):
        self._add_sandbox("pro01", status={"running": True, "auth_state": "OK", "active_leases": 0})
        for bad in ("https://gemini.google.com/u/1/app/abc", "https://evil.com/app/abc", "https://gemini.google.com/app"):
            proc = self._run_gtask("attach", "-a", "pro01", bad, "--json")
            self.assertEqual(proc.returncode, 2, msg=f"bad={bad} stdout={proc.stdout} stderr={proc.stderr}")
            err = json.loads(proc.stdout)
            self.assertEqual(err["error"]["code"], "ERR_INVALID_CHAT_URL")
        self.assertEqual(self.servers["pro01"].requests, [])
        self.assertEqual(TaskStore(root=self.root).list_tasks(), [])

    def test_attach_duplicate_409_relinks_existing_task_without_duplicate_tab(self):
        self._add_sandbox("pro01", status={"running": True, "auth_state": "OK", "active_leases": 0})
        url = "https://gemini.google.com/app/dup_chat_99"
        first = json.loads(self._run_gtask("attach", "-a", "pro01", url, "--json").stdout)
        # Second attach hits 409 ERR_ALREADY_LEASED and returns existing Task Session
        proc2 = self._run_gtask("attach", "-a", "pro01", url, "--json")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr} stdout={proc2.stdout}")
        second = json.loads(proc2.stdout)
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertEqual(second["lease_id"], first["lease_id"])
        self.assertEqual(len(self.servers["pro01"].leases), 1)
        self.assertEqual(len(TaskStore(root=self.root).list_tasks()), 1)


class GtaskSupervisionTests(GtaskCliBase):
    def test_read_fetches_live_lease_bounds_preview_and_supports_full(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        created = json.loads(self._run_gtask("new", "Summarize", "--json").stdout)
        lid = created["lease_id"]
        long_text = "A" * 1200
        self.servers["main"].leases[lid].update(
            {
                "status": "TURN_COMPLETED",
                "turn_seq": 2,
                "approvals": 3,
                "title": "Updated Title",
                "latest_response": long_text,
            }
        )

        proc = self._run_gtask("read", created["task_id"], "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["task_id"], created["task_id"])
        self.assertEqual(res["status"], "TURN_COMPLETED")
        self.assertEqual(res["turn_seq"], 2)
        self.assertEqual(res["approvals"], 3)
        self.assertEqual(res["chat_url"], created["chat_url"])
        self.assertLess(len(res["latest_response"]), len(long_text))
        self.assertTrue(res["truncated"])

        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tasks"][created["task_id"]]["title"], "Updated Title")

        full_proc = self._run_gtask("read", created["task_id"], "--full", "--json")
        self.assertEqual(full_proc.returncode, 0, msg=f"stderr={full_proc.stderr} stdout={full_proc.stdout}")
        full_res = json.loads(full_proc.stdout)
        self.assertEqual(full_res["latest_response"], long_text)
        self.assertFalse(full_res["truncated"])

    def test_send_updates_metadata_and_enforces_steer_budget(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        created = json.loads(self._run_gtask("new", "--max-steers", "2", "Initial", "--json").stdout)
        tid = created["task_id"]

        p1 = self._run_gtask("send", tid, "-m", "carbon", "--interrupt", "-t", "Escalated", "Refine 1", "--json")
        self.assertEqual(p1.returncode, 0, msg=f"stderr={p1.stderr} stdout={p1.stdout}")
        r1 = json.loads(p1.stdout)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["steer_count"], 1)
        self.assertEqual(r1["max_steers"], 2)
        self.assertEqual(r1["model"], "carbon")
        self.assertEqual(r1["title"], "Escalated")

        p2 = self._run_gtask("send", tid, "Refine 2", "--json")
        self.assertEqual(p2.returncode, 0, msg=f"stderr={p2.stderr} stdout={p2.stdout}")
        self.assertEqual(json.loads(p2.stdout)["steer_count"], 2)

        send_reqs_before = [r for r in self.servers["main"].requests if r[1].endswith("/send")]
        self.assertEqual(len(send_reqs_before), 2)
        self.assertTrue(send_reqs_before[0][2]["interrupt"])
        self.assertEqual(send_reqs_before[0][2]["model"], "carbon")

        # 3rd send exceeds max_steers=2 -> exit code 3, no /send request emitted
        p3 = self._run_gtask("send", tid, "Refine 3", "--json")
        self.assertEqual(p3.returncode, 3, msg=f"stderr={p3.stderr} stdout={p3.stdout}")
        err = json.loads(p3.stdout)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "ERR_STEER_BUDGET_EXCEEDED")
        self.assertEqual(err["error"]["steer_count"], 2)
        self.assertEqual(err["error"]["max_steers"], 2)
        self.assertEqual(err["error"]["chat_url"], created["chat_url"])
        send_reqs_after = [r for r in self.servers["main"].requests if r[1].endswith("/send")]
        self.assertEqual(len(send_reqs_after), 2)

        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tasks"][tid]["steer_count"], 2)
        self.assertEqual(saved["tasks"][tid]["model"], "carbon")
        self.assertEqual(saved["tasks"][tid]["title"], "Escalated")

    def test_send_fails_fast_on_auth_or_captcha_halt(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        created = json.loads(self._run_gtask("new", "Initial", "--json").stdout)
        tid = created["task_id"]
        self.servers["main"].send_error = (503, "ERR_AUTH_REQUIRED", "sign in required")
        proc = self._run_gtask("send", tid, "Follow up", "--json")
        self.assertNotEqual(proc.returncode, 0)
        err = json.loads(proc.stdout)
        self.assertEqual(err["error"]["code"], "ERR_AUTH_REQUIRED")
        self.assertEqual(err["error"]["chat_url"], created["chat_url"])
        self.assertEqual(err["error"]["vnc_port"], self.accounts["main"].vnc_port)

    def test_stop_halts_generation_and_keeps_lease_open(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        created = json.loads(self._run_gtask("new", "Long job", "--json").stdout)
        tid = created["task_id"]
        lid = created["lease_id"]
        proc = self._run_gtask("stop", tid, "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertTrue(res["stopped"])
        self.assertIn(lid, self.servers["main"].leases)
        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tasks"][tid]["status"], "ACTIVE")

    def test_read_halts_on_status_or_matching_card_skipped_anomaly(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t_other = json.loads(self._run_gtask("new", "Other task", "--json").stdout)
        t_card = json.loads(self._run_gtask("new", "Card task", "--json").stdout)
        t_auth = json.loads(self._run_gtask("new", "Auth task", "--json").stdout)
        t_cap = json.loads(self._run_gtask("new", "Captcha task", "--json").stdout)
        t_tab = json.loads(self._run_gtask("new", "Tab task", "--json").stdout)

        card_cid = t_card["chat_url"].rsplit("/", 1)[-1]
        diag_path = self.accounts["main"].state_dir / "diagnostics.jsonl"
        diag_path.write_text(
            json.dumps({
                "kind": "card_skipped",
                "reason": "button_disabled",
                "chat_id": card_cid,
                "ts": "2026-12-25T00:00:00Z",
            }) + "\n",
            encoding="utf-8",
        )
        # Non-matching task stays RUNNING
        self.servers["main"].leases[t_other["lease_id"]]["status"] = "RUNNING"
        other_res = json.loads(self._run_gtask("read", t_other["task_id"], "--json").stdout)
        self.assertEqual(other_res["status"], "RUNNING")
        self.assertIsNone(other_res["anomaly"])

        # Matching card_skipped -> HALTED
        self.servers["main"].leases[t_card["lease_id"]]["status"] = "RUNNING"
        card_res = json.loads(self._run_gtask("read", t_card["task_id"], "--json").stdout)
        self.assertEqual(card_res["status"], "HALTED")
        self.assertIn("card_skipped", card_res["halt_reason"])
        self.assertIn("button_disabled", card_res["halt_reason"])
        self.assertEqual(card_res["chat_url"], t_card["chat_url"])
        self.assertEqual(card_res["vnc_port"], self.accounts["main"].vnc_port)

        for created, halt_status in (
            (t_auth, "AUTH_REQUIRED"),
            (t_cap, "CAPTCHA_HALT"),
            (t_tab, "TAB_CLOSED"),
        ):
            with self.subTest(halt_status=halt_status):
                self.servers["main"].leases[created["lease_id"]]["status"] = halt_status
                r = json.loads(self._run_gtask("read", created["task_id"], "--json").stdout)
                self.assertEqual(r["status"], "HALTED")
                self.assertEqual(r["halt_reason"], halt_status)
                self.assertEqual(r["vnc_port"], self.accounts["main"].vnc_port)
                saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["tasks"][created["task_id"]]["status"], "HALTED")

    def test_card_skipped_superseded_by_auto_approved_does_not_halt(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t_ok = json.loads(self._run_gtask("new", "Transient card task", "--json").stdout)
        cid = t_ok["chat_url"].rsplit("/", 1)[-1]
        (self.accounts["main"].state_dir / "diagnostics.jsonl").write_text(
            json.dumps({
                "kind": "card_skipped",
                "reason": "button_disabled",
                "chat_id": cid,
                "epoch": 1798160438.604,
                "ts": "2026-12-25T09:00:38+0800",
            }) + "\n",
            encoding="utf-8",
        )
        (self.accounts["main"].state_dir / "events.jsonl").write_text(
            json.dumps({
                "kind": "auto_approved",
                "url": t_ok["chat_url"],
                "epoch": 1798160438.744,
                "ts": "2026-12-25T09:00:38+0800",
            }) + "\n",
            encoding="utf-8",
        )
        self.servers["main"].leases[t_ok["lease_id"]]["status"] = "RUNNING"
        res = json.loads(self._run_gtask("read", t_ok["task_id"], "--json").stdout)
        self.assertEqual(res["status"], "RUNNING")
        self.assertIsNone(res["anomaly"])

    def test_wait_all_any_halt_and_timeout(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t1 = json.loads(self._run_gtask("new", "Job 1", "--json").stdout)
        t2 = json.loads(self._run_gtask("new", "Job 2", "--json").stdout)
        self.servers["main"].leases[t1["lease_id"]]["status"] = "TURN_COMPLETED"
        self.servers["main"].leases[t2["lease_id"]]["status"] = "RUNNING"

        # --any succeeds immediately when t1 is TURN_COMPLETED
        p_any = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--any", "--timeout", "2s", "--json")
        self.assertEqual(p_any.returncode, 0, msg=f"stderr={p_any.stderr} stdout={p_any.stdout}")
        r_any = json.loads(p_any.stdout)
        self.assertTrue(r_any["ok"])
        self.assertEqual(r_any["outcome"], "COMPLETED")

        # wait all times out when t2 stays RUNNING
        p_to = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--timeout", "1s", "--json")
        self.assertNotEqual(p_to.returncode, 0)
        r_to = json.loads(p_to.stdout)
        self.assertEqual(r_to["error"]["code"], "ERR_WAIT_TIMEOUT")

        # wait returns exit 0 when all complete
        self.servers["main"].leases[t2["lease_id"]]["status"] = "TURN_COMPLETED"
        p_ok = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--timeout", "2s", "--json")
        self.assertEqual(p_ok.returncode, 0, msg=f"stderr={p_ok.stderr} stdout={p_ok.stdout}")
        self.assertEqual(json.loads(p_ok.stdout)["outcome"], "COMPLETED")

        # wait returns non-zero when a session is HALTED
        self.servers["main"].leases[t2["lease_id"]]["status"] = "CAPTCHA_HALT"
        p_halt = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--timeout", "2s", "--json")
        self.assertNotEqual(p_halt.returncode, 0)
        r_halt = json.loads(p_halt.stdout)
        self.assertEqual(r_halt["error"]["code"], "ERR_TASK_HALTED")
        halted = [s for s in r_halt["error"]["sessions"] if s["status"] == "HALTED"]
        self.assertEqual(len(halted), 1)
        self.assertEqual(halted[0]["halt_reason"], "CAPTCHA_HALT")
        self.assertEqual(halted[0]["vnc_port"], self.accounts["main"].vnc_port)

    def test_ls_shows_live_turn_seq_and_generating_state(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t_gen = json.loads(self._run_gtask("new", "Generating task", "--json").stdout)
        t_done = json.loads(self._run_gtask("new", "Done task", "--json").stdout)
        self.servers["main"].leases[t_gen["lease_id"]].update({
            "turn_seq": 3,
            "is_generating": True,
            "status": "RUNNING",
            "has_pending_card": False,
            "approvals": 2,
        })
        self.servers["main"].leases[t_done["lease_id"]].update({
            "turn_seq": 1,
            "is_generating": False,
            "status": "TURN_COMPLETED",
            "has_pending_card": False,
            "approvals": 0,
        })

        p_json = self._run_gtask("ls", "--json")
        self.assertEqual(p_json.returncode, 0, msg=p_json.stderr)
        by_id = {t["task_id"]: t for t in json.loads(p_json.stdout)}
        self.assertEqual(by_id[t_gen["task_id"]]["turn_seq"], 3)
        self.assertTrue(by_id[t_gen["task_id"]]["is_generating"])
        self.assertEqual(by_id[t_gen["task_id"]]["lease_status"], "RUNNING")
        self.assertEqual(by_id[t_gen["task_id"]]["approvals"], 2)
        self.assertEqual(by_id[t_done["task_id"]]["turn_seq"], 1)
        self.assertFalse(by_id[t_done["task_id"]]["is_generating"])
        self.assertEqual(by_id[t_done["task_id"]]["lease_status"], "TURN_COMPLETED")

        # Ephemeral is_generating must NOT be persisted in tasks.json, while turn_seq IS synced.
        stored = TaskStore(root=self.root).get_task(t_gen["task_id"])
        self.assertEqual(stored["turn_seq"], 3)
        self.assertNotIn("is_generating", stored)

        p_txt = self._run_gtask("ls")
        self.assertEqual(p_txt.returncode, 0, msg=p_txt.stderr)
        self.assertIn("t=3 gen", p_txt.stdout)
        self.assertIn("t=1 done", p_txt.stdout)

    def test_wait_partial_success_on_timeout_and_halt(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t1 = json.loads(self._run_gtask("new", "Fast job", "--json").stdout)
        t2 = json.loads(self._run_gtask("new", "Slow job", "--json").stdout)
        self.servers["main"].leases[t1["lease_id"]]["status"] = "TURN_COMPLETED"
        self.servers["main"].leases[t2["lease_id"]]["status"] = "RUNNING"

        # --partial on timeout with 1 completed + 1 running returns exit 0, outcome=PARTIAL
        p_pt = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--partial", "--timeout", "1s", "--json")
        self.assertEqual(p_pt.returncode, 0, msg=f"stderr={p_pt.stderr} stdout={p_pt.stdout}")
        r_pt = json.loads(p_pt.stdout)
        self.assertTrue(r_pt["ok"])
        self.assertEqual(r_pt["outcome"], "PARTIAL")
        self.assertTrue(r_pt["timed_out"])
        self.assertEqual(r_pt["completed_ids"], [t1["task_id"]])
        self.assertEqual(r_pt["pending_ids"], [t2["task_id"]])
        self.assertEqual(r_pt["halted_ids"], [])

        p_pt_txt = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--partial", "--timeout", "1s")
        self.assertEqual(p_pt_txt.returncode, 0, msg=p_pt_txt.stderr)
        self.assertIn("Wait PARTIAL (completed=1 halted=0 pending=1):", p_pt_txt.stdout)

        # --partial on halt with 1 completed + 1 halted returns exit 0, outcome=PARTIAL
        self.servers["main"].leases[t2["lease_id"]]["status"] = "CAPTCHA_HALT"
        p_ph = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--partial", "--timeout", "2s", "--json")
        self.assertEqual(p_ph.returncode, 0, msg=f"stderr={p_ph.stderr} stdout={p_ph.stdout}")
        r_ph = json.loads(p_ph.stdout)
        self.assertTrue(r_ph["ok"])
        self.assertEqual(r_ph["outcome"], "PARTIAL")
        self.assertFalse(r_ph["timed_out"])
        self.assertEqual(r_ph["completed_ids"], [t1["task_id"]])
        self.assertEqual(r_ph["halted_ids"], [t2["task_id"]])
        self.assertEqual(r_ph["pending_ids"], [])

        # --partial with 0 completed still returns non-zero with structured partition lists
        self.servers["main"].leases[t1["lease_id"]]["status"] = "RUNNING"
        self.servers["main"].leases[t2["lease_id"]]["status"] = "RUNNING"
        p_zero = self._run_gtask("wait", t1["task_id"], t2["task_id"], "--partial", "--timeout", "1s", "--json")
        self.assertNotEqual(p_zero.returncode, 0)
        r_zero = json.loads(p_zero.stdout)
        self.assertEqual(r_zero["error"]["code"], "ERR_WAIT_TIMEOUT")
        self.assertEqual(r_zero["error"]["completed_ids"], [])
        self.assertEqual(r_zero["error"]["pending_ids"], [t1["task_id"], t2["task_id"]])

    def test_prune_reclaims_idle_completed_across_sandboxes_and_skips_active(self):
        self._add_sandbox("alpha", status={"running": True, "auth_state": "OK", "active_leases": 0})
        self._add_sandbox("beta", status={"running": True, "auth_state": "OK", "active_leases": 0})
        self._add_sandbox("offline", status={"running": False, "auth_state": "OK", "active_leases": 0}, start_server=False)

        old_ts = "2020-01-01T00:00:00Z"
        t_alpha_old = json.loads(self._run_gtask("new", "-a", "alpha", "Old completed", "--json").stdout)
        t_alpha_fresh = json.loads(self._run_gtask("new", "-a", "alpha", "Fresh completed", "--json").stdout)
        t_beta_run = json.loads(self._run_gtask("new", "-a", "beta", "Still running", "--json").stdout)
        t_beta_card = json.loads(self._run_gtask("new", "-a", "beta", "Pending card", "--json").stdout)
        t_beta_old = json.loads(self._run_gtask("new", "-a", "beta", "Beta old", "--json").stdout)

        self.servers["alpha"].leases[t_alpha_old["lease_id"]].update({"status": "TURN_COMPLETED", "last_activity_at": old_ts})
        self.servers["alpha"].leases[t_alpha_fresh["lease_id"]].update({"status": "TURN_COMPLETED"})
        self.servers["beta"].leases[t_beta_run["lease_id"]].update({"status": "RUNNING", "last_activity_at": old_ts})
        self.servers["beta"].leases[t_beta_card["lease_id"]].update({"status": "TURN_COMPLETED", "has_pending_card": True, "last_activity_at": old_ts})
        self.servers["beta"].leases[t_beta_old["lease_id"]].update({"status": "TURN_COMPLETED", "last_activity_at": old_ts})

        store = TaskStore(root=self.root)
        for tid in (t_alpha_old["task_id"], t_beta_run["task_id"], t_beta_card["task_id"], t_beta_old["task_id"]):
            store.update_task(tid, lambda item: item.__setitem__("last_activity_at", old_ts))

        proc = self._run_gtask("prune", "--idle", "2h", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["reclaimed_count"], 2)
        self.assertEqual(set(res["reclaimed_ids"]), {t_alpha_old["task_id"], t_beta_old["task_id"]})

        self.assertNotIn(t_alpha_old["lease_id"], self.servers["alpha"].leases)
        self.assertIn(t_alpha_fresh["lease_id"], self.servers["alpha"].leases)
        self.assertIn(t_beta_run["lease_id"], self.servers["beta"].leases)
        self.assertIn(t_beta_card["lease_id"], self.servers["beta"].leases)
        self.assertNotIn(t_beta_old["lease_id"], self.servers["beta"].leases)

        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))["tasks"]
        for reclaimed_t in (t_alpha_old, t_beta_old):
            self.assertEqual(saved[reclaimed_t["task_id"]]["status"], "RELEASED")
            self.assertEqual(saved[reclaimed_t["task_id"]]["chat_url"], reclaimed_t["chat_url"])
        for kept_t in (t_alpha_fresh, t_beta_run, t_beta_card):
            self.assertEqual(saved[kept_t["task_id"]]["status"], "ACTIVE")

    def test_read_and_send_on_vanished_lease_reconcile_to_released_with_attach_hint(self):
        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        t_read = json.loads(self._run_gtask("new", "Read missing", "--json").stdout)
        t_send = json.loads(self._run_gtask("new", "Send missing", "--json").stdout)
        del self.servers["main"].leases[t_read["lease_id"]]
        del self.servers["main"].leases[t_send["lease_id"]]

        p_read = self._run_gtask("read", t_read["task_id"], "--json")
        self.assertEqual(p_read.returncode, 0)
        r_read = json.loads(p_read.stdout)
        self.assertTrue(r_read["ok"])
        self.assertEqual(r_read["status"], "RELEASED")
        self.assertTrue(r_read["lease_released"])

        p_send = self._run_gtask('send', t_send['task_id'], 'Follow up', '--json')
        self.assertNotEqual(p_send.returncode, 0)
        e_send = json.loads(p_send.stdout)
        self.assertEqual(e_send['error']['code'], 'ERR_LEASE_NOT_FOUND')
        self.assertIn(f"gtask attach {t_send['chat_url']}", e_send['error']['message'])

        saved = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))["tasks"]
        for t in (t_read, t_send):
            self.assertEqual(saved[t["task_id"]]["status"], "RELEASED")
            self.assertEqual(saved[t["task_id"]]["chat_url"], t["chat_url"])

    def test_new_and_send_file_upload_staging_0600_rpc_and_cleanup(self):
        import stat

        ctx = self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        src_dir = self.root / "src_files"
        src_dir.mkdir(parents=True, exist_ok=True)
        sub_dir = src_dir / "nested"
        sub_dir.mkdir(parents=True, exist_ok=True)
        secret_a = b"TOP_SECRET_FILE_CONTENT_ALPHA\n"
        secret_b = b"TOP_SECRET_FILE_CONTENT_BETA\n"
        file_a = src_dir / "spec.txt"
        file_b = sub_dir / "spec.txt"
        file_a.write_bytes(secret_a)
        file_b.write_bytes(secret_b)

        observed = []

        def _inspect_inflight(path, body):
            if path not in ("/v1/leases",) and not path.endswith("/send"):
                return
            files = body.get("files") or []
            snap = []
            for cpath in files:
                self.assertTrue(cpath.startswith("/data/state/uploads/"), f"Unexpected container path: {cpath}")
                rel = cpath[len("/data/state/"):]
                host_file = ctx.state_dir / rel
                self.assertTrue(host_file.is_file(), f"Staged file missing during RPC: {host_file}")
                mode = stat.S_IMODE(host_file.stat().st_mode)
                snap.append((cpath, mode, host_file.read_bytes(), host_file.parent))
            observed.append((path, list(files), snap))

        self.servers["main"].on_post = _inspect_inflight

        p_new = self._run_gtask("new", "--file", str(file_a), "--file", str(file_b), "Analyze both", "--json")
        self.assertEqual(p_new.returncode, 0, msg=f"stderr={p_new.stderr} stdout={p_new.stdout}")
        created = json.loads(p_new.stdout)
        self.assertEqual(len(observed), 1)
        _path1, cfiles1, snap1 = observed[0]
        self.assertEqual(len(cfiles1), 2)
        self.assertEqual(snap1[0][1], 0o600)
        self.assertEqual(snap1[1][1], 0o600)
        self.assertEqual(snap1[0][2], secret_a)
        self.assertEqual(snap1[1][2], secret_b)
        self.assertFalse(snap1[0][3].exists(), "Staging directory must be cleaned up immediately after gtask new")

        # File contents must never appear in CLI output or tasks.json
        self.assertNotIn("TOP_SECRET_FILE_CONTENT", p_new.stdout)
        tasks_txt = (self.root / "tasks.json").read_text(encoding="utf-8")
        self.assertNotIn("TOP_SECRET_FILE_CONTENT", tasks_txt)

        # gtask send with --file
        p_send = self._run_gtask("send", created["task_id"], "-f", str(file_a), "Follow up", "--json")
        self.assertEqual(p_send.returncode, 0, msg=f"stderr={p_send.stderr} stdout={p_send.stdout}")
        self.assertEqual(len(observed), 2)
        _path2, cfiles2, snap2 = observed[1]
        self.assertEqual(len(cfiles2), 1)
        self.assertEqual(snap2[0][1], 0o600)
        self.assertEqual(snap2[0][2], secret_a)
        self.assertFalse(snap2[0][3].exists(), "Staging directory must be cleaned up immediately after gtask send")

        # Cleanup still happens even when RPC fails
        self.servers["main"].send_error = (502, "ERR_FILE_UPLOAD_TIMEOUT", "upload timeout")
        p_fail = self._run_gtask("send", created["task_id"], "--file", str(file_a), "Retry fail", "--json")
        self.assertNotEqual(p_fail.returncode, 0)
        self.assertEqual(len(observed), 3)
        self.assertFalse(observed[2][2][0][3].exists(), "Staging directory must be cleaned up even on RPC error")

        # Missing file or directory rejected with exit code 2 without staging
        p_missing = self._run_gtask("new", "--file", str(src_dir / "nope.txt"), "Missing", "--json")
        self.assertEqual(p_missing.returncode, 2)
        self.assertEqual(json.loads(p_missing.stdout)["error"]["code"], "ERR_FILE_NOT_FOUND")

        p_dir = self._run_gtask("new", "--file", str(src_dir), "Dir", "--json")
        self.assertEqual(p_dir.returncode, 2)
        self.assertEqual(json.loads(p_dir.stdout)["error"]["code"], "ERR_INVALID_FILE")

    def test_requested_title_and_role_immutable_and_reuse_prefers_requested_title(self):
        from task.service import cmd_new, cmd_read
        from task.store import TaskStore

        self._add_sandbox("main", status={"running": True, "auth_state": "OK", "active_leases": 0})
        store = TaskStore(root=self.root)
        first = cmd_new(
            store,
            {"account": "main", "model": "neon", "title": "Daily Audit", "role": "observer", "prompt": "Start"},
        )
        tid = first["task_id"]
        saved = store.get_task(tid)
        self.assertEqual(saved["requested_title"], "Daily Audit")
        self.assertEqual(saved["role"], "observer")

        # Simulate Gemini Web tab-title sync overwriting the live lease title
        self.servers["main"].leases[first["lease_id"]]["title"] = "Auto Renamed Chat - Google Gemini"
        cmd_read(store, tid, full=False)
        after_read = store.get_task(tid)
        self.assertEqual(after_read["title"], "Auto Renamed Chat - Google Gemini")
        self.assertEqual(after_read["requested_title"], "Daily Audit")
        self.assertEqual(after_read["role"], "observer")

        # Create a newer legacy record (no requested_title) whose live title also matches "Daily Audit"
        legacy = store.create_task({
            "account": "main",
            "lease_id": first["lease_id"],
            "chat_url": first["chat_url"],
            "title": "Daily Audit - Google Gemini",
            "model": "neon",
            "status": "ACTIVE",
            "steer_count": 0,
            "max_steers": 5,
            "idle_timeout_sec": 7200,
        })
        reused = cmd_new(
            store,
            {"account": "main", "model": "neon", "reuse": True, "title": "Daily Audit", "prompt": "Continue"},
        )
        self.assertTrue(reused.get("reused"))
        self.assertEqual(reused["task_id"], tid, "requested_title match must win over legacy title fallback")
        self.assertNotEqual(reused["task_id"], legacy["task_id"])

        # Legacy fallback still works when no requested_title matches
        legacy_only = store.create_task({
            "account": "main",
            "lease_id": first["lease_id"],
            "chat_url": first["chat_url"],
            "title": "Legacy Only - Google Gemini",
            "model": "neon",
            "status": "ACTIVE",
            "steer_count": 0,
            "max_steers": 5,
            "idle_timeout_sec": 7200,
        })
        reused_legacy = cmd_new(
            store,
            {"account": "main", "model": "neon", "reuse": True, "title": "Legacy Only", "prompt": "Ping"},
        )
        self.assertTrue(reused_legacy.get("reused"))
        self.assertEqual(reused_legacy["task_id"], legacy_only["task_id"])


class GautoRestartGuardTests(unittest.TestCase):
    def _load_gauto(self):
        import importlib.machinery
        import importlib.util
        gauto_path = pathlib.Path(__file__).resolve().parent.parent / "gauto"
        loader = importlib.machinery.SourceFileLoader("gauto_cli_mod", str(gauto_path))
        spec = importlib.util.spec_from_loader("gauto_cli_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_restart_refuses_when_active_leases_exist_unless_forced(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        gauto = self._load_gauto()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_dir = root / "accounts" / "pro" / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (root / "accounts" / "pro" / "account.json").write_text(json.dumps({"name": "pro", "vnc_port": 6081}), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({"default_account": "pro", "accounts": {"pro": {"vnc_port": 6081}}}), encoding="utf-8")
            status_path = state_dir / "status.json"
            status_path.write_text(json.dumps({"running": True, "active_leases": 2}), encoding="utf-8")

            restarted = []

            def _fake_run_cmd(cmd, **kwargs):
                restarted.append(cmd)
                return None

            with mock.patch.dict(os.environ, {"GAUTO_ROOT": str(root)}), \
                 mock.patch.object(gauto.gauto_ops, "container_info", return_value={"status": "running"}), \
                 mock.patch.object(gauto, "run_cmd", side_effect=_fake_run_cmd):
                parser = gauto.build_parser()
                args = parser.parse_args(["restart", "-a", "pro"])
                err_buf = io.StringIO()
                with redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
                    gauto.cmd_restart(args)
                self.assertEqual(cm.exception.code, 1)
                self.assertIn("gauto reload", err_buf.getvalue())
                self.assertIn("--force", err_buf.getvalue())
                self.assertEqual(restarted, [])

                # --force overrides guard
                args_force = parser.parse_args(["restart", "-a", "pro", "--force"])
                with redirect_stdout(io.StringIO()):
                    gauto.cmd_restart(args_force)
                self.assertEqual(len(restarted), 1)
                self.assertEqual(restarted[0][:2], ["docker", "restart"])

                # 0 active leases allowed without --force
                restarted.clear()
                status_path.write_text(json.dumps({"running": True, "active_leases": 0}), encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    gauto.cmd_restart(args)
                self.assertEqual(len(restarted), 1)


class VNextMissionAndExportTest(unittest.TestCase):
    def test_mission_ls_done_add_and_anti_goodhart(self):
        from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, cmd_mission
        from task.store import TaskError, TaskStore, write_json_atomic

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = TaskStore(root=root)
            mpath = root / DEFAULT_MISSIONS_FILE
            write_json_atomic(
                mpath,
                {
                    "config": {"enabled": False, "target_concurrency": 3},
                    "missions": [
                        {"id": "U-01", "priority": 10, "status": "PENDING", "repo": "~/repo-a", "model": "helium", "title": "User 1"},
                        {"id": "U-02", "priority": 12, "status": "PENDING", "repo": "~/repo-b", "model": "helium", "title": "User 2"},
                        {"id": "U-03", "priority": 14, "status": "PENDING", "repo": "~/repo-c", "model": "helium", "title": "User 3"},
                        {"id": "U-04", "priority": 16, "status": "PENDING", "repo": "~/repo-d", "model": "helium", "title": "User 4"},
                    ],
                },
            )
            ls_res = cmd_mission(store, action="ls")
            self.assertTrue(ls_res["ok"])
            self.assertEqual(len(ls_res["missions"]), 4)
            self.assertEqual(ls_res["done_ids_count"], 0)

            # Non-P0 META with P < 20 rejected
            with self.assertRaises(TaskError) as cm_prio:
                cmd_mission(store, action="add", opts={"id": "META-99", "priority": 10, "title": "Bad prio"})
            self.assertEqual(cm_prio.exception.code, "ERR_ANTI_GOODHART_PRIORITY")

            # Mark U-01 done -> archives to missions_archive.jsonl, leaves 3 non-DONE
            done_res = cmd_mission(store, action="done", opts={"id": "U-01", "notes": "verified ok", "verified": True})
            self.assertTrue(done_res["ok"])
            self.assertEqual(done_res["archived_count"], 1)
            self.assertEqual(done_res["done_ids_count"], 1)
            self.assertTrue((root / DEFAULT_MISSIONS_ARCHIVE_FILE).is_file())

            # Idempotent repeat on archived ID
            again = cmd_mission(store, action="done", opts={"id": "U-01", "notes": "repeat"})
            self.assertTrue(again.get("already_done"))

            # With 3 active non-infra missions, non-P0 META at P>=20 enqueues cleanly (no 20% cap)
            cap_free = cmd_mission(store, action="add", opts={"id": "META-99", "priority": 25, "title": "No cap"})
            self.assertTrue(cap_free["ok"])
            self.assertEqual(cap_free["id"], "META-99")

            # Empty queue (0 user missions) also allows non-P0 self-infra at P>=20
            empty_root = root / "empty_queue"
            empty_root.mkdir()
            empty_store = TaskStore(root=empty_root)
            solo_meta = cmd_mission(empty_store, action="add", opts={"id": "META-42", "priority": 20, "title": "Solo infra"})
            self.assertTrue(solo_meta["ok"])
            self.assertEqual(solo_meta["id"], "META-42")

            # P0 outage bypasses cap and floor
            p0_res = cmd_mission(store, action="add", opts={"id": "META-00", "priority": 5, "severity": "P0", "title": "Outage"})
            self.assertTrue(p0_res["ok"])
            self.assertEqual(p0_res["id"], "META-00")

            # ls --all includes archived U-01
            ls_all = cmd_mission(store, action="list", opts={"show_all": True})
            ids_all = {m["id"] for m in ls_all["missions"]}
            self.assertIn("U-01", ids_all)
            self.assertIn("META-00", ids_all)

    def test_nested_cmd_aliases(self):
        from task.cli_ux import NESTED_CMD_ALIASES, nested_action_hint

        self.assertIn(("gtask", "mission"), NESTED_CMD_ALIASES)
        self.assertIn("gtask mission done", nested_action_hint("gtask", "mission", "complete"))
        self.assertIn("gtask mission add", nested_action_hint("gtask", "mission", "create"))
        self.assertEqual(nested_action_hint("gtask", "mission", "nonexistent_xyz"), "")

    def test_gtask_export_resolves_chat_id_host_side(self):
        from unittest import mock
        from task.service import cmd_export
        from task.store import TaskStore

        captured = {}

        def _fake_run_export(_client, _hstore, opts):
            captured.update(opts)
            return {"ok": True, "exported": ["0123456789abcdef"], "skipped": [], "failed": [], "aborted_reason": None}

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "accounts" / "pro").mkdir(parents=True, exist_ok=True)
            (root / "accounts" / "pro" / "account.json").write_text(
                json.dumps({"name": "pro", "vnc_port": 6081}), encoding="utf-8"
            )
            (root / "config.json").write_text(
                json.dumps({"default_account": "pro", "accounts": {"pro": {"vnc_port": 6081}}}), encoding="utf-8"
            )
            store = TaskStore(root=root)
            rec = store.create_task({
                "account": "pro",
                "lease_id": "ls_001",
                "chat_url": "https://gemini.google.com/app/0123456789abcdef",
                "status": "ACTIVE",
            })
            with mock.patch("history.runner.run_export", side_effect=_fake_run_export):
                res = cmd_export(
                    store,
                    rec["task_id"],
                    opts={"include_thoughts": True, "force": True},
                    history_client_factory=lambda *a: object(),
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["task_id"], rec["task_id"])
            self.assertEqual(captured["ids"], "0123456789abcdef")
            self.assertTrue(captured["include_thoughts_md"])
            self.assertTrue(captured["force"])

    def test_gtask_entrypoint_size_and_capabilities_contract(self):
        import subprocess

        gtask_path = ROOT / "gtask"
        size_bytes = gtask_path.stat().st_size
        self.assertLessEqual(size_bytes, 20_000, f"gtask is {size_bytes} B (> 20000 B)")
        proc = subprocess.run(
            [sys.executable, str(gtask_path), "capabilities", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"])
        cmds = doc["commands"]
        expected_cmds = {
            "accounts", "new", "attach", "ls", "read", "send", "stop", "wait",
            "rm", "prune", "quota", "patrol", "mission", "epic", "repo", "watch",
            "export", "meta-audit", "dispatch", "board", "digest", "snapshot",
            "sync-skills", "capabilities",
        }
        self.assertTrue(expected_cmds.issubset(set(cmds.keys())))
        for name, spec in cmds.items():
            flag_names = {n for f in spec.get("flags") or [] for n in f.get("names") or []}
            subcmds = spec.get("subcommands") or {}
            if subcmds and not flag_names:
                for sub_name, sub_spec in subcmds.items():
                    sub_flags = {n for f in sub_spec.get("flags") or [] for n in f.get("names") or []}
                    self.assertIn("--json", sub_flags, f"{name} {sub_name} missing --json flag")
            else:
                self.assertIn("--json", flag_names, f"{name} missing --json flag")


if __name__ == "__main__":
    unittest.main()
