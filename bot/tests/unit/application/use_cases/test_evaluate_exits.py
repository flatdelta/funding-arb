from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.use_cases.evaluate_exits import (
    EvaluateExitsUseCase,
    ExitEvaluation,
    _position_on_venue,
    _select_account_pressure_exit,
)
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.services.config import ExitConfig
from bot.domain.services.exit_policy import ExitDecision, ExitPolicy
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.tests.unit.application._fakes.builders import quote, rate_series_constant
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeFundingLedger,
    FakeLiquidityChecker,
    FakePositionRepository,
    FakeRateRepository,
    FakeWatermarkStore,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _build_open_position(opened_at=ANCHOR):
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            price=Price.of("60000"),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.1")),
            price=Price.of("60010"),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=opened_at,
    )
    pos.pull_events()
    return pos


def _setup_rates_and_quotes(
    rates: FakeRateRepository,
    gateways: dict,
    symbol: Symbol,
    long_hourly: str,
    short_hourly: str,
    anchor: datetime,
):
    long_ex = Exchange("aster")
    short_ex = Exchange("binance")
    rates.series[(symbol, long_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=long_ex,
        hourly_rate_str=long_hourly,
        anchor=anchor,
    )
    rates.series[(symbol, short_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=short_ex,
        hourly_rate_str=short_hourly,
        anchor=anchor,
    )
    gateways[long_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=long_ex,
        mid_price="60000",
        anchor=anchor,
    )
    gateways[short_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=short_ex,
        mid_price="60010",
        anchor=anchor,
    )


def _exit_cfg(
    *,
    max_hold_days: str = "7",
    inversion_grace_h: str = "4",
    hard_stop_loss_pct: str = "0.1",
    account_margin_exit_ratio: str = "0",
    margin_pre_liq_threshold: str = "0",
):
    return ExitConfig(
        hard_stop_loss_pct=Ratio.from_fraction(hard_stop_loss_pct),
        margin_pre_liq_threshold=Ratio.from_fraction(margin_pre_liq_threshold),
        min_hold_apr_24h=AnnualRate.from_fraction("0.2"),
        inversion_grace_hours=Decimal(inversion_grace_h),
        bleeding_min_hold_hours=Decimal("14"),
        rolling_funding_hours=Decimal(0),
        max_hold_days=Decimal(max_hold_days),
        opportunity_cost_ratio=Decimal("1.5"),
        account_margin_exit_ratio=Ratio.from_fraction(account_margin_exit_ratio),
    )


def _build_uc(
    *,
    positions: FakePositionRepository,
    rates: FakeRateRepository,
    gateways: dict,
    watermarks: FakeWatermarkStore,
    clock_now=ANCHOR + timedelta(hours=10),
    exit_cfg: ExitConfig | None = None,
    funding_ledger=None,
):
    from bot.domain.services.liquidation_policy import LiquidationPolicy

    return EvaluateExitsUseCase(
        positions=positions,
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        liquidity=FakeLiquidityChecker(),
        watermarks=watermarks,
        clock=FakeClock(current=clock_now),
        rate_service=RatePersistenceService(),
        exit_policy=ExitPolicy(exit_cfg or _exit_cfg()),
        liquidation_policy=LiquidationPolicy(leverage=Decimal(3)),
        position_size_usd=Decimal(400),
        funding_ledger=funding_ledger,
    )


# Tests


class TestEvaluateExits:
    @pytest.mark.asyncio
    async def test_no_open_positions_returns_empty(self):
        positions = FakePositionRepository()
        uc = _build_uc(
            positions=positions,
            rates=FakeRateRepository(),
            gateways={
                Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
                Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
            },
            watermarks=FakeWatermarkStore(),
        )
        result = await uc.execute()
        assert result.evaluations == ()
        assert result.skipped == 0

    @pytest.mark.asyncio
    async def test_profitable_position_held(self):
        positions = FakePositionRepository()
        pos = _build_open_position()
        await positions.save(pos)

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.00002",
            short_hourly="0.0001",
            anchor=ANCHOR + timedelta(hours=10),
        )

        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
        )
        result = await uc.execute()
        assert len(result.evaluations) == 1
        ev = result.evaluations[0]
        assert not ev.decision.should_exit

    @pytest.mark.asyncio
    async def test_max_hold_triggers_exit(self):
        positions = FakePositionRepository()
        pos = _build_open_position(opened_at=ANCHOR - timedelta(days=10))
        await positions.save(pos)

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.00002",
            short_hourly="0.0001",
            anchor=ANCHOR,
        )

        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
            clock_now=ANCHOR,
            exit_cfg=_exit_cfg(max_hold_days="7"),
        )
        result = await uc.execute()
        assert len(result.evaluations) == 1
        ev = result.evaluations[0]
        assert ev.decision.should_exit
        assert ev.decision.reason is ExitReason.MAX_HOLD_EXCEEDED

    @pytest.mark.asyncio
    async def test_missing_quote_skips_position(self):
        positions = FakePositionRepository()
        pos = _build_open_position()
        await positions.save(pos)

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        # Only rates; no quotes configured -> gateway raises on get_quote
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.00002",
            short_hourly="0.0001",
            anchor=ANCHOR,
        )
        # Remove quotes to simulate failure
        gateways[Exchange("aster")].quotes.clear()
        gateways[Exchange("binance")].quotes.clear()

        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
        )
        result = await uc.execute()
        # The policy still runs with stats=None; decision will be based on
        # age/pnl/funding only.
        assert len(result.evaluations) == 1
        ev = result.evaluations[0]
        assert not ev.decision.should_exit

    @pytest.mark.asyncio
    async def test_watermark_persists_through_tick(self):
        """ExitPolicy returns a new watermark; the use case should persist it."""
        positions = FakePositionRepository()
        pos = _build_open_position()
        await positions.save(pos)

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        # Set up INVERTED spread (short < long) so ExitPolicy starts tracking inversion
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.0001",
            short_hourly="0.00002",  # long > short = inversion
            anchor=ANCHOR + timedelta(hours=5),
        )
        watermarks = FakeWatermarkStore()

        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=watermarks,
            clock_now=ANCHOR + timedelta(hours=5),
        )
        await uc.execute()
        # Watermark for this position should now be set (not None)
        wm = await watermarks.get(pos.id)
        assert wm is not None


