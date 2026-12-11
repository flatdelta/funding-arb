"""Tests for symbol_filters_loaders + InMemorySymbolFiltersProvider."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters
from bot.infrastructure.market_data.in_memory_symbol_filters import (
    InMemorySymbolFiltersProvider,
)
from bot.infrastructure.market_data.symbol_filters_loaders import (
    AsterSymbolFiltersLoader,
    CcxtSymbolFiltersLoader,
    CrossVenueGates,
)


# InMemorySymbolFiltersProvider


class TestInMemoryProvider:
    def test_register_then_get(self) -> None:
        p = InMemorySymbolFiltersProvider()
        f = SymbolFilters(min_qty=Decimal("0.001"), step_size=Decimal("0.001"))
        p.register(Exchange("binance"), Symbol("BTCUSDT"), f)
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) == f

    def test_get_returns_none_when_missing(self) -> None:
        p = InMemorySymbolFiltersProvider()
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is None

    def test_different_exchanges_isolated(self) -> None:
        p = InMemorySymbolFiltersProvider()
        fa = SymbolFilters(step_size=Decimal("0.001"))
        fb = SymbolFilters(step_size=Decimal("0.01"))
        p.register(Exchange("binance"), Symbol("BTCUSDT"), fa)
        p.register(Exchange("okx"), Symbol("BTCUSDT"), fb)
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) == fa
        assert p.get(Exchange("okx"), Symbol("BTCUSDT")) == fb

    def test_register_overwrites(self) -> None:
        p = InMemorySymbolFiltersProvider()
        fa = SymbolFilters(step_size=Decimal("0.001"))
        fb = SymbolFilters(step_size=Decimal("0.01"))
        p.register(Exchange("binance"), Symbol("BTCUSDT"), fa)
        p.register(Exchange("binance"), Symbol("BTCUSDT"), fb)
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) == fb

    def test_loaded_symbols_returns_only_that_exchange(self) -> None:
        p = InMemorySymbolFiltersProvider()
        p.register(Exchange("binance"), Symbol("BTCUSDT"), SymbolFilters())
        p.register(Exchange("binance"), Symbol("ETHUSDT"), SymbolFilters())
        p.register(Exchange("okx"), Symbol("SOLUSDT"), SymbolFilters())
        assert set(p.loaded_symbols(Exchange("binance"))) == {
            Symbol("BTCUSDT"),
            Symbol("ETHUSDT"),
        }
        assert p.loaded_symbols(Exchange("okx")) == [Symbol("SOLUSDT")]

    def test_len(self) -> None:
        p = InMemorySymbolFiltersProvider()
        assert len(p) == 0
        p.register(Exchange("binance"), Symbol("BTCUSDT"), SymbolFilters())
        p.register(Exchange("okx"), Symbol("BTCUSDT"), SymbolFilters())
        assert len(p) == 2


# CcxtSymbolFiltersLoader


def _ccxt_market(
    *,
    symbol: str = "BTC/USDT:USDT",
    contract: bool = True,
    amount_precision: float | None = 0.001,
    price_precision: float | None = 0.1,
    amount_min: float | None = 0.001,
    amount_max: float | None = 1000,
    cost_min: float | None = 5.0,
    active: bool | None = True,
    contract_size: float | None = None,
    inverse: bool = False,
) -> dict:
    market: dict = {
        "symbol": symbol,
        "contract": contract,
        "active": active,
        "inverse": inverse,
        "precision": {
            "amount": amount_precision,
            "price": price_precision,
        },
        "limits": {
            "amount": {"min": amount_min, "max": amount_max},
            "cost": {"min": cost_min},
        },
    }
    if contract_size is not None:
        market["contractSize"] = contract_size
    return market


class TestCcxtLoader:
    @pytest.mark.asyncio
    async def test_loads_filters_for_perp_markets(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": _ccxt_market(symbol="BTC/USDT:USDT"),
                "ETH/USDT:USDT": _ccxt_market(
                    symbol="ETH/USDT:USDT",
                    amount_precision=0.01,
                    amount_min=0.01,
                ),
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 2
        btc = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert btc is not None
        assert btc.step_size == Decimal("0.001")
        assert btc.min_qty == Decimal("0.001")
        assert btc.min_notional == Decimal("5.0")
        assert btc.price_tick == Decimal("0.1")
        eth = p.get(Exchange("binance"), Symbol("ETHUSDT"))
        assert eth is not None
        assert eth.step_size == Decimal("0.01")

    @pytest.mark.asyncio
    async def test_inverse_step_skip_is_quiet_linear_step_skip_warns(self) -> None:
        """Coin-margined (inverse) contracts with no CCXT step - e.g. bingx's XRPUSD (settle=XRP) - are
        skipped at DEBUG so they don't flood the log; a linear perp we'd actually trade with the
        same missing step still WARNs.
        """
        import structlog

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "XRP/USD:XRP": _ccxt_market(symbol="XRP/USD:XRP", amount_precision=None, inverse=True),
                "DOGE/USDT:USDT": _ccxt_market(symbol="DOGE/USDT:USDT", amount_precision=None),
            }
        )

        with structlog.testing.capture_logs() as logs:
            count = await loader.load(Exchange("bingx"), client)

        assert count == 0  # both skipped (no usable step)
        levels = {e["symbol"]: e["log_level"] for e in logs if e["event"] == "symbol_filters_skipped_unknown_step"}
        assert levels == {"XRPUSD": "debug", "DOGEUSDT": "warning"}

    @pytest.mark.asyncio
    async def test_skips_spot_markets(self) -> None:
        """contract=False means spot - we only trade perps."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT": _ccxt_market(symbol="BTC/USDT", contract=False),
                "BTC/USDT:USDT": _ccxt_market(symbol="BTC/USDT:USDT"),
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 1
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None

    @pytest.mark.asyncio
    async def test_handles_missing_fields_defensively(self) -> None:
        """Some markets don't report cost.min or other fields."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {
                    "symbol": "BTC/USDT:USDT",
                    "contract": True,
                    "precision": {"amount": 0.001},  # no price precision
                    "limits": {"amount": {"min": 0.001}},  # no cost limit
                },
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 1
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.step_size == Decimal("0.001")
        assert f.min_notional == Decimal(0)  # missing -> 0
        assert f.price_tick == Decimal(0)

    @pytest.mark.asyncio
    async def test_okx_contract_size_scales_step_and_min_qty_to_tokens(self) -> None:
        """OKX reports `precision.amount` and `limits.amount.min` in CONTRACTS."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                # SAHARA-like: contractSize=10, precision in CONTRACTS.
                "SAHARA/USDT:USDT": _ccxt_market(
                    symbol="SAHARA/USDT:USDT",
                    amount_precision=1.0,
                    amount_min=1.0,
                    contract_size=10.0,
                ),
                # BTC-like: contractSize<1 (0.01 BTC/contract).
                "BTC/USDT:USDT": _ccxt_market(
                    symbol="BTC/USDT:USDT",
                    amount_precision=0.01,
                    amount_min=0.01,
                    contract_size=0.01,
                ),
            }
        )

        await loader.load(Exchange("okx"), client)

        sahara = p.get(Exchange("okx"), Symbol("SAHARAUSDT"))
        assert sahara is not None
        # 1 contract precision * 10 tokens/contract = 10-token step.
        assert sahara.step_size == Decimal("10")
        assert sahara.min_qty == Decimal("10")
        assert sahara.floor_quantity(Decimal("5486")) == Decimal("5480")

        btc = p.get(Exchange("okx"), Symbol("BTCUSDT"))
        assert btc is not None
        # 0.01 contract * 0.01 BTC/contract = 0.0001 BTC token step.
        assert btc.step_size == Decimal("0.0001")
        assert btc.min_qty == Decimal("0.0001")

    @pytest.mark.asyncio
    async def test_max_qty_loaded_from_amount_limit(self) -> None:
        """limits.amount.max -> SymbolFilters.max_qty (token units)."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": _ccxt_market(symbol="BTC/USDT:USDT", amount_max=120),
            }
        )

        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.max_qty == Decimal("120")

    @pytest.mark.asyncio
    async def test_max_qty_scales_by_contract_size(self) -> None:
        """OKX reports max in CONTRACTS -> scale to tokens like min/step."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "SAHARA/USDT:USDT": _ccxt_market(
                    symbol="SAHARA/USDT:USDT",
                    amount_precision=1.0,
                    amount_min=1.0,
                    amount_max=1000,
                    contract_size=10.0,
                ),
            }
        )

        await loader.load(Exchange("okx"), client)
        f = p.get(Exchange("okx"), Symbol("SAHARAUSDT"))
        assert f is not None
        # 1000 contracts * 10 tokens/contract = 10000 tokens.
        assert f.max_qty == Decimal("10000")

    @pytest.mark.asyncio
    async def test_missing_max_qty_is_zero(self) -> None:
        """No limits.amount.max -> 0 (no cap), not an error."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {
                    "symbol": "BTC/USDT:USDT",
                    "contract": True,
                    "active": True,
                    "precision": {"amount": 0.001, "price": 0.1},
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
                },
            }
        )

        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.max_qty == Decimal(0)

    @pytest.mark.asyncio
    async def test_missing_contract_size_is_no_op(self) -> None:
        """Binance/Aster don't expose contractSize (the concept is 1 => unit)."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": _ccxt_market(
                    symbol="BTC/USDT:USDT",
                    amount_precision=0.001,
                    amount_min=0.001,
                    contract_size=None,
                ),
            }
        )

        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.step_size == Decimal("0.001")
        assert f.min_qty == Decimal("0.001")

    @pytest.mark.asyncio
    async def test_load_markets_failure_returns_zero(self) -> None:
        """Network or auth failure shouldn't blow up the whole startup."""
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(side_effect=TimeoutError("timeout"))

        count = await loader.load(Exchange("binance"), client)

        assert count == 0
        assert len(p) == 0


