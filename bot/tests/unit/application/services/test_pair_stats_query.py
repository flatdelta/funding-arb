"""Tests for PairStatsQueryService shared functions."""

from datetime import UTC, datetime
from decimal import Decimal

from bot.application.services.pair_stats_query import assemble_pair_stats, latest_rate
from bot.domain.services.rate_persistence import RateStatistics
from bot.domain.services.rate_series import RateSample, RateSeries
from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.percentages import AnnualRate, Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.builders import quote


ANCHOR = datetime(2026, 4, 19, 12, 0, tzinfo=UTC)
SYM = Symbol("BTCUSDT")
PAIR = ExchangePair(
    long_exchange=Exchange("aster"),
    short_exchange=Exchange("binance"),
    dex_side=ExchangeKind.DEX,
)


def _rate_stats() -> RateStatistics:
    return RateStatistics(
        avg_spread_apr_3d=AnnualRate.from_fraction("2.0"),
        avg_spread_apr_7d=AnnualRate.from_fraction("1.8"),
        stability_3d=Ratio.from_fraction("0.85"),
        stability_7d=Ratio.from_fraction("0.75"),
        current_spread=None,
        streak_hours=Decimal("24"),
        max_negative_streak_h=Decimal("2"),
        spread_decay_4h=Ratio.from_fraction("0.1"),
        total_samples=280,
        data_hours=Decimal("72"),
    )


class TestAssemblePairStats:
    def test_produces_valid_pair_stats(self):
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="60000", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="60010", anchor=ANCHOR)
        long_rate = FundingRate.of_raw("0.00005", interval_hours=1)
        short_rate = FundingRate.of_raw("0.0001", interval_hours=8)

        ps = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=long_rate,
            short_latest_rate=short_rate,
        )

        assert ps.symbol == SYM
        assert ps.pair == PAIR
        assert ps.long_price == long_q.mid
        assert ps.short_price == short_q.mid
        assert ps.avg_spread_apr_3d == _rate_stats().avg_spread_apr_3d
        assert ps.liquidity_score == Ratio.one()

    def test_pessimistic_basis_shifts_more_negative(self):
        """When pessimistic_basis=True, mid prices substituted by ask (long) and bid (short), making
        entry_basis more negative by the sum of the two half-spreads * bps_factor.
        """
        # Equal mids -> mid_basis = 0.
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="100", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="100", anchor=ANCHOR)

        ps_mid = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
        )
        assert ps_mid.entry_basis.fraction == Decimal(0)

        ps_pess = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
            pessimistic_basis=True,
            long_half_spread_bps=Decimal(5),  # binance leg... wait, PAIR is aster-long
            short_half_spread_bps=Decimal(20),
            bps_factor=Decimal(1),
        )
        # ask_long = 100*(1.0005) = 100.05; bid_short = 100*(0.998) = 99.80 mid
        # = 100; basis = (99.80 - 100.05) / 100 = -0.0025
        assert ps_pess.entry_basis.fraction == Decimal("-0.0025")

    def test_pessimistic_basis_factor_scales_shift(self):
        """bps_factor=0.5 halves the shift vs factor=1.0."""
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="100", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="100", anchor=ANCHOR)

        ps = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
            pessimistic_basis=True,
            long_half_spread_bps=Decimal(20),
            short_half_spread_bps=Decimal(20),
            bps_factor=Decimal("0.5"),
        )
        # Effective bps each leg: 10. ask_long=100.10, bid_short=99.90 basis =
        # (99.90 - 100.10)/100 = -0.002
        assert ps.entry_basis.fraction == Decimal("-0.002")

    def test_entry_basis_clipped(self):
        """Entry basis is clipped to [-5%, +5%]."""
        # Huge price divergence -> should be clipped
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="100", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="200", anchor=ANCHOR)

        ps = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
        )

        # (200-100)/150 = 0.667 -> clipped to 0.05
        assert ps.entry_basis.fraction == Decimal("0.05")

    def test_book_bps_replaces_the_static_table_per_leg(self):
        """A measured book prices its leg; the other leg keeps the static half-spread x factor, and
        both are recorded on PairStats.
        """
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="100", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="100", anchor=ANCHOR)

        ps = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
            pessimistic_basis=True,
            long_half_spread_bps=Decimal(20),
            short_half_spread_bps=Decimal(20),
            bps_factor=Decimal("0.5"),
            long_book_bps=Decimal(30),
        )
        # long 30 bps from the book, short 20 x 0.5 = 10 from the table:
        # ask_long = 100.30, bid_short = 99.90, basis = -0.40 / 100
        assert ps.entry_basis.fraction == Decimal("-0.004")
        assert ps.long_crossing_bps == Decimal(30)
        assert ps.short_crossing_bps == Decimal(10)
        assert ps.crossing_cost == Decimal("0.004")

    def test_crossing_is_recorded_even_without_pessimistic_basis(self):
        """The estimate travels on PairStats for the exit term and the EV print; only the basis shift
        is gated on `pessimistic_basis`.
        """
        long_q = quote(symbol=SYM, exchange=Exchange("aster"), mid_price="100", anchor=ANCHOR)
        short_q = quote(symbol=SYM, exchange=Exchange("binance"), mid_price="100", anchor=ANCHOR)

        ps = assemble_pair_stats(
            symbol=SYM,
            pair=PAIR,
            rate_stats=_rate_stats(),
            long_quote=long_q,
            short_quote=short_q,
            liquidity_score=Ratio.one(),
            long_latest_rate=FundingRate.zero(8),
            short_latest_rate=FundingRate.zero(8),
            long_half_spread_bps=Decimal(20),
            short_half_spread_bps=Decimal(5),
        )
        assert ps.entry_basis.fraction == Decimal(0)
        assert ps.crossing_cost == Decimal("0.0025")


class TestLatestRate:
    def test_returns_last_sample(self):
        samples = (
            RateSample(
                timestamp=ANCHOR - __import__("datetime").timedelta(hours=2),
                rate=FundingRate.of_raw("0.0001", interval_hours=8),
            ),
            RateSample(timestamp=ANCHOR, rate=FundingRate.of_raw("0.0002", interval_hours=8)),
        )
        series = RateSeries(symbol=SYM, exchange=Exchange("aster"), samples=samples)

        result = latest_rate(series)
        assert result.raw == Decimal("0.0002")

    def test_empty_series_returns_zero(self):
        series = RateSeries.empty(symbol=SYM, exchange=Exchange("aster"))
        result = latest_rate(series)
        assert result.raw == Decimal(0)
        assert result.interval_hours == 8
