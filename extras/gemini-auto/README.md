# gemini-auto (`./gauto`)

Optional Linux/Docker Chromium CDP companion for `sandbox-devd` that auto-confirms Gemini Web tool approval cards across multiple tabs, with foreground lifecycle virtualization, instant `/sorry` & reCAPTCHA circuit breaking, and an hourly reload budget.

Runtime state and the Chromium login profile live outside the repository under `~/.local/share/gemini-auto/`.

## Quick Start

```bash
cd extras/gemini-auto

# 1. Build the container image (first time only)
./gauto build

# 2. Sign in to Google via noVNC (open the printed URL, then run ./gauto start or ./gauto stop)
./gauto login

# 3. Enable background auto-approval
./gauto start
./gauto start --ttl 4h --max-tabs 6

# 4. Inspect status, live tabs, capabilities, or hot-reload bridge.py without dropping Chromium
./gauto status
./gauto tabs
./gtask snapshot --json
./gauto capabilities --json
./gtask capabilities --json
./gauto logs
./gauto reload

# 5. Pause (standby) or stop the container
./gauto stop
./gauto stop --down
```

## Verify

```bash
./ops/verify-harness.sh
python3 -m unittest discover -s tests -p "test_*.py" -v
```