# AsterSymbolFiltersLoader


def _aster_exchange_info(symbols: list[dict]) -> dict:
    return {"symbols": symbols}


def _aster_symbol_entry(
    *,
    symbol: str = "BTCUSDT",
    step_size: str = "0.001",
    min_qty: str = "0.001",
    min_notional: str = "1",
    tick_size: str = "0.10",
    status: str = "TRADING",
) -> dict:
    return {
        "symbol": symbol,
        "status": status,
        "filters": [
            {
                "filterType": "PRICE_FILTER",
                "tickSize": tick_size,
                "minPrice": "0.0001",
            },
            {
                "filterType": "LOT_SIZE",
                "stepSize": step_size,
                "minQty": min_qty,
                "maxQty": "100000",
            },
            {
                "filterType": "MIN_NOTIONAL",
                "notional": min_notional,
            },
            # Irrelevant filter -- loader must ignore
            {"filterType": "MAX_NUM_ORDERS", "limit": 200},
        ],
    }


class TestAsterLoader:
    @pytest.mark.asyncio
    async def test_loads_all_four_filter_types(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry()]))

        count = await loader.load(api)

        assert count == 1
        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.step_size == Decimal("0.001")
        assert f.min_qty == Decimal("0.001")
        assert f.min_notional == Decimal("1")
        assert f.price_tick == Decimal("0.10")

    @pytest.mark.asyncio
    async def test_loads_multiple_symbols(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info(
                [
                    _aster_symbol_entry(symbol="BTCUSDT"),
                    _aster_symbol_entry(
                        symbol="RAVEUSDT",
                        step_size="1",
                        min_qty="1",
                    ),
                    _aster_symbol_entry(
                        symbol="AKEUSDT",
                        step_size="1",
                        min_qty="1",
                    ),
                ]
            )
        )

        count = await loader.load(api)

        assert count == 3
        rave = p.get(Exchange("aster"), Symbol("RAVEUSDT"))
        assert rave is not None
        assert rave.step_size == Decimal("1")
        # Float 620.57 -> floor to step=1 gives 620, which satisfies min_qty=1
        assert rave.floor_quantity(Decimal("620.5719604902518")) == Decimal("620")
        assert rave.quantity_passes(Decimal("620"))

    @pytest.mark.asyncio
    async def test_unknown_filter_types_ignored(self) -> None:
        """Aster adds new filterTypes over time; unknown ones shouldn't break loading."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "UNKNOWN_FUTURE_FILTER", "someField": "x"},
                            {"filterType": "PERCENT_PRICE", "multiplierUp": "1.15"},
                        ],
                    },
                ],
            }
        )

        count = await loader.load(api)

        assert count == 1
        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.step_size == Decimal("0.001")

    @pytest.mark.asyncio
    async def test_accepts_legacy_min_notional_field(self) -> None:
        """Some older pairs use 'minNotional' instead of 'notional'."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "MIN_NOTIONAL", "minNotional": "10"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.min_notional == Decimal("10")

    @pytest.mark.asyncio
    async def test_exchange_info_failure_returns_zero(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(side_effect=ConnectionError("down"))

        count = await loader.load(api)

        assert count == 0
        assert len(p) == 0

    @pytest.mark.asyncio
    async def test_malformed_response_returns_zero(self) -> None:
        """Aster returns {"symbols": "not a list"} somehow."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value={"symbols": "broken"})

        count = await loader.load(api)

        assert count == 0

    @pytest.mark.asyncio
    async def test_missing_filters_key_yields_skip(self) -> None:
        """Symbol entry without `filters` array - skipped, not registered."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value={"symbols": [{"symbol": "BTCUSDT"}]})

        count = await loader.load(api)

        assert count == 0
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is None

    # MARKET_LOT_SIZE
    # Aster reports both LOT_SIZE and MARKET_LOT_SIZE; the latter applies
    # specifically to MARKET orders and may be stricter (e.g. integer-only
    # quantities).

    @pytest.mark.asyncio
    async def test_market_lot_size_stricter_than_lot_size_wins(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "RAVEUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("RAVEUSDT"))
        assert f is not None
        assert f.step_size == Decimal("1"), "MARKET_LOT_SIZE should override looser LOT_SIZE"
        assert f.min_qty == Decimal("1")
        # Pin the live-failure quantity: must floor to 620, not stay at 620.57.
        assert f.floor_quantity(Decimal("620.5719604902518")) == Decimal("620")

    @pytest.mark.asyncio
    async def test_lot_size_stricter_than_market_lot_size_wins(self) -> None:
        """If LOT_SIZE happens to be coarser, it wins - symmetric max() logic."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "WEIRDUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "10", "minQty": "10"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("WEIRDUSDT"))
        assert f is not None
        assert f.step_size == Decimal("10")
        assert f.min_qty == Decimal("10")

    @pytest.mark.asyncio
    async def test_market_lot_size_maxqty_folds_via_min_nonzero(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "ESPORTSUSDT",
                        "status": "TRADING",
                        "filters": [
                            {
                                "filterType": "LOT_SIZE",
                                "stepSize": "1",
                                "minQty": "1",
                                "maxQty": "10000000",
                            },
                            {
                                "filterType": "MARKET_LOT_SIZE",
                                "stepSize": "1",
                                "minQty": "1",
                                "maxQty": "5000",
                            },
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("ESPORTSUSDT"))
        assert f is not None
        assert f.max_qty == Decimal("5000")
        assert f.cap_quantity(Decimal("7698")) == Decimal("5000")

    @pytest.mark.asyncio
    async def test_lot_size_maxqty_used_when_market_lot_size_omits_it(self) -> None:
        """MARKET_LOT_SIZE without maxQty (0) defers to LOT_SIZE.maxQty."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "WIDEUSDT",
                        "status": "TRADING",
                        "filters": [
                            {
                                "filterType": "LOT_SIZE",
                                "stepSize": "1",
                                "minQty": "1",
                                "maxQty": "1000000",
                            },
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("WIDEUSDT"))
        assert f is not None
        assert f.max_qty == Decimal("1000000")

    @pytest.mark.asyncio
    async def test_market_lot_size_alone_is_used_when_lot_size_missing(self) -> None:
        """If only MARKET_LOT_SIZE is reported, use it."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "ONLYMARKETUSDT",
                        "filters": [
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("ONLYMARKETUSDT"))
        assert f is not None
        assert f.step_size == Decimal("1")
        assert f.min_qty == Decimal("1")

    @pytest.mark.asyncio
    async def test_zero_market_step_does_not_clobber_real_lot_step(self) -> None:
        """MARKET_LOT_SIZE.stepSize=0 means 'unspecified' - LOT_SIZE wins."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "0", "minQty": "0"},
                        ],
                    },
                ],
            }
        )

        await loader.load(api)

        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.step_size == Decimal("0.001")
        assert f.min_qty == Decimal("0.001")

    # Skip-on-unknown-step (loader-level fail-closed)
    # The loader-level fix: don't register entries with step_size <= 0.

    @pytest.mark.asyncio
    async def test_skip_when_lot_size_step_is_zero(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "NEWLISTUSDT",
                        "filters": [
                            # Newly-listed: rules not finalised.
                            {"filterType": "LOT_SIZE", "stepSize": "0", "minQty": "0"},
                            {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                        ],
                    },
                ],
            }
        )

        count = await loader.load(api)

        assert count == 0, "step_size=0 entries must not be registered"
        assert p.get(Exchange("aster"), Symbol("NEWLISTUSDT")) is None

    @pytest.mark.asyncio
    async def test_skip_when_lot_size_filter_missing(self) -> None:
        """No LOT_SIZE filter at all - same fail-closed treatment."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "INCOMPLETEUSDT",
                        "filters": [
                            # No LOT_SIZE, no MARKET_LOT_SIZE.
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    },
                ],
            }
        )

        count = await loader.load(api)

        assert count == 0
        assert p.get(Exchange("aster"), Symbol("INCOMPLETEUSDT")) is None

    @pytest.mark.asyncio
    async def test_mixed_batch_skips_only_unknown_step(self) -> None:
        """Symbols with valid step register; symbols without are skipped."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    _aster_symbol_entry(symbol="BTCUSDT", step_size="0.001", min_qty="0.001"),
                    {
                        "symbol": "NEWBADUSDT",
                        "filters": [{"filterType": "LOT_SIZE", "stepSize": "0", "minQty": "0"}],
                    },
                    _aster_symbol_entry(symbol="ETHUSDT", step_size="0.01", min_qty="0.01"),
                ],
            }
        )

        count = await loader.load(api)

        assert count == 2, "two valid symbols registered, one skipped"
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is not None
        assert p.get(Exchange("aster"), Symbol("ETHUSDT")) is not None
        assert p.get(Exchange("aster"), Symbol("NEWBADUSDT")) is None

    @pytest.mark.asyncio
    async def test_market_lot_size_keeps_entry_alive_when_lot_size_zero(self) -> None:
        """Edge: LOT_SIZE.step=0 but MARKET_LOT_SIZE.step=1 - entry is valid."""
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "MARKETONLYUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0", "minQty": "0"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        ],
                    },
                ],
            }
        )

        count = await loader.load(api)

        assert count == 1
        f = p.get(Exchange("aster"), Symbol("MARKETONLYUSDT"))
        assert f is not None
        assert f.step_size == Decimal("1")


