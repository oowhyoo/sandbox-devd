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
                "difficulty": "standard",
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
                "difficulty": body.get("difficulty") or "standard",
                "status": "STARTING",
                "turn_seq": 1,
            }
            srv.leases[lid] = lease
            resp = {
                "ok": True,
                "lease_id": lid,
                "target_id": lease["target_id"],
                "chat_url": chat_url,
                "difficulty": lease["difficulty"],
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
        st, doc = client.create_lease("standard", "hello", title="T1", request_id="req-123")
        self.assertEqual(st, 201)
        self.assertTrue(doc["ok"])
        self.assertEqual(self.srv.requests[-1][2].get("request_id"), "req-123")

        # Idempotent retry returns the same lease
        st2, doc2 = client.create_lease("standard", "hello", title="T1", request_id="req-123")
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
        proc = self._run_gtask("new", "-d", "hard", "-t", "Research", "--max-steers", "7", "--idle", "90m", "Summarize X", "--json")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        self.assertRegex(res["task_id"], r"^t_[0-9a-f]{6}$")
        self.assertEqual(res["account"], "main")
        self.assertEqual(res["lease_id"], "ls_001")
        self.assertEqual(res["status"], "ACTIVE")
        self.assertEqual(res["difficulty"], "hard")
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
                    "difficulty": "standard",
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


if __name__ == "__main__":
    unittest.main()
