#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 -m py_compile app/*.py gauto gswarm ghistory gtask swarm/*.py history/*.py task/*.py ops/harnesscheck.py tests/*.py
for f in extension/*.js; do
  node --check "$f"
done
python3 ops/harnesscheck.py
python3 -m unittest discover -s tests -p "test_*.py" -v