# unregister_exchange - provider
# Refresh atomicity depends on the provider being able to drop all entries for
# a single exchange.


class TestUnregisterExchange:
    def test_drops_only_target_exchange(self) -> None:
        p = InMemorySymbolFiltersProvider()
        p.register(Exchange("aster"), Symbol("BTCUSDT"), SymbolFilters(step_size=Decimal("0.001")))
        p.register(Exchange("aster"), Symbol("ETHUSDT"), SymbolFilters(step_size=Decimal("0.01")))
        p.register(Exchange("binance"), Symbol("BTCUSDT"), SymbolFilters(step_size=Decimal("0.001")))

        n = p.unregister_exchange(Exchange("aster"))

        assert n == 2
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is None
        assert p.get(Exchange("aster"), Symbol("ETHUSDT")) is None
        # Binance entries untouched.
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None

    def test_empty_provider_returns_zero(self) -> None:
        p = InMemorySymbolFiltersProvider()
        assert p.unregister_exchange(Exchange("aster")) == 0

    def test_unknown_exchange_returns_zero(self) -> None:
        p = InMemorySymbolFiltersProvider()
        p.register(Exchange("binance"), Symbol("BTCUSDT"), SymbolFilters(step_size=Decimal("0.001")))
        assert p.unregister_exchange(Exchange("aster")) == 0
        # Untouched.
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None


