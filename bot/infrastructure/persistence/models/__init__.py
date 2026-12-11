"""Importing this package imports every model module, which is what DeclarativeBase.metadata needs to
collect table definitions. Alembic and create_all() rely on this.
"""

from bot.infrastructure.persistence.models.base import Base
from bot.infrastructure.persistence.models.entry_rejection_model import EntryRejectionModel
from bot.infrastructure.persistence.models.order_fill_model import OrderFillModel
from bot.infrastructure.persistence.models.order_model import OrderModel
from bot.infrastructure.persistence.models.position_model import PositionModel
from bot.infrastructure.persistence.models.simulated_transfer_model import SimulatedTransferModel
from bot.infrastructure.persistence.models.support import (
    FundingLedgerEntryModel,
    InversionWatermarkModel,
)
from bot.infrastructure.persistence.models.trade_model import TradeModel


__all__ = [
    "Base",
    "EntryRejectionModel",
    "FundingLedgerEntryModel",
    "InversionWatermarkModel",
    "OrderFillModel",
    "OrderModel",
    "PositionModel",
    "SimulatedTransferModel",
    "TradeModel",
]
