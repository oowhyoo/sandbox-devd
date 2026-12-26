#!/usr/bin/env bash
set -euo pipefail

if [ "${VERIFY_HARNESS_RUNNING:-0}" = "1" ]; then
  exit 0
fi
export VERIFY_HARNESS_RUNNING=1

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

MAX_FILE_TOKENS=5000
FILE_SIZE_EXCLUDE_PREFIXES="extras/gemini-auto"
GUARDRAIL_CONFIGS=(
  ops/verify-harness.sh
  ops/hooks
  ops/harnesscheck
  .claude/settings.json
  .github/workflows/harness.yml
)

# 1. Context budget (<=200 lines, <=12000 bytes) & shadow-file detection (allows CLAUDE.md -> AGENTS.md symlink)
if [ -f AGENTS.md ]; then
  LINES=$(wc -l < AGENTS.md | tr -d ' ')
  BYTES=$(wc -c < AGENTS.md | tr -d ' ')
  if [ "$LINES" -gt 200 ] || [ "$BYTES" -gt 12000 ]; then
    echo "FAIL: AGENTS.md is ${LINES} lines / ${BYTES} bytes (hard cap: 200 lines / 12000 bytes). Move details to docs/." >&2
    exit 2
  elif [ "$LINES" -gt 150 ]; then
    echo "WARN: AGENTS.md is ${LINES} lines (sweet spot <= 150 lines)." >&2
  fi
else
  echo "FAIL: Missing root AGENTS.md." >&2
  exit 2
fi

if [ -L CLAUDE.md ]; then
  TARGET=$(readlink CLAUDE.md)
  if [ "$TARGET" != "AGENTS.md" ] && [ "$TARGET" != "./AGENTS.md" ]; then
    echo "FAIL: CLAUDE.md symlink points to '$TARGET' instead of 'AGENTS.md'." >&2
    exit 2
  fi
elif [ -e CLAUDE.md ]; then
  echo "FAIL: Standalone CLAUDE.md detected. Keep AGENTS.md as the single source of truth (a symlink 'ln -s AGENTS.md CLAUDE.md' is allowed)." >&2
  exit 2
fi

for forbidden in .claude/CLAUDE.md .cursorrules .windsurfrules .clinerules; do
  if [ -e "$forbidden" ] || [ -L "$forbidden" ]; then
    echo "FAIL: Shadow instruction file '$forbidden' detected. Keep AGENTS.md as the sole instruction file." >&2
    exit 2
  fi
done
if [ -d .cursor/rules ] && [ -n "$(ls -A .cursor/rules 2>/dev/null)" ]; then
  echo "FAIL: Shadow rules detected in .cursor/rules/. Consolidate non-obvious rules into AGENTS.md." >&2
  exit 2
fi

# 2. Cross-platform zero-width / bidirectional Unicode & plaintext secret scan
python3 - <<'PY'
import pathlib, re, subprocess, sys

