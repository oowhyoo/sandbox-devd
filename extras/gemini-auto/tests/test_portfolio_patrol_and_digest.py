import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from task.digest import build_outcome_digest, format_digest_text, sanitize_outcome_text
from task.mission import DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, write_missions_compacted
from task.portfolio_patrol import (
    SIGNAL_COOLDOWN_SEC,
    compute_signal_id,
    evaluate_harvest_eligibility,
    evaluate_stagnation_guards,
    read_portfolio_state,
    record_portfolio_outcome,
    run_portfolio_patrol,
    scan_portfolio_repos,
)
from task.store import TaskStore, utc_now_iso, write_json_atomic


def _make_snap(name="pro01", pct_5h=30.0, pct_weekly=20.0, mins_5h=200.0, hrs_wk=96.0, now_ts=1_700_000_000.0):
    return {
        "name": name,
        "running": True,
        "auth_state": "OK",
        "free_slots": 4,
        "active_leases": 1,
        "usage": {
            "current_pct": pct_5h,
            "weekly_pct": pct_weekly,
            "current_reset_ts": now_ts + mins_5h * 60.0,
            "weekly_reset_ts": now_ts + hrs_wk * 3600.0,
        },
    }


def _init_fake_repo(base: pathlib.Path, name: str, *, worktree: bool = False) -> pathlib.Path:
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    if worktree:
        (repo / ".git").write_text("gitdir: /tmp/fake-wt\n", encoding="utf-8")
    else:
        (repo / ".git").mkdir(exist_ok=True)
    return repo


