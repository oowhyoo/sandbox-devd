# 02: Headless `:99` X11 screenshot diagnostic subcommand (`./gauto shot`)

**What to build:** Add `./gauto shot [--out PATH] [--json]` so operators and debugging agents can capture the running `gemini-auto` container's `:99` Xvfb root window to a PNG file (defaulting to `~/.local/share/gemini-auto/state/latest_screen.png` via atomic overwrite) in under 1 second using stdlib `ctypes` (`libX11.so.6`) and `zlib`, with zero extra container packages or leftover temporary files.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `./gauto shot` writes a valid PNG image of `:99` atomically to `~/.local/share/gemini-auto/state/latest_screen.png` by default, or to `--out <custom_path>` when specified, leaving zero temporary files inside `/data/state` or `/tmp`.
- [ ] `./gauto shot --json` prints valid JSON containing `ok`, `path`, `width`, `height`, and `bytes`.
- [ ] Invoking `./gauto shot` when the container is stopped or missing exits with code `1` and a clear error message without creating empty or partial output files.
- [ ] Unit tests in `tests/test_diag_store_cli.py` (or dedicated CLI test) cover default path resolution, `--out`, `--json`, and stopped-container error handling, and `ops/harnesscheck.py` complexity budgets remain green.
