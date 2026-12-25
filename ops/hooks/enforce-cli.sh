#!/usr/bin/env bash
set -uo pipefail

CMD=""
if [ ! -t 0 ]; then
  CMD=$(python3 - <<'PY' 2>/dev/null || true
import json, sys
try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
ti = payload.get("tool_input") if isinstance(payload, dict) else None
cmd = ti.get("command") if isinstance(ti, dict) else None
if isinstance(cmd, str):
    print(cmd)
PY
)
fi

if [ -z "$CMD" ]; then
  exit 0
fi

# Block skipping pre-commit harness verification with --no-verify
if printf '%s\n' "$CMD" | grep -qE '(^|[;&|[:space:]])git[[:space:]]+commit([[:space:]][^;&|]*)?[[:space:]](--no-verify|-n)([[:space:]]|$)'; then
  echo "BLOCKED (exit 2): Do not bypass pre-commit harness checks with --no-verify/-n. Fix the underlying failure instead." >&2
  exit 2
fi

# Block un-isolated system pip install (Debian PEP 668 host trap)
if printf '%s\n' "$CMD" | grep -qE '(^|[;&|[:space:]])(pip|pip3)[[:space:]]+install([[:space:]]|$)'; then
  echo "BLOCKED (exit 2): Use a virtualenv (.venv) or uv instead of system pip/pip3 install." >&2
  exit 2
fi
