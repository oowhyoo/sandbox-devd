#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CLONE_THRESHOLD_PCT="${CLONE_THRESHOLD_PCT:-5}"

echo "=== Out-of-Band Drift Audit (sandbox-devd Go core) ==="

# 1. Copy-paste clone density across Go core (catches seam-dodging clones)
if command -v jscpd >/dev/null 2>&1; then
  echo "==> [1/4] Clone scan (jscpd, threshold <= ${CLONE_THRESHOLD_PCT}%)..."
  jscpd cmd internal --min-lines 8 --min-tokens 50 --threshold "$CLONE_THRESHOLD_PCT" --reporters console
else
  echo "==> [1/4] SKIP: jscpd not installed (install via: npm i -g jscpd)."
fi

# 2. Go deadcode scan
echo "==> [2/4] Dead code & unreachable functions..."
if command -v deadcode >/dev/null 2>&1; then
  deadcode ./cmd/... ./internal/...
else
  echo "SKIP: deadcode not installed (install via: go install golang.org/x/tools/cmd/deadcode@latest)."
fi

# 3. Doc & architecture freshness check (stale backtick paths & undocumented internal slices)
echo "==> [3/4] Doc-to-code freshness..."
python3 - <<'PY'
import pathlib, re, subprocess

slice_root = pathlib.Path('internal')
doc_files = [p for p in (pathlib.Path('AGENTS.md'), pathlib.Path('ARCHITECTURE.md')) if p.exists()]

stale_refs = []
for doc in doc_files:
    text = doc.read_text(encoding='utf-8', errors='replace')
    for token in set(re.findall(r'`([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)`', text)):
        if any(c in token for c in ('*', '<', '>', '$', ':', '{', '}')) or token.startswith(('http', 'origin/', '/v1/')):
            continue
        clean = token.rstrip('/')
        if not pathlib.Path(clean).exists():
            stale_refs.append((str(doc), token))

if stale_refs:
    print("WARN: Stale paths referenced in architecture/agent docs:")
    for doc, ref in sorted(stale_refs):
        print(f"  - {doc}: `{ref}` does not exist")
else:
    print("OK: No stale path references in AGENTS.md / ARCHITECTURE.md.")

if slice_root.exists() and pathlib.Path('ARCHITECTURE.md').exists():
    arch_text = pathlib.Path('ARCHITECTURE.md').read_text(encoding='utf-8', errors='replace')
    undoc = [d.name for d in sorted(slice_root.iterdir()) if d.is_dir() and not d.name.startswith('.') and d.name not in arch_text]
    if undoc:
        print("WARN: internal/ packages not documented in ARCHITECTURE.md:", ", ".join(undoc))
    else:
        print("OK: All internal/ packages documented in ARCHITECTURE.md.")

if pathlib.Path('ARCHITECTURE.md').exists():
    try:
        last_arch = subprocess.check_output(['git', 'log', '-1', '--format=%H', '--', 'ARCHITECTURE.md'], stderr=subprocess.DEVNULL).decode().strip()
        if last_arch:
            behind = int(subprocess.check_output(['git', 'rev-list', '--count', f'{last_arch}..HEAD', '--', 'cmd', 'internal'], stderr=subprocess.DEVNULL).decode().strip() or '0')
            if behind >= 30:
                print(f"WARN: ARCHITECTURE.md is {behind} core commits behind HEAD. Review for structural drift.")
    except Exception:
        pass
PY

# 4. Hotspot vs. test co-change gap (last 50 commits, Go core only)
echo "==> [4/4] Hotspot vs. test co-change gap (last 50 commits)..."
python3 - <<'PY'
import collections, re, subprocess, sys

test_pat = re.compile(r'(^|/)tests/|_test\.go$', re.I)

try:
    raw = subprocess.check_output(
        ['git', 'log', '-n', '50', '--name-only', '--pretty=format:===COMMIT===', '--', 'cmd', 'internal', 'tests'],
        stderr=subprocess.DEVNULL,
    ).decode('utf-8', errors='replace')
except Exception:
    sys.exit(0)

touches = collections.Counter()
with_tests = collections.Counter()

for block in raw.split('===COMMIT==='):
    files = [f.strip() for f in block.splitlines() if f.strip()]
    if not files:
        continue
    has_test = any(test_pat.search(f) for f in files)
    for f in files:
        if not test_pat.search(f) and f.endswith('.go'):
            touches[f] += 1
            if has_test:
                with_tests[f] += 1

gaps = [(f, c, with_tests[f]) for f, c in touches.most_common(10) if c >= 4 and with_tests[f] == 0]
if gaps:
    print("WARN: High-churn Go source files with 0% test co-change in last 50 commits:")
    for f, c, t in gaps:
        print(f"  - {f}: {c} commits, {t} with test updates")
else:
    print("OK: No severe hotspot-vs-test co-change gaps in top recent Go files.")
PY

echo "=== Drift Audit Complete ==="
