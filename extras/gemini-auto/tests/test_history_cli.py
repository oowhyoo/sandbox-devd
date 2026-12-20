import asyncio
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(REPO_DIR / "app"))
sys.path.insert(0, str(REPO_DIR / "tests"))

from bridge import BridgeConfig, ExtensionBridge
from history.store import HistoryStore
from test_bridge_rpc import FakeExtensionPeer


class FakeHistoryExtensionPeer(FakeExtensionPeer):
    def __init__(self, port: int):
        self.history_items = []
        self.history_chats = {}
        self.protected_ids = set()
        self.fail_export_ids = {}
        self.fail_delete_ids = {}
        self.list_error = None
        self.busy_error = False
        self.deleted_calls = []
        self.export_calls = []
        super().__init__(port)

    def _handle_rpc(self, msg: dict) -> None:
        rid, action, p = msg["id"], msg["action"], msg.get("payload") or {}
        if not str(action).startswith("history_"):
            return super()._handle_rpc(msg)
        if self.busy_error:
            self.send_json({"reply_to": rid, "ok": False, "http_status": 409, "error": {"code": "ERR_HISTORY_BUSY", "message": "busy"}})
            return
        handlers = {
            "history_list": self._handle_history_list,
            "history_export": self._handle_history_export,
            "history_delete": self._handle_history_delete,
        }
        handler = handlers.get(action)
        if handler:
            handler(rid, p)

    def _handle_history_list(self, rid: str, payload: dict) -> None:
        if self.list_error:
            st, code, m = self.list_error
            self.send_json({"reply_to": rid, "ok": False, "http_status": st, "error": {"code": code, "message": m}})
            return
        max_n = int(payload.get("max_items") or 0)
        items = self.history_items[:max_n] if max_n > 0 else list(self.history_items)
        self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "items": items, "complete": max_n == 0, "total": len(items)}})

    def _handle_history_export(self, rid: str, payload: dict) -> None:
        cid = str(payload.get("chat_id") or "")
        self.export_calls.append(cid)
        if cid in self.fail_export_ids:
            st, code, m = self.fail_export_ids[cid]
            self.send_json({"reply_to": rid, "ok": False, "http_status": st, "error": {"code": code, "message": m}})
            return
        chat = self.history_chats.get(cid)
        if not chat:
            self.send_json({"reply_to": rid, "ok": False, "http_status": 404, "error": {"code": "ERR_CHAT_NOT_FOUND", "message": cid}})
            return
        self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "chat": chat}})

    def _handle_history_delete(self, rid: str, payload: dict) -> None:
        cid = str(payload.get("chat_id") or "")
        self.deleted_calls.append(cid)
        if cid in self.protected_ids:
            self.send_json({"reply_to": rid, "ok": False, "http_status": 409, "error": {"code": "ERR_PROTECTED_CHAT", "message": f"protected: {cid}"}})
            return
        if cid in self.fail_delete_ids:
            st, code, m = self.fail_delete_ids[cid]
            self.send_json({"reply_to": rid, "ok": False, "http_status": st, "error": {"code": code, "message": m}})
            return
        self.send_json({"reply_to": rid, "ok": True, "http_status": 200, "data": {"ok": True, "chat_id": cid, "deleted": True}})


class HistoryCliContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ghistory-test-"))
        self.state_dir = self.tmp / "state"
        self.data_dir = self.tmp / "history"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.sock_path = self.state_dir / "supervisor.sock"
        self.status_path = self.state_dir / "status.json"
        self.cfg = BridgeConfig(state_dir=self.state_dir, ws_port=0, ws_wait_sec=2.0, ping_sec=0.4)
        self.bridge = ExtensionBridge(self.cfg)
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.holder = {}
        self.thread = threading.Thread(target=self._run_bridge, daemon=True)
        self.thread.start()
        self.assertTrue(self.ready.wait(timeout=5.0))
        self.peer = FakeHistoryExtensionPeer(self.bridge.ws_port_bound)
        self.peer.send_json({"type": "STATUS_PUSH", "summary": {"auth_state": "OK", "captcha_halt": False, "tabs": []}})
        deadline = time.time() + 3.0
        while not self.bridge.ws_ready.is_set() and time.time() < deadline:
            time.sleep(0.05)

    def _run_bridge(self):
        asyncio.set_event_loop(self.loop)
        self.holder["task"] = self.loop.create_task(self.bridge.serve())

        async def wait_up():
            while not self.cfg.sock_path.exists():
                await asyncio.sleep(0.02)
            self.ready.set()

        self.loop.create_task(wait_up())
        try:
            self.loop.run_until_complete(self.holder["task"])
        except asyncio.CancelledError:
            pass
        finally:
            self.loop.close()

    def tearDown(self):
        try:
            self.peer.close()
        except Exception:
            pass
        if "task" in self.holder:
            self.loop.call_soon_threadsafe(self.holder["task"].cancel)
        self.thread.join(timeout=3.0)

    def _run_cli(self, *args, sock=None) -> tuple:
        cmd = [
            sys.executable, str(REPO_DIR / "ghistory"),
            "--data-dir", str(self.data_dir),
            "--sock", str(sock if sock is not None else self.sock_path),
            "--status-file", str(self.status_path),
            *args,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        doc = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
        return proc.returncode, doc, proc.stdout, proc.stderr

    def test_list_pagination_empty_and_lock_contention(self):
        self.peer.history_items = [
            {"chat_id": f"chat_{i:04d}", "url": f"https://gemini.google.com/app/chat_{i:04d}", "title": f"Topic {i}", "pinned": i == 0, "sidebar_index": i}
            for i in range(25)
        ]
        rc, doc, _, _ = self._run_cli("list", "--delay-range", "0,0", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(doc["total"], 25)
        self.assertTrue(doc["items"][0]["pinned"])

        store = HistoryStore(self.data_dir)
        idx = store.load_index()
        self.assertEqual(len(idx["records"]), 25)

        # Lock contention test
        with store.lock():
            rc_lock, doc_lock, _, _ = self._run_cli("list", "--delay-range", "0,0", "--json")
            self.assertNotEqual(rc_lock, 0)
            self.assertEqual(doc_lock["error"]["code"], "ERR_HISTORY_LOCKED")

        # Extension 409 busy test
        self.peer.busy_error = True
        rc_busy, doc_busy, _, _ = self._run_cli("list", "--delay-range", "0,0", "--json")
        self.assertNotEqual(rc_busy, 0)
        self.assertEqual(doc_busy["error"]["code"], "ERR_HISTORY_BUSY")
        self.peer.busy_error = False

        # Empty sidebar test
        self.peer.history_items = []
        rc_empty, doc_empty, _, _ = self._run_cli("list", "--delay-range", "0,0", "--json")
        self.assertEqual(rc_empty, 0)
        self.assertEqual(doc_empty["items"], [])

    def test_incremental_export_dual_format_and_circuit_breaker(self):
        for cid in ("chat_aaa1", "chat_bbb2", "chat_ccc3", "chat_ddd4", "chat_eee5"):
            self.peer.history_items.append({"chat_id": cid, "url": f"https://gemini.google.com/app/{cid}", "title": f"Title {cid}", "pinned": False, "sidebar_index": 0})
        self.peer.history_chats["chat_aaa1"] = {
            "chat_id": "chat_aaa1", "url": "https://gemini.google.com/app/chat_aaa1", "title": "Code Sample",
            "captured_at": "2026-12-14T20:00:00Z",
            "turns": [
                {"turn_index": 0, "role": "user", "markdown": "Show Python", "thoughts": "", "attachments": [{"kind": "file", "label": "spec.txt", "url": "https://example.test/spec.txt"}]},
                {"turn_index": 1, "role": "model", "markdown": "```python\nprint(1)\n```", "thoughts": "Consider simplicity.", "attachments": []},
            ],
        }
        rc, _, _, _ = self._run_cli("list", "--delay-range", "0,0", "--json")
        self.assertEqual(rc, 0)

        rc1, doc1, _, _ = self._run_cli("export", "--ids", "chat_aaa1", "--include-thoughts-md", "--delay-range", "0,0", "--json")
        self.assertEqual(rc1, 0)
        self.assertEqual(doc1["exported"], ["chat_aaa1"])
        md_txt = (self.data_dir / "chats" / "chat_aaa1.md").read_text(encoding="utf-8")
        self.assertIn("```python\nprint(1)\n```", md_txt)
        self.assertIn("<summary>Thinking</summary>", md_txt)
        self.assertIn("spec.txt", md_txt)

        # Incremental skip
        self.peer.export_calls.clear()
        rc2, doc2, _, _ = self._run_cli("export", "--ids", "chat_aaa1", "--delay-range", "0,0", "--json")
        self.assertEqual(rc2, 0)
        self.assertEqual(doc2["skipped"], ["chat_aaa1"])
        self.assertEqual(self.peer.export_calls, [])

        # Force re-export
        rc3, doc3, _, _ = self._run_cli("export", "--ids", "chat_aaa1", "--force", "--delay-range", "0,0", "--json")
        self.assertEqual(rc3, 0)
        self.assertEqual(doc3["exported"], ["chat_aaa1"])
        self.assertEqual(self.peer.export_calls, ["chat_aaa1"])

        # --chat-id and --chat aliases resolve identically to --ids
        self.peer.export_calls.clear()
        rc_alias1, doc_alias1, _, _ = self._run_cli("export", "--chat-id", "chat_aaa1", "--force", "--delay-range", "0,0", "--json")
        self.assertEqual(rc_alias1, 0)
        self.assertEqual(doc_alias1["exported"], ["chat_aaa1"])
        rc_alias2, doc_alias2, _, _ = self._run_cli("export", "--chat", "chat_aaa1", "--force", "--delay-range", "0,0", "--json")
        self.assertEqual(rc_alias2, 0)
        self.assertEqual(doc_alias2["exported"], ["chat_aaa1"])
        self.assertEqual(self.peer.export_calls, ["chat_aaa1", "chat_aaa1"])

        # 3 consecutive failures circuit breaker
        self.peer.fail_export_ids["chat_bbb2"] = (502, "ERR_UPSTREAM", "boom1")
        self.peer.fail_export_ids["chat_ccc3"] = (502, "ERR_UPSTREAM", "boom2")
        self.peer.fail_export_ids["chat_ddd4"] = (502, "ERR_UPSTREAM", "boom3")
        rc4, doc4, _, _ = self._run_cli("export", "--ids", "chat_bbb2,chat_ccc3,chat_ddd4,chat_eee5", "--delay-range", "0,0", "--json")
        self.assertNotEqual(rc4, 0)
        self.assertEqual(doc4["aborted_reason"], "ERR_CONSECUTIVE_FAILURES")
        self.assertEqual(doc4["remaining_ids"], ["chat_eee5"])

    def test_offline_plan_and_guarded_delete(self):
        store = HistoryStore(self.data_dir)
        store.merge_listed_items([
            {"chat_id": "chat_keep_pin", "url": "https://gemini.google.com/app/chat_keep_pin", "title": "Old temp pinned", "pinned": True, "sidebar_index": 0},
            {"chat_id": "chat_active_1", "url": "https://gemini.google.com/app/chat_active_1", "title": "Old temp active", "pinned": False, "sidebar_index": 1},
            {"chat_id": "chat_del_ok1", "url": "https://gemini.google.com/app/chat_del_ok1", "title": "Old temp disposable", "pinned": False, "sidebar_index": 2},
            {"chat_id": "chat_bak_fail", "url": "https://gemini.google.com/app/chat_bak_fail", "title": "Old temp unexported", "pinned": False, "sidebar_index": 3},
        ])
        store.save_exported_chat({
            "chat_id": "chat_del_ok1", "url": "https://gemini.google.com/app/chat_del_ok1",
            "title": "Old temp disposable", "captured_at": "2026-12-14T20:00:00Z",
            "turns": [{"turn_index": 0, "role": "user", "markdown": "hello needle", "thoughts": "", "attachments": []}],
        })

        # Offline plan works with nonexistent socket
        plan_path = self.tmp / "plan.json"
        rc_p, plan_doc, _, _ = self._run_cli(
            "plan", "--title-re", "Old temp", "--out", str(plan_path), "--json",
            sock=self.tmp / "does-not-exist.sock",
        )
        self.assertEqual(rc_p, 0)
        ids = [t["chat_id"] for t in plan_doc["targets"]]
        self.assertNotIn("chat_keep_pin", ids)
        self.assertEqual(ids, ["chat_active_1", "chat_del_ok1", "chat_bak_fail"])

        # Invalid regex rejected
        rc_bad, bad_doc, _, _ = self._run_cli("plan", "--title-re", "[unclosed", "--json", sock=self.tmp / "none.sock")
        self.assertNotEqual(rc_bad, 0)
        self.assertEqual(bad_doc["error"]["code"], "ERR_INVALID_INPUT")

        # Write status.json marking chat_active_1 as open PASSIVE tab
        self.status_path.write_text(json.dumps({
            "tabs": [{"url": "https://gemini.google.com/app/chat_active_1", "role": "PASSIVE"}]
        }), encoding="utf-8")

        # Dry-run sends zero delete RPCs
        rc_dry, dry_doc, _, _ = self._run_cli("delete", "--plan", str(plan_path), "--json")
        self.assertEqual(rc_dry, 0)
        self.assertEqual(dry_doc["mode"], "dry_run")
        self.assertEqual(self.peer.deleted_calls, [])
        self.assertEqual([x["chat_id"] for x in dry_doc["skipped_guard"]], ["chat_active_1"])

        # Execute: chat_active_1 skipped by host guard, chat_del_ok1 backed up & deleted, chat_bak_fail fails export backup & NEVER deleted
        self.peer.fail_export_ids["chat_bak_fail"] = (502, "ERR_EXPORT_BOOM", "cannot fetch")
        rc_exec, exec_doc, _, _ = self._run_cli("delete", "--plan", str(plan_path), "--execute", "--delay-range", "0,0", "--json")
        self.assertEqual(rc_exec, 0)
        self.assertEqual(exec_doc["deleted"], ["chat_del_ok1"])
        self.assertEqual(self.peer.deleted_calls, ["chat_del_ok1"])
        self.assertEqual([x["chat_id"] for x in exec_doc["skipped_backup_failed"]], ["chat_bak_fail"])
        backups = list((self.data_dir / "trash_backup").glob("*/chat_del_ok1.md"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((self.data_dir / "delete-report.json").is_file())
        self.assertEqual(store.load_index()["records"]["chat_del_ok1"]["status"], "deleted")




class HistoryAccountResolutionTests(unittest.TestCase):
    def setUp(self):
        import os
        self._os = os
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ghistory-acct-"))
        self.root = self.tmp / "gauto_root"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_raw(self, *args, env_extra=None):
        env = dict(self._os.environ)
        env.pop("GAUTO_ACCOUNT", None)
        env["GAUTO_ROOT"] = str(self.root)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, str(REPO_DIR / "ghistory"), *args],
            capture_output=True, text=True, timeout=20, env=env,
        )
        doc = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
        return proc.returncode, doc, proc.stdout, proc.stderr

    def _seed_index(self, history_dir: pathlib.Path, chat_id: str):
        store = HistoryStore(history_dir)
        store.merge_listed_items([
            {"chat_id": chat_id, "url": f"https://gemini.google.com/app/{chat_id}", "title": chat_id, "pinned": False, "sidebar_index": 0}
        ])

    def test_account_resolution_precedence_and_sock_target(self):
        import account_ctx
        alpha = account_ctx.add_account("alpha", root=self.root)
        beta = account_ctx.add_account("beta", root=self.root)
        self._seed_index(alpha.history_dir, "chat_alpha")
        self._seed_index(beta.history_dir, "chat_beta")

        # default_account -> alpha
        rc, doc, _, _ = self._run_raw("plan", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual([t["chat_id"] for t in doc["targets"]], ["chat_alpha"])

        # GAUTO_ACCOUNT=beta -> beta
        rc, doc, _, _ = self._run_raw("plan", "--json", env_extra={"GAUTO_ACCOUNT": "beta"})
        self.assertEqual(rc, 0)
        self.assertEqual([t["chat_id"] for t in doc["targets"]], ["chat_beta"])

        # -a alpha overrides GAUTO_ACCOUNT=beta
        rc, doc, _, _ = self._run_raw("-a", "alpha", "plan", "--json", env_extra={"GAUTO_ACCOUNT": "beta"})
        self.assertEqual(rc, 0)
        self.assertEqual([t["chat_id"] for t in doc["targets"]], ["chat_alpha"])

        # sock defaults to <account>/state/supervisor.sock
        rc_b, doc_b, _, _ = self._run_raw("list", "--json", env_extra={"GAUTO_ACCOUNT": "beta"})
        self.assertNotEqual(rc_b, 0)
        self.assertIn(str(beta.sock_path), doc_b["error"]["message"])

        # explicit --sock overrides AccountContext sock path
        custom_sock = self.tmp / "custom.sock"
        rc_o, doc_o, _, _ = self._run_raw("-a", "beta", "--sock", str(custom_sock), "list", "--json")
        self.assertNotEqual(rc_o, 0)
        self.assertIn(str(custom_sock), doc_o["error"]["message"])
        self.assertNotIn(str(beta.sock_path), doc_o["error"]["message"])

    def test_no_account_returns_err_no_account_and_overrides_bypass(self):
        rc_p, doc_p, _, _ = self._run_raw("plan", "--json")
        self.assertEqual(rc_p, 2)
        self.assertEqual(doc_p["error"]["code"], "ERR_NO_ACCOUNT")

        rc_l, doc_l, _, _ = self._run_raw("list", "--json")
        self.assertEqual(rc_l, 2)
        self.assertEqual(doc_l["error"]["code"], "ERR_NO_ACCOUNT")

        # Explicit --data-dir and --sock work with zero registered accounts
        custom_data = self.tmp / "custom_hist"
        custom_sock = self.tmp / "custom.sock"
        rc_ok, doc_ok, _, _ = self._run_raw(
            "--data-dir", str(custom_data), "--sock", str(custom_sock), "plan", "--json",
        )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(doc_ok["targets"], [])


if __name__ == "__main__":
    unittest.main()
