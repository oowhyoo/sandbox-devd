import dataclasses
import json
import os
import pathlib
import secrets
import subprocess
import time
from typing import Optional

from account_ctx import resolve_account
from swarm.git_ops import (
    SwarmGitError,
    auto_commit_stray_edits,
    compute_tracked_status_digest,
    create_task_worktree,
    ensure_git_repo,
    prune_worktree,
    snapshot_dirty_baseline,
)
from swarm.lease_client import UnixLeaseClient
from swarm.preflight import (
    RESPONSE_HEAD_LINES,
    RESPONSE_TAIL_LINES,
    VERIFY_HEAD_LINES,
    VERIFY_TAIL_LINES,
    atomic_write_json,
    discard_empty_run,
    ensure_supervisor_awake,
    format_task_summary,
    middle_out_lines,
    prune_stale_empty_runs,
    validate_tasks_schema,
)

MAX_CONCURRENT_LEASES = 5
MODEL_DISPLAY_NAMES = {"simple": "Hydrogen", "standard": "Neon", "hard": "Carbon"}


def format_worker_title(difficulty: str, parent_title: str, task_title: str) -> str:
    model = MODEL_DISPLAY_NAMES.get((difficulty or "standard").lower(), "Neon")
    parent = (parent_title or "").strip()
    sub = (task_title or "").strip()
    body = f"{parent} · {sub}" if (parent and sub and parent != sub) else (sub or parent or "task")
    return f"[sub:{model}] {body}"[:120]


def _task_worker_title(manifest: dict, task: dict) -> str:
    parent = manifest.get("parent_title") or manifest.get("repo_name") or ""
    return format_worker_title(task.get("difficulty") or "standard", parent, task.get("title") or task["task_id"])


@dataclasses.dataclass
class LaunchRequest:
    repo_path: pathlib.Path
    tasks_list: list
    run_id: str = ""
    parent_title: str = ""
    poll_interval: float = 1.0


@dataclasses.dataclass
class SteerRequest:
    run_id: str
    task_id: str
    message: str
    difficulty: str = ""
    interrupt: bool = False
    wait: bool = True
    poll_interval: float = 1.0


def render_task_brief(task: dict, repo_name: str, wt_dir: pathlib.Path) -> str:
    ownership = ", ".join(task.get("ownership") or ["(repository-wide as needed)"])
    verify_cmd = task.get("verify_cmd") or "(none specified)"
    return (
        f"# Swarm Task: `{task['task_id']}` — {task.get('title', task['task_id'])}\n\n"
        f"- **Repository:** `{repo_name}`\n"
        f"- **Isolated Task Worktree:** `{wt_dir}`\n"
        f"- **Branch:** `{task['branch']}`\n"
        f"- **Advisory Ownership Scope:** `{ownership}`\n"
        f"- **Verification Command:** `{verify_cmd}`\n\n"
        "## Execution Rules\n"
        f"1. Run all host commands inside `{wt_dir}` via `devctl -C {wt_dir} ...`.\n"
        "2. Keep any local sandbox scratch files strictly inside your current `/working_dir` (never write shared `~` staging folders).\n"
        "3. Commit your completed changes to the current worktree branch; NEVER run `git push` or modify the main checkout.\n"
        f"4. Write final JSON status to `{wt_dir}/.swarm/result.json`: "
        '`{"status": "done", "summary": "<changed files, key decisions, and verify outcome>", "commit": "<sha>"}` (or `"status": "blocked"` with reason).\n\n'
        "## Task Instructions\n\n"
        f"{task.get('instructions', '').strip()}\n"
    )


def build_pointer_prompt(repo_name: str, task: dict, wt_dir: pathlib.Path) -> str:
    skills = task.get("skills") or ["devctl"]
    skill_tags = " ".join(f"@{str(s).lstrip('@')}" for s in skills if str(s).strip())
    return (
        f"{skill_tags} 请立即执行工作区 {wt_dir}（分支 {task['branch']}）的任务："
        f"先读取 {wt_dir}/.swarm/task.md，按要求完成开发、本地验证并 git commit（禁止 git push），"
        f"最后将结果 JSON 写入 {wt_dir}/.swarm/result.json。"
    )


