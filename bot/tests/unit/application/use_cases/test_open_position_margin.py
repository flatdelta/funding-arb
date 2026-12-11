"""Tests for KillSwitch guard integration in OpenPositionUseCase."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.balance import Balance
from bot.application.ports.funding_submitter import FundingRequest
from bot.application.ports.trade_repository import TradeRecord
from bot.application.use_cases.daily_pnl import DailyPnLTracker
from bot.application.use_cases.kill_switch import KillSwitchUseCase
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.application.use_cases.open_position import (
    Opened,
    OpenPositionUseCase,
    OpenRequest,
    Rejected,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.services.config import FilterConfig
from bot.domain.services.entry_validator import (
    EntryValidator,
    RejectionReason,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.null_symbols_filters import (
    NullSymbolFiltersProvider,
)
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeHaltSwitch,
    FakeNotifier,
    FakeOrderRepository,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)
from bot.tests.unit.domain.entities._builders import make_pair_stats


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")


# Builders


def _opp() -> ScoredOpportunity:
    stats = make_pair_stats(symbol="BTCUSDT", stability_3d="0.9", avg_apr_3d="3.0")
    return ScoredOpportunity(
        stats=stats,
        score=Ratio.from_fraction("0.8"),
        persistence_score=Ratio.from_fraction("0.9"),
        breakeven_score=Ratio.from_fraction("0.7"),
        magnitude_score=Ratio.from_fraction("0.6"),
        streak_score=Ratio.from_fraction("0.5"),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(12),
        expected_daily_funding=Money.usd("1"),
    )


def _validator() -> EntryValidator:
    return EntryValidator(
        filter_config=FilterConfig(
            min_rate_history_hours=Decimal(24),
            min_avg_spread_3d_apr=AnnualRate.from_fraction("1.0"),
            min_rate_stability_3d=Ratio.from_fraction("0.5"),
            max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
        ),
        min_score=Ratio.from_fraction("0.5"),
        min_liquidity=Ratio.from_fraction("0.5"),
        live_basis_slippage_tolerance=SlippagePct.from_percent("0.5"),
    )


def _balance(total: str, used: str, exchange: str = "aster") -> Balance:
    return Balance(
        exchange=Exchange(exchange),
        total_equity=Money(Decimal(total)),
        used_margin=Money(Decimal(used)),
        free_margin=Money(Decimal(total) - Decimal(used)),
        timestamp=ANCHOR,
    )


def _loss_trade(amount: str, *, closed_at: datetime = ANCHOR) -> TradeRecord:
    return TradeRecord(
        position_id=PositionId.generate(),
        symbol=Symbol("ETHUSDT"),
        long_exchange=ASTER,
        short_exchange=BINANCE,
        opened_at=closed_at - timedelta(hours=1),
        closed_at=closed_at,
        long_entry_price=Price(Decimal("2500")),
        long_exit_price=Price(Decimal("2490")),
        short_entry_price=Price(Decimal("2500")),
        short_exit_price=Price(Decimal("2490")),
        quantity=Quantity(Decimal("0.5")),
        funding_received=Money.zero(),
        realized_pnl=Money(Decimal(amount)),
        total_fees=Money.zero(),
        close_reason=ExitReason.SPREAD_DECAYED,
    )


class FakeFundingSubmitter:
    def __init__(self) -> None:
        self.submitted: list[FundingRequest] = []

    async def submit(self, request: FundingRequest) -> None:
        self.submitted.append(request)


def _build(
    *,
    long_balance: Balance | None = None,
    short_balance: Balance | None = None,
    halted: bool = False,
    halt_reason: str | None = None,
    prior_trades: list[TradeRecord] | None = None,
    daily_loss_limit_usd: Decimal = Decimal("500"),
    max_ratio: Decimal = Decimal("0.75"),
    kill_switch_enabled: bool = True,
    funding_submitter: FakeFundingSubmitter | None = None,
    funding_amount_usd: Decimal = Decimal(0),
    funding_currency: str = "USDT",
    funding_currency_by_venue: dict[str, str] | None = None,
    funding_target_usd: Decimal | None = None,
    clock_now: datetime = ANCHOR,
):
    long_gw = FakeExchangeGateway(exchange_name=ASTER)
    short_gw = FakeExchangeGateway(exchange_name=BINANCE)
    if long_balance is not None:
        long_gw.balance = long_balance
    if short_balance is not None:
        short_gw.balance = short_balance
    gws = {ASTER: long_gw, BINANCE: short_gw}

    trades = FakeTradeRepository()
    for t in prior_trades or []:
        trades.appended.append(t)

    halt = FakeHaltSwitch(halted=halted, reason_text=halt_reason)
    clock = FakeClock(current=clock_now)
    positions = FakePositionRepository()
    orders = FakeOrderRepository()
    uow_factory = make_uow_factory(positions, trades, orders)
    pnl = DailyPnLTracker(uow_factory=uow_factory, clock=clock)
    margin = MarginMonitorUseCase(gateways=gws, max_margin_ratio=max_ratio)
    kill_switch = (
        KillSwitchUseCase(
            halt_switch=halt,
            daily_pnl=pnl,
            margin_monitor=margin,
            daily_loss_limit_usd=daily_loss_limit_usd,
        )
        if kill_switch_enabled
        else None
    )

    uc = OpenPositionUseCase(
        uow_factory=uow_factory,
        gateways=gws,
        event_bus=FakeEventBus(),
        notifier=FakeNotifier(),
        clock=clock,
        validator=_validator(),
        fee_provider=FakeFeeProvider(),
        positions=positions,
        max_positions=10,
        symbol_filters=NullSymbolFiltersProvider(),
        kill_switch=kill_switch,
        funding_submitter=funding_submitter,
        funding_amount_usd=funding_amount_usd,
        funding_currency=funding_currency,
        funding_currency_by_venue=funding_currency_by_venue,
        funding_target_usd=funding_target_usd,
    )
    return uc, long_gw, short_gw, orders, positions


def _request() -> OpenRequest:
    return OpenRequest(
        opportunity=_opp(),
        quantity=Quantity(Decimal("0.1")),
        live_entry_basis=SlippagePct.from_percent("0.1"),
        live_spread_hourly=Decimal("0.001"),
        min_live_spread_hourly=Decimal("0.0001"),
    )


# Halt blocks


class TestHaltBlocks:
    @pytest.mark.asyncio
    async def test_halt_blocks_entry_with_exchange_unavailable(self) -> None:
        uc, long_gw, short_gw, _, _ = _build(halted=True, halt_reason="maintenance")
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.EXCHANGE_UNAVAILABLE
        assert "halted" in result.reason.lower()
        # No order placement, no persisted orders
        assert long_gw.placed == []
        assert short_gw.placed == []


# Daily loss blocks


class TestDailyLossBlocks:
    @pytest.mark.asyncio
    async def test_loss_exceeding_limit_blocks_entry(self) -> None:
        uc, long_gw, short_gw, _, _ = _build(
            prior_trades=[_loss_trade("-600")],
            daily_loss_limit_usd=Decimal("500"),
        )
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.EXCHANGE_UNAVAILABLE
        assert "daily loss" in result.reason.lower()
        assert long_gw.placed == []
        assert short_gw.placed == []

    @pytest.mark.asyncio
    async def test_loss_at_limit_allowed(self) -> None:
        """Boundary: -500 is not < -500, so entry allowed."""
        uc, *_ = _build(
            prior_trades=[_loss_trade("-500")],
            daily_loss_limit_usd=Decimal("500"),
        )
        result = await uc.execute(_request())
        assert isinstance(result, Opened)


# Margin blocks


class TestMarginBlocks:
    @pytest.mark.asyncio
    async def test_long_over_threshold_blocks(self) -> None:
        uc, long_gw, short_gw, _, _ = _build(
            long_balance=_balance("1000", "900", "aster"),  # ratio 0.9
            short_balance=_balance("1000", "500", "binance"),
        )
        result = await uc.execute(_request())

        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.MARGIN_INSUFFICIENT
        assert long_gw.placed == []
        assert short_gw.placed == []

    @pytest.mark.asyncio
    async def test_short_over_threshold_blocks(self) -> None:
        uc, _, _, _, _ = _build(
            long_balance=_balance("1000", "500", "aster"),
            short_balance=_balance("1000", "900", "binance"),
        )
        result = await uc.execute(_request())
        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.MARGIN_INSUFFICIENT

    @pytest.mark.asyncio
    async def test_both_over_threshold_blocks(self) -> None:
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "900", "binance"),
        )
        result = await uc.execute(_request())
        assert isinstance(result, Rejected)
        assert result.rejection is RejectionReason.MARGIN_INSUFFICIENT


# All-clear proceeds


class TestAllClear:
    @pytest.mark.asyncio
    async def test_both_under_threshold_proceeds_to_open(self) -> None:
        uc, *_ = _build(
            long_balance=_balance("1000", "200", "aster"),
            short_balance=_balance("1000", "100", "binance"),
        )
        result = await uc.execute(_request())
        assert isinstance(result, Opened)

    @pytest.mark.asyncio
    async def test_dry_run_default_balance_passes(self) -> None:
        uc, *_ = _build()
        result = await uc.execute(_request())
        assert isinstance(result, Opened)


# Backward compat: kill_switch=None means no guard


class TestGuardOptional:
    @pytest.mark.asyncio
    async def test_no_kill_switch_skips_guard(self) -> None:
        uc, *_ = _build(
            long_balance=_balance("1000", "950", "aster"),  # unsafe but no guard
            short_balance=_balance("1000", "950", "binance"),
            kill_switch_enabled=False,
        )
        result = await uc.execute(_request())
        assert isinstance(result, Opened)


# Treasury funding intent on margin block (non-blocking)


class TestFundingSubmitter:
    """When a margin block rejects the open, the UC asks treasury to top up the unsafe venue(s)."""

    @pytest.mark.asyncio
    async def test_long_unsafe_submits_funding_for_long_exchange(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),  # unsafe
            short_balance=_balance("1000", "500", "binance"),
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        result = await uc.execute(_request())
        assert isinstance(result, Rejected)
        # one funding intent for the unsafe long exchange
        (req,) = submitter.submitted
        assert req.dest_exchange == ASTER
        assert req.currency == "USDT"
        assert req.amount == Decimal("500")

    @pytest.mark.asyncio
    async def test_short_unsafe_submits_funding_for_short_exchange(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "500", "aster"),
            short_balance=_balance("1000", "900", "binance"),  # unsafe
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        await uc.execute(_request())
        (req,) = submitter.submitted
        assert req.dest_exchange == BINANCE

    @pytest.mark.asyncio
    async def test_the_request_names_both_legs_of_the_entry(self) -> None:
        """Only binance is starved, but aster is the venue a lender would drain to fund it -- the safe
        leg travels on the request too.
        """
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "500", "aster"),
            short_balance=_balance("1000", "900", "binance"),  # unsafe
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        await uc.execute(_request())
        (req,) = submitter.submitted
        assert set(req.entry_venues) == {ASTER, BINANCE}

    @pytest.mark.asyncio
    async def test_both_unsafe_submits_one_per_exchange(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "900", "binance"),
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        await uc.execute(_request())
        venues = {r.dest_exchange for r in submitter.submitted}
        assert venues == {ASTER, BINANCE}

    @pytest.mark.asyncio
    async def test_idempotency_key_per_venue_per_hour(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "500", "binance"),
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        await uc.execute(_request())
        await uc.execute(_request())  # same hour repeats use same key
        keys = {r.idempotency_key for r in submitter.submitted}
        # all two submits collapse to the same idempotency_key (the
        # FundingIntentClient's UNIQUE will dedup, but bot also short-circuits)
        assert len(keys) == 1
        (key,) = keys
        assert "aster" in key.lower()
        assert ANCHOR.strftime("%Y%m%d%H") in key

    @pytest.mark.asyncio
    async def test_no_submitter_no_call(self) -> None:
        # backward compat: when funding_submitter is None, no behavioral change.
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "500", "binance"),
            funding_submitter=None,
        )
        result = await uc.execute(_request())
        assert isinstance(result, Rejected)  # unchanged

    @pytest.mark.asyncio
    async def test_no_amount_no_call(self) -> None:
        # safety: with submitter wired but amount=0, do nothing (operator ramp
        # pattern - wire infra, leave it off via amount until ready).
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "500", "binance"),
            funding_submitter=submitter,
            funding_amount_usd=Decimal(0),
        )
        await uc.execute(_request())
        assert submitter.submitted == []

    @pytest.mark.asyncio
    async def test_halt_block_no_funding_call(self) -> None:
        # only margin blocks should trigger funding; halt is operator-controlled.
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            halted=True,
            halt_reason="maintenance",
            funding_submitter=submitter,
            funding_amount_usd=Decimal("500"),
        )
        await uc.execute(_request())
        assert submitter.submitted == []

    @pytest.mark.asyncio
    async def test_submitter_error_does_not_break_open_flow(self) -> None:
        class _BoomSubmitter:
            async def submit(self, request: FundingRequest) -> None:
                raise RuntimeError("treasury DB down")

        uc, *_ = _build(
            long_balance=_balance("1000", "900", "aster"),
            short_balance=_balance("1000", "500", "binance"),
            funding_submitter=_BoomSubmitter(),
            funding_amount_usd=Decimal("500"),
        )
        result = await uc.execute(_request())
        # The Rejected verdict still surfaces; the treasury submit failure is
        # logged but never propagates - the bot decides on its own state.
        assert isinstance(result, Rejected)


class TestRequestFundingForVenues:
    @pytest.mark.asyncio
    async def test_submits_one_intent_per_venue(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(funding_submitter=submitter, funding_amount_usd=Decimal("200"))
        await uc.request_funding_for_venues(venue_free={ASTER: None, BINANCE: None}, symbol=Symbol("SIRENUSDT"))
        venues = {r.dest_exchange for r in submitter.submitted}
        assert venues == {ASTER, BINANCE}
        # no target configured -> flat floor amount
        assert all(r.amount == Decimal("200") for r in submitter.submitted)
        assert all("SIREN" in r.ref for r in submitter.submitted)
        # No claim made, none invented: the field is the caller's to fill.
        assert all(r.entry_venues == () for r in submitter.submitted)

    @pytest.mark.asyncio
    async def test_entry_venues_travel_on_every_request(self) -> None:
        """The orchestrator knows both legs of each candidate it asks money for; each per-venue request
        carries the whole set.
        """
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(funding_submitter=submitter, funding_amount_usd=Decimal("200"))
        await uc.request_funding_for_venues(
            venue_free={BINANCE: None}, symbol=Symbol("SIRENUSDT"), entry_venues=(ASTER, BINANCE)
        )
        (req,) = submitter.submitted
        assert req.dest_exchange == BINANCE
        assert req.entry_venues == (ASTER, BINANCE)

    @pytest.mark.asyncio
    async def test_idempotency_key_per_venue_per_hour(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(funding_submitter=submitter, funding_amount_usd=Decimal("200"))
        await uc.request_funding_for_venues(venue_free={BINANCE: None}, symbol=Symbol("SIRENUSDT"))
        (req,) = submitter.submitted
        assert "binance" in req.idempotency_key.lower()
        assert ANCHOR.strftime("%Y%m%d%H") in req.idempotency_key

    @pytest.mark.asyncio
    async def test_key_differs_across_hours_so_rejected_venue_retries(self) -> None:
        s1 = FakeFundingSubmitter()
        uc1, *_ = _build(funding_submitter=s1, funding_amount_usd=Decimal("200"), clock_now=ANCHOR)
        await uc1.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("IPUSDT"))

        s2 = FakeFundingSubmitter()
        uc2, *_ = _build(
            funding_submitter=s2,
            funding_amount_usd=Decimal("200"),
            clock_now=ANCHOR + timedelta(hours=1),
        )
        await uc2.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("IPUSDT"))

        (k1,) = [r.idempotency_key for r in s1.submitted]
        (k2,) = [r.idempotency_key for r in s2.submitted]
        assert k1 != k2  # different hour -> fresh key -> the retry actually fires

    @pytest.mark.asyncio
    async def test_no_submitter_no_error(self) -> None:
        uc, *_ = _build(funding_submitter=None, funding_amount_usd=Decimal("200"))
        await uc.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("SIRENUSDT"))  # no raise

    @pytest.mark.asyncio
    async def test_zero_amount_no_call(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(funding_submitter=submitter, funding_amount_usd=Decimal(0))
        await uc.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("SIRENUSDT"))
        assert submitter.submitted == []

    @pytest.mark.asyncio
    async def test_submitter_error_swallowed(self) -> None:
        class _Boom:
            async def submit(self, request: FundingRequest) -> None:
                raise RuntimeError("treasury down")

        uc, *_ = _build(funding_submitter=_Boom(), funding_amount_usd=Decimal("200"))
        await uc.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("SIRENUSDT"))  # no raise


class TestDeficitAwareFunding:
    @pytest.mark.asyncio
    async def test_funds_real_shortfall_to_target(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),  # floor
            funding_target_usd=Decimal("360"),  # target free
        )
        # bitget-like: free 55 -> request 360-55 = 305 (> floor 200)
        await uc.request_funding_for_venues(venue_free={ASTER: Decimal("55")}, symbol=Symbol("SIRENUSDT"))
        (req,) = submitter.submitted
        assert req.amount == Decimal("310")

    @pytest.mark.asyncio
    async def test_floor_applies_when_deficit_below_floor(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),
            funding_target_usd=Decimal("360"),
        )
        # free 300 -> deficit 60 < floor 200 -> send floor 200 (avoid dust)
        await uc.request_funding_for_venues(venue_free={ASTER: Decimal("300")}, symbol=Symbol("SIRENUSDT"))
        (req,) = submitter.submitted
        assert req.amount == Decimal("200")

    @pytest.mark.asyncio
    async def test_flat_when_free_unknown(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),
            funding_target_usd=Decimal("360"),
        )
        await uc.request_funding_for_venues(venue_free={ASTER: None}, symbol=Symbol("SIRENUSDT"))
        (req,) = submitter.submitted
        assert req.amount == Decimal("200")

    @pytest.mark.asyncio
    async def test_flat_when_no_target(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(funding_submitter=submitter, funding_amount_usd=Decimal("200"))
        # target None -> flat regardless of free
        await uc.request_funding_for_venues(venue_free={ASTER: Decimal("10")}, symbol=Symbol("SIRENUSDT"))
        (req,) = submitter.submitted
        assert req.amount == Decimal("200")

    @pytest.mark.asyncio
    async def test_margin_reject_path_is_deficit_aware(self) -> None:
        # The execute() margin-rejection path also funds deficit-aware.
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            long_balance=_balance("1000", "950", "aster"),  # free 50, unsafe
            short_balance=_balance("1000", "500", "binance"),  # free 500, safe
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),
            funding_target_usd=Decimal("360"),
        )
        await uc.execute(_request())
        (req,) = submitter.submitted
        assert req.dest_exchange == ASTER
        assert req.amount == Decimal("315")


class TestPerVenueFundingCurrency:
    """USDC-margined venues cannot receive USDT."""

    @pytest.mark.asyncio
    async def test_usdc_venue_gets_usdc_and_others_keep_default(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),
            funding_currency="USDT",
            funding_currency_by_venue={"hyperliquid": "USDC"},
        )

        await uc._submit_funding(
            free_by_venue={Exchange("hyperliquid"): Decimal(0), Exchange("binance"): Decimal(0)},
            symbol=Symbol("BTCUSDT"),
        )

        by_venue = {r.dest_exchange.name.lower(): r.currency for r in submitter.submitted}
        assert by_venue == {"hyperliquid": "USDC", "binance": "USDT"}

    @pytest.mark.asyncio
    async def test_empty_override_map_uses_the_default_everywhere(self) -> None:
        submitter = FakeFundingSubmitter()
        uc, *_ = _build(
            funding_submitter=submitter,
            funding_amount_usd=Decimal("200"),
            funding_currency="USDT",
        )

        await uc._submit_funding(
            free_by_venue={Exchange("hyperliquid"): Decimal(0)},
            symbol=Symbol("BTCUSDT"),
        )

        (req,) = submitter.submitted
        assert req.currency == "USDT"
