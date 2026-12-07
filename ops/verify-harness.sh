#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 -m py_compile app/supervisor.py app/tab_pool.py app/state_store.py app/cdp_client.py gauto ops/harnesscheck.py tests/test_supervisor_unit.py
node --check app/page_reflex.js
python3 ops/harnesscheck.py
python3 -m unittest discover -s tests -p "test_*.py" -v
