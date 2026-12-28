import datetime as dt
import json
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
            norn_oob_probe.append_jsonl_bounded(out_log, rec)

            self.assertTrue(rec["ok"])
            self.assertEqual(rec["mode"], "shadow")
            self.assertEqual(rec["action"], "shadow")
            self.assertFalse(rec["wake_emitted"])
            self.assertTrue(rec["parity_ok"])
            self.assertEqual(rec["anomalies"], [])
            self.assertLess(rec["duration_ms"], 3000)
            self.assertTrue(rec["raw"]["git_clean"])
            self.assertEqual(rec["raw"]["harness_rc"], 0)
            self.assertEqual(rec["raw"]["running_containers"], ["pro", "pro01"])
            self.assertEqual(rec["patrol"]["running_accounts"], ["pro", "pro01"])
            self.assertEqual((state / "missions.json").read_text(encoding="utf-8"), missions_raw)
            self.assertEqual((state / "tasks.json").read_text(encoding="utf-8"), tasks_raw)
            logged = [json.loads(ln) for ln in out_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(logged), 1)
            self.assertEqual(logged[0]["parity_ok"], True)

    def test_stale_patrol_status_and_container_drift(self):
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
                rec = norn_oob_probe.run_probe(repo, state, {"now": now})

            self.assertTrue(rec["ok"])
            self.assertFalse(rec["parity_ok"])
            self.assertIn("patrol_stale", rec["anomalies"])
            self.assertIn("container_drift", rec["anomalies"])
            self.assertTrue(rec["patrol"]["stale"])
            self.assertGreater(rec["patrol"]["age_min"], 15.0)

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

    def test_harness_cap_stdlib_and_guarded_registration(self):
        probe_path = ROOT / "ops" / "norn_oob_probe.py"
        src = probe_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(src.splitlines()), 120)
        self.assertEqual(harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", src), [])

        too_long = "\n".join("x = 1" for _ in range(harnesscheck.MAX_OOB_PROBE_LINES + 1))
        self.assertTrue(any("> 150" in e for e in harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", too_long)))
        bad_imp = "import task.mission\n"
        self.assertTrue(any("forbidden non-stdlib import" in e for e in harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", bad_imp)))

        self.assertEqual(touches_guarded_harness_files(["ops/norn_oob_probe.py"]), ["ops/norn_oob_probe.py"])
        self.assertEqual(
            touches_guarded_harness_files(["extras/gemini-auto/ops/norn_oob_probe.py"]),
            ["extras/gemini-auto/ops/norn_oob_probe.py"],
        )
        self.assertEqual(
            find_guarded_files(["extras/gemini-auto/ops/norn_oob_probe.py", "task/a.py"]),
            ["extras/gemini-auto/ops/norn_oob_probe.py"],
        )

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
