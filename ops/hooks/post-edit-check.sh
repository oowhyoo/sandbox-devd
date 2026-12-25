#!/usr/bin/env bash
set -uo pipefail

TARGET_FILE="${1:-}"
if [ -z "$TARGET_FILE" ] && [ ! -t 0 ]; then
  TARGET_FILE=$(python3 - <<'PY' 2>/dev/null || true
import json, sys
try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
ti = payload.get("tool_input") if isinstance(payload, dict) else None
path = (ti.get("file_path") or ti.get("path")) if isinstance(ti, dict) else None
if not path and isinstance(payload, dict):
    path = payload.get("file_path") or payload.get("path")
if isinstance(path, str):
    print(path)
PY
)
fi

if [ -z "$TARGET_FILE" ] || [ ! -f "$TARGET_FILE" ]; then
  exit 0
fi

# Fast file-scoped check (<3s): Go files only; leave extras/gemini-auto to its own harness
case "$TARGET_FILE" in
  extras/gemini-auto/*|./extras/gemini-auto/*)
    exit 0
    ;;
  *.go)
    UNFMT=$(gofmt -l "$TARGET_FILE" 2>&1 || true)
    if [ -n "$UNFMT" ]; then
      cat >&2 <<INNER_EOF
BLOCKED (exit 2): Go formatting check failed on $TARGET_FILE
Run: gofmt -w "$TARGET_FILE"
INNER_EOF
      exit 2
    fi
    PKG_DIR="$(dirname "$TARGET_FILE")"
    if ! OUTPUT=$(go vet "./$PKG_DIR" 2>&1); then
      cat >&2 <<INNER_EOF
BLOCKED (exit 2): go vet failed on $TARGET_FILE (package ./$PKG_DIR)
$OUTPUT

REFACTOR RULE FOR AGENTS:
1. Keep linter/seam configs, hooks, and test assertions intact; fix the underlying code instead of adding skips or ignore comments.
2. Refactor complex branches via early-return guard clauses, explicit State x Event dispatch tables, or cohesive domain helpers.
3. Preserve deep modules with small public interfaces; avoid shallow pass-through wrappers or sequential helperPart2 splits.
INNER_EOF
      exit 2
    fi
    ;;
esac
