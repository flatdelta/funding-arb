"""E2E Parity Test: DryRunFundingSimulator vs BacktestEngine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.funding.dry_run_funding_simulator import DryRunFundingSimulator
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from data_daemon.domain.models import FundingRateRecord, PriceRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import FUNDING_RATES_DIRNAME, PRICES_HOURLY_DIRNAME


# Constants

SYM = Symbol("TESTUSDT")
DEX = Exchange("testdex")
CEX = Exchange("testcex")
PAIR = ExchangePair(long_exchange=DEX, short_exchange=CEX, dex_side=ExchangeKind.DEX)

DEX_RATE_HOURLY = Decimal("0.0002")  # per hour
CEX_RATE_8H = Decimal("0.0001")  # per 8h -> 0.0000125/h
DEX_INTERVAL = 1
CEX_INTERVAL = 8

ENTRY_PRICE = Price.of("60000")
QTY = Quantity(Decimal("0.01"))

# Anchor at a clean UTC hour so settlements align predictably
ANCHOR = datetime(2026, 4, 15, 0, 0, tzinfo=UTC)
HOLD_HOURS = 24
OPENED_AT = ANCHOR - timedelta(hours=HOLD_HOURS)


# Synthetic parquet generation


def _write_synthetic_parquet(root: Path) -> tuple[Path, Path]:
    """Write rates + prices parquet datasets covering 48h before ANCHOR."""
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()

    funding_rows: list[FundingRateRecord] = []
    price_rows: list[PriceRecord] = []
    for h in range(48, -1, -1):
        ts = ANCHOR - timedelta(hours=h)
        funding_rows.extend(
            [
                # DEX: 1h interval, rate is hourly
                FundingRateRecord(
                    timestamp=ts,
                    symbol=str(SYM),
                    exchange=str(DEX),
                    rate=float(DEX_RATE_HOURLY),
                    rate_8h=float(DEX_RATE_HOURLY * 8),
                    interval_hours=DEX_INTERVAL,
                ),
                # CEX: 8h interval, rate is per-8h
                FundingRateRecord(
                    timestamp=ts,
                    symbol=str(SYM),
                    exchange=str(CEX),
                    rate=float(CEX_RATE_8H),
                    rate_8h=float(CEX_RATE_8H),
                    interval_hours=CEX_INTERVAL,
                ),
            ]
        )
        price_rows.extend(
            PriceRecord(timestamp=ts, symbol=str(SYM), exchange=str(exch), price=float(ENTRY_PRICE.value))
            for exch in (DEX, CEX)
        )
    writer.append_funding_rates(funding_rows)
    writer.append_prices(price_rows)
    return root / FUNDING_RATES_DIRNAME, root / PRICES_HOURLY_DIRNAME


# Fakes


class _FakeIntervalProvider:
    """Returns fixed intervals for our two test exchanges."""

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        if exchange == DEX:
            return DEX_INTERVAL
        return CEX_INTERVAL


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self._now = current

    def now(self) -> datetime:
        return self._now

    def advance(self, hours: int) -> None:
        self._now += timedelta(hours=hours)


class _FakeGateway:
    """Gateway that stores simulated funding set by DryRunFundingSimulator."""

    def __init__(self) -> None:
        self._funding: dict[str, Money] = {}

    def set_simulated_funding(self, symbol: Symbol, amount: Money) -> None:
        self._funding[str(symbol)] = amount

    async def fetch_funding(self, symbol: Symbol) -> Money:
        return self._funding.get(str(symbol), Money.zero())


class _FakePositionRepo:
    """Minimal async position repository."""

    def __init__(self) -> None:
        self._positions: dict[PositionId, Position] = {}

    async def save(self, pos: Position) -> None:
        self._positions[pos.id] = pos

    async def get(self, pid: PositionId) -> Position | None:
        return self._positions.get(pid)

    async def list_open(self):
        return [p for p in self._positions.values() if p.state == PositionState.OPEN]

    async def list_by_state(self, state):
        return [p for p in self._positions.values() if p.state == state]

    async def exists_open_for_symbol(self, symbol):
        return any(p.symbol == symbol and p.state == PositionState.OPEN for p in self._positions.values())


# Position factory


def _make_position() -> Position:
    pos = Position.new(symbol=SYM, pair=PAIR)
    pos.open(
        long_fill=LegFill(
            exchange=DEX.name,
            side=Side.LONG,
            price=ENTRY_PRICE,
            quantity=QTY,
        ),
        short_fill=LegFill(
            exchange=CEX.name,
            side=Side.SHORT,
            price=ENTRY_PRICE,
            quantity=Quantity(-QTY.value),
        ),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=OPENED_AT,
    )
    pos.pull_events()
    return pos


# Expected funding (analytical)


def _expected_funding() -> Decimal:
    """Analytical calculation of expected net funding."""
    dex_per = -QTY.value * ENTRY_PRICE.value * DEX_RATE_HOURLY * DEX_INTERVAL
    dex_total = dex_per * 24  # 24 hourly settlements

    cex_hourly = CEX_RATE_8H / 8
    neg_qty = -QTY.value
    cex_per = -(neg_qty) * ENTRY_PRICE.value * cex_hourly * CEX_INTERVAL
    cex_total = cex_per * 3  # 3 eight-hour settlements

    return dex_total + cex_total


# Live side: DryRunFundingSimulator


async def _run_live_side(rates_path: Path) -> Decimal:
    """Run DryRunFundingSimulator over 24h, return cumulative funding."""
    positions = _FakePositionRepo()
    pos = _make_position()
    await positions.save(pos)

    rate_repo = ParquetRateRepository(
        funding_path=str(rates_path),
        interval_provider=_FakeIntervalProvider(),
    )

    gateways = {
        DEX: _FakeGateway(),
        CEX: _FakeGateway(),
    }

    clock = _FakeClock(current=ANCHOR)

    simulator = DryRunFundingSimulator(
        positions=positions,
        rates=rate_repo,
        gateways=gateways,
        clock=clock,
    )

    # Single tick at ANCHOR - covers entire hold period (opened_at -> now)
    await simulator.tick()

    # DryRunFundingSimulator pushes to gateways; read the cumulative amounts
    dex_funding = await gateways[DEX].fetch_funding(SYM)
    cex_funding = await gateways[CEX].fetch_funding(SYM)

    return dex_funding.amount + cex_funding.amount


# Backtester side: _BacktestEngine._accrue_funding


async def _run_backtester_side(rates_path: Path) -> Decimal:
    """Run backtester's funding accrual on an identical position, return funding."""
    from backtester.engine.simulator import _settlement_times
    from backtester.engine.spread_cache import PrecomputedSpreads

    rate_repo = ParquetRateRepository(
        funding_path=str(rates_path),
        interval_provider=_FakeIntervalProvider(),
    )

    # Build a minimal spread cache for rate_at_time lookups
    spread_cache = PrecomputedSpreads()
    await spread_cache.build(
        symbols=[SYM],
        pairs=[PAIR],
        rate_repo=rate_repo,
        until=ANCHOR,
        lookback_days=3,
    )

    # Replicate the backtester's _accrue_funding logic directly (same formula as
    # _BacktestEngine._accrue_funding but without full engine setup)
    pos = _make_position()
    interval_provider = _FakeIntervalProvider()

    for leg_exch, leg in [
        (PAIR.long_exchange, pos.long_leg),
        (PAIR.short_exchange, pos.short_leg),
    ]:
        assert leg is not None
        iv = await interval_provider.get(SYM, leg_exch)
        settlements = _settlement_times(OPENED_AT, ANCHOR, iv)
        for st in settlements:
            rate = spread_cache.rate_at_time(symbol=SYM, exchange=leg_exch, at=st)
            if rate is None:
                continue
            payment = -leg.quantity.value * leg.price.value * rate * Decimal(iv)
            if payment != 0:
                pos.accrue_funding(exchange=leg_exch.name, amount=Money(payment), occurred_at=st)
                pos.pull_events()

    return pos.funding_received.amount


