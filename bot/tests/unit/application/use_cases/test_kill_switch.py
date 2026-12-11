from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.balance import Balance
from bot.application.ports.trade_repository import TradeRecord
from bot.application.use_cases.daily_pnl import DailyPnLTracker
from bot.application.use_cases.kill_switch import KillSwitchDecision, KillSwitchUseCase
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeHaltSwitch,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")


# Fakes


@dataclass
class FakeBalanceGateway:
    exchange: Exchange
    balance: Balance | None = None
    _default_total: Decimal = Decimal("1000")
    _default_used: Decimal = Decimal("0")

    async def fetch_balance(self) -> Balance:
        if self.balance is not None:
            return self.balance
        return Balance(
            exchange=self.exchange,
            total_equity=Money(self._default_total),
            used_margin=Money(self._default_used),
            free_margin=Money(self._default_total - self._default_used),
            timestamp=ANCHOR,
        )


def _trade(*, closed_at: datetime, pnl: str) -> TradeRecord:
    return TradeRecord(
        position_id=PositionId.generate(),
        symbol=Symbol("BTCUSDT"),
        long_exchange=ASTER,
        short_exchange=BINANCE,
        opened_at=closed_at,
        closed_at=closed_at,
        long_entry_price=Price(Decimal("60000")),
        long_exit_price=Price(Decimal("60000")),
        short_entry_price=Price(Decimal("60000")),
        short_exit_price=Price(Decimal("60000")),
        quantity=Quantity(Decimal("0.01")),
        funding_received=Money.zero(),
        realized_pnl=Money(Decimal(pnl)),
        total_fees=Money.zero(),
        close_reason=ExitReason.SPREAD_DECAYED,
    )


def _build_ks(
    *,
    halted: bool = False,
    halt_reason: str | None = None,
    pnl_trades: list | None = None,
    balances: dict[Exchange, Balance] | None = None,
    daily_loss_limit_usd: Decimal = Decimal("500"),
) -> tuple[KillSwitchUseCase, FakeHaltSwitch, FakeTradeRepository, dict]:
    halt = FakeHaltSwitch(halted=halted, reason_text=halt_reason)
    trades = FakeTradeRepository()
    for t in pnl_trades or []:
        trades.appended.append(t)
    clock = FakeClock(current=ANCHOR)
    uow_factory = make_uow_factory(FakePositionRepository(), trades)
    pnl = DailyPnLTracker(uow_factory=uow_factory, clock=clock)

    gateways: dict = {}
    balances = balances or {ASTER: None, BINANCE: None}  # type: ignore[dict-item]
    for ex, bal in balances.items():
        gateways[ex] = FakeBalanceGateway(exchange=ex, balance=bal)

    margin = MarginMonitorUseCase(gateways=gateways, max_margin_ratio=Decimal("0.75"))

    ks = KillSwitchUseCase(
        halt_switch=halt,
        daily_pnl=pnl,
        margin_monitor=margin,
        daily_loss_limit_usd=daily_loss_limit_usd,
    )
    return ks, halt, trades, gateways


# check() - short-circuit path


