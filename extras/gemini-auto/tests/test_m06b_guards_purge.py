import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from account_ctx import add_account
from history.client import HistoryClient
from task.service import cmd_rm
from task.store import TaskStore


class _FakeLeaseClient:
    def __init__(self, sock_path):
        self.sock_path = sock_path
        self.released = []

    def release_lease(self, lease_id):
        self.released.append(lease_id)
        return 200, {"ok": True, "lease_id": lease_id}


class _FakeHistoryClient(HistoryClient):
    def __init__(self, sock_path, status_file, tasks_file):
        super().__init__(sock_path, status_file=status_file, tasks_file=tasks_file)
        self.export_calls = []
        self.delete_calls = []

    def export_chat(self, chat_id, timeout_ms=15000, scroll_timeout_ms=360000):
        self.export_calls.append(chat_id)
        return 200, {
            "ok": True,
            "chat": {
                "chat_id": chat_id,
                "url": f"https://gemini.google.com/app/{chat_id}",
                "title": f"Chat {chat_id}",
                "captured_at": "2026-12-26T08:00:00Z",
                "turns": [{"turn_index": 0, "role": "user", "markdown": "hi", "thoughts": "", "attachments": []}],
            },
        }

    def delete_chat(self, chat_id, allow_pinned=False):
        self.delete_calls.append((chat_id, allow_pinned))
        return 200, {"ok": True, "chat_id": chat_id, "deleted": True}


