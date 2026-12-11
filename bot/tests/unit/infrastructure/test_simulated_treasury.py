"""Dry_run asks for money, and the money costs and takes time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.funding_submitter import FundingRequest
from bot.application.ports.simulated_transfers import SimulatedTransfer
from bot.application.ports.venue_capital import VenueCash
from bot.application.services.simulated_venue_capital import SimulatedVenueCapital
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.treasury.simulated_treasury import SimulatedTreasury, build_simulated_treasury
from treasury.domain.policy import PolicyConfig, RailQuote, RailTable, RebalancePolicy


AT = datetime(2026, 9, 13, 12, 0, tzinfo=UTC)


class _Reader:
    def __init__(self, rows: dict[str, VenueCash] | None = None) -> None:
        self.rows = rows or {}

    async def per_venue(self, since: datetime) -> dict[str, VenueCash]:
        return self.rows


def _lane(source: str, *, fee_flat: str, latency_s: float, min_amount: str = "0", fee_pct: str = "0") -> RailQuote:
    return RailQuote(
        source=source,
        dest="kucoin",
        fee_pct=Decimal(fee_pct),
        latency_s=latency_s,
        src_currency="USDT",
        dst_currency="USDT",
        fee_flat=Decimal(fee_flat),
        min_amount=Decimal(min_amount),
    )


def _rails(*, fee_flat: str = "1.50", latency_s: float = 600.0, min_amount: str = "0") -> RailTable:
    return RailTable([_lane("binance", fee_flat=fee_flat, latency_s=latency_s, min_amount=min_amount)])


def _two_source_rails() -> RailTable:
    """Two lanes into the destination, neither source rich enough alone."""
    return RailTable(
        [
            _lane("binance", fee_flat="1.50", latency_s=600.0),
            _lane("bitget", fee_flat="1.50", latency_s=600.0),
        ]
    )


class _Store:
    """Movement rows in memory: enough to pin idempotency and the arithmetic."""

    def __init__(self) -> None:
        self.rows: list = []

    async def record(self, transfer) -> bool:
        if any(r.idempotency_key == transfer.idempotency_key for r in self.rows):
            return False
        self.rows.append(transfer)
        return True

    async def has_movements(self, request_key: str) -> bool:
        return any(r.idempotency_key in (request_key, f"{request_key}:0") for r in self.rows)

    async def settle_due(self, at: datetime) -> int:
        return 0

    async def net_adjustments(self, at: datetime, since: datetime | None = None) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for r in self.rows:
            out[r.source_venue] = out.get(r.source_venue, Decimal(0)) - r.sent
            if r.arrives_at <= at:
                out[r.dest_venue] = out.get(r.dest_venue, Decimal(0)) + r.delivered
        return out


class _Clock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def _treasury(seeds: dict[str, Decimal], **kwargs) -> tuple[SimulatedTreasury, SimulatedVenueCapital]:
    store = _Store()
    capital = SimulatedVenueCapital(reader=_Reader(), seeds=seeds, epoch=AT, transfers=store)
    treasury = SimulatedTreasury(
        capital=capital,
        transfers=store,
        clock=_Clock(AT),
        rails=kwargs.pop("rails", _rails()),
        policy=RebalancePolicy(
            PolicyConfig(
                counterparty_cap_pct=Decimal("0.90"),
                rebalance_min_pct=Decimal("0.05"),
                rebalance_min_abs=Decimal(50),
            )
        ),
        default_currency="USDT",
        **kwargs,
    )
    return treasury, capital


def _ask(amount: str = "360", key: str = "kucoin-2026-09-13") -> FundingRequest:
    return FundingRequest(
        idempotency_key=key, dest_exchange=Exchange("kucoin"), currency="USDT", amount=Decimal(amount)
    )


class TestPlanningIsTheProductionPlanner:
    @pytest.mark.asyncio
    async def test_money_leaves_at_once_and_lands_after_the_rail_latency(self) -> None:
        treasury, capital = _treasury({"binance": Decimal(5000), "kucoin": Decimal(0)})
        await capital.balance(Exchange("binance"), at=AT)  # arms the clock

        await treasury.submit(_ask())

        # Gone from the source immediately: lent money cannot also trade.
        assert (await capital.balance(Exchange("binance"), at=AT)).total_equity.amount < Decimal(5000)
        assert (await capital.balance(Exchange("kucoin"), at=AT + timedelta(minutes=5))).total_equity.amount == 0

        landed = await capital.balance(Exchange("kucoin"), at=AT + timedelta(minutes=11))
        assert landed.total_equity.amount == Decimal(360)  # the ask ARRIVES; the fee was grossed up
        assert treasury.planned == 1

    @pytest.mark.asyncio
    async def test_the_lane_fee_is_charged_to_the_source(self) -> None:
        treasury, capital = _treasury({"binance": Decimal(5000), "kucoin": Decimal(0)})
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask())
        after = await capital.balance(Exchange("binance"), at=AT + timedelta(minutes=11))

        assert Decimal(5000) - after.total_equity.amount == Decimal("361.50")
        assert sum(r.sent - r.delivered for r in treasury._transfers.rows) == Decimal("1.50")

    @pytest.mark.asyncio
    async def test_a_hop_minimum_the_ask_cannot_clear_is_refused(self) -> None:
        treasury, capital = _treasury(
            {"binance": Decimal(5000), "kucoin": Decimal(0)}, rails=_rails(min_amount="10000")
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask())

        assert treasury.refused == 1
        assert (await capital.balance(Exchange("kucoin"), at=AT + timedelta(hours=2))).total_equity.amount == 0

    @pytest.mark.asyncio
    async def test_nobody_can_lend_when_every_venue_is_empty(self) -> None:
        treasury, capital = _treasury({"binance": Decimal(0), "kucoin": Decimal(0)})
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask())

        assert treasury.refused == 1
        assert treasury.planned == 0

    @pytest.mark.asyncio
    async def test_the_protected_buffer_is_not_lendable(self) -> None:
        """A venue's own entry gate holds `min_free_equity`; that capital guards its own entries and
        cannot be shipped elsewhere.
        """
        treasury, capital = _treasury({"binance": Decimal(400), "kucoin": Decimal(0)}, protected_buffer=Decimal(360))
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask())

        assert treasury.refused == 1


class TestTheBufferIsPerVenue:
    """One scalar buffer on every venue locked 95% of the account."""

    @pytest.mark.asyncio
    async def test_an_idle_venue_lends_down_to_the_idle_buffer(self) -> None:
        """binance holds no leg: with idle_buffer=0 its whole balance is lendable, and the same ask the
        full buffer refused now ships.
        """
        treasury, capital = _treasury(
            {"binance": Decimal(400), "kucoin": Decimal(0)},
            protected_buffer=Decimal(450),
            idle_buffer=Decimal(0),
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask("360"))

        assert treasury.refused == 0
        assert treasury.planned == 1

    @pytest.mark.asyncio
    async def test_a_venue_holding_a_leg_keeps_the_full_buffer(self) -> None:
        store = _Store()
        capital = SimulatedVenueCapital(
            reader=_Reader({"binance": VenueCash(used_margin=Decimal(100))}),
            seeds={"binance": Decimal(400), "kucoin": Decimal(0)},
            epoch=AT,
            transfers=store,
        )
        treasury = SimulatedTreasury(
            capital=capital,
            transfers=store,
            clock=_Clock(AT),
            rails=_rails(),
            policy=RebalancePolicy(
                PolicyConfig(
                    counterparty_cap_pct=Decimal("0.90"),
                    rebalance_min_pct=Decimal("0.05"),
                    rebalance_min_abs=Decimal(50),
                )
            ),
            default_currency="USDT",
            protected_buffer=Decimal(450),
            idle_buffer=Decimal(0),
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask("360"))

        assert treasury.refused == 1

    @pytest.mark.asyncio
    async def test_no_idle_buffer_means_the_old_behaviour(self) -> None:
        """idle_buffer=None keeps every venue on the full buffer, so an untouched config refuses
        exactly what it refused before.
        """
        treasury, capital = _treasury({"binance": Decimal(400), "kucoin": Decimal(0)}, protected_buffer=Decimal(450))
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask("360"))

        assert treasury.refused == 1

    @pytest.mark.asyncio
    async def test_an_unfundable_pool_is_said_once(self) -> None:
        from structlog.testing import capture_logs

        treasury, capital = _treasury(
            {"binance": Decimal(400), "kucoin": Decimal(0)},
            protected_buffer=Decimal(450),
            min_transfer_usd=Decimal(200),
        )
        await capital.balance(Exchange("binance"), at=AT)

        with capture_logs() as logs:
            await treasury.submit(_ask("360", key="k1"))
            await treasury.submit(_ask("360", key="k2"))

        pool = [e for e in logs if e["event"] == "treasury_pool_unfundable"]
        assert len(pool) == 1
        assert pool[0]["log_level"] == "warning"
        assert pool[0]["venues_able_to_send"] == []
        assert pool[0]["min_transfer"] == "200.00"


class TestTheEntrysOwnVenuesAreNotIdleLenders:
    PAIR = (Exchange("binance"), Exchange("kucoin"))

    @staticmethod
    def _both_ways() -> RailTable:
        there = _lane("binance", fee_flat="1.50", latency_s=600.0)
        back = RailQuote(
            source="kucoin",
            dest="binance",
            fee_pct=Decimal(0),
            latency_s=600.0,
            src_currency="USDT",
            dst_currency="USDT",
            fee_flat=Decimal("1.50"),
            min_amount=Decimal(0),
        )
        return RailTable([there, back])

    @staticmethod
    def _ask_for(venue: str, amount: str, key: str, entry: tuple[Exchange, ...]) -> FundingRequest:
        return FundingRequest(
            idempotency_key=key,
            dest_exchange=Exchange(venue),
            currency="USDT",
            amount=Decimal(amount),
            entry_venues=entry,
        )

    def _pair(self, seeds: dict[str, Decimal], **kwargs) -> tuple[SimulatedTreasury, _Store, _Clock]:
        store = _Store()
        clock = _Clock(AT)
        capital = SimulatedVenueCapital(reader=_Reader(), seeds=seeds, epoch=AT, transfers=store, ttl_seconds=0.0)
        treasury = SimulatedTreasury(
            capital=capital,
            transfers=store,
            clock=clock,
            rails=kwargs.pop("rails", self._both_ways()),
            policy=RebalancePolicy(
                PolicyConfig(
                    counterparty_cap_pct=Decimal("0.90"),
                    rebalance_min_pct=Decimal("0.05"),
                    rebalance_min_abs=Decimal(50),
                )
            ),
            default_currency="USDT",
            protected_buffer=Decimal(450),
            idle_buffer=Decimal(0),
            **kwargs,
        )
        return treasury, store, clock

    @pytest.mark.asyncio
    async def test_without_the_claim_the_pair_trades_the_same_money_back(self) -> None:
        """The defect, pinned: binance funds kucoin, lands under its own floor, and kucoin -- idle,
        freshly topped up -- pays it back.
        """
        treasury, store, clock = self._pair({"binance": Decimal(455), "kucoin": Decimal(220)})

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", ()))
        clock._now = AT + timedelta(minutes=12)
        await treasury.submit(self._ask_for("binance", "235", "bot-fund:binance:h1", ()))

        assert [(r.source_venue, r.dest_venue) for r in store.rows] == [("binance", "kucoin"), ("kucoin", "binance")]
        assert sum(r.sent - r.delivered for r in store.rows) == Decimal("3.00")

    @pytest.mark.asyncio
    async def test_a_sibling_of_the_entry_is_not_drained_below_its_floor(self) -> None:
        treasury, store, clock = self._pair({"binance": Decimal(455), "kucoin": Decimal(220)})

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))
        clock._now = AT + timedelta(minutes=12)
        await treasury.submit(self._ask_for("binance", "235", "bot-fund:binance:h1", self.PAIR))

        assert store.rows == []
        assert treasury.refused == 2

    @pytest.mark.asyncio
    async def test_a_sibling_still_lends_what_it_holds_above_the_floor(self) -> None:
        """The claim protects the floor, not the venue: 1000 - 450 covers the sibling's 235 and it
        ships.
        """
        treasury, store, _clock = self._pair({"binance": Decimal(1000), "kucoin": Decimal(220)})

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))

        (row,) = store.rows
        assert (row.source_venue, row.dest_venue) == ("binance", "kucoin")

    @pytest.mark.asyncio
    async def test_a_venue_outside_the_entry_stays_an_idle_lender(self) -> None:
        """bitget is no part of this entry: idle_buffer=0 still frees its whole balance, and it pays
        instead of the sibling.
        """
        treasury, store, _clock = self._pair(
            {"binance": Decimal(450), "bitget": Decimal(400), "kucoin": Decimal(220)},
            rails=_two_source_rails(),
        )

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))

        (row,) = store.rows
        assert row.source_venue == "bitget"

    @pytest.mark.asyncio
    async def test_the_headroom_above_the_floor_is_not_a_leg(self) -> None:
        """A topped-up sibling sits on floor + 5 by design."""
        treasury, store, _clock = self._pair(
            {"binance": Decimal(455), "bitget": Decimal(400), "kucoin": Decimal(220)},
            rails=_two_source_rails(),
            min_transfer_usd=Decimal(200),
        )

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))

        (row,) = store.rows
        assert row.source_venue == "bitget"
        assert row.delivered == Decimal("235")

    @pytest.mark.asyncio
    async def test_a_surplus_worth_a_transfer_is_still_lent(self) -> None:
        """The floor on the surplus is one minimum top-up, not a ban: 700 over a 450 buffer is 250 of
        lendable money and it ships.
        """
        treasury, store, _clock = self._pair(
            {"binance": Decimal(700), "kucoin": Decimal(220)}, min_transfer_usd=Decimal(200)
        )

        await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))

        (row,) = store.rows
        assert (row.source_venue, row.sent) == ("binance", Decimal("236.50"))

    @pytest.mark.asyncio
    async def test_the_pool_alert_reads_the_books_at_rest(self) -> None:
        """An ask that names binance takes it out of this plan, not out of the system: the pool is
        still fundable and must not be reported otherwise, or the alert would flip with every pair
        asked for.
        """
        from structlog.testing import capture_logs

        treasury, _store, _clock = self._pair(
            {"binance": Decimal(455), "kucoin": Decimal(220)}, min_transfer_usd=Decimal(200)
        )

        with capture_logs() as logs:
            await treasury.submit(self._ask_for("kucoin", "235", "bot-fund:kucoin:h1", self.PAIR))

        assert treasury.refused == 1
        assert [e["event"] for e in logs if e["event"].startswith("treasury_pool_")] == ["treasury_pool_fundable"]


class TestCrossCurrency:
    """The DEX side settles in USDC and the money sits in USDT."""

    @staticmethod
    def _usdc_rails() -> RailTable:
        """A swap edge (same venue, currency changes) and a bridge out."""
        return RailTable(
            [
                RailQuote(
                    source="binance",
                    dest="binance",
                    fee_pct=Decimal(0),
                    latency_s=1.0,
                    src_currency="USDT",
                    dst_currency="USDC",
                    fee_flat=Decimal(0),
                    min_amount=Decimal(0),
                ),
                RailQuote(
                    source="binance",
                    dest="hyperliquid",
                    fee_pct=Decimal(0),
                    latency_s=600.0,
                    src_currency="USDC",
                    dst_currency="USDC",
                    fee_flat=Decimal("1.50"),
                    min_amount=Decimal(0),
                ),
            ]
        )

    @pytest.mark.asyncio
    async def test_a_usdt_venue_funds_a_usdc_venue_through_the_swap(self) -> None:
        """The policy's cross-mesh pass reaches into another currency and lets the pathfinder build
        swap + bridge.
        """
        treasury, capital = _treasury(
            {"binance": Decimal(5000), "hyperliquid": Decimal(0)},
            rails=self._usdc_rails(),
            currency_by_venue={"hyperliquid": "USDC"},
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(
            FundingRequest(
                idempotency_key="hl-2026-09-15",
                dest_exchange=Exchange("hyperliquid"),
                currency="USDC",
                amount=Decimal(360),
            )
        )

        assert treasury.planned == 1
        assert treasury.refused == 0


class TestAPlanWithSeveralSources:
    """One ask, several lenders: every leg has to move."""

    @pytest.mark.asyncio
    async def test_both_legs_of_a_two_source_plan_are_shipped(self) -> None:
        """Keying both legs with the bare request key dropped the second: the first leg took the key,
        the second read as a replay and the whole submit returned.
        """
        treasury, capital = _treasury(
            {"binance": Decimal(200), "bitget": Decimal(200), "kucoin": Decimal(0)}, rails=_two_source_rails()
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask())

        assert treasury.planned == 2
        assert {r.source_venue for r in treasury._transfers.rows} == {"binance", "bitget"}
        # The ask ARRIVES, in full, out of two pockets.
        landed = await capital.balance(Exchange("kucoin"), at=AT + timedelta(minutes=11))
        assert landed.total_equity.amount == Decimal(360)

    @pytest.mark.asyncio
    async def test_legs_are_keyed_the_way_the_live_coordinator_keys_them(self) -> None:
        treasury, capital = _treasury(
            {"binance": Decimal(200), "bitget": Decimal(200), "kucoin": Decimal(0)}, rails=_two_source_rails()
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(_ask(key="bot-fund:kucoin:2026091512"))

        assert [r.idempotency_key for r in treasury._transfers.rows] == [
            "bot-fund:kucoin:2026091512:0",
            "bot-fund:kucoin:2026091512:1",
        ]


class TestIdempotency:
    @pytest.mark.asyncio
    async def test_the_same_key_moves_money_once(self) -> None:
        treasury, capital = _treasury({"binance": Decimal(5000), "kucoin": Decimal(0)})
        await capital.balance(Exchange("binance"), at=AT)

        for _ in range(4):
            await treasury.submit(_ask())

        assert (await capital.balance(Exchange("kucoin"), at=AT + timedelta(minutes=11))).total_equity.amount == 360
        assert treasury.planned == 1

    @pytest.mark.asyncio
    async def test_a_replay_that_plans_more_legs_still_moves_nothing(self) -> None:
        """The bot re-submits the same key every tick while the venue is starved, and each tick plans
        against a fresh snapshot.
        """
        treasury, capital = _treasury(
            {"binance": Decimal(5000), "bitget": Decimal(5000), "kucoin": Decimal(0)}, rails=_two_source_rails()
        )
        await capital.balance(Exchange("binance"), at=AT)
        await treasury.submit(_ask())
        assert treasury.planned == 1  # one rich source covered it

        # A second, larger ask under the same key: two legs' worth.
        await treasury.submit(_ask(amount="4000"))

        assert treasury.planned == 1
        assert len(treasury._transfers.rows) == 1

    @pytest.mark.asyncio
    async def test_a_row_written_before_legs_were_indexed_still_holds(self) -> None:
        """Rows already in the dry_run DB carry the bare request key."""
        treasury, capital = _treasury({"binance": Decimal(5000), "kucoin": Decimal(0)})
        await capital.balance(Exchange("binance"), at=AT)
        legacy = _ask()
        treasury._transfers.rows.append(
            SimulatedTransfer(
                idempotency_key=legacy.idempotency_key,
                source_venue="binance",
                dest_venue="kucoin",
                currency="USDT",
                sent=Decimal(360),
                delivered=Decimal("358.50"),
                hops=1,
                planned_at=AT,
                arrives_at=AT,
            )
        )

        await treasury.submit(legacy)

        assert treasury.planned == 0
        assert len(treasury._transfers.rows) == 1


class TestFeesAreChargedHopByHop:
    @pytest.mark.asyncio
    async def test_a_later_hops_flat_fee_is_not_taxed_by_an_earlier_percentage(self) -> None:
        """Every hop charges what actually reached it."""
        rails = RailTable(
            [
                _lane("binance", fee_flat="0", latency_s=10.0, fee_pct="0.01"),
                RailQuote(
                    source="kucoin",
                    dest="hyperliquid",
                    fee_pct=Decimal(0),
                    latency_s=10.0,
                    src_currency="USDT",
                    dst_currency="USDT",
                    fee_flat=Decimal(10),
                    min_amount=Decimal(0),
                ),
            ]
        )
        treasury, capital = _treasury(
            {"binance": Decimal(5000), "kucoin": Decimal(0), "hyperliquid": Decimal(0)}, rails=rails
        )
        await capital.balance(Exchange("binance"), at=AT)

        await treasury.submit(
            FundingRequest(
                idempotency_key="hop-math",
                dest_exchange=Exchange("hyperliquid"),
                currency="USDT",
                amount=Decimal(1000),
            )
        )

        row = treasury._transfers.rows[0]
        # (sent - 0) * 0.99 - 10, not (sent - 10) * 0.99: the 10 is charged on
        # the second hop, out of what the first one delivered.
        assert row.delivered == (row.sent * Decimal("0.99") - Decimal(10))


class TestBuiltFromTheOperatorsOwnFiles:
    def test_routes_and_policy_come_from_the_live_config(self) -> None:
        """A copy of the lane table would drift from the operator's; this reads the same files the live
        coordinator does.
        """
        capital = SimulatedVenueCapital(reader=_Reader(), seeds={}, epoch=AT)
        treasury = build_simulated_treasury(
            capital=capital,
            transfers=_Store(),
            clock=_Clock(AT),
            routes_path="config_treasury_routes.json",
            treasury_config_path="config_treasury.json",
            protected_buffer=Decimal(360),
            currency_by_venue={"hyperliquid": "USDC"},
            default_currency="USDT",
        )
        assert treasury._currency("hyperliquid") == "USDC"
        assert treasury._currency("kucoin") == "USDT"
        assert list(treasury._rails.all_edges())
