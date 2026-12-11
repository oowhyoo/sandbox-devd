#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 -m py_compile app/supervisor.py app/tab_pool.py app/tab_health.py app/pool_sync.py app/state_store.py app/cdp_client.py app/cdp_port.py gauto ops/harnesscheck.py tests/test_supervisor_unit.py
for f in app/*.js extension/*.js; do
  node --check "$f"
done
python3 ops/harnesscheck.py
python3 -m unittest discover -s tests -p "test_*.py" -v
