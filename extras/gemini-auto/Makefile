.PHONY: test check sync-skills snapshot

PYTHON ?= python3

test:
	$(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

check:
	./ops/verify-harness.sh

sync-skills:
	./gtask sync-skills pack --sync-local
	./gtask sync-skills push --all-online

snapshot:
	./gtask snapshot --json
