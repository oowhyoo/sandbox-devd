import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from task.critic import should_trigger_critic
from task.epic import (
    EPIC_STATE_DONE,
    build_initializer_prompt,
    cmd_epic,
    create_epic,
    materialize_epic_plan,
    read_epics,
)
from task.epic_gate import build_epic_critic_prompt, run_epic_final_gate
from task.mission import cmd_mission, guard_worker_repo, read_missions
from task.protocols import build_explore_promote_block
from task.store import TaskError, TaskStore
from task.worker_prompt import _build_worker_prompt


def _run_gtask(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "GAUTO_ROOT": str(root)}
    return subprocess.run(
        [sys.executable, str(ROOT_DIR / "gtask"), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class ExploreThenPromoteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _add_mission(self, mid="M-10", model="neon", title="Build unified intake"):
        return cmd_mission(
            self.store,
            action="add",
            opts={
                "id": mid,
                "priority": 20,
                "repo": str(self.repo),
                "model": model,
                "title": title,
                "objective": "Implement multi-module intake and compilation pipeline",
                "done_criteria": "All unit tests pass",
            },
        )

    def test_worker_prompt_injects_concise_escalation_rule(self):
        helium_m = {
            "id": "M-11",
            "model": "helium",
            "title": "Refactor dispatcher",
            "objective": "Add multi-tier dispatch logic",
            "done_criteria": "Unit tests pass",
            "repo": str(self.repo),
        }
        neon_m = dict(helium_m, id="M-12", model="neon")
        epic_child = dict(neon_m, id="EPIC-1-01", epic_id="EPIC-1")

        p_helium = _build_worker_prompt(helium_m, self.root)
        p_neon = _build_worker_prompt(neon_m, self.root)
        p_child = _build_worker_prompt(epic_child, self.root)

        self.assertIn("gtask mission promote M-11 --escalate --files", p_helium)
        self.assertIn("gtask mission promote M-12", p_neon)
        self.assertNotIn("--escalate", p_neon)
        self.assertNotIn("gtask mission promote", p_child)

        self.assertIn("Explore-then-Promote", build_explore_promote_block(helium_m))
        self.assertEqual(build_explore_promote_block(epic_child), "")

    def test_neon_promote_creates_epic_and_marks_mission_promoted(self):
        self._add_mission(mid="M-20", model="neon")
        res = cmd_mission(
            self.store,
            action="promote",
            opts={"id": "M-20", "notes": "Spans 4 modules", "no_spawn": True},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "promote")
        self.assertEqual(res["status"], "PROMOTED")
        self.assertFalse(res["escalated"])
        eid = res["epic_id"]
        self.assertTrue(eid.startswith("EPIC-"))

        mdoc = read_missions(self.root / "missions.json")
        m = next(x for x in mdoc["missions"] if x["id"] == "M-20")
        self.assertEqual(m["status"], "PROMOTED")
        self.assertEqual(m["promoted_epic_id"], eid)
        self.assertFalse(m.get("needs_verification", False))

        epics = read_epics(self.root / "epics.json")["epics"]
        ep = next(x for x in epics if x["id"] == eid)
        self.assertEqual(ep["status"], "PLANNING")
        self.assertEqual(ep["source_mission_id"], "M-20")

    def test_helium_promote_escalate_hands_files_to_neon_planning_session(self):
        self._add_mission(mid="M-21", model="helium")
        spawned_calls = []

        def _fake_cmd_new(store, opts, client_factory=None):
            spawned_calls.append(dict(opts))
            return {
                "task_id": "t_neon_plan",
                "account": "ultra",
                "model": opts["model"],
                "chat_url": "https://gemini.google.com/app/plan1",
            }

        with mock.patch("task.epic.cmd_new", side_effect=_fake_cmd_new):
            res = cmd_mission(
                self.store,
                action="promote",
                opts={
                    "id": "M-21",
                    "escalate": True,
                    "files": "task/mission.py,task/epic.py,task/dispatcher.py",
                },
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "PROMOTED")
        self.assertTrue(res["escalated"])
        self.assertEqual(
            res["discovered_files"],
            ["task/mission.py", "task/epic.py", "task/dispatcher.py"],
        )
        self.assertEqual(len(spawned_calls), 1)
        self.assertEqual(spawned_calls[0]["model"], "neon")
        self.assertEqual(spawned_calls[0]["role"], "epic:initializer")
        self.assertIn("task/mission.py", spawned_calls[0]["prompt"])
        self.assertIn("to-spec", spawned_calls[0]["prompt"])
        self.assertIn("to-tickets", spawned_calls[0]["prompt"])

    def test_promote_parks_in_parked_needs_decision_when_spec_needs_clarification(self):
        self._add_mission(mid="M-22", model="neon")
        spec_path = self.repo / "docs" / "specs" / "m-22.md"
        spec_path.parent.mkdir(parents=True)
        spec_path.write_text(
            "# Spec\n\n## 8. Open Questions\n\n- [NEEDS CLARIFICATION]: Should billing prorate hourly?\n",
            encoding="utf-8",
        )
        res = cmd_mission(
            self.store,
            action="promote",
            opts={"id": "M-22", "spec_file": str(spec_path)},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "PARKED_NEEDS_DECISION")
        self.assertTrue(res["parked"])
        self.assertEqual(len(res["clarification_items"]), 1)
        self.assertIn("billing prorate", res["clarification_items"][0])

        mdoc = read_missions(self.root / "missions.json")
        m = next(x for x in mdoc["missions"] if x["id"] == "M-22")
        self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")

    def test_cli_mission_promote_subcommand(self):
        self._add_mission(mid="M-23", model="neon")
        proc = _run_gtask(self.root, "mission", "promote", "M-23", "--files", "a.py,b.py", "--no-spawn", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "PROMOTED")
        self.assertEqual(data["discovered_files"], ["a.py", "b.py"])


class TicketToDagCompilerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _write_ticket(self, tickets_dir: pathlib.Path, filename: str, content: str) -> pathlib.Path:
        tickets_dir.mkdir(parents=True, exist_ok=True)
        path = tickets_dir / filename
        path.write_text(content, encoding="utf-8")
        return path

    def test_initializer_prompt_loads_to_spec_and_to_tickets_without_coding(self):
        res = create_epic(
            self.store,
            {
                "id": "EPIC-PLAN",
                "title": "Unified Intake",
                "goal": "Design unified intake",
                "repo": str(self.repo),
            },
        )
        prompt = build_initializer_prompt(res["epic"], self.root)
        self.assertIn("to-spec", prompt)
        self.assertIn("to-tickets", prompt)
        self.assertIn("docs/specs/epic-epic-plan.md", prompt)
        self.assertIn("docs/exec-plans/epic-plan/tickets/01..NN.md", prompt)
        self.assertIn("epic/epic-plan", prompt)
        self.assertIn("--tickets-dir", prompt)
        self.assertIn("without writing implementation code", prompt)

    def test_materialize_tickets_dir_compiles_dag_with_sparse_pointer_prompts(self):
        spec_rel = "docs/specs/epic-epic-t.md"
        spec_abs = self.repo / spec_rel
        spec_abs.parent.mkdir(parents=True, exist_ok=True)
        spec_abs.write_text(
            "# Unified Intake\n\n## 6. Machine-Testable Acceptance Criteria (EARS)\n\n"
            "- **AC-1:** WHEN worker promotes mission THE SYSTEM SHALL create an Epic.\n",
            encoding="utf-8",
        )
        tdir = self.repo / "docs" / "exec-plans" / "epic-t" / "tickets"
        long_prose = "LONG_PROSE_SHOULD_NOT_BE_DUPLICATED " * 15
        self._write_ticket(
            tdir,
            "01-schema.md",
            f"# 01: Add promote status\n\n**What to build:** {long_prose}\n\n"
            "**Blocked by:** None (can start immediately)\n\n**Lock scope:** task/mission.py\n\n"
            "## Acceptance Criteria\n\n- [ ] PROMOTED status persisted\n- [ ] Unit tests pass\n",
        )
        self._write_ticket(
            tdir,
            "02-compiler.md",
            "# 02: Compile tickets\n\n**What to build:** Compile markdown tickets into DAG.\n\n"
            "**Blocked by:** 01: Add promote status\n\n**Lock scope:** task/ticket_compiler.py\n\n"
            "## Acceptance Criteria\n\n- [ ] Parses Blocked by edges\n",
        )
        self._write_ticket(
            tdir,
            "03-gate.md",
            "# 03: Two-tier epic gate\n\n**What to build:** Deterministic per-ticket merge gate.\n\n"
            "**Blocked by:** #01, 02\n\n**Lock scope:** task/epic_gate.py\n\n"
            "## Acceptance Criteria\n\n- [ ] Final EARS critic runs once\n",
        )
        create_epic(
            self.store,
            {
                "id": "EPIC-T",
                "title": "Ticket Compiler Test",
                "repo": str(self.repo),
                "spec_file": spec_rel,
            },
        )
        proc = _run_gtask(self.root, "epic", "materialize", "EPIC-T", "--tickets-dir", str(tdir), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["created_mission_ids"], ["EPIC-T-01", "EPIC-T-02", "EPIC-T-03"])

        mdoc = read_missions(self.root / "missions.json")
        by_id = {m["id"]: m for m in mdoc["missions"]}
        self.assertEqual(by_id["EPIC-T-01"]["depends_on"], [])
        self.assertEqual(by_id["EPIC-T-02"]["depends_on"], ["EPIC-T-01"])
        self.assertEqual(by_id["EPIC-T-03"]["depends_on"], ["EPIC-T-01", "EPIC-T-02"])
        self.assertEqual(by_id["EPIC-T-01"]["spec_file"], spec_rel)
        self.assertIn("01-schema.md", by_id["EPIC-T-01"]["ticket_file"])
        self.assertNotIn("LONG_PROSE_SHOULD_NOT_BE_DUPLICATED", by_id["EPIC-T-01"]["objective"])
        self.assertIn("PROMOTED status persisted", by_id["EPIC-T-01"]["done_criteria"])

        worker_prompt = _build_worker_prompt(by_id["EPIC-T-01"], self.root)
        self.assertIn(spec_rel, worker_prompt)
        self.assertIn("01-schema.md", worker_prompt)
        self.assertIn("epic/epic-t", worker_prompt)
        self.assertNotIn("LONG_PROSE_SHOULD_NOT_BE_DUPLICATED", worker_prompt)

    def test_materialize_tickets_dir_rejects_cycle_and_missing_dep(self):
        tdir_cyc = self.repo / "tickets_cyc"
        self._write_ticket(
            tdir_cyc,
            "01-a.md",
            "# 01: A\n\n**Blocked by:** 02\n\n## Acceptance Criteria\n\n- [ ] A works\n",
        )
        self._write_ticket(
            tdir_cyc,
            "02-b.md",
            "# 02: B\n\n**Blocked by:** 01\n\n## Acceptance Criteria\n\n- [ ] B works\n",
        )
        create_epic(self.store, {"id": "EPIC-CYC", "title": "Cycle", "repo": str(self.repo)})
        with self.assertRaises(TaskError) as ctx:
            cmd_epic(self.store, action="materialize", opts={"id": "EPIC-CYC", "tickets_dir": str(tdir_cyc)})
        self.assertEqual(ctx.exception.code, "ERR_DAG_CYCLE")

        tdir_miss = self.repo / "tickets_miss"
        self._write_ticket(
            tdir_miss,
            "01-a.md",
            "# 01: A\n\n**Blocked by:** 99\n\n## Acceptance Criteria\n\n- [ ] A works\n",
        )
        create_epic(self.store, {"id": "EPIC-MISS", "title": "Missing", "repo": str(self.repo)})
        with self.assertRaises(TaskError) as ctx2:
            cmd_epic(self.store, action="materialize", opts={"id": "EPIC-MISS", "tickets_dir": str(tdir_miss)})
        self.assertEqual(ctx2.exception.code, "ERR_DAG_MISSING_DEP")

    def test_materialize_tickets_dir_parks_when_spec_has_needs_clarification(self):
        cmd_mission(
            self.store,
            action="add",
            opts={
                "id": "M-CLAR",
                "repo": str(self.repo),
                "model": "neon",
                "title": "Ambiguous feature",
                "objective": "Needs product decision",
                "done_criteria": "Tests pass",
            },
        )
        prom = cmd_mission(self.store, action="promote", opts={"id": "M-CLAR", "no_spawn": True})
        eid = prom["epic_id"]
        spec_abs = self.repo / prom["epic"]["spec_file"]
        spec_abs.parent.mkdir(parents=True, exist_ok=True)
        spec_abs.write_text(
            "# Spec\n\n## 8. Open Questions\n\n- [NEEDS CLARIFICATION]: Retain logs for 30 or 90 days?\n",
            encoding="utf-8",
        )
        tdir = self.repo / prom["epic"]["tickets_dir"]
        self._write_ticket(
            tdir,
            "01-a.md",
            "# 01: A\n\n**Blocked by:** None\n\n## Acceptance Criteria\n\n- [ ] A works\n",
        )
        res = cmd_epic(self.store, action="materialize", opts={"id": eid, "tickets_dir": str(tdir)})
        self.assertTrue(res["ok"])
        self.assertTrue(res["parked"])
        self.assertEqual(res["status"], "PARKED_NEEDS_DECISION")
        ep = next(x for x in read_epics(self.root / "epics.json")["epics"] if x["id"] == eid)
        self.assertEqual(ep["status"], "PARKED")
        m = next(x for x in read_missions(self.root / "missions.json")["missions"] if x["id"] == "M-CLAR")
        self.assertEqual(m["status"], "PARKED_NEEDS_DECISION")


def _git(repo: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


class TwoTierExecutionVerificationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.store = TaskStore(root=self.root)
        self.repo = self.root / "repo"
        _init_git_repo(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_single_session_tier_for_two_tightly_coupled_slices(self):
        create_epic(
            self.store,
            {
                "id": "EPIC-SMALL",
                "title": "Two coupled slices",
                "repo": str(self.repo),
                "spec_file": "docs/specs/epic-small.md",
            },
        )
        plan = {
            "missions": [
                {
                    "id": "EPIC-SMALL-01",
                    "title": "Slice 1",
                    "objective": "First slice",
                    "depends_on": [],
                    "done_criteria": "Slice 1 passes",
                },
                {
                    "id": "EPIC-SMALL-02",
                    "title": "Slice 2",
                    "objective": "Second coupled slice",
                    "depends_on": ["EPIC-SMALL-01"],
                    "done_criteria": "Slice 2 passes",
                },
            ],
        }
        mat = materialize_epic_plan(self.store, "EPIC-SMALL", plan)
        self.assertEqual(mat["execution_tier"], "single_session")
        self.assertEqual(mat["epic"]["execution_tier"], "single_session")

        mdoc = read_missions(self.root / "missions.json")
        by_id = {m["id"]: m for m in mdoc["missions"]}
        self.assertFalse(by_id["EPIC-SMALL-01"].get("critic_skip", False))
        self.assertEqual(by_id["EPIC-SMALL-01"].get("per_ticket_gate"), "l2_critic")
        self.assertTrue(by_id["EPIC-SMALL-01"].get("single_session_allowed"))
        trigger, _ = should_trigger_critic({**by_id["EPIC-SMALL-01"], "status": "VERIFY_PENDING"})
        self.assertTrue(trigger)

        # Mark both single-session executed + L2-verified DONE -> final gate auto-propagates single_session_l2_verified
        from task.store import write_json_atomic
        by_id["EPIC-SMALL-01"]["single_session_executed"] = True
        by_id["EPIC-SMALL-02"]["single_session_executed"] = True
        write_json_atomic(self.root / "missions.json", mdoc)
        cmd_mission(self.store, action="done", opts={"id": "EPIC-SMALL-01", "notes": "l2 ok", "verified": True})
        cmd_mission(self.store, action="done", opts={"id": "EPIC-SMALL-02", "notes": "l2 ok", "verified": True})
        fake_new = mock.Mock()
        with mock.patch("task.epic_gate.cmd_new", fake_new):
            gate = run_epic_final_gate(self.store, "EPIC-SMALL")
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["outcome"], "single_session_l2_verified")
        fake_new.assert_not_called()
        ep = next(x for x in read_epics(self.root / "epics.json")["epics"] if x["id"] == "EPIC-SMALL")
        self.assertEqual(ep["status"], EPIC_STATE_DONE)
        self.assertTrue(ep.get("single_session_l2_verified"))

    def test_parallel_dag_tier_uses_deterministic_per_ticket_gate_and_single_ears_final_verify(self):
        spec_rel = "docs/specs/epic-big.md"
        (self.repo / "docs" / "specs").mkdir(parents=True)
        (self.repo / spec_rel).write_text(
            "# Big Feature\n\n## 6. Machine-Testable Acceptance Criteria (EARS)\n\n"
            "- **AC-1:** WHEN all tickets merge THE SYSTEM SHALL pass EARS verification.\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", spec_rel)
        _git(self.repo, "commit", "-m", "add spec")

        create_epic(
            self.store,
            {
                "id": "EPIC-BIG",
                "title": "Three-slice parallel DAG",
                "repo": str(self.repo),
                "spec_file": spec_rel,
            },
        )
        plan = {
            "missions": [
                {"id": "EPIC-BIG-01", "title": "S1", "objective": "S1", "depends_on": [], "done_criteria": "S1 ok"},
                {"id": "EPIC-BIG-02", "title": "S2", "objective": "S2", "depends_on": [], "done_criteria": "S2 ok"},
                {"id": "EPIC-BIG-03", "title": "S3", "objective": "S3", "depends_on": ["EPIC-BIG-01", "EPIC-BIG-02"], "done_criteria": "S3 ok"},
            ],
        }
        mat = materialize_epic_plan(self.store, "EPIC-BIG", plan)
        self.assertEqual(mat["execution_tier"], "parallel_worktree_dag")

        mdoc = read_missions(self.root / "missions.json")
        by_id = {m["id"]: m for m in mdoc["missions"]}
        for mid in ("EPIC-BIG-01", "EPIC-BIG-02", "EPIC-BIG-03"):
            self.assertTrue(by_id[mid]["critic_skip"])
            self.assertEqual(by_id[mid]["per_ticket_gate"], "deterministic")
            self.assertTrue(by_id[mid]["worktree"])
            trigger, reason = should_trigger_critic({**by_id[mid], "status": "VERIFY_PENDING"})
            self.assertFalse(trigger)
            self.assertEqual(reason, "critic_skip")

        # Create real worktree for EPIC-BIG-01 and commit work
        _, wt, _ = guard_worker_repo(mdoc, by_id["EPIC-BIG-01"], self.root)
        wt_path = pathlib.Path(wt["target_path"])
        (wt_path / "slice1.txt").write_text("ok\n", encoding="utf-8")
        _git(wt_path, "add", "slice1.txt")
        _git(wt_path, "commit", "-m", "slice 1")

        # Persist worktree_path / worktree_branch on mission card
        from task.store import write_json_atomic
        by_id["EPIC-BIG-01"]["worktree_path"] = wt["target_path"]
        by_id["EPIC-BIG-01"]["worktree_branch"] = wt["branch"]
        write_json_atomic(self.root / "missions.json", mdoc)

        # Deterministic gate FAIL refuses merge and does NOT mark DONE
        fail_res = cmd_mission(
            self.store,
            action="done",
            opts={
                "id": "EPIC-BIG-01",
                "notes": "attempt 1",
                "gate_runner": lambda _p, _m: {"passed": False, "commands": ["pytest"], "summary": "1 failed"},
            },
        )
        self.assertNotEqual(fail_res["status"], "DONE")
        self.assertFalse(fail_res["deterministic_gate"]["passed"])

        # Deterministic gate PASS merges directly to epic/epic-big without per-ticket LLM Critic
        pass_res = cmd_mission(
            self.store,
            action="done",
            opts={
                "id": "EPIC-BIG-01",
                "notes": "tests pass",
                "gate_runner": lambda _p, _m: {"passed": True, "commands": ["unittest", "verify-harness.sh"], "summary": "PASS"},
            },
        )
        self.assertEqual(pass_res["status"], "DONE")
        self.assertTrue(pass_res["deterministic_gate"]["passed"])
        self.assertEqual(pass_res["integration"]["status"], "INTEGRATED")

        # Finish remaining slices and verify 1 fresh read-only FINAL_VERIFY EARS session
        cmd_mission(self.store, action="done", opts={"id": "EPIC-BIG-02", "notes": "ok", "verified": True})
        cmd_mission(self.store, action="done", opts={"id": "EPIC-BIG-03", "notes": "ok", "verified": True})

        spawned = []

        def _fake_critic_new(store, opts, client_factory=None):
            spawned.append(dict(opts))
            return {"task_id": "t_fv1", "account": "pro", "model": "helium", "chat_url": "https://gemini.google.com/app/fv1"}

        with mock.patch("task.epic_gate.cmd_new", side_effect=_fake_critic_new):
            gate = run_epic_final_gate(self.store, "EPIC-BIG")
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["outcome"], "critic_dispatched")
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0]["role"], "epic:critic")
        self.assertIn("EARS", spawned[0]["prompt"])
        self.assertIn(spec_rel, spawned[0]["prompt"])
        self.assertIn("epic/epic-big", spawned[0]["prompt"])


    def test_two_independent_parallel_slices_dispatch_across_accounts_without_per_ticket_critic(self):
        from task.dispatcher import DispatcherConfig, dispatch_once
        from tests.test_gtask_quota_patrol import _AcctStub, _FakeClient, _setup_accounts

        _setup_accounts(self.root, names=("pro", "pro01"))
        create_epic(
            self.store,
            {
                "id": "EPIC-PAR2",
                "title": "Two parallel slices",
                "repo": str(self.repo),
                "spec_file": "docs/specs/epic-par2.md",
            },
        )
        plan = {
            "missions": [
                {"id": "EPIC-PAR2-01", "title": "P1", "objective": "P1", "depends_on": [], "done_criteria": "P1 ok"},
                {"id": "EPIC-PAR2-02", "title": "P2", "objective": "P2", "depends_on": [], "done_criteria": "P2 ok"},
            ],
        }
        mat = materialize_epic_plan(self.store, "EPIC-PAR2", plan)
        self.assertEqual(mat["execution_tier"], "parallel_worktree_dag")

        from task.store import write_json_atomic
        mdoc = read_missions(self.root / "missions.json")
        mdoc["config"]["enabled"] = True
        write_json_atomic(self.root / "missions.json", mdoc)

        stubs = {"pro": _AcctStub("pro"), "pro01": _AcctStub("pro01")}
        cf = _FakeClient(stubs)
        res = dispatch_once(self.store, cfg=DispatcherConfig(target_concurrency=2, max_concurrency=2), client_factory=cf)
        dispatched_ids = {d["mission_id"] for d in res["dispatched"]}
        dispatched_accts = {d["account"] for d in res["dispatched"]}
        self.assertEqual(dispatched_ids, {"EPIC-PAR2-01", "EPIC-PAR2-02"})
        self.assertEqual(dispatched_accts, {"pro", "pro01"})
        self.assertEqual(res["critics_dispatched"], [])

    def test_dispatcher_completed_turn_runs_deterministic_gate_without_verify_pending_strand(self):
        from task.dispatcher import DispatcherConfig, _transition_completed_mission
        from task.store import write_json_atomic

        create_epic(self.store, {"id": "EPIC-DET", "title": "Det turn", "repo": str(self.repo)})
        plan = {
            "missions": [
                {"id": "EPIC-DET-01", "title": "D1", "objective": "D1", "depends_on": [], "done_criteria": "D1 ok"},
                {"id": "EPIC-DET-02", "title": "D2", "objective": "D2", "depends_on": [], "done_criteria": "D2 ok"},
            ],
        }
        materialize_epic_plan(self.store, "EPIC-DET", plan)
        mdoc = read_missions(self.root / "missions.json")
        m1 = next(m for m in mdoc["missions"] if m["id"] == "EPIC-DET-01")
        _, wt, _ = guard_worker_repo(mdoc, m1, self.root)
        wt_path = pathlib.Path(wt["target_path"])
        (wt_path / "tests").mkdir(parents=True, exist_ok=True)
        (wt_path / "tests" / "test_smoke.py").write_text(
            "import unittest\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )
        _git(wt_path, "add", "tests/test_smoke.py")
        _git(wt_path, "commit", "-m", "det slice with smoke test")
        m1["worktree_path"] = wt["target_path"]
        m1["worktree_branch"] = wt["branch"]
        m1["status"] = "IN_PROGRESS"
        write_json_atomic(self.root / "missions.json", mdoc)

        tr = _transition_completed_mission(
            self.store, m1, "t_det1", DispatcherConfig(auto_release_completed=False), client_factory=mock.Mock()
        )
        self.assertEqual(tr["to"], "DONE")
        self.assertEqual(m1["status"], "DONE")
        self.assertTrue(m1.get("deterministic_verified"))
        self.assertTrue(m1["deterministic_gate"]["commands"])
        self.assertEqual(m1["deterministic_gate"]["results"][0]["returncode"], 0)

    def test_deterministic_gate_falls_back_to_verify_pending_when_no_suite_detected(self):
        from task.dispatcher import DispatcherConfig, _transition_completed_mission
        from task.store import write_json_atomic
        from task.verify_policy import run_deterministic_ticket_gate

        create_epic(self.store, {"id": "EPIC-NOSUITE", "title": "No suite", "repo": str(self.repo)})
        plan = {
            "missions": [
                {"id": "EPIC-NOSUITE-01", "title": "N1", "objective": "N1", "depends_on": [], "done_criteria": "N1 ok"},
                {"id": "EPIC-NOSUITE-02", "title": "N2", "objective": "N2", "depends_on": [], "done_criteria": "N2 ok"},
            ],
        }
        materialize_epic_plan(self.store, "EPIC-NOSUITE", plan)
        mdoc = read_missions(self.root / "missions.json")
        m1 = next(m for m in mdoc["missions"] if m["id"] == "EPIC-NOSUITE-01")
        _, wt, _ = guard_worker_repo(mdoc, m1, self.root)
        wt_path = pathlib.Path(wt["target_path"])
        (wt_path / "plain.txt").write_text("no tests here\n", encoding="utf-8")
        _git(wt_path, "add", "plain.txt")
        _git(wt_path, "commit", "-m", "plain slice")
        m1["worktree_path"] = wt["target_path"]
        m1["worktree_branch"] = wt["branch"]
        m1["status"] = "IN_PROGRESS"
        write_json_atomic(self.root / "missions.json", mdoc)

        gate = run_deterministic_ticket_gate(m1)
        self.assertFalse(gate["passed"])
        self.assertTrue(gate.get("fallback_verify_pending"))

        tr = _transition_completed_mission(
            self.store, m1, "t_nosuite1", DispatcherConfig(auto_release_completed=False), client_factory=mock.Mock()
        )
        self.assertEqual(tr["to"], "VERIFY_PENDING")
        self.assertEqual(m1["status"], "VERIFY_PENDING")
        self.assertTrue(m1.get("needs_verification"))
        self.assertFalse(m1.get("critic_skip"))
        self.assertFalse(m1.get("deterministic_verified"))

    def test_find_spec_clarifications_fails_closed_on_unreadable_spec(self):
        from task.ticket_compiler import find_spec_clarifications

        spec_path = self.repo / "docs" / "specs" / "unreadable.md"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text("# Spec\n", encoding="utf-8")
        with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(TaskError) as ctx:
                find_spec_clarifications("docs/specs/unreadable.md", repo_root=self.repo)
        self.assertEqual(ctx.exception.code, "ERR_SPEC_UNREADABLE")

    def test_promote_reserves_under_lock_before_create_epic_and_rolls_back_on_failure(self):
        from task.epic import read_epics
        from task.mission_promote import promote_mission
        from task.store import write_json_atomic

        mpath = self.root / "missions.json"
        write_json_atomic(
            mpath,
            {
                "config": {},
                "missions": [
                    {"id": "M-LOCK", "status": "IN_PROGRESS", "repo": str(self.repo), "title": "Lock race", "objective": "Obj"},
                ],
                "done_ids": [],
            },
        )
        observed_status_during_create = []

        def _failing_create_epic(store, opts, client_factory=None):
            cur_doc = read_missions(mpath)
            observed_status_during_create.append(cur_doc["missions"][0]["status"])
            raise TaskError("ERR_SPAWN_FAILED", "simulated spawn boom", 1)

        with mock.patch("task.epic.create_epic", side_effect=_failing_create_epic):
            with self.assertRaises(TaskError) as ctx:
                promote_mission(self.store, mpath, {"id": "M-LOCK", "escalate": True})
        self.assertEqual(ctx.exception.code, "ERR_SPAWN_FAILED")
        # Mission was reserved as PROMOTED under .missions.lock before create_epic ran
        self.assertEqual(observed_status_during_create, ["PROMOTED"])
        # Failed create_epic rolled mission status back to IN_PROGRESS with no orphaned Epic
        after = read_missions(mpath)["missions"][0]
        self.assertEqual(after["status"], "IN_PROGRESS")
        self.assertNotIn("promoted_epic_id", after)
        self.assertEqual(read_epics(self.root / "epics.json")["epics"], [])

    def test_dag_kernel_skips_promoted_upstream_and_promote_rechecks_under_lock(self):
        from task.dag_kernel import mission_from_dict, resolve_ready_missions
        from task.mission_promote import _reserve_promotion_under_lock
        from task.store import write_json_atomic

        nodes = [
            mission_from_dict({"id": "M-UP", "status": "PROMOTED"}),
            mission_from_dict({"id": "M-DOWN", "status": "PENDING", "depends_on": ["M-UP"]}),
        ]
        ready, skipped = resolve_ready_missions(nodes)
        self.assertEqual(ready, [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0].reason, "dependency_promoted")
        self.assertEqual(skipped[0].detail, "M-UP")

        mpath = self.root / "missions.json"
        write_json_atomic(mpath, {"config": {}, "missions": [{"id": "M-RACE", "status": "DONE"}], "done_ids": []})
        with self.assertRaises(TaskError) as ctx:
            _reserve_promotion_under_lock(mpath, "M-RACE", {}, {"epic_id": "EPIC-RACE", "escalate": False, "files": [], "notes": ""})
        self.assertEqual(ctx.exception.code, "ERR_INVALID_TRANSITION")

    def test_l2_critic_fixes_parse_blocked_by_relative_dir_and_gate_commands(self):
        from task.epic import materialize_epic_from_tickets
        from task.ticket_compiler import parse_blocked_by
        from task.verify_policy import detect_per_ticket_gate_commands, transition_deterministic_ticket_turn

        self.assertEqual(parse_blocked_by("01 and 02 & EPIC-03", "EPIC"), ["EPIC-01", "EPIC-02", "EPIC-03"])
        tdir = self.repo / "docs" / "exec-plans" / "rel" / "tickets"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "01-a.md").write_text("# 01: A\nBlocked by: none\n## Acceptance Criteria\n- A passes\n", encoding="utf-8")
        create_epic(self.store, {"id": "EPIC-REL", "title": "Rel", "repo": str(self.repo)})
        res = materialize_epic_from_tickets(self.store, "EPIC-REL", "docs/exec-plans/rel/tickets")
        self.assertTrue(res["ok"])
        self.assertEqual(res["created_count"], 1)

        (self.repo / "ops").mkdir(exist_ok=True)
        (self.repo / "ops" / "verify-harness.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_sample.py").write_text("import unittest\n", encoding="utf-8")
        cmds = detect_per_ticket_gate_commands(self.repo, {})
        self.assertEqual(len(cmds), 2)
        self.assertIn("unittest", " ".join(cmds[0]))
        self.assertIn("verify-harness.sh", " ".join(cmds[1]))

        m = {"id": "E-01", "status": "IN_PROGRESS", "per_ticket_gate": "deterministic", "critic_skip": True, "worktree_branch": "mission/e-01", "worktree_path": str(self.repo), "critic_exhausted": True}
        cfg = mock.MagicMock(dry_run=False, auto_release_completed=False)
        with mock.patch("task.mission.worktree_is_dirty", return_value=True):
            out = transition_deterministic_ticket_turn(self.store, m, "t_1", cfg, mock.MagicMock())
        self.assertEqual(out["to"], "PENDING")
        self.assertIn("Deterministic gate blocked", m["notes"])

    def test_single_session_dispatch_opts_enables_session_reuse_and_neon_model(self):
        from task.verify_policy import single_session_dispatch_opts

        create_epic(self.store, {"id": "EPIC-REUSE", "title": "Coupled", "repo": str(self.repo), "model": "helium"})
        plan = {
            "missions": [
                {"id": "EPIC-REUSE-01", "title": "S1", "objective": "S1", "depends_on": [], "done_criteria": "S1 ok", "model": "helium"},
                {"id": "EPIC-REUSE-02", "title": "S2", "objective": "S2", "depends_on": ["EPIC-REUSE-01"], "done_criteria": "S2 ok", "model": "helium"},
            ],
        }
        materialize_epic_plan(self.store, "EPIC-REUSE", plan)
        mdoc = read_missions(self.root / "missions.json")
        m1 = next(m for m in mdoc["missions"] if m["id"] == "EPIC-REUSE-01")
        m2 = next(m for m in mdoc["missions"] if m["id"] == "EPIC-REUSE-02")
        self.assertEqual(m1["model"], "neon")
        self.assertEqual(m2["model"], "neon")
        self.assertEqual(single_session_dispatch_opts(m1, "EPIC-REUSE-01"), (True, "Epic EPIC-REUSE (single-session)"))
        self.assertEqual(single_session_dispatch_opts(m2, "EPIC-REUSE-02"), (True, "Epic EPIC-REUSE (single-session)"))


if __name__ == "__main__":
    unittest.main()
