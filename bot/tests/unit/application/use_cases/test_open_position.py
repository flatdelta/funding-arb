"""Tests for OpenPositionUseCase - including saga rollback behavior."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.order import OrderResult, OrderStatus
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.use_cases.open_position import (
    HalfOpen,
    Opened,
    OpenPositionUseCase,
    OpenRequest,
    Rejected,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.entities.position_types import PositionState
from bot.domain.services.config import (
    FilterConfig,
)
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
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    Symbol,
)
from bot.infrastructure.market_data.null_symbols_filters import (
    NullSymbolFiltersProvider,
)
from bot.tests.unit.application._fakes.builders import quote
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeNotifier,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)
from bot.tests.unit.domain.entities._builders import make_pair_stats


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


# Shared builders


def _make_opportunity(
    symbol: str = "BTCUSDT",
    score: str = "0.8",
) -> ScoredOpportunity:
    stats = make_pair_stats(symbol=symbol, stability_3d="0.9", avg_apr_3d="3.0")
    return ScoredOpportunity(
        stats=stats,
        score=Ratio.from_fraction(score),
        persistence_score=Ratio.from_fraction("0.9"),
        breakeven_score=Ratio.from_fraction("0.7"),
        magnitude_score=Ratio.from_fraction("0.6"),
        streak_score=Ratio.from_fraction("0.5"),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(12),
        expected_daily_funding=Money.usd("1"),
    )


def _validator(min_score: str = "0.5", basis_tol: str = "0.5") -> EntryValidator:
    return EntryValidator(
        filter_config=FilterConfig(
            min_rate_history_hours=Decimal(24),
            min_avg_spread_3d_apr=AnnualRate.from_fraction("1.0"),
            min_rate_stability_3d=Ratio.from_fraction("0.5"),
            max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
        ),
        min_score=Ratio.from_fraction(min_score),
        min_liquidity=Ratio.from_fraction("0.5"),
        live_basis_slippage_tolerance=SlippagePct.from_percent(basis_tol),
    )


def _make_gateways(
    *,
    long_ex: str = "aster",
    short_ex: str = "binance",
):
    return {
        Exchange(long_ex): FakeExchangeGateway(exchange_name=Exchange(long_ex)),
        Exchange(short_ex): FakeExchangeGateway(exchange_name=Exchange(short_ex)),
    }


def _build_uc(
    *,
    gateways: dict,
    positions: FakePositionRepository | None = None,
    trades: FakeTradeRepository | None = None,
    notifier: FakeNotifier | None = None,
    event_bus: FakeEventBus | None = None,
    min_score: str = "0.5",
    max_positions: int = 10,
    symbol_filters: SymbolFiltersProvider | None = None,
    max_basis_deterioration: Decimal = Decimal("0"),
):
    positions = positions or FakePositionRepository()
    trades = trades or FakeTradeRepository()
    notifier = notifier or FakeNotifier()
    event_bus = event_bus or FakeEventBus()
    return (
        OpenPositionUseCase(
            uow_factory=make_uow_factory(positions, trades),
            gateways=gateways,
            event_bus=event_bus,
            notifier=notifier,
            clock=FakeClock(current=ANCHOR),
            validator=_validator(min_score=min_score),
            fee_provider=FakeFeeProvider(),
            positions=positions,
            max_positions=max_positions,
            symbol_filters=symbol_filters or NullSymbolFiltersProvider(),
            max_basis_deterioration=max_basis_deterioration,
        ),
        positions,
        trades,
        notifier,
        event_bus,
    )


def _failing_order_result(request) -> OrderResult:
    return OrderResult(
        request=request,
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity.zero() if False else Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
    )


# Validation path


class TestValidationRejection:
    @pytest.mark.asyncio
    async def test_low_score_rejected_before_orders(self):
        gateways = _make_gateways()
        uc, _positions, _, _, _ = _build_uc(gateways=gateways, min_score="0.99")
        opp = _make_opportunity(score="0.5")

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.SCORE_TOO_LOW
        # No orders placed
        for gw in gateways.values():
            assert gw.placed == []

    @pytest.mark.asyncio
    async def test_missing_gateway_rejected(self):
        gateways = {Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster"))}
        uc, _, _, _, _ = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert "gateway" in decision.reason.lower()


# Happy path


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_both_legs_fill_produces_opened(self):
        gateways = _make_gateways()
        # Both gateways default-produce FILLED results.
        uc, positions, _, _, _event_bus = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Opened)
        assert decision.position.state is PositionState.OPEN
        # Both orders placed in order: long first, then short
        assert len(gateways[Exchange("aster")].placed) == 1
        assert len(gateways[Exchange("binance")].placed) == 1
        assert gateways[Exchange("aster")].placed[0].side is Side.LONG
        assert gateways[Exchange("binance")].placed[0].side is Side.SHORT
        # Persisted
        saved = await positions.list_open()
        assert len(saved) == 1

    @pytest.mark.asyncio
    async def test_events_dispatched_after_commit(self):
        gateways = _make_gateways()
        uc, _positions, _, _, event_bus = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        # One PositionOpened event should be on the bus
        from bot.domain.events.position_events import PositionOpened

        assert any(isinstance(e, PositionOpened) for e in event_bus.published)


# Saga: short fails


class TestSagaRollback:
    @pytest.mark.asyncio
    async def test_short_fails_long_rolled_back_returns_rejected(self):
        gateways = _make_gateways()
        # Short gateway returns a rejection on its first call.
        short_gw = gateways[Exchange("binance")]
        short_gw.next_order_results = [
            _failing_order_result(request=None)  # placeholder; request attached after
        ]
        # Hack: FakeExchangeGateway.place_order uses pop(0), which returns an
        # OrderResult with request=None.

        async def place_rejecting(req):
            short_gw.placed.append(req)
            return OrderResult(
                request=req,
                status=OrderStatus.REJECTED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
            )

        short_gw.place_order = place_rejecting

        uc, positions, _, notifier, _event_bus = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        # Long leg placed twice: open + rollback
        long_gw = gateways[Exchange("aster")]
        assert len(long_gw.placed) == 2
        assert long_gw.placed[0].side is Side.LONG
        assert long_gw.placed[1].side is Side.SHORT  # rollback = opposite
        # Open leg is a fresh entry, not a reduce.
        assert long_gw.placed[0].reduce_only is False
        assert long_gw.placed[1].reduce_only is True
        # Short leg placed once (failed)
        assert len(gateways[Exchange("binance")].placed) == 1
        # No position persisted (rollback succeeded; clean rejection path)
        assert await positions.list_open() == []
        # Warning emitted
        assert any(n[0].value == "warning" for n in notifier.sent)

    @pytest.mark.asyncio
    async def test_short_fails_and_rollback_fails_returns_half_open(self):
        """Both short and rollback fail => HalfOpen."""
        gateways = _make_gateways()
        long_gw = gateways[Exchange("aster")]
        short_gw = gateways[Exchange("binance")]

        # Long: first call fills, second (rollback) fails.
        call_count = {"long": 0}
        # original long_gw.place_order saved by monkey-patch below

        async def long_place(req):
            call_count["long"] += 1
            long_gw.placed.append(req)
            if call_count["long"] == 1:
                # First call - FILLED
                return OrderResult(
                    request=req,
                    status=OrderStatus.FILLED,
                    fill_price=Price.of("60000"),
                    filled_quantity=req.quantity,
                    fees_paid=Money.zero(),
                    exchange_order_id="long-1",
                    filled_at=ANCHOR,
                )
            # Rollback - FAILED
            return OrderResult(
                request=req,
                status=OrderStatus.FAILED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
            )

        async def short_place(req):
            short_gw.placed.append(req)
            return OrderResult(
                request=req,
                status=OrderStatus.REJECTED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
            )

        long_gw.place_order = long_place
        short_gw.place_order = short_place

        uc, positions, _, notifier, event_bus = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, HalfOpen)
        # The order attempts: long (fill) + short (reject) + long rollback (fail)
        assert call_count["long"] == 2
        # A failed position was persisted
        failed = [p for p in positions._by_id.values() if p.state is PositionState.FAILED]
        assert len(failed) == 1
        # ERROR-severity alert emitted
        assert any(n[0].value == "error" for n in notifier.sent)
        # No PositionOpened event (since we didn't commit an opened aggregate)
        from bot.domain.events.position_events import PositionOpened

        assert not any(isinstance(e, PositionOpened) for e in event_bus.published)


# Pre-fill basis freshness check


class TestPrefillBasisCheck:
    """Re-quote both legs before placing the long order; reject if basis has deteriorated by more than
    max_basis_deterioration since the scan tick.
    """

    @pytest.mark.asyncio
    async def test_disabled_when_tolerance_is_zero(self):
        """Default behavior: max_basis_deterioration=0 disables the check. get_quote should not block
        the open via prefill rejection even if quotes drift dramatically -- the check itself doesn't
        run.
        """
        gateways = _make_gateways()
        # Pre-populate quotes so other code paths (set_leverage, fills) have
        # something to work with.
        for exch_name, gw in gateways.items():
            gw.quotes[Symbol("BTCUSDT")] = quote(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange(exch_name.value if hasattr(exch_name, "value") else str(exch_name)),
                mid_price="60000",
                spread_pct="0.01",
                anchor=ANCHOR,
            )

        uc, _, _, _, _ = _build_uc(
            gateways=gateways,
            max_basis_deterioration=Decimal("0"),
        )
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        # The prefill check itself must not produce a rejection.
        if isinstance(decision, Rejected):
            assert decision.rejection != RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED

    @pytest.mark.asyncio
    async def test_basis_drift_within_tolerance_proceeds(self):
        """Fresh basis only marginally worse than scan basis -> proceed."""
        gateways = _make_gateways()
        # Symmetric quotes around the same mid: fresh basis ~ 0. scan_basis =
        # -0.02%, fresh_basis = 0%, deterioration = -0.02% - 0% = -0.02%
        # (negative, i.e. IMPROVED).
        for exch_name, gw in gateways.items():
            gw.quotes[Symbol("BTCUSDT")] = quote(
                symbol=Symbol("BTCUSDT"),
                exchange=Exchange(exch_name.value if hasattr(exch_name, "value") else str(exch_name)),
                mid_price="60000",
                spread_pct="0.01",
                anchor=ANCHOR,
            )

        uc, _, _, _, _ = _build_uc(
            gateways=gateways,
            max_basis_deterioration=Decimal("0.001"),  # 0.1%
        )
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        # Prefill must not block: drift was zero or improving.
        if isinstance(decision, Rejected):
            assert decision.rejection != RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED

    @pytest.mark.asyncio
    async def test_basis_deterioration_exceeds_tolerance_rejects(self):
        """Fresh basis dramatically worse than scan basis -> reject."""
        gateways = _make_gateways()
        # Long leg (aster): mid 60000.
        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60000",
            spread_pct="0.01",
            anchor=ANCHOR,
        )
        # Short leg (binance): mid much LOWER (59700 = -0.5%).
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="59700",
            spread_pct="0.01",
            anchor=ANCHOR,
        )

        uc, _, _, _, _ = _build_uc(
            gateways=gateways,
            max_basis_deterioration=Decimal("0.001"),  # 0.1%
        )
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert decision.rejection == RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED
        # No orders placed -- check fired before any fill
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0

    @pytest.mark.asyncio
    async def test_quote_failure_degrades_gracefully(self):
        """If get_quote raises, we don't block the entry on prefill -- the scan-time filter already
        authorized it.
        """
        gateways = _make_gateways()
        # binance has a quote, aster does not -> aster's get_quote raises.
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60000",
            spread_pct="0.01",
            anchor=ANCHOR,
        )

        uc, _, _, _, _ = _build_uc(
            gateways=gateways,
            max_basis_deterioration=Decimal("0.001"),
        )
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        # Prefill quote failure must not produce ENTRY_BASIS_WORSE_THAN_EXPECTED
        # rejection.
        if isinstance(decision, Rejected):
            assert decision.rejection != RejectionReason.ENTRY_BASIS_WORSE_THAN_EXPECTED

    def test_negative_max_basis_deterioration_rejected_in_init(self):
        """Constructor must refuse a negative tolerance; otherwise the sign convention in
        _prefill_basis_check (deterioration > tolerance) would silently flip and let bad fills
        through.
        """
        with pytest.raises(ValueError, match="max_basis_deterioration must be >= 0"):
            _build_uc(
                gateways=_make_gateways(),
                max_basis_deterioration=Decimal("-0.001"),
            )


# Long fails upfront


class TestLongFailsUpfront:
    @pytest.mark.asyncio
    async def test_long_rejection_yields_rejected_with_no_short_placed(self):
        gateways = _make_gateways()
        long_gw = gateways[Exchange("aster")]
        short_gw = gateways[Exchange("binance")]

        async def long_place(req):
            long_gw.placed.append(req)
            return OrderResult(
                request=req,
                status=OrderStatus.REJECTED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
            )

        long_gw.place_order = long_place

        uc, positions, _, _, _ = _build_uc(gateways=gateways)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        # Long placed once, short never attempted
        assert len(long_gw.placed) == 1
        assert short_gw.placed == []
        assert await positions.list_open() == []


@pytest.mark.asyncio
async def test_reject_duplicate_symbol():
    """If a symbol already has an OPEN position, reject without placing orders."""
    gateways = _make_gateways()
    positions = FakePositionRepository()

    # Pre-populate an open position for BTCUSDT
    from bot.domain.entities.position import LegFill, Position
    from bot.domain.value_objects.symbol import ExchangeKind, ExchangePair

    pair = ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )
    existing = Position.new(symbol=Symbol("BTCUSDT"), pair=pair)
    existing.open(
        long_fill=LegFill(exchange="aster", side=Side.LONG, quantity=Quantity(Decimal("0.1")), price=Price.of("100")),
        short_fill=LegFill(
            exchange="binance", side=Side.SHORT, quantity=Quantity(Decimal("-0.1")), price=Price.of("100")
        ),
        entry_slippage=SlippagePct.zero(),
        occurred_at=ANCHOR,
    )
    await positions.save(existing)

    uc, _, _, _, _ = _build_uc(gateways=gateways, positions=positions)
    opp = _make_opportunity(symbol="BTCUSDT")

    decision = await uc.execute(
        OpenRequest(
            opportunity=opp,
            quantity=Quantity(Decimal("0.1")),
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
    )
    assert isinstance(decision, Rejected)
    assert decision.rejection is RejectionReason.DUPLICATE_SYMBOL
    # No orders placed
    assert gateways[Exchange("aster")].placed == []
    assert gateways[Exchange("binance")].placed == []


@pytest.mark.asyncio
async def test_reject_max_positions_reached():
    """If max_positions is reached, reject without placing orders."""
    gateways = _make_gateways()
    positions = FakePositionRepository()

    # Fill up 2 positions (max_positions=2)
    from bot.domain.entities.position import LegFill, Position
    from bot.domain.value_objects.symbol import ExchangeKind, ExchangePair

    for sym in ("AAAUSDT", "BBBUSDT"):
        pair = ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("binance"),
            dex_side=ExchangeKind.DEX,
        )
        pos = Position.new(symbol=Symbol(sym), pair=pair)
        pos.open(
            long_fill=LegFill(
                exchange="aster", side=Side.LONG, quantity=Quantity(Decimal("0.1")), price=Price.of("100")
            ),
            short_fill=LegFill(
                exchange="binance", side=Side.SHORT, quantity=Quantity(Decimal("-0.1")), price=Price.of("100")
            ),
            entry_slippage=SlippagePct.zero(),
            occurred_at=ANCHOR,
        )
        await positions.save(pos)

    uc, _, _, _, _ = _build_uc(gateways=gateways, positions=positions, max_positions=2)
    opp = _make_opportunity(symbol="CCCUSDT")

    decision = await uc.execute(
        OpenRequest(
            opportunity=opp,
            quantity=Quantity(Decimal("0.1")),
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
    )
    assert isinstance(decision, Rejected)
    assert decision.rejection is RejectionReason.MAX_POSITIONS_REACHED


@pytest.mark.asyncio
async def test_allow_open_when_slots_available():
    """Opening is allowed when below max_positions and no duplicate."""
    gateways = _make_gateways()
    positions = FakePositionRepository()

    uc, _, _, _, _ = _build_uc(gateways=gateways, positions=positions, max_positions=5)
    opp = _make_opportunity()

    decision = await uc.execute(
        OpenRequest(
            opportunity=opp,
            quantity=Quantity(Decimal("0.1")),
            live_entry_basis=SlippagePct.from_percent("-0.02"),
            live_spread_hourly=Decimal("0.00005"),
            min_live_spread_hourly=Decimal("0.00001"),
        )
    )
    assert isinstance(decision, Opened)


class TestSymbolNotTradable:
    """OpenPositionUseCase rejects entries when SymbolFilters.tradable is False."""

    def _provider_with(self, *, long_tradable: bool, short_tradable: bool):
        from bot.domain.value_objects.symbol_filters import SymbolFilters
        from bot.infrastructure.market_data.in_memory_symbol_filters import (
            InMemorySymbolFiltersProvider,
        )

        provider = InMemorySymbolFiltersProvider()
        # Realistic step/min so that, when tradable is True, the entry proceeds
        # through quantity rounding without hitting a different rejection path.
        common = {
            "min_qty": Decimal("0.001"),
            "step_size": Decimal("0.001"),
            "min_notional": Decimal("5"),
            "price_tick": Decimal("0.01"),
        }
        provider.register(
            Exchange("aster"),
            Symbol("BTCUSDT"),
            SymbolFilters(**common, tradable=long_tradable),
        )
        provider.register(
            Exchange("binance"),
            Symbol("BTCUSDT"),
            SymbolFilters(**common, tradable=short_tradable),
        )
        return provider

    @pytest.mark.asyncio
    async def test_long_leg_not_tradable_rejects(self):
        gateways = _make_gateways()
        sf = self._provider_with(long_tradable=False, short_tradable=True)
        uc, _, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.SYMBOL_NOT_TRADABLE
        assert "aster" in decision.reason
        # No orders placed -- rejection happens before gateway call
        assert gateways[Exchange("aster")].placed == []
        assert gateways[Exchange("binance")].placed == []

    @pytest.mark.asyncio
    async def test_short_leg_not_tradable_rejects(self):
        gateways = _make_gateways()
        sf = self._provider_with(long_tradable=True, short_tradable=False)
        uc, _, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.SYMBOL_NOT_TRADABLE
        assert "binance" in decision.reason
        assert gateways[Exchange("aster")].placed == []
        assert gateways[Exchange("binance")].placed == []

    @pytest.mark.asyncio
    async def test_both_legs_not_tradable_lists_both_in_reason(self):
        gateways = _make_gateways()
        sf = self._provider_with(long_tradable=False, short_tradable=False)
        uc, _, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        assert decision.rejection is RejectionReason.SYMBOL_NOT_TRADABLE
        assert "aster" in decision.reason and "binance" in decision.reason

    @pytest.mark.asyncio
    async def test_both_tradable_proceeds_to_open(self):
        # Sanity: filters with both legs tradable and realistic step values
        # must not introduce a new failure mode.
        gateways = _make_gateways()
        sf = self._provider_with(long_tradable=True, short_tradable=True)
        uc, positions, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.1")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Opened)
        saved = await positions.list_open()
        assert len(saved) == 1

    @pytest.mark.asyncio
    async def test_tradable_check_runs_before_quantity_floor(self):
        # Tradability is a strictly cheaper, strictly earlier check than any
        # LOT_SIZE-driven rejection.
        gateways = _make_gateways()
        sf = self._provider_with(long_tradable=False, short_tradable=True)
        uc, _, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        # Tiny qty that, after step=0.001 floor, would be 0 and trip
        # QUANTITY_TOO_SMALL on the tradable=True path.
        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("0.0001")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )
        assert isinstance(decision, Rejected)
        # Critical: we get the tradability rejection, not the quantity one.
        assert decision.rejection is RejectionReason.SYMBOL_NOT_TRADABLE


class TestQuantityMaxCap:
    """OpenPositionUseCase clamps quantity to MARKET_LOT_SIZE.maxQty."""

    def _provider_with_cap(self, *, long_max_qty: Decimal, short_max_qty: Decimal):
        from bot.domain.value_objects.symbol_filters import SymbolFilters
        from bot.infrastructure.market_data.in_memory_symbol_filters import (
            InMemorySymbolFiltersProvider,
        )

        provider = InMemorySymbolFiltersProvider()
        common = {"min_qty": Decimal("1"), "step_size": Decimal("1")}
        provider.register(
            Exchange("aster"),
            Symbol("BTCUSDT"),
            SymbolFilters(**common, max_qty=long_max_qty),
        )
        provider.register(
            Exchange("binance"),
            Symbol("BTCUSDT"),
            SymbolFilters(**common, max_qty=short_max_qty),
        )
        return provider

    @pytest.mark.asyncio
    async def test_quantity_capped_to_market_lot_size_both_legs(self):
        # aster long capped at 5000, binance short uncapped (0).
        gateways = _make_gateways()
        sf = self._provider_with_cap(long_max_qty=Decimal("5000"), short_max_qty=Decimal("0"))
        uc, positions, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("7698")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )

        assert isinstance(decision, Opened)
        # Both legs placed at the capped quantity -> delta-neutral preserved.
        assert gateways[Exchange("aster")].placed[0].quantity == Quantity(Decimal("5000"))
        assert gateways[Exchange("binance")].placed[0].quantity == Quantity(Decimal("5000"))
        saved = await positions.list_open()
        assert len(saved) == 1

    @pytest.mark.asyncio
    async def test_quantity_below_cap_unchanged(self):
        gateways = _make_gateways()
        sf = self._provider_with_cap(long_max_qty=Decimal("5000"), short_max_qty=Decimal("0"))
        uc, _, _, _, _ = _build_uc(gateways=gateways, symbol_filters=sf)
        opp = _make_opportunity()

        decision = await uc.execute(
            OpenRequest(
                opportunity=opp,
                quantity=Quantity(Decimal("3000")),
                live_entry_basis=SlippagePct.from_percent("-0.02"),
                live_spread_hourly=Decimal("0.00005"),
                min_live_spread_hourly=Decimal("0.00001"),
            )
        )

        assert isinstance(decision, Opened)
        assert gateways[Exchange("aster")].placed[0].quantity == Quantity(Decimal("3000"))
        assert gateways[Exchange("binance")].placed[0].quantity == Quantity(Decimal("3000"))


from bot.application.ports.executor import LegExecutionResult  # noqa: E402
from bot.application.services.maker_execution_policy import FillEvent, LegSpec, MakerConfig  # noqa: E402


class _FakeExecutor:
    """Scripted executor for tests."""

    def __init__(
        self,
        *,
        long_result: LegExecutionResult | None = None,
        short_result: LegExecutionResult | None = None,
        raise_exc: BaseException | None = None,
    ) -> None:
        self._long = long_result
        self._short = short_result
        self._raise = raise_exc
        self.execute_paired_calls: list[tuple[LegSpec, LegSpec, MakerConfig]] = []

    async def execute_leg(self, spec, config):  # pragma: no cover - unused in these tests
        raise NotImplementedError

    async def execute_paired(self, long_spec, short_spec, config):
        self.execute_paired_calls.append((long_spec, short_spec, config))
        if self._raise is not None:
            raise self._raise
        assert self._long is not None
        assert self._short is not None
        return self._long, self._short


def _make_fill(qty: str = "0.1", price: str = "60000", *, is_maker: bool = True) -> FillEvent:
    return FillEvent(
        price=Decimal(price),
        qty=Decimal(qty),
        fee_usd=Decimal("0.01"),
        fee_currency="USDT",
        is_maker=is_maker,
        exchange_fill_id=f"ex-{qty}-{price}",
        ts=ANCHOR,
    )


def _filled_leg_result(spec: LegSpec, *, qty: str = "0.1", price: str = "60000") -> LegExecutionResult:
    fill = _make_fill(qty=qty, price=price)
    return LegExecutionResult(
        leg=spec,
        fills=(fill,),
        outcome="filled",
        fallback_count=0,
        total_filled_qty=fill.qty,
        total_fees_usd=fill.fee_usd,
    )


def _failed_leg_result(spec: LegSpec, *, error: str = "limit_rejected") -> LegExecutionResult:
    return LegExecutionResult(
        leg=spec,
        fills=(),
        outcome="failed",
        fallback_count=0,
        total_filled_qty=Decimal(0),
        total_fees_usd=Decimal(0),
        error=error,
    )


def _build_uc_with_executor(
    *,
    executor: _FakeExecutor,
    maker_config: MakerConfig,
    gateways: dict | None = None,
    maker_halt_switch: object | None = None,
):
    gateways = gateways or _make_gateways()
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    notifier = FakeNotifier()
    event_bus = FakeEventBus()
    uc = OpenPositionUseCase(
        uow_factory=make_uow_factory(positions, trades),
        gateways=gateways,
        event_bus=event_bus,
        notifier=notifier,
        clock=FakeClock(current=ANCHOR),
        validator=_validator(min_score="0.5"),
        fee_provider=FakeFeeProvider(),
        positions=positions,
        max_positions=10,
        symbol_filters=NullSymbolFiltersProvider(),
        executor=executor,
        maker_config=maker_config,
        maker_halt_switch=maker_halt_switch,  # type: ignore[arg-type]
    )
    return uc, gateways, positions, notifier


def _request_open() -> OpenRequest:
    return OpenRequest(
        opportunity=_make_opportunity(),
        quantity=Quantity(Decimal("0.1")),
        live_entry_basis=SlippagePct.from_percent("-0.02"),
        live_spread_hourly=Decimal("0.00005"),
        min_live_spread_hourly=Decimal("0.00001"),
    )


class TestExecutorPath:
    @pytest.mark.asyncio
    async def test_executor_disabled_uses_legacy_gateway_path(self) -> None:
        # maker_config.enabled=False -> executor not consulted; the legacy
        # direct-MARKET flow runs and gateways receive place_order.
        executor = _FakeExecutor()  # would crash if called (assert _long is not None)
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=False),
        )

        decision = await uc.execute(_request_open())

        assert isinstance(decision, Opened)
        # Executor never called.
        assert executor.execute_paired_calls == []
        # Gateways saw the legacy MARKET orders.
        assert len(gateways[Exchange("aster")].placed) == 1
        assert len(gateways[Exchange("binance")].placed) == 1

    @pytest.mark.asyncio
    async def test_executor_enabled_both_legs_fill_produces_opened(self) -> None:

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        executor = _FakeExecutor(
            long_result=_filled_leg_result(long_spec, price="59000"),
            short_result=_filled_leg_result(short_spec, price="60500"),
        )
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(_request_open())

        assert isinstance(decision, Opened)
        assert decision.position.state is PositionState.OPEN
        # Executor consulted exactly once.
        assert len(executor.execute_paired_calls) == 1
        # Gateways did not see direct place_order (executor abstracts them).
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0

    @pytest.mark.asyncio
    async def test_executor_long_filled_short_failed_triggers_rollback(self) -> None:

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        executor = _FakeExecutor(
            long_result=_filled_leg_result(long_spec),
            short_result=_failed_leg_result(short_spec, error="limit_rejected: unknown"),
        )
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(_request_open())

        # Rollback path uses gateway-direct MARKET for the long leg.
        assert isinstance(decision, Rejected)
        # Long gateway received exactly the rollback MARKET order.
        long_placed = gateways[Exchange("aster")].placed
        assert len(long_placed) == 1
        assert long_placed[0].reduce_only is True

    @pytest.mark.asyncio
    async def test_executor_transport_error_marks_unknown(self) -> None:
        executor = _FakeExecutor(raise_exc=ConnectionError("ws down"))
        uc, _, _, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        from bot.application.use_cases.open_position import OpenUnknown

        decision = await uc.execute(_request_open())
        assert isinstance(decision, OpenUnknown)

    @pytest.mark.asyncio
    async def test_executor_short_filled_long_failed_triggers_rollback_short(self) -> None:

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        executor = _FakeExecutor(
            long_result=_failed_leg_result(long_spec, error="limit_rejected"),
            short_result=_filled_leg_result(short_spec, price="60500"),
        )
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(_request_open())

        # Rollback path runs on the short side via gateway-direct MARKET.
        assert isinstance(decision, Rejected)
        short_placed = gateways[Exchange("binance")].placed
        assert len(short_placed) == 1
        assert short_placed[0].reduce_only is True

    @pytest.mark.asyncio
    async def test_executor_both_failed_returns_rejected(self) -> None:

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        executor = _FakeExecutor(
            long_result=_failed_leg_result(long_spec, error="exchange_rejected"),
            short_result=_failed_leg_result(short_spec, error="exchange_rejected"),
        )
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(_request_open())

        assert isinstance(decision, Rejected)
        # No rollback needed: neither leg filled.
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0

    @pytest.mark.asyncio
    async def test_executor_one_leg_transport_marks_unknown(self) -> None:
        from bot.application.use_cases.open_position import OpenUnknown

        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        # Short reports transport-error in its error message -> UNKNOWN.
        executor = _FakeExecutor(
            long_result=_filled_leg_result(long_spec),
            short_result=_failed_leg_result(short_spec, error="poll_transport_error: ws"),
        )
        uc, _gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(_request_open())
        assert isinstance(decision, OpenUnknown)


class _FakeMakerHaltSwitch:
    def __init__(self, halted: bool = False) -> None:
        self._halted = halted

    async def is_halted(self) -> bool:
        return self._halted

    async def halt(self, *, reason: str) -> None:  # pragma: no cover - test stub
        self._halted = True

    async def resume(self) -> None:  # pragma: no cover - test stub
        self._halted = False

    async def reason(self) -> str | None:  # pragma: no cover - test stub
        return None


class TestExecutorKillSwitchGate:
    @pytest.mark.asyncio
    async def test_armed_kill_switch_bypasses_executor_to_legacy_market(self) -> None:
        # maker_config.enabled=True and executor wired but maker_halt_switch is
        # armed -> must use legacy MARKET path.
        executor = _FakeExecutor()  # would crash if called (None results)
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
            maker_halt_switch=_FakeMakerHaltSwitch(halted=True),
        )

        decision = await uc.execute(_request_open())

        assert isinstance(decision, Opened)
        # Executor MUST NOT be called when kill-switch is armed.
        assert executor.execute_paired_calls == []
        # Legacy MARKET orders went out via gateways directly.
        assert len(gateways[Exchange("aster")].placed) == 1
        assert len(gateways[Exchange("binance")].placed) == 1

    @pytest.mark.asyncio
    async def test_resumed_kill_switch_uses_executor(self) -> None:
        long_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
        )
        short_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
        )
        executor = _FakeExecutor(
            long_result=_filled_leg_result(long_spec, price="59000"),
            short_result=_filled_leg_result(short_spec, price="60500"),
        )
        uc, gateways, _positions, _ = _build_uc_with_executor(
            executor=executor,
            maker_config=MakerConfig(enabled=True),
            maker_halt_switch=_FakeMakerHaltSwitch(halted=False),
        )

        decision = await uc.execute(_request_open())

        assert isinstance(decision, Opened)
        # Executor consulted exactly once - switch is resumed.
        assert len(executor.execute_paired_calls) == 1
        # Direct gateway calls did not happen on the open path.
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0