# Account-pressure exit (defect-2)

from bot.application.dto.balance import Balance  # noqa: E402
from bot.domain.services.liquidation_policy import LegMarginStatus, PositionMarginStatus  # noqa: E402
from bot.domain.value_objects.money import Money  # noqa: E402


def _hold_decision() -> ExitDecision:
    return ExitDecision(should_exit=False, reason=None, new_inversion_watermark=None, branch="hold")


def _leg_status(ratio: str) -> LegMarginStatus:
    return LegMarginStatus(
        side="long",
        initial_margin=Decimal(100),
        unrealized_loss=Decimal(0),
        max_loss=Decimal(100),
        margin_remaining=Decimal(100),
        margin_ratio=Decimal(ratio),
        liquidation_price=Decimal(0),
        is_liquidated=False,
    )


def _margin(min_ratio: str) -> PositionMarginStatus:
    return PositionMarginStatus(long_leg=_leg_status(min_ratio), short_leg=_leg_status("0.99"))


def _eval(*, pnl: str, min_ratio: str | None) -> ExitEvaluation:
    return ExitEvaluation(
        position=_build_open_position(),
        decision=_hold_decision(),
        unrealized_pnl=Money(Decimal(pnl)),
        margin_status=_margin(min_ratio) if min_ratio is not None else None,
    )


