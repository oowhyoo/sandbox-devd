import datetime as dt
import fcntl
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import harnesscheck  # noqa: E402
import norn_oob_probe  # noqa: E402
from task.integrator import touches_guarded_harness_files  # noqa: E402
from task.primary_commit import find_guarded_files  # noqa: E402
from task.spool import validate_spool_request  # noqa: E402


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_fake_repo(base: pathlib.Path, harness_rc: int = 0, dirty: bool = False) -> pathlib.Path:
    repo = base / "repo"
    hc_dir = repo / "extras" / "gemini-auto" / "ops"
    hc_dir.mkdir(parents=True)
    (hc_dir / "harnesscheck.py").write_text(f"import sys\nsys.exit({harness_rc})\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    if dirty:
        (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    return repo


class OobProbeTest(unittest.TestCase):
    def _mock_docker_run(self, docker_out: str, docker_rc: int = 0):
        orig_run = norn_oob_probe._run_cmd

        def fake_run(cmd, cwd, timeout=10.0):
            if cmd and cmd[0] == "docker":
                return docker_rc, docker_out
            return orig_run(cmd, cwd, timeout)

        return mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run)

    def test_healthy_parity_and_readonly_state(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            missions_raw = json.dumps({
                "missions": [
                    {"id": "M-OK", "status": "VERIFY_PENDING", "completed_at": _iso(now - 300)},
                    {"id": "M-RUN", "status": "IN_PROGRESS", "last_run_at": _iso(now - 600)},
                ]
            })
            tasks_raw = json.dumps({"tasks": [{"id": "t_1"}]})
            (state / "missions.json").write_text(missions_raw, encoding="utf-8")
            (state / "tasks.json").write_text(tasks_raw, encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True,
                "ts": _iso(now - 120),
                "accounts": [
                    {"name": "main", "running": False},
                    {"name": "pro", "running": True},
                    {"name": "pro01", "running": True},
                ],
            }), encoding="utf-8")

            out_log = state / "oob_watchdog.jsonl"
            with self._mock_docker_run("gemini-auto-pro\ngemini-auto-pro01\n"):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})
                shadow_rec = norn_oob_probe.run_probe(repo, state, {"now": now, "shadow": True})
            norn_oob_probe.append_jsonl_bounded(out_log, rec)

            self.assertTrue(rec["ok"])
            self.assertEqual(rec["mode"], "active")
            self.assertEqual(rec["action"], "noop")
            self.assertFalse(rec["wake_emitted"])
            self.assertEqual(shadow_rec["mode"], "shadow")
            self.assertEqual(shadow_rec["action"], "shadow")
            self.assertTrue(rec["parity_ok"])
            self.assertEqual(rec["anomalies"], [])
            self.assertLess(rec["duration_ms"], 3000)
            self.assertTrue(rec["raw"]["git_clean"])
            self.assertEqual(rec["raw"]["harness_rc"], 0)
            self.assertEqual(rec["raw"]["running_containers"], ["pro", "pro01"])
            self.assertEqual(rec["patrol"]["running_accounts"], ["pro", "pro01"])
            self.assertEqual((state / "missions.json").read_text(encoding="utf-8"), missions_raw)
            self.assertEqual((state / "tasks.json").read_text(encoding="utf-8"), tasks_raw)
            self.assertFalse((state / "spool" / "inbox").exists())
            logged = [json.loads(ln) for ln in out_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(logged), 1)
            self.assertEqual(logged[0]["parity_ok"], True)

    def test_single_wake_on_synthetic_drift_and_duplicate_suppression(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True,
                "ts": _iso(now - 25 * 60),
                "accounts": [{"name": "pro", "running": True}],
            }), encoding="utf-8")

            with self._mock_docker_run("gemini-auto-pro\ngemini-auto-ultra\n"):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": now})
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 900})

            self.assertTrue(rec1["ok"])
            self.assertFalse(rec1["parity_ok"])
            self.assertIn("patrol_stale", rec1["anomalies"])
            self.assertIn("container_drift", rec1["anomalies"])
            self.assertTrue(rec1["wake_emitted"])
            self.assertEqual(rec1["action"], "wake_emitted")

            inbox_files = sorted((state / "spool" / "inbox").glob("*.json"))
            self.assertEqual(len(inbox_files), 1)
            req = json.loads(inbox_files[0].read_text(encoding="utf-8"))
            self.assertEqual(req["argv"], ["gtask", "meta-audit", "--force"])
            spec, err = validate_spool_request(req, inbox_files[0].stem)
            self.assertIsNone(err)
            self.assertEqual(spec["argv"], ["gtask", "meta-audit", "--force"])
            self.assertEqual(list((state / "spool" / "inbox").glob("*.tmp")), [])

            wd_state = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertEqual(wd_state["last_wake_fingerprint"], rec1["state_fingerprint"])
            self.assertEqual(wd_state["last_wake_id"], rec1["wake_id"])

            # Repeated tick with unchanged drift must suppress duplicate wake (0 wake storms)
            self.assertFalse(rec2["wake_emitted"])
            self.assertTrue(rec2["wake_suppressed"])
            self.assertEqual(rec2["action"], "wake_suppressed")
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)

    def test_mission_stall_30m_dedup_and_reemit_after_state_advance(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [],
            }), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {"id": "M-RUNNABLE", "status": "PENDING", "created_at": _iso(now - 35 * 60)},
                    {"id": "M-FUTURE", "status": "PENDING", "created_at": _iso(now - 60 * 60), "run_at": _iso(now + 3600)},
                ]
            }), encoding="utf-8")

            with self._mock_docker_run(""):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": now})
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 600})

            self.assertIn("mission_stall", rec1["anomalies"])
            self.assertEqual(rec1["raw"]["runnable_demand"], 1)
            self.assertTrue(rec1["wake_emitted"])
            self.assertFalse(rec2["wake_emitted"])
            self.assertTrue(rec2["wake_suppressed"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)

            # Advance mission state (new transition timestamp) and stall again 35m later -> new fingerprint wakes once
            later = now + 40 * 60
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(later - 60), "accounts": [],
            }), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {"id": "M-RUNNABLE", "status": "VERIFY_PENDING", "completed_at": _iso(later - 35 * 60)},
                ]
            }), encoding="utf-8")
            with self._mock_docker_run(""):
                rec3 = norn_oob_probe.run_probe(repo, state, {"now": later})
            self.assertTrue(rec3["wake_emitted"])
            self.assertNotEqual(rec3["state_fingerprint"], rec1["state_fingerprint"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 2)

    def test_verify_pending_stall_over_30m(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {"id": "M-FRESH", "status": "VERIFY_PENDING", "completed_at": _iso(now - 10 * 60)},
                    {"id": "M-STALL", "status": "VERIFY_PENDING", "completed_at": _iso(now - 45 * 60)},
                ]
            }), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [],
            }), encoding="utf-8")

            with self._mock_docker_run(""):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertFalse(rec["parity_ok"])
            self.assertIn("verify_pending_stall", rec["anomalies"])
            self.assertEqual(rec["raw"]["stalled_verify_pending"], ["M-STALL"])
            self.assertGreaterEqual(rec["raw"]["max_verify_pending_age_min"], 45.0)
            self.assertTrue(rec["wake_emitted"])

    def test_red_harness_gate_and_dirty_repo(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=2, dirty=True)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [],
            }), encoding="utf-8")

            with self._mock_docker_run(""):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertFalse(rec["parity_ok"])
            self.assertIn("harness_red", rec["anomalies"])
            self.assertIn("primary_repo_dirty", rec["anomalies"])
            self.assertEqual(rec["raw"]["harness_rc"], 2)
            self.assertFalse(rec["raw"]["git_clean"])
            self.assertEqual(rec["raw"]["git_dirty_count"], 1)
            self.assertFalse(rec["wake_emitted"])

    def test_immutable_evaluator_sha256_manifest_and_rejection(self):
        self.assertEqual(harnesscheck.verify_immutable_evaluators(ROOT), [])
        with tempfile.TemporaryDirectory() as td:
            fake = pathlib.Path(td)
            (fake / "ops").mkdir()
            (fake / "task").mkdir()
            (fake / "ops" / "norn_oob_probe.py").write_text("# probe v1\n", encoding="utf-8")
            (fake / "task" / "meta_efficacy.py").write_text("# meta v1\n", encoding="utf-8")

            # Missing manifest fails deterministically
            self.assertTrue(any("missing ops/immutable_evaluators.sha256" in e for e in harnesscheck.verify_immutable_evaluators(fake)))

            # Valid manifest passes
            harnesscheck.write_immutable_evaluators_manifest(fake)
            self.assertEqual(harnesscheck.verify_immutable_evaluators(fake), [])

            # Unapproved edit to ops/norn_oob_probe.py fails deterministically
            (fake / "ops" / "norn_oob_probe.py").write_text("# tampered probe\n", encoding="utf-8")
            errs_probe = harnesscheck.verify_immutable_evaluators(fake)
            self.assertTrue(any("ops/norn_oob_probe.py: SHA-256 mismatch" in e for e in errs_probe))

            # Unapproved edit to task/meta_efficacy.py fails deterministically
            (fake / "ops" / "norn_oob_probe.py").write_text("# probe v1\n", encoding="utf-8")
            (fake / "task" / "meta_efficacy.py").write_text("# tampered meta\n", encoding="utf-8")
            errs_meta = harnesscheck.verify_immutable_evaluators(fake)
            self.assertTrue(any("task/meta_efficacy.py: SHA-256 mismatch" in e for e in errs_meta))

        # CLI update without human-authorized ALLOW_HARNESS_CONFIG_EDIT=1 must fail
        env = {k: v for k, v in os.environ.items() if k != "ALLOW_HARNESS_CONFIG_EDIT"}
        proc = subprocess.run(
            [sys.executable, str(ROOT / "ops" / "harnesscheck.py"), "--update-evaluator-hashes"],
            cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ALLOW_HARNESS_CONFIG_EDIT=1", proc.stdout)

    def test_harness_cap_stdlib_and_guarded_registration(self):
        probe_path = ROOT / "ops" / "norn_oob_probe.py"
        src = probe_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(src.splitlines()), harnesscheck.MAX_OOB_PROBE_LINES)
        self.assertEqual(harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", src), [])

        too_long = "\n".join("x = 1" for _ in range(harnesscheck.MAX_OOB_PROBE_LINES + 1))
        self.assertTrue(any("> 150" in e for e in harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", too_long)))
        bad_imp = "import task.mission\n"
        self.assertTrue(any("forbidden non-stdlib import" in e for e in harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", bad_imp)))

        for guarded in ("ops/norn_oob_probe.py", "ops/immutable_evaluators.sha256", "task/meta_efficacy.py"):
            self.assertEqual(touches_guarded_harness_files([guarded]), [guarded])
            self.assertEqual(touches_guarded_harness_files([f"extras/gemini-auto/{guarded}"]), [f"extras/gemini-auto/{guarded}"])
            self.assertEqual(find_guarded_files([f"extras/gemini-auto/{guarded}", "task/a.py"]), [f"extras/gemini-auto/{guarded}"])

    def test_bounded_atomic_jsonl_append(self):
        with tempfile.TemporaryDirectory() as td:
            log = pathlib.Path(td) / "oob_watchdog.jsonl"
            for i in range(5):
                norn_oob_probe.append_jsonl_bounded(log, {"idx": i}, max_lines=3)
            rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["idx"] for r in rows], [2, 3, 4])
            self.assertEqual(list(pathlib.Path(td).glob("*.tmp")), [])

    def test_orphan_lease_reclamation_for_stopped_container(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [{"name": "pro", "running": True}],
            }), encoding="utf-8")
            tasks_doc = {
                "version": 1,
                "tasks": {
                    "t_orphan": {"task_id": "t_orphan", "account": "pro01", "status": "ACTIVE"},
                    "t_live": {"task_id": "t_live", "account": "pro", "status": "ACTIVE"},
                    "t_done": {"task_id": "t_done", "account": "pro01", "status": "RELEASED"},
                },
            }
            (state / "tasks.json").write_text(json.dumps(tasks_doc), encoding="utf-8")

            with self._mock_docker_run("gemini-auto-pro\n"):
                shadow_rec = norn_oob_probe.run_probe(repo, state, {"now": now, "shadow": True})
                self.assertEqual(shadow_rec["remediations"], [])
                self.assertEqual(json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]["t_orphan"]["status"], "ACTIVE")

                rec = norn_oob_probe.run_probe(repo, state, {"now": now})
            out_log = state / "oob_watchdog.jsonl"
            norn_oob_probe.append_jsonl_bounded(out_log, rec)

            after = json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]
            self.assertEqual(after["t_orphan"]["status"], "RELEASED")
            self.assertEqual(after["t_orphan"]["released_reason"], "oob_orphan_stopped_container")
            self.assertEqual(after["t_live"]["status"], "ACTIVE")
            self.assertTrue((state / ".tasks.lock").is_file())
            self.assertEqual(list(state.glob("*.tmp")), [])
            self.assertEqual(len(rec["remediations"]), 1)
            self.assertEqual(rec["remediations"][0]["kind"], "orphan_lease")
            self.assertEqual(rec["remediations"][0]["status"], "applied")
            self.assertEqual(rec["remediations"][0]["task_ids"], ["t_orphan"])
            wd_state = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertEqual(wd_state["remediations"]["orphan:pro01"]["attempts"], 1)
            logged = json.loads(out_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(logged["remediations"][0]["kind"], "orphan_lease")
            # Zero writes to tracked Git repository working tree
            git_st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True)
            self.assertEqual(git_st.stdout.strip(), "")

    def test_stalled_verify_pending_critic_reset_over_30m(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [{"name": "pro", "running": True}],
            }), encoding="utf-8")
            (state / "tasks.json").write_text(json.dumps({
                "version": 1,
                "tasks": {
                    "t_live_critic": {"task_id": "t_live_critic", "account": "pro", "status": "ACTIVE"},
                    "t_dead_critic": {"task_id": "t_dead_critic", "account": "pro", "status": "RELEASED"},
                },
            }), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {
                        "id": "M-DEAD", "status": "VERIFY_PENDING", "completed_at": _iso(now - 45 * 60),
                        "critic_already_dispatched": True, "critic_task_id": "t_dead_critic", "critic_dispatched_at": _iso(now - 40 * 60),
                    },
                    {
                        "id": "M-LIVE", "status": "VERIFY_PENDING", "completed_at": _iso(now - 45 * 60),
                        "critic_already_dispatched": True, "critic_task_id": "t_live_critic", "critic_dispatched_at": _iso(now - 40 * 60),
                    },
                    {
                        "id": "M-FRESH", "status": "VERIFY_PENDING", "completed_at": _iso(now - 10 * 60),
                        "critic_already_dispatched": True, "critic_task_id": "t_dead_critic", "critic_dispatched_at": _iso(now - 8 * 60),
                    },
                ]
            }), encoding="utf-8")

            with self._mock_docker_run("gemini-auto-pro\n"):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            by_id = {m["id"]: m for m in json.loads((state / "missions.json").read_text(encoding="utf-8"))["missions"]}
            self.assertNotIn("critic_already_dispatched", by_id["M-DEAD"])
            self.assertNotIn("critic_task_id", by_id["M-DEAD"])
            self.assertNotIn("critic_dispatched_at", by_id["M-DEAD"])
            self.assertEqual(by_id["M-DEAD"]["critic_lock_cleared_at"], _iso(now))
            self.assertTrue(by_id["M-LIVE"]["critic_already_dispatched"])
            self.assertEqual(by_id["M-LIVE"]["critic_task_id"], "t_live_critic")
            self.assertTrue(by_id["M-FRESH"]["critic_already_dispatched"])
            self.assertTrue((state / ".missions.lock").is_file())
            self.assertEqual(rec["remediations"], [{"kind": "critic_reset", "mission_id": "M-DEAD", "status": "applied", "attempts": 1}])

    def test_dormant_quota_reset_sandbox_start(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            (state / "accounts" / "disabled_acct").mkdir(parents=True)
            (state / "accounts" / "disabled_acct" / "account.json").write_text(json.dumps({"disabled": True}), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True,
                "ts": _iso(now - 60),
                "accounts": [
                    {"name": "pro", "running": True, "dormant": False, "auth_state": "OK", "mins_to_5h_reset": 120.0},
                    {"name": "pro01", "running": False, "dormant": True, "auth_state": "OK", "needs_human_action": False, "mins_to_5h_reset": -5.0},
                    {"name": "main", "running": False, "dormant": True, "auth_state": "CHECKING", "needs_human_action": False, "mins_to_5h_reset": -50.0},
                    {"name": "pro02", "running": False, "dormant": True, "auth_state": "OK", "needs_human_action": False, "mins_to_5h_reset": 45.0},
                    {"name": "disabled_acct", "running": False, "dormant": True, "auth_state": "OK", "needs_human_action": False, "mins_to_5h_reset": -10.0},
                ],
            }), encoding="utf-8")

            started = []
            orig_run = norn_oob_probe._run_cmd

            def fake_run(cmd, cwd, timeout=10.0):
                if cmd and cmd[0] == "docker":
                    return 0, "gemini-auto-pro\n"
                if cmd and len(cmd) >= 4 and cmd[0].endswith("gauto") and cmd[1:3] == ["start", "-a"]:
                    started.append(cmd[3])
                    return 0, "started"
                return orig_run(cmd, cwd, timeout)

            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertEqual(started, ["pro01"])
            self.assertEqual(rec["remediations"], [{"kind": "dormant_start", "account": "pro01", "status": "applied", "rc": 0, "attempts": 1}])
            wd_state = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertEqual(wd_state["remediations"]["dormant:pro01"]["attempts"], 1)

    def test_hard_retry_cap_stops_after_3_attempts_and_resets_on_new_episode(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True,
                "ts": _iso(now - 60),
                "accounts": [
                    {"name": "pro01", "running": False, "dormant": True, "auth_state": "OK", "needs_human_action": False, "mins_to_5h_reset": -5.0},
                ],
            }), encoding="utf-8")

            started = []
            orig_run = norn_oob_probe._run_cmd

            def fake_run(cmd, cwd, timeout=10.0):
                if cmd and cmd[0] == "docker":
                    return 0, ""
                if cmd and len(cmd) >= 4 and cmd[0].endswith("gauto") and cmd[1:3] == ["start", "-a"]:
                    started.append(cmd[3])
                    return 1, "start failed"
                return orig_run(cmd, cwd, timeout)

            ep1_completed = _iso(now - 45 * 60)
            recs = []
            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                for tick in range(4):
                    (state / "missions.json").write_text(json.dumps({
                        "missions": [{
                            "id": "M-CAP", "status": "VERIFY_PENDING", "completed_at": ep1_completed,
                            "critic_already_dispatched": True, "critic_task_id": f"t_dead_{tick}",
                        }]
                    }), encoding="utf-8")
                    recs.append(norn_oob_probe.run_probe(repo, state, {"now": now + tick * 60}))

            self.assertEqual(len(started), 3)
            self.assertEqual([r["status"] for r in recs[3]["remediations"]], ["retry_capped", "retry_capped"])
            self.assertEqual([r["attempts"] for r in recs[3]["remediations"]], [3, 3])
            # On 4th attempt, mission must NOT be mutated
            m_after = json.loads((state / "missions.json").read_text(encoding="utf-8"))["missions"][0]
            self.assertTrue(m_after["critic_already_dispatched"])
            wd_state = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertEqual(wd_state["remediations"]["critic:M-CAP"]["attempts"], 3)
            self.assertEqual(wd_state["remediations"]["dormant:pro01"]["attempts"], 3)

            # Distinct new stall episode (new completed_at) resets critic budget and applies again
            ep2_completed = _iso(now - 35 * 60)
            (state / "missions.json").write_text(json.dumps({
                "missions": [{
                    "id": "M-CAP", "status": "VERIFY_PENDING", "completed_at": ep2_completed,
                    "critic_already_dispatched": True, "critic_task_id": "t_dead_new",
                }]
            }), encoding="utf-8")
            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec_new = norn_oob_probe.run_probe(repo, state, {"now": now + 300})
            critic_act = [a for a in rec_new["remediations"] if a["kind"] == "critic_reset"][0]
            self.assertEqual(critic_act["status"], "applied")
            self.assertEqual(critic_act["attempts"], 1)

    def test_concurrent_flock_safety_and_bounded_timeout(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [],
            }), encoding="utf-8")
            (state / "tasks.json").write_text(json.dumps({
                "version": 1, "tasks": {"t_1": {"task_id": "t_1", "account": "pro01", "status": "ACTIVE"}},
            }), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [{
                    "id": "M-LOCK", "status": "VERIFY_PENDING", "completed_at": _iso(now - 45 * 60),
                    "critic_already_dispatched": True, "critic_task_id": "t_dead",
                }]
            }), encoding="utf-8")

            # 1) Hold .tasks.lock and .missions.lock externally -> bounded timeout skips cleanly
            t_fd = os.open(str(state / ".tasks.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            m_fd = os.open(str(state / ".missions.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(t_fd, fcntl.LOCK_EX)
                fcntl.flock(m_fd, fcntl.LOCK_EX)
                t0 = time.monotonic()
                with self._mock_docker_run(""):
                    rec_to = norn_oob_probe.run_probe(repo, state, {"now": now, "lock_timeout": 0.15})
                elapsed = time.monotonic() - t0
            finally:
                fcntl.flock(t_fd, fcntl.LOCK_UN)
                fcntl.flock(m_fd, fcntl.LOCK_UN)
                os.close(t_fd)
                os.close(m_fd)

            self.assertLess(elapsed, 2.0)
            self.assertEqual([a["status"] for a in rec_to["remediations"]], ["lock_timeout", "lock_timeout"])
            self.assertEqual(json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]["t_1"]["status"], "ACTIVE")

            # 2) Concurrent patrol-like writer under .missions.lock alongside run_probe -> zero JSON corruption
            errors = []
            stop = threading.Event()

            def patrol_writer():
                idx = 0
                while not stop.is_set() and idx < 15:
                    fd = os.open(str(state / ".missions.lock"), os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                        doc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
                        doc["patrol_ticks"] = idx + 1
                        tmp = state / f".missions.json.patrol.{idx}.tmp"
                        tmp.write_text(json.dumps(doc), encoding="utf-8")
                        os.replace(tmp, state / "missions.json")
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                    idx += 1
                    time.sleep(0.01)

            th = threading.Thread(target=patrol_writer)
            th.start()
            try:
                with self._mock_docker_run(""):
                    for i in range(6):
                        norn_oob_probe.run_probe(repo, state, {"now": now + i * 10, "lock_timeout": 2.0})
            finally:
                stop.set()
                th.join(timeout=5.0)

            self.assertEqual(errors, [])
            final_doc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
            self.assertIn("missions", final_doc)
            self.assertGreater(final_doc.get("patrol_ticks", 0), 0)
            self.assertNotIn("critic_already_dispatched", final_doc["missions"][0])
            self.assertEqual(list(state.glob("*.tmp")), [])

    def test_production_critic_history_reset_under_meta_audit_lock(self):
        now = 1_800_000_000.0
        comp = _iso(now - 45 * 60)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [{"name": "pro", "running": True}],
            }), encoding="utf-8")
            (state / "tasks.json").write_text(json.dumps({
                "version": 1,
                "tasks": {
                    "t_live_hist": {"task_id": "t_live_hist", "account": "pro", "status": "ACTIVE"},
                    "t_dead_hist": {"task_id": "t_dead_hist", "account": "pro", "status": "RELEASED"},
                },
            }), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {"id": "M-DEAD-H", "status": "VERIFY_PENDING", "attempts": 2, "completed_at": comp},
                    {"id": "M-LIVE-H", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": comp},
                    {"id": "M-EXH-H", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": comp},
                ]
            }), encoding="utf-8")
            k_dead = f"M-DEAD-H:2:verify_pending:{comp}"
            k_live = f"M-LIVE-H:1:verify_pending:{comp}"
            k_exh = f"M-EXH-H:1:verify_pending:{comp}"
            (state / "meta_audit_state.json").write_text(json.dumps({
                "critic_history": {
                    k_dead: {"task_id": "t_dead_hist", "ts": int(now - 2400), "dispatches": 1},
                    k_live: {"task_id": "t_live_hist", "ts": int(now - 2400), "dispatches": 1},
                    k_exh: {"task_id": "t_dead_hist", "ts": int(now - 2400), "dispatches": 3},
                }
            }), encoding="utf-8")

            with self._mock_docker_run("gemini-auto-pro\n"):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertEqual(rec["remediations"], [{"kind": "critic_reset", "mission_id": "M-DEAD-H", "status": "applied", "attempts": 1}])
            self.assertTrue((state / ".meta_audit.lock").is_file())
            hist_after = json.loads((state / "meta_audit_state.json").read_text(encoding="utf-8"))["critic_history"]
            self.assertEqual(hist_after[k_dead], {"task_id": "", "ts": 0, "dispatches": 1})
            self.assertEqual(hist_after[k_live]["task_id"], "t_live_hist")
            self.assertEqual(hist_after[k_exh]["task_id"], "t_dead_hist")
            by_id = {m["id"]: m for m in json.loads((state / "missions.json").read_text(encoding="utf-8"))["missions"]}
            self.assertEqual(by_id["M-DEAD-H"]["critic_lock_cleared_at"], _iso(now))
            self.assertNotIn("critic_lock_cleared_at", by_id["M-LIVE-H"])
            self.assertNotIn("critic_lock_cleared_at", by_id["M-EXH-H"])

    def test_dormant_quota_reset_current_reset_ts_and_non_numeric_mins(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True,
                "ts": _iso(now - 60),
                "accounts": [
                    {"name": "pro01", "running": False, "dormant": True, "auth_state": "OK", "mins_to_5h_reset": "not-a-number"},
                    {"name": "pro02", "running": False, "dormant": True, "auth_state": "OK", "mins_to_5h_reset": None},
                    {"name": "pro03", "running": False, "dormant": True, "auth_state": "OK", "mins_to_5h_reset": "bad"},
                ],
            }), encoding="utf-8")
            (state / "quota_state.json").write_text(json.dumps({
                "last_usage": {
                    "pro01": {"current_reset_ts": now - 30},
                    "pro02": {"current_reset_ts": now + 600},
                }
            }), encoding="utf-8")

            started = []
            orig_run = norn_oob_probe._run_cmd

            def fake_run(cmd, cwd, timeout=10.0):
                if cmd and cmd[0] == "docker":
                    return 0, ""
                if cmd and len(cmd) >= 4 and cmd[0].endswith("gauto") and cmd[1:3] == ["start", "-a"]:
                    started.append(cmd[3])
                    return 0, "started"
                return orig_run(cmd, cwd, timeout)

            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertEqual(started, ["pro01"])
            self.assertEqual(rec["remediations"], [{"kind": "dormant_start", "account": "pro01", "status": "applied", "rc": 0, "attempts": 1}])

    def test_watchdog_state_lock_and_corrupt_json_fail_closed(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 60), "accounts": []}), encoding="utf-8")
            (state / "tasks.json").write_text(json.dumps({
                "version": 1, "tasks": {"t_1": {"task_id": "t_1", "account": "pro01", "status": "ACTIVE"}},
            }), encoding="utf-8")

            # 1) External lock on oob_watchdog_state.lock skips Tier-1 cleanly without losing retry state
            w_fd = os.open(str(state / "oob_watchdog_state.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(w_fd, fcntl.LOCK_EX)
                with self._mock_docker_run(""):
                    rec_lock = norn_oob_probe.run_probe(repo, state, {"now": now, "lock_timeout": 0.08})
            finally:
                fcntl.flock(w_fd, fcntl.LOCK_UN)
                os.close(w_fd)
            self.assertEqual(rec_lock["action"], "lock_timeout")
            self.assertEqual(rec_lock["remediations"], [{"kind": "watchdog_state", "status": "lock_timeout"}])
            self.assertEqual(json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]["t_1"]["status"], "ACTIVE")

            # 2) Corrupt oob_watchdog_state.json fails closed without resetting retry caps or overwriting file
            (state / "oob_watchdog_state.json").write_text("{corrupt", encoding="utf-8")
            with self._mock_docker_run(""):
                rec_bad = norn_oob_probe.run_probe(repo, state, {"now": now})
            self.assertEqual(rec_bad["action"], "state_read_error")
            self.assertEqual(rec_bad["remediations"], [{"kind": "watchdog_state", "status": "state_read_error"}])
            self.assertEqual((state / "oob_watchdog_state.json").read_text(encoding="utf-8"), "{corrupt")
            self.assertEqual(json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]["t_1"]["status"], "ACTIVE")

    def test_append_jsonl_bounded_lock_timeout_and_fsync(self):
        with tempfile.TemporaryDirectory() as td:
            log = pathlib.Path(td) / "oob_watchdog.jsonl"
            with mock.patch.object(os, "fsync", wraps=os.fsync) as spy_fsync:
                ok = norn_oob_probe.append_jsonl_bounded(log, {"ok": True}, max_lines=5)
            self.assertTrue(ok)
            self.assertGreaterEqual(spy_fsync.call_count, 1)

            l_fd = os.open(str(log.with_suffix(".lock")), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(l_fd, fcntl.LOCK_EX)
                with mock.patch("sys.stderr.write") as spy_err:
                    ok2 = norn_oob_probe.append_jsonl_bounded(log, {"ok": False}, max_lines=5, timeout=0.05)
            finally:
                fcntl.flock(l_fd, fcntl.LOCK_UN)
                os.close(l_fd)
            self.assertFalse(ok2)
            self.assertTrue(any("log lock timeout" in str(c.args[0]) for c in spy_err.call_args_list))

    def test_fail_closed_on_corrupt_tasks_meta_and_account_json(self):
        now = 1_800_000_000.0
        comp = _iso(now - 45 * 60)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60),
                "accounts": [{"name": "pro01", "running": False, "dormant": True, "auth_state": "OK", "mins_to_5h_reset": -5.0}],
            }), encoding="utf-8")
            (state / "accounts" / "pro01").mkdir(parents=True)
            (state / "accounts" / "pro01" / "account.json").write_text("{corrupt", encoding="utf-8")
            (state / "tasks.json").write_text("{corrupt", encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [{
                    "id": "M-CORRUPT", "status": "VERIFY_PENDING", "attempts": 1, "completed_at": comp,
                    "critic_already_dispatched": True, "critic_task_id": "t_active_unknown",
                }]
            }), encoding="utf-8")
            ckey = f"M-CORRUPT:1:verify_pending:{comp}"
            (state / "meta_audit_state.json").write_text(json.dumps({
                "critic_history": {ckey: {"task_id": "t_active_unknown", "ts": int(now - 2400), "dispatches": 1}}
            }), encoding="utf-8")

            started = []
            orig_run = norn_oob_probe._run_cmd

            def fake_run(cmd, cwd, timeout=10.0):
                if cmd and cmd[0] == "docker":
                    return 0, ""
                if cmd and len(cmd) >= 4 and cmd[0].endswith("gauto") and cmd[1:3] == ["start", "-a"]:
                    started.append(cmd[3])
                    return 0, "started"
                return orig_run(cmd, cwd, timeout)

            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertEqual(started, [])
            self.assertEqual(
                [(a["kind"], a["status"]) for a in rec["remediations"]],
                [("orphan_lease", "read_error"), ("critic_reset", "read_error")],
            )
            m_after = json.loads((state / "missions.json").read_text(encoding="utf-8"))["missions"][0]
            self.assertTrue(m_after["critic_already_dispatched"])
            self.assertNotIn("critic_lock_cleared_at", m_after)
            hist_after = json.loads((state / "meta_audit_state.json").read_text(encoding="utf-8"))["critic_history"]
            self.assertEqual(hist_after[ckey]["task_id"], "t_active_unknown")

            # Valid tasks.json + corrupt meta_audit_state.json -> fail closed on critic reset
            (state / "tasks.json").write_text(json.dumps({"version": 1, "tasks": {}}), encoding="utf-8")
            (state / "meta_audit_state.json").write_text("{corrupt", encoding="utf-8")
            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 60})
            self.assertEqual([(a["kind"], a["status"]) for a in rec2["remediations"]], [("critic_reset_meta", "read_error")])
            self.assertEqual((state / "meta_audit_state.json").read_text(encoding="utf-8"), "{corrupt")
            m_after2 = json.loads((state / "missions.json").read_text(encoding="utf-8"))["missions"][0]
            self.assertTrue(m_after2["critic_already_dispatched"])

    def test_meta_audit_toctou_and_dormant_reset_ts_episode(self):
        # 1) _clear_meta_doc refuses to clobber a concurrently dispatched fresh critic
        doc = {"critic_history": {
            "M-1:1:verify_pending:t0": {"task_id": "t_fresh", "ts": 2000, "dispatches": 2},
            "M-2:1:verify_pending:t0": {"task_id": "t_dead", "ts": 1000, "dispatches": 1},
        }}
        _, dirty = norn_oob_probe._clear_meta_doc(
            doc,
            [("M-1:1:verify_pending:t0", "t_old", 1000), ("M-2:1:verify_pending:t0", "t_dead", 1000)],
            set(),
        )
        self.assertTrue(dirty)
        self.assertEqual(doc["critic_history"]["M-1:1:verify_pending:t0"]["task_id"], "t_fresh")
        self.assertEqual(doc["critic_history"]["M-2:1:verify_pending:t0"]["task_id"], "")
        self.assertEqual(doc["critic_history"]["M-2:1:verify_pending:t0"]["ts"], 0)

        # 2) Dormant retry cap resets when quota_state current_reset_ts advances to a new 5h window
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_fake_repo(base, harness_rc=0, dirty=False)
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60),
                "accounts": [{"name": "pro01", "running": False, "dormant": True, "auth_state": "OK", "mins_to_5h_reset": None}],
            }), encoding="utf-8")
            (state / "quota_state.json").write_text(json.dumps({
                "last_usage": {"pro01": {"current_reset_ts": now - 60}}
            }), encoding="utf-8")

            rc_box = [1]
            orig_run = norn_oob_probe._run_cmd

            def fake_run(cmd, cwd, timeout=10.0):
                if cmd and cmd[0] == "docker":
                    return 0, ""
                if cmd and len(cmd) >= 4 and cmd[0].endswith("gauto") and cmd[1:3] == ["start", "-a"]:
                    return rc_box[0], ""
                return orig_run(cmd, cwd, timeout)

            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                recs = [norn_oob_probe.run_probe(repo, state, {"now": now + i * 60}) for i in range(4)]
            self.assertEqual(recs[3]["remediations"][0]["status"], "retry_capped")

            (state / "quota_state.json").write_text(json.dumps({
                "last_usage": {"pro01": {"current_reset_ts": now + 18000}}
            }), encoding="utf-8")
            rc_box[0] = 0
            with mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run):
                rec_next = norn_oob_probe.run_probe(repo, state, {"now": now + 18060})
            self.assertEqual(rec_next["remediations"][0]["status"], "applied")
            self.assertEqual(rec_next["remediations"][0]["attempts"], 1)

    def _make_cloned_repo(self, base: pathlib.Path, verify_rc: int = 0, commit_ts: int = 1_799_999_000) -> pathlib.Path:
        origin = base / "origin_src"
        (origin / "ops").mkdir(parents=True)
        (origin / "extras" / "gemini-auto" / "ops").mkdir(parents=True)
        vh = origin / "ops" / "verify-harness.sh"
        vh.write_text(f"#!/usr/bin/env bash\nif [ {verify_rc} -ne 0 ]; then echo 'FAIL: gate broken' >&2; fi\nexit {verify_rc}\n", encoding="utf-8")
        vh.chmod(0o755)
        (origin / "extras" / "gemini-auto" / "ops" / "harnesscheck.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        (origin / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(origin), check=True)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_AUTHOR_DATE": f"{commit_ts} +0000", "GIT_COMMITTER_DATE": f"{commit_ts} +0000",
        }
        subprocess.run(["git", "add", "."], cwd=str(origin), env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial baseline"], cwd=str(origin), env=env, check=True)
        clone = base / "sandbox-devd"
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)], cwd=str(base), check=True)
        return clone

    def test_e10_lkg_promotion_requires_green_main_post_commit_done_and_zero_deadlocks(self):
        now = 1_800_000_000.0
        commit_ts = int(now - 600)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = self._make_cloned_repo(base, verify_rc=0, commit_ts=commit_ts)
            head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 60), "accounts": []}), encoding="utf-8")

            # 1) Pre-commit DONE, authoring-commit DONE, or >30m old DONE must NOT promote lkg/norn-main
            (state / "missions_archive.jsonl").write_text(
                json.dumps({"id": "M-PRE", "status": "DONE", "archived_at": _iso(commit_ts - 120)}) + "\n"
                + json.dumps({"id": "M-SELF", "status": "DONE", "archived_at": _iso(commit_ts + 5), "integration": {"integrated_sha": head_sha[:7]}}) + "\n"
                + json.dumps({"id": "M-STALE", "status": "DONE", "archived_at": _iso(now - 35 * 60)}) + "\n",
                encoding="utf-8",
            )
            with self._mock_docker_run(""):
                rec_no = norn_oob_probe.run_probe(repo, state, {"now": now})
            tag_chk = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/tags/lkg/norn-main"], cwd=str(repo), capture_output=True, text=True)
            self.assertNotEqual(tag_chk.returncode, 0)
            self.assertFalse(any(a.get("kind") == "lkg_promote" for a in rec_no["remediations"]))

            # 2) Post-commit DONE within 30m BUT active deadlock alert in patrol_status -> must NOT promote
            (state / "missions_archive.jsonl").write_text(
                json.dumps({"id": "M-POST-1", "status": "DONE", "verified": True, "archived_at": _iso(now - 300)}) + "\n",
                encoding="utf-8",
            )
            (state / "patrol_status.json").write_text(json.dumps({
                "ok": True, "ts": _iso(now - 60), "accounts": [],
                "sentinel": {"triggered": True, "reasons": ["verify_pending_critic_deadlock"]},
            }), encoding="utf-8")
            with self._mock_docker_run(""):
                norn_oob_probe.run_probe(repo, state, {"now": now})
            tag_chk2 = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/tags/lkg/norn-main"], cwd=str(repo), capture_output=True, text=True)
            self.assertNotEqual(tag_chk2.returncode, 0)

            # 3) Deadlock cleared, shadow mode -> must NOT promote
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 60), "accounts": []}), encoding="utf-8")
            with self._mock_docker_run(""):
                norn_oob_probe.run_probe(repo, state, {"now": now, "shadow": True})
            tag_chk3 = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/tags/lkg/norn-main"], cwd=str(repo), capture_output=True, text=True)
            self.assertNotEqual(tag_chk3.returncode, 0)

            # 4) Active mode, green verify-harness.sh on main, post-commit DONE <= 30m, 0 deadlocks -> promotes lkg/norn-main
            with self._mock_docker_run(""):
                rec_ok = norn_oob_probe.run_probe(repo, state, {"now": now})
                rec_idem = norn_oob_probe.run_probe(repo, state, {"now": now + 60})
            tag_sha = subprocess.run(["git", "rev-parse", "refs/tags/lkg/norn-main"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(tag_sha, head_sha)
            self.assertTrue(any(a.get("kind") == "lkg_promote" and a.get("status") == "applied" for a in rec_ok["remediations"]))
            self.assertFalse(any(a.get("kind") == "lkg_promote" for a in rec_idem["remediations"]))

    def _git_commit_at(self, repo: pathlib.Path, msg: str, ts: float) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_AUTHOR_DATE": f"{int(ts)} +0000", "GIT_COMMITTER_DATE": f"{int(ts)} +0000",
        }
        subprocess.run(["git", "add", "-A"], cwd=str(repo), env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", msg], cwd=str(repo), env=env, check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()

    def test_e10_surgical_repair_freeze_single_neon_dispatch_and_passthrough(self):
        from task.integrator import integrate_verified_mission

        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = self._make_cloned_repo(base, verify_rc=0, commit_ts=int(now - 1200))
            vh = repo / "ops" / "verify-harness.sh"
            vh.write_text(
                "#!/usr/bin/env bash\nif ! grep -q '^OK$' gate.txt; then echo 'FAIL: gate.txt broken' >&2; exit 2; fi\nexit 0\n",
                encoding="utf-8",
            )
            vh.chmod(0o755)
            (repo / "gate.txt").write_text("OK\n", encoding="utf-8")
            lkg_sha = self._git_commit_at(repo, "chore: add gate.txt invariant", now - 900)

            state = base / "state"
            state.mkdir()
            (state / "missions.json").write_text(json.dumps({"missions": []}), encoding="utf-8")
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 60), "accounts": []}), encoding="utf-8")
            (state / "missions_archive.jsonl").write_text(
                json.dumps({"id": "M-PROVE", "status": "DONE", "archived_at": _iso(now - 600)}) + "\n",
                encoding="utf-8",
            )
            with self._mock_docker_run(""):
                norn_oob_probe.run_probe(repo, state, {"now": now - 500})
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "refs/tags/lkg/norn-main"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip(),
                lkg_sha,
            )

            # Prepare an unrelated verified mission worktree ready to integrate
            wt_ready = base / "wt-ready"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "mission/other-ready", str(wt_ready), "main"], cwd=str(repo), check=True)
            (wt_ready / "feature.txt").write_text("ready\n", encoding="utf-8")
            self._git_commit_at(wt_ready, "feat: ready mission", now - 400)
            ready_mission = {"id": "M-READY", "repo": str(repo), "worktree_branch": "mission/other-ready", "worktree_path": str(wt_ready)}

            # Break trunk verify-harness.sh on main
            (repo / "gate.txt").write_text("BROKEN\n", encoding="utf-8")
            (repo / "app.txt").write_text("v2-wip\n", encoding="utf-8")
            bad_sha = self._git_commit_at(repo, "feat: bad trunk commit", now)

            with self._mock_docker_run(""):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": now + 10})
            self.assertTrue(rec1["integration_freeze"])
            wd1 = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertTrue(wd1["integration_freeze"])

            # Regular Integrator merge must pause while integration_freeze is held
            blocked_res = integrate_verified_mission(ready_mission, root=state, push_opts={"auto_push_repos": ()})
            self.assertEqual(blocked_res["status"], "NEEDS_MERGE")
            self.assertEqual(blocked_res["reason"], "oob_integration_freeze")

            # Exactly 1 out-of-band neon surgical repair lease spooled with raw diagnostics & 10m cap
            inbox = sorted((state / "spool" / "inbox").glob("*.json"))
            self.assertEqual(len(inbox), 1)
            req = json.loads(inbox[0].read_text(encoding="utf-8"))
            spec, err = validate_spool_request(req, inbox[0].stem)
            self.assertIsNone(err)
            self.assertIn("new", spec["argv"])
            self.assertIn("neon", spec["argv"])
            self.assertIn("10m", spec["argv"])
            joined_argv = " ".join(spec["argv"])
            self.assertIn("FAIL: gate.txt broken", joined_argv)
            self.assertIn(bad_sha[:7], joined_argv)

            # At +5m (< 10m deadline), hold freeze, no duplicate dispatch, no premature revert
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now + 300), "accounts": []}), encoding="utf-8")
            with self._mock_docker_run(""):
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 310})
            self.assertTrue(rec2["integration_freeze"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip(),
                bad_sha,
            )

            # At +7m (< 10m deadline), surgical repair lands forward fix -> pass-through clears freeze without revert!
            (repo / "gate.txt").write_text("OK\n", encoding="utf-8")
            (repo / "app.txt").write_text("v2-fixed\n", encoding="utf-8")
            fix_sha = self._git_commit_at(repo, "fix: surgical repair forward fix", now + 420)
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now + 425), "accounts": []}), encoding="utf-8")
            with self._mock_docker_run(""):
                rec3 = norn_oob_probe.run_probe(repo, state, {"now": now + 430})
            self.assertFalse(rec3["integration_freeze"])
            wd3 = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertFalse(wd3.get("integration_freeze"))
            self.assertEqual((repo / "app.txt").read_text(encoding="utf-8"), "v2-fixed\n")
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip(),
                fix_sha,
            )

            # Regular merges resume cleanly once freeze is lifted
            ok_res = integrate_verified_mission(ready_mission, root=state, push_opts={"auto_push_repos": ()})
            self.assertEqual(ok_res["status"], "INTEGRATED")

    def test_e10_timeout_auto_revert_preserves_mission_worktrees_and_requeues_offending_card(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = self._make_cloned_repo(base, verify_rc=0, commit_ts=int(now - 1800))
            vh = repo / "ops" / "verify-harness.sh"
            vh.write_text(
                "#!/usr/bin/env bash\nif ! grep -q '^OK$' gate.txt; then echo 'FAIL: gate.txt broken' >&2; exit 2; fi\nexit 0\n",
                encoding="utf-8",
            )
            vh.chmod(0o755)
            (repo / "gate.txt").write_text("OK\n", encoding="utf-8")
            lkg_sha = self._git_commit_at(repo, "chore: lkg baseline", now - 1200)
            subprocess.run(["git", "tag", "-f", "lkg/norn-main", lkg_sha], cwd=str(repo), check=True)

            # Create offending mission/bad-04 worktree + sibling mission/other-wip worktree
            wt_bad = base / "wt-bad"
            wt_other = base / "wt-other"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "mission/bad-04", str(wt_bad), "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "mission/other-wip", str(wt_other), "main"], cwd=str(repo), check=True)

            (wt_bad / "gate.txt").write_text("BROKEN\n", encoding="utf-8")
            (wt_bad / "broken_feature.txt").write_text("bad\n", encoding="utf-8")
            wt_bad_sha = self._git_commit_at(wt_bad, "feat: regress trunk gate (M-BAD-04)", now - 300)
            (wt_bad / "evidence.log").write_text("trace\n", encoding="utf-8")

            (wt_other / "other.txt").write_text("other\n", encoding="utf-8")
            wt_other_sha = self._git_commit_at(wt_other, "wip: sibling work", now - 250)
            (wt_other / "wip.txt").write_text("wip\n", encoding="utf-8")

            # Integrate mission/bad-04 commit onto main and archive M-BAD-04 as DONE
            subprocess.run(["git", "cherry-pick", "--no-commit", wt_bad_sha], cwd=str(repo), check=True)
            bad_main_sha = self._git_commit_at(repo, "feat: regress trunk gate (M-BAD-04)", now - 60)

            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 30), "accounts": []}), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [],
                "done_ids": ["M-PROVE", "M-BAD-04"],
            }), encoding="utf-8")
            (state / "missions_archive.jsonl").write_text(
                json.dumps({"id": "M-PROVE", "status": "DONE", "archived_at": _iso(now - 900)}) + "\n"
                + json.dumps({
                    "id": "M-BAD-04",
                    "status": "DONE",
                    "repo": str(repo),
                    "worktree_branch": "mission/bad-04",
                    "worktree_path": str(wt_bad),
                    "attempts": 3,
                    "max_attempts": 3,
                    "verified": True,
                    "completed_at": _iso(now - 60),
                    "archived_at": _iso(now - 59),
                    "integration": {"status": "INTEGRATED", "integrated_sha": bad_main_sha[:7], "branch": "mission/bad-04"},
                }) + "\n",
                encoding="utf-8",
            )

            # Tick 1 (T=0): red main -> freeze + 1 neon surgical repair lease
            with self._mock_docker_run(""):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": now})
            self.assertTrue(rec1["integration_freeze"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)

            # Tick 2 (T=+10m+5s): still broken -> forward git revert --no-edit to lkg/norn-main + requeue M-BAD-04
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now + 600), "accounts": []}), encoding="utf-8")
            with self._mock_docker_run(""):
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 605})

            revert_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            self.assertNotEqual(revert_sha, bad_main_sha)
            self.assertNotEqual(revert_sha, lkg_sha)
            ahead_cnt = subprocess.run(["git", "rev-list", "--count", "lkg/norn-main..HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(int(ahead_cnt), 2)
            subj = subprocess.run(["git", "log", "-1", "--format=%s", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            self.assertIn("Revert", subj)
            diff_lkg = subprocess.run(["git", "diff", "lkg/norn-main", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout
            self.assertEqual(diff_lkg, "")
            self.assertFalse((repo / "broken_feature.txt").exists())
            self.assertEqual(subprocess.run(["bash", str(vh)], cwd=str(repo)).returncode, 0)
            self.assertFalse(rec2["integration_freeze"])

            # mission/* worktrees and branch refs must remain completely untouched
            self.assertEqual((wt_bad / "broken_feature.txt").read_text(encoding="utf-8"), "bad\n")
            self.assertEqual((wt_bad / "evidence.log").read_text(encoding="utf-8"), "trace\n")
            self.assertEqual((wt_other / "wip.txt").read_text(encoding="utf-8"), "wip\n")
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "refs/heads/mission/bad-04"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip(),
                wt_bad_sha,
            )
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "refs/heads/mission/other-wip"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip(),
                wt_other_sha,
            )

            # Offending mission M-BAD-04 requeued to PENDING with revert evidence in repair_context
            mdoc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
            self.assertNotIn("M-BAD-04", mdoc.get("done_ids") or [])
            self.assertIn("M-PROVE", mdoc.get("done_ids") or [])
            by_id = {m["id"]: m for m in mdoc["missions"]}
            self.assertIn("M-BAD-04", by_id)
            requeued = by_id["M-BAD-04"]
            self.assertEqual(requeued["status"], "PENDING")
            self.assertFalse(requeued.get("verified", True))
            self.assertGreater(requeued["max_attempts"], requeued["attempts"])
            rc = requeued["repair_context"]
            self.assertEqual(rc["reverted_from"], bad_main_sha)
            self.assertEqual(rc["revert_commit"], revert_sha)
            self.assertEqual(rc["lkg_sha"], lkg_sha)
            self.assertIn("FAIL: gate.txt broken", rc["diagnostics"])
            self.assertTrue(rc.get("instructions"))

    def test_e10_stall_45m_triggers_surgical_repair_and_timeout_revert_multi_commit(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = self._make_cloned_repo(base, verify_rc=0, commit_ts=int(now - 5400))
            lkg_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run(["git", "tag", "-f", "lkg/norn-main", lkg_sha], cwd=str(repo), check=True)

            # Two commits landed after lkg/norn-main, followed by a >=45m runnable-mission stall
            (repo / "disp.txt").write_text("stalled-v1\n", encoding="utf-8")
            c1_sha = self._git_commit_at(repo, "feat: break dispatcher loop (M-DISP-01)", now - 3000)
            (repo / "extra.txt").write_text("partial\n", encoding="utf-8")
            c2_sha = self._git_commit_at(repo, "fix: incomplete follow-up", now - 2900)

            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now - 30), "accounts": []}), encoding="utf-8")
            (state / "missions.json").write_text(json.dumps({
                "missions": [
                    {"id": "M-RUNNABLE", "status": "PENDING", "created_at": _iso(now - 46 * 60)},
                ],
                "done_ids": ["M-DISP-01"],
            }), encoding="utf-8")
            (state / "missions_archive.jsonl").write_text(
                json.dumps({
                    "id": "M-DISP-01", "status": "DONE", "repo": str(repo),
                    "worktree_branch": "mission/m-disp-01",
                    "completed_at": _iso(now - 3000), "archived_at": _iso(now - 2999),
                    "integration": {"status": "INTEGRATED", "integrated_sha": c1_sha[:7]},
                }) + "\n",
                encoding="utf-8",
            )

            with self._mock_docker_run(""):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": now})
            self.assertTrue(rec1["integration_freeze"])
            inbox = sorted((state / "spool" / "inbox").glob("*.json"))
            self.assertEqual(len(inbox), 1)
            self.assertIn("mission_stall_45m", inbox[0].read_text(encoding="utf-8"))

            (state / "patrol_status.json").write_text(json.dumps({"ok": True, "ts": _iso(now + 600), "accounts": []}), encoding="utf-8")
            with self._mock_docker_run(""):
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": now + 610})

            rev_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
            self.assertNotIn(rev_sha, (lkg_sha, c1_sha, c2_sha))
            self.assertEqual(
                subprocess.run(["git", "diff", "lkg/norn-main", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True).stdout,
                "",
            )
            self.assertFalse(rec2["integration_freeze"])
            mdoc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
            by_id = {m["id"]: m for m in mdoc["missions"]}
            self.assertEqual(by_id["M-DISP-01"]["status"], "PENDING")
            self.assertEqual(by_id["M-DISP-01"]["repair_context"]["lkg_sha"], lkg_sha)


if __name__ == "__main__":
    unittest.main()
