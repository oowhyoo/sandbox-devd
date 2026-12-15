#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# REFACTOR RULE FOR AGENTS:
# 1. Do NOT edit linter/boundary config files, add unannotated ignore comments, or delete tests.
# 2. Do NOT split logic into meaningless sequential wrappers (e.g., processPart2).
# 3. Reduce cognitive complexity via early-return guard clauses, typed lookup tables/dispatch maps, or pure domain predicate functions with clear business names.

# 1. Context budget (60-150 target, 200 hard gate) & invisible Unicode check
if [ -f AGENTS.md ]; then
  LINES=$(wc -l < AGENTS.md | tr -d ' ')
  if [ "$LINES" -gt 200 ]; then
    echo "FAIL: AGENTS.md is $LINES lines (target <= 150, hard gate 200). Prune inferable facts or move details to docs/." >&2
    exit 2
  fi
  if ! python3 -c 'import re,sys; s=open("AGENTS.md",encoding="utf-8").read(); sys.exit(1 if re.search(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", s) else 0)'; then
    echo "FAIL: Hidden zero-width/bidirectional Unicode detected in AGENTS.md." >&2
    exit 2
  fi
fi

# 2. Legacy shadow rule check
for legacy in .cursorrules .windsurfrules; do
  if [ -f "$legacy" ]; then
    echo "FAIL: Legacy $legacy detected. Merge non-obvious rules into AGENTS.md and remove $legacy." >&2
    exit 2
  fi
done

# 3. Secret / .env leak check
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  TRACKED_SECRETS=$(git ls-files '.env' '.env.*' '*.pem' '*.key' 'config.local.json' ':!.env.example' || true)
  if [ -n "$TRACKED_SECRETS" ]; then
    echo "FAIL: Secret file tracked in git: $TRACKED_SECRETS" >&2
    exit 2
  fi
fi

# 4. Guardrail anti-tamper & PR diff radius check against main
if git rev-parse --verify main >/dev/null 2>&1; then
  if ! git diff --quiet main -- ops/verify-harness.sh ops/harnesscheck/main.go 2>/dev/null; then
    echo "WARN: Guardrail scripts modified relative to main. Ensure explicit human checkpoint approval." >&2
  fi
  DIFF_LINES=$(git diff --numstat main -- . ':!docs/**' | awk '{add+=$1; del+=$2} END {print add+del+0}')
  if [ "$DIFF_LINES" -gt 600 ]; then
    echo "FAIL: Working code diff vs main is $DIFF_LINES lines (hard cap 600). Split into smaller ticket commits." >&2
    exit 2
  elif [ "$DIFF_LINES" -gt 400 ]; then
    echo "WARN: Working code diff vs main is $DIFF_LINES lines (sweet spot ~200, soft warn 400)." >&2
  fi
fi

# 5. Go formatting check (<1s)
UNFORMATTED=$(gofmt -l .)
if [ -n "$UNFORMATTED" ]; then
  echo "FAIL: Unformatted Go files detected (run gofmt -w):" >&2
  echo "$UNFORMATTED" >&2
  exit 2
fi

# 6. Go AST zero-deps, slice boundaries, file-size & complexity ratchet (<300ms)
if [ ! -x bin/harnesscheck ] || [ ops/harnesscheck/main.go -nt bin/harnesscheck ]; then
  mkdir -p bin && go build -o bin/harnesscheck ./ops/harnesscheck
fi
./bin/harnesscheck

# 7. Go compiler static vet on all non-empty packages
GO_PKGS=$(find cmd internal tests -name '*.go' -exec dirname {} \; 2>/dev/null | sort -u | sed 's|^|./|' || true)
if [ -n "$GO_PKGS" ]; then
  # shellcheck disable=SC2086
  go vet $GO_PKGS
fi

# 8. Python AST syntax, file-size & cyclomatic complexity check (for embedded devctl.py)
python3 - << 'PYEOF'
import ast, pathlib, sys

MAX_PY_CYCLO = 15
WARN_LINES = 500
HARD_LINES = 1000
BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.comprehension)

errs = []
for p in sorted(pathlib.Path(".").rglob("*.py")):
    if any(part.startswith(".") for part in p.parts):
        continue
    src = p.read_text(encoding="utf-8")
    n_lines = src.count("\n") + 1
    if n_lines > HARD_LINES:
        errs.append(f"{p}: {n_lines} lines exceeds hard cap {HARD_LINES}")
    elif n_lines > WARN_LINES:
        print(f"WARN: {p}: {n_lines} lines exceeds soft warning {WARN_LINES}", file=sys.stderr)
    try:
        tree = ast.parse(src, filename=str(p))
    except SyntaxError as exc:
        errs.append(f"{p}:{exc.lineno}: syntax error: {exc.msg}")
        continue
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cyclo = 1
            for child in ast.walk(node):
                if isinstance(child, BRANCH_NODES):
                    cyclo += 1
                elif isinstance(child, ast.BoolOp):
                    cyclo += len(child.values) - 1
            if cyclo > MAX_PY_CYCLO:
                errs.append(f"{p}:{node.lineno} def {node.name} cyclomatic complexity {cyclo} > {MAX_PY_CYCLO}")

if errs:
    for e in errs:
        print(f"FAIL: {e}", file=sys.stderr)
    sys.exit(2)
PYEOF


# 9. Portable skill kit line-cap, skill-rev & zero-private-IP gate
if [ -f skill/SKILL.md ]; then
  SKILL_LINES=$(wc -l < skill/SKILL.md | tr -d ' ')
  if [ "$SKILL_LINES" -gt 45 ]; then
    echo "FAIL: skill/SKILL.md is $SKILL_LINES lines (hard cap 45)." >&2
    exit 2
  fi
  if ! grep -qE '<!-- skill-rev: v[0-9]+\.[0-9]+\.[0-9]+ -->' skill/SKILL.md; then
    echo "FAIL: skill/SKILL.md missing <!-- skill-rev: vX.Y.Z --> marker." >&2
    exit 2
  fi
  if ! python3 - << 'SKILLPY'
import os, pathlib, re, sys
pat = r"(?:\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b)"
extra = os.environ.get("HARNESS_EXTRA_PRIVATE_REGEX", "").strip()
if extra:
    pat = f"(?:{pat}|{extra})"
priv = re.compile(pat)
errs = []
for f in sorted(pathlib.Path("skill").rglob("*.md")) + sorted(pathlib.Path("skill").rglob("*.tmpl")):
    m = priv.search(f.read_text(encoding="utf-8"))
    if m:
        errs.append(f"{f}: contains private/personal reference {m.group(0)!r}")
if errs:
    for e in errs:
        print(f"FAIL: {e}", file=sys.stderr)
    sys.exit(2)
SKILLPY
  then
    exit 2
  fi
fi

if [ "${1:-}" = "--all" ] && [ -x extras/gemini-auto/ops/verify-harness.sh ]; then
  ./extras/gemini-auto/ops/verify-harness.sh
fi

echo "OK: All deterministic harness checks passed."
