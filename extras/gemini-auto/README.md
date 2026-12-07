# gemini-auto (`./gauto`)

Optional Linux/Docker Chromium CDP companion for `sandbox-devd` that auto-confirms Gemini Web tool approval cards across multiple tabs, with foreground lifecycle virtualization, instant `/sorry` & reCAPTCHA circuit breaking, and an hourly reload budget.

Runtime state and the Chromium login profile live outside the repository under `~/.local/share/gemini-auto/`.

## Quick Start

```bash
cd extras/gemini-auto

# 1. Build the container image (first time only)
./gauto build

# 2. Sign in to Google via noVNC (open the printed URL, then run ./gauto guard or ./gauto standby)
./gauto login

# 3. Enable background auto-approval
./gauto guard
./gauto guard --ttl 4h --max-tabs 6

# 4. Inspect status, logs, or hot-reload supervisor.py without dropping the Chromium session
./gauto status
./gauto logs
./gauto reload

# 5. Pause (standby) or stop the container
./gauto standby
./gauto stop --kill
```

## Verify

```bash
./ops/verify-harness.sh
python3 -m unittest discover -s tests -p "test_*.py" -v
```
