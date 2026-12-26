<p align="center">
  <img src=".github/assets/logo.png" alt="funding-arb" width="640">
</p>

<p align="center">
  <a href="https://github.com/flatdelta/funding-arb/actions/workflows/ci.yml"><img src="https://github.com/flatdelta/funding-arb/actions/workflows/ci.yml/badge.svg" alt="ci"></a>
  <img src="https://img.shields.io/badge/coverage-100%25%20enforced-brightgreen" alt="coverage: 100% enforced">
  <img src="https://img.shields.io/badge/mypy-strict-blue" alt="mypy: strict">
  <img src="https://img.shields.io/badge/python-3.14-blue" alt="python 3.14">
  <a href="https://github.com/flatdelta/funding-arb/releases"><img src="https://img.shields.io/github/v/release/flatdelta/funding-arb" alt="release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue" alt="license: AGPL-3.0-or-later"></a>
</p>

Cross-exchange funding rate arbitrage on perpetual futures: hold a long and a
short perpetual on the same symbol on two venues and collect the difference
between their funding rates while the price exposure nets out (delta-neutral).

The repository is a system, not a script: a market-data daemon, a trading
engine, a backtester, an independent exposure guardian, a REST API and an
observability stack, for 20 centralised and decentralised venues.

> **Scope.** The transfer executor, the processes that withdraw, bridge and
> deposit capital between venues, is not in this repository. It is available
> under a commercial license. Everything else, including the capital model and
> the simulated treasury that dry-run uses, is here under the AGPL. See
> [What is not included](#what-is-not-included).

## How it fits together

```mermaid
flowchart LR
    venues[("20 venues<br/>12 CEX, 8 DEX")]
    daemon["data_daemon<br/>funding, prices, depth"]
    store[("Parquet store")]
    engine["engine<br/>scan, gates, paired entry, exits"]
    db[("PostgreSQL")]
    guardian["guardian<br/>venues vs database"]
    api["REST API"]
    dashboard["local dashboard<br/>spreads, book, entries, collector"]
    backtester["backtester"]
    executor["transfer executor<br/>(not included)"]

    venues -- public data --> daemon --> store --> engine
    store --> backtester
    store --> dashboard
    engine -- orders --> venues
    engine <--> db
    guardian -- reads positions --> venues
    guardian -- reads the book --> db
    guardian -- halt file --> engine
    db --> api
    engine -. funding intents .-> executor
```

| Directory | What it does |
| --- | --- |
| `bot/` | Trading engine: scan, gate ladder, paired entry, funding accrual, exit ladder. Dry-run keeps a simulated capital book per venue, including the cost of moving margin between venues. |
| `backtester/` | Simulator over collected history, with multiprocess parameter sweeps. |
| `data_daemon/` | Market-data collection: funding rates, price history, latest marks and order-book depth under per-venue request budgets, stored as Parquet. |
| `guardian/` | Independent exposure guardian. See [Modes and terms](#modes-and-terms). |
| `treasury/` | Capital model: transfer policy, cheapest-path search over a table of lanes between venues, the persistence schema and the funding-intent contract the engine writes to. |
| `api/` | REST API for dashboards: positions, PnL, capital snapshots, movements, shadow comparisons, health. Also the local dashboard (`python -m api.dashboard`): funding spreads, the dry-run book, the last scan for entries, the state of the collector. |
| `shared/` | Cross-process contracts: market-data schema, heartbeats, logging, venue descriptors. |
| `observability/` | VictoriaMetrics, VictoriaLogs, Alloy and Grafana with dashboards and alert rules. |
| `deployment/` | Dockerfile and Docker Compose projects. |

## What is different

Each point names the place where you can check it.

1. **Twenty venues behind one engine.** 12 centralised and 8 decentralised
   venues have a profile (`bot/infrastructure/exchanges/profiles/`). Market
   data and dry-run cover all 20; 13 have a live order gateway
   (see [Supported venues](#supported-venues)).
2. **The same rules in every mode.** The backtester imports the engine's own
   scorer, entry filter, exit policy and sizing from `bot/domain/services/`
   instead of re-implementing them. Dry-run, shadow, testnet and live are one
   engine with a different gateway (`bot/application/trading_mode.py`).
3. **Dry-run has a capital book.** Each venue starts with its own simulated
   balance (`dry_run_venue_balances`). Margin is checked per venue, and moving
   it between venues goes through a lanes table with a fee, a minimum and a
   delay per lane (`bot/infrastructure/treasury/simulated_treasury.py`). A
   simulated entry can fail for lack of margin on one venue, as a real one
   does.
4. **A separate process checks the engine.** The guardian reads positions from
   the venues in its own process, compares them with the database and the two
   legs with each other, and halts the engine on a mismatch (`guardian/`).
   Recorded snapshots can be replayed through the same code
   (`guardian/application/replay.py`).
5. **Observability is part of the repository.** `observability/` holds the
   Compose project, 5 Grafana dashboards and 19 alert rules for
   infrastructure, liveness, trading and treasury.
6. **The gate is strict.** mypy in strict mode, ruff, and a test suite that
   fails under 100% line and branch coverage (`.pre-commit-config.yaml`). CI
   also builds the image and runs the quickstart below from a clean checkout
   (`.github/workflows/ci.yml`).

## Supported venues

| | Centralised | Decentralised |
| --- | --- | --- |
| Live orders, dry-run, market data | Binance, Bybit, OKX, Bitget, Gate, KuCoin, MEXC, BingX, Phemex | Hyperliquid, Aster, Lighter, edgeX |
| Dry-run and market data | HTX, CoinW, Backpack | Extended, Pacifica, ApeX, dYdX |

Most venues go through [ccxt](https://github.com/ccxt/ccxt) behind a per-venue
profile; Aster v3, Hyperliquid and edgeX have native clients and signers.

## Quickstart

Requirements: Docker with Compose. No API keys, no `.env` file.

```bash
git clone https://github.com/flatdelta/funding-arb.git
cd funding-arb
docker compose -f deployment/docker-compose.quickstart.yml up --build
```

This builds the image and starts PostgreSQL, a one-shot setup step (the lanes
table and the database schema), the data daemon, the engine in dry-run on the
example config and the local dashboard. It uses its own Compose project and
volumes. The first build takes a few minutes.

A minute or two after the start the daemon has a funding sample from every
venue it can reach. Open <http://127.0.0.1:8765>:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/spreads-dark.png">
    <img src=".github/assets/spreads-light.png" alt="Funding spreads page: for each coin the venue to be long on, the venue to be short on, the spread now and its average" width="880">
  </picture>
</p>

Each row is a coin: the venue with the lowest funding rate, the venue with the
highest, and the rates of all the others between them. The page also shows the
average of the same spread over the collected history, up to 72 hours, and how
many hours that average takes to cover the taker fees. It ranks rates and does
not say which pairs are worth trading: most wide spreads are short spikes.
The averages in the screenshot cover the full 72 hours; on a fresh install they
start from the first sample.

The dashboard has three more pages:

- **Dry-run book**: open and closed positions, the result split into price,
  funding, trading fees and transfers, and the simulated capital per venue. A
  click on an open position shows both of its legs. The page is empty until the
  engine opens its first position.
- **Entries**: how many combinations of a coin and two venues the last scan
  left out at each check, what stopped the candidates that remained, and the
  refusals of the last 7 days. This is the page to open when the engine opens
  nothing.
- **Collector**: which venues the daemon gets data from, how old that data is,
  and how many hours of history it has.

The dashboard has no login and is published on `127.0.0.1` only. The book and
the entries are served only for a config with `trading_mode` set to `dry_run`,
and only while every order in the database is a simulated one. If port 8765 is taken, set
`DASHBOARD_PORT` before `docker compose up`.

To see what the daemon has collected per venue, in a second terminal:

```bash
docker compose -f deployment/docker-compose.quickstart.yml exec daemon \
  python -m data_daemon --config config_daemon.json coverage
```

<p align="center">
  <img src=".github/assets/quickstart.png" alt="Markets collected per venue after the first cycle" width="720">
</p>

The table is perpetual markets per venue; the last number is how many symbols
trade on two or more venues, which is the set the engine can pair. The figures
are from one run and change with the market. A venue your network cannot reach
is missing from the table, and the engine refuses its symbols.

The engine opens a simulated position only when a pair passes its entry rules,
and those rules need history: with the example config, at least 14 hours of
collected funding rates (`min_rate_history_hours`). Until then it scans and
waits, so leave the stack running. Whether a pair passes after that depends on
the market.

`Ctrl+C` stops the stack. To remove the containers and the collected data:

```bash
docker compose -f deployment/docker-compose.quickstart.yml down -v
```

### Without Docker

Requirements: Python 3.14, [uv](https://docs.astral.sh/uv/) and a PostgreSQL
database.

```bash
uv sync                                                       # install dependencies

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
uv run python -m api.dashboard                                # the dashboard on 127.0.0.1:8765, in a third
```

For the book and the entries start the dashboard with two variables: `DATABASE_URL`, the
engine's database, and `FUNDING_API_ENGINE_CONFIG_PATH=config.dry_run.json`.

The engine and the migrations take the database from the `DATABASE_URL`
environment variable; set it to use another database. Processes started this
way do not read `.env` files: those belong to the Compose setup.

In `config.dry_run.json`, `dry_run_venue_balances` holds the simulated starting
balance per venue and `dry_run_capital_epoch` is the moment those balances
start to count; set the epoch to the time of your first run.

### Full deployment

`deployment/docker-compose.yml` runs every process as a Compose service, and
the `Makefile` wraps it in targets (`make help`). The targets assume one host
that runs several modes side by side, each as its own Compose project with its
own env file (`.env.dry_run`, `.env.testnet`, `.env.live`).

## Modes and terms

| Term | Meaning |
| --- | --- |
| Backtest | The engine's rules replayed over the history your daemon has collected: `uv run python -m backtester run config.dry_run.json --days 14`. |
| Dry-run | The live loop on public quotes with simulated fills and simulated balances. No credentials. |
| Shadow | A second engine that follows a live one. It listens to the live database, repeats every live entry and exit in simulation and records both results side by side. It measures how far simulated fills are from real ones. |
| Testnet | Real orders on a venue's test network, where the venue has one. |
| Live | Real orders with real money. |
| Guardian | A separate process. Every poll it reads the positions each venue reports and compares them with the engine's database, and the two legs of each position with each other. On a mismatch it writes the halt file, which stops the engine from opening positions, and notifies the operator. It closes positions itself only when `flatten_enabled` is set in `config_guardian.json`; the default is off. |
| Lane | One way to move capital from one venue to another, with its fee, limits and delay. `config_treasury_routes.json` is the table of lanes. |

## Live

Live trading needs credentials for every venue you enable (see
`examples/.env.live.example`) and your own deposit addresses in
`config_treasury_routes.json`. Run `python -m bot.scripts.preflight_live`
first, and start on a testnet or with the smallest size a venue accepts.

## Broker ids and fees

This project adds no broker, referral or builder code of its own to your
orders and receives no rebate from any venue.

[ccxt](https://github.com/ccxt/ccxt), which most centralised venues go
through, attaches its own identifier by default. The venue pays ccxt a share
of the fee it charged you; your fee is the same either way.

| Venue | What ccxt attaches | When |
| --- | --- | --- |
| Bybit | `Referer` header | POST requests |
| Bitget | `X-CHANNEL-API-CODE` header | every private request |
| Gate | `X-Gate-Channel-Id` header | every request, public ones included |
| KuCoin | `KC-API-PARTNER` headers | every private request |
| MEXC | `source` header | every private request |
| BingX | `X-SOURCE-KEY` header | every private request |
| Binance, OKX, Phemex | a prefix on the client order id | only when the caller sends no id; the engine always sends its own |

To remove the headers, set `CCXT_ATTRIBUTION=off` in the environment of the
engine and the daemon. The list and the switch are in
[`shared/ccxt_attribution.py`](shared/ccxt_attribution.py);
`bot/tests/unit/infrastructure/test_ccxt_attribution.py` builds a signed
request for each venue and checks both states.

No decentralised venue carries a surcharge. ccxt's default builder fee on
Lighter is switched off in the venue profile, and Hyperliquid, Aster and edgeX
orders go through native clients that set no builder code.

## Configuration

| File | Purpose |
| --- | --- |
| `config.live.json` | Engine settings: venues, sizing, gates, exits. Loaded and validated by `bot/infrastructure/config/loader.py`. |
| `examples/config.dry_run.example.json` | The same, plus simulated per-venue balances. |
| `config_daemon.json` | Venues and budgets for the data daemon. |
| `config_treasury_routes.json` | Lanes between venues: fees, limits, latency. Deposit addresses are placeholders. |
| `config_guardian.json` | Exposure guardian thresholds. |
| `.env.example`, `examples/.env.*` | Environment templates. Populated env files hold secrets and stay untracked. |

## Limits and risks

What the software does not do:

- It does not move capital between venues. The engine writes funding intents;
  without the executor you rebalance by hand or write your own.
- It has no historical backfill. The backtester and the entry rules work on
  what your own daemon has collected, so a fresh install has nothing to trade
  on for the first hours and nothing to backtest for the first days.
- Seven of the twenty venues have no live order gateway (see the table above).
- By default entries and exits are taker orders. Dry-run charges venue fees
  and fills at public quotes, but a simulated fill is not a real fill; shadow
  mode exists to measure the difference.
- Venue APIs change and venues restrict access by country. An adapter that
  worked last month can fail today, and a venue that cannot be read is skipped.

What can go wrong with money:

- The two legs sit on different venues with separate margin. A price move
  that is neutral overall can still liquidate one leg, because the gain on the
  other venue is not available as margin until it is transferred.
- Funding rates change sign. A position that collected funding can start
  paying it, and closing it costs fees and spread on both legs.
- Venues halt withdrawals, delist markets, change funding intervals and fail.
- Software has bugs, this software included.

This software places real orders with real money when run live. Nothing in
this repository is financial advice or a promise of any return. You are
responsible for your own keys, capital and compliance with the rules of your
jurisdiction and of each venue.

## What is not included

- The transfer executor: the processes that actually withdraw, bridge and
  deposit between venues. The repository ships the capital model, the schema,
  the funding-intent contract and the simulated treasury that dry-run uses.
  The executor is available separately under a commercial license; open an
  issue to ask.
- Research and one-off operator tooling.

## Development

```bash
uv sync                          # install dependencies
uv run pytest                    # the test suite
make check                       # format, lint, tests
uv run pre-commit run -a         # the full gate that CI runs
```

The gate is ruff, mypy in strict mode, codespell, detect-secrets, Dockerfile
and Compose linting and pytest with the coverage floor. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Questions and bugs

Ask questions and propose ideas in
[Discussions](https://github.com/flatdelta/funding-arb/discussions). Report
bugs in [issues](https://github.com/flatdelta/funding-arb/issues) and security
problems as described in [SECURITY.md](SECURITY.md).

## License

Copyright (C) 2026 the flatdelta authors.

Licensed under the GNU Affero General Public License, version 3 or later; see
[LICENSE](LICENSE). If you run a modified version as a network service, the
AGPL requires you to offer its source to the users of that service. A
commercial license is available for uses the AGPL does not fit; open an issue
to ask.