# AsterSymbolFiltersLoader: refresh semantics


class TestAsterLoaderRefresh:
    @pytest.mark.asyncio
    async def test_maybe_refresh_before_initial_load_is_noop(self) -> None:
        """No prior load -> no API client -> maybe_refresh does nothing."""
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        # Should not raise.
        await loader.maybe_refresh()
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is None

    @pytest.mark.asyncio
    async def test_load_drops_existing_aster_entries(self) -> None:
        """A second load() must clear stale Aster entries (atomic refresh)."""
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = AsyncMock()

        # First load: BTCUSDT registered.
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT")]))
        await loader.load(api)
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is not None

        # Second load: BTCUSDT no longer in response (delisted / rules
        # withdrawn).
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol="ETHUSDT")]))
        await loader.load(api)
        assert p.get(Exchange("aster"), Symbol("BTCUSDT")) is None
        assert p.get(Exchange("aster"), Symbol("ETHUSDT")) is not None

    @pytest.mark.asyncio
    async def test_refresh_within_interval_is_noop(self) -> None:
        """maybe_refresh() must not call load() when interval not elapsed."""
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p, refresh_interval=timedelta(hours=1))

        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT")]))
        await loader.load(api)
        assert api.exchange_info.call_count == 1

        # Immediate refresh: should not trigger another exchange_info call.
        await loader.maybe_refresh()
        assert api.exchange_info.call_count == 1, "refresh too soon must be a no-op"

    @pytest.mark.asyncio
    async def test_refresh_past_interval_reloads(self) -> None:
        """When the loader's last_load is artificially aged past the interval, maybe_refresh() must
        call load() again.
        """
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))

        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT")]))
        await loader.load(api)
        assert api.exchange_info.call_count == 1

        # Age the last-load timestamp into the past.
        loader._last_load = datetime.now(UTC) - timedelta(seconds=10)
        await loader.maybe_refresh()
        assert api.exchange_info.call_count == 2

    @pytest.mark.asyncio
    async def test_refresh_recovers_previously_skipped_symbol(self) -> None:
        """Symbol skipped on first load (step=0) gets registered on refresh when Aster republishes with
        a valid step.
        """
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))
        api = AsyncMock()

        # First load: BULLAUSDT comes back with step=0 -> skipped.
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BULLAUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0", "minQty": "0"},
                        ],
                    },
                ],
            }
        )
        await loader.load(api)
        assert p.get(Exchange("aster"), Symbol("BULLAUSDT")) is None  # skipped

        # Refresh later: Aster publishes proper rules.
        loader._last_load = datetime.now(UTC) - timedelta(seconds=10)
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BULLAUSDT", step_size="1", min_qty="1")])
        )
        await loader.maybe_refresh()

        f = p.get(Exchange("aster"), Symbol("BULLAUSDT"))
        assert f is not None, "symbol must register once Aster publishes valid rules"
        assert f.step_size == Decimal("1")

    @pytest.mark.asyncio
    async def test_refresh_drops_now_invalid_symbol(self) -> None:
        """Symbol that was valid on first load but invalid on refresh must disappear from the registry
        - not persist with stale data.
        """
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))
        api = AsyncMock()

        # First load: BULLAUSDT valid.
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BULLAUSDT", step_size="1", min_qty="1")])
        )
        await loader.load(api)
        assert p.get(Exchange("aster"), Symbol("BULLAUSDT")) is not None

        # Refresh: Aster has zeroed-out the rules.
        loader._last_load = datetime.now(UTC) - timedelta(seconds=10)
        api.exchange_info = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BULLAUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0", "minQty": "0"},
                        ],
                    },
                ],
            }
        )
        await loader.maybe_refresh()

        # Atomic refresh must have unregistered the prior entry.
        assert p.get(Exchange("aster"), Symbol("BULLAUSDT")) is None

    @pytest.mark.asyncio
    async def test_failed_refresh_does_not_advance_timestamp(self) -> None:
        """A transient API failure must not push the next refresh out by a full interval - we want to
        retry on the next tick.
        """
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            AsterSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))
        api = AsyncMock()

        # Successful initial load.
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT")]))
        await loader.load(api)
        before_failure = loader._last_load
        assert before_failure is not None

        # Age the timestamp + arrange for a failure.
        loader._last_load = datetime.now(UTC) - timedelta(seconds=10)
        api.exchange_info = AsyncMock(side_effect=ConnectionError("transient"))
        aged_ts = loader._last_load
        await loader.maybe_refresh()

        # Timestamp must not have advanced (still the aged value).
        assert loader._last_load == aged_ts


