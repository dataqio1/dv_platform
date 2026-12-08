# Developer task runner. These mirror the CI blocking gates, so a green `make test`
# locally means CI will pass. Run inside the project virtualenv (python/pytest on PATH).

.PHONY: help test test-backend test-frontend test-live lint

help:
	@echo "make test           - backend + frontend tests (what CI blocks on)"
	@echo "make test-backend   - pytest, excluding the live warehouse tests (hermetic, no creds)"
	@echo "make test-frontend  - tsc type-check + Vite build + vitest"
	@echo "make test-live      - include tests/live (needs DVP_LIVE_* env + a desktop store)"
	@echo "make lint           - ruff (backend) + tsc type-check (frontend)"

# The two blocking CI gates, runnable in one shot.
test: test-backend test-frontend

# Hermetic: tests/live self-skip without creds, but excluding them keeps the run fast + offline.
test-backend:
	python -m pytest --ignore=tests/live -q

# `npm run build` = strict tsc (noUnusedLocals/Parameters) then the Vite bundle; vitest = unit tests.
test-frontend:
	cd frontend && npm run build && npm run test

# Real Snowflake/Oracle/S3. Export DVP_LIVE_SF_CONN / DVP_LIVE_ORACLE_CONN / … first;
# anything unset self-skips, so this is safe to run anywhere.
test-live:
	python -m pytest -q

# The Spark engine tests — need a working JVM/Spark. Excluded from the default run.
test-spark:
	python -m pytest -m spark -q

lint:
	ruff check src tests
	cd frontend && npm run build
