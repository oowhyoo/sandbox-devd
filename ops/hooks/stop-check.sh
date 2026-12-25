#!/usr/bin/env bash
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

PAYLOAD=""
if [ ! -t 0 ]; then
  PAYLOAD=$(cat)
fi

# Prevent infinite Stop-hook loops (max 2 automated fix rounds per session)
SHOULD_SKIP=$(python3 - "$PAYLOAD" <<'PY' 2>/dev/null || echo "0"
import json, pathlib, re, sys
raw = sys.argv[1].strip()
if not raw:
    print("0")
    sys.exit(0)
try:
    data = json.loads(raw)
except Exception:
    print("0")
    sys.exit(0)
active = bool(data.get("stop_hook_active"))
sid = re.sub(r'[^A-Za-z0-9_.-]', '_', str(data.get("session_id") or ""))
if not active:
    if sid:
        pathlib.Path(f"/tmp/harness-stop-retries-{sid}").unlink(missing_ok=True)
    print("0")
    sys.exit(0)
if not sid:
    print("1")
    sys.exit(0)
counter = pathlib.Path(f"/tmp/harness-stop-retries-{sid}")
count = int(counter.read_text().strip()) if counter.exists() else 0
if count >= 2:
    print("1")
else:
    counter.write_text(str(count + 1))
    print("0")
PY
)

if [ "$SHOULD_SKIP" = "1" ]; then
  echo "WARN: Stop-hook retry cap reached; handing off to human review." >&2
  exit 0
fi

if ! OUTPUT=$(./ops/verify-harness.sh 2>&1); then
  printf 'BLOCKED (exit 2): Harness check failed before session stop.\n%s\n' "$OUTPUT" >&2
  exit 2
fi

if ! TEST_OUTPUT=$(go test ./ops/harnesscheck ./cmd/... ./internal/... 2>&1); then
  printf 'BLOCKED (exit 2): Required Go tests failed before session stop.\n%s\n' "$TEST_OUTPUT" >&2
  exit 2
fi