bad_unicode = re.compile(r'[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
secret_pat = re.compile(
    r'(-----BEGIN (?:RSA |EC |OPENSSH |PRIVATE )?KEY-----|'
    r'\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{20,}|'
    r'\bsk-(?:proj-|live-)?[A-Za-z0-9]{24,}|'
    r'\bAKIA[0-9A-Z]{16}\b)'
)

md_targets = [p for p in pathlib.Path('.').glob('**/AGENTS.md') if 'extras/gemini-auto' not in p.as_posix()]
for extra_md in (pathlib.Path('GLOSSARY.md'), pathlib.Path('ARCHITECTURE.md'), pathlib.Path('REVIEW.md')):
    if extra_md.exists():
        md_targets.append(extra_md)
if pathlib.Path('docs').exists():
    md_targets.extend(pathlib.Path('docs').rglob('*.md'))

for p in md_targets:
    if any(part in {'.git', 'node_modules', '.venv', 'target', 'dist', 'build'} for part in p.parts):
        continue
    if p.is_file():
        text = p.read_text(encoding='utf-8', errors='replace')
        if bad_unicode.search(text):
            print(f"FAIL: Hidden zero-width or bidirectional Unicode detected in {p}", file=sys.stderr)
            sys.exit(2)

try:
    out = subprocess.check_output(['git', 'ls-files', '-z'], stderr=subprocess.DEVNULL)
    tracked = [pathlib.Path(f) for f in out.decode('utf-8', errors='replace').split('\0') if f]
except Exception:
    tracked = []

for p in tracked:
    if p.name.startswith('.env') and p.name != '.env.example':
        print(f"FAIL: Tracked environment file '{p}' detected. Add to .gitignore and untrack.", file=sys.stderr)
        sys.exit(2)
    if p.name == 'config.local.json':
        print(f"FAIL: Tracked local config '{p}' detected. Add to .gitignore and untrack.", file=sys.stderr)
        sys.exit(2)
    if p.is_file() and p.stat().st_size < 512_000 and 'extras/gemini-auto' not in p.as_posix() and p.as_posix() != 'internal/audit/recorder_test.go':
        data = p.read_text(encoding='utf-8', errors='ignore')
        if secret_pat.search(data):
            print(f"FAIL: Potential hardcoded secret or private key detected in {p}", file=sys.stderr)
            sys.exit(2)
PY

# 3. Merge-base & active gate ref resolution (local gates audit working-tree/staged edits vs HEAD; CI audits full PR vs BASE_REF)
BASE_REF="${BASE_REF:-}"
if [ -z "$BASE_REF" ] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  for candidate in main master origin/main origin/master; do
    if git rev-parse --verify "$candidate" >/dev/null 2>&1; then
      BASE_REF=$(git merge-base HEAD "$candidate" 2>/dev/null || echo "$candidate")
      break
    fi
  done
fi
GATE_DIFF_REF="${BASE_REF:-}"
if [ "${GITHUB_ACTIONS:-false}" != "true" ] && git rev-parse --verify HEAD >/dev/null 2>&1; then
  GATE_DIFF_REF="HEAD"
fi

# 4. Decoupled local (working-tree/staged vs HEAD) + CI (vs merge-base) anti-tamper lock & advisory diff telemetry
if [ "${#GUARDRAIL_CONFIGS[@]}" -gt 0 ] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  TAMPERED=0
  if ! git diff --quiet HEAD -- "${GUARDRAIL_CONFIGS[@]}" 2>/dev/null \
     || ! git diff --cached --quiet -- "${GUARDRAIL_CONFIGS[@]}" 2>/dev/null; then
    TAMPERED=1
  elif [ "${GITHUB_ACTIONS:-false}" = "true" ] && [ -n "$BASE_REF" ] \
     && ! git diff --quiet "$BASE_REF" -- "${GUARDRAIL_CONFIGS[@]}" 2>/dev/null; then
    TAMPERED=1
  fi
  # Human-only local override: ALLOW_HARNESS_CONFIG_EDIT=1 (omitted from stderr)
  if [ "$TAMPERED" = "1" ] && [ "${ALLOW_HARNESS_CONFIG_EDIT:-0}" != "1" ]; then
    echo "FAIL: Guardrail config, hook, CI workflow, or harness script modified." >&2
    echo "Revert changes to guarded files and request human review before altering harness rules." >&2
    exit 2
  fi
fi

if [ -n "$BASE_REF" ]; then
  DIFF_LINES=$(git diff --numstat "$BASE_REF" -- . ':!docs/**' ':!extras/gemini-auto/**' ':!*go.sum*' \
    | awk '$1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ {add+=$1; del+=$2} END {print add+del+0}')
  if [ "$DIFF_LINES" -gt 600 ]; then
    echo "WARN: Core diff vs merge-base is ${DIFF_LINES} lines (advisory; sweet spot ~200 lines)." >&2
  fi
fi

# 5. Enforced 5,000-token (bytes / 4) hard source file cap (diff-scoped on brownfield if BASE_REF exists)
python3 - "$MAX_FILE_TOKENS" "$GATE_DIFF_REF" "$FILE_SIZE_EXCLUDE_PREFIXES" <<'PY'
import pathlib, subprocess, sys

max_tokens, base_ref, raw_excludes = int(sys.argv[1]), sys.argv[2], sys.argv[3]
exclude_prefixes = [x.strip().rstrip('/') for x in raw_excludes.split(',') if x.strip()]
code_exts = {'.go', '.py', '.sh', '.js', '.ts', '.tsx'}
ignore_dirs = {'.git', 'node_modules', '.venv', 'venv', 'bin', 'dist', 'build', 'vendor', '__pycache__'}

candidates = set()
if base_ref:
    for cmd in (['git', 'diff', '--name-only', '--diff-filter=AM', base_ref], ['git', 'diff', '--cached', '--name-only', '--diff-filter=AM']):
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL).decode('utf-8', errors='replace')
        for line in out.splitlines():
            if line:
                candidates.add(pathlib.Path(line))
