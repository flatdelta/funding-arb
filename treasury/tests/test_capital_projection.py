"""The capital projection, the empty ledger and comment rows in the lanes table.

These three paths are small and pure. In the full system they are exercised
through the executor's tests, which are not part of this repository, so they
are pinned here directly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from treasury.domain.capital import LedgerPosition, VenueBalance, project_snapshot
from treasury.infrastructure.persistence.repositories.ledger_view import NullLedgerView
from treasury.infrastructure.rail.routes_config import load_rail_routes


_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_projection_nets_the_ledger_per_venue_and_currency() -> None:
    snapshot = project_snapshot(
        balances=[
            VenueBalance(
                venue="binance", currency="USDT", total=Decimal(1000), observed_at=_NOW, in_margin=Decimal(300)
            ),
            VenueBalance(venue="okx", currency="USDT", total=Decimal(500), observed_at=_NOW),
        ],
        ledger=[
            LedgerPosition(venue="binance", currency="USDT", reserved=Decimal(40), in_flight_out=Decimal(10)),
            LedgerPosition(venue="binance", currency="USDT", reserved=Decimal(5), in_flight_out=Decimal(0)),
            LedgerPosition(venue="binance", currency="USDC", reserved=Decimal(99), in_flight_out=Decimal(99)),
        ],
        now=_NOW,
        staleness=timedelta(minutes=5),
        protected_buffers={"binance": Decimal(100)},
    )

    assert snapshot.total_capital == Decimal(1500)
    binance, okx = snapshot.venues
    assert (binance.in_margin, binance.protected_buffer) == (Decimal(300), Decimal(100))
    # two USDT rows add up; the USDC row belongs to another book
    assert (binance.reserved, binance.in_flight_out) == (Decimal(45), Decimal(10))
    assert (okx.reserved, okx.in_flight_out, okx.protected_buffer) == (Decimal(0), Decimal(0), Decimal(0))
    assert not binance.degraded


def test_a_balance_older_than_the_staleness_window_is_degraded() -> None:
    snapshot = project_snapshot(
        balances=[
            VenueBalance(venue="gate", currency="USDT", total=Decimal(1), observed_at=_NOW - timedelta(minutes=6))
        ],
        ledger=[],
        now=_NOW,
        staleness=timedelta(minutes=5),
    )

    assert snapshot.venues[0].degraded


async def test_the_null_ledger_holds_nothing() -> None:
    assert await NullLedgerView().positions() == []


def test_a_row_without_a_source_is_a_comment_not_a_lane() -> None:
    routes = load_rail_routes(
        {
            "routes": [
                {"_comment": "binance lanes"},
                {
                    "source": "binance",
                    "dest": "okx",
                    "currency": "USDT",
                    "network": "trc20",
                    "deposit_address": "T-PLACEHOLDER",
                    "fee_pct": "0",
                    "fee_flat": "1",
                    "withdrawal_limit": "20",
                    "latency_p95_s": 180,
                },
            ]
        }
    )

    assert len(list(routes.all())) == 1
