# Norn Long-Horizon Epic Harness Design Spec

> **Status:** Phase 1 Design & Contract (`NORN-02`) | **Date:** 2026-12-27  
> **Inspired By:** Anthropic's *Effective Harnesses for Long-Running Agents* (Initializer + stateless short-lived Coding Workers + structured feature DAG + progress ledger)  
> **Primary Codebase Anchors:** `task/dag_kernel.py`, `task/mission.py`, `task/patrol.py`, `task/dispatcher.py`, `task/integrator.py`, `task/repo_guard.py`, `swarm/git_ops.py`, `task/epic.py`

## 1. Problem & Architectural Motivation

Norn's `ADR-009` control plane already provides a zero-LLM deterministic **DAG Kernel** (`task/dag_kernel.py`), event-driven dispatching (`task/dispatcher.py`), isolated Git worktrees (`task/repo_guard.py`, `swarm/git_ops.py`), and post-verification integration (`task/integrator.py`). However, multi-day or multi-module goals ("Epics") still suffer from three structural gaps:

1. **Unstructured decomposition:** Large goals rely on ad-hoc manual `gtask mission add` sequences or an unconstrained `needs_decomposition` wake without a durable Epic record, spec contract, or mandatory machine-verifiable `done_criteria`.
2. **No shared integration branch:** Isolated `mission/<id>` worktrees currently integrate directly into the user's primary branch (`task/integrator.py`), which risks landing partial multi-step features on `main` before end-to-end verification.
3. **Cold worker handoff:** Short-lived, stateless Coding Workers receive their single mission card and Top-3 playbooks, but have no structured Epic-level progress ledger (`progress.md`) summarizing prior completed waves, architectural decisions, and remaining milestones.

The **Epic Harness** closes these gaps by layering a minimal, deterministic **Epic** abstraction above `missions.json` without replacing the DAG Kernel or weakening any existing safety invariant.

## 2. Epic State Machine

Every Epic persisted in `~/.local/share/gemini-auto/epics.json` moves through a strict 5-state machine:

```
PLANNING ──▶ RUNNING ──▶ FINAL_VERIFY ──▶ DONE
   │            │ ▲           │
   │            │ └───────────┘ (verification regression -> follow-up child mission)
   ▼            ▼             ▼
 PARKED ◀───────┴─────────────┘ (human decision, unrecoverable conflict, or pause)
   │
   └──▶ PLANNING | RUNNING (explicit human/operator resume)
```

| State | Meaning & Active Actors | Allowed Next States | Exit Guard |
| :--- | :--- | :--- | :--- |
| `PLANNING` | Epic registered; read-only **Initializer** (`role: "epic:initializer"`) inspects repo, writes spec + initial `progress.md`, and emits bounded child DAG. | `RUNNING`, `PARKED` | Materialized DAG passes `validate_dag()` + `topological_order()`, every child has non-empty `done_criteria`, and child cards are persisted in `missions.json`. |
| `RUNNING` | **DAG Kernel** + **Event-Driven Dispatcher** execute ready child waves in isolated worktrees off `epic/<id>`; L2 Critic verifies and wave-merges each child into `epic/<id>`. | `FINAL_VERIFY`, `PARKED`, `PLANNING` | All `child_mission_ids` reach `DONE` (checked against `missions.json` + `done_ids`) to enter `FINAL_VERIFY`; `PLANNING` allowed only for explicit re-plan. |
| `FINAL_VERIFY` | Dedicated end-to-end verification pass on `epic/<id>` (full test suite + harness gates + spec compliance check). | `DONE`, `RUNNING`, `PARKED` | Full suite & harness gates pass on `epic/<id>` -> `DONE`; regressions enqueue a bounded fix child and return to `RUNNING`. |
| `DONE` | Epic verified on `epic/<id>` and ready for human review/merge into `main`. Terminal state. | *(none)* | Human merges `epic/<id>` into `main`; Norn never auto-merges or pushes `main`. |
| `PARKED` | Halted pending human decision (e.g., auth/CAPTCHA blocker, unresolvable `NEEDS_MERGE` conflict, or scope ambiguity). | `PLANNING`, `RUNNING` | Explicit operator resume after resolving the blocker. |

## 3. Data Model & Single Source of Truth

### 3.1 `epics.json` (Epic Registry)

Stored at `~/.local/share/gemini-auto/epics.json` and mutated exclusively under `_FileLock(.epics.lock)` with re-read/merge and `write_json_atomic()` (`PB-08`):