class TestAccountPressureSelector:
    def test_empty_returns_none(self):
        assert _select_account_pressure_exit([]) is None

    def test_prefers_most_profitable(self):
        a = _eval(pnl="5", min_ratio="0.2")
        b = _eval(pnl="20", min_ratio="0.1")  # more profitable, even if riskier
        assert _select_account_pressure_exit([a, b]) is b

    def test_all_loss_picks_closest_to_liquidation(self):
        a = _eval(pnl="-5", min_ratio="0.5")
        b = _eval(pnl="-1", min_ratio="0.15")  # smaller loss but most at risk
        assert _select_account_pressure_exit([a, b]) is b

    def test_all_loss_no_margin_info_falls_back_to_first(self):
        a = _eval(pnl="-5", min_ratio=None)
        b = _eval(pnl="-1", min_ratio=None)
        assert _select_account_pressure_exit([a, b]) is a


class TestPositionOnVenue:
    def test_matches_either_leg(self):
        pos = _build_open_position()  # aster long, binance short
        assert _position_on_venue(pos, "aster")
        assert _position_on_venue(pos, "binance")
        assert not _position_on_venue(pos, "okx")


class TestAccountPressureOverlay:
    def _gateways(self):
        return {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }

    @pytest.mark.asyncio
    async def test_pressure_forces_full_exit(self):
        positions = FakePositionRepository()
        await positions.save(_build_open_position())
        rates = FakeRateRepository()
        gateways = self._gateways()
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.00002",
            short_hourly="0.0001",
            anchor=ANCHOR + timedelta(hours=10),
        )
        # aster account margin 0.9 > 0.85 threshold
        gateways[Exchange("aster")].balance = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("90")),
            free_margin=Money(Decimal("10")),
            timestamp=ANCHOR,
        )
        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
            exit_cfg=_exit_cfg(account_margin_exit_ratio="0.85"),
        )
        result = await uc.execute()
        (ev,) = result.evaluations
        assert ev.decision.should_exit
        assert ev.decision.branch == "account_pressure"

    @pytest.mark.asyncio
    async def test_no_pressure_leaves_decision(self):
        positions = FakePositionRepository()
        await positions.save(_build_open_position())
        rates = FakeRateRepository()
        gateways = self._gateways()  # default balances -> ratio 0
        _setup_rates_and_quotes(
            rates,
            gateways,
            Symbol("BTCUSDT"),
            long_hourly="0.00002",
            short_hourly="0.0001",
            anchor=ANCHOR + timedelta(hours=10),
        )
        uc = _build_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
            exit_cfg=_exit_cfg(account_margin_exit_ratio="0.85"),
        )
        result = await uc.execute()
        (ev,) = result.evaluations
        assert ev.decision.branch != "account_pressure"

    @pytest.mark.asyncio
    async def test_balance_fetch_failure_is_skipped(self):
        gateways = self._gateways()

        async def _boom():
            raise RuntimeError("venue down")

        gateways[Exchange("aster")].fetch_balance = _boom  # type: ignore[method-assign]
        uc = _build_uc(
            positions=FakePositionRepository(),
            rates=FakeRateRepository(),
            gateways=gateways,
            watermarks=FakeWatermarkStore(),
            exit_cfg=_exit_cfg(account_margin_exit_ratio="0.85"),
        )
        evals = [_eval(pnl="5", min_ratio="0.2")]
        out = await uc._apply_account_pressure(evals, Decimal("0.85"))
        assert out == evals  # blind venue -> nothing forced


