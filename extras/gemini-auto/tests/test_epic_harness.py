import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm.git_ops import ensure_git_identity_env, run_git
from task.epic import (
    DEFAULT_EPICS_FILE,
    EPIC_STATE_DONE,
    EPIC_STATE_FINAL_VERIFY,
    EPIC_STATE_PARKED,
    EPIC_STATE_PLANNING,
    EPIC_STATE_RUNNING,
    cmd_epic,
    find_epic,
    format_epic_text,
    read_epics,
)
from task.epic_gate import (
    EPIC_CRITIC_ROLE,
    MAX_EPIC_FINAL_VERIFY_RETRIES,
    apply_epic_verdict,
    reconcile_epics_final_gate,
    run_epic_final_gate,
)
from task.mission import DEFAULT_MISSIONS_FILE, cmd_mission, read_missions
from task.patrol import cmd_patrol
from task.repo_guard import prepare_mission_worktree
from task.reports import mission_report_path
from task.store import TaskStore


class _FakeCriticClient:
    created_prompts = []
    created_titles = []
    leases = {}

    def __init__(self, sock_path=None):
        self.sock_path = sock_path

    def health(self):
        return 200, {"ok": True, "auth_state": "OK", "active_leases": len(self.leases), "ext_version": "4.2.0"}

    def wake_supervisor(self):
        return 200, {"ok": True}

    def get_usage(self, force=False, max_age_sec=60):
        _ = force, max_age_sec
        return 200, {
            "ok": True,
            "usage": {"plan": "PRO", "current_pct": 12, "current_reset": "Resets at 2:00 PM", "weekly_pct": 20},
        }

    def list_leases(self):
        return 200, {"ok": True, "leases": list(self.leases.values())}

    def create_lease(self, model, prompt, title="", request_id="", idle_timeout_sec=7200, files=None):
        _ = request_id, idle_timeout_sec, files
        idx = len(_FakeCriticClient.created_prompts) + 1
        lid = f"ls_epic_{idx}"
        rec = {
            "lease_id": lid,
            "chat_url": f"https://gemini.google.com/app/{lid}",
            "desired_title": title,
            "title": title,
            "model": model,
            "status": "RUNNING",
            "turn_seq": 1,
            "approvals": 0,
            "latest_response": "",
        }
        _FakeCriticClient.leases[lid] = rec
        _FakeCriticClient.created_prompts.append(str(prompt or ""))
        _FakeCriticClient.created_titles.append(str(title or ""))
        return 200, dict(rec, ok=True)

    def get_lease(self, lid):
        rec = _FakeCriticClient.leases.get(lid)
        if not rec:
            return 404, {"ok": False, "error": {"code": "ERR_LEASE_NOT_FOUND"}}
        return 200, {"ok": True, "lease": rec}

    def release_lease(self, lid):
        _FakeCriticClient.leases.pop(lid, None)
        return 200, {"ok": True}


def _init_test_repo(repo: pathlib.Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["init", "-b", "main"])
    env = ensure_git_identity_env()
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "app.py").write_text("def base():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\nimport app\n\n"
        "class AppTest(unittest.TestCase):\n"
        "    def test_base(self):\n"
        "        self.assertEqual(app.base(), 1)\n",
        encoding="utf-8",
    )
    run_git(repo, ["add", "."])
    run_git(repo, ["commit", "-m", "init base repo"], env=env)
    return run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()


def _commit_child_work(store: TaskStore, repo: pathlib.Path, mid: str, files: dict, msg: str) -> dict:
    mdoc = read_missions(store.root / DEFAULT_MISSIONS_FILE)
    mission = next(m for m in mdoc["missions"] if m["id"] == mid)
    wt_info = prepare_mission_worktree(
        str(repo),
        mid,
        worktree_root=store.root / "worktrees",
        base_branch=mission["integration_branch"],
    )
    wt_path = pathlib.Path(wt_info["worktree_path"])
    for rel, content in files.items():
        target = wt_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(wt_path, ["add", "."])
    run_git(wt_path, ["commit", "-m", msg], env=ensure_git_identity_env())
    mission["worktree_path"] = str(wt_path)
    mission["worktree_branch"] = wt_info["branch"]
    (store.root / DEFAULT_MISSIONS_FILE).write_text(json.dumps(mdoc, indent=2), encoding="utf-8")
    return cmd_mission(
        store,
        action="done",
        opts={"id": mid, "verified": True, "notes": msg},
        client_factory=_FakeCriticClient,
    )