```json
{
  "version": 1,
  "epics": [
    {
      "id": "EPIC-01",
      "title": "Long-horizon feature title",
      "goal": "High-level user objective",
      "repo": "/abs/path/to/repo",
      "model": "neon",
      "priority": 30,
      "status": "PLANNING",
      "integration_branch": "epic/epic-01",
      "spec_file": "docs/specs/epic-epic-01.md",
      "progress_file": "~/.local/share/gemini-auto/epics/epic-01/progress.md",
      "child_mission_ids": ["EPIC-01-01", "EPIC-01-02"],
      "initializer_task_id": "t_a1b2c3",
      "created_at": "2026-12-27T01:00:00Z",
      "updated_at": "2026-12-27T01:05:00Z",
      "notes": ""
    }
  ]
}
```

### 3.2 `MissionNode` & `missions.json` Extensions

Three optional string fields are added to `MissionNode` (`task/dag_kernel.py`) and persisted in `missions.json` (`task/mission.py`), defaulting to `""` for non-epic missions:

- `epic_id`: Parent Epic identifier (e.g. `"EPIC-01"`).
- `integration_branch`: Target Epic integration branch (e.g. `"epic/epic-01"`).
- `progress_file`: Path to the Epic's out-of-tree `progress.md` handoff ledger.

### 3.3 State Authority Invariant (`PB-10`)

`epics.json` + `missions.json` (with `done_ids` / `missions_archive.jsonl`) are the **sole authoritative state**. `progress.md` is a human- and worker-readable handoff view derived from structured state plus append-only notes; no scheduler or patrol loop may parse `progress.md` as state authority.

## 4. Initializer Decomposition Contract

When an operator registers an Epic (`gtask epic add --id <ID> --title "..." --repo <DIR> --goal "..." [--spawn]`), the **Initializer** runs a **read-only** planning pass (`role: "epic:initializer"`):

1. **Read-Only Exploration:** Inspects target repo `AGENTS.md`, `GLOSSARY.md`, `docs/adr/`, and relevant modules. Must **never** edit tracked source files, create commits on `main`, or mutate `missions.json` directly with ad-hoc shell edits.
2. **Required Outputs:**
   - **Design Spec (`spec_file`):** Concise architecture, seams, edge cases, and acceptance criteria.
   - **Initial Progress Ledger (`progress_file`):** Out-of-tree `progress.md` seeded with goal, metadata, and the planned child mission table.
   - **Bounded Child Mission DAG (JSON plan):** Materialized atomically via `gtask epic materialize <ID> --plan-file <plan.json>` (or `--stdin`).
3. **Materialization Validation Gate (`task/epic.py:validate_and_normalize_plan`):**
   - Non-empty `missions` list; every child must have non-empty `id`, `title`, and **machine-verifiable `done_criteria`** (e.g. exact test command / exit code / file assertions).
   - Valid model (`helium | neon | carbon`) and unique IDs across both the plan and existing `missions.json` + `done_ids`.
   - Zero cycles and zero missing dependencies verified by `task/dag_kernel.py:validate_dag()` and `topological_order()`.
   - Automatic stamping of `epic_id`, `integration_branch`, `progress_file`, `repo` (defaulting to Epic repo), `priority` (defaulting to Epic priority), and `worktree: true` (isolated worktree isolation).
   - Atomic persistence into `missions.json` (`_FileLock(.missions.lock)` + `write_missions_compacted`) followed by `epics.json` transition `PLANNING -> RUNNING` and `progress.md` refresh.

## 5. `epic/<id>` Integration Branch Wave-Merge Protocol

All Epic code changes are isolated from `main` and the user's active checkout:

