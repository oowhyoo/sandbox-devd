# Architecture — `gemini-auto` (`ext-v4`)

## Layout

- `account_ctx.py`: Shared host-side **Account Sandbox** registry and resolution module (`AccountContext` dataclass, `<GAUTO_ROOT>/config.json` & `accounts/<name>/account.json` atomic persistence, name validation `^[a-z0-9][a-z0-9_-]{0,31}$`, lowest-free `vnc_port` allocation starting at `6080`, and precedence: CLI `-a/--account` -> `GAUTO_ACCOUNT` -> `config.json` `default_account`). Zero legacy singleton-directory runtime fallbacks (`ADR-006`).
- `gauto` & `gauto_ops.py`: Host CLI and Docker/status helper module managing multi-sandbox lifecycle (`account {add,ls,use,rm}`, `-a/--account <name>`, `--all` batch `start`/`stop`/`reload`, multi-container `build` hot-swap preserving each sandbox's `control.json` mode, default multi-sandbox `status` overview vs. single-sandbox `status -a <name>` detail, `login`, `stats`, `logs`, `shot`), isolated containers (`gemini-auto-<name>` mounting `accounts/<name>:/data`), and read-only bind mounts (`app/ -> /opt/gauto:ro`, `extension/ -> /opt/gauto-ext:ro`).
- `gswarm` & `swarm/`: Host-side Git worktree & **Worker Lease** orchestrator (`gswarm` resolves `accounts/<name>/state/supervisor.sock` and `accounts/<name>/swarms` via `account_ctx.py` unless `--sock` / `GSWARM_SOCK` / `GSWARM_STATE_DIR` override; `git_ops.py` dirty tracked baseline snapshot & worktrees, `lease_client.py` Unix socket client, `orchestrator.py` 5-slot dependency wave scheduler & in-place `Carbon` steering, `integrate.py` all-green **Integration Worktree** merge & concurrent-edit checkout guard).
- `gtask` & `task/`: Standalone, Git-agnostic **Task Session** control plane (`ADR-007`; `gtask` symlinked at `~/.local/bin/gtask`, `store.py` `flock`-protected `<GAUTO_ROOT>/tasks.json` registry, `router.py` `-a` / `--auto` / `default_account` selector, `service.py` `accounts`/`new`/`attach`/`ls`/`read`/`wait`/`send`/`stop`/`rm`/`prune` orchestration with `max_steers` budget and halt surfacing; paired with `skill/gtask/SKILL.md`).
- `ghistory` & `history/`: Host-side Gemini **Chat Record** manager (`ghistory` resolves `accounts/<name>/state/supervisor.sock` and `accounts/<name>/history` via `account_ctx.py` unless `--sock` / `--data-dir` override; `client.py` Unix-socket RPC & **Active Session Guard** reader, `store.py` `flock` mutex, atomic **History Index**, dual-format JSON/Markdown **Export Archive**, and verified **Trash Backup**, `planner.py` offline **Deletion Plan** generator, `runner.py` jittered rate limiter and circuit breaker).
- `extension/` (sole browser runtime for both containerized server and desktop fallback, all `.js` files `<= 800` lines, canonical `/app` paths only):
  - `manifest.json` & `schema.json`: MV3 manifest with deterministic public key (`epafeeafgjmplilgakdbjbgiihcanbnd`), top-frame-only `content_scripts` (`all_frames: false`), and managed policy schema (`role: "server"` vs. desktop fallback).
  - `reflex_core.js`: Single-source structural DOM confirmation locator (`<remy-confirmation-card-v2>` + `gem-button.primary-button`), four-state activity classifier, and turn-phase state machine.
  - `content_main.js`, `content_lease.js` & `content_history.js`: Page reflex mount, `/app` sidebar priority extractor, read-only `signed_in_account` display-label readout (`<= 60` chars, `null` when signed out), SPA `softSyncChat`, structural Task-mode (`data-value="40"`) & **Difficulty Profile** (`Hydrogen` / `Neon` / `Carbon`) model switcher, submit-time `turnSeq`-stamped composer actuator, and isolated-world history paginator/extractor/deleter.
  - `notifier.js` & `popup.{html,js}`: Desktop-only completion alerts, title/favicon animation, and manual toggle UI (automatically muted when `role === "server"`).
  - `bg_ui.js`, `bg_pool.js`, `bg_lease.js`, `bg_history.js` & `background.js`: Single-threaded MV3 Service Worker state machine owning the two-priority foreground `uiQueue` (P0 `chrome.debugger` physical click preempting P1 turn submissions and history actions), Pinned `/app` Hub sidebar authority (propagating `signed_in_account`), `sender.documentId`-scoped passive LRU pool, `chrome.storage.session`-backed 5-slot **Worker Lease** registry, and single-concurrency **History Worker Tab** controller.
- `app/bridge.py`, `app/x11_shot.py`, `app/entrypoint.sh` & `app/vnc-ctl.sh`: Stateless single-threaded stdlib `asyncio` IPC bridge (`0600` `/data/state/supervisor.sock` HTTP RPC <-> `127.0.0.1:9223/ws` with 15s keepalive + `request_id` in-flight coalescing + on-demand `status.json` including `signed_in_account` / `control.json` / `events.jsonl` persistence), `:99` X11 root-window PNG capture helper, and Xvfb/Chromium/noVNC container supervisor.
- `ops/`: Deterministic Python AST complexity, zero-global, single-source `extension/*.js` (`<= 800L`, `node --check`, banned-regex), and `AGENTS.md` budget gates (`harnesscheck.py`, `verify-harness.sh`, `pre-commit`).
- `tests/`: Fast `bridge.py` Unix-socket + loopback-WS contract suite (`test_bridge_rpc.py`), `account_ctx.py` & `gauto` multi-sandbox CLI suites (`test_account_ctx.py`, `test_gauto_multi_sandbox.py`), Service Worker & content Node VM harnesses (`sw_vm_common.js`, `{pool,lease,history,notifier}_harness.js`), real-Git `gswarm` suite (`test_gswarm_git.py`), `ghistory` CLI suite (`test_history_cli.py`), and containerized Chromium 156 + unpacked `extension/` E2E suite (`selftest.py`).

## Host Cutover (One-Off Backup)

Pre-`ADR-006` singleton host installations stored runtime data directly under `~/.local/share/gemini-auto/{state,history}`. Because no runtime singleton fallbacks exist, archive existing host state before registering clean **Account Sandbox** instances:

```bash
ts="$(date +%Y%m%d-%H%M%S)"
mkdir -p ~/.local/share/gemini-auto/archive-"$ts"
for d in state history profile home; do
  [ -e ~/.local/share/gemini-auto/"$d" ] && mv ~/.local/share/gemini-auto/"$d" ~/.local/share/gemini-auto/archive-"$ts"/
done
./gauto account add <name>
```
