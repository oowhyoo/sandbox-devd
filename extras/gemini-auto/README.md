# gemini-auto (`./gauto`) & Norn (`./gtask`)

Multi-account Linux/Docker Chromium runtime (`gauto`) and **Norn** autonomous agent control plane (`gtask`, `gswarm`, `ghistory`) for Gemini Web, completely decoupled from the Go `devd`/`devctl` build and runtime.

Runtime state, Chromium profiles, and Norn ledgers live outside the repository under `~/.local/share/gemini-auto/` (`accounts/<name>/` per **Account Sandbox**).

## Quick Start

```bash
cd extras/gemini-auto

# 1. Build the container image and register an Account Sandbox (first time)
./gauto build
./gauto account add pro

# 2. Sign in to Google via noVNC, then enable auto-approval
./gauto login -a pro
./gauto start -a pro

# 3. Inspect fleet status, live tabs, Norn board, or capabilities
./gauto status
./gauto tabs
./gtask board
./gtask snapshot --json
./gtask capabilities --json

# 4. Run autonomous missions (Norn), parallel Git swarms, or history exports
./gtask mission ls
./gswarm --help
./ghistory --help

# 5. Pause (standby), hot-reload, or stop a sandbox container
./gauto reload -a pro
./gauto stop -a pro
./gauto stop -a pro --down
```

## Verify

```bash
./ops/verify-harness.sh
python3 -m unittest discover -s tests -p "test_*.py" -v
```

See `AGENTS.md`, `ARCHITECTURE.md`, and `docs/references/` for invariants, module boundaries, model IDs, and Norn control-plane contracts.