@pytest.mark.asyncio
async def test_account_pressure_no_candidates_is_noop():
    """Venue over pressure but its only position is already exiting -> nothing further forced (covers
    the no-candidate branch).
    """
    gateways = {
        Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
    }
    gateways[Exchange("aster")].balance = Balance(
        exchange=Exchange("aster"),
        total_equity=Money(Decimal("100")),
        used_margin=Money(Decimal("90")),
        free_margin=Money(Decimal("10")),
        timestamp=ANCHOR,
    )
    uc = _build_uc(
        positions=FakePositionRepository(),
        rates=FakeRateRepository(),
        gateways=gateways,
        watermarks=FakeWatermarkStore(),
        exit_cfg=_exit_cfg(account_margin_exit_ratio="0.85"),
    )
    already_exiting = ExitEvaluation(
        position=_build_open_position(),  # on aster
        decision=ExitDecision(
            should_exit=True, reason=ExitReason.BASIS_DIVERGED, new_inversion_watermark=None, branch="max_hold"
        ),
        unrealized_pnl=Money(Decimal("5")),
        margin_status=None,
    )
    out = await uc._apply_account_pressure([already_exiting], Decimal("0.85"))
    assert out == [already_exiting]  # no eligible candidate -> unchanged


class TestPriceDislocationVeto:
    """A price-driven exit must not fire on one venue's private reality."""

    @staticmethod
    async def _dislocated(*, short_mid: str, reference_mid: str, references: int, long_mid: str | None = None):
        """A position whose SHORT venue prints `short_mid` while `references` other venues agree on
        `reference_mid`.
        """
        symbol = Symbol("BTCUSDT")
        positions = FakePositionRepository()
        pos = _build_open_position()
        await positions.save(pos)
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        _setup_rates_and_quotes(rates, gateways, symbol, long_hourly="0.0001", short_hourly="0.0002", anchor=ANCHOR)
        # The short leg dislocates; the long stays with the market unless the
        # caller is describing a move the whole market made.
        gateways[Exchange("binance")].quotes[symbol] = quote(
            symbol=symbol, exchange=Exchange("binance"), mid_price=short_mid, anchor=ANCHOR
        )
        if long_mid is not None:
            gateways[Exchange("aster")].quotes[symbol] = quote(
                symbol=symbol, exchange=Exchange("aster"), mid_price=long_mid, anchor=ANCHOR
            )
        for i in range(references):
            name = Exchange(f"ref{i}")
            gw = FakeExchangeGateway(exchange_name=name)
            gw.quotes[symbol] = quote(symbol=symbol, exchange=name, mid_price=reference_mid, anchor=ANCHOR)
            gateways[name] = gw
        return positions, rates, gateways

    @pytest.mark.asyncio
    async def test_a_dislocated_leg_cancels_the_margin_exit(self):
        positions, rates, gateways = await self._dislocated(short_mid="123000", reference_mid="60000", references=5)
        uc = _build_uc(positions=positions, rates=rates, gateways=gateways, watermarks=FakeWatermarkStore())

        [result] = (await uc.execute()).evaluations

        assert not result.decision.should_exit
        assert result.decision.branch.startswith("vetoed:")

    @pytest.mark.asyncio
    async def test_without_enough_references_the_exit_stands(self):
        """Abstention is not a pass - one reference cannot outvote a venue."""
        positions, rates, gateways = await self._dislocated(short_mid="123000", reference_mid="60000", references=1)
        uc = _build_uc(positions=positions, rates=rates, gateways=gateways, watermarks=FakeWatermarkStore())

        [result] = (await uc.execute()).evaluations

        assert result.decision.should_exit
        assert not result.decision.branch.startswith("vetoed:")

    @pytest.mark.asyncio
    async def test_a_dislocation_that_persists_stops_being_vetoed(self):
        """A three-minute anomaly and a venue winding a symbol down look IDENTICAL at one instant."""
        positions, rates, gateways = await self._dislocated(short_mid="123000", reference_mid="60000", references=5)
        watermarks = FakeWatermarkStore()
        uc = _build_uc(positions=positions, rates=rates, gateways=gateways, watermarks=watermarks)

        [first] = (await uc.execute()).evaluations
        assert first.decision.branch.startswith("vetoed:")

        # The same disagreement, seen long after it first appeared.
        uc._veto_started_at = {
            pid: started - timedelta(minutes=uc._MAX_VETO_MINUTES + 1) for pid, started in uc._veto_started_at.items()
        }
        [later] = (await uc.execute()).evaluations

        assert later.decision.should_exit
        assert not later.decision.branch.startswith("vetoed:")

    @pytest.mark.asyncio
    async def test_agreement_clears_the_episode(self):
        """A venue that comes back into line must not carry its clock into the next, unrelated
        dislocation.
        """
        positions, rates, gateways = await self._dislocated(short_mid="123000", reference_mid="60000", references=5)
        uc = _build_uc(positions=positions, rates=rates, gateways=gateways, watermarks=FakeWatermarkStore())
        [vetoed] = (await uc.execute()).evaluations
        assert vetoed.decision.branch.startswith("vetoed:")
        assert uc._veto_started_at

        # gate comes back to the market: the short leg quotes what everyone
        # else quotes again.
        symbol = Symbol("BTCUSDT")
        gateways[Exchange("binance")].quotes[symbol] = quote(
            symbol=symbol, exchange=Exchange("binance"), mid_price="60010", anchor=ANCHOR
        )

        await uc.execute()

        assert not uc._veto_started_at


