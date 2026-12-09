# Sandbox-Devd & Gemini-Auto Glossary

Ubiquitous language for remote host execution (`devd` / `devctl`) and browser-backed multi-agent orchestration (`extras/gemini-auto`).

## Swarm Orchestration

**Hub Session**:
The primary Gemini Web Task-mode conversation where the user collaborates with the lead model, which silently decomposes multi-module work into a **Swarm Run**, assigns each task a **Difficulty Profile**, dynamically re-steers workers when user intent shifts, repairs failing units (escalating to `Carbon` when needed) until the full batch passes, and merges locally without pushing to remotes unprompted.
_Avoid_: Master tab, controller chat, main agent

**Swarm Run**:
A coordinated batch of delegated tasks dispatched by a **Hub Session** from a snapshot baseline (including tracked uncommitted edits), running up to five **Worker Lease** tabs concurrently with excess tasks queued, and retaining `[Swarm]`-prefixed cloud chat history after container tab closure.
_Avoid_: Job batch, parallel pool, subagent group

**Worker Lease**:
An eviction-immune reservation of a containerized browser tab switched into Gemini Task mode (`Hydrogen`, `Neon`, or `Carbon`), dedicated to executing and iterating on a single delegated task under **Hub Session** direction until released, with unrestricted auto-approval and no artificial time or action caps.
_Avoid_: Sub-tab, background worker, child window

**Difficulty Profile**:
The Gemini Task-mode model tier (`Simple` = `Hydrogen`, `Standard` = `Neon`, `Hard` = `Carbon`) selected for a **Worker Lease** according to task complexity, with automatic escalation to `Carbon` for targeted repair while preserving the user's personal default mode.
_Avoid_: Thinking level, model flag, prompt preset

**Passive Guard Tab**:
An unleased browser tab monitored by `gemini-auto` solely to auto-approve confirmations for the **Hub Session** and conversations opened manually by the user across synced devices.
_Avoid_: Normal tab, unmanaged tab, watcher tab

**Task Worktree**:
An isolated Git worktree and dedicated branch where a single **Worker Lease** modifies and commits code guided by soft **Ownership Scope** without interfering with sibling workers or the user's main checkout.
_Avoid_: Temp repo, clone folder, sandbox copy

**Ownership Scope**:
Advisory primary module boundaries assigned to a **Task Worktree** to minimize parallel overlap without mechanically rejecting incidental cross-file edits.
_Avoid_: File lock, hard path allowlist, folder permission

**Integration Worktree**:
A staging Git worktree where the **Hub Session** serially merges completed **Task Worktree** branches, resolves overlapping edits, runs full verification, and protects dirty user checkouts before updating the local target branch.
_Avoid_: Merge folder, temp branch, test clone