# CcxtSymbolFiltersLoader: refresh semantics


class TestCcxtLoaderRefresh:
    @pytest.mark.asyncio
    async def test_maybe_refresh_before_initial_load_is_noop(self) -> None:
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        # No clients tracked, no exception.
        await loader.maybe_refresh()

    @pytest.mark.asyncio
    async def test_refresh_drops_now_missing_symbol(self) -> None:
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))

        # First load: both BTC and ETH present.
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {
                    "contract": True,
                    "precision": {"amount": 0.001, "price": 0.01},
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
                },
                "ETH/USDT:USDT": {
                    "contract": True,
                    "precision": {"amount": 0.01, "price": 0.01},
                    "limits": {"amount": {"min": 0.01}, "cost": {"min": 5}},
                },
            }
        )
        await loader.load(Exchange("binance"), client)
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None
        assert p.get(Exchange("binance"), Symbol("ETHUSDT")) is not None

        # Refresh: only BTC remains.
        loader._last_load["binance"] = datetime.now(UTC) - timedelta(seconds=10)
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": {
                    "contract": True,
                    "precision": {"amount": 0.001, "price": 0.01},
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
                },
            }
        )
        await loader.maybe_refresh()

        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None
        assert p.get(Exchange("binance"), Symbol("ETHUSDT")) is None


