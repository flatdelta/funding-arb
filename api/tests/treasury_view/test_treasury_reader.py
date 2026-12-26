"""The treasury reader over the v_api_treasury_* contract views."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text


T0 = datetime(2026, 8, 4, 20, 0, tzinfo=UTC)


async def _seed_transfer(sf, *, transfer_id: str, state: str, created_at: datetime) -> None:
    async with sf() as session:
        await session.execute(
            text(
                "INSERT INTO treasury_transfers "
                "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                " amount, rail_kind, reason, created_at, updated_at) "
                "VALUES (:tid, :key, :state, 'binance', 'okx', 'USDT', 'USDT', "
                " 150, 'withdrawal', 'funding', :at, :at)"
            ),
            {"tid": transfer_id, "key": f"{transfer_id}-key", "state": state, "at": created_at},
        )
        await session.commit()


async def _seed_capital(sf, *, venue: str, total: str, created_at: datetime, currency: str = "USDT") -> None:
    async with sf() as session:
        await session.execute(
            text(
                "INSERT INTO treasury_capital_snapshots "
                "(created_at, venue, currency, total, in_margin, protected_buffer, reserved, in_flight_out, reservable, degraded) "
                "VALUES (:at, :venue, :currency, :total, 0, 0, 0, 0, :total, false)"
            ),
            {"at": created_at, "venue": venue, "currency": currency, "total": Decimal(total)},
        )
        await session.commit()


class TestTransfers:
    @pytest.mark.asyncio
    async def test_lists_newest_first_with_state_filter(self, treasury_reader, treasury_session_factory):
        await _seed_transfer(treasury_session_factory, transfer_id="t-1", state="settled", created_at=T0)
        await _seed_transfer(
            treasury_session_factory, transfer_id="t-2", state="in_flight", created_at=T0 + timedelta(hours=1)
        )

        all_views = await treasury_reader.list_transfers(since=T0 - timedelta(days=1), state=None, limit=10)
        assert [v.transfer_id for v in all_views] == ["t-2", "t-1"]
        assert all_views[0].amount == Decimal("150")

        settled = await treasury_reader.list_transfers(since=T0 - timedelta(days=1), state="settled", limit=10)
        assert [v.transfer_id for v in settled] == ["t-1"]


class TestCapital:
    @pytest.mark.asyncio
    async def test_latest_returns_one_row_per_venue(self, treasury_reader, treasury_session_factory):
        # Two snapshots for binance an hour apart - only the newer counts.
        await _seed_capital(treasury_session_factory, venue="binance", total="1000", created_at=T0)
        await _seed_capital(
            treasury_session_factory, venue="binance", total="1100", created_at=T0 + timedelta(hours=1)
        )
        await _seed_capital(treasury_session_factory, venue="okx", total="500", created_at=T0)

        views = await treasury_reader.latest_capital()

        by_venue = {v.venue: v for v in views}
        assert set(by_venue) == {"binance", "okx"}
        assert by_venue["binance"].total == Decimal("1100")

    @pytest.mark.asyncio
    async def test_latest_keeps_currencies_apart_and_a_venue_that_went_quiet(
        self, treasury_reader, treasury_session_factory
    ):
        for venue, currency, total, at in (
            ("self", "USDC", "1", T0),
            ("self", "USDT", "2", T0),
            ("self", "USDT", "3", T0 + timedelta(hours=1)),
            ("aster", "USDT", "4", T0 + timedelta(hours=1)),
            ("bybit", "USDT", "5", T0 - timedelta(days=90)),
        ):
            await _seed_capital(treasury_session_factory, venue=venue, currency=currency, total=total, created_at=at)

        views = await treasury_reader.latest_capital()

        assert [(v.venue, v.currency, v.total) for v in views] == [
            ("aster", "USDT", Decimal(4)),
            ("bybit", "USDT", Decimal(5)),
            ("self", "USDC", Decimal(1)),
            ("self", "USDT", Decimal(3)),
        ]
        assert views[1].created_at == T0 - timedelta(days=90)

    @pytest.mark.asyncio
    async def test_history_is_ascending_and_venue_filterable(self, treasury_reader, treasury_session_factory):
        await _seed_capital(treasury_session_factory, venue="binance", total="1000", created_at=T0)
        await _seed_capital(
            treasury_session_factory, venue="binance", total="1100", created_at=T0 + timedelta(hours=1)
        )
        await _seed_capital(treasury_session_factory, venue="okx", total="500", created_at=T0)

        views = await treasury_reader.capital_history(since=T0 - timedelta(hours=1), venue="binance")

        # Decimal comparison, not string: NUMERIC(38,18) comes back
        # scale-padded ("1000.000000000000000000").
        assert [v.total for v in views] == [Decimal("1000"), Decimal("1100")]

    @pytest.mark.asyncio
    async def test_empty_table_is_an_empty_list_not_an_error(self, treasury_reader):
        assert await treasury_reader.latest_capital() == []


class TestAvailability:
    def test_reader_without_live_mode_reports_unavailable(self):
        from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
        from api.treasury_view.infrastructure.treasury_reader import TreasuryReader

        reader = TreasuryReader(BotEngineRegistry({"dry_run": "postgresql+psycopg://x/y"}))
        assert reader.available() is False


class TestEntryOutcome:
    """What happened after the money arrived (migration 0017)."""

    @staticmethod
    async def _seed_delivered_intent(
        session, *, key: str, ref: str, kind: str = "entry", dest: str = "hyperliquid", created_at: datetime
    ) -> None:
        await session.execute(
            text(
                "INSERT INTO treasury_funding_intents "
                "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                "VALUES (:key, :dest, 'USDC', 364, :ref, :kind, 'fulfilled', :at)"
            ),
            {"key": key, "dest": dest, "ref": ref, "kind": kind, "at": created_at},
        )
        await session.execute(
            text(
                "INSERT INTO treasury_transfers "
                "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                "VALUES (:tid, :key, 'settled', 'own_arbitrum', :dest, 'USDC', 'USDC', "
                " 364, 364, 0, 'withdraw', :ref, :at, :at)"
            ),
            {"tid": f"{key}:0", "key": key, "dest": dest, "ref": ref, "at": created_at},
        )

    @staticmethod
    async def _seed_rejection(session, *, symbol: str, dest: str, at: datetime, rejection: str) -> None:
        await session.execute(
            text(
                "INSERT INTO entry_rejections "
                "(id, created_at, symbol, long_exchange, short_exchange, rejection, detail, score) "
                "VALUES (:id, :at, :symbol, :dest, 'bitget', :rejection, 'entry validation failed', 0.55)"
            ),
            {"id": f"rej-{symbol}-{at.timestamp()}", "at": at, "symbol": symbol, "dest": dest, "rejection": rejection},
        )

    @staticmethod
    async def _seed_position(session, *, symbol: str, dest: str, opened_at: datetime, state: str = "open") -> None:
        await session.execute(
            text(
                "INSERT INTO positions ("
                " id, symbol, long_exchange, short_exchange, dex_side_kind, state, opened_at,"
                " long_leg_exchange, long_leg_quantity, long_leg_price,"
                " short_leg_exchange, short_leg_quantity, short_leg_price,"
                " created_at, updated_at"
                ") VALUES ("
                " :id, :symbol, :dest, 'bitget', 'long_dex', :state, :opened_at,"
                " :dest, 100, 1.0, 'bitget', 100, 1.0, :opened_at, :opened_at)"
            ),
            {"id": f"pos-{symbol}-{state}", "symbol": symbol, "dest": dest, "state": state, "opened_at": opened_at},
        )

    async def _one_intent(self, treasury_reader, key: str):
        views = await treasury_reader.list_intents(since=datetime.now(UTC) - timedelta(days=7), status=None, limit=50)
        return next(v for v in views if v.idempotency_key == key)

    @pytest.mark.asyncio
    async def test_opened_names_the_position(self, treasury_reader, treasury_session_factory) -> None:
        t = datetime.now(UTC) - timedelta(hours=3)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-open", ref="open:AAAUSDT", created_at=t)
            await self._seed_position(
                session, symbol="AAAUSDT", dest="hyperliquid", opened_at=t + timedelta(minutes=9)
            )
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-open")

        assert (v.entry_symbol, v.entry_outcome) == ("AAAUSDT", "opened")
        assert v.entry_position_id == "pos-AAAUSDT-open"
        assert v.entry_opened_at is not None

    @pytest.mark.asyncio
    async def test_not_opened_carries_the_last_rejection_and_the_count(
        self, treasury_reader, treasury_session_factory
    ) -> None:
        """The ACEUSDT shape: delivered, then attempt after attempt refused by the bot's own validator."""
        t = datetime.now(UTC) - timedelta(hours=3)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-ref", ref="open:BBBUSDT", created_at=t)
            for i, rej in enumerate(["SCORE_TOO_LOW", "SPREAD_TOO_SHALLOW", "SPREAD_TOO_SHALLOW"]):
                await self._seed_rejection(
                    session, symbol="BBBUSDT", dest="hyperliquid", at=t + timedelta(minutes=3 + i), rejection=rej
                )
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-ref")

        assert v.entry_outcome == "not_opened"
        assert v.entry_attempts == 3
        assert v.entry_last_rejection == "SPREAD_TOO_SHALLOW"
        assert v.entry_last_attempt_at is not None

    @pytest.mark.asyncio
    async def test_a_failed_position_is_a_refusal_not_an_open(self, treasury_reader, treasury_session_factory) -> None:
        """A half-open that was unwound (state='failed') must not read as the entry having happened -
        its LEG_OPEN_REJECTED row tells the story instead.
        """
        t = datetime.now(UTC) - timedelta(hours=3)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-fail", ref="open:CCCUSDT", created_at=t)
            await self._seed_position(
                session, symbol="CCCUSDT", dest="hyperliquid", opened_at=t + timedelta(minutes=5), state="failed"
            )
            await self._seed_rejection(
                session,
                symbol="CCCUSDT",
                dest="hyperliquid",
                at=t + timedelta(minutes=6),
                rejection="LEG_OPEN_REJECTED",
            )
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-fail")

        assert v.entry_outcome == "not_opened"
        assert v.entry_last_rejection == "LEG_OPEN_REJECTED"

    @pytest.mark.asyncio
    async def test_silence_after_the_grace_hour_is_no_attempts(
        self, treasury_reader, treasury_session_factory
    ) -> None:
        """The scanner never once nominated the pair - the opportunity died before the money landed."""
        t = datetime.now(UTC) - timedelta(hours=3)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-silent", ref="open:DDDUSDT", created_at=t)
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-silent")

        assert v.entry_outcome == "no_attempts"
        assert v.entry_attempts == 0

    @pytest.mark.asyncio
    async def test_a_fresh_delivery_is_pending_not_condemned(self, treasury_reader, treasury_session_factory) -> None:
        t = datetime.now(UTC) - timedelta(minutes=5)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-fresh", ref="open:EEEUSDT", created_at=t)
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-fresh")

        assert v.entry_outcome == "pending"

    @pytest.mark.asyncio
    async def test_a_non_open_intent_carries_no_entry_story(self, treasury_reader, treasury_session_factory) -> None:
        t = datetime.now(UTC) - timedelta(hours=3)
        async with treasury_session_factory() as session:
            await self._seed_delivered_intent(session, key="i-fund", ref="rebalance", kind="fund", created_at=t)
            await session.commit()

        v = await self._one_intent(treasury_reader, "i-fund")

        assert v.ref == "rebalance"
        assert v.entry_symbol is None
        assert v.entry_outcome is None
