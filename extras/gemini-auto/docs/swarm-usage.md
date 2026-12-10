# `gswarm` Multi-Agent Orchestration Reference

`gswarm` coordinates parallel Gemini Web Task-mode **Worker Lease** tabs inside the `gemini-auto` container against isolated host **Task Worktree** branches without stealing desktop focus or pushing to Git remotes.

## 1. Difficulty Profiles (Task Mode)

- `simple` -> `4 Hydrogen` (`56fdd199312815e2`): Mechanical renames, docs sync, boilerplate scaffolds.
- `standard` -> `4 Neon` (`797f3d0293f288ad`): Standard feature slices, module refactors, unit/E2E tests.
- `hard` -> `4 Carbon` (`95a4c0abcba24364`): Complex state machines, subtle bug diagnosis, targeted repair escalation.

## 2. Standard Single-Step Hub Workflow (`gswarm launch --plan -`)

```bash
# 1. Atomically preflight/wake gauto, snapshot dirty baseline, create worktrees, and run waves
devctl -w -- gswarm launch --repo ~/projects/my-repo --run-id run_feat1 --parent-title "Feature One" --plan - << 'PLAN_EOF'
{
  "tasks": [
    {
      "task_id": "t1-store",
      "title": "Refactor store adapter",
      "difficulty": "standard",
      "skills": ["devctl"],
      "ownership": ["internal/store/"],
      "verify_cmd": "go test ./internal/store/...",
      "instructions": "Implement store adapter and unit tests."
    },
    {
      "task_id": "t2-cli",
      "title": "Update CLI flags",
      "difficulty": "simple",
      "depends_on": [],
      "ownership": ["cmd/cli/"],
      "verify_cmd": "go test ./cmd/cli/...",
      "instructions": "Add --json output flag."
    }
  ]
}
PLAN_EOF

# 2. Steer mid-flight or escalate a failing task unit in-place to 4 Carbon
devctl -w 'gswarm steer --run run_feat1 --task t1-store --difficulty hard --message "Fix race in Close() and re-run go test -race"'

# 3. All-green integration into local target branch (never runs git push)
devctl -w 'gswarm integrate --run run_feat1 --verify-cmd "go test -race ./..."'

# 4. If integrate reports CONFLICT, resolve conflicted files in integration_worktree, then finalize:
devctl -w 'gswarm finalize --run run_feat1 --verify-cmd "go test -race ./..."'
```

## 3. Reliability Guarantees, Naming & Window Scheduling

- **Atomic Preflight & Standby Auto-Wake:** `gswarm launch` validates plan schema and wakes `gemini-auto` (`POST /v1/wake` + `control.json` TTL renewal) *before* creating any snapshot or `manifest.json` (rolling back on preflight error and auto-pruning stale `>30m` empty `INITIALIZED` shells).
- **Artifact Offloading & Line-Boundary Middle-Out:** CLI JSON summaries return only the 8 core report fields (`task_id`, `title`, `status`, `difficulty`, `branch`, `commit_sha`, `summary`, `chat_url`) for `VERIFIED`/`QUEUED`/`CANCELED` tasks. On `NEEDS_REPAIR`/`HALTED`, full logs persist to `<worktree>/.swarm/verify.log` and `<worktree>/.swarm/last_response.txt`, and previews use line-boundary Middle-Out (20 head + 25 tail lines for `verify_output`; 10 head + 15 tail lines for `latest_response`) with omitted line counts and file paths.
- **Async Cloud Naming & Skill Wake-Up:** `--parent-title` asynchronously renames each worker chat to `[sub:<Model>] <ParentTask> · <SubTask>` (max 120 chars; updated to `[sub:Carbon]` on `steer --difficulty hard`). Optional `"skills"` (default `["devctl"]`) prepends single-line `@<skill>` tokens to the worker pointer prompt.
- **Additive Window Slots & Native Signals:** Up to 5 concurrent `LEASED` worker tabs run strictly additive on top of 8 `HUB`/`PASSIVE` monitoring windows without periodic HUB reloads.
