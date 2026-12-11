"""RetryingGateway - resilience wrapper for ExchangeGateway."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import structlog

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderRequest, OrderResult, OrderSnapshot
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange, Symbol


# ccxt may be absent in dev/test sandbox; resilience layer still imports
# cleanly without it (the live path is the only one that raises ccxt errors).
try:
    import ccxt

    _CCXT_RETRYABLE: tuple[type[BaseException], ...] = (
        ccxt.NetworkError,
        ccxt.RequestTimeout,
        ccxt.DDoSProtection,
        ccxt.ExchangeNotAvailable,
    )
except ImportError:  # pragma: no cover - dev-sandbox import guard
    _CCXT_RETRYABLE = ()


logger = structlog.get_logger("bot.gateway.retry")

# Transport errors worth retrying. Order-level errors (returned as OrderResult
# with status != FILLED) are intentionally excluded.
_RETRYABLE: tuple[type[BaseException], ...] = (
    asyncio.TimeoutError,
    ConnectionError,
    OSError,
    *_CCXT_RETRYABLE,
)


class CircuitOpenError(Exception):
    """Raised when the circuit breaker is open - gateway is temporarily disabled."""


class RetryingGateway:
    """Implements ExchangeGateway protocol via delegation + retry."""

    def __init__(
        self,
        *,
        delegate: ExchangeGateway,
        max_retries: int = 3,
        base_delay_sec: float = 1.0,
        max_delay_sec: float = 10.0,
        max_consecutive_failures: int = 10,
        circuit_open_seconds: float = 60.0,
    ) -> None:
        self._delegate = delegate
        self._max_retries = max_retries
        self._base_delay = base_delay_sec
        self._max_delay = max_delay_sec

        # Circuit breaker state
        self._max_consecutive_failures = max_consecutive_failures
        self._circuit_open_seconds = circuit_open_seconds
        self._consecutive_failures = 0
        self._circuit_open_until: datetime | None = None

    @property
    def exchange(self) -> Exchange:
        return self._delegate.exchange

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        return await self._retry("get_quote", self._delegate.get_quote, symbol)  # type: ignore[return-value]

    async def place_order(self, request: OrderRequest) -> OrderResult:
        return await self._retry("place_order", self._delegate.place_order, request)  # type: ignore[return-value]

    async def get_funding_payment_since(  # pragma: no cover - thin _retry wrapper; behaviour covered by other retry tests
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        return await self._retry(  # type: ignore[return-value]
            "get_funding_payment_since",
            self._delegate.get_funding_payment_since,
            symbol=symbol,
            since_exchange_order_id=since_exchange_order_id,
            position_opened_at=position_opened_at,
        )

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        return await self._retry(  # type: ignore[return-value]
            "cancel_order",
            self._delegate.cancel_order,
            symbol=symbol,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
        )

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        return await self._retry(  # type: ignore[return-value]
            "fetch_order",
            self._delegate.fetch_order,
            symbol=symbol,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
        )

    async def fetch_positions(self) -> list[ExchangePosition]:
        return await self._retry(  # type: ignore[return-value]
            "fetch_positions",
            self._delegate.fetch_positions,
        )

    async def fetch_balance(self) -> Balance:
        return await self._retry(  # type: ignore[return-value]
            "fetch_balance",
            self._delegate.fetch_balance,
        )

    # Retry engine

    async def _retry(self, op_name: str, fn: object, *args: object, **kwargs: object) -> object:
        self._check_circuit()

        last_exc: BaseException | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                result = await fn(*args, **kwargs)  # type: ignore[operator]
                self._on_success()
                return result
            except _RETRYABLE as exc:
                last_exc = exc
                delay = min(self._base_delay * (2 ** (attempt - 1)), self._max_delay)
                logger.warning(
                    "gateway_retry",
                    exchange=self.exchange.name,
                    operation=op_name,
                    attempt=attempt,
                    max_retries=self._max_retries,
                    delay_sec=delay,
                    error=str(exc),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(delay)

        # All retries exhausted
        self._on_failure()
        assert last_exc is not None
        raise last_exc

    def _check_circuit(self) -> None:
        if self._circuit_open_until is None:
            return
        now = datetime.now(UTC)
        if now < self._circuit_open_until:
            raise CircuitOpenError(
                f"Circuit breaker open for {self.exchange.name} until {self._circuit_open_until.isoformat()}"
            )
        # Half-open: allow one attempt through
        logger.info("circuit_half_open", exchange=self.exchange.name)
        self._circuit_open_until = None

    def _on_success(self) -> None:
        if self._consecutive_failures > 0:
            logger.info(
                "gateway_recovered",
                exchange=self.exchange.name,
                after_failures=self._consecutive_failures,
            )
        self._consecutive_failures = 0
        self._circuit_open_until = None

    def _on_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._max_consecutive_failures:
            self._circuit_open_until = datetime.now(UTC) + timedelta(seconds=self._circuit_open_seconds)
            logger.error(
                "circuit_breaker_tripped",
                exchange=self.exchange.name,
                consecutive_failures=self._consecutive_failures,
                open_until=self._circuit_open_until.isoformat(),
            )

    # Proxy dry-run helpers if present

    def __getattr__(self, name: str) -> object:
        """Forward any non-protocol attributes (e.g. simulate_funding) to delegate."""
        return getattr(self._delegate, name)

    async def close(self) -> None:
        """Close delegate gateway (and its CCXT session)."""
        if hasattr(self._delegate, "close"):  # pragma: no cover - lifecycle close hook
            await self._delegate.close()