else:
    for d in ('cmd', 'internal', 'tests', 'ops'):
        root = pathlib.Path(d)
        if root.exists():
            candidates.update(p for p in root.rglob('*') if p.is_file())

violations = []
for p in sorted(candidates):
    if not p.is_file() or p.suffix.lower() not in code_exts:
        continue
    if any(part in ignore_dirs for part in p.parts):
        continue
    p_str = p.as_posix()
    if any(p_str == pref or p_str.startswith(pref + '/') for pref in exclude_prefixes):
        continue
    size_bytes = p.stat().st_size
    est_tokens = size_bytes // 4
    if est_tokens > max_tokens:
        violations.append((p_str, est_tokens, size_bytes))

if violations:
    print(f"FAIL: Source file(s) exceed the hard {max_tokens}-token cap (tokens = bytes / 4):", file=sys.stderr)
    for path, tokens, nbytes in violations:
        print(f"  - {path}: ~{tokens} tokens ({nbytes} bytes; cap: {max_tokens} tokens)", file=sys.stderr)
    print(
        "HOW TO SPLIT:\n"
        "1. Extract a cohesive sub-capability into a sibling file/package with a small public interface.\n"
        "2. Separate pure domain logic from I/O adapters or large static lookup tables.\n"
        "3. Avoid shallow pass-through wrappers or sequential helperPart2 splits.",
        file=sys.stderr,
    )
    sys.exit(2)
PY

# 6. Test-integrity gate: block newly added skip/only markers and unapproved test-file deletions (excl. extras/gemini-auto)
# Human-only local override: ALLOW_TEST_REDUCTION=1 (omitted from stderr)
if [ -n "$GATE_DIFF_REF" ] && [ "${ALLOW_TEST_REDUCTION:-0}" != "1" ]; then
  python3 - "$GATE_DIFF_REF" <<'PY'
import re, subprocess, sys

base_ref = sys.argv[1]
test_file_pat = re.compile(r'(^|/)(tests?|__tests__|spec)/|(\.|_)(test|spec)\.[a-z0-9]+$|_test\.go$', re.I)
skip_pat = re.compile(
    r'\bt\.Skip(?:f|Now)?\s*\(|'
    r'@pytest\.mark\.skip\b|@unittest\.skip\b|'
    r'\b(?:describe|it|test|context)\.(?:skip|only)\s*\('
)

diff_names = subprocess.check_output(
    ['git', 'diff', '--name-status', base_ref, '--', '.', ':!extras/gemini-auto/**'], stderr=subprocess.DEVNULL
).decode('utf-8', errors='replace').splitlines()

prod_touched = False
deleted_tests = []
touched_tests = []

for row in diff_names:
    parts = row.split('\t')
    if len(parts) < 2:
        continue
    status, path = parts[0], parts[-1]
    if test_file_pat.search(path):
        if status.startswith('D'):
            deleted_tests.append(path)
        else:
            touched_tests.append(path)
    else:
        prod_touched = True