def _setup_fake_account(root: pathlib.Path) -> None:
    acct_dir = root / "accounts" / "pro"
    state_dir = acct_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (acct_dir / "account.json").write_text(json.dumps({"name": "pro", "vnc_port": 6081}), encoding="utf-8")
    (state_dir / "status.json").write_text(json.dumps({"running": True, "auth_state": "OK"}), encoding="utf-8")
    (root / "config.json").write_text(
        json.dumps({"default_account": "pro", "accounts": {"pro": {"vnc_port": 6081}}}),
        encoding="utf-8",
    )


class EpicHarnessEndToEndTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)
        self.root = self.base / "state"
        self.root.mkdir(parents=True, exist_ok=True)
        _setup_fake_account(self.root)
        self.store = TaskStore(root=self.root)
        self.repo = self.base / "repo"
        self.main_sha = _init_test_repo(self.repo)
        _FakeCriticClient.created_prompts = []
        _FakeCriticClient.created_titles = []
        _FakeCriticClient.leases = {}

    def tearDown(self):
        self._tmp.cleanup()

    def _create_and_materialize_two_wave_epic(self, eid: str) -> dict:
        add_res = cmd_epic(
            self.store,
            action="add",
            opts={
                "id": eid,
                "title": f"End-to-End Feature {eid}",
                "goal": "Deliver wave 1 and wave 2 on isolated epic branch",
                "repo": str(self.repo),
                "model": "neon",
            },
        )
        self.assertEqual(add_res["epic"]["status"], EPIC_STATE_PLANNING)
        plan = {
            "notes": "Two-wave plan",
            "missions": [
                {
                    "id": f"{eid}-W1",
                    "title": "Wave 1 module",
                    "objective": "Add wave1 helper",
                    "done_criteria": "unittest passes",
                    "depends_on": [],
                },
                {
                    "id": f"{eid}-W2",
                    "title": "Wave 2 module",
                    "objective": "Build on wave1 helper",
                    "done_criteria": "unittest passes",
                    "depends_on": [f"{eid}-W1"],
                },
            ],
        }
        mat = cmd_epic(self.store, action="materialize", opts={"id": eid, "plan": plan})
        self.assertEqual(mat["epic"]["status"], EPIC_STATE_RUNNING)
        return mat["epic"]

    def test_full_epic_lifecycle_planning_waves_final_verify_pass_and_delivery_summary(self):
        eid = "EP-01"
        epic = self._create_and_materialize_two_wave_epic(eid)
        branch = epic["integration_branch"]

        w1 = _commit_child_work(
            self.store,
            self.repo,
            f"{eid}-W1",
            {
                "wave1.py": "def val():\n    return 10\n",
                "tests/test_wave1.py": (
                    "import unittest\nimport wave1\n\n"
                    "class W1Test(unittest.TestCase):\n"
                    "    def test_val(self):\n"
                    "        self.assertEqual(wave1.val(), 10)\n"
                ),
            },
            "feat: wave 1",
        )
        self.assertEqual(w1["status"], "DONE")
        self.assertEqual(w1["integration"]["status"], "INTEGRATED")

        # Patrol before Wave 2 completes must NOT trigger FINAL_VERIFY
        mid_gate = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(mid_gate["triggered"], 0)
        self.assertEqual(find_epic(read_epics(self.root / DEFAULT_EPICS_FILE), eid)["status"], EPIC_STATE_RUNNING)

        w2 = _commit_child_work(
            self.store,
            self.repo,
            f"{eid}-W2",
            {
                "wave2.py": "import wave1\ndef doubled():\n    return wave1.val() * 2\n",
                "tests/test_wave2.py": (
                    "import unittest\nimport wave2\n\n"
                    "class W2Test(unittest.TestCase):\n"
                    "    def test_doubled(self):\n"
                    "        self.assertEqual(wave2.doubled(), 20)\n"
                ),
            },
            "feat: wave 2",
        )
        self.assertEqual(w2["status"], "DONE")

        # All children DONE -> auto-transition RUNNING -> FINAL_VERIFY, run real unittest regression,
        # and spawn fresh-context E2E Critic.
        gate = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(gate["triggered"], 1)
        act = gate["actions"][0]
        self.assertEqual(act["outcome"], "critic_dispatched")
        self.assertTrue(act["regression"]["passed"])
        self.assertEqual(act["regression"]["commit_count"], 2)
        self.assertEqual(act["critic"]["role"], EPIC_CRITIC_ROLE)
        self.assertEqual(len(_FakeCriticClient.created_prompts), 1)
        self.assertIn(branch, _FakeCriticClient.created_prompts[0])
        self.assertEqual(find_epic(read_epics(self.root / DEFAULT_EPICS_FILE), eid)["status"], EPIC_STATE_FINAL_VERIFY)

        # Repeat patrol tick must NOT spawn a duplicate E2E Critic
        gate2 = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(gate2["triggered"], 0)
        self.assertEqual(len(_FakeCriticClient.created_prompts), 1)

        # Critic emits PASS verdict -> Epic DONE + human-ready delivery summary emitted
        verdict_res = cmd_epic(
            self.store,
            action="verdict",
            opts={"id": eid, "verdict": "PASS", "notes": "All 3 test suites green on epic/ep-01"},
        )
        self.assertEqual(verdict_res["status"], EPIC_STATE_DONE)
        summary_path = pathlib.Path(verdict_res["delivery_summary_file"])
        self.assertTrue(summary_path.is_file())
        summary_text = summary_path.read_text(encoding="utf-8")
        self.assertIn(f"# Epic Delivery Summary: {eid}", summary_text)
        self.assertIn(f"git merge --no-ff {branch}", summary_text)
        self.assertIn("feat: wave 1", summary_text)
        self.assertIn("feat: wave 2", summary_text)
        self.assertIn("PASS", summary_text)
        self.assertIn("summary=", format_epic_text(verdict_res))

        # Out-of-tree mission-reports.md also records Epic DONE
        self.assertIn(eid, mission_report_path(self.root).read_text(encoding="utf-8"))

        # Primary repo main branch was NEVER mutated
        self.assertEqual(run_git(self.repo, ["rev-parse", "HEAD"]).stdout.strip(), self.main_sha)
        self.assertEqual(run_git(self.repo, ["status", "--porcelain"]).stdout.strip(), "")

    def test_final_verify_critic_reject_spawns_fix_child_then_reverify_pass(self):
        eid = "EP-02"
        self._create_and_materialize_two_wave_epic(eid)
        _commit_child_work(self.store, self.repo, f"{eid}-W1", {"w1.py": "X = 1\n"}, "feat: w1")
        _commit_child_work(self.store, self.repo, f"{eid}-W2", {"w2.py": "Y = 2\n"}, "feat: w2")

        gate1 = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(gate1["actions"][0]["outcome"], "critic_dispatched")

        # Critic REJECTS -> targeted fix child auto-spawned & Epic returns to RUNNING
        rej = apply_epic_verdict(
            self.store,
            eid,
            "REJECT",
            notes="Missing edge-case guard in w2.py",
            fix_opts={
                "fix_title": "Add edge-case guard in w2.py",
                "fix_objective": "Guard negative input in w2.py",
                "fix_criteria": "python3 -m unittest passes",
            },
        )
        self.assertEqual(rej["status"], EPIC_STATE_RUNNING)
        fix_id = rej["fix_mission_id"]
        self.assertEqual(fix_id, f"{eid}-FIX-01")
        self.assertTrue(rej["fix_mission"]["fix_for_epic_verify"])
        self.assertIn(fix_id, find_epic(read_epics(self.root / DEFAULT_EPICS_FILE), eid)["child_mission_ids"])

        # Fix child runs on epic/ep-02 and wave-merges
        fix_done = _commit_child_work(self.store, self.repo, fix_id, {"w2.py": "Y = 3\n"}, "fix: edge-case guard")
        self.assertEqual(fix_done["status"], "DONE")

        # Re-run Final E2E Gate -> new head SHA dispatches a fresh Critic session
        gate2 = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(gate2["triggered"], 1)
        self.assertEqual(gate2["actions"][0]["outcome"], "critic_dispatched")
        self.assertEqual(len(_FakeCriticClient.created_prompts), 2)

        # Critic PASSES -> Epic DONE with fix commit in delivery summary
        passed = apply_epic_verdict(self.store, eid, "PASS", notes="Fix verified")
        self.assertEqual(passed["status"], EPIC_STATE_DONE)
        self.assertIn("fix: edge-case guard", passed["delivery_summary"])

    def test_final_verify_regression_failure_auto_spawns_fix_and_parks_at_retry_cap(self):
        eid = "EP-03"
        self._create_and_materialize_two_wave_epic(eid)
        _commit_child_work(self.store, self.repo, f"{eid}-W1", {"ok.py": "OK = True\n"}, "feat: ok")
        _commit_child_work(
            self.store,
            self.repo,
            f"{eid}-W2",
            {
                "tests/test_broken.py": (
                    "import unittest\n"
                    "class BrokenTest(unittest.TestCase):\n"
                    "    def test_fail(self):\n"
                    "        self.assertEqual(1, 2)\n"
                ),
            },
            "feat: broken regression",
        )

        # Real unittest regression fails -> skips Critic, spawns targeted fix child, returns to RUNNING
        gate = reconcile_epics_final_gate(self.store, client_factory=_FakeCriticClient)
        self.assertEqual(gate["triggered"], 1)
        act = gate["actions"][0]
        self.assertFalse(act["regression"]["passed"])
        self.assertEqual(act["outcome"], "regression_rejected")
        self.assertEqual(len(_FakeCriticClient.created_prompts), 0)
        self.assertEqual(act["verdict"]["fix_mission_id"], f"{eid}-FIX-01")
        self.assertEqual(find_epic(read_epics(self.root / DEFAULT_EPICS_FILE), eid)["status"], EPIC_STATE_RUNNING)

        # Exhaust retry cap -> next REJECT transitions FINAL_VERIFY -> PARKED
        epath = self.root / DEFAULT_EPICS_FILE
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        target["status"] = EPIC_STATE_FINAL_VERIFY
        target["final_verify_attempts"] = MAX_EPIC_FINAL_VERIFY_RETRIES
        epath.write_text(json.dumps(doc, indent=2), encoding="utf-8")

        parked = apply_epic_verdict(self.store, eid, "REJECT", notes="Still failing after cap")
        self.assertEqual(parked["status"], EPIC_STATE_PARKED)
        self.assertEqual(find_epic(read_epics(epath), eid)["status"], EPIC_STATE_PARKED)

    def test_patrol_supervise_invokes_epic_final_gate_and_verify_cli_action(self):
        eid = "EP-04"
        self._create_and_materialize_two_wave_epic(eid)
        _commit_child_work(self.store, self.repo, f"{eid}-W1", {"a.py": "A = 1\n"}, "feat: a")
        _commit_child_work(self.store, self.repo, f"{eid}-W2", {"b.py": "B = 2\n"}, "feat: b")

        with mock.patch("task.patrol.reconcile_challenge_vnc", return_value={"by_account": {}, "needs_human_action": [], "actions": []}), \
             mock.patch("task.patrol.run_mission_tick", return_value={"ok": True, "dispatched": []}), \
             mock.patch("task.patrol.maybe_trigger_reactive_meta_audit", return_value=None):
            patrol_res = cmd_patrol(
                self.store,
                opts={
                    "supervise": True,
                    "epic_opts": {"regression_runner": lambda wt, ep: {"passed": True, "summary": "PASS (stub)"}},
                },
                client_factory=_FakeCriticClient,
            )
        self.assertIsNotNone(patrol_res["epic_gate"])
        self.assertEqual(patrol_res["epic_gate"]["triggered"], 1)
        self.assertEqual(patrol_res["epic_gate"]["actions"][0]["outcome"], "critic_dispatched")

        # Verify CLI text formatting for gtask epic verify
        verify_out = run_epic_final_gate(
            self.store,
            eid,
            opts={"regression_runner": lambda wt, ep: {"passed": True, "summary": "PASS (stub)"}},
            client_factory=_FakeCriticClient,
        )
        self.assertIn("final E2E gate", format_epic_text(verify_out))


if __name__ == "__main__":
    unittest.main()
