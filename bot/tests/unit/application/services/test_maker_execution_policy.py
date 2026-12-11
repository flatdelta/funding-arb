from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.services.maker_execution_policy import (
    ExecutionPlan,
    FillEvent,
    LegSpec,
    LegState,
    LegStatus,
    MakerCapabilities,
    MakerConfig,
    NextStepDecision,
    NextStepKind,
    Quote,
    decide_next_step,
    hedge_sync_override,
    plan_placement,
)
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


def _caps(**overrides: object) -> MakerCapabilities:
    base: dict[str, object] = {
        "post_only_supported": True,
        "default_offset_bps": Decimal(5),  # 5 bps
        "default_timeout_sec": 5,
    }
    base.update(overrides)
    return MakerCapabilities(**base)  # type: ignore[arg-type]


def _quote(**overrides: object) -> Quote:
    base: dict[str, object] = {
        "bid": Decimal("99.95"),
        "ask": Decimal("100.05"),
        "mid": Decimal("100"),
        "ts": T0,
    }
    base.update(overrides)
    return Quote(**base)  # type: ignore[arg-type]


def _leg(side: Side = Side.LONG, qty: str = "10") -> LegSpec:
    return LegSpec(
        side=side,
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("binance"),
        quantity=Quantity(Decimal(qty)),
    )


def _plan(timeout_sec: int = 5, limit_price: str = "99.95") -> ExecutionPlan:
    return ExecutionPlan(
        order_type="limit",
        limit_price=Price(Decimal(limit_price)),
        post_only=True,
        timeout_sec=timeout_sec,
        fallback_strategy="market",
    )


def _state(
    *,
    fills: tuple[FillEvent, ...] = (),
    elapsed: float = 0.0,
    plan: ExecutionPlan | None = None,
    status: LegStatus = LegStatus.OPEN,
    requested: str = "10",
) -> LegState:
    return LegState(
        fills=fills,
        elapsed_sec=elapsed,
        plan=plan or _plan(),
        status=status,
        requested_qty=Decimal(requested),
    )


def _fill(qty: str = "5", price: str = "99.95", is_maker: bool = True) -> FillEvent:
    return FillEvent(
        price=Decimal(price),
        qty=Decimal(qty),
        fee_usd=Decimal("0.01"),
        fee_currency="USDT",
        is_maker=is_maker,
        exchange_fill_id="ex-fill-1",
        ts=T0,
    )


# plan_placement


class TestPlanPlacement:
    def test_long_leg_sets_limit_below_ask(self) -> None:
        plan = plan_placement(_leg(Side.LONG), _quote(), _caps(), MakerConfig())
        # 100.05 * (1 - 5/10000) = 100.05 * 0.9995 = 99.999975
        assert plan.order_type == "limit"
        assert plan.limit_price is not None
        assert plan.limit_price.value < Decimal("100.05")
        # bps offset means tiny < 1bp difference; just check sign.
        assert plan.limit_price.value > Decimal(99)

    def test_short_leg_sets_limit_above_bid(self) -> None:
        plan = plan_placement(_leg(Side.SHORT), _quote(), _caps(), MakerConfig())
        assert plan.limit_price is not None
        assert plan.limit_price.value > Decimal("99.95")
        assert plan.limit_price.value < Decimal(101)

    def test_post_only_false_when_venue_unsupported(self) -> None:
        plan = plan_placement(_leg(), _quote(), _caps(post_only_supported=False), MakerConfig())
        assert plan.post_only is False
        assert plan.order_type == "limit"

    def test_disabled_config_short_circuits_to_market(self) -> None:
        plan = plan_placement(_leg(), _quote(), _caps(), MakerConfig(enabled=False))
        assert plan.order_type == "market"
        assert plan.limit_price is None
        assert plan.post_only is False
        assert plan.timeout_sec == 0

    def test_plan_uses_venue_default_timeout(self) -> None:
        plan = plan_placement(_leg(), _quote(), _caps(default_timeout_sec=10), MakerConfig())
        assert plan.timeout_sec == 10

    def test_fallback_strategy_market_when_enabled(self) -> None:
        plan = plan_placement(_leg(), _quote(), _caps(), MakerConfig(fallback_to_market=True))
        assert plan.fallback_strategy == "market"

    def test_fallback_strategy_none_when_disabled(self) -> None:
        plan = plan_placement(_leg(), _quote(), _caps(), MakerConfig(fallback_to_market=False))
        assert plan.fallback_strategy == "none"