# CCXT loader: skip-on-zero (Fix from v5, symmetric with Aster)
# The Aster v2 fix prevented `-1111` rejections.


class TestCcxtLoaderSkipOnZero:
    @pytest.mark.asyncio
    async def test_skip_when_amount_precision_is_zero(self) -> None:
        """A CCXT market with precision.amount=0 must not be registered."""
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "WEIRDLISTING/USDT:USDT": {
                    "symbol": "WEIRDLISTING/USDT:USDT",
                    "contract": True,
                    "precision": {"amount": 0, "price": 0.001},
                    "limits": {"amount": {"min": 0}, "cost": {"min": 5}},
                },
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 0
        assert p.get(Exchange("binance"), Symbol("WEIRDLISTINGUSDT")) is None

    @pytest.mark.asyncio
    async def test_skip_when_amount_precision_is_missing(self) -> None:
        """precision.amount=None or missing entirely - same fail-closed behaviour."""
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "INCOMPLETE/USDT:USDT": {
                    "symbol": "INCOMPLETE/USDT:USDT",
                    "contract": True,
                    "precision": {"price": 0.001},  # no amount
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
                },
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 0

    @pytest.mark.asyncio
    async def test_mixed_batch_skips_only_unknown_step(self) -> None:
        """Real-world: most CCXT markets are well-formed; one outlier with no precision must not poison
        the whole load.
        """
        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={
                "BTC/USDT:USDT": _ccxt_market(symbol="BTC/USDT:USDT"),
                "ETH/USDT:USDT": _ccxt_market(symbol="ETH/USDT:USDT"),
                "BAD/USDT:USDT": {
                    "symbol": "BAD/USDT:USDT",
                    "contract": True,
                    "precision": {"amount": 0, "price": 0.001},
                    "limits": {"amount": {"min": 0}, "cost": {"min": 5}},
                },
            }
        )

        count = await loader.load(Exchange("binance"), client)

        assert count == 2, "two valid markets registered, one skipped"
        assert p.get(Exchange("binance"), Symbol("BTCUSDT")) is not None
        assert p.get(Exchange("binance"), Symbol("ETHUSDT")) is not None
        assert p.get(Exchange("binance"), Symbol("BADUSDT")) is None

    @pytest.mark.asyncio
    async def test_refresh_recovers_previously_skipped_symbol(self) -> None:
        """Symbol with bad precision on first load gets registered on a refresh that returns valid data
        - the live-failure recovery path, mirroring the Aster equivalent.
        """
        from datetime import timedelta

        from bot.infrastructure.market_data.symbol_filters_loaders import (
            CcxtSymbolFiltersLoader,
        )

        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p, refresh_interval=timedelta(seconds=1))
        client = AsyncMock()

        # First load: NEWPAIR has precision.amount=0 -> skipped.
        client.load_markets = AsyncMock(
            return_value={
                "NEWPAIR/USDT:USDT": {
                    "symbol": "NEWPAIR/USDT:USDT",
                    "contract": True,
                    "precision": {"amount": 0, "price": 0.001},
                    "limits": {"amount": {"min": 0}, "cost": {"min": 5}},
                },
            }
        )
        await loader.load(Exchange("binance"), client)
        assert p.get(Exchange("binance"), Symbol("NEWPAIRUSDT")) is None

        # Refresh: precision now reported correctly.
        loader._last_load["binance"] = datetime.now(UTC) - timedelta(seconds=10)
        client.load_markets = AsyncMock(
            return_value={
                "NEWPAIR/USDT:USDT": {
                    "symbol": "NEWPAIR/USDT:USDT",
                    "contract": True,
                    "precision": {"amount": 0.001, "price": 0.001},
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
                },
            }
        )
        await loader.maybe_refresh()

        f = p.get(Exchange("binance"), Symbol("NEWPAIRUSDT"))
        assert f is not None, "must register once CCXT reports valid precision"
        assert f.step_size == Decimal("0.001")


