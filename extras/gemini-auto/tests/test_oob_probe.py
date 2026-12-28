import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