# decide_next_step


class TestDecideNextStep:
    def test_wait_when_below_timeout_no_fills(self) -> None:
        d = decide_next_step(_state(elapsed=2.0), MakerConfig())
        assert d.kind is NextStepKind.WAIT

    def test_done_when_status_filled(self) -> None:
        d = decide_next_step(_state(status=LegStatus.FILLED), MakerConfig())
        assert d.kind is NextStepKind.DONE

    def test_done_when_filled_qty_matches_requested(self) -> None:
        # Fill aggregate matches requested but status not yet updated; policy
        # should still recognize "done".
        d = decide_next_step(
            _state(fills=(_fill(qty="10"),), status=LegStatus.PARTIALLY_FILLED),
            MakerConfig(),
        )
        assert d.kind is NextStepKind.DONE

    def test_cancel_and_fallback_on_timeout_no_fill(self) -> None:
        d = decide_next_step(_state(elapsed=5.1), MakerConfig())
        assert d.kind is NextStepKind.CANCEL_AND_FALLBACK
        assert d.remaining_qty == Decimal(10)

    def test_cancel_and_fallback_remaining_qty_partial(self) -> None:
        # 30% filled before timeout - 70% remains.
        d = decide_next_step(
            _state(fills=(_fill(qty="3"),), elapsed=5.1, status=LegStatus.PARTIALLY_FILLED),
            MakerConfig(),
        )
        assert d.kind is NextStepKind.CANCEL_AND_FALLBACK
        assert d.remaining_qty == Decimal(7)

    def test_done_when_cancelled_status(self) -> None:
        d = decide_next_step(_state(status=LegStatus.CANCELLED), MakerConfig())
        assert d.kind is NextStepKind.DONE

    def test_done_when_failed_status(self) -> None:
        d = decide_next_step(_state(status=LegStatus.FAILED), MakerConfig())
        assert d.kind is NextStepKind.DONE


# hedge_sync_override


class TestHedgeSyncOverride:
    def test_no_override_when_neither_filled(self) -> None:
        long_o, short_o = hedge_sync_override(_state(), _state(), MakerConfig())
        assert long_o is None
        assert short_o is None

    def test_no_override_when_both_terminal(self) -> None:
        long_o, short_o = hedge_sync_override(
            _state(status=LegStatus.FILLED),
            _state(status=LegStatus.FILLED),
            MakerConfig(),
        )
        assert long_o is None
        assert short_o is None

    def test_strict_escalates_short_when_long_filled(self) -> None:
        long_o, short_o = hedge_sync_override(
            _state(status=LegStatus.FILLED),
            _state(elapsed=0.1),
            MakerConfig(hedge_sync_strict=True),
        )
        assert long_o is None
        assert short_o is not None
        assert short_o.kind is NextStepKind.CANCEL_AND_FALLBACK
        assert short_o.remaining_qty == Decimal(10)

    def test_non_strict_respects_grace_window(self) -> None:
        # plan.timeout=5, grace=2 -> escalation when sibling.elapsed >= 3.
        cfg = MakerConfig(hedge_sync_strict=False, hedge_sync_extra_timeout_sec=2)
        # Below grace threshold - no escalation yet.
        _long, short_o = hedge_sync_override(
            _state(status=LegStatus.FILLED),
            _state(elapsed=2.0),
            cfg,
        )
        assert short_o is None

    def test_non_strict_escalates_after_grace_expires(self) -> None:
        cfg = MakerConfig(hedge_sync_strict=False, hedge_sync_extra_timeout_sec=2)
        # Past grace threshold (elapsed >= timeout-grace=3).
        _long, short_o = hedge_sync_override(
            _state(status=LegStatus.FILLED),
            _state(elapsed=3.5),
            cfg,
        )
        assert short_o is not None
        assert short_o.kind is NextStepKind.CANCEL_AND_FALLBACK

    def test_escalates_short_when_long_failed(self) -> None:
        # If long failed, short can't hedge anyway - flatten immediately.
        long_o, short_o = hedge_sync_override(
            _state(status=LegStatus.FAILED),
            _state(elapsed=0.1),
            MakerConfig(hedge_sync_strict=True),
        )
        assert long_o is None
        assert short_o is not None

    def test_no_escalation_when_sibling_remaining_zero(self) -> None:
        # Status hasn't ticked but qty is fully filled - should not produce a
        # 0-qty CANCEL_AND_FALLBACK (invariant violation).
        _long, short_o = hedge_sync_override(
            _state(status=LegStatus.FILLED),
            _state(
                fills=(_fill(qty="10"),),
                status=LegStatus.PARTIALLY_FILLED,
                elapsed=0.5,
            ),
            MakerConfig(hedge_sync_strict=True),
        )
        assert short_o is None