class TestPortfolioPatrol(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name) / "state"
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects = pathlib.Path(self._tmp.name) / "projects"
        self.projects.mkdir(parents=True, exist_ok=True)
        self.store = TaskStore(root=self.root)
        self.now = 1_700_000_000.0

    def tearDown(self):
        self._tmp.cleanup()

    def _write_missions(self, missions: list):
        doc = {"config": {"enabled": True, "target_concurrency": 3}, "missions": missions, "done_ids": []}
        write_missions_compacted(self.root / DEFAULT_MISSIONS_FILE, doc)

    def test_harvest_eligibility_variants_and_backlog_gate(self):
        self._write_missions([])
        # Expiring 5h (<=90m, <80%)
        e1 = evaluate_harvest_eligibility(self.root, [_make_snap(pct_5h=65.0, mins_5h=45.0, now_ts=self.now)], now_ts=self.now)
        self.assertTrue(e1["eligible"])
        self.assertEqual(e1["trigger_kind"], "expiring_5h")

        # Expiring weekly (<=24h, weekly<85%, 5h<70%)
        e2 = evaluate_harvest_eligibility(self.root, [_make_snap(pct_5h=60.0, pct_weekly=70.0, mins_5h=240.0, hrs_wk=12.0, now_ts=self.now)], now_ts=self.now)
        self.assertTrue(e2["eligible"])
        self.assertEqual(e2["trigger_kind"], "expiring_weekly")

        # Surplus 5h (<=50%)
        e3 = evaluate_harvest_eligibility(self.root, [_make_snap(pct_5h=25.0, pct_weekly=40.0, mins_5h=240.0, hrs_wk=96.0, now_ts=self.now)], now_ts=self.now)
        self.assertTrue(e3["eligible"])
        self.assertEqual(e3["trigger_kind"], "surplus_5h")

        # Tight quota -> ineligible
        e4 = evaluate_harvest_eligibility(self.root, [_make_snap(pct_5h=82.0, pct_weekly=80.0, mins_5h=240.0, hrs_wk=96.0, now_ts=self.now)], now_ts=self.now)
        self.assertFalse(e4["eligible"])
        self.assertEqual(e4["reason"], "no_harvestable_headroom")

        # Non-empty user backlog -> ineligible
        self._write_missions([{"id": "USER-01", "status": "PENDING", "priority": 20, "title": "User task"}])
        e5 = evaluate_harvest_eligibility(self.root, [_make_snap(pct_5h=10.0, mins_5h=30.0, now_ts=self.now)], now_ts=self.now)
        self.assertFalse(e5["eligible"])
        self.assertEqual(e5["reason"], "user_backlog_non_empty")

    def test_scan_portfolio_repos_signals_and_worktree_skip(self):
        ddz = _init_fake_repo(self.projects, "doudizhu-assist")
        logs = ddz / "logs" / "mob-fresh01"
        logs.mkdir(parents=True)
        os.utime(logs, (self.now - 300, self.now - 300))

        # Linked worktree must be skipped
        wt = _init_fake_repo(self.projects, "doudizhu-assist-wt", worktree=True)
        (wt / "logs" / "mob-wt").mkdir(parents=True)

        # Archive directory must be skipped
        arch = _init_fake_repo(self.projects, "_archive")
        (arch / "logs" / "old").mkdir(parents=True)

        # Repo with pytest lastfailed -> test_regression (neon)
        kl = _init_fake_repo(self.projects, "knowledge-lattice")
        lf = kl / ".pytest_cache" / "v" / "cache" / "lastfailed"
        lf.parent.mkdir(parents=True)
        lf.write_text(json.dumps({"tests/test_graph.py::test_cycle": True}), encoding="utf-8")

        # Repo with AGENTS.md + tests/ -> health_audit
        ba = _init_fake_repo(self.projects, "ba-auto")
        (ba / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (ba / "tests").mkdir()

        signals = scan_portfolio_repos(self.projects, now_ts=self.now)
        by_repo = {s["repo_name"]: s for s in signals}
        self.assertIn("doudizhu-assist", by_repo)
        self.assertEqual(by_repo["doudizhu-assist"]["kind"], "fresh_match_logs")
        self.assertEqual(by_repo["doudizhu-assist"]["suggested_model"], "helium")
        self.assertTrue(by_repo["doudizhu-assist"]["read_only"])

        self.assertIn("knowledge-lattice", by_repo)
        self.assertEqual(by_repo["knowledge-lattice"]["kind"], "test_regression")
        self.assertEqual(by_repo["knowledge-lattice"]["suggested_model"], "neon")
        self.assertFalse(by_repo["knowledge-lattice"]["read_only"])

        self.assertIn("ba-auto", by_repo)
        self.assertEqual(by_repo["ba-auto"]["kind"], "health_audit")
        self.assertNotIn("doudizhu-assist-wt", by_repo)
        self.assertNotIn("_archive", by_repo)

    def test_signal_dedup_cooldown_and_window_suppression(self):
        self._write_missions([])
        ddz = _init_fake_repo(self.projects, "doudizhu-assist")
        cap = ddz / "logs" / "mob-abc123"
        cap.mkdir(parents=True)
        os.utime(cap, (self.now - 100, self.now - 100))

        snaps = [_make_snap(pct_5h=20.0, mins_5h=60.0, now_ts=self.now)]
        r1 = run_portfolio_patrol(self.store, snaps, opts={"projects_root": self.projects, "now_ts": self.now})
        self.assertTrue(r1["triggered"])
        self.assertEqual(r1["status"], "HARVEST_ENQUEUED")
        self.assertEqual(r1["epoch"], 1)

        # Clear mission queue so patrol can evaluate again within 24h cooldown
        self._write_missions([])
        r2 = run_portfolio_patrol(self.store, snaps, opts={"projects_root": self.projects, "now_ts": self.now + 3600})
        self.assertFalse(r2["triggered"])
        self.assertEqual(r2["status"], "NO_REPLY")
        self.assertTrue(any(s["reason"] == "cooldown_24h" for s in r2["suppressed"]))
        self.assertEqual(r2["epoch"], 2)

        # Verify 260-char clipping determinism
        long_a = "x" * 260 + "AAA"
        long_b = "x" * 260 + "BBB"
        self.assertEqual(compute_signal_id("repo", "err", long_a), compute_signal_id("repo", "err", long_b))

    def test_stagnation_and_repair_loop_breakers(self):
        self._write_missions([])
        for i in range(3):
            record_portfolio_outcome(self.root, "doudizhu-assist", ok=False, now_ts=self.now + i)
        state = read_portfolio_state(self.root)
        guards = evaluate_stagnation_guards(state)
        self.assertIn("doudizhu-assist", guards["repair_loop_repos"])
        self.assertFalse(guards["stagnated"])  # < 4 outcomes

        # 4th failure -> 100% >= 75% global stagnation breaker
        record_portfolio_outcome(self.root, "ba-auto", ok=False, now_ts=self.now + 10)
        snaps = [_make_snap(pct_5h=20.0, mins_5h=30.0, now_ts=self.now + 20)]
        res = run_portfolio_patrol(self.store, snaps, opts={"projects_root": self.projects, "now_ts": self.now + 20})
        self.assertFalse(res["triggered"])
        self.assertEqual(res["status"], "STAGNATION_PAUSED")
        self.assertTrue(res["guards"]["stagnated"])

    def test_self_infra_enqueues_without_20pct_cap_on_empty_queue(self):
        self._write_missions([])
        infra = _init_fake_repo(self.projects, "gemini-auto")
        (infra / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (infra / "tests").mkdir()

        snaps = [_make_snap(pct_5h=20.0, mins_5h=40.0, now_ts=self.now)]
        res = run_portfolio_patrol(self.store, snaps, opts={"projects_root": self.projects, "now_ts": self.now})
        self.assertTrue(res["triggered"])
        self.assertTrue(res["enqueued"]["id"].startswith("META-PATROL-"))
        self.assertFalse(any(s["reason"] == "self_infra_cap_20pct" for s in res["suppressed"]))


class TestOutcomeDigest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_sanitize_hides_internal_plumbing(self):
        raw = (
            "[commit_deferred: historical drift] Fixed quota routing per ADR-010 and PB-16 "
            "using _FileLock on .missions.lock lock_key=repo:/home/u/p wt:tmp/foo t_5caa0a."
        )
        clean = sanitize_outcome_text(raw)
        self.assertIn("Fixed quota routing", clean)
        for leaked in ("ADR-010", "PB-16", "_FileLock", ".missions.lock", "lock_key", "wt:", "t_5caa0a", "commit_deferred"):
            self.assertNotIn(leaked, clean)

    def test_build_and_format_outcome_digest(self):
        now_iso = utc_now_iso()
        archive_row = {
            "id": "DDZ-08",
            "status": "DONE",
            "repo": "/home/ffmx_debian/projects/doudizhu-assist",
            "title": "Fix endgame bomb detection",
            "notes": "[commit_deferred] Resolved missed bomb detection in match logs per ADR-009 t_1a2b3c",
            "verified": True,
            "completed_at": now_iso,
        }
        (self.root / DEFAULT_MISSIONS_ARCHIVE_FILE).write_text(json.dumps(archive_row) + "\n", encoding="utf-8")
        write_json_atomic(self.root / DEFAULT_MISSIONS_FILE, {
            "config": {"enabled": True},
            "missions": [
                {"id": "KL-01", "status": "IN_PROGRESS", "repo": "/home/ffmx_debian/projects/knowledge-lattice", "title": "Refresh spaced repetition graph"},
                {"id": "BA-02", "status": "HALTED", "repo": "/home/ffmx_debian/projects/ba-auto", "title": "Sync arena logs", "notes": "Needs manual login"},
            ],
            "done_ids": ["DDZ-08"],
        })
        digest = build_outcome_digest(self.store, hours=24.0, max_items=10)
        self.assertTrue(digest["ok"])
        self.assertEqual(len(digest["completed_outcomes"]), 1)
        self.assertEqual(digest["completed_outcomes"][0]["project"], "doudizhu-assist")
        self.assertNotIn("ADR-009", digest["completed_outcomes"][0]["outcome"])
        self.assertNotIn("t_1a2b3c", digest["completed_outcomes"][0]["outcome"])

        txt = format_digest_text(digest)
        self.assertIn("Solved & Shipped:", txt)
        self.assertIn("doudizhu-assist", txt)
        self.assertIn("In Progress:", txt)
        self.assertIn("Needs Your Input:", txt)
        self.assertNotIn("ADR-009", txt)

    def test_gtask_digest_cli_json(self):
        env = dict(os.environ)
        env["GEMINI_AUTO_ROOT"] = str(self.root)
        proc = subprocess.run(
            [sys.executable, str(REPO_DIR / "gtask"), "digest", "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("completed_outcomes", payload)
        self.assertIn("quota_harvest", payload)


if __name__ == "__main__":
    unittest.main()
