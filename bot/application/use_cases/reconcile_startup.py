"""StartupReconciler - safety check at boot."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

import structlog

from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.notifier import Notifier, Severity
from bot.application.ports.position_repository import PositionRepository
from bot.domain.entities.position import Position
from bot.domain.value_objects.symbol import Exchange


logger = structlog.get_logger("bot.reconciler")


class MatchStatus(StrEnum):
    MATCHED = "matched"
    ORPHAN = "orphan"  # DB open, one or both legs missing on exchange
    GHOST = "ghost"  # DB open, neither leg found on exchange


@dataclass(frozen=True, slots=True)
class PositionMatch:
    """Reconciliation result for one position."""

    position: Position
    status: MatchStatus
    long_exchange_ok: bool
    short_exchange_ok: bool
    detail: str = ""


@dataclass(slots=True)
class ReconciliationReport:
    """Full reconciliation result at startup."""

    matches: list[PositionMatch] = field(default_factory=list)

    @property
    def all_matched(self) -> bool:
        return all(m.status is MatchStatus.MATCHED for m in self.matches)

    @property
    def matched_count(self) -> int:
        return sum(1 for m in self.matches if m.status is MatchStatus.MATCHED)

    @property
    def orphan_count(self) -> int:
        return sum(1 for m in self.matches if m.status is MatchStatus.ORPHAN)

    @property
    def ghost_count(self) -> int:
        return sum(1 for m in self.matches if m.status is MatchStatus.GHOST)

    def summary(self) -> str:  # pragma: no cover - operator-facing reconciliation summary text
        total = len(self.matches)
        if total == 0:
            return "No open positions - nothing to reconcile."

        lines = [
            f"Reconciliation: {total} position(s)",
            f"  MATCHED: {self.matched_count}",
        ]
        if self.orphan_count > 0:
            lines.append(f"  ORPHAN:  {self.orphan_count}")
        if self.ghost_count > 0:
            lines.append(f"  GHOST:   {self.ghost_count}")

        for m in self.matches:
            if m.status is not MatchStatus.MATCHED:
                lines.append(
                    f"  {m.status.value.upper()} {m.position.symbol} "
                    f"long={'OK' if m.long_exchange_ok else 'MISSING'} "
                    f"short={'OK' if m.short_exchange_ok else 'MISSING'}"
                )
                if m.detail:
                    lines.append(f"    -> {m.detail}")

        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class LegProbe:
    """What the venue answered when asked to quote a leg."""

    quotable: bool
    unknown_symbol: bool
    error: str | None


class ExchangePositionChecker:
    """Queries exchange gateways to check if a position leg exists."""

    def __init__(self, gateways: Mapping[Exchange, ExchangeGateway]) -> None:
        self._gateways = gateways

    async def probe_leg(
        self, exchange: Exchange, symbol: object
    ) -> LegProbe:  # pragma: no cover - reconciliation quote-probe; live-only
        """Ask the venue for a quote and report what it answered."""
        gw = self._gateways.get(exchange)
        if gw is None:
            return LegProbe(quotable=False, unknown_symbol=True, error="no gateway configured")
        try:
            await gw.get_quote(symbol)  # type: ignore[arg-type]
            return LegProbe(quotable=True, unknown_symbol=False, error=None)
        except Exception as exc:
            unknown_symbol = _is_unknown_symbol_error(exc)
            logger.warning(
                "leg_probe_failed",
                exchange=exchange.name,
                symbol=str(symbol),
                exc_type=type(exc).__name__,
                error=str(exc)[:200],
                reads_as_delisting=unknown_symbol,
            )
            return LegProbe(
                quotable=False,
                unknown_symbol=unknown_symbol,
                error=f"{type(exc).__name__}: {exc}"[:200],
            )

    async def leg_exists(
        self, exchange: Exchange, symbol: object
    ) -> bool:  # pragma: no cover - reconciliation quote-probe; live-only
        """Can the venue still quote this symbol?"""
        return not (await self.probe_leg(exchange, symbol)).unknown_symbol


# Venue answers that genuinely mean "this market is gone", as opposed to "I
# could not answer right now". Matched on the exception's class name so this
# stays free of a hard ccxt import.
_UNKNOWN_SYMBOL_ERRORS = frozenset({"BadSymbol", "SymbolNotFound", "MarketNotFound", "UnknownSymbolError"})


def _is_unknown_symbol_error(exc: Exception) -> bool:
    """True only when the venue said the symbol does not exist."""
    if type(exc).__name__ in _UNKNOWN_SYMBOL_ERRORS:
        return True
    text = str(exc).lower()
    return "does not have market symbol" in text or "unknown symbol" in text


class StartupReconciler:
    """Application service: reconcile DB state vs exchange state at boot."""

    def __init__(
        self,
        *,
        positions: PositionRepository,
        checker: ExchangePositionChecker,
        notifier: Notifier,
    ) -> None:
        self._positions = positions
        self._checker = checker
        self._notifier = notifier

    async def reconcile(self) -> ReconciliationReport:
        """Load all OPEN positions from DB and verify each leg exists on its respective exchange.
        Returns a report; does not mutate state.
        """
        report = ReconciliationReport()

        open_positions: Sequence[Position] = await self._positions.list_open()
        if not open_positions:
            logger.info("reconcile_no_positions")
            return report

        logger.info("reconcile_start", count=len(open_positions))

        for pos in open_positions:
            long_ok = await self._checker.leg_exists(pos.pair.long_exchange, pos.symbol)
            short_ok = await self._checker.leg_exists(pos.pair.short_exchange, pos.symbol)

            if long_ok and short_ok:
                status = MatchStatus.MATCHED
                detail = ""
            elif not long_ok and not short_ok:
                status = MatchStatus.GHOST
                detail = f"Neither leg found: long={pos.pair.long_exchange.name}, short={pos.pair.short_exchange.name}"
            else:
                status = MatchStatus.ORPHAN
                missing = pos.pair.long_exchange.name if not long_ok else pos.pair.short_exchange.name
                detail = f"Missing leg on {missing}"

            match = PositionMatch(
                position=pos,
                status=status,
                long_exchange_ok=long_ok,
                short_exchange_ok=short_ok,
                detail=detail,
            )
            report.matches.append(match)

            log_fn = logger.info if status is MatchStatus.MATCHED else logger.warning
            log_fn(
                "reconcile_position",
                symbol=str(pos.symbol),
                status=status.value,
                long_ok=long_ok,
                short_ok=short_ok,
            )

        # Send Telegram report
        summary = report.summary()
        severity = Severity.INFO if report.all_matched else Severity.ERROR
        await self._notifier.send(severity=severity, message=summary)

        logger.info(
            "reconcile_done",
            matched=report.matched_count,
            orphan=report.orphan_count,
            ghost=report.ghost_count,
        )

        return report
