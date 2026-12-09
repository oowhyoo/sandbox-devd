# `gswarm` Multi-Agent Orchestration Reference

`gswarm` coordinates parallel Gemini Web Task-mode **Worker Lease** tabs inside the `gemini-auto` container against isolated host **Task Worktree** branches without stealing desktop focus or pushing to Git remotes.

## 1. Difficulty Profiles (Task Mode)

- `simple` -> `4 Hydrogen` (`56fdd199312815e2`): Mechanical renames, docs sync, boilerplate scaffolds.
- `standard` -> `4 Neon` (`797f3d0293f288ad`): Standard feature slices, module refactors, unit/E2E tests.
- `hard` -> `4 Carbon` (`95a4c0abcba24364`): Complex state machines, subtle bug diagnosis, targeted repair escalation.

## 2. Standard Hub Session Workflow

```bash
# 1. Snapshot repository baseline (automatically captures uncommitted tracked edits)
gswarm init --repo ~/projects/my-repo --run-id run_feat1 --parent-title "Feature One"

# 2. Write plan.json (up to N tasks; >5 tasks queue automatically across 5 lease slots)
cat > /tmp/plan_feat1.json << 'EOF'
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
EOF

# 3. Dispatch waves and wait for settlement
devctl -w 'gswarm run --run run_feat1 --plan /tmp/plan_feat1.json'

# 4. Steer mid-flight or escalate a failing task unit in-place to 4 Carbon
devctl -w 'gswarm steer --run run_feat1 --task t1-store --difficulty hard --message "Fix race in Close() and re-run go test -race"'

# 5. All-green integration into local target branch (never runs git push)
devctl -w 'gswarm integrate --run run_feat1 --verify-cmd "go test -race ./..."'

# 6. If integrate reports CONFLICT, resolve conflicted files in integration_worktree, then finalize:
devctl -w 'gswarm finalize --run run_feat1 --verify-cmd "go test -race ./..."'
```

## 3. Naming, Skill Wake-Up & Window Scheduling

- **Async Cloud Naming:** Passing `--parent-title` to `gswarm init` asynchronously renames each worker's cloud chat to `[sub:<Model>] <ParentTask> · <SubTask>` (max 120 chars; updated to `[sub:Carbon]` on `steer --difficulty hard`) without blocking dispatch.
- **Standard Skill Wake-Up:** Each task in `plan.json` supports an optional `"skills"` list (default `["devctl"]`). `gswarm` prepends space-joined `@<skill>` tokens on a single line at the start of the worker pointer prompt to avoid editor newline truncation.
- **Additive Window Slots & Native Signals:** Up to 5 concurrent `LEASED` worker tabs run strictly additive on top of 8 `HUB`/`PASSIVE` monitoring windows (never deducting from passive capacity). Archived `[sub:` and `[Swarm]` cloud chats are kept in history without evicting passive user tabs, and tab scheduling relies on Gemini's native sidebar status icons (`flag` / `progress_activity`) rather than periodic HUB reloads.