class TestCcxtTradablePropagation:
    """CCXT loader must read `market.active` and put it on SymbolFilters.tradable."""

    @pytest.mark.asyncio
    async def test_active_true_yields_tradable_true(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={"BTC/USDT:USDT": _ccxt_market(active=True)},
        )
        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.tradable is True

    @pytest.mark.asyncio
    async def test_active_false_yields_tradable_false(self) -> None:
        # Settled instrument: CCXT sets active=False from info.status.
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={"BTC/USDT:USDT": _ccxt_market(active=False)},
        )
        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.tradable is False

    @pytest.mark.asyncio
    async def test_active_none_treated_as_not_tradable(self) -> None:
        # CCXT returns Optional[bool] for `active`; treat None as not tradable
        # (fail-closed) -- mirrors CcxtTradabilityChecker policy.
        p = InMemorySymbolFiltersProvider()
        loader = CcxtSymbolFiltersLoader(p)
        client = AsyncMock()
        client.load_markets = AsyncMock(
            return_value={"BTC/USDT:USDT": _ccxt_market(active=None)},
        )
        await loader.load(Exchange("binance"), client)
        f = p.get(Exchange("binance"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.tradable is False


class TestAsterTradablePropagation:
    """Aster loader reads `entry["status"]` and maps TRADING -> tradable=True."""

    @pytest.mark.asyncio
    async def test_status_trading_yields_tradable_true(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = MagicMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT", status="TRADING")]),
        )
        await loader.load(api)
        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.tradable is True

    @pytest.mark.asyncio
    async def test_status_settling_yields_tradable_false(self) -> None:
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = MagicMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="DAMUSDT", status="SETTLING")]),
        )
        await loader.load(api)
        f = p.get(Exchange("aster"), Symbol("DAMUSDT"))
        assert f is not None
        # Critical -- this is the line that closes the DAMUSDT race.
        assert f.tradable is False
        # Other filter fields preserved so close-position can still floor
        # quantities correctly when unwinding any leftover position.
        assert f.step_size == Decimal("0.001")

    @pytest.mark.asyncio
    async def test_status_pending_trading_yields_tradable_false(self) -> None:
        # Newly listed pairs sit in PENDING_TRADING until launch.
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = MagicMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="NEWUSDT", status="PENDING_TRADING")]),
        )
        await loader.load(api)
        f = p.get(Exchange("aster"), Symbol("NEWUSDT"))
        assert f is not None
        assert f.tradable is False

    @pytest.mark.asyncio
    async def test_status_missing_yields_tradable_false(self) -> None:
        # Defensive: a malformed Aster response missing `status` should not let
        # entries through.
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        entry_no_status = _aster_symbol_entry(symbol="WEIRDUSDT")
        del entry_no_status["status"]
        api = MagicMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([entry_no_status]),
        )
        await loader.load(api)
        f = p.get(Exchange("aster"), Symbol("WEIRDUSDT"))
        assert f is not None
        assert f.tradable is False

    @pytest.mark.asyncio
    async def test_status_case_insensitive(self) -> None:
        # The spec says uppercase but be defensive.
        p = InMemorySymbolFiltersProvider()
        loader = AsterSymbolFiltersLoader(p)
        api = MagicMock()
        api.exchange_info = AsyncMock(
            return_value=_aster_exchange_info([_aster_symbol_entry(symbol="BTCUSDT", status="trading")]),
        )
        await loader.load(api)
        f = p.get(Exchange("aster"), Symbol("BTCUSDT"))
        assert f is not None
        assert f.tradable is True


class _StubTradfi:
    """The blacklist as the gates see it: a membership test plus a cheap re-read that picks up operator
    edits between refreshes.
    """

    def __init__(self, symbols: set[str]) -> None:
        self.symbols = symbols
        self.reloads = 0

    def __contains__(self, symbol: object) -> bool:
        return str(symbol) in self.symbols

    def maybe_reload(self) -> None:
        self.reloads += 1


def _gates(symbols: set[str]) -> tuple[CrossVenueGates, _StubTradfi]:
    stub = _StubTradfi(symbols)
    return CrossVenueGates(tradfi=stub), stub  # type: ignore[arg-type]


