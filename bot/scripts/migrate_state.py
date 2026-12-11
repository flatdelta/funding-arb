"""Migrate open positions from legacy_state.json -> SQLite."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from decimal import Decimal

import orjson
from pathlib import Path

import structlog

from bot.infrastructure.logging import setup_logging


logger = structlog.get_logger("migrate_state")


async def migrate(state_path: str, db_url: str) -> None:
    from bot.domain.entities.position import LegFill, Position
    from bot.domain.entities.position_types import PositionId
    from bot.domain.value_objects.money import Money, Price, Quantity
    from bot.domain.value_objects.percentages import SlippagePct
    from bot.domain.value_objects.side import Side
    from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
    from bot.infrastructure.persistence.database import build_engine, build_session_factory
    from bot.infrastructure.persistence.models import Base
    from bot.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

    path = Path(state_path)
    if not path.exists():
        logger.error("state_file_not_found", path=str(path))
        return

    state = orjson.loads(path.read_bytes())

    raw = state.get("positions", {})
    positions_data = [{"id": k, **v} for k, v in raw.items()] if isinstance(raw, dict) else raw
    open_positions = [p for p in positions_data if not p.get("is_closed", False)]

    if not open_positions:
        logger.info("no_open_positions")
        return

    logger.info("positions_found", count=len(open_positions))

    engine = build_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = build_session_factory(engine)

    migrated = 0
    skipped = 0
    for p in open_positions:
        try:
            pid = PositionId(p["id"])
            symbol = Symbol(p["symbol"])
            long_ex = Exchange(p["long_exchange"])
            short_ex = Exchange(p["short_exchange"])
            is_long_dex = p.get("long_is_dex", False)

            pair = ExchangePair(
                long_exchange=long_ex,
                short_exchange=short_ex,
                dex_side=ExchangeKind.DEX if is_long_dex else ExchangeKind.CEX,
            )

            uow = SqlAlchemyUnitOfWork(session_factory=factory)
            async with uow:
                existing = await uow.positions.get(pid)
                if existing is not None:
                    logger.debug("skipped", position_id=pid.value, reason="already_exists")
                    skipped += 1
                    continue

            pos = Position(id=pid, symbol=symbol, pair=pair)

            opened_at_raw = p.get("opened_at", "")
            opened_at = (
                datetime.fromisoformat(opened_at_raw.replace("Z", "+00:00")) if opened_at_raw else datetime.now(tz=UTC)
            )

            long_qty = Decimal(
                str(p.get("long_size", 0) or p.get("size_usd", 600) / max(p.get("long_entry_price", 1), 0.0001))
            )
            short_qty = Decimal(str(p.get("short_size", 0) or long_qty))
            long_price = Decimal(str(p.get("long_entry_price", 1)))
            short_price = Decimal(str(p.get("short_entry_price", 1)))

            pos.open(
                long_fill=LegFill(
                    exchange=long_ex.name,
                    side=Side.LONG,
                    quantity=Quantity(long_qty),
                    price=Price(long_price),
                ),
                short_fill=LegFill(
                    exchange=short_ex.name,
                    side=Side.SHORT,
                    quantity=Quantity(-short_qty),
                    price=Price(short_price),
                ),
                entry_slippage=SlippagePct.zero(),
                occurred_at=opened_at,
            )
            pos.pull_events()

            total_funding = Decimal(str(p.get("total_funding", 0)))
            if total_funding != 0:
                pos.accrue_funding(
                    exchange=short_ex.name,
                    amount=Money(total_funding),
                    occurred_at=datetime.now(tz=UTC),
                )
                pos.pull_events()

            uow = SqlAlchemyUnitOfWork(session_factory=factory)
            async with uow:
                await uow.positions.save(pos)
                await uow.commit()
            migrated += 1
            logger.info("migrated", position_id=pid.value, symbol=symbol.value)

        except Exception as exc:
            logger.error("migration_failed", position_id=p.get("id", "?"), error=str(exc))

    await engine.dispose()
    logger.info("migration_complete", migrated=migrated, skipped=skipped)


def main() -> None:
    import os

    setup_logging(level="INFO", log_dir="logs")
    state_path = sys.argv[1] if len(sys.argv) > 1 else "data_ccxt/legacy_state.json"
    db_url = os.environ.get(
        "DATABASE_URL",
        sys.argv[2] if len(sys.argv) > 2 else "postgresql+psycopg://funding_bot:funding_bot@localhost:5432/funding_bot",  # pragma: allowlist secret
    )
    asyncio.run(migrate(state_path, db_url))


if __name__ == "__main__":
    main()
