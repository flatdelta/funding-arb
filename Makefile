export GIT_REVISION ?= $(shell git rev-parse --short=12 HEAD)$(shell git diff --quiet 2>/dev/null || echo -dirty)

# polars bundles jemalloc, which holds freed pages for 10 s before returning
# them. Over a month-long backtest that retention is the memory profile -
# memray puts 57% of the peak in `_rjem_je_*` frames, and zeroing both decays
# took a measured run from 10.48 GB peak / 10.24 GB final to 8.35 / 6.91 (-20%
# / -32%), no code change.
BT_ALLOC_ENV := _RJEM_MALLOC_CONF=dirty_decay_ms:0,muzzy_decay_ms:0

.DEFAULT_GOAL := help
SHELL := /bin/bash

RUFF_CFG := ruff.toml
MYPY_CFG := .styleconfigs/mypy.ini
SRC := bot backtester data_daemon api treasury guardian

# Quality

.PHONY: fmt lint fix test test-v test-cov check
fmt: ## Format code
	uv run ruff format --config $(RUFF_CFG) $(SRC)
lint: ## Lint + type check
	uv run ruff check --config $(RUFF_CFG) $(SRC)
	uv run mypy --config-file $(MYPY_CFG)
fix: ## Auto-fix lint errors
	uv run ruff check --fix --config $(RUFF_CFG) $(SRC)
test: ## Run tests
	uv run pytest bot/tests/ backtester/tests/ data_daemon/tests/ api/tests/ guardian/tests/ -x --tb=short -q
test-v: ## Run tests verbose
	uv run pytest bot/tests/ backtester/tests/ data_daemon/tests/ api/tests/ guardian/tests/ -v --tb=long
test-cov: ## Tests with coverage (fails below 100%)
	uv run pytest --cov --cov-report=term-missing --cov-fail-under=100
check: fmt lint test-cov ## Full CI check (lint + 100%-coverage gate)

# Pre-commit

.PHONY: pre-commit hooks
pre-commit: ## Run all pre-commit hooks
	uv run pre-commit run -a
hooks: ## Install pre-commit hooks
	uv run pre-commit install
	uv run pre-commit install --hook-type commit-msg

# Database

.PHONY: db-upgrade db-revision db-migrate db-backup-now db-backup-list db-restore
db-upgrade: ## Alembic upgrade head (uses current .env)
	uv run alembic upgrade head
db-revision: ## New migration (make db-revision MSG="add foo")
	uv run alembic revision --autogenerate -m "$(MSG)"
db-migrate: ## Migrate legacy state JSON to SQLite
	uv run python -m bot migrate
db-backup-now: ## Trigger an immediate pg_dump (out-of-schedule)
	docker compose -f deployment/docker-compose.yml exec postgres-backup /backup.sh
db-backup-list: ## List recent backups in the postgres_backups volume
	docker compose -f deployment/docker-compose.yml exec postgres-backup ls -lah /backups/daily /backups/weekly /backups/monthly 2>/dev/null
db-restore: ## Restore from a backup file (FILE=daily/funding_bot-YYYYMMDD-HHMMSS.sql.gz)
	@test -n "$(FILE)" || (echo "Usage: make db-restore FILE=daily/<dump>.sql.gz" && exit 1)
	@bash scripts/restore_postgres.sh "$(FILE)"

# Run locally (outside docker)

.PHONY: run backtest
run: ## Run trading bot (uses .env + config.json)
	uv run python -m bot run config.json
backtest: ## Backtest (make backtest DAYS=19)
	env $(BT_ALLOC_ENV) uv run python -m backtester run config.json --days $(or $(DAYS),19)

# Docker: parallel-capable mode targets
# Each mode runs as its own docker compose project (-p <mode>), so multiple
# modes can run simultaneously on one host. Container names auto-generate as
# `<mode>-bot-1`, `<mode>-funding-data-daemon-1`, etc.

.PHONY: up-dry up-testnet up-live up-shadow down-dry down-testnet down-live down-shadow logs-shadow
.PHONY: logs-dry logs-testnet logs-live status

up-dry: ## Start dry-run bot (project: dry_run)
	@test -f .env.dry_run || (echo "Error: .env.dry_run not found." && exit 1)
	cd deployment && docker compose --env-file ../.env.dry_run -p dry_run up -d bot

up-shadow: ## Start shadow bot (project: shadow) - mirrors live trades in sim
	@test -f .env.shadow || (echo "Error: .env.shadow not found. cp examples/.env.shadow.example .env.shadow (and examples/config.shadow.json.example config.shadow.json) first" && exit 1)
	cd deployment && docker compose --env-file ../.env.shadow -p shadow up -d bot

