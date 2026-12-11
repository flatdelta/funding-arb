"""Tests for AsterV3Gateway.set_leverage (v6)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.aster_v3.client import AsterAPIError
from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway


def _make_gateway() -> tuple[AsterV3Gateway, AsyncMock]:
    """Construct gateway with mocked AsterV3Api."""
    api = MagicMock()
    api.change_margin_type = AsyncMock()
    api.change_leverage = AsyncMock()
    # All other methods are AsyncMocks too - set_leverage doesn't touch them.
    gw = AsterV3Gateway(api=api)
    return gw, api


class TestAsterSetLeverage:
    @pytest.mark.asyncio
    async def test_calls_margin_type_then_leverage(self) -> None:
        gw, api = _make_gateway()
        api.change_margin_type.return_value = {}
        api.change_leverage.return_value = {"leverage": 5, "symbol": "BTCUSDT"}

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.requested == 5
        assert result.accepted == 5
        assert result.capped is False
        assert result.error is None
        api.change_margin_type.assert_awaited_once_with("BTCUSDT", "CROSSED")
        api.change_leverage.assert_awaited_once_with("BTCUSDT", 5)

    @pytest.mark.asyncio
    async def test_isolated_translates_to_aster_string(self) -> None:
        gw, api = _make_gateway()
        api.change_margin_type.return_value = {}
        api.change_leverage.return_value = {"leverage": 3}

        await gw.set_leverage(
            symbol=Symbol("ETHUSDT"),
            leverage=3,
            margin_mode="isolated",
        )

        api.change_margin_type.assert_awaited_once_with("ETHUSDT", "ISOLATED")

    @pytest.mark.asyncio
    async def test_no_need_to_change_margin_type_treated_as_success(self) -> None:
        """Aster -4046 on change_margin_type means already at this mode."""
        gw, api = _make_gateway()
        api.change_margin_type.side_effect = AsterAPIError(-4046, "No need to change margin type.")
        api.change_leverage.return_value = {"leverage": 5}

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5
        api.change_leverage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_other_margin_type_error_fails_call(self) -> None:
        """Margin type errors that are not the idempotent -4046 -> fail without attempting
        change_leverage.
        """
        gw, api = _make_gateway()
        api.change_margin_type.side_effect = AsterAPIError(-4001, "Position exists; cannot change margin type")

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert not result.ok
        assert result.accepted == 0
        assert result.error is not None
        assert "set_margin_type failed" in result.error
        api.change_leverage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_change_leverage_error_returns_failure(self) -> None:
        gw, api = _make_gateway()
        api.change_margin_type.return_value = {}
        api.change_leverage.side_effect = AsterAPIError(-4028, "Leverage above maximum")

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=125)

        assert not result.ok
        assert result.requested == 125
        assert result.accepted == 0
        assert result.error is not None
        assert "Leverage above maximum" in result.error

    @pytest.mark.asyncio
    async def test_capped_when_accepted_less_than_requested(self) -> None:
        """Aster reports the actual leverage in the response."""
        gw, api = _make_gateway()
        api.change_margin_type.return_value = {}
        api.change_leverage.return_value = {"leverage": 3, "symbol": "WEIRDUSDT"}

        result = await gw.set_leverage(symbol=Symbol("WEIRDUSDT"), leverage=10)

        assert result.ok
        assert result.requested == 10
        assert result.accepted == 3
        assert result.capped is True

    @pytest.mark.asyncio
    async def test_transport_error_propagates(self) -> None:
        """Connection errors are not exchange-business errors."""
        gw, api = _make_gateway()
        api.change_margin_type.side_effect = ConnectionError("DNS failure")

        with pytest.raises(ConnectionError):
            await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

    @pytest.mark.asyncio
    async def test_response_without_leverage_field_assumes_requested(self) -> None:
        """Defensive: some Aster responses may omit the field."""
        gw, api = _make_gateway()
        api.change_margin_type.return_value = {}
        api.change_leverage.return_value = {"symbol": "BTCUSDT"}  # no 'leverage'

        result = await gw.set_leverage(symbol=Symbol("BTCUSDT"), leverage=5)

        assert result.ok
        assert result.accepted == 5
        assert result.capped is False
