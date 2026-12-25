#!/usr/bin/env bash
set -euo pipefail

START_TS=$(date +%s)
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

command -v go >/dev/null 2>&1 || { echo "FAIL: go (>= 1.24) is required." >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "FAIL: python3 (>= 3.11) is required." >&2; exit 2; }

echo "==> Ensuring Go module cache and building harnesscheck..."
mkdir -p cmd internal tests/e2e docs/references bin ops/hooks
go mod download
go build -o bin/harnesscheck ./ops/harnesscheck

if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if [ ! -f ops/hooks/pre-commit ]; then
    cat > ops/hooks/pre-commit << 'HOOK'
#!/usr/bin/env bash
exec ./ops/verify-harness.sh
HOOK
  fi
  chmod +x ops/init.sh ops/verify-harness.sh ops/audit-drift.sh ops/hooks/pre-commit
  chmod +x ops/hooks/*.sh 2>/dev/null || true
  git config core.hooksPath ops/hooks
  echo "==> Configured core.hooksPath=ops/hooks (active across main repo and git worktrees)"
fi

if [ "$(uname -s)" = "Linux" ] && [ -f .claude/settings.json ] && grep -q '"sandbox"' .claude/settings.json; then
  missing_sandbox_deps=()
  command -v bwrap >/dev/null 2>&1 || missing_sandbox_deps+=("bubblewrap")
  command -v socat >/dev/null 2>&1 || missing_sandbox_deps+=("socat")
  if [ "${#missing_sandbox_deps[@]}" -gt 0 ]; then
    echo "WARN: Linux sandbox dependencies missing: ${missing_sandbox_deps[*]}. Install them so OS sandboxing works." >&2
  fi
fi

echo "==> Running initial harness verification..."
./ops/verify-harness.sh

ELAPSED=$(( $(date +%s) - START_TS ))
echo "OK: devd workspace initialized in ${ELAPSED}s ($(go version); $(python3 --version))."
if [ "$ELAPSED" -ge 240 ]; then
  echo "WARN: Setup took ${ELAPSED}s (cloud session caches often skip scripts over ~300s). Trim slow steps." >&2
fi
