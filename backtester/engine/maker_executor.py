from __future__ import annotations

import logging
import random
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.application.ports.executor import LegExecutionResult
from bot.application.services.maker_execution_policy import (
    FillEvent,
    LegSpec,
    MakerCapabilities,
    MakerConfig,
    Quote,
    plan_placement,
)
from bot.domain.value_objects.side import Side
from bot.infrastructure.exchanges.profiles import profile_for


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MakerFillParams:
    """Per-venue knobs the bt resolves once and passes to every call."""

    capture_rate: Decimal
    maker_fee_rate: Decimal
    taker_fee_rate: Decimal
    slippage_bps: Decimal


class BacktestExecutor:
    """One instance per bt run; reuses the same rng across all calls so seed -> results determinism
    holds (re-running the same seed reproduces fill sequences exactly).
    """

    def __init__(self, *, rng: random.Random) -> None:
        self._rng = rng

    def simulate_leg(
        self,
        *,
        spec: LegSpec,
        quote: Quote,
        caps: MakerCapabilities,
        maker_config: MakerConfig,
        params: MakerFillParams,
        now: datetime,
    ) -> LegExecutionResult:
        """Simulate one leg's maker-first execution at this tick."""
        plan = plan_placement(spec, quote, caps, maker_config)

        # Kill-switch or fallback-disabled: always taker fill, no capture-rate
        # roll.
        if plan.order_type == "market":
            fill = self._taker_fill(spec, quote, params, now)
            return _result_from_single_fill(spec, fill, fallback_count=1)

        # capture_rate roll - strictly less than the threshold counts as a
        # maker fill, so capture_rate=0.0 always falls through to taker and
        # capture_rate=1.0 always books maker (any rng draw in [0, 1) is <
        # 1.0).
        draw = Decimal(str(self._rng.random()))
        if draw < params.capture_rate:
            assert plan.limit_price is not None  # plan.order_type == "limit" guarantees this
            fill = self._maker_fill(spec, plan.limit_price.value, params, now)
            return _result_from_single_fill(spec, fill, fallback_count=0)

        fill = self._taker_fill(spec, quote, params, now)
        return _result_from_single_fill(spec, fill, fallback_count=1)

    # Synthetic fill construction

    def _maker_fill(
        self,
        spec: LegSpec,
        limit_price: Decimal,
        params: MakerFillParams,
        now: datetime,
    ) -> FillEvent:
        qty = spec.quantity.value
        notional = limit_price * qty
        # Maker fee may be negative (rebate) - pass through signed.
        fee = params.maker_fee_rate * notional
        return FillEvent(
            price=limit_price,
            qty=qty,
            fee_usd=fee,
            fee_currency="USDT",
            is_maker=True,
            exchange_fill_id=_mint_bt_fill_id(),
            ts=now,
        )

    def _taker_fill(
        self,
        spec: LegSpec,
        quote: Quote,
        params: MakerFillParams,
        now: datetime,
    ) -> FillEvent:
        # Taker pays slippage on top of mid: long lifts the ask direction,
        # short hits the bid direction.
        bps_factor = params.slippage_bps / Decimal(10_000)
        if spec.side is Side.LONG:
            price = quote.mid * (Decimal(1) + bps_factor)
        else:
            price = quote.mid * (Decimal(1) - bps_factor)
        qty = spec.quantity.value
        fee = params.taker_fee_rate * price * qty
        return FillEvent(
            price=price,
            qty=qty,
            fee_usd=fee,
            fee_currency="USDT",
            is_maker=False,
            exchange_fill_id=_mint_bt_fill_id(),
            ts=now,
        )


# Public helpers


def maker_fill_params_for(
    *,
    exchange_name: str,
    config_capture_rate_by_exchange: dict[str, Decimal],
    default_capture_rate: Decimal,
    slippage_bps: Decimal,
) -> MakerFillParams:
    """Resolve per-venue MakerFillParams from a profile + config."""
    from bot.domain.value_objects.symbol import Exchange

    profile = profile_for(Exchange(exchange_name))
    capture_rate = config_capture_rate_by_exchange.get(exchange_name, default_capture_rate)
    return MakerFillParams(
        capture_rate=capture_rate,
        maker_fee_rate=profile.default_maker_fee,
        taker_fee_rate=profile.default_taker_fee,
        slippage_bps=slippage_bps,
    )


# Private helpers


def _mint_bt_fill_id() -> str:
    return f"bt-{uuid.uuid4().hex}"


def _result_from_single_fill(
    spec: LegSpec,
    fill: FillEvent,
    *,
    fallback_count: int,
) -> LegExecutionResult:
    return LegExecutionResult(
        leg=spec,
        fills=(fill,),
        outcome="filled",
        fallback_count=fallback_count,
        total_filled_qty=fill.qty,
        total_fees_usd=fill.fee_usd,
    )