class M06bGuardsAndPurgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="m06b-test-"))
        self.ctx = add_account("pro", root=self.tmp)
        self.store = TaskStore(root=self.tmp)

    def _seed_task(self, tid, status, chat_id, role="", account="pro"):
        url = f"https://gemini.google.com/app/{chat_id}" if chat_id else "https://gemini.google.com/app"
        rec = {
            "task_id": tid,
            "account": account,
            "lease_id": f"ls_{tid}",
            "chat_url": url,
            "status": status,
        }
        if role:
            rec["role"] = role
        self.store.create_task(rec)

    def test_read_active_guards_protects_unloaded_tasks_and_control_plane(self):
        # status.json intentionally absent to simulate unloaded/missing tab state
        self._seed_task("t_act1", "ACTIVE", "chat_active01")
        self._seed_task("t_hlt1", "HALTED", "chat_halted01")
        self._seed_task("t_done", "TURN_COMPLETED", "chat_done0001")
        self._seed_task("t_cmd1", "ACTIVE", "chat_cmd00001", role="commander")
        self._seed_task("t_meta", "HALTED", "chat_meta0001", role="meta_audit")
        self._seed_task("t_obs1", "TURN_COMPLETED", "chat_obs00001", role="observer")
        self._seed_task("t_rel1", "RELEASED", "chat_rel00001")
        self._seed_task("t_oth1", "ACTIVE", "chat_other001", account="pro01")
        self._seed_task("t_bare", "ACTIVE", "")

        client = HistoryClient(self.ctx.sock_path, status_file=self.ctx.status_file)
        guards = client.read_active_guards()

        self.assertEqual(guards.get("chat_active01"), "active_task_active")
        self.assertEqual(guards.get("chat_halted01"), "active_task_halted")
        self.assertEqual(guards.get("chat_done0001"), "active_task_turn_completed")
        self.assertEqual(guards.get("chat_cmd00001"), "active_task_commander")
        self.assertEqual(guards.get("chat_meta0001"), "active_task_meta_audit")
        self.assertEqual(guards.get("chat_obs00001"), "active_task_observer")
        self.assertNotIn("chat_rel00001", guards)
        self.assertNotIn("chat_other001", guards)
        self.assertEqual(len(guards), 6)

    def test_open_tab_guard_takes_precedence_over_task_guard(self):
        self._seed_task("t_act1", "ACTIVE", "chat_shared01")
        self.ctx.status_file.write_text(
            json.dumps({"tabs": [{"role": "LEASED", "url": "https://gemini.google.com/app/chat_shared01"}]}),
            encoding="utf-8",
        )
        client = HistoryClient(self.ctx.sock_path, status_file=self.ctx.status_file)
        guards = client.read_active_guards()
        self.assertEqual(guards.get("chat_shared01"), "active_leased_tab")

    def test_cmd_rm_purge_history_dry_run_and_execute_with_trash_backup(self):
        self._seed_task("t_dry1", "ACTIVE", "chat_dry00001")
        fake_hist = []

        def _make_hist(sock, status_f, tasks_f):
            c = _FakeHistoryClient(sock, status_f, tasks_f)
            fake_hist.append(c)
            return c

        res_dry = cmd_rm(
            self.store,
            "t_dry1",
            client_factory=_FakeLeaseClient,
            purge_opts={"enabled": True, "execute": False, "history_client_factory": _make_hist},
        )
        self.assertEqual(res_dry["status"], "RELEASED")
        purge_dry = res_dry["history_purge"]
        self.assertEqual(purge_dry["mode"], "dry_run")
        self.assertEqual([p["chat_id"] for p in purge_dry["planned"]], ["chat_dry00001"])
        self.assertEqual(fake_hist[0].delete_calls, [])
        self.assertEqual(fake_hist[0].export_calls, [])

        # Execute mode must create ADR-004 trash backup before delete_chat
        self._seed_task("t_exe1", "ACTIVE", "chat_exe00001")
        res_exe = cmd_rm(
            self.store,
            "t_exe1",
            client_factory=_FakeLeaseClient,
            purge_opts={"enabled": True, "execute": True, "history_client_factory": _make_hist},
        )
        purge_exe = res_exe["history_purge"]
        self.assertEqual(purge_exe["mode"], "execute")
        self.assertEqual(purge_exe["deleted"], ["chat_exe00001"])
        self.assertEqual(fake_hist[1].export_calls, ["chat_exe00001"])
        self.assertEqual(fake_hist[1].delete_calls, [("chat_exe00001", False)])
        trash_files = list((self.ctx.history_dir / "trash_backup").rglob("chat_exe00001.json"))
        self.assertEqual(len(trash_files), 1)

    def test_cmd_rm_purge_blocked_by_sibling_unloaded_task_and_skips_bare_url(self):
        # Two tasks share chat_id; releasing one must still be blocked by the sibling HALTED task
        self._seed_task("t_s1", "ACTIVE", "chat_sib00001")
        self._seed_task("t_s2", "HALTED", "chat_sib00001")
        fake_hist = []

        def _make_hist(sock, status_f, tasks_f):
            c = _FakeHistoryClient(sock, status_f, tasks_f)
            fake_hist.append(c)
            return c

        res = cmd_rm(
            self.store,
            "t_s1",
            client_factory=_FakeLeaseClient,
            purge_opts={"enabled": True, "execute": True, "history_client_factory": _make_hist},
        )
        purge = res["history_purge"]
        self.assertEqual(purge["deleted"], [])
        self.assertEqual(purge["skipped_guard"], [{"chat_id": "chat_sib00001", "reason": "active_task_halted"}])
        self.assertEqual(fake_hist[0].delete_calls, [])

        # Bare /app URL skips purge cleanly without failing lease release
        self._seed_task("t_bare2", "ACTIVE", "")
        res_bare = cmd_rm(
            self.store,
            "t_bare2",
            client_factory=_FakeLeaseClient,
            purge_opts={"enabled": True, "execute": True, "history_client_factory": _make_hist},
        )
        self.assertEqual(res_bare["history_purge"]["mode"], "skipped")
        self.assertEqual(res_bare["history_purge"]["reason"], "no_chat_id")

    def test_gtask_cli_rm_execute_requires_purge_history(self):
        proc = subprocess.run(
            [sys.executable, str(REPO_DIR / "gtask"), "rm", "t_dummy", "--execute", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 2)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["error"]["code"], "ERR_INVALID_ARGS")


if __name__ == "__main__":
    unittest.main()