class TestSettlementTimesComeFromTheLedger:
    def _uc(self, ledger):
        return _build_uc(
            positions=FakePositionRepository(),
            rates=FakeRateRepository(),
            gateways={},
            watermarks=FakeWatermarkStore(),
            funding_ledger=ledger,
        )

    @pytest.mark.asyncio
    async def test_both_legs_report_their_last_settlement(self):
        pos = _build_open_position()
        ledger = FakeFundingLedger()
        ledger.recorded_at[(pos.id, Exchange("aster"))] = ANCHOR + timedelta(hours=8)
        ledger.recorded_at[(pos.id, Exchange("binance"))] = ANCHOR + timedelta(hours=7)

        times = await self._uc(ledger)._settlement_times(pos)

        assert times == {
            "aster": ANCHOR + timedelta(hours=8),
            "binance": ANCHOR + timedelta(hours=7),
        }

    @pytest.mark.asyncio
    async def test_a_leg_that_never_paid_is_absent_rather_than_invented(self):
        """A missing leg is what the gate reads as "accruing unopposed" - so it must arrive as an
        absent key, not as a zero or a guess.
        """
        pos = _build_open_position()
        ledger = FakeFundingLedger()
        ledger.recorded_at[(pos.id, Exchange("aster"))] = ANCHOR + timedelta(hours=8)

        times = await self._uc(ledger)._settlement_times(pos)

        assert times == {"aster": ANCHOR + timedelta(hours=8)}

    @pytest.mark.asyncio
    async def test_no_ledger_wired_in_says_cannot_say(self):
        times = await self._uc(None)._settlement_times(_build_open_position())

        assert times is None

    @pytest.mark.asyncio
    async def test_a_failing_ledger_says_cannot_say_rather_than_a_wrong_phase(self):
        """`None` leaves the gate standing aside."""

        class _BrokenLedger(FakeFundingLedger):
            async def last_recorded_at(self, *, position_id, exchange):
                raise RuntimeError("connection reset")

        times = await self._uc(_BrokenLedger())._settlement_times(_build_open_position())

        assert times is None


# Cross margin model


def _balance(venue: str, *, equity: str, maintenance: str | None = None) -> Balance:
    return Balance(
        exchange=Exchange(venue),
        total_equity=Money(Decimal(equity)),
        used_margin=Money.zero(),
        free_margin=Money(Decimal(equity)),
        timestamp=ANCHOR,
        maintenance_margin=None if maintenance is None else Money(Decimal(maintenance)),
    )