down-shadow: ## Stop shadow bot (mirrors close late on restart via reconcile)
	cd deployment && docker compose --env-file ../.env.shadow -p shadow down

logs-shadow: ## Follow shadow bot logs
	cd deployment && docker compose --env-file ../.env.shadow -p shadow logs -f bot

up-testnet: ## Start testnet bot (project: testnet)
	@test -f .env.testnet || (echo "Error: .env.testnet not found. Copy from examples/ first." && exit 1)
	cd deployment && docker compose --env-file ../.env.testnet -p testnet up -d bot

up-live: ## Start LIVE bot (project: live) - REAL MONEY
	@test -f .env.live || (echo "Error: .env.live not found. cp examples/.env.live.example .env.live first" && exit 1)
	cd deployment && docker compose --env-file ../.env.live -p live up -d bot

down-dry: ## Stop dry-run bot
	cd deployment && docker compose --env-file ../.env.dry_run -p dry_run down
down-testnet: ## Stop testnet bot
	cd deployment && docker compose --env-file ../.env.testnet -p testnet down
down-live: ## Stop LIVE bot (existing positions keep running on exchange until closed)
	cd deployment && docker compose --env-file ../.env.live -p live down

logs-dry: ## Follow dry-run logs
	cd deployment && docker compose --env-file ../.env.dry_run -p dry_run logs -f bot
logs-testnet: ## Follow testnet logs
	cd deployment && docker compose --env-file ../.env.testnet -p testnet logs -f bot
logs-live: ## Follow LIVE logs
	cd deployment && docker compose --env-file ../.env.live -p live logs -f bot

status: ## Show running bot containers across all modes
	@docker ps --filter "name=-bot-" --format "table {{.Names}}\t{{.Status}}\t{{.RunningFor}}"

# Docker: shared infra (postgres + backup + daemon)
# Single shared `deployment` project hosts the long-lived infra used by every
# mode: postgres (state), postgres-backup (pg_dump cron), and the
# funding-data-daemon (market-data writer). `make up-live` / `up-dry` /
# `up-api` connect to these via the external `funding_arb_network` and must not
# spawn duplicates - see compose `profiles: [deployment]` on
# postgres/postgres-backup and `required: false` on bot/api depends_on.

.PHONY: up-deployment down-deployment logs-deployment
up-deployment: ## Start shared infra: postgres + postgres-backup + funding-data-daemon
	@test -f .env.live || (echo "Error: .env.live not found." && exit 1)
	docker network inspect $${ARB_NETWORK:-funding_arb_network} >/dev/null 2>&1 || docker network create $${ARB_NETWORK:-funding_arb_network}
	cd deployment && docker compose --env-file ../.env.live -p deployment \
		--profile deployment --profile daemon \
		up -d postgres postgres-backup funding-data-daemon
down-deployment: ## Stop shared infra (DESTRUCTIVE for new positions - bots lose state store)
	cd deployment && docker compose --env-file ../.env.live -p deployment \
		--profile deployment --profile daemon down
logs-deployment: ## Follow shared-infra logs (postgres + backup + daemon)
	cd deployment && docker compose --env-file ../.env.live -p deployment \
		--profile deployment --profile daemon logs -f

# Docker: shared data daemon (legacy, prefer up-deployment)
# Standalone daemon-only target. Most ops should use `up-deployment`, which
# bundles the daemon with postgres under one project.

.PHONY: up-daemon down-daemon logs-daemon
up-daemon: ## Start funding data daemon (shared across modes)
	cd deployment && docker compose -p daemon --profile daemon up -d funding-data-daemon
down-daemon: ## Stop funding data daemon
	cd deployment && docker compose -p daemon --profile daemon down
logs-daemon: ## Follow daemon logs
	cd deployment && docker compose -p daemon --profile daemon logs -f funding-data-daemon

.PHONY: up-api down-api logs-api
up-api: ## Start funding dashboard REST API + Traefik
	docker network inspect $${TRAEFIK_NETWORK:-traefik} >/dev/null 2>&1 || docker network create $${TRAEFIK_NETWORK:-traefik}
	cd deployment && docker compose -p api --profile api up -d traefik funding-api
down-api: ## Stop funding dashboard REST API + Traefik
	cd deployment && docker compose -p api --profile api down
logs-api: ## Follow API logs (funding-api only; use `docker logs api-traefik-1` for Traefik)
	cd deployment && docker compose -p api --profile api logs -f funding-api

# Docker: one-off tools per mode

MODE ?= dry_run
.PHONY: migrate-run backtest-run
migrate-run: ## Alembic upgrade head in docker (make migrate-run MODE=live)
	cd deployment && docker compose --env-file ../.env.$(MODE) -p $(MODE)-tools --profile tools run --rm --build migrate
