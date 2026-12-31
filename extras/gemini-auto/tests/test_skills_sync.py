import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from task.skills_sync import (
    DEFAULT_SYNC_MODEL,
    _reconcile_pending_sync_tasks,
    auto_sync_idle_sandboxes,
    build_sync_prompt,
    cmd_sync_skills,
    format_skills_sync_text,
    pack_skills_bundle,
)
from task.store import TaskError, TaskStore


def _write_skill(base: pathlib.Path, name: str, files: dict) -> None:
    sdir = base / name
    sdir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fpath = sdir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")


class TestSkillsSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.store = TaskStore(root=self.root)
        self.mirror = self.root / "skills-mirror"
        _write_skill(
            self.mirror,
            "devctl",
            {
                "SKILL.md": "---\nname: devctl\n---\n# devctl\n",
                "templates/AGENTS.md.tmpl": "# template\n",
                "facets/linux.md": "# linux\n",
            },
        )
        _write_skill(
            self.mirror,
            "gtask",
            {
                "SKILL.md": "---\nname: gtask\n---\n# gtask\n",
                "references/control-plane.md": "# cp\n",
            },
        )
        self.fake_accounts = [
            {"name": "main", "running": False, "auth_state": "UNKNOWN", "free_slots": 0},
            {"name": "pro", "running": True, "auth_state": "OK", "free_slots": 5},
            {"name": "pro01", "running": True, "auth_state": "OK", "free_slots": 4},
            {"name": "ultra", "running": True, "auth_state": "OK", "free_slots": 5},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_pack_sanitizes_tmpl_and_writes_manifest(self):
        res = pack_skills_bundle(self.mirror)
        self.assertTrue(res["ok"])
        self.assertEqual(res["skill_count"], 2)
        self.assertEqual(res["file_count"], 5)
        self.assertEqual(
            res["sanitized_files"],
            [{"from": "devctl/templates/AGENTS.md.tmpl", "to": "devctl/templates/AGENTS.md"}],
        )
        # Source file on disk remains untouched
        self.assertTrue((self.mirror / "devctl/templates/AGENTS.md.tmpl").is_file())
        # Tarball contains sanitized path, not .tmpl
        with tarfile.open(res["bundle_path"], "r:gz") as tar:
            names = sorted(tar.getnames())
        self.assertIn("devctl/templates/AGENTS.md", names)
        self.assertNotIn("devctl/templates/AGENTS.md.tmpl", names)
        self.assertIn("gtask/references/control-plane.md", names)
        manifest = json.loads((self.mirror / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["count"], 2)
        self.assertIn("sha256", manifest["skills"]["gtask"]["SKILL.md"])

    def test_pack_sync_local_and_subset_filter(self):
        repo = self.root / "fake-repo"
        _write_skill(repo, "skill", {"SKILL.md": "# devctl-git\n", "templates/AGENTS.md.tmpl": "# git-tmpl\n"})
        _write_skill(repo / "extras/gemini-auto", "skill", {"SKILL.md": "# gswarm-git\n"})
        _write_skill(
            repo / "extras/gemini-auto/skill",
            "gtask",
            {"SKILL.md": "# gtask-git\n", "references/topology.md": "# topo\n"},
        )
        res = pack_skills_bundle(self.mirror, {"sync_local": True, "repo_root": str(repo), "skills": "devctl,gswarm"})
        self.assertEqual(res["synced_local"], ["devctl", "gswarm", "gtask"])
        self.assertEqual(res["skills"], ["devctl", "gswarm"])
        with tarfile.open(res["bundle_path"], "r:gz") as tar:
            names = sorted(tar.getnames())
        self.assertEqual(names, ["devctl/SKILL.md", "devctl/templates/AGENTS.md", "gswarm/SKILL.md"])

    def test_pack_missing_skill_raises(self):
        with self.assertRaises(TaskError) as ctx:
            pack_skills_bundle(self.mirror, {"skills": "devctl,nonexistent"})
        self.assertEqual(ctx.exception.code, "ERR_SKILL_NOT_FOUND")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_status_reports_manifest_and_online_accounts(self):
        with mock.patch("task.skills_sync.list_account_snapshots", return_value=self.fake_accounts):
            before = cmd_sync_skills(self.store, {"action": "status"})
            self.assertFalse(before["manifest_synced"])
            self.assertEqual(before["online_accounts"], ["pro", "pro01", "ultra"])
            cmd_sync_skills(self.store, {"action": "pack"})
            after = cmd_sync_skills(self.store, {"action": "status"})
            self.assertTrue(after["manifest_synced"])
            self.assertIn("online targets: pro, pro01, ultra", format_skills_sync_text(after))

    def test_push_dry_run_all_online_with_exclude(self):
        with mock.patch("task.skills_sync.list_account_snapshots", return_value=self.fake_accounts):
            res = cmd_sync_skills(
                self.store,
                {"action": "push", "all_online": True, "exclude": "pro01", "dry_run": True},
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["model"], DEFAULT_SYNC_MODEL)
        self.assertEqual(res["targets"], ["pro", "ultra"])
        self.assertIn("system:skill-creator", res["prompt"])
        self.assertIn("system:skill-updater", res["prompt"])
        self.assertIn("skill_dir=", res["prompt"])

    def test_push_rejects_offline_explicit_target(self):
        with mock.patch("task.skills_sync.list_account_snapshots", return_value=self.fake_accounts):
            with self.assertRaises(TaskError) as ctx:
                cmd_sync_skills(self.store, {"action": "push", "to": "main"})
        self.assertEqual(ctx.exception.code, "ERR_SANDBOX_OFFLINE")

    def test_push_sync_waits_reads_and_releases_completed_only(self):
        spawned_calls = []

        def _fake_new(store, opts, client_factory=None):
            spawned_calls.append(opts)
            idx = len(spawned_calls)
            return {
                "ok": True,
                "task_id": f"t_00000{idx}",
                "account": opts["account"],
                "chat_url": f"https://gemini.google.com/app/chat{idx}",
            }

        def _fake_read(store, tid, full=False, client_factory=None):
            if tid == "t_000001":
                return {"task_id": tid, "lease_status": "TURN_COMPLETED", "chat_url": "https://gemini.google.com/app/chat1", "latest_response": "all synced"}
            return {"task_id": tid, "lease_status": "HALTED", "chat_url": "https://gemini.google.com/app/chat2", "latest_response": "blocked"}

        rm_calls = []
        with (
            mock.patch("task.skills_sync.list_account_snapshots", return_value=self.fake_accounts),
            mock.patch("task.skills_sync.cmd_new", side_effect=_fake_new),
            mock.patch("task.skills_sync.cmd_wait", return_value={"ok": False, "outcome": "PARTIAL"}),
            mock.patch("task.skills_sync.cmd_read", side_effect=_fake_read),
            mock.patch("task.skills_sync.cmd_rm", side_effect=lambda s, tid, **kw: rm_calls.append(tid)),
        ):
            res = cmd_sync_skills(self.store, {"action": "push", "to": "pro,ultra"})

        self.assertFalse(res["ok"])
        self.assertEqual(len(spawned_calls), 2)
        self.assertEqual(spawned_calls[0]["model"], "helium")
        self.assertFalse(spawned_calls[0]["fallback"])
        # Completed lease released, HALTED lease kept for noVNC inspection
        self.assertEqual(rm_calls, ["t_000001"])
        self.assertTrue(res["results"][0]["released"])
        self.assertFalse(res["results"][1]["released"])

    def test_push_async_returns_immediately(self):
        with (
            mock.patch("task.skills_sync.list_account_snapshots", return_value=self.fake_accounts),
            mock.patch(
                "task.skills_sync.cmd_new",
                return_value={"ok": True, "task_id": "t_abcdef", "account": "ultra", "chat_url": "https://gemini.google.com/app/x"},
            ),
        ):
            res = cmd_sync_skills(self.store, {"action": "push", "to": "ultra", "async_mode": True})
        self.assertTrue(res["ok"])
        self.assertTrue(res["async"])
        self.assertEqual(res["tasks"][0]["task_id"], "t_abcdef")
        self.assertIn("spawned 1 sync task(s)", format_skills_sync_text(res))

    def test_build_sync_prompt_no_update_mode(self):
        prompt = build_sync_prompt(["devctl"], "bundle.tar.gz", update_existing=False)
        self.assertIn("leave it untouched", prompt)

    def test_cli_roundtrip_and_capabilities(self):
        env = dict(os.environ, GEMINI_AUTO_ROOT=str(self.root))
        proc = subprocess.run(
            [sys.executable, str(ROOT / "gtask"), "sync-skills", "pack", "--mirror-dir", str(self.mirror), "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["skill_count"], 2)

        caps = subprocess.run(
            [sys.executable, str(ROOT / "gtask"), "capabilities", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(caps.returncode, 0, caps.stderr)
        caps_doc = json.loads(caps.stdout)
        self.assertIn("sync-skills", caps_doc.get("commands") or {})

    def test_reconcile_pending_sync_reclaimed_turn_completed_fallback(self):
        self.store.create_task({
            "task_id": "t_ce70f1",
            "account": "pro",
            "role": "sync_skills",
            "status": "RELEASED",
            "lease_status": "TURN_COMPLETED",
            "turn_completed_at": "2026-12-27T16:00:00Z",
        })
        self.store.create_task({
            "task_id": "t_ce70f2",
            "account": "pro01",
            "role": "sync_skills",
            "status": "RELEASED",
            "lease_status": "",
            "turn_completed_at": "2026-12-27T16:01:00Z",
        })
        state = {
            "accounts": {
                "pro": {"pending_task_id": "t_ce70f1", "pending_sha256": "abc123"},
                "pro01": {"pending_task_id": "t_ce70f2", "pending_sha256": "abc123"},
            }
        }
        with mock.patch("task.skills_sync.cmd_read", side_effect=TaskError("ERR_LEASE_NOT_FOUND", "gone")):
            completed = _reconcile_pending_sync_tasks(self.store, state, lambda *a, **k: None, "2026-12-27T16:05:00Z")
        self.assertEqual(len(completed), 2)
        self.assertEqual(state["accounts"]["pro"]["synced_sha256"], "abc123")
        self.assertEqual(state["accounts"]["pro"]["last_status"], "TURN_COMPLETED")
        self.assertEqual(state["accounts"]["pro"].get("last_failed_sha256", ""), "")
        self.assertEqual(state["accounts"]["pro01"]["synced_sha256"], "abc123")

    def test_reconcile_pending_sync_reclaimed_halted_or_missing_marks_failed(self):
        self.store.create_task({
            "task_id": "t_bad1",
            "account": "pro",
            "role": "sync_skills",
            "status": "RELEASED",
            "lease_status": "HALTED",
            "halt_reason": "CAPTCHA_HALT",
            "turn_completed_at": "2026-12-27T16:00:00Z",
        })
        self.store.create_task({
            "task_id": "t_bad2",
            "account": "pro01",
            "role": "sync_skills",
            "status": "RELEASED",
            "lease_status": "RELEASED",
            "turn_completed_at": "",
        })
        state = {
            "accounts": {
                "pro": {"pending_task_id": "t_bad1", "pending_sha256": "def456"},
                "pro01": {"pending_task_id": "t_bad2", "pending_sha256": "def456"},
                "ultra": {"pending_task_id": "t_missing", "pending_sha256": "def456"},
            }
        }
        with mock.patch("task.skills_sync.cmd_read", side_effect=TaskError("ERR_LEASE_NOT_FOUND", "gone")):
            completed = _reconcile_pending_sync_tasks(self.store, state, lambda *a, **k: None, "2026-12-27T16:05:00Z")
        self.assertEqual(completed, [])
        for acct in ("pro", "pro01", "ultra"):
            self.assertEqual(state["accounts"][acct]["last_failed_sha256"], "def456")
            self.assertEqual(state["accounts"][acct]["last_status"], "RELEASED")

    def _make_fake_repo(self) -> pathlib.Path:
        repo = self.root / "fake-repo"
        _write_skill(repo, "skill", {"SKILL.md": "# devctl v1\n", "facets/linux.md": "# linux v1\n"})
        _write_skill(repo / "extras/gemini-auto", "skill", {"SKILL.md": "# gswarm v1\n"})
        _write_skill(repo / "extras/gemini-auto/skill", "norn", {"SKILL.md": "# norn v1\n"})
        return repo

    def test_auto_sync_repacks_when_local_git_skill_edited(self):
        repo = self._make_fake_repo()
        initial = pack_skills_bundle(self.mirror, {"sync_local": True, "repo_root": str(repo)})
        snaps = [{"name": "pro", "running": True, "auth_state": "OK", "active_leases": 0}]
        (repo / "extras/gemini-auto/skill/norn/SKILL.md").write_text("# norn v2\n", encoding="utf-8")

        spawned = []
        with mock.patch(
            "task.skills_sync.cmd_new",
            side_effect=lambda s, o, client_factory=None: (spawned.append(o) or {"ok": True, "task_id": "t_d1"}),
        ):
            res = auto_sync_idle_sandboxes(self.store, snaps, opts={"repo_root": str(repo)})

        self.assertTrue(res["ok"])
        self.assertTrue(res["local_drift"]["drifted"])
        self.assertEqual(res["local_drift"]["drifted_skills"], ["norn"])
        self.assertTrue(res["repacked"])
        self.assertNotEqual(res["bundle_sha256"], initial["bundle_sha256"])
        self.assertEqual([t["account"] for t in res["triggered"]], ["pro"])
        self.assertEqual(spawned[0]["role"], "sync_skills")
        self.assertEqual((self.mirror / "norn/SKILL.md").read_text(encoding="utf-8"), "# norn v2\n")

    def test_auto_sync_repacks_when_local_git_file_added_or_removed(self):
        repo = self._make_fake_repo()
        pack_skills_bundle(self.mirror, {"sync_local": True, "repo_root": str(repo)})
        snaps = []

        extra = repo / "skill/facets/extra.md"
        extra.write_text("# extra\n", encoding="utf-8")
        r_add = auto_sync_idle_sandboxes(self.store, snaps, opts={"repo_root": str(repo)})
        self.assertTrue(r_add["repacked"])
        self.assertIn("devctl/facets/extra.md", r_add["local_drift"]["changed_files"])
        self.assertTrue((self.mirror / "devctl/facets/extra.md").is_file())

        extra.unlink()
        r_rm = auto_sync_idle_sandboxes(self.store, snaps, opts={"repo_root": str(repo)})
        self.assertTrue(r_rm["repacked"])
        self.assertIn("devctl/facets/extra.md", r_rm["local_drift"]["changed_files"])
        self.assertFalse((self.mirror / "devctl/facets/extra.md").exists())

    def test_auto_sync_zero_write_noop_when_local_git_matches_mirror(self):
        repo = self._make_fake_repo()
        initial = pack_skills_bundle(self.mirror, {"sync_local": True, "repo_root": str(repo)})
        bundle_path = pathlib.Path(initial["bundle_path"])
        manifest_path = self.mirror / "manifest.json"
        bundle_mtime = bundle_path.stat().st_mtime_ns
        manifest_mtime = manifest_path.stat().st_mtime_ns

        with mock.patch("task.skills_sync.pack_skills_bundle", side_effect=AssertionError("should not repack")):
            res = auto_sync_idle_sandboxes(self.store, [], opts={"repo_root": str(repo)})

        self.assertTrue(res["ok"])
        self.assertFalse(res["local_drift"]["drifted"])
        self.assertFalse(res["repacked"])
        self.assertEqual(res["bundle_sha256"], initial["bundle_sha256"])
        self.assertEqual(bundle_path.stat().st_mtime_ns, bundle_mtime)
        self.assertEqual(manifest_path.stat().st_mtime_ns, manifest_mtime)

    def test_auto_sync_dry_run_detects_drift_without_repacking(self):
        repo = self._make_fake_repo()
        initial = pack_skills_bundle(self.mirror, {"sync_local": True, "repo_root": str(repo)})
        (repo / "skill/SKILL.md").write_text("# devctl v2\n", encoding="utf-8")

        with mock.patch("task.skills_sync.pack_skills_bundle", side_effect=AssertionError("dry_run must not repack")):
            res = auto_sync_idle_sandboxes(self.store, [], opts={"repo_root": str(repo), "dry_run": True})

        self.assertTrue(res["ok"])
        self.assertTrue(res["local_drift"]["drifted"])
        self.assertEqual(res["local_drift"]["drifted_skills"], ["devctl"])
        self.assertFalse(res["repacked"])
        self.assertEqual(res["bundle_sha256"], initial["bundle_sha256"])
        self.assertEqual((self.mirror / "devctl/SKILL.md").read_text(encoding="utf-8"), "# devctl v1\n")


if __name__ == "__main__":
    unittest.main()
