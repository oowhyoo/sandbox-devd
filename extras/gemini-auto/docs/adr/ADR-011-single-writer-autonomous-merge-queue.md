---
id: ADR-011
applies_to: ["task/merge_queue.py", "task/integrator.py", "task/primary_commit.py", "task/epic_gate.py", "task/patrol.py", "task/mission.py"]
status: accepted
---

# Single-Writer Autonomous Merge Queue

Previously, branch integration in `gemini-auto` (Norn) executed as an inline synchronous side-effect of verification (`mission done` / L2 Critic). Any failure dropped the mission into a dead-letter `NEEDS_MERGE` state, while `patrol` only retried a narrow whitelist of failure reasons (such as `primary_checkout_dirty`). Every new failure mode (`ephemeral_worktree_failed`, primary harness gate failures, unexpected git/environment friction) stranded verified work until a new ad-hoc patch was added. Meanwhile, multiple roles (Epic initializers, primary checkouts, ephemeral integrators) competed to check out the same target branch (`main` / `epic/*`).

We replace inline best-effort merging and reason-whitelisted retries with a first-class **Single-Writer Autonomous Merge Queue** (`task/merge_queue.py`) that owns every verified branch from queue entry to final commit on its target branch.

## Rules

- MUST: Treat branch integration as an active pipeline stage (`READY_TO_MERGE`) owned end-to-end by `MergeQueueController`, serialized per `(repo_root, target_branch)` under a file lock. Legacy `NEEDS_MERGE` records in `missions.json` MUST be transparently consumed by the same controller with zero manual migration.
- MUST: Process every queued item through a 3-tier capability funnel without failure-reason whitelists:
  - **Tier 0 (Deterministic 0-token)**: Clean-worktree reuse or ephemeral integration (`fast-forward` / `cherry-pick` + repo gates + safe primary-checkout commit + verification-side-effect cleanup).
  - **Tier 1 (Autonomous `merge_agent`)**: Any non-redline Tier 0 failure (merge conflict, primary gate failure, worktree/git anomaly, or previously unseen error) dispatches a single-flight `merge_agent` session scoped to `(repo, source_branch, target_branch, failure_stderr)` with bounded retries (`max_merge_attempts = 2`) and fingerprint cooldown.
  - **Tier 2 (Bounded Escalation)**: Escalate to `PARKED_NEEDS_DECISION` ONLY on hard security/authority redlines (secrets, unapproved protected harness files, destructive history ops) or after Tier 1 exhausts `max_merge_attempts`.
- MUST: Enforce single-writer target-branch hygiene: Epic initializers MUST release their `epic/<id>` worktree upon transitioning to `RUNNING`, and workers MUST only mutate `mission/*` branches.
- MUST NOT: Introduce new failure-reason whitelists in `patrol.py` or `primary_commit.py` to decide whether a queued merge is retried; every `READY_TO_MERGE` / legacy `NEEDS_MERGE` item MUST remain actively drained on every supervision tick until it reaches `DONE` or `PARKED_NEEDS_DECISION`.
- MUST NOT: Bypass pre-commit hooks (`--no-verify`), commit secrets, or silently discard verified mission commits on merge friction.

## Verify

```bash
python3 ops/harnesscheck.py
python3 -m unittest discover -s tests -p "test_merge_queue*.py"
```
