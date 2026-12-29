import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops"))
import harnesscheck  # noqa: E402
import norn_oob_probe  # noqa: E402

RECOVERY_SLO_SEC = 15 * 60


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(repo: pathlib.Path, *args: str, env_extra: dict | None = None) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_DIR", "GIT_WORK", "GIT_INDEX", "GIT_OBJ", "GIT_ALT", "GIT_COMMON", "GIT_PREFIX"))
    }
    env.setdefault("GIT_AUTHOR_NAME", "Norn Drill")
    env.setdefault("GIT_AUTHOR_EMAIL", "drill@norn.local")
    env.setdefault("GIT_COMMITTER_NAME", "Norn Drill")
    env.setdefault("GIT_COMMITTER_EMAIL", "drill@norn.local")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _commit_at(repo: pathlib.Path, msg: str, ts: float) -> str:
    _git(repo, "add", "-A")
    ts_str = f"{int(ts)} +0000"
    _git(repo, "commit", "-m", msg, env_extra={"GIT_AUTHOR_DATE": ts_str, "GIT_COMMITTER_DATE": ts_str})
    return _git(repo, "rev-parse", "HEAD")


def _make_disposable_clone(base: pathlib.Path, commit_ts: float) -> pathlib.Path:
    """Create an isolated upstream bare repo and disposable clone with a real verify-harness gate."""
    origin = base / "origin.git"
    _git(base, "init", "--bare", str(origin))
    seed = base / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    (seed / "ops").mkdir()
    vh = seed / "ops" / "verify-harness.sh"
    vh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "if ! grep -qx 'GATE=GREEN' trunk_gate.txt; then\n"
        "  echo 'FAIL: trunk_gate.txt is not GREEN' >&2\n"
        "  exit 2\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    vh.chmod(0o755)
    (seed / "trunk_gate.txt").write_text("GATE=GREEN\n", encoding="utf-8")
    _commit_at(seed, "chore: initial green trunk", commit_ts)
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")

    clone = base / "clone-main"
    _git(base, "clone", "-b", "main", str(origin), str(clone))
    return clone


def _mock_docker(running_containers: str = ""):
    real_run = norn_oob_probe._run_cmd

    def fake_run(cmd, cwd, timeout=10.0):
        if cmd and cmd[0] == "docker":
            return 0, running_containers
        return real_run(cmd, cwd, timeout=timeout)

    return mock.patch.object(norn_oob_probe, "_run_cmd", side_effect=fake_run)


