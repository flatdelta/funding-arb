"""Tests for hyperliquid/translation.py - pure-function translation between HL native shapes and bot
DTOs.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.application.dto.order import OrderStatus
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.hyperliquid.translation import (
    HYPERLIQUID_EXCHANGE,
    bot_client_order_id_to_hl_cloid,
    from_hl_symbol,
    hl_side_from_str,
    round_price_for_hl,
    side_to_hl_is_buy,
    to_hl_symbol,
    translate_hl_clearinghouse_to_balance,
    translate_hl_clearinghouse_to_positions,
    translate_hl_l2_book,
    translate_hl_open_order,
    translate_hl_order_response_status,
)


# Symbol conversion


def test_to_hl_symbol_strips_usdt_suffix() -> None:
    assert to_hl_symbol(Symbol("BTCUSDT")) == "BTC"
    assert to_hl_symbol(Symbol("ETHUSDT")) == "ETH"


def test_to_hl_symbol_strips_usdc_then_usd() -> None:
    """USDT/USDC/USD all valid quote suffixes; first match wins."""
    assert to_hl_symbol(Symbol("BTCUSDC")) == "BTC"
    assert to_hl_symbol(Symbol("BTCUSD")) == "BTC"


def test_to_hl_symbol_passthrough_when_no_suffix() -> None:
    """If symbol has no recognised quote suffix, pass through (HL docs use bare names; bot may already
    be normalised).
    """
    assert to_hl_symbol(Symbol("BTC")) == "BTC"


def test_from_hl_symbol_appends_usdt() -> None:
    """Cross-venue canonicalisation: HL coins normalised to USDT-quoted bot Symbol for matching against
    other venues.
    """
    assert from_hl_symbol("BTC") == Symbol("BTCUSDT")
    assert from_hl_symbol("ETH") == Symbol("ETHUSDT")


def test_symbol_roundtrip() -> None:
    for coin in ["BTC", "ETH", "SOL", "ARB"]:
        assert to_hl_symbol(from_hl_symbol(coin)) == coin


# Side conversion


def test_side_to_hl_is_buy_long_true() -> None:
    assert side_to_hl_is_buy(Side.LONG) is True
    assert side_to_hl_is_buy(Side.SHORT) is False


def test_hl_side_from_str_maps_letters() -> None:
    """HL uses single-letter codes - B for buy, A for ask (sell)."""
    assert hl_side_from_str("B") is Side.LONG
    assert hl_side_from_str("A") is Side.SHORT


def test_hl_side_from_str_raises_on_unknown() -> None:
    with pytest.raises(ValueError, match="unknown HL side"):
        hl_side_from_str("X")


# Client order id


def test_cloid_is_deterministic() -> None:
    a = bot_client_order_id_to_hl_cloid("bot-order-123")
    b = bot_client_order_id_to_hl_cloid("bot-order-123")
    assert a == b


def test_cloid_format() -> None:
    """HL requires ``0x`` + 32 hex chars (16 bytes)."""
    cloid = bot_client_order_id_to_hl_cloid("anything")
    assert cloid.startswith("0x")
    assert len(cloid) == 34
    int(cloid, 16)  # Should parse as hex without error


def test_cloid_different_inputs_distinct() -> None:
    assert bot_client_order_id_to_hl_cloid("a") != bot_client_order_id_to_hl_cloid("b")


# Price precision


def test_round_price_btc_forces_integer() -> None:
    assert round_price_for_hl(Decimal("75446.355"), 5) == Decimal("75446")


def test_round_price_eth_one_decimal() -> None:
    assert round_price_for_hl(Decimal("3500.123456"), 4) == Decimal("3500.1")


def test_round_price_low_alt_four_decimals() -> None:
    assert round_price_for_hl(Decimal("0.10234567"), 2) == Decimal("0.1023")


def test_round_price_int_part_exactly_at_budget() -> None:
    assert round_price_for_hl(Decimal("10000.4"), 4) == Decimal("10000")
    # Half-even rounds .567 up to next integer - still satisfies the sig-fig
    # constraint, just the next integer up.
    assert round_price_for_hl(Decimal("10000.567"), 4) == Decimal("10001")


def test_round_price_one_dollar_three_decimals() -> None:
    assert round_price_for_hl(Decimal("1.234567"), 3) == Decimal("1.235")


# Order response status parsing


def test_response_status_filled() -> None:
    """``{"filled": {totalSz, avgPx, oid}}`` -> FILLED with qty/price/oid."""
    parsed = translate_hl_order_response_status({"filled": {"totalSz": "0.001", "avgPx": "50000", "oid": 12345}})
    assert parsed["status"] is OrderStatus.FILLED
    assert parsed["filled_qty"] == Decimal("0.001")
    assert parsed["avg_price"] == Decimal("50000")
    assert parsed["exchange_order_id"] == "12345"


def test_response_status_resting() -> None:
    """``{"resting": {oid}}`` -> OPEN (limit posted, no fills yet)."""
    parsed = translate_hl_order_response_status({"resting": {"oid": 99}})
    assert parsed["status"] is OrderStatus.OPEN
    assert parsed["exchange_order_id"] == "99"


def test_response_status_error() -> None:
    """``{"error": "..."}`` -> REJECTED with the message preserved."""
    parsed = translate_hl_order_response_status({"error": "Insufficient margin"})
    assert parsed["status"] is OrderStatus.REJECTED
    assert parsed["error"] == "Insufficient margin"


def test_response_status_unknown_shape() -> None:
    """Defensive: unfamiliar shapes -> REJECTED with diagnostic payload."""
    parsed = translate_hl_order_response_status({"weird": True})
    assert parsed["status"] is OrderStatus.REJECTED
    assert "weird" in parsed["error"]


# Open order translation


def test_open_order_resting_with_no_fill() -> None:
    snap = translate_hl_open_order({"coin": "BTC", "oid": 12345, "origSz": "0.001", "sz": "0.001", "cloid": "0xabc"})
    assert snap.status is OrderStatus.OPEN
    assert snap.exchange_order_id == "12345"
    assert snap.symbol == Symbol("BTCUSDT")
    assert snap.client_order_id == "0xabc"
    assert snap.filled_quantity.value == 0


def test_open_order_partial_fill_from_size_delta() -> None:
    """HL's openOrders entry has ``origSz`` and ``sz`` (remaining); filled = origSz - sz."""
    snap = translate_hl_open_order({"coin": "ETH", "oid": 1, "origSz": "1.0", "sz": "0.4"})
    assert snap.status is OrderStatus.PARTIALLY_FILLED
    assert snap.filled_quantity.value == Decimal("0.6")


