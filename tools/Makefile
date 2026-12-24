PYTHON ?= python3
TOOL_DIRS := agy-session-extract pi-session-extract hc-run-bundle hc-session

.PHONY: check test

check:
	@for f in hc-session/*.sh; do sh -n "$$f" || exit 1; done
	@if command -v shellcheck >/dev/null 2>&1; then shellcheck hc-session/*.sh; fi
	@$(PYTHON) -m py_compile $(wildcard */*.py)

test:
	@for d in $(TOOL_DIRS); do \
		echo "=== Testing $$d ==="; \
		$(PYTHON) -m unittest discover -s "$$d" -p 'test_*.py' || exit 1; \
	done
