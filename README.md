# funding-arb

[![ci](https://github.com/flatdelta/funding-arb/actions/workflows/ci.yml/badge.svg)](https://github.com/flatdelta/funding-arb/actions/workflows/ci.yml)

Delta-neutral funding-rate arbitrage on perpetual futures: hold a long and a
short perpetual on the same symbol across two venues and collect the
funding-rate spread while the price exposure nets out.

The repository is a complete system rather than a script: a market-data
daemon, a trading engine that runs the same code in backtest, dry-run, shadow,
testnet and live modes, a backtester, an independent exposure guardian, a REST
API and an observability stack.

## Supported venues

Venue profiles ship for 20 venues, centralised and decentralised:

| Centralised | Decentralised |
| --- | --- |
| Binance, Bybit, OKX, Bitget, Gate, KuCoin, MEXC, BingX, HTX, Phemex, CoinW, Backpack | Hyperliquid, Aster, Lighter, edgeX, Extended, Pacifica, ApeX, dYdX |

Most venues go through [ccxt](https://github.com/ccxt/ccxt) behind a
per-venue profile; Aster v3, Hyperliquid and edgeX have native clients and
signers.

## Components

| Directory | What it does |
| --- | --- |
| `bot/` | Trading engine (Clean Architecture, DDD): scan, gate ladder, paired entry, funding accrual, exit ladder. One code base for live, dry-run and shadow. Dry-run keeps a simulated capital book per venue, including the cost of moving margin between venues. |
| `backtester/` | Standalone simulator over collected history, with multiprocess parameter sweeps. |
| `data_daemon/` | Market-data collection: funding rates, price history, latest marks and order-book depth under per-venue request budgets, stored as Parquet. |
| `guardian/` | Independent exposure guardian: compares what every venue holds with what the database believes, and the venues with each other. Halts the bot on a mismatch. |
| `treasury/` | Capital model: transfer policy, cheapest-path search over a table of lanes between venues, the persistence schema and the funding-intent contract the bot writes to. See [What is not included](#what-is-not-included). |
| `api/` | REST API for dashboards: positions, PnL, capital snapshots, movements, shadow comparisons, health. |
| `shared/` | Cross-process contracts: market-data schema, heartbeats, logging, venue descriptors. |
| `observability/` | VictoriaMetrics, VictoriaLogs, Alloy and Grafana with dashboards and alert rules. |
| `deployment/` | Dockerfile and Docker Compose projects. |

## Getting started

Requirements: Python 3.14, [uv](https://docs.astral.sh/uv/), Docker with
Compose, and PostgreSQL (the compose file brings its own).

```bash
uv sync                    # install dependencies
uv run pytest              # run the test suite
```

### Dry-run

Dry-run trades on public quotes with simulated fills and needs no exchange
credentials. It needs a PostgreSQL database and market data from the daemon.

```bash
# a local database: the processes default to funding_bot / funding_bot on localhost:5432
docker run -d --name funding-arb-pg -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=funding_bot -e POSTGRES_PASSWORD=funding_bot -e POSTGRES_DB=funding_bot \
  postgres:18-alpine

cp examples/config.dry_run.example.json config.dry_run.json
mkdir -p data_ccxt logs                                       # runtime directories, untracked
uv run python -m scripts.build_dry_run_routes                 # lanes table for the simulated treasury
uv run alembic upgrade head                                   # engine schema

uv run python -m data_daemon --config config_daemon.json      # collect market data (keep it running)
uv run python -m bot run config.dry_run.json                  # the dry-run engine, in a second terminal
```

The engine and the migrations take the database from the `DATABASE_URL`
environment variable; set it to use another database. Processes started this
way do not read `.env` files: those belong to the Compose setup below.

In `config.dry_run.json`, `dry_run_venue_balances` holds the simulated starting
balance per venue and `dry_run_capital_epoch` is the moment those balances
start to count; set the epoch to the time of your first run. The engine trades
on what the data daemon has collected, so let the daemon run before expecting
entries.

### Docker

`deployment/docker-compose.yml` runs every process as a Compose service, and
the `Makefile` wraps it in targets (`make help`). The targets assume one host
that runs several modes side by side, each as its own Compose project with its
own env file (`.env.dry_run`, `.env.testnet`, `.env.live`).

### Backtest

```bash
uv run python -m backtester run config.dry_run.json --days 14
```

### Live

Live trading needs credentials for every venue you enable (see
`examples/.env.live.example`), your own deposit addresses in
`config_treasury_routes.json`. Run
`python -m bot.scripts.preflight_live` first, and start on a testnet or with
the smallest size a venue accepts.

## Configuration

| File | Purpose |
| --- | --- |
| `config.live.json` | Engine settings: venues, sizing, gates, exits. Loaded and validated by `bot/infrastructure/config/loader.py`. |
| `examples/config.dry_run.example.json` | The same, plus simulated per-venue balances. |
| `config_daemon.json` | Venues and budgets for the data daemon. |
| `config_treasury_routes.json` | Lanes between venues: fees, limits, latency. Deposit addresses are placeholders. |
| `config_guardian.json` | Exposure guardian thresholds. |
| `.env.example`, `examples/.env.*` | Environment templates. Populated env files hold secrets and stay untracked. |

## What is not included

- The treasury executor: the processes that actually withdraw, bridge and
  deposit between venues. The repository ships the capital model, the schema,
  the funding-intent contract and the simulated treasury that dry-run uses.
  The executor is available separately under a commercial license; open an
  issue to ask.
- Research and one-off operator tooling.

## Development

```bash
make check                       # format, lint, tests
uv run pre-commit run -a         # the full gate that CI runs
```

The gate is ruff, mypy in strict mode, codespell, detect-secrets, compose
linting and pytest. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Risk

This software places real orders with real money when run live. Perpetual
futures can be liquidated, venues can halt withdrawals, delist a market or
fail, and software has bugs. Nothing in this repository is financial advice or
a promise of any return. You are responsible for your own keys, capital and
compliance with the rules of your jurisdiction and of each venue.

## License

Copyright (C) 2026 the flatdelta authors.

Licensed under the GNU Affero General Public License, version 3 or later; see
[LICENSE](LICENSE). If you run a modified version as a network service, the
AGPL requires you to offer its source to the users of that service. A
commercial license is available for uses the AGPL does not fit; open an issue
to ask.