def _build_cross_uc(*, positions, rates, gateways, exit_cfg=None, maintenance_rate: str = "0.01"):
    from bot.domain.services.liquidation_policy import CrossMarginPolicy, LiquidationPolicy

    return EvaluateExitsUseCase(
        positions=positions,
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        liquidity=FakeLiquidityChecker(),
        watermarks=FakeWatermarkStore(),
        clock=FakeClock(current=ANCHOR + timedelta(hours=10)),
        rate_service=RatePersistenceService(),
        exit_policy=ExitPolicy(exit_cfg or _exit_cfg(margin_pre_liq_threshold="0.4")),
        liquidation_policy=LiquidationPolicy(leverage=Decimal(1)),
        cross_margin_policy=CrossMarginPolicy(maintenance_rate=Decimal(maintenance_rate)),
        position_size_usd=Decimal(6000),
    )


class TestCrossMarginModel:
    """The pre-liq branch reads each venue's account, not the leg's own margin."""

    @staticmethod
    async def _scene(*, mid: str, aster_equity: str, binance_equity: str, aster_maintenance: str | None = None):
        positions = FakePositionRepository()
        await positions.save(_build_open_position())
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        symbol = Symbol("BTCUSDT")
        _setup_rates_and_quotes(rates, gateways, symbol, "0.0001", "0.0002", anchor=ANCHOR + timedelta(hours=10))
        for venue in ("aster", "binance"):
            gateways[Exchange(venue)].quotes[symbol] = quote(
                symbol=symbol, exchange=Exchange(venue), mid_price=mid, anchor=ANCHOR + timedelta(hours=10)
            )
        gateways[Exchange("aster")].balance = _balance("aster", equity=aster_equity, maintenance=aster_maintenance)
        gateways[Exchange("binance")].balance = _balance("binance", equity=binance_equity)
        return positions, rates, gateways

    @pytest.mark.asyncio
    async def test_a_pump_that_drains_the_short_s_venue_closes_the_pair(self):
        positions, rates, gateways = await self._scene(mid="87000", aster_equity="8700", binance_equity="3300")
        uc = _build_cross_uc(positions=positions, rates=rates, gateways=gateways)

        [ev] = (await uc.execute()).evaluations

        assert ev.decision.should_exit
        assert ev.decision.branch == "venue_margin_pre_liq"
        assert ev.margin_status is not None
        assert ev.margin_status.exit_branch == "venue_margin_pre_liq"

    @pytest.mark.asyncio
    async def test_the_same_pump_on_a_cushioned_venue_holds(self):
        positions, rates, gateways = await self._scene(mid="87000", aster_equity="8700", binance_equity="20000")
        uc = _build_cross_uc(positions=positions, rates=rates, gateways=gateways)

        [ev] = (await uc.execute()).evaluations

        assert not ev.decision.should_exit
        assert ev.margin_status is not None
        assert ev.margin_status.min_ratio == Decimal(1)  # the winning long reports 1 ...
        assert ev.margin_status.short_leg.margin_ratio > Decimal(2)  # ... and the losing short is far from the line

    @pytest.mark.asyncio
    async def test_a_dump_at_1x_holds_where_the_isolated_model_fired(self):
        positions, rates, gateways = await self._scene(mid="24000", aster_equity="2400", binance_equity="9600")
        uc = _build_cross_uc(positions=positions, rates=rates, gateways=gateways)

        [ev] = (await uc.execute()).evaluations

        assert not ev.decision.should_exit
        assert ev.margin_status is not None
        assert ev.margin_status.min_ratio > Decimal("0.9")

    @pytest.mark.asyncio
    async def test_the_venue_s_maintenance_figure_is_used_when_reported(self):
        # Ratio-wise identical to the pump scene, but aster reports a
        # maintenance line big enough to push its ratio under 0.4 even though
        # the LONG there is winning -> the winning leg still holds.
        positions, rates, gateways = await self._scene(
            mid="87000", aster_equity="8700", binance_equity="20000", aster_maintenance="6000"
        )
        uc = _build_cross_uc(positions=positions, rates=rates, gateways=gateways)

        [ev] = (await uc.execute()).evaluations

        assert not ev.decision.should_exit  # aster is thin, but our leg there is the winner
        assert ev.margin_status is not None
        assert ev.margin_status.min_ratio == Decimal(1)

    @pytest.mark.asyncio
    async def test_a_venue_that_cannot_be_read_leaves_the_branch_aside(self):
        positions, rates, gateways = await self._scene(mid="87000", aster_equity="8700", binance_equity="3300")

        async def _boom():
            raise RuntimeError("binance down")

        gateways[Exchange("binance")].fetch_balance = _boom  # type: ignore[method-assign]
        uc = _build_cross_uc(positions=positions, rates=rates, gateways=gateways)

        [ev] = (await uc.execute()).evaluations

        assert not ev.decision.should_exit
        assert ev.margin_status is None

    @pytest.mark.asyncio
    async def test_account_pressure_reuses_the_tick_s_balances(self):
        # Both overlays on: the cross model holds (cushioned venue) and the
        # account-pressure overlay fires from the same balance read.
        positions, rates, gateways = await self._scene(mid="60000", aster_equity="8700", binance_equity="20000")
        gateways[Exchange("aster")].balance = Balance(
            exchange=Exchange("aster"),
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("95")),
            free_margin=Money(Decimal("5")),
            timestamp=ANCHOR,
        )
        calls = {"n": 0}
        original = gateways[Exchange("aster")].fetch_balance

        async def counting():
            calls["n"] += 1
            return await original()

        gateways[Exchange("aster")].fetch_balance = counting  # type: ignore[method-assign]
        uc = _build_cross_uc(
            positions=positions,
            rates=rates,
            gateways=gateways,
            exit_cfg=_exit_cfg(account_margin_exit_ratio="0.85"),
        )

        [ev] = (await uc.execute()).evaluations

        assert ev.decision.branch == "account_pressure"
        assert calls["n"] == 1


