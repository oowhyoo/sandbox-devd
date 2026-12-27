# Legacy Cleanup Proposals (`sandbox-devd` & `extras/gemini-auto`)

Items below require explicit human review or a guarded harness/git decision and were intentionally **not** auto-deleted during DOC-07.

## 1. Large Committed Audit Log (`extras/gemini-auto/docs/meta-system-audit.md`)

- **Current state:** 377 lines (~77 KiB) committed in-repo. Live `task/meta_audit.py` writes to the out-of-tree host path `~/.local/share/gemini-auto/audits/meta-system-audit.md`.
- **Why proposal-only:** Still referenced by `extras/gemini-auto/docs/adr/ADR-009-event-driven-dag-kernel-and-semantic-brain.md` and two historical RFC specs (`audit-b-arch-efficiency.md`, `rfc-meta-audit-loop-and-dirty-tree-isolation.md`).
- **Proposed action:** Either archive/untrack after updating the `ADR-009` reference to point at the host runtime path or mark it explicitly as a frozen pre-cutover baseline.

## 2. Guarded Harness Slice Registry (`ops/harnesscheck/main.go`)

- **Current state:** `internal/audit/` is a live capability slice documented in `ARCHITECTURE.md`, but `"audit"` is absent from `capabilitySlices` in `ops/harnesscheck/main.go:35-41`.
- **Why proposal-only:** `ops/harnesscheck/` is protected by the `GUARDRAIL_CONFIGS` anti-tamper lock in `ops/verify-harness.sh` (`ALLOW_HARNESS_CONFIG_EDIT=1` + human checkpoint required).
- **Proposed action:** Add `"audit"` to `capabilitySlices` in a dedicated human-approved harness PR.

## 3. Historical Specs & RFCs Referencing Retired Paths

- **Current state:** Specs in `extras/gemini-auto/docs/specs/` (including `gtask-control-plane.md`, `gtask-vNext-rfc.md`, `rfc-meta-audit-loop-and-dirty-tree-isolation.md`, `audit-a-trajectory-dx.md`, `audit-b-arch-efficiency.md`) still mention retired `skill/gtask/SKILL.md` and `task/commander.py`.
- **Why proposal-only:** Historical design specs serve as point-in-time records.
- **Proposed action:** Leave frozen as historical record or add a `status: superseded` frontmatter header to superseded RFCs.

## 4. Root `GLOSSARY.md` Swarm Terminology Duplication

- **Current state:** Root `GLOSSARY.md` (lines 5–38) duplicates `extras/gemini-auto` Swarm Orchestration terms that also belong under `extras/gemini-auto/GLOSSARY.md`.
- **Why proposal-only:** External prompts or root-level ADRs may expect Swarm terms in root `GLOSSARY.md`.
- **Proposed action:** Decide whether to keep root `GLOSSARY.md` scoped strictly to `devd`/`devctl` and point to `extras/gemini-auto/GLOSSARY.md` for Swarm/Norn terms.

## 5. Host Worktrees, Unmerged Branches & Primary Checkout Divergence

Tracked from `DOC-00` (`~/.local/share/gemini-auto/audits/doc-hygiene-blueprint.md`) — outside isolated worktree scope and requiring human review:

- **Dirty worktrees (3):** `~/projects/sandbox-devd-dx-02`, `~/projects/sandbox-devd-w2-03`, `~/.local/share/gemini-auto/worktrees/sandbox-devd-norn-05` — inspect/stash before removal.
- **Unmerged branches (4):** `mission/norn-06`, `mission/norn-09`, `mission/vnext-08`, `mission/vnext-11` — review for merge or drop.
- **Primary checkout divergence:** Active `feat/gtask-control-plane` (+38 commits ahead of `main`, with uncommitted WIP) — requires explicit merge/FF decision once WIP settles.
- **Safe-to-prune merged worktrees/branches (outside worktree):** 8 clean merged worktrees and 6 merged branches listed in `doc-hygiene-blueprint.md` §1(4) can be pruned from the host checkout once confirmed idle.
