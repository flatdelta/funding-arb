"""In-memory position tracking for backtester."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from backtester.domain.result import BacktestResult, CompletedTrade
from backtester.domain.trade_features import EntryPhase
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import ExchangePair, Symbol


class SimulationState:
    """Tracks open positions and completed trades during a backtest."""

    def __init__(self, *, position_size_usd: Decimal) -> None:
        self._open: dict[str, Position] = {}  # keyed by id.value
        self._watermarks: dict[str, datetime | None] = {}  # inversion tracking
        self._entry_meta: dict[str, dict] = {}  # per-position entry metadata
        self.result = BacktestResult()
        self._position_size_usd = position_size_usd

    @property
    def open_positions(self) -> list[Position]:
        return list(self._open.values())

    @property
    def open_count(self) -> int:
        return len(self._open)

    def open_symbols(self) -> set[Symbol]:
        return {p.symbol for p in self._open.values()}

    def get_watermark(self, position_id: str) -> datetime | None:
        return self._watermarks.get(position_id)

    def set_watermark(self, position_id: str, at: datetime | None) -> None:
        self._watermarks[position_id] = at

    def open_position(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        long_price: Price,
        short_price: Price,
        quantity: Quantity,
        entry_score: Decimal,
        entry_apr: Decimal,
        entry_fees: Decimal,
        now: datetime,
        entry_phase: EntryPhase | None = None,
    ) -> Position:
        """Create and track a new open position."""
        pos = Position.new(symbol=symbol, pair=pair)
        pos.open(
            long_fill=LegFill(
                exchange=pair.long_exchange.name,
                side=Side.LONG,
                quantity=quantity,
                price=long_price,
            ),
            short_fill=LegFill(
                exchange=pair.short_exchange.name,
                side=Side.SHORT,
                quantity=Quantity(-quantity.value),
                price=short_price,
            ),
            entry_slippage=SlippagePct.zero(),
            occurred_at=now,
        )
        pos.pull_events()  # discard
        # Store entry metadata externally (Position uses __slots__)
        self._entry_meta[pos.id.value] = {
            "entry_score": entry_score,
            "entry_apr": entry_apr,
            "entry_fees": entry_fees,
            "entry_phase": entry_phase,
        }
        self._open[pos.id.value] = pos
        return pos

    def close_position(
        self,
        position: Position,
        *,
        long_exit_price: Price,
        short_exit_price: Price,
        reason: ExitReason,
        exit_fees: Decimal,
        ignore_basis_pnl: bool,
        now: datetime,
        branch: str | None = None,
    ) -> CompletedTrade:
        """Close a position and record the trade."""
        position.close(
            long_exit_price=long_exit_price,
            short_exit_price=short_exit_price,
            reason=reason,
            occurred_at=now,
            branch=branch,
        )
        position.pull_events()

        # Compute PnL components
        long_leg = position.long_leg
        short_leg = position.short_leg
        basis_pnl = Decimal(0)
        if not ignore_basis_pnl and long_leg and short_leg:
            basis_pnl = (long_exit_price.value - long_leg.price.value) * long_leg.quantity.abs + (
                short_leg.price.value - short_exit_price.value
            ) * short_leg.quantity.abs

        funding_pnl = position.funding_received.amount
        meta = self._entry_meta.get(position.id.value, {})
        total_fees = meta.get("entry_fees", Decimal(0)) + exit_fees
        net_pnl = funding_pnl + basis_pnl - total_fees

        assert position.opened_at is not None
        phase = meta.get("entry_phase") or EntryPhase.unknown()
        trade = CompletedTrade(
            symbol=position.symbol,
            long_exchange=position.pair.long_exchange.name,
            short_exchange=position.pair.short_exchange.name,
            opened_at=position.opened_at,
            closed_at=now,
            entry_score=meta.get("entry_score", Decimal(0)),
            entry_apr=meta.get("entry_apr", Decimal(0)),
            hold_hours=position.hold_duration_hours(now=now),
            funding_pnl=funding_pnl,
            basis_pnl=basis_pnl,
            total_fees=total_fees,
            net_pnl=net_pnl,
            exit_reason=reason,
            exit_branch=branch,
            entry_long_interval_h=phase.long_interval_h,
            entry_short_interval_h=phase.short_interval_h,
            entry_long_to_settle_h=phase.long_to_settle_h,
            entry_short_to_settle_h=phase.short_to_settle_h,
        )
        self.result.trades.append(trade)

        # Remove from open
        self._open.pop(position.id.value, None)
        self._watermarks.pop(position.id.value, None)
        self._entry_meta.pop(position.id.value, None)

        return trade

    def accrue_funding_on_all(  # type: ignore[no-untyped-def]
        self,
        *,
        rate_lookup,  # callable(symbol, exchange) -> hourly Decimal
        now: datetime,
        interval_hours: Decimal,
    ) -> None:
        """Accrue funding on all open positions for one interval."""
        for pos in list(
            self._open.values()
        ):  # pragma: no cover - backtester accrual loop; covered by parity tests at sweep level
            if not pos.is_open or pos.long_leg is None:
                continue

            qty = pos.long_leg.quantity.abs
            long_rate = rate_lookup(pos.symbol, pos.pair.long_exchange)
            short_rate = rate_lookup(pos.symbol, pos.pair.short_exchange)

            hourly_spread = short_rate - long_rate
            funding_amount = hourly_spread * interval_hours * qty

            if funding_amount != 0:
                pos.accrue_funding(
                    exchange=pos.pair.short_exchange.name,
                    amount=Money(funding_amount),
                    occurred_at=now,
                )
                pos.pull_events()