# Tests


@pytest.fixture
def synthetic_dataset(tmp_path):
    """Create synthetic parquet datasets and return their root paths."""
    return _write_synthetic_parquet(tmp_path)


@pytest.mark.asyncio
async def test_analytical_expected_value():
    """Sanity check: analytical formula produces expected result."""
    expected = _expected_funding()
    # DEX: -2.88, CEX: +0.18, net = -2.70
    assert expected == Decimal("-2.70"), f"Expected -2.70, got {expected}"


@pytest.mark.asyncio
async def test_live_matches_analytical(synthetic_dataset):
    """DryRunFundingSimulator produces the analytically expected funding."""
    rates_path, _ = synthetic_dataset
    live_funding = await _run_live_side(rates_path)
    expected = _expected_funding()
    assert abs(live_funding - expected) < Decimal("0.01"), f"Live funding {live_funding} != expected {expected}"


@pytest.mark.asyncio
async def test_backtester_matches_analytical(synthetic_dataset):
    """Backtester's accrual produces the analytically expected funding."""
    rates_path, _ = synthetic_dataset
    bt_funding = await _run_backtester_side(rates_path)
    expected = _expected_funding()
    assert abs(bt_funding - expected) < Decimal("0.01"), f"Backtester funding {bt_funding} != expected {expected}"


@pytest.mark.asyncio
async def test_live_vs_backtester_parity(synthetic_dataset):
    """The core parity test: both engines produce identical funding for the same position held over the
    same period with the same data.
    """
    rates_path, _ = synthetic_dataset

    live_funding = await _run_live_side(rates_path)
    bt_funding = await _run_backtester_side(rates_path)

    assert abs(live_funding - bt_funding) < Decimal("0.01"), (
        f"PARITY VIOLATION: live={live_funding}, backtester={bt_funding}, delta={abs(live_funding - bt_funding)}"
    )