1. **Branch Creation:** Before Wave 1 starts, the host creates `epic/<slug>` from the repository's current clean base commit (`HEAD` or configured base ref) without checking it out in the user's primary working tree (`git branch epic/<slug> <base_sha>`).
2. **Per-Child Worktree Branching:** Each ready child mission `M` gets an isolated worktree at `~/.local/share/gemini-auto/worktrees/<repo>-<mission_slug>` on branch `mission/<mission_slug>` branched from `refs/heads/epic/<slug>` (using `swarm/git_ops.py:create_task_worktree`).
3. **Stateless Coding Worker Execution:** The worker reads the Epic's `progress.md` and `spec_file`, implements only its bounded child card inside its worktree, runs full verification, and calls `devctl -- gtask mission done <ID> --notes "..."` (entering `VERIFY_PENDING`).
4. **L2 Critic Verification & Wave-Merge:**
   - L2 Critic inspects `git diff epic/<slug>...mission/<mission_slug>`, test results, and `done_criteria`.
   - On `PASS`, the integrator merges `mission/<mission_slug>` into `epic/<slug>` inside a dedicated ephemeral integration worktree (never switching the user's primary checkout branch!): fast-forward if linear, else ordered cherry-pick with automatic abort/reset on conflict.
   - On clean merge, the child worktree is pruned (`swarm/git_ops.py:prune_worktree`), the child transitions to `DONE`, and `progress.md` is atomically refreshed.
   - On conflict or guarded-harness touch (`GUARDRAIL_CONFIGS`), the child transitions to `NEEDS_MERGE` with conflict details; `epic/<slug>` remains untouched and clean. Downstream children wait via `_FAILED_UPSTREAM_STATES`, while unrelated missions in the queue continue without starvation (`PB-10`).
5. **Final Verification (`FINAL_VERIFY`):** Once every child in `child_mission_ids` is `DONE`, the Epic enters `FINAL_VERIFY`. A clean verification worktree checks out `epic/<slug>` and runs the full test suite + `tests.test_harness_gates`. On pass -> `DONE` (ready for human merge into `main`). On failure -> enqueue a targeted fix mission on `epic/<slug>` and return to `RUNNING`.

## 6. `progress.md` Handoff Format

Stored out-of-tree at `~/.local/share/gemini-auto/epics/<slug>/progress.md` (matching `task/reports.py` out-of-tree hygiene so Git working trees remain clean) and written via `write_text_atomic()`:

```markdown
# Epic Progress: EPIC-01 — <Title>

- **Status:** RUNNING
- **Repo:** `/path/to/repo`
- **Integration Branch:** `epic/epic-01`
- **Spec:** `docs/specs/epic-epic-01.md`
- **Updated:** `2026-12-27T01:05:00Z`

## Goal
<High-level goal>

## Child Mission DAG
| ID | Status | Depends On | Done Criteria | Notes |
| :--- | :--- | :--- | :--- | :--- |
| EPIC-01-01 | DONE | - | `python3 -m unittest ...` | Merged into `epic/epic-01` |
| EPIC-01-02 | PENDING | EPIC-01-01 | `python3 -m unittest ...` | - |

## Handoff Notes
<Concise decisions, invariants, and gotchas for the next stateless worker>
```

Workers receive `[Epic <epic_id> | branch=<integration_branch> | progress=<progress_file>]` in `_build_worker_prompt()` so every fresh worker immediately locates the shared context without polling or re-discovering history.

## 7. Safety Invariants

1. **Zero direct mutation of `main` or user checkout:** All Epic branches (`epic/<id>`) and child worktrees (`mission/<id>`) are strictly isolated; Norn never runs `git checkout` in the user's primary checkout and never runs `git push` (`ADR-003`).
2. **Zero hook bypass & harness immutability (`PB-03`):** Workers and integrators never pass `--no-verify` and never modify `GUARDRAIL_CONFIGS`.
3. **Atomic, lock-guarded state (`PB-08`):** `epics.json` (`.epics.lock`), `missions.json` (`.missions.lock`), and `progress.md` use `_FileLock` + re-read/merge + `write_json_atomic` / `write_text_atomic`.
4. **Non-starving priority queue (`PB-10`):** A blocked or `NEEDS_MERGE` Epic child never blocks unrelated missions or other Epics.
5. **Single source of truth (`PB-10`):** `epics.json` and `missions.json` govern scheduling and completion; `progress.md` is a derived handoff view only.

## 8. Phased Implementation Roadmap

- **Phase 1 (`NORN-02`, this spec):** Author `docs/specs/norn-epic-harness.md`; extend `MissionNode` / `missions.json` with `epic_id`, `integration_branch`, `progress_file`; implement `task/epic.py` (state machine, `epics.json` store, `progress.md` renderer, read-only Initializer prompt/spawner, DAG materializer with `dag_kernel` validation) and `gtask epic {add,ls,status,materialize}` CLI + unit tests.
- **Phase 2 (Wave-Merge Integrator):** Teach `task/repo_guard.py:prepare_mission_worktree` to branch Epic children from `epic/<id>` and teach `task/integrator.py` to wave-merge verified Epic children into `epic/<id>` via an ephemeral integration worktree without touching the user's primary checkout.
- **Phase 3 (Autonomous Epic Lifecycle in Patrol/Dispatcher):** Wire `task/patrol.py` / `task/dispatcher.py` to auto-refresh `progress.md` on child transitions, auto-transition `RUNNING -> FINAL_VERIFY` when all children reach `DONE`, and spawn the `FINAL_VERIFY` pass.