class TestVenueMarginStatuses:
    """The per-venue aggregation the cross model rests on."""

    @staticmethod
    def _prepared(pos, stats=None):
        from bot.application.use_cases.evaluate_exits import _Prepared

        return _Prepared(position=pos, stats=stats, unrealized_pnl=Money.zero(), watermark=None, settlements=None)

    def _uc(self, gateways=None):
        return _build_cross_uc(positions=FakePositionRepository(), rates=FakeRateRepository(), gateways=gateways or {})

    def test_an_unquoted_position_counts_at_its_entry_notional(self):
        # No stats -> entry price stands in, so the venue's notional is not
        # under-counted (which would over-state the cushion).
        uc = self._uc()
        pos = _build_open_position()
        statuses = uc._venue_margin_statuses(
            [self._prepared(pos)],
            {"aster": _balance("aster", equity="6000"), "binance": _balance("binance", equity="6000")},
        )
        assert statuses["aster"].notional == Decimal("6000")  # 0.1 * 60000
        assert statuses["binance"].notional == Decimal("6001")  # 0.1 * 60010
        assert statuses["aster"].maintenance_source == "rate"

    def test_a_venue_without_a_balance_gets_no_status(self):
        uc = self._uc()
        statuses = uc._venue_margin_statuses(
            [self._prepared(_build_open_position())], {"aster": _balance("aster", equity="1")}
        )
        assert set(statuses) == {"aster"}

    def test_a_thin_venue_with_no_losing_leg_is_reported_not_acted_on(self, caplog):
        # Equity says "drained", but at entry prices nothing is losing: a
        # reading problem, logged, and the leg ratios stay at 1.
        uc = self._uc()
        statuses = uc._venue_margin_statuses(
            [self._prepared(_build_open_position())],
            {"aster": _balance("aster", equity="100"), "binance": _balance("binance", equity="6000")},
        )
        assert statuses["aster"].margin_ratio < Decimal("0.4")

    @pytest.mark.asyncio
    async def test_fetch_balances_skips_venues_without_a_gateway(self):
        uc = self._uc({Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster"))})
        balances = await uc._fetch_balances({"aster", "okx"})
        assert set(balances) == {"aster"}