def test_open_order_fallback_client_id_used_when_cloid_missing() -> None:
    """HL only echoes cloid when the user supplied one on placement."""
    snap = translate_hl_open_order(
        {"coin": "BTC", "oid": 1, "origSz": "0.001", "sz": "0.001"},
        fallback_client_order_id="our-id",
    )
    assert snap.client_order_id == "our-id"


# L2 book -> MarketQuote


def test_l2_book_parses_top_of_book() -> None:
    raw = {
        "coin": "BTC",
        "time": 1_776_944_455_000,
        "levels": [
            [{"px": "50000", "sz": "0.5", "n": 3}],
            [{"px": "50001", "sz": "0.3", "n": 2}],
        ],
    }
    quote = translate_hl_l2_book(raw)
    assert quote.exchange == HYPERLIQUID_EXCHANGE
    assert quote.symbol == Symbol("BTCUSDT")
    assert quote.bid.value == Decimal("50000")
    assert quote.ask.value == Decimal("50001")
    assert quote.bid_quantity.value == Decimal("0.5")
    assert quote.ask_quantity.value == Decimal("0.3")


def test_l2_book_empty_side_raises() -> None:
    """A disconnected / paused book raises ValueError so callers see the data condition rather than a
    degenerate zero-priced quote.
    """
    with pytest.raises(ValueError, match="empty side"):
        translate_hl_l2_book({"coin": "BTC", "levels": [[], [{"px": "1", "sz": "1"}]]})


def test_l2_book_missing_levels_raises() -> None:
    with pytest.raises(ValueError, match="missing levels"):
        translate_hl_l2_book({"coin": "BTC", "levels": [[{"px": "1", "sz": "1"}]]})


def test_l2_book_non_positive_price_raises() -> None:
    with pytest.raises(ValueError, match="non-positive"):
        translate_hl_l2_book({"coin": "BTC", "levels": [[{"px": "0", "sz": "1"}], [{"px": "1", "sz": "1"}]]})


# ClearingHouse -> positions


