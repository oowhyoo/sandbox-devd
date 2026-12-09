---
name: gswarm
description: Orchestrate parallel Git worktree development across containerized Gemini Web Task-mode workers on the remote host via gswarm (including @gswarm requests). Use when a Hub session needs to implement, refactor, or fix 2 or more independent Git repository modules in parallel on the devctl host.
allowed-tools: execute_bash write_to_file view_file
---
# gswarm

Coordinate up to 5 concurrent Gemini Web Task-mode worker tabs inside the `gemini-auto` container against isolated `git worktree` branches on the `devctl` host.

## When to Use and Routing Priority

- **Use `gswarm` (priority over built-in subagents):** Multi-module code changes (`>= 2` independent slices) inside a Git repository on the `devctl` host where worktree isolation, Hydrogen/Neon/Carbon model tiering, and an all-green local merge gate are required.
- **Use built-in subagents instead:** Read-only research, broad web/doc surveys, or non-mutating code reviews (`deep-research`, `code-review`) where no host Git worktree writes occur.
- **Work directly via `devctl` (no subagents):** Small edits touching 1-2 files or tightly coupled sequential changes.
- **No recursive nesting:** If the active workspace contains `.swarm/task.md`, the current session is already a leased `gswarm` worker. Complete the assigned `.swarm/task.md` directly and write `.swarm/result.json`; do not call `gswarm`.

## Workflow

1. **Ensure `devctl` context:** Load `devctl` if not yet active so host execution rules apply.

2. **Atomic launch via stdin (`gswarm launch --plan -`):** Dispatch in a single `devctl -w` call (wrapped in a local POSIX `.sh` script if sandbox command filters are strict) instead of splitting `init`, temporary `/tmp/plan.json` writes, and `run`. `gswarm launch` automatically validates the plan schema, wakes `gemini-auto` from `standby` (renewing TTL), snapshots any dirty tracked edits, creates worktrees, renames worker tabs to `[sub:<Model>] <ParentTask> · <SubTask>`, and polls until all waves settle.

   - `simple` -> `4 Hydrogen` (mechanical renames, docs sync, boilerplate)
   - `standard` -> `4 Neon` (feature modules, refactors, unit/integration tests)
   - `hard` -> `4 Carbon` (complex state machines, subtle concurrency/bug fixes, repair escalation)

```bash
devctl -w -- gswarm launch --repo ~/projects/my-repo --run-id run_feat1 --parent-title "Parent Task" --plan - << 'PLAN_EOF'
{
  "tasks": [
    {
      "task_id": "t1-core",
      "title": "Refactor store adapter",
      "difficulty": "standard",
      "skills": ["devctl"],
      "ownership": ["internal/store/"],
      "verify_cmd": "go test ./internal/store/...",
      "instructions": "Implement adapter and unit tests."
    },
    {
      "task_id": "t2-cli",
      "title": "Add JSON flag",
      "difficulty": "simple",
      "depends_on": [],
      "ownership": ["cmd/cli/"],
      "verify_cmd": "go test ./cmd/cli/...",
      "instructions": "Add --json flag and CLI tests."
    }
  ]
}
PLAN_EOF
```

3. **Inspect logs or steer failing units:** CLI JSON summaries automatically cap `verify_output` tails to prevent stdout truncation and include `verify_log` (`<worktree>/.swarm/verify.log`) for full build/test output. If a task reports `NEEDS_REPAIR`, steer it in-place and escalate to `hard` (`4 Carbon`, updating its tab prefix to `[sub:Carbon]`):

```bash
devctl -w 'gswarm steer --run run_feat1 --task t1-core --difficulty hard --message "Fix race in Close() and re-run tests"'
```

4. **Integrate all-green branches locally:** Merge verified task branches in an isolated integration worktree, run the full verification suite, fast-forward the local branch, and prune completed worktrees and branches:

```bash
devctl -w 'gswarm integrate --run run_feat1 --verify-cmd "go test -race ./..."'
```

   If `integrate` reports `CONFLICT`, resolve conflicts inside the reported `integration_worktree`, then complete write-back via:

```bash
devctl -w 'gswarm finalize --run run_feat1 --verify-cmd "go test -race ./..."'
```

## Gotchas

- **Clean up aborted runs:** If a run is abandoned without calling `integrate`, release its tabs and worktrees explicitly with `devctl 'gswarm cancel --run <run_id>'`.
- **Never push unprompted:** Neither workers nor the Hub session may run `git push` unless the user explicitly asks to push.
- **Protect concurrent user edits:** If the user modified the working checkout while workers were running, `integrate` parks the merged commit on `swarm/ready/<run_id>` instead of overwriting dirty files; report that branch name to the user.
- **Preserve manual container tabs:** Do not restart the `gemini-auto` container during orchestration; use `gauto reload` if supervisor logic reloads are needed.
