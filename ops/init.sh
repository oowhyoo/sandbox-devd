#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

command -v go >/dev/null 2>&1 || { echo "FAIL: go (>= 1.24) is required." >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "FAIL: python3 (>= 3.11) is required." >&2; exit 2; }

mkdir -p cmd internal tests/e2e docs/references bin
go build -o bin/harnesscheck ./ops/harnesscheck

if [ -d .git ]; then
  mkdir -p .git/hooks
  cat > .git/hooks/pre-commit << 'EOF'
#!/usr/bin/env bash
exec ./ops/verify-harness.sh
EOF
  chmod +x .git/hooks/pre-commit
fi

echo "OK: devd workspace initialized ($(go version); $(python3 --version))."