def test_clearinghouse_positions_skip_flat() -> None:
    """szi == 0 entries are stale leftovers HL emits post-close; skip."""
    raw = {
        "assetPositions": [
            {
                "type": "oneWay",
                "position": {
                    "coin": "BTC",
                    "szi": "0",
                    "entryPx": "0",
                    "leverage": {"value": 5},
                    "unrealizedPnl": "0",
                },
            },
            {
                "type": "oneWay",
                "position": {
                    "coin": "ETH",
                    "szi": "0.5",
                    "entryPx": "2000",
                    "leverage": {"value": 10},
                    "unrealizedPnl": "1.0",
                },
            },
        ]
    }
    positions = translate_hl_clearinghouse_to_positions(raw)
    assert len(positions) == 1
    assert positions[0].symbol == Symbol("ETHUSDT")
    assert positions[0].quantity.value == Decimal("0.5")
    assert positions[0].leverage == Decimal(10)


def test_clearinghouse_positions_short_signed_qty() -> None:
    """HL's ``szi`` is signed (positive long, negative short) - Quantity preserves the sign."""
    raw = {
        "assetPositions": [
            {
                "type": "oneWay",
                "position": {
                    "coin": "BTC",
                    "szi": "-0.001",
                    "entryPx": "50000",
                    "leverage": {"value": 5},
                    "unrealizedPnl": "0.5",
                },
            }
        ]
    }
    positions = translate_hl_clearinghouse_to_positions(raw)
    assert positions[0].quantity.value == Decimal("-0.001")
    assert positions[0].side is Side.SHORT


def test_clearinghouse_positions_empty() -> None:
    """Account with no open positions -> empty list (not error)."""
    assert translate_hl_clearinghouse_to_positions({"assetPositions": []}) == []
    assert translate_hl_clearinghouse_to_positions({}) == []


def test_clearinghouse_positions_malformed_skipped() -> None:
    """Defensive: non-dict entries, missing position field, etc."""
    raw = {
        "assetPositions": [
            "not-a-dict",
            {"type": "oneWay"},  # no position
            {"type": "oneWay", "position": "not-a-dict"},
            {"type": "oneWay", "position": {}},  # no szi
            {
                "type": "oneWay",
                "position": {"coin": "", "szi": "1", "entryPx": "1", "leverage": {"value": 1}},
            },  # empty coin
            {
                "type": "oneWay",
                "position": {"coin": "BTC", "szi": "1", "entryPx": "0", "leverage": {"value": 1}},
            },  # zero entry
        ]
    }
    assert translate_hl_clearinghouse_to_positions(raw) == []


def test_clearinghouse_positions_leverage_defaults_to_one() -> None:
    """Missing/zero leverage -> default 1 (defensive - VOs require positive)."""
    raw = {
        "assetPositions": [
            {
                "type": "oneWay",
                "position": {
                    "coin": "BTC",
                    "szi": "0.001",
                    "entryPx": "50000",
                    "leverage": {},
                    "unrealizedPnl": "0",
                },
            }
        ]
    }
    positions = translate_hl_clearinghouse_to_positions(raw)
    assert positions[0].leverage == Decimal(1)


# ClearingHouse -> balance


def test_balance_mapping() -> None:
    raw = {
        "marginSummary": {
            "accountValue": "1000.0",
            "totalMarginUsed": "100.0",
        },
        "withdrawable": "850.0",
    }
    bal = translate_hl_clearinghouse_to_balance(raw)
    assert bal.exchange == HYPERLIQUID_EXCHANGE
    assert bal.total_equity.amount == Decimal("1000.0")
    assert bal.used_margin.amount == Decimal("100.0")
    assert bal.free_margin.amount == Decimal("850.0")


def test_balance_missing_summary_zero() -> None:
    """Defensive: missing/non-dict marginSummary -> zero fields, not crash."""
    bal = translate_hl_clearinghouse_to_balance({})
    assert bal.total_equity.amount == Decimal(0)
    assert bal.used_margin.amount == Decimal(0)
    assert bal.free_margin.amount == Decimal(0)


def test_balance_maintenance_from_cross_maintenance_margin_used() -> None:
    """HL's own liquidation line for the cross account."""
    raw = {
        "marginSummary": {"accountValue": "1000.0", "totalMarginUsed": "100.0"},
        "withdrawable": "850.0",
        "crossMaintenanceMarginUsed": "16.5",
    }
    bal = translate_hl_clearinghouse_to_balance(raw)
    assert bal.maintenance_margin is not None
    assert bal.maintenance_margin.amount == Decimal("16.5")
    assert translate_hl_clearinghouse_to_balance({}).maintenance_margin is None
