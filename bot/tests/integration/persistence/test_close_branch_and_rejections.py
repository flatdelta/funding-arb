from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from bot.application.ports.entry_rejection_recorder import EntryRejection
from bot.application.ports.trade_repository import TradeRecord
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionId, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.persistence.models.entry_rejection_model import EntryRejectionModel
from bot.infrastructure.persistence.repositories.sa_entry_rejections import (
    StandaloneEntryRejectionRecorder,
)


T0 = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)


def _position() -> Position:
    pos = Position.new(
        symbol=Symbol("ESPORTSUSDT"),
        pair=ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("bybit"),
            dex_side=ExchangeKind.DEX,
        ),
    )
    pos.open(
        long_fill=LegFill(exchange="aster", side=Side.LONG, quantity=Quantity(Decimal(1)), price=Price.of("100")),
        short_fill=LegFill(exchange="bybit", side=Side.SHORT, quantity=Quantity(Decimal(-1)), price=Price.of("100")),
        entry_slippage=SlippagePct.from_percent("0"),
        occurred_at=T0,
    )
    pos.pull_events()
    return pos


class TestCloseBranchRoundTrip:
    @pytest.mark.asyncio
    async def test_branch_survives_position_save_and_load(self, uow_factory):
        pos = _position()
        pos.close(
            long_exit_price=Price.of("100"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=T0 + timedelta(hours=75),
            branch="opportunity_cost",
        )
        pos.pull_events()

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.state is PositionState.CLOSED
        # The whole point: spread_decayed alone cannot distinguish
        # avg_apr_below_threshold from opportunity_cost.
        assert loaded.close_reason is ExitReason.SPREAD_DECAYED
        assert loaded.close_branch == "opportunity_cost"

    @pytest.mark.asyncio
    async def test_branchless_close_stays_null(self, uow_factory):
        pos = _position()
        pos.close(
            long_exit_price=Price.of("100"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.LIQUIDATED,
            occurred_at=T0 + timedelta(hours=1),
        )
        pos.pull_events()

        async with uow_factory() as uow:
            await uow.positions.save(pos)
            await uow.commit()

        async with uow_factory() as uow:
            loaded = await uow.positions.get(pos.id)
        assert loaded.close_branch is None

    @pytest.mark.asyncio
    async def test_branch_survives_the_trade_journal(self, uow_factory):
        record = TradeRecord(
            position_id=PositionId("pos-44-test"),
            symbol=Symbol("ESPORTSUSDT"),
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("bybit"),
            opened_at=T0,
            closed_at=T0 + timedelta(hours=75),
            long_entry_price=Price.of("100"),
            long_exit_price=Price.of("101"),
            short_entry_price=Price.of("100"),
            short_exit_price=Price.of("101"),
            quantity=Quantity(Decimal(1)),
            funding_received=Money.usd("9.48"),
            realized_pnl=Money.usd("8.97"),
            total_fees=Money.usd("0.56"),
            close_reason=ExitReason.SPREAD_DECAYED,
            close_branch="opportunity_cost",
        )

        async with uow_factory() as uow:
            await uow.trades.append(record)
            await uow.commit()

        async with uow_factory() as uow:
            trades = await uow.trades.list_since(T0)
        assert len(trades) == 1
        assert trades[0].close_reason is ExitReason.SPREAD_DECAYED
        assert trades[0].close_branch == "opportunity_cost"


class TestEntryRejectionJournal:
    @pytest.mark.asyncio
    async def test_refusal_writes_one_row(self, session_factory):
        recorder = StandaloneEntryRejectionRecorder(session_factory)

        await recorder.record(
            EntryRejection(
                occurred_at=T0,
                symbol="SXTUSDT",
                long_exchange="aster",
                short_exchange="bingx",
                rejection="entry_basis_worse_than_expected",
                detail="basis deteriorated from -0.100% to -0.400% between scan and fill",
                score=Decimal("0.73"),
                scored_basis=Decimal("-0.001"),
            )
        )

        async with session_factory() as session:
            rows = (await session.execute(select(EntryRejectionModel))).scalars().all()
        assert len(rows) == 1
        row = rows[0]
        assert row.symbol == "SXTUSDT"
        assert row.rejection == "entry_basis_worse_than_expected"
        assert "deteriorated" in (row.detail or "")
        assert row.score == Decimal("0.73")

    @pytest.mark.asyncio
    async def test_a_failing_journal_never_raises(self, session_factory):
        # The recorder is telemetry about a decision already made; a journal
        # that can veto the open phase would be a worse defect than the
        # blindness it fixes.
        recorder = StandaloneEntryRejectionRecorder(session_factory)

        await recorder.record(
            EntryRejection(
                occurred_at=T0,
                symbol="SXTUSDT",
                long_exchange="aster",
                short_exchange="bingx",
                rejection="x" * 300,
                detail="y" * 5000,
                score=None,
                scored_basis=None,
            )
        )

        async with session_factory() as session:
            rows = (await session.execute(select(EntryRejectionModel))).scalars().all()
        # Truncated write landed (preferred) or was swallowed - either way the
        # call returned instead of raising.
        assert all(len(r.rejection) <= 48 for r in rows)
