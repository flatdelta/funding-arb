"""ccxt's broker attribution: what is attached by default, and the switch."""

from __future__ import annotations

import decimal
import re
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import ccxt.async_support as ccxt_async
import pytest

from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.ccxt_factory import build_ccxt_client
from bot.infrastructure.exchanges.ccxt_translation import params_for_new_client_id
from bot.infrastructure.exchanges.profiles import all_profiles, profile_for
from shared.ccxt_attribution import (
    ATTRIBUTION_ENV,
    HEADER_ATTRIBUTION,
    ORDER_ID_ATTRIBUTION,
    apply_attribution_switch,
    attribution_enabled,
)


_SYMBOL = "BTC/USDT:USDT"
_OWN_ID = "3f2b8a1c-9d4e-4f60-8a7b-1c2d3e4f5a6b"

# Venues the engine trades through ccxt whose identifier is a header.
_HEADER_VENUES = ["bybit", "bitget", "gate", "kucoin", "mexc", "bingx"]
# Venues where ccxt's identifier only fills in a missing client order id.
_ORDER_ID_VENUES = ["binance", "okx", "phemex"]

# Live-ccxt venues with a builder option in ccxt that the lists do not cover,
# and why no surcharge reaches the venue.
_BUILDER_FEE_HANDLED_ELSEWHERE = {
    "aster": "orders go through AsterV3Gateway, not ccxt",
    "lighter": "the profile switches builderFee off in merge_ccxt_config",
}


class _CapturedError(Exception):
    pass


@pytest.fixture(autouse=True)
def _restore_decimal_context() -> Iterator[None]:
    """ccxt's precision helpers switch the thread's decimal context to ROUND_HALF_UP and leave it that
    way.
    """
    saved = decimal.getcontext().copy()
    yield
    decimal.setcontext(saved)


def _market() -> dict[str, Any]:
    return {
        "id": "BTCUSDT",
        "lowercaseId": "btcusdt",
        "symbol": _SYMBOL,
        "base": "BTC",
        "quote": "USDT",
        "settle": "USDT",
        "baseId": "BTC",
        "quoteId": "USDT",
        "settleId": "USDT",
        "type": "swap",
        "spot": False,
        "margin": False,
        "swap": True,
        "future": False,
        "option": False,
        "active": True,
        "contract": True,
        "linear": True,
        "inverse": False,
        "subType": "linear",
        "contractSize": 1.0,
        "precision": {"amount": 0.001, "price": 0.1},
        "limits": {
            "amount": {"min": 0.001, "max": None},
            "price": {"min": None, "max": None},
            "cost": {"min": 5, "max": None},
        },
        "info": {
            "symbol": "BTCUSDT",
            "orderTypes": ["LIMIT", "MARKET"],
            "priceScale": 4,
            "ratioScale": 8,
            "valueScale": 8,
            "settleCurrency": "USDT",
            "multiplier": 1,
        },
    }


def _env(venue: str, **extra: str) -> dict[str, str]:
    prefix = venue.upper()
    return {
        f"{prefix}_API_KEY": "k" * 24,
        f"{prefix}_API_SECRET": "s" * 44,
        f"{prefix}_API_PASSPHRASE": "p" * 8,
        **extra,
    }


async def _order_request(client: Any, params: dict[str, Any]) -> dict[str, Any]:
    """The HTTP request ccxt would send for a market order, captured before it is sent."""
    seen: dict[str, Any] = {}

    async def fetch(url: str, method: str = "GET", headers: Any = None, body: Any = None) -> Any:
        seen.update(url=url, body=body, headers=client.prepare_request_headers(headers))
        raise _CapturedError

    client.fetch = fetch
    client.set_markets([_market()])
    client.options["enableUnifiedMargin"] = False
    client.options["enableUnifiedAccount"] = True
    try:
        with pytest.raises(_CapturedError):
            await client.create_order(_SYMBOL, "market", "buy", 1, None, params)
    finally:
        await client.close()
    return seen


def _own_id_params(venue: str) -> dict[str, Any]:
    return dict(params_for_new_client_id(venue, _OWN_ID))


class TestTheSwitch:
    def test_unset_leaves_ccxt_as_shipped(self) -> None:
        assert attribution_enabled({}) is True

    @pytest.mark.parametrize("raw", ["on", "ON", "1", "true", " yes "])
    def test_on_values(self, raw: str) -> None:
        assert attribution_enabled({ATTRIBUTION_ENV: raw}) is True

    @pytest.mark.parametrize("raw", ["off", "OFF", "0", "false", " no "])
    def test_off_values(self, raw: str) -> None:
        assert attribution_enabled({ATTRIBUTION_ENV: raw}) is False

    def test_a_typo_is_an_error_not_a_silent_default(self) -> None:
        with pytest.raises(ValueError, match="CCXT_ATTRIBUTION"):
            attribution_enabled({ATTRIBUTION_ENV: "of"})

    def test_reads_the_process_environment_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ATTRIBUTION_ENV, "off")
        assert attribution_enabled() is False

    def test_a_client_with_nothing_listed_is_left_alone(self) -> None:
        client = SimpleNamespace(id="binanceusdm", headers={}, sign=object())
        original = client.sign

        apply_attribution_switch(client, {ATTRIBUTION_ENV: "off"})

        assert client.sign is original

    def test_a_request_signed_without_headers_passes_through(self) -> None:
        client = SimpleNamespace(id="bitget", headers={}, sign=lambda: {"url": "u", "headers": None})

        apply_attribution_switch(client, {ATTRIBUTION_ENV: "off"})

        assert client.sign() == {"url": "u", "headers": None}


