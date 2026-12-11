"""EdgexGateway unit suite - faked official-SDK client, no network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderStatus,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.edgex.gateway import EdgexGateway
from bot.infrastructure.exchanges.edgex.translation import (
    sum_funding_rows,
    to_edgex_contract_name,
    translate_account_asset,
    translate_order_status,
    translate_position_rows,
)


METADATA = {
    "data": {
        "contractList": [
            {"contractId": "30000001", "contractName": "BTCUSDC", "tickSize": "0.1", "stepSize": "0.001"},
            {"contractId": "30000003", "contractName": "SOLUSDC", "tickSize": "0.01", "stepSize": "0.1"},
            # Tokenized-equity perp: must never enter the contract cache
            # (isStock filter; commodity perps ship isStock=False and are
            # stopped by the tradfi name-blacklist upstream instead).
            {
                "contractId": "30000090",
                "contractName": "TSLAUSDC",
                "tickSize": "0.01",
                "stepSize": "0.01",
                "isStock": True,
            },
        ],
        "global": {"chainId": "3343", "contractAddress": "0xeeb3"},
    }
}


def _order_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "id": "ex-1",
        "clientOrderId": "cli-1",
        "status": "FILLED",
        "size": "2",
        "cumFillSize": "2",
        "cumFillValue": "300",
        "cumFillFee": "0.06",
        "updatedTime": "1785200000000",
    }
    row.update(overrides)
    return row


class _FakeOrderApi:
    def __init__(self, outer: _FakeSdk) -> None:
        self._outer = outer

    async def get_orders_by_id(self, ids: list[str]) -> dict[str, Any]:
        self._outer.calls.append(("get_by_id", tuple(ids)))
        return self._outer.next_order_response()

    async def get_orders_by_client_order_id(self, ids: list[str]) -> dict[str, Any]:
        self._outer.calls.append(("get_by_coid", tuple(ids)))
        return self._outer.next_order_response()


class _FakeAccountApi:
    def __init__(self, outer: _FakeSdk) -> None:
        self._outer = outer

    async def update_leverage_setting(self, contract_id: str, leverage: str) -> dict[str, Any]:
        self._outer.calls.append(("leverage", contract_id, leverage))
        if self._outer.leverage_error is not None:
            raise self._outer.leverage_error
        return {"code": "SUCCESS"}

    async def get_position_transaction_page(self, params: Any) -> dict[str, Any]:
        self._outer.calls.append(("pos_tx", params.offset_data))
        return self._outer.funding_pages.pop(0)


class _FakeQuoteApi:
    def __init__(self, outer: _FakeSdk) -> None:
        self._outer = outer

    async def get_order_book_depth(self, params: Any) -> dict[str, Any]:
        self._outer.calls.append(("depth", params.contract_id, params.limit))
        return {
            "data": [
                {
                    "bids": [{"price": "63315.5", "size": "0.006"}],
                    "asks": [{"price": "63316.3", "size": "0.007"}],
                }
            ]
        }


class _FakeSdk:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.order = _FakeOrderApi(self)
        self.account = _FakeAccountApi(self)
        self.quote = _FakeQuoteApi(self)
        self.order_responses: list[dict[str, Any]] = []
        self.create_error: Exception | None = None
        self.leverage_error: Exception | None = None
        self.funding_pages: list[dict[str, Any]] = []
        self.positions_response: dict[str, Any] = {"data": {"positionList": []}}
        self.asset_response: dict[str, Any] = {"data": {}}
        self.closed = False

    def next_order_response(self) -> dict[str, Any]:
        if len(self.order_responses) > 1:
            return self.order_responses.pop(0)
        return self.order_responses[0] if self.order_responses else {"data": []}

    async def get_metadata(self) -> dict[str, Any]:
        self.calls.append(("metadata",))
        return METADATA

    async def create_order(self, params: Any) -> dict[str, Any]:
        self.calls.append(("create", params))
        if self.create_error is not None:
            raise self.create_error
        return {"code": "SUCCESS", "data": {"orderId": "ex-1"}}

    async def cancel_order(self, params: Any) -> dict[str, Any]:
        self.calls.append(("cancel", params.order_id, params.client_order_id))
        return {"code": "SUCCESS", "data": {}}

    async def get_account_positions(self) -> dict[str, Any]:
        return self.positions_response

    async def get_account_asset(self) -> dict[str, Any]:
        return self.asset_response

    async def close(self) -> None:
        self.closed = True


def _gateway(sdk: _FakeSdk) -> EdgexGateway:
    return EdgexGateway(sdk, fill_poll_timeout_sec=0.2, fill_poll_interval_sec=0.001)


def _request(**overrides: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "symbol": Symbol("BTCUSDT"),
        "exchange": Exchange("edgex"),
        "side": Side.LONG,
        "quantity": Quantity(Decimal("2")),
        "order_type": OrderType.MARKET,
        "client_order_id": "cli-1",
    }
    base.update(overrides)
    return OrderRequest(**base)


# symbol / metadata


class TestContractResolution:
    def test_symbol_maps_to_usdc_contract_name(self) -> None:
        assert to_edgex_contract_name("BTCUSDT") == "BTCUSDC"
        assert to_edgex_contract_name("SOLUSDT") == "SOLUSDC"

    @pytest.mark.asyncio
    async def test_quote_resolves_contract_id_and_uses_level_15(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        quote = await gw.get_quote(Symbol("BTCUSDT"))
        assert ("depth", "30000001", 15) in sdk.calls
        assert quote.bid == Price(Decimal("63315.5"))
        assert quote.ask == Price(Decimal("63316.3"))

    @pytest.mark.asyncio
    async def test_unknown_symbol_rejects_order_without_network_call(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        result = await gw.place_order(_request(symbol=Symbol("NOPEUSDT")))
        assert result.status is OrderStatus.REJECTED
        assert not any(c[0] == "create" for c in sdk.calls)

    @pytest.mark.asyncio
    async def test_tokenized_equity_contracts_are_refused(self) -> None:
        # TSLAUSDC ships isStock=True in metadata - the cache drops it, so
        # symbol resolution rejects TSLA orders at the gateway even if a
        # poisoned signal ever asked for it.
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        result = await gw.place_order(_request(symbol=Symbol("TSLAUSDT")))
        assert result.status is OrderStatus.REJECTED
        assert not any(c[0] == "create" for c in sdk.calls)


# place / fill-poll


class TestPlaceOrder:
    @pytest.mark.asyncio
    async def test_market_fill_first_poll(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        result = await gw.place_order(_request())

        assert result.status is OrderStatus.FILLED
        assert result.filled_quantity == Quantity(Decimal("2"))
        # avg derived from cumFillValue/cumFillSize = 150
        assert result.fill_price == Price(Decimal("150"))
        assert result.fees_paid == Money(Decimal("0.06"))
        assert result.exchange_order_id == "ex-1"
        create_call = next(c for c in sdk.calls if c[0] == "create")
        assert create_call[1].client_order_id == "cli-1"
        assert create_call[1].contract_id == "30000001"

    @pytest.mark.asyncio
    async def test_transient_not_found_after_create_is_polled_through(self) -> None:
        # Index lag: order invisible right after create (kucoin-404 class),
        # then surfaces filled.
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": []}, {"data": []}, {"data": [_order_row()]}]
        gw = _gateway(sdk)

        result = await gw.place_order(_request())

        assert result.status is OrderStatus.FILLED
        assert sum(1 for c in sdk.calls if c[0] == "get_by_id") >= 3

    @pytest.mark.asyncio
    async def test_never_visible_order_reports_failed_for_reconciler(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": []}]
        gw = _gateway(sdk)

        result = await gw.place_order(_request())

        assert result.status is OrderStatus.FAILED
        assert result.exchange_order_id == "ex-1"  # id preserved for reconcile

    @pytest.mark.asyncio
    async def test_business_rejection_returns_rejected_not_raise(self) -> None:
        sdk = _FakeSdk()
        sdk.create_error = ValueError("edgex code=INSUFFICIENT_MARGIN")
        gw = _gateway(sdk)

        result = await gw.place_order(_request())

        assert result.status is OrderStatus.REJECTED

    @pytest.mark.asyncio
    async def test_reduce_only_and_side_flow_through(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        await gw.place_order(_request(side=Side.SHORT, reduce_only=True))

        create_call = next(c for c in sdk.calls if c[0] == "create")
        assert create_call[1].reduce_only is True
        assert create_call[1].side.value == "SELL"


# fetch / cancel


class TestFetchAndCancel:
    @pytest.mark.asyncio
    async def test_fetch_by_client_order_id_uses_native_endpoint(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

        assert ("get_by_coid", ("cli-1",)) in sdk.calls
        assert snap.status is OrderStatus.FILLED
        assert snap.client_order_id == "cli-1"

    @pytest.mark.asyncio
    async def test_fetch_missing_order_is_not_found(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="ghost")
        assert snap.status is OrderStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_fetch_requires_an_id(self) -> None:
        gw = _gateway(_FakeSdk())
        with pytest.raises(ValueError, match="either"):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"))

    @pytest.mark.asyncio
    async def test_cancel_reports_post_cancel_state(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row(status="CANCELED", cumFillSize="0", cumFillValue="")]}]
        gw = _gateway(sdk)

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

        assert ("cancel", "", "cli-1") in sdk.calls
        assert snap.status is OrderStatus.CANCELLED


# leverage


class TestSetLeverage:
    @pytest.mark.asyncio
    async def test_accepted(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2)
        assert result.accepted == 2 and result.error is None
        assert ("leverage", "30000001", "2") in sdk.calls

    @pytest.mark.asyncio
    async def test_idempotent_noop_is_success(self) -> None:
        sdk = _FakeSdk()
        sdk.leverage_error = ValueError("leverage already at this value")
        gw = _gateway(sdk)
        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2)
        assert result.accepted == 2

    @pytest.mark.asyncio
    async def test_rejection_fails_setup(self) -> None:
        sdk = _FakeSdk()
        sdk.leverage_error = ValueError("leverage exceeds risk tier")
        gw = _gateway(sdk)
        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=100)
        assert result.accepted == 0 and result.error is not None


# funding


class TestFunding:
    @pytest.mark.asyncio
    async def test_sums_settle_funding_rows_across_pages(self) -> None:
        sdk = _FakeSdk()
        sdk.funding_pages = [
            {
                "data": {
                    "dataList": [
                        {"type": "SETTLE_FUNDING_FEE", "deltaAmount": "0.5"},
                        {"type": "TRADE", "deltaAmount": "9"},  # non-funding ignored
                    ],
                    "nextPageOffsetData": "p2",
                }
            },
            {
                "data": {
                    "dataList": [{"type": "SETTLE_FUNDING_FEE", "deltaAmount": "-0.2"}],
                    "nextPageOffsetData": "",
                }
            },
        ]
        gw = _gateway(sdk)

        total = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ex-1",
            position_opened_at=datetime(2026, 7, 27, tzinfo=UTC),
        )

        assert total == Money(Decimal("0.3"))
        assert [c for c in sdk.calls if c[0] == "pos_tx"] == [("pos_tx", ""), ("pos_tx", "p2")]

    @pytest.mark.asyncio
    async def test_no_opened_at_returns_zero_not_unbounded_sum(self) -> None:
        gw = _gateway(_FakeSdk())
        total = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"), since_exchange_order_id="ex-1", position_opened_at=None
        )
        assert total == Money.zero()


# fees


class TestOrderFees:
    @pytest.mark.asyncio
    async def test_fees_from_order_row(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)
        fees = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert fees == Money(Decimal("0.06"))

    @pytest.mark.asyncio
    async def test_unknown_order_returns_none(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        fees = await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id="ghost")
        assert fees is None

    @pytest.mark.asyncio
    async def test_blank_client_id_returns_none(self) -> None:
        gw = _gateway(_FakeSdk())
        assert await gw.fetch_order_fees(symbol=Symbol("BTCUSDT"), client_order_id=" ") is None


# positions / balance


class TestPositionsAndBalance:
    @pytest.mark.asyncio
    async def test_positions_translate_and_skip_flat(self) -> None:
        sdk = _FakeSdk()
        sdk.positions_response = {
            "data": {
                "positionList": [
                    {"contractName": "BTCUSDC", "openSize": "0.5", "avgEntryPrice": "63000", "leverage": "2"},
                    {"contractName": "SOLUSDC", "openSize": "0", "avgEntryPrice": "150"},
                    {"contractName": "ETHUSDC", "openSize": "1.5", "side": "SHORT", "avgEntryPrice": "2500"},
                ]
            }
        }
        gw = _gateway(sdk)

        positions = await gw.fetch_positions()

        assert len(positions) == 2
        btc = next(p for p in positions if p.symbol == Symbol("BTCUSDT"))
        assert btc.quantity == Quantity(Decimal("0.5"))
        eth = next(p for p in positions if p.symbol == Symbol("ETHUSDT"))
        assert eth.quantity == Quantity(Decimal("-1.5"))  # SHORT side flips sign

    @pytest.mark.asyncio
    async def test_balance_from_collateral_list(self) -> None:
        sdk = _FakeSdk()
        sdk.asset_response = {
            "data": {
                "collateralAssetModelList": [
                    {"totalEquity": "120.5", "availableAmount": "100", "totalPositionMargin": "20.5"}
                ]
            }
        }
        gw = _gateway(sdk)

        balance = await gw.fetch_balance()

        assert balance.total_equity == Money(Decimal("120.5"))
        assert balance.free_margin == Money(Decimal("100"))
        assert balance.used_margin == Money(Decimal("20.5"))


# translation unit coverage


class TestTranslation:
    def test_status_tolerance(self) -> None:
        f = translate_order_status
        assert f("FILLED", cum_fill=Decimal(2), size=Decimal(2)) is OrderStatus.FILLED
        assert f("PARTIALLY_FILLED", cum_fill=Decimal(1), size=Decimal(2)) is OrderStatus.PARTIALLY_FILLED
        assert f("CANCELED", cum_fill=Decimal(0), size=Decimal(2)) is OrderStatus.CANCELLED
        assert f("CANCELLED", cum_fill=Decimal(1), size=Decimal(2)) is OrderStatus.CANCELLED
        assert f("REJECTED", cum_fill=Decimal(0), size=Decimal(2)) is OrderStatus.REJECTED
        assert f("EXPIRED", cum_fill=Decimal(0), size=Decimal(2)) is OrderStatus.REJECTED
        assert f("OPEN", cum_fill=Decimal(0), size=Decimal(2)) is OrderStatus.OPEN
        assert f("OPEN", cum_fill=Decimal(1), size=Decimal(2)) is OrderStatus.PARTIALLY_FILLED
        # Unknown spellings fall back to fill arithmetic.
        assert f("WEIRD_NEW_STATE", cum_fill=Decimal(2), size=Decimal(2)) is OrderStatus.FILLED
        assert f("WEIRD_NEW_STATE", cum_fill=Decimal(1), size=Decimal(2)) is OrderStatus.PARTIALLY_FILLED
        assert f("WEIRD_NEW_STATE", cum_fill=Decimal(0), size=Decimal(2)) is OrderStatus.OPEN
        assert f(None, cum_fill=Decimal(0), size=Decimal(0)) is OrderStatus.OPEN

    def test_funding_sum_ignores_other_types_and_tolerates_junk(self) -> None:
        rows = [
            {"type": "SETTLE_FUNDING_FEE", "deltaAmount": "1.5"},
            {"type": "SETTLE_FUNDING_FEE", "amount": "-0.5"},  # fallback field
            {"type": "TRADE", "deltaAmount": "99"},
            "junk",
            {"type": "SETTLE_FUNDING_FEE", "deltaAmount": ""},
        ]
        assert sum_funding_rows(rows) == Decimal("1.0")  # type: ignore[arg-type]

    def test_account_asset_fallback_paths(self) -> None:
        # Account-level totals win over collateral rows when present.
        b = translate_account_asset({"account": {"totalEquity": "50", "availableAmount": "40"}})
        assert b.total_equity == Money(Decimal("50"))
        assert b.free_margin == Money(Decimal("40"))
        # Empty payload -> zeros, not a crash.
        b0 = translate_account_asset({})
        assert b0.total_equity == Money(Decimal(0))

    def test_position_rows_tolerate_junk(self) -> None:
        rows = translate_position_rows([{"openSize": "1"}, "junk", {"contractName": "BTCUSDC", "openSize": ""}])  # type: ignore[list-item]
        assert rows == []


# LIMIT orders / TIF mapping


class TestLimitOrders:
    @pytest.mark.asyncio
    async def test_post_only_limit_maps_to_post_only_tif(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row(status="OPEN", cumFillSize="0", cumFillValue="")]}]
        gw = _gateway(sdk)

        result = await gw.place_order(
            _request(
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("60000")),
                post_only=True,
            )
        )

        create_call = next(c for c in sdk.calls if c[0] == "create")
        assert create_call[1].time_in_force == "POST_ONLY"
        assert create_call[1].price == "60000"
        assert create_call[1].type.value == "LIMIT"
        # Resting limit at deadline stays OPEN - not a failure.
        assert result.status is OrderStatus.OPEN

    @pytest.mark.asyncio
    async def test_ioc_limit_maps_to_ioc(self) -> None:
        from bot.application.dto.order import OrderTimeInForce

        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        await gw.place_order(
            _request(
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("60000")),
                time_in_force=OrderTimeInForce.IOC,
            )
        )
        create_call = next(c for c in sdk.calls if c[0] == "create")
        assert create_call[1].time_in_force == "IMMEDIATE_OR_CANCEL"

    @pytest.mark.asyncio
    async def test_plain_limit_defaults_to_gtc(self) -> None:
        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        await gw.place_order(_request(order_type=OrderType.LIMIT, limit_price=Price(Decimal("60000"))))
        create_call = next(c for c in sdk.calls if c[0] == "create")
        assert create_call[1].time_in_force == "GOOD_TIL_CANCEL"

    @pytest.mark.asyncio
    async def test_ioc_cancelled_with_fills_is_a_place_time_partial(self) -> None:
        """EdgeX keeps the venue's own word for an IOC that took part of its size - CANCELLED with a
        fill quantity.
        """
        from bot.application.dto.order import OrderTimeInForce

        sdk = _FakeSdk()
        sdk.order_responses = [
            {"data": [_order_row(status="CANCELED", size="2", cumFillSize="0.8", cumFillValue="120")]}
        ]
        gw = _gateway(sdk)

        result = await gw.place_order(
            _request(
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("60000")),
                time_in_force=OrderTimeInForce.IOC,
            )
        )

        assert result.status is OrderStatus.PARTIALLY_FILLED
        assert result.filled_quantity == Quantity(Decimal("0.8"))
        assert result.fill_price == Price(Decimal("150"))

    @pytest.mark.asyncio
    async def test_ioc_cancelled_unfilled_stays_cancelled(self) -> None:
        """Nothing filled inside the cap: a clean refusal the use case journals as
        `entry_price_cap_unfilled`, not a venue rejection.
        """
        from bot.application.dto.order import OrderTimeInForce

        sdk = _FakeSdk()
        sdk.order_responses = [{"data": [_order_row(status="CANCELED", size="2", cumFillSize="0", cumFillValue="")]}]
        gw = _gateway(sdk)

        result = await gw.place_order(
            _request(
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("60000")),
                time_in_force=OrderTimeInForce.IOC,
            )
        )

        assert result.status is OrderStatus.CANCELLED
        assert result.filled_quantity == Quantity(Decimal(0))

    @pytest.mark.asyncio
    async def test_a_resting_limit_cancelled_with_fills_keeps_the_venue_word(self) -> None:
        """The place-time reading is for immediate orders only: a GTC limit cancelled after partial
        fills is observed later by the reconciler, which wants the venue's own vocabulary.
        """
        sdk = _FakeSdk()
        sdk.order_responses = [
            {"data": [_order_row(status="CANCELED", size="2", cumFillSize="0.8", cumFillValue="120")]}
        ]
        gw = _gateway(sdk)

        result = await gw.place_order(_request(order_type=OrderType.LIMIT, limit_price=Price(Decimal("60000"))))

        assert result.status is OrderStatus.CANCELLED


# transport vs business errors


class TestTransportErrors:
    @pytest.mark.asyncio
    async def test_create_transport_error_propagates(self) -> None:
        import aiohttp

        sdk = _FakeSdk()
        sdk.create_error = aiohttp.ClientConnectionError("boom")
        gw = _gateway(sdk)
        with pytest.raises(aiohttp.ClientConnectionError):
            await gw.place_order(_request())

    @pytest.mark.asyncio
    async def test_fetch_transport_error_propagates(self) -> None:
        import aiohttp

        sdk = _FakeSdk()

        async def _raise(ids: Any) -> dict[str, Any]:
            raise aiohttp.ClientConnectionError("net down")

        sdk.order.get_orders_by_client_order_id = _raise  # type: ignore[method-assign]
        gw = _gateway(sdk)
        with pytest.raises(aiohttp.ClientConnectionError):
            await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

    @pytest.mark.asyncio
    async def test_fetch_business_error_maps_to_not_found(self) -> None:
        sdk = _FakeSdk()

        async def _raise(ids: Any) -> dict[str, Any]:
            raise ValueError("edgex code=ORDER_NOT_EXIST")

        sdk.order.get_orders_by_client_order_id = _raise  # type: ignore[method-assign]
        gw = _gateway(sdk)
        snap = await gw.fetch_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert snap.status is OrderStatus.NOT_FOUND

    @pytest.mark.asyncio
    async def test_leverage_transport_error_propagates(self) -> None:
        import aiohttp

        sdk = _FakeSdk()
        sdk.leverage_error = aiohttp.ClientConnectionError("net down")
        gw = _gateway(sdk)
        with pytest.raises(aiohttp.ClientConnectionError):
            await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2)

    @pytest.mark.asyncio
    async def test_cancel_business_error_is_nonfatal_then_fetch(self) -> None:
        sdk = _FakeSdk()

        async def _raise(params: Any) -> dict[str, Any]:
            raise ValueError("edgex code=ORDER_ALREADY_FINISHED")

        sdk.cancel_order = _raise  # type: ignore[method-assign]
        sdk.order_responses = [{"data": [_order_row()]}]
        gw = _gateway(sdk)

        snap = await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")
        assert snap.status is OrderStatus.FILLED  # filled-before-cancel surfaced

    @pytest.mark.asyncio
    async def test_cancel_requires_an_id(self) -> None:
        gw = _gateway(_FakeSdk())
        with pytest.raises(ValueError, match="either"):
            await gw.cancel_order(symbol=Symbol("BTCUSDT"))


# lifecycle / metadata edge cases


class TestLifecycleAndMetadata:
    @pytest.mark.asyncio
    async def test_preload_and_close(self) -> None:
        sdk = _FakeSdk()
        gw = _gateway(sdk)
        await gw.preload_markets()
        assert ("metadata",) in sdk.calls
        # Second call is a cache hit - no extra metadata trip.
        await gw.preload_markets()
        assert sum(1 for c in sdk.calls if c[0] == "metadata") == 1
        await gw.close()
        assert sdk.closed is True
        assert gw.exchange.name == "edgex"

    @pytest.mark.asyncio
    async def test_empty_metadata_raises(self) -> None:
        sdk = _FakeSdk()

        async def _empty() -> dict[str, Any]:
            return {"data": {"contractList": ["junk", {"contractName": "", "contractId": ""}]}}

        sdk.get_metadata = _empty  # type: ignore[method-assign]
        gw = _gateway(sdk)
        with pytest.raises(RuntimeError, match="no contracts"):
            await gw.preload_markets()

    @pytest.mark.asyncio
    async def test_quote_empty_data_raises(self) -> None:
        sdk = _FakeSdk()

        async def _empty(params: Any) -> dict[str, Any]:
            return {"data": []}

        sdk.quote.get_order_book_depth = _empty  # type: ignore[method-assign]
        gw = _gateway(sdk)
        with pytest.raises(ValueError, match="depth empty"):
            await gw.get_quote(Symbol("BTCUSDT"))

    @pytest.mark.asyncio
    async def test_set_leverage_unknown_symbol_fails_clean(self) -> None:
        gw = _gateway(_FakeSdk())
        result = await gw.set_leverage(symbol=Symbol("NOPEUSDT"), leverage=2)
        assert result.accepted == 0 and "no contract" in (result.error or "")

    @pytest.mark.asyncio
    async def test_isolated_margin_mode_flows_and_rejection_fails_setup(self) -> None:
        calls: list[Any] = []

        sdk = _FakeSdk()

        async def _set_margin(params: Any) -> dict[str, Any]:
            calls.append(params)
            if len(calls) > 1:
                raise ValueError("margin mode switch rejected: open orders")
            return {"code": "SUCCESS"}

        sdk.set_margin_mode = _set_margin  # type: ignore[attr-defined]
        gw = _gateway(sdk)

        ok = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2, margin_mode="isolated")
        assert ok.accepted == 2 and calls[0].margin_mode == "ISOLATED"

        bad = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2, margin_mode="isolated")
        assert bad.accepted == 0 and "set_margin_mode failed" in (bad.error or "")

    @pytest.mark.asyncio
    async def test_positions_and_funding_tolerate_list_shaped_data(self) -> None:
        sdk = _FakeSdk()
        sdk.positions_response = {"data": [{"contractName": "BTCUSDC", "openSize": "0.1", "avgEntryPrice": "60000"}]}
        sdk.funding_pages = [{"data": [{"type": "SETTLE_FUNDING_FEE", "deltaAmount": "0.7"}]}]
        sdk.asset_response = {"data": None}
        gw = _gateway(sdk)

        positions = await gw.fetch_positions()
        assert len(positions) == 1

        total = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ex-1",
            position_opened_at=datetime(2026, 7, 27, tzinfo=UTC),
        )
        assert total == Money(Decimal("0.7"))

        balance = await gw.fetch_balance()
        assert balance.total_equity == Money(Decimal(0))

    @pytest.mark.asyncio
    async def test_positions_unexpected_data_shape_is_empty(self) -> None:
        sdk = _FakeSdk()
        sdk.positions_response = {"data": "oops"}
        gw = _gateway(sdk)
        assert await gw.fetch_positions() == []


class TestOrderIdExtraction:
    def test_shapes(self) -> None:
        from bot.infrastructure.exchanges.edgex.gateway import _extract_order_id

        assert _extract_order_id({"data": {"orderId": 123}}) == "123"
        assert _extract_order_id({"data": {"id": "abc"}}) == "abc"
        assert _extract_order_id({"data": "raw-id"}) == "raw-id"
        assert _extract_order_id({"data": {}}) is None
        assert _extract_order_id("junk") is None


class TestBuilders:
    def test_module_constants(self) -> None:
        from bot.infrastructure.exchanges.edgex import builders

        assert builders.EDGEX_MAINNET_BASE_URL.startswith("https://edgex-prod-v2")
        assert builders.EDGEX_TESTNET_BASE_URL.startswith("https://edgex-testnet")
        assert callable(builders.build_edgex_gateway)


class TestRemainingBranches:
    @pytest.mark.asyncio
    async def test_cancel_transport_error_propagates(self) -> None:
        import aiohttp

        sdk = _FakeSdk()

        async def _raise(params: Any) -> dict[str, Any]:
            raise aiohttp.ClientConnectionError("net down")

        sdk.cancel_order = _raise  # type: ignore[method-assign]
        gw = _gateway(sdk)
        with pytest.raises(aiohttp.ClientConnectionError):
            await gw.cancel_order(symbol=Symbol("BTCUSDT"), client_order_id="cli-1")

    @pytest.mark.asyncio
    async def test_isolated_margin_transport_error_propagates(self) -> None:
        import aiohttp

        sdk = _FakeSdk()

        async def _raise(params: Any) -> dict[str, Any]:
            raise aiohttp.ClientConnectionError("net down")

        sdk.set_margin_mode = _raise  # type: ignore[attr-defined]
        gw = _gateway(sdk)
        with pytest.raises(aiohttp.ClientConnectionError):
            await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2, margin_mode="isolated")

    @pytest.mark.asyncio
    async def test_isolated_margin_idempotent_noop_is_success(self) -> None:
        sdk = _FakeSdk()

        async def _noop(params: Any) -> dict[str, Any]:
            raise ValueError("margin mode already ISOLATED")

        sdk.set_margin_mode = _noop  # type: ignore[attr-defined]
        gw = _gateway(sdk)
        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=2, margin_mode="isolated")
        assert result.accepted == 2

    def test_dec_edge_cases(self) -> None:
        from bot.infrastructure.exchanges.edgex.translation import dec

        assert dec("  ") is None
        assert dec("not-a-number") is None
        assert dec("not-a-number", Decimal(0)) == Decimal(0)
        assert dec(5) == Decimal(5)

    def test_order_row_explicit_avg_price_and_fallback_filled_at(self) -> None:
        from bot.infrastructure.exchanges.edgex.translation import translate_order_row

        snap = translate_order_row(
            _order_row(avgFillPrice="151.5", updatedTime=""),
            symbol=Symbol("BTCUSDT"),
        )
        assert snap.fill_price == Price(Decimal("151.5"))
        assert snap.filled_at is not None  # fallback to now() when ts blank

    def test_depth_translation_rejects_bad_books(self) -> None:
        from bot.infrastructure.exchanges.edgex.translation import translate_depth_row

        with pytest.raises(ValueError, match="empty side"):
            translate_depth_row({"bids": [], "asks": [{"price": "1", "size": "1"}]}, symbol=Symbol("BTCUSDT"))
        with pytest.raises(ValueError, match="non-numeric"):
            translate_depth_row(
                {"bids": [{"price": "x", "size": "1"}], "asks": [{"price": "1", "size": "1"}]},
                symbol=Symbol("BTCUSDT"),
            )

    @pytest.mark.asyncio
    async def test_funding_pagination_caps_at_40_pages(self) -> None:
        # A venue that never empties nextPageOffsetData must not loop forever -
        # the 40-page cap bounds the sync (runaway backstop).
        sdk = _FakeSdk()
        sdk.funding_pages = [
            {
                "data": {
                    "dataList": [{"type": "SETTLE_FUNDING_FEE", "deltaAmount": "0.01"}],
                    "nextPageOffsetData": f"p{i}",
                }
            }
            for i in range(45)
        ]
        gw = _gateway(sdk)

        total = await gw.get_funding_payment_since(
            symbol=Symbol("BTCUSDT"),
            since_exchange_order_id="ex-1",
            position_opened_at=datetime(2026, 7, 27, tzinfo=UTC),
        )

        assert total == Money(Decimal("0.40"))  # exactly 40 pages consumed
        assert sum(1 for c in sdk.calls if c[0] == "pos_tx") == 40


class TestPriceAndSizeGrids:
    """edgeX rejects anything off its tick/step grid outright."""

    def test_buy_price_rounds_down_and_sell_rounds_up(self) -> None:
        from bot.infrastructure.exchanges.edgex.gateway import _to_tick

        # The correction must always make an order less aggressive: a buy never
        # creeps up into the spread, a sell never creeps down.
        assert _to_tick(Decimal("0.07405"), Decimal("0.0001"), side_is_buy=True) == Decimal("0.074")
        assert _to_tick(Decimal("0.07405"), Decimal("0.0001"), side_is_buy=False) == Decimal("0.0741")

    def test_on_grid_price_is_left_alone(self) -> None:
        from bot.infrastructure.exchanges.edgex.gateway import _to_tick

        assert _to_tick(Decimal("0.0740"), Decimal("0.0001"), side_is_buy=True) == Decimal("0.074")

    def test_size_rounds_down_so_we_never_buy_more_than_asked(self) -> None:
        from bot.infrastructure.exchanges.edgex.gateway import _to_step

        assert _to_step(Decimal("30.7"), Decimal("1")) == Decimal("30")
        assert _to_step(Decimal("0.0037"), Decimal("0.001")) == Decimal("0.003")


class TestPositionRowEnrichment:
    """Position rows name the market by ID and omit the entry price."""

    def _gateway(self):
        gw = EdgexGateway(_FakeSdk())
        gw._contract_names_by_id = {"30000081": "LABUSDC"}
        return gw

    def test_contract_id_is_resolved_to_a_name(self) -> None:
        row = self._gateway()._enrich_position_row({"contractId": "30000081", "openSize": "34", "openValue": "5.032"})

        assert row["contractName"] == "LABUSDC"

    def test_entry_price_is_derived_from_notional_over_size(self) -> None:
        # The venue sends neither avgEntryPrice nor markPrice, only the two
        # numbers the price is implied by.
        row = self._gateway()._enrich_position_row({"contractId": "30000081", "openSize": "34", "openValue": "5.032"})

        assert Decimal(row["avgEntryPrice"]) == Decimal("5.032") / Decimal("34")

    def test_short_position_yields_a_positive_entry_price(self) -> None:
        # Size and notional carry the same sign, so the quotient is positive
        # for either direction.
        row = self._gateway()._enrich_position_row(
            {"contractId": "30000081", "openSize": "-34", "openValue": "-5.032"}
        )

        assert Decimal(row["avgEntryPrice"]) > 0

    def test_a_venue_supplied_entry_price_is_not_overwritten(self) -> None:
        row = self._gateway()._enrich_position_row(
            {"contractId": "30000081", "openSize": "34", "openValue": "5.032", "avgEntryPrice": "0.15"}
        )

        assert row["avgEntryPrice"] == "0.15"

    def test_unknown_contract_id_leaves_the_row_nameless(self) -> None:
        row = self._gateway()._enrich_position_row({"contractId": "99999", "openSize": "1", "openValue": "1"})

        assert "contractName" not in row

    def test_a_non_dict_row_passes_through_untouched(self) -> None:
        # The venue's payload shape has drifted before; a stray scalar must not
        # take the whole position read down.
        assert self._gateway()._enrich_position_row("junk") == "junk"
