"""The guardian's single boundary onto the bot's venue infrastructure."""

from __future__ import annotations

from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.order import OrderRequest, OrderResult, OrderStatus, OrderType
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.notifier import Severity
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.aster_v3.builders import build_aster_v3_api
from bot.infrastructure.exchanges.aster_v3.client import MAINNET_BASE_URL as ASTER_MAINNET_BASE_URL
from bot.infrastructure.exchanges.aster_v3.signer import MAINNET_CHAIN_ID as ASTER_MAINNET_CHAIN_ID
from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour, GatewayBuildContext
from bot.infrastructure.exchanges.profiles import profile_for
from bot.infrastructure.market_data.in_memory_symbol_filters import InMemorySymbolFiltersProvider
from bot.infrastructure.notifications.notifiers import TelegramNotifier


__all__ = [
    "ASTER_MAINNET_BASE_URL",
    "ASTER_MAINNET_CHAIN_ID",
    "BaseExchangeBehaviour",
    "Exchange",
    "ExchangeGateway",
    "ExchangePosition",
    "GatewayBuildContext",
    "InMemorySymbolFiltersProvider",
    "OrderRequest",
    "OrderResult",
    "OrderStatus",
    "OrderType",
    "Quantity",
    "Severity",
    "Side",
    "Symbol",
    "TelegramNotifier",
    "TradingMode",
    "build_aster_v3_api",
    "profile_for",
]