class TestHeaderAttribution:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("venue", _HEADER_VENUES)
    async def test_ccxt_attaches_its_identifier_by_default(self, venue: str) -> None:
        client = build_ccxt_client(Exchange(venue), TradingMode.LIVE, environ=_env(venue))

        request = await _order_request(client, _own_id_params(venue))

        for header in HEADER_ATTRIBUTION[client.id]:
            assert header in request["headers"], f"{venue}: ccxt no longer sends {header}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("venue", _HEADER_VENUES)
    async def test_the_switch_removes_it_and_nothing_else(self, venue: str) -> None:
        as_shipped = await _order_request(
            build_ccxt_client(Exchange(venue), TradingMode.LIVE, environ=_env(venue)),
            _own_id_params(venue),
        )
        client = build_ccxt_client(Exchange(venue), TradingMode.LIVE, environ=_env(venue, CCXT_ATTRIBUTION="off"))

        request = await _order_request(client, _own_id_params(venue))

        listed = set(HEADER_ATTRIBUTION[client.id])
        assert listed.isdisjoint(request["headers"])
        assert set(request["headers"]) == set(as_shipped["headers"]) - listed

    @pytest.mark.asyncio
    async def test_switching_one_client_off_does_not_touch_the_next(self) -> None:
        first = ccxt_async.gate()
        apply_attribution_switch(first, {ATTRIBUTION_ENV: "off"})
        second = ccxt_async.gate()
        try:
            assert "X-Gate-Channel-Id" not in first.headers
            assert second.headers["X-Gate-Channel-Id"] == "ccxt"
        finally:
            await first.close()
            await second.close()


class TestOrderIdAttribution:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("venue", _ORDER_ID_VENUES)
    async def test_ccxt_prefixes_an_order_id_it_has_to_invent(self, venue: str) -> None:
        client = build_ccxt_client(Exchange(venue), TradingMode.LIVE, environ=_env(venue))
        prefix = ORDER_ID_ATTRIBUTION[client.id]

        request = await _order_request(client, {})

        assert prefix in f"{request['url']} {request['body']}", f"{venue}: ccxt no longer uses {prefix}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("venue", _ORDER_ID_VENUES)
    async def test_the_engines_own_order_id_replaces_it(self, venue: str) -> None:
        client = build_ccxt_client(Exchange(venue), TradingMode.LIVE, environ=_env(venue))
        prefix = ORDER_ID_ATTRIBUTION[client.id]
        own = profile_for(Exchange(venue)).sanitize_client_order_id(_OWN_ID)

        request = await _order_request(client, _own_id_params(venue))

        sent = f"{request['url']} {request['body']}"
        assert own in sent
        assert prefix not in sent


class TestNothingIsUnlisted:
    def test_every_live_ccxt_venue_with_an_identifier_is_accounted_for(self) -> None:
        pattern = re.compile(r"broker|partner|builder|integrator", re.IGNORECASE)

        def carries_identifier(node: Any) -> bool:
            if not isinstance(node, dict):
                return False
            return any(pattern.search(str(key)) or carries_identifier(value) for key, value in node.items())

        unaccounted = []
        for name, profile in all_profiles().items():
            if not profile.supports_live_ccxt or profile.ccxt_class_id is None:
                continue
            described = getattr(ccxt_async, profile.ccxt_class_id)().describe()
            if not (carries_identifier(described.get("options")) or described.get("headers")):
                continue
            listed = profile.ccxt_class_id in HEADER_ATTRIBUTION or profile.ccxt_class_id in ORDER_ID_ATTRIBUTION
            if not listed and name not in _BUILDER_FEE_HANDLED_ELSEWHERE:
                unaccounted.append(name)

        assert unaccounted == []

    def test_the_lists_cover_exactly_the_venues_tested_here(self) -> None:
        classes = {profile_for(Exchange(v)).ccxt_class_id for v in _HEADER_VENUES}
        assert classes | {"kucoin"} == set(HEADER_ATTRIBUTION)
        assert {profile_for(Exchange(v)).ccxt_class_id for v in _ORDER_ID_VENUES} == set(ORDER_ID_ATTRIBUTION)
