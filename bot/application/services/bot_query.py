"""BotQueryService - read-only queries for bot status."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

import structlog

from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.position_repository import PositionRepository
from bot.application.settings import AppSettings
from bot.domain.entities.position import Position
from bot.domain.value_objects.money import Price
from bot.domain.value_objects.symbol import Exchange


_QUOTE_FETCH_TIMEOUT_SEC = 3.0

logger = structlog.get_logger("bot.query")


class BotQueryService:
    """Read-only queries about current bot state."""

    def __init__(
        self,
        *,
        positions: PositionRepository,
        settings: AppSettings,
        gateways: Mapping[Exchange, ExchangeGateway] | None = None,
    ) -> None:
        # ``gateways`` is optional so existing test setups that don't need live
        # basis (e.g. constructing the service from a fixture without exchange
        # wiring) keep working. When None, basis-related fields render as "n/a"
        # -- semantically equivalent to "we couldn't fetch quotes" -- and the
        # rest of the output is unchanged.
        self._positions = positions
        self._settings = settings
        self._gateways = gateways or {}

    async def status_summary(
        self,
        *,
        started_at: datetime,
        total_opened: int,
        total_closed: int,
        consecutive_errors: int,
    ) -> str:
        """Summary for /status Telegram command."""
        positions = await self._positions.list_open()
        now = datetime.now(UTC)
        uptime = now - started_at
        hours = int(uptime.total_seconds() // 3600)
        minutes = int((uptime.total_seconds() % 3600) // 60)

        total_funding = sum((p.funding_received.amount for p in positions), Decimal(0))
        total_fees = sum((p.fees_paid.amount for p in positions), Decimal(0))

        # Live basis -- Optional, fails to "n/a" gracefully.
        basis_by_position = await self._fetch_basis_for_positions(positions)
        total_basis: Decimal | None
        if basis_by_position is None:
            total_basis = None
            total_net = total_funding - total_fees
        else:
            total_basis = sum(basis_by_position.values(), Decimal(0))
            total_net = total_funding - total_fees + total_basis

        mode = "DRY-RUN" if self._settings.dry_run else "LIVE"
        if total_basis is None:
            basis_line = "Basis: n/a (quote fetch failed)"
        else:
            # Show split as a percentage of |net| so the operator sees at a
            # glance whether the bot is funding-driven or basis-driven.
            denom = abs(total_net) if total_net != 0 else Decimal(1)
            funding_pct = total_funding / denom * 100
            basis_pct = total_basis / denom * 100
            basis_line = (
                f"Basis: ${total_basis:+.2f} ({basis_pct:+.0f}%) | "
                f"Fund: ${total_funding:+.2f} ({funding_pct:+.0f}%) | "
                f"Fees: ${total_fees:.2f}"
            )

        return (
            f"Status: {mode}\n"
            f"Uptime: {hours}h {minutes}m\n"
            f"Holding: {len(positions)}/{self._settings.max_positions}\n"
            f"NET: ${total_net:+.2f}\n"
            f"{basis_line}\n"
            f"Opened/Closed: {total_opened}/{total_closed}\n"
            f"Errors: {consecutive_errors}"
        )

    async def positions_detail(self) -> str:
        """Per-position detail for /positions Telegram command."""
        positions = await self._positions.list_open()
        if not positions:  # pragma: no cover - empty-positions render path
            return "No open positions"

        basis_by_position = await self._fetch_basis_for_positions(positions)
        now = datetime.now(UTC)
        lines: list[str] = []
        for p in positions:
            hold_h = p.hold_duration_hours(now=now) if p.opened_at else Decimal(0)
            fund = p.funding_received.amount
            fees = p.fees_paid.amount
            basis_amt = basis_by_position.get(p.id.value) if basis_by_position is not None else None
            if basis_amt is None:
                net = fund - fees
                basis_str = "n/a"
            else:
                net = fund - fees + basis_amt
                basis_str = f"${basis_amt:+.2f}"

            # Entry slippage line. Reference prices are persisted per leg since
            # migration 0008, so this works across restarts; legacy rows (no
            # reference_price stored) get a 'n/a' line silently.
            long_slip = p.entry_slippage_long_pct()
            short_slip = p.entry_slippage_short_pct()
            slip_pnl = p.entry_slippage_pnl_usd()
            if long_slip is None or short_slip is None or slip_pnl is None:
                slip_line = "  Entry slip: n/a"
            else:
                slip_line = (
                    f"  Entry slip: long {long_slip:+.3f}% / short {short_slip:+.3f}% (${slip_pnl.amount:+.2f})"
                )

            lines.append(
                f"{p.symbol}\n"
                f"  {p.pair.long_exchange}/{p.pair.short_exchange}\n"
                f"  Hold: {hold_h:.0f}h\n"
                f"  Basis: {basis_str} | Fund: ${fund:+.2f} | Fees: ${fees:.2f} | NET: ${net:+.2f}\n"
                f"{slip_line}"
            )

        total_fund = sum((p.funding_received.amount for p in positions), Decimal(0))
        total_fees = sum((p.fees_paid.amount for p in positions), Decimal(0))
        if basis_by_position is None:  # pragma: no cover - basis-fetch failure render path
            total_basis_str = "n/a"
            total_net = total_fund - total_fees
        else:
            total_basis_amt = sum(basis_by_position.values(), Decimal(0))
            total_basis_str = f"${total_basis_amt:+.2f}"
            total_net = total_fund - total_fees + total_basis_amt

        lines.append(
            f"\nPortfolio:\n"
            f"  NET: ${total_net:+.2f} | Basis: {total_basis_str} | "
            f"Fund: ${total_fund:+.2f} | Fees: ${total_fees:.2f}"
        )
        return "\n\n".join(lines)

    # live quote fetching

    async def _fetch_basis_for_positions(
        self,
        positions: Sequence[Position],
    ) -> dict[str, Decimal] | None:
        """Fetch current quotes for every (symbol, leg) and compute unrealised basis PnL per position.
        Returns ``None`` if the bulk fetch failed wholesale; returns a partial dict (some entries
        missing) if individual legs failed.
        """
        if not positions or not self._gateways:
            return None

        # Build the (position, leg, exchange) triples we need quotes for.
        from bot.domain.value_objects.symbol import Symbol

        async def _fetch_one(exch: Exchange, sym: Symbol) -> tuple[Exchange, Symbol, Price | None]:
            gw = self._gateways.get(exch)
            if gw is None:  # pragma: no cover - missing-gateway guard
                return exch, sym, None
            try:
                quote = await gw.get_quote(sym)
                return exch, sym, quote.mid
            except Exception as exc:
                logger.warning("quote_fetch_failed", exchange=str(exch), symbol=str(sym), error=str(exc))
                return exch, sym, None

        coros = []
        for p in positions:
            coros.append(_fetch_one(p.pair.long_exchange, p.symbol))
            coros.append(_fetch_one(p.pair.short_exchange, p.symbol))

        try:
            results = await asyncio.wait_for(
                asyncio.gather(*coros, return_exceptions=False),
                timeout=_QUOTE_FETCH_TIMEOUT_SEC,
            )
        except TimeoutError:
            logger.warning("quote_fetch_timeout", n=len(coros), timeout_s=_QUOTE_FETCH_TIMEOUT_SEC)
            return None

        # Index results by (exchange, symbol)
        prices: dict[tuple[str, str], Price] = {}
        for exch, sym, price in results:
            if price is not None:
                prices[(str(exch), str(sym))] = price

        out: dict[str, Decimal] = {}
        for p in positions:
            long_p = prices.get((str(p.pair.long_exchange), str(p.symbol)))
            short_p = prices.get((str(p.pair.short_exchange), str(p.symbol)))
            if long_p is None or short_p is None:
                # Don't fabricate a number when half the data is missing.
                continue
            basis = p.unrealized_basis_pnl(long_current_price=long_p, short_current_price=short_p)
            out[p.id.value] = basis.amount

        return out