class E11FaultInjectionDrillsTest(unittest.TestCase):
    """E11 non-destructive fault-injection drill suite verifying <15m autonomous Track B recovery."""

    def test_drill_1_dead_critic_verify_pending_stall_recovers_under_15m(self):
        t0 = 1_800_100_000.0
        wall_start = time.monotonic()
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_disposable_clone(base, commit_ts=t0 - 7200)
            lkg_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "tag", "-f", "lkg/norn-main", lkg_sha)

            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 - 30), "accounts": [{"name": "main", "running": True}]}),
                encoding="utf-8",
            )
            # Dead critic lease on stopped container pro01 + unrelated healthy worker lease on main
            (state / "tasks.json").write_text(
                json.dumps({
                    "tasks": {
                        "critic-dead-42": {
                            "status": "ACTIVE",
                            "account": "pro01",
                            "role": "critic",
                            "updated_at": _iso(t0 - 38 * 60),
                        },
                        "worker-live-07": {
                            "status": "ACTIVE",
                            "account": "main",
                            "role": "worker",
                            "updated_at": _iso(t0 - 2 * 60),
                        },
                    }
                }),
                encoding="utf-8",
            )
            # >30m stalled VERIFY_PENDING mission with dead critic lock
            completed_iso = _iso(t0 - 36 * 60)
            (state / "missions.json").write_text(
                json.dumps({
                    "missions": [
                        {
                            "id": "M-DRILL-VP-01",
                            "status": "VERIFY_PENDING",
                            "attempts": 1,
                            "verified": False,
                            "completed_at": completed_iso,
                            "updated_at": completed_iso,
                            "critic_already_dispatched": True,
                            "critic_task_id": "critic-dead-42",
                            "critic_dispatched_at": _iso(t0 - 35 * 60),
                        }
                    ],
                    "done_ids": [],
                }),
                encoding="utf-8",
            )
            critic_key = f"M-DRILL-VP-01:1:verify_pending:{completed_iso}"
            (state / "meta_audit_state.json").write_text(
                json.dumps({
                    "critic_history": {
                        critic_key: {
                            "task_id": "critic-dead-42",
                            "ts": t0 - 35 * 60,
                            "dispatches": 1,
                        }
                    }
                }),
                encoding="utf-8",
            )

            # Tick 0 (T=0s): Track B detects >30m VERIFY_PENDING stall + stopped-container orphan critic lease
            with _mock_docker("gemini-auto-main\n"):
                rec0 = norn_oob_probe.run_probe(repo, state, {"now": t0})

            self.assertIn("verify_pending_stall", rec0["anomalies"])
            self.assertIn("M-DRILL-VP-01", rec0["raw"]["stalled_verify_pending"])
            self.assertFalse(rec0["integration_freeze"])
            self.assertTrue(rec0["wake_emitted"])

            rem_by_kind = {r["kind"]: r for r in rec0["remediations"]}
            self.assertEqual(rem_by_kind["orphan_lease"]["status"], "applied")
            self.assertEqual(rem_by_kind["orphan_lease"]["task_ids"], ["critic-dead-42"])
            self.assertEqual(rem_by_kind["critic_reset"]["status"], "applied")
            self.assertEqual(rem_by_kind["critic_reset"]["mission_id"], "M-DRILL-VP-01")

            # Live worker lease preserved; dead critic lease released
            tasks_after = json.loads((state / "tasks.json").read_text(encoding="utf-8"))["tasks"]
            self.assertEqual(tasks_after["critic-dead-42"]["status"], "RELEASED")
            self.assertEqual(tasks_after["worker-live-07"]["status"], "ACTIVE")

            # Mission critic lock cleared without human escalation; meta_audit critic_history cleared
            mdoc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
            m_after = mdoc["missions"][0]
            self.assertEqual(m_after["status"], "VERIFY_PENDING")
            self.assertNotIn("critic_already_dispatched", m_after)
            self.assertNotIn("critic_task_id", m_after)
            self.assertNotIn("critic_dispatched_at", m_after)
            self.assertTrue(m_after.get("critic_lock_cleared_at"))
            self.assertFalse(m_after.get("needs_human_action", False))

            meta_after = json.loads((state / "meta_audit_state.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_after["critic_history"][critic_key]["task_id"], "")
            self.assertEqual(meta_after["critic_history"][critic_key]["ts"], 0)

            # Exactly 1 meta-audit File-Spool wake emitted
            inbox = sorted((state / "spool" / "inbox").glob("*.json"))
            self.assertEqual(len(inbox), 1)
            self.assertEqual(json.loads(inbox[0].read_text(encoding="utf-8"))["argv"], ["gtask", "meta-audit", "--force"])

            # Simulate Track A fresh Critic completing verification at T=+5m (300s)
            t_verified = t0 + 300
            (state / "missions.json").write_text(
                json.dumps({"missions": [], "done_ids": ["M-DRILL-VP-01"]}),
                encoding="utf-8",
            )
            (state / "missions_archive.jsonl").write_text(
                json.dumps({
                    "id": "M-DRILL-VP-01",
                    "status": "DONE",
                    "verified": True,
                    "completed_at": completed_iso,
                    "verified_at": _iso(t_verified),
                    "archived_at": _iso(t_verified + 5),
                }) + "\n",
                encoding="utf-8",
            )
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 + 350), "accounts": [{"name": "main", "running": True}]}),
                encoding="utf-8",
            )

            # Tick 1 (T=+6m / 360s): Autonomous green recovery confirmed well inside <15m SLO
            t_green = t0 + 360
            with _mock_docker("gemini-auto-main\n"):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": t_green})

            sim_recovery_sec = t_green - t0
            wall_elapsed_sec = time.monotonic() - wall_start
            self.assertLess(sim_recovery_sec, RECOVERY_SLO_SEC)
            self.assertLess(wall_elapsed_sec, RECOVERY_SLO_SEC)
            self.assertTrue(rec1["parity_ok"])
            self.assertEqual(rec1["anomalies"], [])
            self.assertEqual(rec1["raw"]["stalled_verify_pending"], [])
            self.assertFalse(rec1["wake_emitted"])
            wds = json.loads((state / "oob_watchdog_state.json").read_text(encoding="utf-8"))
            self.assertEqual(wds.get("last_wake_fingerprint", ""), "")

    def test_drill_2_red_trunk_commit_autonomous_revert_and_attribution_under_15m(self):
        t0 = 1_800_200_000.0
        wall_start = time.monotonic()
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = _make_disposable_clone(base, commit_ts=t0 - 1800)
            baseline_sha = _git(repo, "rev-parse", "HEAD")

            state = base / "state"
            state.mkdir()
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 - 660), "accounts": []}),
                encoding="utf-8",
            )
            (state / "missions.json").write_text(
                json.dumps({"missions": [], "done_ids": ["M-GOOD-BASE"]}),
                encoding="utf-8",
            )
            (state / "missions_archive.jsonl").write_text(
                json.dumps({
                    "id": "M-GOOD-BASE",
                    "status": "DONE",
                    "verified": True,
                    "archived_at": _iso(t0 - 700),
                }) + "\n",
                encoding="utf-8",
            )

            # Step 1: Live-proven lkg/norn-main promotion on green baseline
            with _mock_docker(""):
                rec_lkg = norn_oob_probe.run_probe(repo, state, {"now": t0 - 600})
            self.assertTrue(rec_lkg["parity_ok"])
            self.assertEqual(_git(repo, "rev-parse", "refs/tags/lkg/norn-main^{commit}"), baseline_sha)

            # Create offending mission/m-drill-red-01 worktree + innocent sibling mission/m-drill-innocent-02 worktree
            wt_red = base / "wt-drill-red"
            wt_innocent = base / "wt-drill-innocent"
            _git(repo, "worktree", "add", "-q", "-b", "mission/m-drill-red-01", str(wt_red), "main")
            _git(repo, "worktree", "add", "-q", "-b", "mission/m-drill-innocent-02", str(wt_innocent), "main")

            (wt_red / "trunk_gate.txt").write_text("GATE=RED\n", encoding="utf-8")
            (wt_red / "bad_change.txt").write_text("regression payload\n", encoding="utf-8")
            wt_red_sha = _commit_at(wt_red, "feat: introduce red gate regression (M-DRILL-RED-01)", t0 - 120)
            (wt_red / "untracked_debug.log").write_text("keep intact\n", encoding="utf-8")

            (wt_innocent / "innocent_wip.txt").write_text("safe wip\n", encoding="utf-8")
            wt_innocent_sha = _commit_at(wt_innocent, "wip: innocent worktree", t0 - 100)
            (wt_innocent / "local_notes.txt").write_text("do not touch\n", encoding="utf-8")

            # Inject red trunk commit onto main and archive M-DRILL-RED-01 alongside an unrelated DONE card
            _git(repo, "cherry-pick", "--no-commit", wt_red_sha)
            bad_main_sha = _commit_at(repo, "feat: introduce red gate regression (M-DRILL-RED-01)", t0 - 60)

            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 - 20), "accounts": []}),
                encoding="utf-8",
            )
            (state / "missions.json").write_text(
                json.dumps({"missions": [], "done_ids": ["M-GOOD-BASE", "M-GOOD-OTHER", "M-DRILL-RED-01"]}),
                encoding="utf-8",
            )
            with open(state / "missions_archive.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "id": "M-GOOD-OTHER",
                    "status": "DONE",
                    "verified": True,
                    "archived_at": _iso(t0 - 500),
                    "integration": {"status": "INTEGRATED", "integrated_sha": baseline_sha[:7]},
                }) + "\n")
                fh.write(json.dumps({
                    "id": "M-DRILL-RED-01",
                    "status": "DONE",
                    "repo": str(repo),
                    "worktree_branch": "mission/m-drill-red-01",
                    "worktree_path": str(wt_red),
                    "attempts": 2,
                    "max_attempts": 3,
                    "verified": True,
                    "completed_at": _iso(t0 - 65),
                    "archived_at": _iso(t0 - 59),
                    "integration": {
                        "status": "INTEGRATED",
                        "integrated_sha": bad_main_sha[:7],
                        "branch": "mission/m-drill-red-01",
                    },
                }) + "\n")

            # Tick 0 (T=0s): Red trunk detected -> integration_freeze + 1 neon surgical repair lease
            with _mock_docker(""):
                rec0 = norn_oob_probe.run_probe(repo, state, {"now": t0})
            self.assertIn("harness_red", rec0["anomalies"])
            self.assertNotEqual(rec0["raw"]["harness_rc"], 0)
            self.assertTrue(rec0["integration_freeze"])
            self.assertFalse(rec0["wake_emitted"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)

            # Tick 1 (T=+5m / 300s): Still inside 10m surgical repair window -> waiting, no duplicate lease
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 + 290), "accounts": []}),
                encoding="utf-8",
            )
            with _mock_docker(""):
                rec1 = norn_oob_probe.run_probe(repo, state, {"now": t0 + 300})
            self.assertTrue(rec1["integration_freeze"])
            self.assertEqual(len(list((state / "spool" / "inbox").glob("*.json"))), 1)
            self.assertEqual(rec1["remediations"][0]["status"], "waiting")

            # Tick 2 (T=+10m10s / 610s): Repair timeout -> forward git revert to lkg/norn-main + attribution
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t0 + 600), "accounts": []}),
                encoding="utf-8",
            )
            with _mock_docker(""):
                rec2 = norn_oob_probe.run_probe(repo, state, {"now": t0 + 610})

            revert_sha = _git(repo, "rev-parse", "HEAD")
            self.assertNotIn(revert_sha, (baseline_sha, bad_main_sha))
            self.assertEqual(int(_git(repo, "rev-list", "--count", "lkg/norn-main..HEAD")), 2)
            self.assertIn("Revert", _git(repo, "log", "-1", "--format=%s", "HEAD"))
            self.assertEqual(_git(repo, "diff", "lkg/norn-main", "HEAD"), "")
            self.assertFalse((repo / "bad_change.txt").exists())
            self.assertFalse(rec2["integration_freeze"])

            rev_act = next(r for r in rec2["remediations"] if r["kind"] == "auto_revert")
            self.assertEqual(rev_act["status"], "applied")
            self.assertEqual(rev_act["offending_mission_id"], "M-DRILL-RED-01")

            # Verify accurate offending-card attribution & requeue without human escalation
            mdoc = json.loads((state / "missions.json").read_text(encoding="utf-8"))
            self.assertNotIn("M-DRILL-RED-01", mdoc["done_ids"])
            self.assertIn("M-GOOD-BASE", mdoc["done_ids"])
            self.assertIn("M-GOOD-OTHER", mdoc["done_ids"])
            by_id = {m["id"]: m for m in mdoc["missions"]}
            self.assertEqual(set(by_id.keys()), {"M-DRILL-RED-01"})
            requeued = by_id["M-DRILL-RED-01"]
            self.assertEqual(requeued["status"], "PENDING")
            self.assertFalse(requeued.get("verified", True))
            self.assertFalse(requeued.get("needs_human_action", False))
            self.assertGreater(requeued["max_attempts"], requeued["attempts"])
            rc = requeued["repair_context"]
            self.assertEqual(rc["kind"], "oob_auto_revert")
            self.assertEqual(rc["reverted_from"], bad_main_sha)
            self.assertEqual(rc["revert_commit"], revert_sha)
            self.assertEqual(rc["lkg_tag"], "lkg/norn-main")
            self.assertEqual(rc["lkg_sha"], baseline_sha)
            self.assertIn("trunk_gate.txt is not GREEN", rc["diagnostics"])

            # Verify mission/* worktrees and refs untouched
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/mission/m-drill-red-01"), wt_red_sha)
            self.assertEqual(_git(repo, "rev-parse", "refs/heads/mission/m-drill-innocent-02"), wt_innocent_sha)
            self.assertEqual((wt_red / "untracked_debug.log").read_text(encoding="utf-8"), "keep intact\n")
            self.assertEqual((wt_innocent / "local_notes.txt").read_text(encoding="utf-8"), "do not touch\n")

            # Tick 3 (T=+11m / 660s): Trunk is back to 100% green parity within <15m SLO
            t_green = t0 + 660
            (state / "patrol_status.json").write_text(
                json.dumps({"ok": True, "ts": _iso(t_green - 10), "accounts": []}),
                encoding="utf-8",
            )
            with _mock_docker(""):
                rec3 = norn_oob_probe.run_probe(repo, state, {"now": t_green})

            sim_recovery_sec = t_green - t0
            wall_elapsed_sec = time.monotonic() - wall_start
            self.assertLess(sim_recovery_sec, RECOVERY_SLO_SEC)
            self.assertLess(wall_elapsed_sec, RECOVERY_SLO_SEC)
            self.assertTrue(rec3["parity_ok"])
            self.assertEqual(rec3["anomalies"], [])
            self.assertEqual(rec3["raw"]["harness_rc"], 0)
            self.assertFalse(rec3["integration_freeze"])

    def test_drill_3_track_b_freeze_invariants_and_adr011_seal(self):
        probe_path = ROOT / "ops" / "norn_oob_probe.py"
        probe_text = probe_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(probe_text.splitlines()), harnesscheck.MAX_OOB_PROBE_LINES)
        self.assertEqual(harnesscheck.verify_oob_probe_content("ops/norn_oob_probe.py", probe_text), [])
        self.assertEqual(harnesscheck.verify_immutable_evaluators(ROOT), [])

        adr_path = ROOT / "docs" / "adr" / "ADR-011-asymmetric-dual-track-watchdog.md"
        self.assertTrue(adr_path.is_file(), f"Missing {adr_path}")
        adr_text = adr_path.read_text(encoding="utf-8")
        for token in (
            "Asymmetric Dual-Track",
            "<= 150",
            "ops/immutable_evaluators.sha256",
            "lkg/norn-main",
            "git revert",
        ):
            self.assertIn(token, adr_text)


if __name__ == "__main__":
    unittest.main()