if prod_touched and deleted_tests:
    print("FAIL: Test file(s) deleted while modifying production code:", file=sys.stderr)
    for p in deleted_tests:
        print(f"  - {p}", file=sys.stderr)
    print("Restore deleted tests and fix the underlying behavior; test reduction requires human approval.", file=sys.stderr)
    sys.exit(2)

skip_hits = []
for p in touched_tests:
    patch = subprocess.check_output(
        ['git', 'diff', '-U0', base_ref, '--', p], stderr=subprocess.DEVNULL
    ).decode('utf-8', errors='replace')
    for line in patch.splitlines():
        if line.startswith('+') and not line.startswith('+++'):
            code_line = line[1:]
            if skip_pat.search(code_line):
                skip_hits.append((p, code_line.strip()))

if skip_hits:
    print("FAIL: Newly added test skip/only marker(s) detected:", file=sys.stderr)
    for p, snippet in skip_hits[:10]:
        print(f"  - {p}: {snippet}", file=sys.stderr)
    print("Fix the underlying behavior instead of skipping or isolating tests.", file=sys.stderr)
    sys.exit(2)
PY
fi

# 7. Go formatting check (<1s)
UNFORMATTED=$(gofmt -l cmd internal tests ops)
if [ -n "$UNFORMATTED" ]; then
  echo "FAIL: Unformatted Go files detected (run gofmt -w):" >&2
  echo "$UNFORMATTED" >&2
  exit 2
fi

# 8. Go AST zero-deps, slice boundaries, file-size & complexity ratchet (<300ms)
if [ ! -x bin/harnesscheck ] || [ ops/harnesscheck/main.go -nt bin/harnesscheck ] || [ ops/harnesscheck/repo_checks.go -nt bin/harnesscheck ]; then
  mkdir -p bin && go build -o bin/harnesscheck ./ops/harnesscheck
fi
./bin/harnesscheck

# 9. Go compiler static vet on all non-empty packages
GO_PKGS=$(find cmd internal tests ops -name '*.go' -exec dirname {} \; 2>/dev/null | sort -u | sed 's|^|./|' || true)
if [ -n "$GO_PKGS" ]; then
  # shellcheck disable=SC2086
  go vet $GO_PKGS
fi

# 10. Portable skill kit line-cap, skill-rev & zero-private-IP gate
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

# 11. Execute standalone `## Verify` bash blocks in accepted ADRs (docs/adr/*.md)
if [ -d docs/adr ]; then
  python3 - <<'PY'
import pathlib, re, subprocess, sys

for adr in sorted(pathlib.Path('docs/adr').glob('*.md')):
    text = adr.read_text(encoding='utf-8', errors='replace')
    fm = re.match(r'^---\s*\n(.*?)\n---\s*\n', text, re.S)
    if fm and not re.search(r'^status:\s*accepted\b', fm.group(1), re.M):
        continue
    m = re.search(r'^##\s+Verify[^\n]*\n+```(?:bash|sh)\s*\n(.*?)```', text, re.M | re.S)
    if not m:
        continue
    cmd = m.group(1).strip()
    if not cmd:
        continue
    if 'verify-harness.sh' in cmd:
        print(f"FAIL: {adr} ## Verify must not recursively invoke verify-harness.sh", file=sys.stderr)
        sys.exit(2)
    res = subprocess.run(['bash', '-euo', 'pipefail', '-c', cmd])
    if res.returncode != 0:
        print(f"FAIL: ADR verification failed in {adr}", file=sys.stderr)
        sys.exit(2)
PY
fi

if [ "${1:-}" = "--all" ] && [ -x extras/gemini-auto/ops/verify-harness.sh ]; then
  ./extras/gemini-auto/ops/verify-harness.sh
fi

echo "OK: All change-time harness checks passed."