class TestCheckShortCircuit:
    @pytest.mark.asyncio
    async def test_all_clear(self) -> None:
        ks, *_ = _build_ks()
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is True
        assert verdict.reasons == []
        assert verdict.margin is not None
        assert verdict.margin.all_safe is True

    @pytest.mark.asyncio
    async def test_halt_blocks(self) -> None:
        ks, *_ = _build_ks(halted=True, halt_reason="maintenance")
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is False
        assert any("halted" in r for r in verdict.reasons)
        assert any("maintenance" in r for r in verdict.reasons)

    @pytest.mark.asyncio
    async def test_halt_short_circuits_before_margin(self) -> None:
        """If halted, margin gateways must not be called."""
        unsafe_bal = Balance(
            exchange=ASTER,
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("99")),  # ratio 0.99 > 0.75
            free_margin=Money(Decimal("1")),
            timestamp=ANCHOR,
        )
        ks, *_ = _build_ks(halted=True, halt_reason="x", balances={ASTER: unsafe_bal, BINANCE: None})
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is False
        # Only halt reason surfaced; margin not inspected
        assert len(verdict.reasons) == 1
        assert verdict.margin is None

    @pytest.mark.asyncio
    async def test_daily_loss_blocks_when_exceeded(self) -> None:
        # Limit 500; losses -600 -> blocked
        losses = [_trade(closed_at=ANCHOR, pnl="-300"), _trade(closed_at=ANCHOR, pnl="-300")]
        ks, *_ = _build_ks(pnl_trades=losses, daily_loss_limit_usd=Decimal("500"))
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is False
        assert any("daily loss" in r for r in verdict.reasons)

    @pytest.mark.asyncio
    async def test_daily_loss_at_exactly_limit_allowed(self) -> None:
        # -500 vs limit 500 -> allowed (boundary is strict <)
        losses = [_trade(closed_at=ANCHOR, pnl="-500")]
        ks, *_ = _build_ks(pnl_trades=losses, daily_loss_limit_usd=Decimal("500"))
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is True

    @pytest.mark.asyncio
    async def test_daily_loss_allowed_when_profit(self) -> None:
        wins = [_trade(closed_at=ANCHOR, pnl="200")]
        ks, *_ = _build_ks(pnl_trades=wins)
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is True

    @pytest.mark.asyncio
    async def test_margin_blocks_when_unsafe(self) -> None:
        unsafe = Balance(
            exchange=ASTER,
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("90")),
            free_margin=Money(Decimal("10")),
            timestamp=ANCHOR,
        )
        ks, *_ = _build_ks(balances={ASTER: unsafe, BINANCE: None})
        verdict = await ks.check(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is False
        assert verdict.margin is not None
        assert verdict.margin.all_safe is False
        assert any("aster" in r for r in verdict.reasons)

    @pytest.mark.asyncio
    async def test_margin_filtered_to_requested_exchanges(self) -> None:
        """Unsafe exchange OUTSIDE the trade's two legs must not block."""
        okx = Exchange("okx")
        unsafe_okx = Balance(
            exchange=okx,
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("99")),
            free_margin=Money(Decimal("1")),
            timestamp=ANCHOR,
        )
        ks, *_ = _build_ks(balances={ASTER: None, BINANCE: None, okx: unsafe_okx})
        verdict = await ks.check(exchanges=[ASTER, BINANCE])  # not touching okx
        assert verdict.allowed is True


# check_all() - surfaces every blocker


class TestCheckAll:
    @pytest.mark.asyncio
    async def test_surfaces_multiple_simultaneous_blockers(self) -> None:
        losses = [_trade(closed_at=ANCHOR, pnl="-1000")]
        unsafe = Balance(
            exchange=ASTER,
            total_equity=Money(Decimal("100")),
            used_margin=Money(Decimal("90")),
            free_margin=Money(Decimal("10")),
            timestamp=ANCHOR,
        )
        ks, *_ = _build_ks(
            halted=True,
            halt_reason="x",
            pnl_trades=losses,
            balances={ASTER: unsafe, BINANCE: None},
            daily_loss_limit_usd=Decimal("500"),
        )
        verdict = await ks.check_all(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is False
        reasons = "\n".join(verdict.reasons)
        assert "halted" in reasons
        assert "daily loss" in reasons
        assert "aster" in reasons

    @pytest.mark.asyncio
    async def test_check_all_clear_populates_margin(self) -> None:
        ks, *_ = _build_ks()
        verdict = await ks.check_all(exchanges=[ASTER, BINANCE])
        assert verdict.allowed is True
        assert verdict.margin is not None
        assert verdict.margin.all_safe is True


# KillSwitchDecision helpers


def test_first_reason_helper() -> None:
    assert KillSwitchDecision(allowed=False, reasons=["a", "b"]).first_reason == "a"
    assert KillSwitchDecision(allowed=True).first_reason is None