async def _load_aster(gates: CrossVenueGates, provider: InMemorySymbolFiltersProvider, symbols: list[str]) -> None:
    loader = AsterSymbolFiltersLoader(provider, gates=gates)
    api = MagicMock()
    api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry(symbol=s) for s in symbols]))
    await loader.load(api)


async def _load_ccxt(gates: CrossVenueGates, provider: InMemorySymbolFiltersProvider, symbols: list[str]) -> None:
    loader = CcxtSymbolFiltersLoader(provider, gates=gates)
    client = AsyncMock()
    client.load_markets = AsyncMock(
        return_value={
            f"{s.removesuffix('USDT')}/USDT:USDT": _ccxt_market(symbol=f"{s.removesuffix('USDT')}/USDT:USDT")
            for s in symbols
        }
    )
    await loader.load(Exchange("binance"), client)


class TestEveryLoaderConsultsTheSameGates:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("load", [_load_aster, _load_ccxt], ids=["aster", "ccxt"])
    async def test_a_gated_symbol_is_not_tradable_wherever_it_loads(self, load) -> None:
        gates, _ = _gates({"NKEUSDT"})
        provider = InMemorySymbolFiltersProvider()

        await load(gates, provider, ["NKEUSDT", "BTCUSDT"])

        exch = Exchange("aster") if load is _load_aster else Exchange("binance")
        assert provider.get(exch, Symbol("NKEUSDT")).tradable is False
        assert provider.get(exch, Symbol("BTCUSDT")).tradable is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("load", [_load_aster, _load_ccxt], ids=["aster", "ccxt"])
    async def test_every_load_refreshes_the_rules_first(self, load) -> None:
        """Operator edits are hot on every venue: a ban must land within one refresh interval
        everywhere at once, not per-loader.
        """
        gates, stub = _gates(set())
        provider = InMemorySymbolFiltersProvider()

        await load(gates, provider, ["NKEUSDT"])
        exch = Exchange("aster") if load is _load_aster else Exchange("binance")
        assert provider.get(exch, Symbol("NKEUSDT")).tradable is True

        stub.symbols.add("NKEUSDT")
        await load(gates, provider, ["NKEUSDT"])

        assert stub.reloads >= 2
        assert provider.get(exch, Symbol("NKEUSDT")).tradable is False

    @pytest.mark.asyncio
    async def test_one_gates_object_serves_both_loaders(self) -> None:
        """The bootstrap wires a single instance into both - one mtime check, one rule set, no
        per-loader copy to drift.
        """
        gates, _ = _gates({"NKEUSDT"})
        provider = InMemorySymbolFiltersProvider()

        await _load_aster(gates, provider, ["NKEUSDT"])
        await _load_ccxt(gates, provider, ["NKEUSDT"])

        assert provider.get(Exchange("aster"), Symbol("NKEUSDT")).tradable is False
        assert provider.get(Exchange("binance"), Symbol("NKEUSDT")).tradable is False

    @pytest.mark.asyncio
    async def test_the_other_filters_survive_the_ban(self) -> None:
        gates, _ = _gates({"NKEUSDT"})
        provider = InMemorySymbolFiltersProvider()

        await _load_aster(gates, provider, ["NKEUSDT"])

        assert provider.get(Exchange("aster"), Symbol("NKEUSDT")).step_size == Decimal("0.001")


class TestStabilityReporting:
    """Both loaders feed the venue-collapse registry."""

    @pytest.mark.asyncio
    async def test_ccxt_loader_reports_prev_and_new_counts(self) -> None:
        from bot.infrastructure.market_data.market_stability import (
            MarketListStabilityRegistry,
        )

        p = InMemorySymbolFiltersProvider()
        reg = MarketListStabilityRegistry()
        loader = CcxtSymbolFiltersLoader(p, stability=reg)
        client = AsyncMock()
        client.load_markets = AsyncMock(return_value={"BTC/USDT:USDT": _ccxt_market(symbol="BTC/USDT:USDT")})
        await loader.load(Exchange("binance"), client)
        assert reg.is_unstable(Exchange("binance")) is False

        # The venue answers with an empty market list on refresh: the previous
        # registration count (1) collapses to 0 - flagged.
        client.load_markets = AsyncMock(return_value={})
        await loader.load(Exchange("binance"), client)
        assert reg.is_unstable(Exchange("binance")) is True

    @pytest.mark.asyncio
    async def test_aster_loader_reports_too(self) -> None:
        from bot.infrastructure.market_data.market_stability import (
            MarketListStabilityRegistry,
        )

        p = InMemorySymbolFiltersProvider()
        reg = MarketListStabilityRegistry()
        loader = AsterSymbolFiltersLoader(p, stability=reg)
        api = AsyncMock()
        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([_aster_symbol_entry()]))
        await loader.load(api)
        assert reg.is_unstable(Exchange("aster")) is False

        api.exchange_info = AsyncMock(return_value=_aster_exchange_info([]))
        await loader.load(api)
        assert reg.is_unstable(Exchange("aster")) is True
