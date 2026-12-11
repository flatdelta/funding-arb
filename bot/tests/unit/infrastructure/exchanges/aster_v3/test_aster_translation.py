"""Uses hand-crafted Aster dicts matching actual response shapes that we confirmed via
smoke_aster_v3.py runs.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.dto.order import (
    OrderRequest,
    OrderStatus,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.aster_v3.aster_translation import (
    ASTER_EXCHANGE,
    aster_status_to_order_status,
    from_aster_symbol,
    order_request_to_aster_params,
    side_to_aster,
    to_aster_symbol,
    translate_aster_account_to_balance,
    translate_aster_book_ticker,
    translate_aster_order,
    translate_aster_position,
)


# Symbol conversion


class TestSymbolConversion:
    def test_to_aster_symbol_unwraps_value(self) -> None:
        # Aster uses same format as bot - just unwrap the value
        assert to_aster_symbol(Symbol("BTCUSDT")) == "BTCUSDT"
        assert to_aster_symbol(Symbol("ethusdt")) == "ETHUSDT"  # normalized

    def test_from_aster_symbol_wraps_value(self) -> None:
        assert from_aster_symbol("BTCUSDT") == Symbol("BTCUSDT")
        assert from_aster_symbol("ethusdt") == Symbol("ETHUSDT")


# Side mapping


class TestSideMapping:
    def test_long_to_buy(self) -> None:
        assert side_to_aster(Side.LONG) == "BUY"

    def test_short_to_sell(self) -> None:
        assert side_to_aster(Side.SHORT) == "SELL"


# Status mapping


class TestStatusMapping:
    @pytest.mark.parametrize(
        "aster_status,expected",
        [
            ("NEW", OrderStatus.OPEN),
            ("PARTIALLY_FILLED", OrderStatus.PARTIALLY_FILLED),
            ("FILLED", OrderStatus.FILLED),
            ("CANCELED", OrderStatus.CANCELLED),  # note single-L Aster spelling
            ("EXPIRED", OrderStatus.CANCELLED),  # IOC/FOK treated as cancelled
            ("REJECTED", OrderStatus.REJECTED),
        ],
    )
    def test_direct_mapping_when_no_fill(self, aster_status: str, expected: OrderStatus) -> None:
        result = aster_status_to_order_status(
            aster_status,
            filled=Decimal(0),
            amount=Decimal("1.0"),
        )
        assert result == expected

    def test_new_with_fill_promotes_to_partially_filled(self) -> None:
        # Race window: order was acked as NEW but a fill happened before we
        # queried.
        result = aster_status_to_order_status(
            "NEW",
            filled=Decimal("0.5"),
            amount=Decimal("1.0"),
        )
        assert result == OrderStatus.PARTIALLY_FILLED

    def test_empty_status_defaults_by_fill(self) -> None:
        # Defensive: some API responses may omit status field
        assert (
            aster_status_to_order_status(
                None,
                filled=Decimal(0),
                amount=Decimal("1.0"),
            )
            == OrderStatus.OPEN
        )
        assert (
            aster_status_to_order_status(
                "",
                filled=Decimal("0.3"),
                amount=Decimal("1.0"),
            )
            == OrderStatus.PARTIALLY_FILLED
        )

    def test_unknown_status_falls_back_to_open(self) -> None:
        # If Aster adds a new status we don't know about, default is OPEN
        # rather than crashing - reconciler sees UNKNOWN != terminal and
        # re-polls.
        assert (
            aster_status_to_order_status(
                "SOMETHING_NEW",
                filled=Decimal(0),
                amount=Decimal("1.0"),
            )
            == OrderStatus.OPEN
        )

    def test_case_insensitive(self) -> None:
        # Aster sends uppercase but we normalize just in case
        assert (
            aster_status_to_order_status(
                "filled",
                filled=Decimal("1.0"),
                amount=Decimal("1.0"),
            )
            == OrderStatus.FILLED
        )


# OrderRequest -> Aster params


class TestOrderRequestTranslation:
    def test_limit_order_includes_price_and_tif(self) -> None:
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000")),
        )
        params = order_request_to_aster_params(req)
        assert params["symbol"] == "BTCUSDT"
        assert params["side"] == "BUY"
        assert params["order_type"] == "LIMIT"
        assert params["quantity"] == "0.001"
        assert params["price"] == "50000"
        assert params["time_in_force"] == "GTC"

    def test_market_order_omits_price_and_tif(self) -> None:
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.SHORT,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.MARKET,
        )
        params = order_request_to_aster_params(req)
        assert params["side"] == "SELL"
        assert params["order_type"] == "MARKET"
        assert "price" not in params
        assert "time_in_force" not in params

    def test_quantity_uses_abs_for_short(self) -> None:
        # Quantity sign encodes direction on our side; Aster wants unsigned
        # quantity + separate side enum.
        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.001")),  # negative = short
            order_type=OrderType.MARKET,
        )
        params = order_request_to_aster_params(req)
        assert params["quantity"] == "0.001"  # unsigned
        assert params["side"] == "SELL"

    def test_post_only_limit_uses_gtx_time_in_force(self) -> None:
        """Post-only LIMIT orders translate to time_in_force=GTX."""
        from bot.application.dto.order import OrderTimeInForce

        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000")),
            post_only=True,
            time_in_force=OrderTimeInForce.GTC,  # explicit; should be overridden
        )
        params = order_request_to_aster_params(req)
        assert params["time_in_force"] == "GTX"

    def test_ioc_limit_passes_through(self) -> None:
        """Non-default time_in_force values pass through to Aster verbatim."""
        from bot.application.dto.order import OrderTimeInForce

        req = OrderRequest(
            symbol=Symbol("BTCUSDT"),
            exchange=ASTER_EXCHANGE,
            side=Side.LONG,
            quantity=Quantity(Decimal("0.001")),
            order_type=OrderType.LIMIT,
            limit_price=Price(Decimal("50000")),
            time_in_force=OrderTimeInForce.IOC,
        )
        params = order_request_to_aster_params(req)
        assert params["time_in_force"] == "IOC"


# Order response translation


class TestOrderResponseTranslation:
    def test_new_order_response(self) -> None:
        # Shape confirmed from actual smoke_aster_v3 run
        raw = {
            "orderId": 1073446796,
            "clientOrderId": "smoke-1776944455",
            "symbol": "BTCUSDT",
            "status": "NEW",
            "side": "BUY",
            "type": "LIMIT",
            "origQty": "0.001",
            "executedQty": "0",
            "avgPrice": "0.00000",
            "price": "38760",
            "timeInForce": "GTC",
            "updateTime": 1776944455123,
        }
        snap = translate_aster_order(raw)
        assert snap.exchange_order_id == "1073446796"
        assert snap.client_order_id == "smoke-1776944455"
        assert snap.symbol == Symbol("BTCUSDT")
        assert snap.exchange == ASTER_EXCHANGE
        assert snap.status == OrderStatus.OPEN
        assert snap.filled_quantity == Quantity(Decimal(0))
        assert snap.fill_price is None  # no fills yet
        assert snap.filled_at is None  # no fill timestamp
        assert snap.fees_paid == Money.zero()

    def test_filled_order(self) -> None:
        raw = {
            "orderId": 42,
            "clientOrderId": "test",
            "symbol": "BTCUSDT",
            "status": "FILLED",
            "origQty": "0.01",
            "executedQty": "0.01",
            "avgPrice": "77500.50",
            "price": "77500",
            "updateTime": 1776944455000,
        }
        snap = translate_aster_order(raw)
        assert snap.status == OrderStatus.FILLED
        assert snap.filled_quantity == Quantity(Decimal("0.01"))
        assert snap.fill_price == Price(Decimal("77500.50"))
        # filled_at should be set when filled > 0 and updateTime present
        assert snap.filled_at is not None
        assert snap.filled_at.tzinfo is UTC

    def test_cancelled_order_has_no_fill_price(self) -> None:
        raw = {
            "orderId": 100,
            "clientOrderId": "",
            "symbol": "BTCUSDT",
            "status": "CANCELED",
            "origQty": "0.01",
            "executedQty": "0",
            "avgPrice": "0.00000",
            "updateTime": 1776944455000,
        }
        snap = translate_aster_order(raw)
        assert snap.status == OrderStatus.CANCELLED
        assert snap.fill_price is None  # no fills
        assert snap.filled_at is None

    def test_partially_filled_has_fill_price(self) -> None:
        raw = {
            "orderId": 100,
            "symbol": "BTCUSDT",
            "status": "PARTIALLY_FILLED",
            "origQty": "0.01",
            "executedQty": "0.003",
            "avgPrice": "77500",
            "updateTime": 1776944455000,
        }
        snap = translate_aster_order(raw)
        assert snap.status == OrderStatus.PARTIALLY_FILLED
        assert snap.filled_quantity == Quantity(Decimal("0.003"))
        assert snap.fill_price == Price(Decimal("77500"))

    def test_fallback_client_order_id(self) -> None:
        # When Aster doesn't echo clientOrderId (rare but possible), caller can
        # pass the id they requested as fallback
        raw = {
            "orderId": 1,
            "symbol": "BTCUSDT",
            "status": "NEW",
            "origQty": "1",
            "executedQty": "0",
            "avgPrice": "0",
        }
        snap = translate_aster_order(
            raw,
            fallback_client_order_id="my-local-id-123",
        )
        assert snap.client_order_id == "my-local-id-123"


# Position translation


class TestPositionTranslation:
    def test_long_position(self) -> None:
        raw = {
            "symbol": "BTCUSDT",
            "positionAmt": "0.010",  # positive = long
            "entryPrice": "70000",
            "markPrice": "77500",
            "unrealizedProfit": "75.0",
            "leverage": "20",
        }
        pos = translate_aster_position(raw)
        assert pos.exchange == ASTER_EXCHANGE
        assert pos.symbol == Symbol("BTCUSDT")
        assert pos.quantity == Quantity(Decimal("0.010"))
        assert pos.quantity.is_long
        assert pos.entry_price == Price(Decimal("70000"))
        assert pos.mark_price == Price(Decimal("77500"))
        assert pos.unrealized_pnl == Money(Decimal("75.0"))
        assert pos.leverage == Decimal(20)

    def test_short_position_preserves_sign(self) -> None:
        # Aster sends negative positionAmt for short - we preserve that sign
        # directly in Quantity.
        raw = {
            "symbol": "ETHUSDT",
            "positionAmt": "-5",  # negative = short
            "entryPrice": "4000",
            "markPrice": "3950",
            "unrealizedProfit": "250.0",  # short gains when price drops
            "leverage": "10",
        }
        pos = translate_aster_position(raw)
        assert pos.quantity == Quantity(Decimal("-5"))
        assert pos.quantity.is_short

    def test_flat_position_raises_clear_error(self) -> None:
        # Fetch should filter flat positions; if one slips through,
        # entry_price=0 would crash Price VO.
        raw = {
            "symbol": "BTCUSDT",
            "positionAmt": "0",
            "entryPrice": "0.0",
            "markPrice": "77500",
            "unrealizedProfit": "0",
            "leverage": "20",
        }
        with pytest.raises(ValueError, match="non-positive entryPrice"):
            translate_aster_position(raw)

    def test_missing_mark_price_is_none(self) -> None:
        raw = {
            "symbol": "BTCUSDT",
            "positionAmt": "0.01",
            "entryPrice": "70000",
            "markPrice": "0",  # exchange couldn't compute
            "unrealizedProfit": "0",
            "leverage": "20",
        }
        pos = translate_aster_position(raw)
        assert pos.mark_price is None


# Balance translation


class TestBalanceTranslation:
    def test_typical_account_info(self) -> None:
        # Shape from /fapi/v3/account response
        raw = {
            "feeTier": 0,
            "canTrade": True,
            "totalWalletBalance": "5000.00",
            "totalUnrealizedProfit": "12.34",
            "totalMarginBalance": "5012.34",
            "totalInitialMargin": "1200.00",
            "totalMaintMargin": "600.00",
            "availableBalance": "3812.34",
            "maxWithdrawAmount": "3812.34",
        }
        bal = translate_aster_account_to_balance(raw)
        assert bal.exchange == ASTER_EXCHANGE
        assert bal.total_equity == Money(Decimal("5012.34"))
        assert bal.used_margin == Money(Decimal("1200.00"))
        assert bal.free_margin == Money(Decimal("3812.34"))
        # margin_ratio = 1200 / 5012.34 ~ 0.2394
        assert Decimal("0.23") < bal.margin_ratio < Decimal("0.25")

    def test_empty_account(self) -> None:
        # Fresh account with no positions - all zero margins
        raw = {
            "totalMarginBalance": "1000.00",
            "totalInitialMargin": "0.00",
            "availableBalance": "1000.00",
        }
        bal = translate_aster_account_to_balance(raw)
        assert bal.total_equity == Money(Decimal("1000"))
        assert bal.used_margin == Money.zero()
        assert bal.free_margin == Money(Decimal("1000"))
        assert bal.margin_ratio == Decimal(0)


# BookTicker translation


class TestBookTickerTranslation:
    def test_typical_ticker(self) -> None:
        raw = {
            "symbol": "BTCUSDT",
            "bidPrice": "77419.4",
            "bidQty": "2.5",
            "askPrice": "77419.5",
            "askQty": "1.8",
            "time": 1776944455123,
        }
        quote = translate_aster_book_ticker(raw)
        assert quote.symbol == Symbol("BTCUSDT")
        assert quote.exchange == ASTER_EXCHANGE
        assert quote.bid == Price(Decimal("77419.4"))
        assert quote.ask == Price(Decimal("77419.5"))
        assert quote.bid_quantity == Quantity(Decimal("2.5"))
        assert quote.ask_quantity == Quantity(Decimal("1.8"))
        assert quote.timestamp.tzinfo is UTC

    def test_zero_bid_raises_clear_error(self) -> None:
        # Empty orderbook - common on testnet.
        raw = {
            "symbol": "BTCUSDT",
            "bidPrice": "0",
            "bidQty": "0",
            "askPrice": "77500",
            "askQty": "1",
            "time": 1776944455123,
        }
        with pytest.raises(ValueError, match="non-positive bid/ask"):
            translate_aster_book_ticker(raw)

    def test_observed_at_override(self) -> None:
        raw = {
            "symbol": "BTCUSDT",
            "bidPrice": "100",
            "bidQty": "1",
            "askPrice": "101",
            "askQty": "1",
            "time": 1776944455123,
        }
        # Aster's `time` takes priority for timestamp; observed_at is the
        # fallback/now value.
        fixed_now = datetime(2026, 1, 1, tzinfo=UTC)
        quote = translate_aster_book_ticker(raw, observed_at=fixed_now)
        assert quote.timestamp.year == 2026


class TestAsterMaintenanceMargin:
    """Aster reports its own liquidation line (`totalMaintMargin`)."""

    def test_maintenance_is_carried(self) -> None:
        raw = {
            "totalMarginBalance": "1542.30",
            "totalInitialMargin": "300.00",
            "availableBalance": "1242.30",
            "totalMaintMargin": "3.75",
        }
        bal = translate_aster_account_to_balance(raw)
        assert bal.maintenance_margin == Money(Decimal("3.75"))

    def test_absent_field_is_none_not_zero(self) -> None:
        bal = translate_aster_account_to_balance({"totalMarginBalance": "1.0"})
        assert bal.maintenance_margin is None