def _resolve_orchestrator_paths(
    state_root: Optional[pathlib.Path],
    sock_path: Optional[pathlib.Path],
    account: Optional[str],
) -> tuple:
    env_state = os.environ.get("GSWARM_STATE_DIR", "").strip()
    env_sock = os.environ.get("GSWARM_SOCK", "").strip()
    eff_state = (
        pathlib.Path(state_root).expanduser()
        if state_root
        else (pathlib.Path(env_state).expanduser() if env_state else None)
    )
    eff_sock = (
        pathlib.Path(sock_path).expanduser()
        if sock_path
        else (pathlib.Path(env_sock).expanduser() if env_sock else None)
    )
    if eff_state is None or (account and eff_sock is None):
        ctx = resolve_account(explicit=account or None)
        eff_state = eff_state or ctx.account_dir
        eff_sock = eff_sock or ctx.sock_path
    elif eff_sock is None:
        eff_sock = eff_state / "state" / "supervisor.sock"
    return eff_state.resolve(), eff_sock.resolve()


class SwarmOrchestrator:
    def __init__(
        self,
        state_root: Optional[pathlib.Path] = None,
        sock_path: Optional[pathlib.Path] = None,
        account: Optional[str] = None,
    ):
        self.state_root, self.sock_path = _resolve_orchestrator_paths(state_root, sock_path, account)
        self.client = UnixLeaseClient(self.sock_path)

    def run_dir(self, run_id: str) -> pathlib.Path:
        return self.state_root / "swarms" / run_id

    def manifest_path(self, run_id: str) -> pathlib.Path:
        return self.run_dir(run_id) / "manifest.json"

    def load_manifest(self, run_id: str) -> dict:
        mp = self.manifest_path(run_id)
        if not mp.exists():
            raise SwarmGitError("ERR_RUN_NOT_FOUND", f"unknown swarm run: {run_id}", exit_code=2)
        return json.loads(mp.read_text(encoding="utf-8"))

    def save_manifest(self, manifest: dict) -> None:
        manifest["updated_at"] = round(time.time(), 2)
        atomic_write_json(self.manifest_path(manifest["run_id"]), manifest)

    def init_run(self, repo_path: pathlib.Path, run_id: str = "", parent_title: str = "") -> dict:
        repo = ensure_git_repo(repo_path)
        ensure_supervisor_awake(self.state_root, self.client, require_online=False)
        prune_stale_empty_runs(self.state_root / "swarms")
        rid = (run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}").strip()
        if self.manifest_path(rid).exists():
            raise SwarmGitError("ERR_RUN_EXISTS", f"swarm run already exists: {rid}", exit_code=2)
        snap = snapshot_dirty_baseline(repo, rid)
        manifest = {
            "run_id": rid,
            "repo": str(repo),
            "repo_name": repo.name,
            "parent_title": (parent_title or repo.name).strip(),
            "target_branch": snap["target_branch"],
            "orig_head_sha": snap["orig_head_sha"],
            "baseline_sha": snap["baseline_sha"],
            "has_dirty_baseline": snap["has_dirty_baseline"],
            "pre_status_digest": compute_tracked_status_digest(repo),
            "state": "INITIALIZED",
            "created_at": round(time.time(), 2),
            "tasks": {},
            "task_order": [],
        }
        self.save_manifest(manifest)
        return manifest

    def launch_run(self, req: LaunchRequest) -> dict:
        validate_tasks_schema(req.tasks_list)
        repo = ensure_git_repo(req.repo_path)
        ensure_supervisor_awake(self.state_root, self.client, require_online=True)
        manifest = self.init_run(repo, run_id=req.run_id, parent_title=req.parent_title)
        rid = manifest["run_id"]
        try:
            self.register_tasks(rid, req.tasks_list)
        except Exception:
            discard_empty_run(manifest, self.run_dir(rid))
            raise
        return self.run_waves(rid, poll_interval=req.poll_interval)

    def _prepare_task_entry(self, manifest: dict, raw: dict) -> dict:
        tid = str(raw["task_id"]).strip()
        run_id = manifest["run_id"]
        repo = pathlib.Path(manifest["repo"])
        wt_dir = self.run_dir(run_id) / "wt" / tid
        branch = f"swarm/{run_id}/{tid}"
        create_task_worktree(repo, wt_dir, branch, manifest["baseline_sha"])
        entry = {
            "task_id": tid,
            "title": raw.get("title") or tid,
            "difficulty": (raw.get("difficulty") or "standard").lower(),
            "depends_on": list(raw.get("depends_on") or []),
            "ownership": list(raw.get("ownership") or []),
            "skills": list(raw.get("skills") or ["devctl"]),
            "verify_cmd": raw.get("verify_cmd") or "",
            "instructions": raw.get("instructions") or "",
            "worktree": str(wt_dir),
            "branch": branch,
            "status": "QUEUED",
            "lease_id": "",
            "chat_url": "",
            "commit_sha": "",
            "summary": "",
            "latest_response": "",
            "verify_output": "",
            "verify_log": "",
        }
        swarm_meta = wt_dir / ".swarm"
        swarm_meta.mkdir(parents=True, exist_ok=True)
        (swarm_meta / "task.md").write_text(render_task_brief(entry, manifest["repo_name"], wt_dir), encoding="utf-8")
        return entry

    def register_tasks(self, run_id: str, tasks_list: list) -> dict:
        manifest = self.load_manifest(run_id)
        validate_tasks_schema(tasks_list, existing_ids=set(manifest["tasks"]))
        for item in tasks_list:
            tid = str(item["task_id"]).strip()
            manifest["tasks"][tid] = self._prepare_task_entry(manifest, item)
            manifest["task_order"].append(tid)
        self.save_manifest(manifest)
        return manifest

    def _persist_response_artifact(self, task: dict, text: str) -> str:
        raw = (text or "").strip()
        if not raw:
            task["response_log"] = ""
            return ""
        rpath = pathlib.Path(task["worktree"]) / ".swarm" / "last_response.txt"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(raw + "\n", encoding="utf-8")
        task["response_log"] = str(rpath)
        return middle_out_lines(raw, RESPONSE_HEAD_LINES, RESPONSE_TAIL_LINES, str(rpath))

    def _run_task_verify(self, task: dict) -> tuple:
        cmd = (task.get("verify_cmd") or "").strip()
        if not cmd:
            return True, ""
        proc = subprocess.run(cmd, shell=True, cwd=task["worktree"], capture_output=True, text=True)
        full_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        log_path = pathlib.Path(task["worktree"]) / ".swarm" / "verify.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(full_out + ("\n" if full_out else ""), encoding="utf-8")
        task["verify_log"] = str(log_path)
        task["verify_lines"] = len(full_out.splitlines()) if full_out else 0
        preview = middle_out_lines(full_out, VERIFY_HEAD_LINES, VERIFY_TAIL_LINES, str(log_path))
        return proc.returncode == 0, preview

    def _evaluate_completed_turn(self, task: dict, lease_doc: dict) -> None:
        wt_dir = pathlib.Path(task["worktree"])
        raw_resp = lease_doc.get("latest_response") or ""
        task["latest_response"] = self._persist_response_artifact(task, raw_resp)
        res_file = wt_dir / ".swarm" / "result.json"
        if not res_file.exists():
            task["status"] = "NEEDS_REPAIR"
            task["verify_output"] = "missing .swarm/result.json after turn completion"
            return
        try:
            res_doc = json.loads(res_file.read_text(encoding="utf-8"))
        except Exception as exc:
            task["status"] = "NEEDS_REPAIR"
            task["verify_output"] = f"invalid .swarm/result.json: {exc}"
            return
        task["summary"] = str(res_doc.get("summary") or "")
        if res_doc.get("status") != "done":
            task["status"] = "NEEDS_REPAIR"
            task["verify_output"] = f"worker reported status={res_doc.get('status')}: {task['summary']}"
            return
        head_sha = auto_commit_stray_edits(wt_dir, task["task_id"])
        ok, out = self._run_task_verify(task)
        task["commit_sha"] = head_sha
        task["verify_output"] = out
        if not ok:
            task["status"] = "NEEDS_REPAIR"
            return
        task["status"] = "VERIFIED"
        if task.get("lease_id"):
            self.client.release_lease(task["lease_id"])
            task["lease_id"] = ""

    def _can_early_settle(self, task: dict, lease: dict) -> bool:
        if lease.get("status") not in ("RUNNING", "SETTLING"):
            return False
        if lease.get("is_generating") is not False or lease.get("has_pending_card"):
            return False
        if int(lease.get("active_streams") or 0) > 0:
            return False
        res_file = pathlib.Path(task["worktree"]) / ".swarm" / "result.json"
        if not res_file.is_file():
            return False
        try:
            doc = json.loads(res_file.read_text(encoding="utf-8"))
            return isinstance(doc, dict) and doc.get("status") in ("done", "blocked")
        except Exception:
            return False

    def _poll_single_task(self, task: dict) -> Optional[str]:
        code, doc = self.client.get_lease(task["lease_id"])
        if code == 503:
            err_code = doc.get("error", {}).get("code", "ERR_SUPERVISOR_UNAVAILABLE")
            task["status"] = "HALTED"
            return err_code
        if code == 404:
            task["lease_id"], task["status"] = "", "NEEDS_REPAIR"
            task["verify_output"] = "worker lease tab closed unexpectedly"
            return None
        lease = doc.get("lease") or {}
        lstatus = lease.get("status", "")
        if lstatus in ("AUTH_REQUIRED", "CAPTCHA_HALT"):
            task["status"] = "HALTED"
            return lstatus
        if lstatus == "TAB_CLOSED":
            task["lease_id"], task["status"] = "", "NEEDS_REPAIR"
        elif lstatus == "TURN_COMPLETED" or self._can_early_settle(task, lease):
            self._evaluate_completed_turn(task, lease)
        return None

    def _poll_running_tasks(self, manifest: dict) -> Optional[str]:
        halt_reason = None
        for tid in manifest["task_order"]:
            task = manifest["tasks"][tid]
            if task["status"] != "RUNNING":
                continue
            reason = self._poll_single_task(task)
            if reason:
                halt_reason = reason
        return halt_reason

    def _deps_satisfied(self, manifest: dict, task: dict) -> bool:
        for dep in task.get("depends_on") or []:
            dep_task = manifest["tasks"].get(dep)
            if not dep_task or dep_task["status"] != "VERIFIED":
                return False
        return True

    def _launch_single_task(self, manifest: dict, task: dict) -> tuple:
        wt_dir = pathlib.Path(task["worktree"])
        res_file = wt_dir / ".swarm" / "result.json"
        if res_file.exists():
            res_file.unlink()
        prompt = build_pointer_prompt(manifest["repo_name"], task, wt_dir)
        code, doc = self.client.create_lease(task["difficulty"], prompt, title=_task_worker_title(manifest, task))
        if code == 201 and doc.get("ok"):
            task["status"], task["lease_id"], task["chat_url"] = "RUNNING", doc["lease_id"], doc.get("chat_url", "")
            return "launched", None
        if code == 429:
            return "capacity", None
        task["status"] = "HALTED"
        return "halt", doc.get("error", {}).get("code", f"HTTP_{code}")

    def _launch_ready_tasks(self, manifest: dict) -> Optional[str]:
        running_cnt = sum(1 for t in manifest["tasks"].values() if t["status"] == "RUNNING")
        for tid in manifest["task_order"]:
            if running_cnt >= MAX_CONCURRENT_LEASES:
                break
            task = manifest["tasks"][tid]
            if task["status"] != "QUEUED" or not self._deps_satisfied(manifest, task):
                continue
            outcome, err = self._launch_single_task(manifest, task)
            if outcome == "launched":
                running_cnt += 1
            elif outcome == "capacity":
                break
            else:
                return err
        return None

    def _has_active_work(self, manifest: dict) -> bool:
        tasks = manifest["tasks"].values()
        if any(t["status"] == "RUNNING" for t in tasks):
            return True
        return any(t["status"] == "QUEUED" and self._deps_satisfied(manifest, t) for t in tasks)

    def run_waves(self, run_id: str, tasks_list: Optional[list] = None, poll_interval: float = 1.0) -> dict:
        ensure_supervisor_awake(self.state_root, self.client, require_online=True)
        if tasks_list is not None:
            self.register_tasks(run_id, tasks_list)
        manifest = self.load_manifest(run_id)
        if not manifest["tasks"]:
            raise SwarmGitError("ERR_EMPTY_PLAN", f"run {run_id} has no registered tasks; pass --plan", exit_code=2)
        manifest["state"] = "RUNNING"
        self.save_manifest(manifest)
        while True:
            halt = self._poll_running_tasks(manifest) or self._launch_ready_tasks(manifest)
            self.save_manifest(manifest)
            if halt:
                manifest["state"] = f"HALTED:{halt}"
                self.save_manifest(manifest)
                return self.summarize(manifest)
            if not self._has_active_work(manifest):
                break
            time.sleep(max(0.02, poll_interval))
        all_green = all(t["status"] in ("VERIFIED", "CANCELED") for t in manifest["tasks"].values())
        manifest["state"] = "ALL_VERIFIED" if all_green else "NEEDS_ATTENTION"
        self.save_manifest(manifest)
        return self.summarize(manifest)

    def _send_or_respawn_steer(self, manifest: dict, task: dict, prompt: str, req: SteerRequest) -> None:
        if req.difficulty:
            task["difficulty"] = req.difficulty.lower()
        if task.get("lease_id"):
            wtitle = _task_worker_title(manifest, task) if req.difficulty else ""
            code, doc = self.client.send_turn(task["lease_id"], prompt, difficulty=req.difficulty or None, interrupt=req.interrupt, title=wtitle)
            if code == 200 and doc.get("ok"):
                task["status"] = "RUNNING"
                return
            if code != 404:
                raise SwarmGitError(doc.get("error", {}).get("code", "ERR_STEER_FAILED"), str(doc))
        wtitle = _task_worker_title(manifest, task)
        code, doc = self.client.create_lease(task["difficulty"], prompt, title=wtitle)
        if code != 201 or not doc.get("ok"):
            raise SwarmGitError(doc.get("error", {}).get("code", "ERR_RESPAWN_FAILED"), str(doc))
        task["lease_id"], task["chat_url"], task["status"] = doc["lease_id"], doc.get("chat_url", ""), "RUNNING"

    def steer_task(self, req: SteerRequest) -> dict:
        manifest = self.load_manifest(req.run_id)
        task = manifest["tasks"].get(req.task_id)
        if not task:
            raise SwarmGitError("ERR_TASK_NOT_FOUND", f"unknown task_id: {req.task_id}", exit_code=2)
        ensure_supervisor_awake(self.state_root, self.client, require_online=True)
        wt_dir = pathlib.Path(task["worktree"])
        task_md = wt_dir / ".swarm" / "task.md"
        prev = task_md.read_text(encoding="utf-8") if task_md.exists() else ""
        task_md.write_text(f"{prev}\n## Hub Steering Addendum\n\n{req.message.strip()}\n", encoding="utf-8")
        res_file = wt_dir / ".swarm" / "result.json"
        if res_file.exists():
            res_file.unlink()
        steer_prompt = (
            f"[Swarm:{manifest['repo_name']}/{req.task_id}] 中枢调整指令：{req.message.strip()} — "
            f"请结合 {wt_dir}/.swarm/task.md 最新补充完成修改、验证与本地 git commit，并重写 {wt_dir}/.swarm/result.json。"
        )
        self._send_or_respawn_steer(manifest, task, steer_prompt, req)
        self.save_manifest(manifest)
        if not req.wait:
            return self.summarize(manifest)
        return self.run_waves(req.run_id, poll_interval=req.poll_interval)

    def cancel(self, run_id: str, task_id: str = "") -> dict:
        manifest = self.load_manifest(run_id)
        if not task_id and not manifest["tasks"]:
            discard_empty_run(manifest, self.run_dir(run_id))
            manifest["state"] = "CANCELED"
            return self.summarize(manifest)
        repo = pathlib.Path(manifest["repo"])
        targets = [task_id] if task_id else list(manifest["task_order"])
        for tid in targets:
            task = manifest["tasks"].get(tid)
            if not task or task["status"] == "CANCELED":
                continue
            if task.get("lease_id"):
                self.client.release_lease(task["lease_id"])
                task["lease_id"] = ""
            if not task_id or task["status"] != "VERIFIED":
                prune_worktree(repo, pathlib.Path(task["worktree"]), task["branch"], delete_branch=True)
                task["status"] = "CANCELED"
        if not task_id:
            manifest["state"] = "CANCELED"
        self.save_manifest(manifest)
        return self.summarize(manifest)

    def summarize(self, manifest: dict) -> dict:
        counts = {}
        for t in manifest["tasks"].values():
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        return {
            "ok": True,
            "run_id": manifest["run_id"],
            "repo": manifest["repo"],
            "state": manifest["state"],
            "target_branch": manifest["target_branch"],
            "orig_head_sha": manifest["orig_head_sha"],
            "baseline_sha": manifest["baseline_sha"],
            "has_dirty_baseline": manifest["has_dirty_baseline"],
            "counts": counts,
            "tasks": [format_task_summary(manifest["tasks"][tid]) for tid in manifest["task_order"]],
        }