backtest-run: ## Backtest in docker (make backtest-run MODE=dry_run)
	cd deployment && docker compose --env-file ../.env.$(MODE) -p $(MODE)-tools --profile tools run --rm --build backtest

# Docker: treasury (coordinator observe + executor real-withdrawals)
.PHONY: treasury-migrate
treasury-migrate: ## Apply treasury migrations in docker (make treasury-migrate MODE=live)
	# --build is required: ``run`` reuses cached images, so a stale migrate image
	# would silently skip new revisions and report success.
	cd deployment && docker compose --env-file ../.env.$(MODE) -p $(MODE)-tools --profile tools run --rm --build treasury-migrate
# Docker: exposure guardian
.PHONY: up-guardian down-guardian logs-guardian guardian-once guardian-replay
up-guardian: ## Start the exposure guardian (own project, guardian profile)
	@test -f .env.live || (echo "Error: .env.live not found." && exit 1)
	@test -f config_guardian.json || (echo "Error: config_guardian.json not found." && exit 1)
	@# Same heartbeat-dir owner trap as up-treasury (see comment there).
	@mkdir -p logs_guardian
	@[ "$$(stat -c %u logs_guardian)" = "$$(id -u)" ] || sudo chown -R $$(id -u):$$(id -g) logs_guardian
	cd deployment && docker compose --env-file ../.env.live -p guardian --profile guardian up -d --build exposure-guardian
down-guardian: ## Stop the exposure guardian
	cd deployment && docker compose --env-file ../.env.live -p guardian --profile guardian down
logs-guardian: ## Follow exposure guardian logs
	cd deployment && docker compose --env-file ../.env.live -p guardian --profile guardian logs -f exposure-guardian
guardian-once: ## One read-only poll inside the running guardian container (no halt, no Telegram)
	docker exec guardian-exposure-guardian-1 python -m guardian once --no-halt --no-telegram
guardian-replay: ## Replay the recorded scenarios through the guardian's diff
	uv run python -m guardian replay guardian/tests/fixtures/scenarios/*.json

up-observability: ## Start observability stack (VM+VL+Alloy+Grafana+node-exporter+cAdvisor)
	@test -f observability/.env || (echo "Error: observability/.env not found. cp observability/.env.example observability/.env first" && exit 1)
	cd observability && docker compose --env-file .env -p observability up -d
up-observability-business: ## Start business exporters (sql/json - the only feet in the trading network)
	@test -f observability/.env || (echo "Error: observability/.env not found." && exit 1)
	@test -f observability/secrets/api_token || (echo "Error: observability/secrets/api_token not found (copy of FUNDING_API_BEARER_TOKEN)." && exit 1)
	@docker network inspect $${ARB_NETWORK:-funding_arb_network} >/dev/null 2>&1 || (echo "Error: trading network absent - run make up-deployment first (this stack is a guest, not the owner)." && exit 1)
	cd observability && docker compose --env-file .env -p observability --profile business up -d
down-observability: ## Stop observability stack (trading unaffected)
	cd observability && docker compose --env-file .env -p observability down
logs-observability: ## Follow observability logs
	cd observability && docker compose --env-file .env -p observability logs -f

# Run the end-to-end outbox smoke from INSIDE the running coordinator container
# so the DB hostname (postgres) resolves on the docker network. Pass DEST/AMOUNT
# on the command line; CONFIRM=1 to actually submit. Default: dry-run.
#   make treasury-smoke-e2e DEST=okx AMOUNT=5
#   make treasury-smoke-e2e DEST=okx AMOUNT=5 CONFIRM=1

# Operator controls
# Halt files per-mode; explicit targets avoid "which mode?" ambiguity when
# multiple are running in parallel.

.PHONY: halt-dry halt-testnet halt-live resume-dry resume-testnet resume-live
halt-dry: ## Halt dry-run bot
	@touch data_ccxt/halt_dry_run && echo "✓ dry_run halted"
halt-testnet: ## Halt testnet bot
	@touch data_ccxt/halt_testnet && echo "✓ testnet halted"
halt-live: ## Halt LIVE bot
	@touch data_ccxt/halt_live && echo "✓ live halted. Existing positions continue; new entries blocked."
resume-dry: ## Resume dry-run bot
	@rm -f data_ccxt/halt_dry_run && echo "✓ dry_run resumed"
resume-testnet: ## Resume testnet bot
	@rm -f data_ccxt/halt_testnet && echo "✓ testnet resumed"
resume-live: ## Resume LIVE bot
	@rm -f data_ccxt/halt_live && echo "✓ live resumed"

# Build / Cleanup

.PHONY: build clean
build: ## Rebuild Docker images
	cd deployment && docker compose build
clean: ## Remove caches
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .mypy_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true

# Help

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-18s\033[0m %s\n", $$1, $$2}'
