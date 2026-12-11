"""Tests for DryRunFundingSimulator with per-sample intervals."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.funding.dry_run_funding_simulator import (
    DryRunFundingSimulator,
    _settlement_times,
)


def _at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _mk_series(*, symbol, exchange, samples, interval_hours=1):
    """Build RateSeries."""
    rate_samples = tuple(
        RateSample(timestamp=ts, rate=FundingRate(Decimal(hourly) * Decimal(interval_hours), interval_hours))
        for ts, hourly in samples
    )
    return RateSeries.from_iterable(symbol=symbol, exchange=exchange, samples=rate_samples)


def _mk_series_mixed(*, symbol, exchange, samples):
    """Build RateSeries with per-sample intervals."""
    rate_samples = tuple(
        RateSample(timestamp=ts, rate=FundingRate(Decimal(hourly) * Decimal(iv), iv)) for ts, hourly, iv in samples
    )
    return RateSeries.from_iterable(symbol=symbol, exchange=exchange, samples=rate_samples)


class _FakeRateRepo:
    def __init__(self):
        self._series = {}

    def seed(self, series):
        self._series[(series.symbol, series.exchange)] = series

    async def get_series(self, *, symbol, exchange, until, lookback_days):
        return self._series.get((symbol, exchange), RateSeries.empty(symbol=symbol, exchange=exchange))

    async def list_symbols_for_exchange(self, exchange):
        return []

    async def list_exchanges_for_symbol(self, symbol):
        return []


class _FakePositionRepo:
    def __init__(self, positions=None):
        self._positions = list(positions or [])

    async def list_open(self):
        return list(self._positions)


class _FakeGateway:
    def __init__(self):
        self.seeded = {}

    def set_simulated_funding(self, symbol, amount):
        self.seeded[symbol] = amount


class _FakeClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now


def _make_simulator(*, rates=None, positions=None, gateways=None, now=None):
    return DryRunFundingSimulator(
        positions=positions or _FakePositionRepo(),
        rates=rates or _FakeRateRepo(),
        gateways=gateways or {},
        clock=_FakeClock(now or _at(2026, 4, 17, 12)),
    )


def _mk_sim(repo, *, settlement_prices=None):
    return DryRunFundingSimulator(
        positions=_FakePositionRepo(),
        rates=repo,
        gateways={},
        clock=_FakeClock(_at(2026, 8, 12, 12)),
        settlement_prices=settlement_prices,
    )


# _settlement_times (pure helper, unchanged)


class TestSettlementTimes:
    def test_1h(self):
        result = _settlement_times(_at(2026, 4, 17, 8, 30), _at(2026, 4, 17, 11, 45), 1)
        assert result == [_at(2026, 4, 17, 9), _at(2026, 4, 17, 10), _at(2026, 4, 17, 11)]

    def test_4h(self):
        result = _settlement_times(_at(2026, 4, 17, 3), _at(2026, 4, 17, 17), 4)
        assert result == [_at(2026, 4, 17, h) for h in (4, 8, 12, 16)]

    def test_8h(self):
        result = _settlement_times(_at(2026, 4, 16, 23), _at(2026, 4, 17, 17), 8)
        assert result == [_at(2026, 4, 17, 0), _at(2026, 4, 17, 8), _at(2026, 4, 17, 16)]

    def test_start_on_boundary_excluded(self):
        result = _settlement_times(_at(2026, 4, 17, 8), _at(2026, 4, 17, 10, 30), 1)
        assert result == [_at(2026, 4, 17, 9), _at(2026, 4, 17, 10)]

    def test_end_on_boundary_included(self):
        result = _settlement_times(_at(2026, 4, 17, 8, 30), _at(2026, 4, 17, 10), 1)
        assert result == [_at(2026, 4, 17, 9), _at(2026, 4, 17, 10)]

    def test_no_boundary_yields_empty(self):
        assert _settlement_times(_at(2026, 4, 17, 8, 15), _at(2026, 4, 17, 8, 45), 1) == []

    def test_invalid_interval(self):
        assert _settlement_times(_at(2026, 4, 17), _at(2026, 4, 18), 0) == []
        assert _settlement_times(_at(2026, 4, 17), _at(2026, 4, 18), -1) == []


# Sign convention


class TestSignConvention:
    SYM = Symbol("BARDUSDT")
    EX = Exchange("aster")

    def _seed(self, repo, rate):
        repo.seed(
            _mk_series(symbol=self.SYM, exchange=self.EX, samples=[(_at(2026, 4, 17, h), rate) for h in (7, 8, 9)])
        )

    @pytest.mark.asyncio
    async def test_long_pos_rate_pays(self):
        repo = _FakeRateRepo()
        self._seed(repo, "0.0001")
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 9, 30))
        p = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 9, 30),
            signed_qty=Decimal("2000"),
            entry_price=Decimal("0.30"),
        )
        # Two settlements (08:00, 09:00), each paying 0.06 USD
        assert p.amount == Decimal("-0.12")

    @pytest.mark.asyncio
    async def test_long_neg_rate_receives(self):
        repo = _FakeRateRepo()
        self._seed(repo, "-0.0001")
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 9, 30))
        p = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 9, 30),
            signed_qty=Decimal("2000"),
            entry_price=Decimal("0.30"),
        )
        assert p.amount == Decimal("0.12")

    @pytest.mark.asyncio
    async def test_short_pos_rate_receives(self):
        repo = _FakeRateRepo()
        self._seed(repo, "0.0001")
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 9, 30))
        p = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 9, 30),
            signed_qty=Decimal("-2000"),
            entry_price=Decimal("0.30"),
        )
        assert p.amount == Decimal("0.12")

    @pytest.mark.asyncio
    async def test_short_neg_rate_pays(self):
        repo = _FakeRateRepo()
        self._seed(repo, "-0.0001")
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 9, 30))
        p = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 9, 30),
            signed_qty=Decimal("-2000"),
            entry_price=Decimal("0.30"),
        )
        assert p.amount == Decimal("-0.12")


# _compute_leg_funding


class TestComputeLeg:
    SYM = Symbol("BARDUSDT")
    EX = Exchange("aster")

    @pytest.mark.asyncio
    async def test_empty_series_zero(self):
        sim = _make_simulator(now=_at(2026, 4, 17, 12))
        r = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 8),
            now=_at(2026, 4, 17, 12),
            signed_qty=Decimal("100"),
            entry_price=Decimal("1"),
        )
        assert r.amount == Decimal("0")

    @pytest.mark.asyncio
    async def test_rate_changes_applied(self):
        """Three samples with different rates across 3 settlement boundaries."""
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series(
                symbol=self.SYM,
                exchange=self.EX,
                samples=[
                    (_at(2026, 4, 17, 7, 50), "0.0001"),  # active at 8:00
                    (_at(2026, 4, 17, 8, 30), "0.0003"),  # active at 9:00
                    (_at(2026, 4, 17, 9, 30), "-0.0002"),  # active at 10:00
                ],
            )
        )
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 10, 30))
        r = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 10, 30),
            signed_qty=Decimal("1000"),
            entry_price=Decimal("1"),
        )
        # Settlement at 08:00 uses rate 0.0001 -> payment -0.1 Settlement at
        # 09:00 uses rate 0.0003 -> payment -0.3 Settlement at 10:00 uses rate
        # -0.0002 -> payment +0.2
        assert r.amount == Decimal("-0.2")

    @pytest.mark.asyncio
    async def test_4h_scales_by_interval(self):
        """4h interval: fewer settlements but each payment is 4x hourly."""
        sym, ex = Symbol("ETHUSDT"), Exchange("binance")
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series(
                symbol=sym,
                exchange=ex,
                samples=[(_at(2026, 4, 17, 7), "0.0001"), (_at(2026, 4, 17, 11), "0.0001")],
                interval_hours=4,
            )
        )
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 13))
        r = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 4, 17, 6),
            now=_at(2026, 4, 17, 13),
            signed_qty=Decimal("1000"),
            entry_price=Decimal("1"),
        )
        # Two settlements (08:00, 12:00), each pays 0.4 USD
        assert r.amount == Decimal("-0.8")

    @pytest.mark.asyncio
    async def test_interval_switch_mid_life(self):
        """Token switches from 8h to 1h mid-position."""
        sym, ex = Symbol("SKYAIUSDT"), Exchange("binance")
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series_mixed(
                symbol=sym,
                exchange=ex,
                samples=[
                    # timestamp, hourly_rate, interval_hours
                    (_at(2026, 4, 17, 7), "0.0001", 8),
                    (_at(2026, 4, 17, 10), "0.0002", 1),
                ],
            )
        )
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 12, 30))
        r = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 4, 17, 3),
            now=_at(2026, 4, 17, 12, 30),
            signed_qty=Decimal("1000"),
            entry_price=Decimal("1"),
        )
        # Sample A zone [07:00, 10:00), iv=8 -> one settlement at 08:00, payment -0.8 Sample B
        # zone [10:00, 12:30), iv=1 -> settlements at 11:00 and 12:00, payment -0.2 each
        assert r.amount == Decimal("-1.2")

    @pytest.mark.asyncio
    async def test_interval_switch_1h_to_8h(self):
        """Reverse switch: 1h -> 8h."""
        sym, ex = Symbol("TESTUSDT"), Exchange("binance")
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series_mixed(
                symbol=sym,
                exchange=ex,
                samples=[
                    (_at(2026, 4, 17, 5), "0.0001", 1),  # zone [5:00, 9:00)
                    (_at(2026, 4, 17, 9), "0.0001", 8),  # zone [9:00, now=18:00)
                ],
            )
        )
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 18))
        r = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 4, 17, 4, 30),
            now=_at(2026, 4, 17, 18),
            signed_qty=Decimal("1000"),
            entry_price=Decimal("1"),
        )
        # Sample A zone [5:00, 9:00), iv=1 -> four settlements (5,6,7,8), payment -0.1 each
        # Sample B zone [9:00, 18:00), iv=8 -> one settlement at 16:00, payment -0.8
        assert r.amount == Decimal("-1.2")

    @pytest.mark.asyncio
    async def test_sample_before_opened_at_clipped(self):
        """Sample timestamp is before opened_at - zone_start clips to opened_at."""
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series(
                symbol=self.SYM,
                exchange=self.EX,
                samples=[(_at(2026, 4, 17, 6), "0.0001")],
            )
        )
        sim = _make_simulator(rates=repo, now=_at(2026, 4, 17, 9, 30))
        r = await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 4, 17, 7, 30),
            now=_at(2026, 4, 17, 9, 30),
            signed_qty=Decimal("1000"),
            entry_price=Decimal("1"),
        )
        # Zone clips to [7:30, 9:30).
        assert r.amount == Decimal("-0.2")


# tick() integration


class TestTick:
    def _make_position(self, *, symbol, long_exchange, short_exchange, qty, price, opened_at):
        def leg(sq):
            return SimpleNamespace(quantity=SimpleNamespace(value=sq), price=SimpleNamespace(value=price))

        return SimpleNamespace(
            symbol=symbol,
            opened_at=opened_at,
            long_leg=leg(qty),
            short_leg=leg(-qty),
            pair=SimpleNamespace(long_exchange=long_exchange, short_exchange=short_exchange),
        )

    @pytest.mark.asyncio
    async def test_both_legs_seeded(self):
        sym, aster, binance = Symbol("BARDUSDT"), Exchange("aster"), Exchange("binance")
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series(symbol=sym, exchange=aster, samples=[(_at(2026, 4, 17, h), "-0.0001") for h in (7, 8, 9)])
        )
        repo.seed(
            _mk_series(symbol=sym, exchange=binance, samples=[(_at(2026, 4, 17, h), "-0.00005") for h in (7, 8, 9)])
        )
        pos = self._make_position(
            symbol=sym,
            long_exchange=binance,
            short_exchange=aster,
            qty=Decimal("2000"),
            price=Decimal("0.30"),
            opened_at=_at(2026, 4, 17, 7, 30),
        )
        agw, bgw = _FakeGateway(), _FakeGateway()
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo([pos]),
            rates=repo,
            gateways={aster: agw, binance: bgw},
            clock=_FakeClock(_at(2026, 4, 17, 9, 30)),
        )
        await sim.tick()
        assert sym in agw.seeded and sym in bgw.seeded
        # Aster short leg: two settlements, -0.06 each -> -0.12
        assert agw.seeded[sym].amount == Decimal("-0.12")
        # Binance long leg: two settlements, +0.03 each -> +0.06
        assert bgw.seeded[sym].amount == Decimal("0.06")

    @pytest.mark.asyncio
    async def test_no_positions_noop(self):
        gw = _FakeGateway()
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo([]),
            rates=_FakeRateRepo(),
            gateways={Exchange("aster"): gw},
            clock=_FakeClock(_at(2026, 4, 17, 9)),
        )
        await sim.tick()
        assert gw.seeded == {}


class _FakeMarks:
    """SettlementPriceSource fake: fixed schedule of (ts, price)."""

    def __init__(self, marks):
        self._marks = sorted(marks)

    def price_at(self, symbol, exchange, at):
        best = None
        for ts, px in self._marks:
            if ts <= at:
                best = px
        return best


class TestMarkAtSettlement:
    @pytest.mark.asyncio
    async def test_each_settlement_uses_its_own_mark(self):
        sym, ex = Symbol("PROMUSDT"), Exchange("kucoin")
        repo = _FakeRateRepo()
        repo.seed(_mk_series(symbol=sym, exchange=ex, samples=[(_at(2026, 8, 12, 5), "0.001")]))
        marks = _FakeMarks([(_at(2026, 8, 12, 5), Decimal("2.0")), (_at(2026, 8, 12, 7), Decimal("4.0"))])
        sim = _mk_sim(repo, settlement_prices=marks)

        funding = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 8, 12, 5, 30),
            now=_at(2026, 8, 12, 8, 30),
            signed_qty=Decimal("-10"),
            entry_price=Decimal("99"),  # must not appear in the result
        )

        # Settlement 06:00 prices at mark 2.0; 07:00 and 08:00 at 4.0 (the
        # 07:00 mark applies at its own timestamp - no lookahead, but
        # at-or-before). short, positive rate -> receives: 10*0.001*(2+4+4) =
        # 0.10
        assert funding.amount == Decimal("0.10")

    @pytest.mark.asyncio
    async def test_missing_mark_falls_back_to_entry(self):
        sym, ex = Symbol("PROMUSDT"), Exchange("kucoin")
        repo = _FakeRateRepo()
        repo.seed(_mk_series(symbol=sym, exchange=ex, samples=[(_at(2026, 8, 12, 5), "0.001")]))
        marks = _FakeMarks([(_at(2026, 8, 12, 6, 30), Decimal("4.0"))])  # nothing before 06:30
        sim = _mk_sim(repo, settlement_prices=marks)

        funding = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 8, 12, 5, 30),
            now=_at(2026, 8, 12, 7, 30),
            signed_qty=Decimal("-10"),
            entry_price=Decimal("2.0"),
        )

        # 06:00 has no mark -> entry 2.0 (counted as a fallback); 07:00 -> 4.0.
        assert funding.amount == Decimal("0.06")

    @pytest.mark.asyncio
    async def test_no_source_keeps_the_legacy_entry_price_model(self):
        sym, ex = Symbol("PROMUSDT"), Exchange("kucoin")
        repo = _FakeRateRepo()
        repo.seed(_mk_series(symbol=sym, exchange=ex, samples=[(_at(2026, 8, 12, 5), "0.001")]))
        sim = _mk_sim(repo, settlement_prices=None)

        funding = await sim._compute_leg_funding(
            symbol=sym,
            exchange=ex,
            opened_at=_at(2026, 8, 12, 5, 30),
            now=_at(2026, 8, 12, 7, 30),
            signed_qty=Decimal("-10"),
            entry_price=Decimal("2.0"),
        )

        assert funding.amount == Decimal("0.04")  # 2 settlements at entry


class _FakeIntervalProvider:
    """Stands in for ExchangeApiIntervalProvider: settlement spacing read off the venue's own funding
    history.
    """

    def __init__(self, intervals=None, raises=False):
        self._intervals = intervals or {}
        self._raises = raises
        self.asked = []

    async def get(self, symbol, exchange):
        self.asked.append((str(symbol), str(exchange)))
        if self._raises:
            raise TimeoutError("venue unreachable")
        return self._intervals[(str(symbol), str(exchange))]

    def get_cached_or_none(self, symbol, exchange):
        return self._intervals.get((str(symbol), str(exchange)))


class TestVenueCadenceWins:
    SYM = Symbol("ONGUSDT")
    EX = Exchange("binance")

    def _repo_at_4h(self):
        """The tape as it actually stood: rate -0.0154 per 4h period."""
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series_mixed(
                symbol=self.SYM,
                exchange=self.EX,
                samples=[(_at(2026, 8, 26, 21, 40), "-0.003850", 4)],
            )
        )
        return repo

    async def _funding(self, sim):
        return await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 8, 26, 21, 35),
            now=_at(2026, 8, 26, 23, 30),
            signed_qty=Decimal("-1672"),  # short leg, as live held it
            entry_price=Decimal("0.19791"),
        )

    @pytest.mark.asyncio
    async def test_the_tape_alone_misses_both_settlements(self):
        """The bug, pinned: on a 4h grid the next settlement after 21:35 is 00:00, so the leg accrues
        nothing while the venue charged twice.
        """
        sim = _mk_sim(self._repo_at_4h())

        assert (await self._funding(sim)).amount == Decimal(0)

    @pytest.mark.asyncio
    async def test_the_venues_cadence_produces_the_settlements_it_actually_charged(self):
        """Binance settled ONGUSDT at 22:00 and 23:00."""
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_at_4h(),
            gateways={},
            clock=_FakeClock(_at(2026, 8, 26, 23, 30)),
            interval_provider=_FakeIntervalProvider({("ONGUSDT", "binance"): 1}),
        )

        amount = (await self._funding(sim)).amount

        # 2 settlements x 1672 x 0.19791 x -0.015400 (the per-4h rate the venue
        # now charges hourly), paid by the short leg.
        assert amount == Decimal("1672") * Decimal("0.19791") * Decimal("-0.003850") * 4 * 2
        assert amount < 0

    @pytest.mark.asyncio
    async def test_the_charge_per_settlement_is_the_tapes_rate_not_a_rescaled_one(self):
        """Re-timing changes HOW OFTEN the venue charges, not how much per charge."""
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_at_4h(),
            gateways={},
            clock=_FakeClock(_at(2026, 8, 26, 23, 30)),
            interval_provider=_FakeIntervalProvider({("ONGUSDT", "binance"): 1}),
        )

        per_settlement = (await self._funding(sim)).amount / 2

        assert per_settlement == Decimal("1672") * Decimal("0.19791") * Decimal("-0.0154")

    @pytest.mark.asyncio
    async def test_agreement_leaves_the_result_untouched(self):
        tape_only = _mk_sim(self._repo_at_4h())
        with_provider = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_at_4h(),
            gateways={},
            clock=_FakeClock(_at(2026, 8, 26, 23, 30)),
            interval_provider=_FakeIntervalProvider({("ONGUSDT", "binance"): 4}),
        )

        assert (await self._funding(with_provider)).amount == (await self._funding(tape_only)).amount

    @pytest.mark.asyncio
    async def test_an_unreachable_venue_leaves_the_tape_in_charge(self):
        provider = _FakeIntervalProvider(raises=True)
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_at_4h(),
            gateways={},
            clock=_FakeClock(_at(2026, 8, 26, 23, 30)),
            interval_provider=provider,
        )

        assert (await self._funding(sim)).amount == Decimal(0)  # tape's 4h grid
        assert provider.asked  # it did try

    @pytest.mark.asyncio
    async def test_no_provider_is_the_backtesters_contract(self):
        sim = _mk_sim(self._repo_at_4h())
        assert sim._interval_provider is None
        assert (await self._funding(sim)).amount == Decimal(0)

    @pytest.mark.asyncio
    async def test_the_mismatch_is_said_out_loud(self):
        import structlog.testing

        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_at_4h(),
            gateways={},
            clock=_FakeClock(_at(2026, 8, 26, 23, 30)),
            interval_provider=_FakeIntervalProvider({("ONGUSDT", "binance"): 1}),
        )

        with structlog.testing.capture_logs() as logs:
            await self._funding(sim)

        (event,) = [e for e in logs if e["event"] == "funding_sim_cadence_mismatch"]
        assert event["venue_interval_h"] == 1
        assert event["tape_interval_h"] == [4]


class TestVenueWordGovernsOnlyTheOpenZone:
    SYM = Symbol("GUSDT")
    EX = Exchange("aster")

    def _repo_across_the_change(self):
        """The tape as the daemon wrote it: 4h until it caught the switch at 09:30, hourly after."""
        repo = _FakeRateRepo()
        repo.seed(
            _mk_series_mixed(
                symbol=self.SYM,
                exchange=self.EX,
                samples=[
                    (_at(2026, 9, 20, 6, 0), "0.001", 4),
                    (_at(2026, 9, 20, 9, 30), "0.002", 1),
                ],
            )
        )
        return repo

    async def _funding(self, sim):
        return await sim._compute_leg_funding(
            symbol=self.SYM,
            exchange=self.EX,
            opened_at=_at(2026, 9, 20, 5, 59),
            now=_at(2026, 9, 20, 10, 15),
            signed_qty=Decimal("-1000"),  # short leg
            entry_price=Decimal("1"),
        )

    def _sim(self, venue_interval):
        return DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_across_the_change(),
            gateways={},
            clock=_FakeClock(_at(2026, 9, 20, 10, 15)),
            interval_provider=_FakeIntervalProvider({("GUSDT", "aster"): venue_interval}),
        )

    @pytest.mark.asyncio
    async def test_written_zones_keep_their_own_cadence(self):
        """One 4h settlement at 08:00 and one hourly at 10:00 - not the four an hourly grid would put
        across the whole span.
        """
        assert (await self._funding(self._sim(1))).amount == Decimal("6")

    @pytest.mark.asyncio
    async def test_the_open_zone_follows_the_venue(self):
        """With the venue still on 4h there is no settlement after 09:30, so only the morning's 08:00
        charge lands.
        """
        assert (await self._funding(self._sim(4))).amount == Decimal("4")

    @pytest.mark.asyncio
    async def test_a_stale_venue_answer_cannot_reach_written_zones(self):
        """The provider lagging - the exact production failure - now costs the open zone's settlement
        and nothing more.
        """
        fresh = (await self._funding(self._sim(1))).amount
        stale = (await self._funding(self._sim(4))).amount

        assert fresh - stale == Decimal("2")  # one hourly settlement, not the leg

    @pytest.mark.asyncio
    async def test_tape_alone_matches_the_written_zones(self):
        """Without a provider the written zones are unchanged, which is what the backtester relies on."""
        sim = DryRunFundingSimulator(
            positions=_FakePositionRepo(),
            rates=self._repo_across_the_change(),
            gateways={},
            clock=_FakeClock(_at(2026, 9, 20, 10, 15)),
        )
        assert (await self._funding(sim)).amount == Decimal("6")
