"""Tests for CCXT <-> DTO translation layer (pure functions, no I/O)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.application.dto.order import OrderStatus
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.ccxt_translation import (
    ccxt_status_to_order_status,
    from_ccxt_symbol,
    params_for_existing_client_id,
    params_for_new_client_id,
    to_ccxt_symbol,
    translate_balance,
    translate_order,
    translate_position,
)


# Symbol conversion


class TestSymbolConversion:
    @pytest.mark.parametrize(
        "bot_sym, ccxt_sym",
        [
            ("BTCUSDT", "BTC/USDT:USDT"),
            ("ETHUSDT", "ETH/USDT:USDT"),
            ("1000PEPEUSDT", "1000PEPE/USDT:USDT"),
        ],
    )
    def test_to_ccxt_symbol(self, bot_sym, ccxt_sym) -> None:
        assert to_ccxt_symbol(bot_sym) == ccxt_sym

    @pytest.mark.parametrize(
        "ccxt_sym, bot_sym",
        [
            ("BTC/USDT:USDT", "BTCUSDT"),
            ("ETH/USDT", "ETHUSDT"),
            ("1000PEPE/USDT:USDT", "1000PEPEUSDT"),
        ],
    )
    def test_from_ccxt_symbol(self, ccxt_sym, bot_sym) -> None:
        assert from_ccxt_symbol(ccxt_sym) == bot_sym


# Client-order-id params


class TestClientOrderIdParams:
    @pytest.mark.parametrize(
        "exchange, input_id, expected_key, expected_value",
        [
            ("binance", "my-id-123", "newClientOrderId", "my-id-123"),
            ("BINANCE", "my-id-123", "newClientOrderId", "my-id-123"),
            ("aster", "my-id-123", "newClientOrderId", "my-id-123"),
            ("okx", "my-id-123", "clOrdId", "myid123"),
            (
                "okx",
                "8fc8e2c5-cdf8-4c13-9a07-45cbf6d9dbd6",  # pragma: allowlist secret
                "clOrdId",
                "8fc8e2c5cdf84c139a0745cbf6d9dbd6",  # pragma: allowlist secret
            ),
        ],
    )
    def test_params_for_new(self, exchange, input_id, expected_key, expected_value) -> None:
        params = params_for_new_client_id(exchange, input_id)
        assert params == {expected_key: expected_value}

    @pytest.mark.parametrize(
        "exchange, input_id, expected_key, expected_value",
        [
            ("binance", "my-id-123", "origClientOrderId", "my-id-123"),
            ("aster", "my-id-123", "origClientOrderId", "my-id-123"),
            ("okx", "my-id-123", "clOrdId", "myid123"),
            (
                "okx",
                "8fc8e2c5-cdf8-4c13-9a07-45cbf6d9dbd6",  # pragma: allowlist secret
                "clOrdId",
                "8fc8e2c5cdf84c139a0745cbf6d9dbd6",  # pragma: allowlist secret
            ),
        ],
    )
    def test_params_for_existing(self, exchange, input_id, expected_key, expected_value) -> None:
        params = params_for_existing_client_id(exchange, input_id)
        assert params == {expected_key: expected_value}


# Status mapping


class TestStatusMapping:
    @pytest.mark.parametrize(
        "ccxt_status, filled, amount, expected",
        [
            ("open", Decimal(0), Decimal(1), OrderStatus.OPEN),
            ("open", Decimal("0.5"), Decimal(1), OrderStatus.PARTIALLY_FILLED),
            ("closed", Decimal(1), Decimal(1), OrderStatus.FILLED),
            ("closed", Decimal("0.5"), Decimal(1), OrderStatus.PARTIALLY_FILLED),
            ("closed", Decimal(0), Decimal(1), OrderStatus.CANCELLED),
            ("canceled", Decimal(0), Decimal(1), OrderStatus.CANCELLED),
            ("cancelled", Decimal(0), Decimal(1), OrderStatus.CANCELLED),
            ("rejected", Decimal(0), Decimal(1), OrderStatus.REJECTED),
            ("expired", Decimal(0), Decimal(1), OrderStatus.CANCELLED),
            # Case-insensitive
            ("CLOSED", Decimal(1), Decimal(1), OrderStatus.FILLED),
            # Unknown status -> OPEN (most conservative)
            ("weird-new-status", Decimal(0), Decimal(1), OrderStatus.OPEN),
        ],
    )
    def test_status_mapping(self, ccxt_status, filled, amount, expected) -> None:
        assert ccxt_status_to_order_status(ccxt_status, filled=filled, amount=amount) is expected

    def test_none_status_with_no_fill_is_open(self) -> None:
        assert ccxt_status_to_order_status(None, filled=Decimal(0), amount=Decimal(1)) is OrderStatus.OPEN

    def test_none_status_with_partial_fill_is_partial(self) -> None:
        assert (
            ccxt_status_to_order_status(None, filled=Decimal("0.3"), amount=Decimal(1)) is OrderStatus.PARTIALLY_FILLED
        )


# translate_order


class TestTranslateOrder:
    def test_filled_order(self) -> None:
        ccxt_order = {
            "id": "ex-12345",
            "clientOrderId": "cli-abc",
            "symbol": "BTC/USDT:USDT",
            "status": "closed",
            "amount": 0.1,
            "filled": 0.1,
            "average": 60000.5,
            "price": 60000,
            "timestamp": 1745336400000,  # ms
            "lastUpdateTimestamp": 1745336400000,
            "fee": {"cost": 3.0, "currency": "USDT"},
        }
        snap = translate_order(ccxt_order, exchange=Exchange("binance"))
        assert snap.client_order_id == "cli-abc"
        assert snap.exchange_order_id == "ex-12345"
        assert snap.status is OrderStatus.FILLED
        assert snap.fill_price is not None
        assert snap.fill_price.value == Decimal("60000.5")  # 'average' preferred
        assert snap.filled_quantity.value == Decimal("0.1")
        assert snap.fees_paid.amount == Decimal("3.0")
        assert snap.filled_at is not None

    def test_list_shaped_info_tolerated(self) -> None:
        ccxt_order = {
            "id": "836654999332750848",
            "clientOrderId": None,
            "symbol": "DOGE/USDT:USDT",
            "status": "open",
            "amount": 1.0,
            "filled": 0.0,
            "info": ["836654999332750848"],
        }
        snap = translate_order(ccxt_order, exchange=Exchange("mexc"))
        assert snap.exchange_order_id == "836654999332750848"
        assert snap.reason is None

    def test_open_order_with_no_fill(self) -> None:
        ccxt_order = {
            "id": "ex-1",
            "clientOrderId": "cli-1",
            "symbol": "BTC/USDT:USDT",
            "status": "open",
            "amount": 0.1,
            "filled": 0,
            "timestamp": 1745336400000,
        }
        snap = translate_order(ccxt_order, exchange=Exchange("binance"))
        assert snap.status is OrderStatus.OPEN
        assert snap.fill_price is None
        assert snap.filled_quantity.value == Decimal(0)
        assert snap.fees_paid.amount == Decimal(0)
        assert snap.filled_at is None

    def test_missing_client_order_id_uses_fallback(self) -> None:
        ccxt_order = {
            "id": "ex-1",
            "clientOrderId": None,
            "symbol": "BTC/USDT:USDT",
            "status": "open",
            "amount": 0.1,
            "filled": 0,
        }
        snap = translate_order(ccxt_order, exchange=Exchange("binance"), fallback_client_order_id="fb-1")
        assert snap.client_order_id == "fb-1"

    def test_partial_fill_uses_average_price(self) -> None:
        ccxt_order = {
            "id": "ex-2",
            "clientOrderId": "cli-2",
            "symbol": "ETH/USDT:USDT",
            "status": "open",
            "amount": 1.0,
            "filled": 0.3,
            "average": 2500.123,
            "price": 2500,  # limit price, ignored since average exists
            "timestamp": 1745336400000,
        }
        snap = translate_order(ccxt_order, exchange=Exchange("okx"))
        assert snap.status is OrderStatus.PARTIALLY_FILLED
        assert snap.fill_price is not None
        assert snap.fill_price.value == Decimal("2500.123")

    def test_fees_list_summed(self) -> None:
        ccxt_order = {
            "id": "ex-3",
            "clientOrderId": "cli-3",
            "symbol": "BTC/USDT:USDT",
            "status": "closed",
            "amount": 0.1,
            "filled": 0.1,
            "average": 60000,
            "fees": [
                {"cost": 1.5, "currency": "USDT"},
                {"cost": 0.5, "currency": "USDT"},
            ],
        }
        snap = translate_order(ccxt_order, exchange=Exchange("binance"))
        assert snap.fees_paid.amount == Decimal("2.0")

    def test_mirrored_fee_and_fees_counted_once(self) -> None:
        ccxt_order = {
            "id": "ex-4",
            "clientOrderId": "cli-4",
            "symbol": "ACE/USDT:USDT",
            "status": "closed",
            "amount": 1940.8,
            "filled": 1940.8,
            "average": 0.154905,
            "fee": {"cost": 0.30064025, "currency": "USDT"},
            "fees": [{"cost": 0.30064025, "currency": "USDT"}],
        }
        snap = translate_order(ccxt_order, exchange=Exchange("bybit"))
        assert snap.fees_paid.amount == Decimal("0.30064025")

    def test_empty_fees_list_falls_back_to_fee_dict(self) -> None:
        ccxt_order = {
            "id": "ex-5",
            "clientOrderId": "cli-5",
            "symbol": "BTC/USDT:USDT",
            "status": "closed",
            "amount": 0.1,
            "filled": 0.1,
            "average": 60000,
            "fee": {"cost": 3.0, "currency": "USDT"},
            "fees": [],
        }
        snap = translate_order(ccxt_order, exchange=Exchange("binance"))
        assert snap.fees_paid.amount == Decimal("3.0")


# translate_position


class TestTranslatePosition:
    def test_long_position(self) -> None:
        ccxt_pos = {
            "symbol": "BTC/USDT:USDT",
            "side": "long",
            "contracts": 0.1,
            "entryPrice": 60000,
            "markPrice": 60100,
            "unrealizedPnl": 10,
            "leverage": 3,
        }
        pos = translate_position(ccxt_pos, exchange=Exchange("binance"))
        assert str(pos.symbol) == "BTCUSDT"
        assert pos.quantity.value == Decimal("0.1")  # positive for long
        assert pos.entry_price.value == Decimal("60000")
        assert pos.mark_price is not None
        assert pos.mark_price.value == Decimal("60100")
        assert pos.leverage == Decimal("3")

    def test_short_position_negated_quantity(self) -> None:
        ccxt_pos = {
            "symbol": "ETH/USDT:USDT",
            "side": "short",
            "contracts": 1.5,
            "entryPrice": 2500,
            "markPrice": 2490,
            "unrealizedPnl": 15,
            "leverage": 5,
        }
        pos = translate_position(ccxt_pos, exchange=Exchange("okx"))
        assert pos.quantity.value == Decimal("-1.5")  # negative for short

    def test_missing_mark_price_is_none(self) -> None:
        ccxt_pos = {
            "symbol": "BTC/USDT:USDT",
            "side": "long",
            "contracts": 0.1,
            "entryPrice": 60000,
            "markPrice": None,
            "unrealizedPnl": 0,
            "leverage": 1,
        }
        pos = translate_position(ccxt_pos, exchange=Exchange("binance"))
        assert pos.mark_price is None


# translate_balance


class TestTranslateBalance:
    def test_top_level_maps(self) -> None:
        ccxt_bal = {
            "total": {"USDT": 2500.50, "BTC": 0.01},
            "used": {"USDT": 800, "BTC": 0},
            "free": {"USDT": 1700.50, "BTC": 0.01},
        }
        bal = translate_balance(ccxt_bal, exchange=Exchange("binance"))
        assert bal.total_equity.amount == Decimal("2500.50")
        assert bal.used_margin.amount == Decimal("800")
        assert bal.free_margin.amount == Decimal("1700.50")

    def test_fallback_to_per_currency_dict(self) -> None:
        ccxt_bal = {
            "total": {},
            "used": {},
            "free": {},
            "USDT": {"total": 1000, "used": 100, "free": 900},
        }
        bal = translate_balance(ccxt_bal, exchange=Exchange("okx"))
        assert bal.total_equity.amount == Decimal("1000")
        assert bal.used_margin.amount == Decimal("100")
        assert bal.free_margin.amount == Decimal("900")

    def test_missing_currency_returns_zero(self) -> None:
        ccxt_bal = {
            "total": {"BTC": 0.5},
            "used": {"BTC": 0},
            "free": {"BTC": 0.5},
        }
        bal = translate_balance(ccxt_bal, exchange=Exchange("binance"))
        assert bal.total_equity.amount == Decimal(0)


class TestSanitizeClientOrderId:
    def test_okx_strips_dashes(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        assert sanitize_client_order_id_for_exchange("okx", "abc-def-123") == "abcdef123"

    def test_okx_caps_at_32_chars(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        long_input = "a" * 50
        result = sanitize_client_order_id_for_exchange("okx", long_input)
        assert len(result) == 32
        assert result == "a" * 32

    def test_okx_uuid_becomes_32_hex(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        uuid_str = "8fc8e2c5-cdf8-4c13-9a07-45cbf6d9dbd6"  # pragma: allowlist secret
        result = sanitize_client_order_id_for_exchange("okx", uuid_str)
        assert result == "8fc8e2c5cdf84c139a0745cbf6d9dbd6"  # pragma: allowlist secret
        assert len(result) == 32
        assert result.isalnum()

    def test_binance_passthrough(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        assert sanitize_client_order_id_for_exchange("binance", "my-id-123") == "my-id-123"

    def test_aster_passthrough(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        assert sanitize_client_order_id_for_exchange("aster", "my-id-123") == "my-id-123"

    def test_case_insensitive_exchange_name(self) -> None:
        from bot.infrastructure.exchanges.ccxt_translation import (
            sanitize_client_order_id_for_exchange,
        )

        assert sanitize_client_order_id_for_exchange("OKX", "abc-def") == "abcdef"


class TestSettlementCurrencyMismatch:
    """Asking for the wrong currency returns 0, not an error."""

    def test_asking_for_the_wrong_currency_reads_as_empty(self) -> None:
        ccxt_bal = {"total": {"USDC": 363.0}, "used": {"USDC": 0.0}, "free": {"USDC": 363.0}}

        bal = translate_balance(ccxt_bal, exchange=Exchange("lighter"))

        assert bal.free_margin.amount == Decimal(0)

    def test_asking_for_the_right_currency_reads_the_money(self) -> None:
        ccxt_bal = {"total": {"USDC": 363.0}, "used": {"USDC": 0.0}, "free": {"USDC": 363.0}}

        bal = translate_balance(ccxt_bal, exchange=Exchange("lighter"), settlement_currency="USDC")

        assert bal.free_margin.amount == Decimal("363")

    def test_the_mismatch_is_logged(self) -> None:
        import structlog

        captured: list[tuple[str, dict]] = []

        def _capture(_logger, method, event_dict):
            captured.append((method, dict(event_dict)))
            raise structlog.DropEvent

        structlog.configure(processors=[_capture])
        try:
            translate_balance(
                {"total": {"USDC": 363.0}, "used": {}, "free": {"USDC": 363.0}},
                exchange=Exchange("lighter"),
            )
        finally:
            structlog.reset_defaults()

        events = [e for _m, e in captured if e.get("event") == "balance_settlement_currency_absent"]
        assert len(events) == 1
        assert events[0]["asked"] == "USDT"
        assert events[0]["reported"] == ["USDC"]

    def test_a_genuinely_empty_account_stays_quiet(self) -> None:
        """Every venue reports zeros sometimes; only a zero contradicted by money in another currency
        is evidence of a wrong question.
        """
        import structlog

        captured: list[dict] = []

        def _capture(_logger, _method, event_dict):
            captured.append(dict(event_dict))
            raise structlog.DropEvent

        structlog.configure(processors=[_capture])
        try:
            translate_balance(
                {"total": {"USDT": 0.0}, "used": {"USDT": 0.0}, "free": {"USDT": 0.0}},
                exchange=Exchange("binance"),
            )
        finally:
            structlog.reset_defaults()

        assert not [e for e in captured if e.get("event") == "balance_settlement_currency_absent"]


class TestTranslateBalanceEquityOverride:
    """A profile may hand in the venue's uPnL-inclusive equity and its maintenance margin; ccxt's
    `total` then only feeds the fallback.
    """

    def test_equity_replaces_total_and_maintenance_rides_through(self) -> None:
        ccxt_bal = {"total": {"USDT": 1000}, "used": {"USDT": 300}, "free": {"USDT": 700}}
        bal = translate_balance(
            ccxt_bal, exchange=Exchange("bybit"), equity=Decimal("940"), maintenance_margin=Decimal("3.5")
        )
        assert bal.total_equity.amount == Decimal("940")  # wallet 1000 with -60 unrealised
        assert bal.used_margin.amount == Decimal("300")
        assert bal.free_margin.amount == Decimal("700")
        assert bal.maintenance_margin is not None
        assert bal.maintenance_margin.amount == Decimal("3.5")

    def test_none_keeps_ccxt_total_and_no_maintenance(self) -> None:
        ccxt_bal = {"total": {"USDT": 1000}, "used": {"USDT": 0}, "free": {"USDT": 1000}}
        bal = translate_balance(ccxt_bal, exchange=Exchange("binance"), equity=None, maintenance_margin=None)
        assert bal.total_equity.amount == Decimal("1000")
        assert bal.maintenance_margin is None
