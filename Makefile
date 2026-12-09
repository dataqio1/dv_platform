# Developer task runner. These mirror the CI blocking gates, so a green `make test` locally means
# CI will pass. Uses the project virtualenv automatically when present (./.venv), else `python` — so
# it works both locally (no need to activate) and in CI (deps installed in the runner's python).

PYTHON := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python)

.PHONY: help test test-backend test-frontend test-live test-spark lint

help:
	@echo "make test           - backend + frontend tests (what CI blocks on)"
	@echo "make test-backend   - pytest, excluding the live warehouse tests (hermetic, no creds)"
	@echo "make test-frontend  - tsc type-check + Vite build + vitest"
	@echo "make test-live      - include tests/live (needs DVP_LIVE_* env + a desktop store)"
	@echo "make test-spark     - the Spark engine tests (needs a JVM/Spark)"
	@echo "make lint           - ruff (backend) + tsc type-check (frontend)"
	@echo "(using python: $(PYTHON))"

# The two blocking CI gates, runnable in one shot.
test: test-backend test-frontend

# Hermetic: tests/live self-skip without creds, but excluding them keeps the run fast + offline.
# `python -m pytest` (not the bare console script) puts the repo root on sys.path so cross-test
# helper imports resolve — the same invocation CI uses.
test-backend:
	$(PYTHON) -m pytest --ignore=tests/live -q

# `npm run build` = strict tsc (noUnusedLocals/Parameters) then the Vite bundle; vitest = unit tests.
test-frontend:
	cd frontend && npm run build && npm run test

# Real Snowflake/Oracle/S3. Export DVP_LIVE_SF_CONN / DVP_LIVE_ORACLE_CONN / … first;
# anything unset self-skips, so this is safe to run anywhere.
test-live:
	$(PYTHON) -m pytest -q

# The Spark engine tests — need a working JVM/Spark. Excluded from the default run.
test-spark:
	$(PYTHON) -m pytest -m spark -q

lint:
	$(PYTHON) -m ruff check src tests
	cd frontend && npm run build