# DTO invariants


class TestDTOInvariants:
    def test_quote_rejects_zero_or_negative_prices(self) -> None:
        with pytest.raises(ValueError, match="must be positive"):
            Quote(bid=Decimal(0), ask=Decimal(1), mid=Decimal(1), ts=T0)
        with pytest.raises(ValueError, match="must be positive"):
            Quote(bid=Decimal(1), ask=Decimal(-1), mid=Decimal(1), ts=T0)

    def test_quote_rejects_crossed_book(self) -> None:
        # Strictly crossed (bid > ask) is invalid market data - reject.
        with pytest.raises(ValueError, match="Crossed quote"):
            Quote(bid=Decimal(101), ask=Decimal(100), mid=Decimal("100.5"), ts=T0)

    def test_quote_allows_locked_book(self) -> None:
        q = Quote(bid=Decimal(100), ask=Decimal(100), mid=Decimal(100), ts=T0)
        assert q.bid == q.ask

    def test_quote_requires_tz_aware_ts(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            Quote(
                bid=Decimal(99),
                ask=Decimal(101),
                mid=Decimal(100),
                ts=datetime(2026, 5, 15, 12, 0),  # noqa: DTZ001 - intentionally naive
            )

    def test_fill_event_rejects_zero_qty(self) -> None:
        with pytest.raises(ValueError, match="qty must be positive"):
            FillEvent(
                price=Decimal(100),
                qty=Decimal(0),
                fee_usd=Decimal(0),
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id="ex-1",
                ts=T0,
            )

    def test_fill_event_rejects_non_positive_price(self) -> None:
        with pytest.raises(ValueError, match="price must be positive"):
            FillEvent(
                price=Decimal(0),
                qty=Decimal(1),
                fee_usd=Decimal(0),
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id="ex-1",
                ts=T0,
            )

    def test_fill_event_rejects_naive_ts(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            FillEvent(
                price=Decimal(100),
                qty=Decimal(1),
                fee_usd=Decimal(0),
                fee_currency="USDT",
                is_maker=True,
                exchange_fill_id="ex-1",
                ts=datetime(2026, 5, 15, 12, 0),  # noqa: DTZ001 - intentionally naive
            )

    def test_fill_event_allows_negative_fee_for_rebate(self) -> None:
        # Maker rebates are real on Aster/HL/Lighter - must accept.
        f = FillEvent(
            price=Decimal(100),
            qty=Decimal(1),
            fee_usd=Decimal("-0.001"),
            fee_currency="USDT",
            is_maker=True,
            exchange_fill_id="ex-1",
            ts=T0,
        )
        assert f.fee_usd < 0

    def test_execution_plan_limit_requires_price(self) -> None:
        with pytest.raises(ValueError, match="requires limit_price"):
            ExecutionPlan(
                order_type="limit",
                limit_price=None,
                post_only=True,
                timeout_sec=5,
                fallback_strategy="market",
            )

    def test_execution_plan_market_must_not_have_price(self) -> None:
        with pytest.raises(ValueError, match="must not carry"):
            ExecutionPlan(
                order_type="market",
                limit_price=Price(Decimal(100)),
                post_only=False,
                timeout_sec=0,
                fallback_strategy="none",
            )

    def test_leg_state_requires_positive_requested_qty(self) -> None:
        with pytest.raises(ValueError, match="requested_qty must be positive"):
            LegState(
                fills=(),
                elapsed_sec=0,
                plan=_plan(),
                status=LegStatus.OPEN,
                requested_qty=Decimal(0),
            )

    def test_next_step_cancel_requires_positive_remaining(self) -> None:
        with pytest.raises(ValueError, match="requires remaining_qty"):
            NextStepDecision(kind=NextStepKind.CANCEL_AND_FALLBACK)
        with pytest.raises(ValueError, match="must be positive"):
            NextStepDecision(kind=NextStepKind.CANCEL_AND_FALLBACK, remaining_qty=Decimal(0))

    def test_leg_state_remaining_qty_clamped_at_zero(self) -> None:
        # Over-fill (would be a bug but test the invariant).
        s = _state(fills=(_fill(qty="11"),), requested="10")
        assert s.remaining_qty == Decimal(0)
