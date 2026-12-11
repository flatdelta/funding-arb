"""Reads per-exchange account balances and evaluates whether each is safe to open new positions on.
Injected into OpenPositionUseCase as a pre-trade guard; will also be used by a scheduled monitor
loop to emit Telegram alerts when any exchange crosses the threshold.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from structlog import get_logger

from bot.application.dto.balance import Balance
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


@dataclass(frozen=True, slots=True)
class MarginStatus:
    """Per-exchange margin snapshot + safety verdict."""

    exchange: Exchange
    balance: Balance | None  # None if fetch_balance failed
    ratio: Decimal
    safe: bool
    reason: str | None = None  # populated when safe=False


@dataclass(frozen=True, slots=True)
class MarginCheck:
    """Result of a margin check across all configured exchanges."""

    per_exchange: list[MarginStatus] = field(default_factory=list)
    max_margin_ratio: Decimal = Decimal("0.75")

    @property
    def all_safe(self) -> bool:
        return all(s.safe for s in self.per_exchange)

    @property
    def worst_ratio(self) -> Decimal:
        if not self.per_exchange:
            return Decimal(0)
        return max(s.ratio for s in self.per_exchange)

    @property
    def blocking_reasons(self) -> list[str]:
        return [f"{s.exchange.name}: {s.reason}" for s in self.per_exchange if not s.safe and s.reason is not None]

    def for_exchanges(self, exchanges: list[Exchange]) -> MarginCheck:
        """Filter the report to only the given exchanges. Useful when a use-case only touches a subset
        of the configured gateways (e.g. OpenPositionUseCase only cares about the two legs it's
        using).
        """
        subset = set(exchanges)
        return MarginCheck(
            per_exchange=[s for s in self.per_exchange if s.exchange in subset],
            max_margin_ratio=self.max_margin_ratio,
        )


class MarginMonitorUseCase:
    """Reads account balance on every configured exchange and evaluates safety."""

    def __init__(
        self,
        *,
        gateways: Mapping[Exchange, ExchangeGateway],
        max_margin_ratio: Decimal = Decimal("0.75"),
        min_free_equity: Decimal | None = None,
    ) -> None:
        self._gateways = gateways
        self._max_ratio = max_margin_ratio
        self._min_free = min_free_equity

    async def check(self) -> MarginCheck:
        """Poll every gateway. Safe to call concurrently - each call produces an independent snapshot."""
        statuses: list[MarginStatus] = []
        for exchange, gateway in self._gateways.items():
            statuses.append(await self._check_one(exchange, gateway))
        check = MarginCheck(per_exchange=statuses, max_margin_ratio=self._max_ratio)
        logger.info(
            "margin_check",
            all_safe=check.all_safe,
            worst_ratio=str(check.worst_ratio),
            blocking=check.blocking_reasons or None,
        )
        return check

    async def _check_one(
        self,
        exchange: Exchange,
        gateway: ExchangeGateway,
    ) -> MarginStatus:
        try:
            balance = await gateway.fetch_balance()
        except Exception as exc:
            # A venue REFUSING our credential is not a venue we failed to
            # reach: retry, wait and restart all do nothing, and only a human
            # re-registering in the venue UI fixes it.
            credential = bool(getattr(exc, "is_credential_rejection", False))
            log = logger.error if credential else logger.warning
            log(
                "venue_credential_rejected" if credential else "fetch_balance_failed",
                exchange=exchange.name,
                exc_type=type(exc).__name__,
                error=repr(exc)[:300],
            )
            # Conservative: if we can't confirm margin, block new entries on
            # this exchange. Callers that want to proceed anyway can inspect
            # MarginStatus.balance is None.
            return MarginStatus(
                exchange=exchange,
                balance=None,
                ratio=Decimal(0),
                safe=False,
                reason=(
                    f"venue credential rejected: {type(exc).__name__}"
                    if credential
                    else f"fetch_balance failed: {type(exc).__name__}"
                ),
            )

        ratio = balance.margin_ratio
        # ratio check
        if ratio > self._max_ratio:
            return MarginStatus(
                exchange=exchange,
                balance=balance,
                ratio=ratio,
                safe=False,
                reason=f"margin_ratio={ratio:.3f} > {self._max_ratio}",
            )
        # absolute floor check
        if self._min_free is not None and balance.free_margin.amount < self._min_free:
            return MarginStatus(
                exchange=exchange,
                balance=balance,
                ratio=ratio,
                safe=False,
                reason=(f"free_margin={balance.free_margin.amount:.2f} < min {self._min_free}"),
            )
        return MarginStatus(
            exchange=exchange,
            balance=balance,
            ratio=ratio,
            safe=True,
            reason=None,
        )
