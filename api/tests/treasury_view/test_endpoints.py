"""The four treasury endpoints, through the real app wiring."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import orjson
import pytest
import pytest_asyncio
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from api.api_platform.application.settings import ApiSettings
from api.api_platform.presentation.app import create_app
from api.trading_view.application.di import TradingViewProvider
from api.treasury_view.application.di import TreasuryViewProvider
from api.treasury_view.presentation.router import treasury_router


TEST_TOKEN = "test-bearer-token-fixture"
T0 = datetime.now(UTC) - timedelta(hours=1)


def _settings(tmp_path: Path, mode: str, db_url: str) -> ApiSettings:
    bots_config = tmp_path / "config_api.json"
    bots_config.write_bytes(
        orjson.dumps(
            {
                "bots": {
                    mode: {
                        "state_db_url": db_url,
                        "config_path": str(tmp_path / "missing_config.json"),
                        "gate_state_path": str(tmp_path / "missing_gates.json"),
                    }
                }
            }
        )
    )
    return ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        bots_config_path=bots_config,
        heartbeat_path=tmp_path / "missing_heartbeat.json",
    )


def _app(settings: ApiSettings) -> FastAPI:
    def _treasury(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(treasury_router)

    # TreasuryViewProvider borrows trading_view's engine registry - the same
    # dependency shape as production wiring.
    return create_app(
        settings,
        view_registrars=[_treasury],
        extra_providers=[TradingViewProvider(), TreasuryViewProvider()],
    )


@pytest_asyncio.fixture
async def treasury_client(treasury_schema: str, treasury_engine, tmp_path: Path) -> Iterator[TestClient]:
    _ = treasury_engine  # schema created + tables truncated
    with TestClient(_app(_settings(tmp_path, "live", treasury_schema))) as client:
        yield client


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


class TestAuthAndAvailability:
    def test_unauthenticated_is_401(self, treasury_client: TestClient) -> None:
        assert treasury_client.get("/api/v1/treasury/balances").status_code == 401

    def test_deployment_without_live_mode_answers_503(self, treasury_schema: str, tmp_path: Path, auth) -> None:
        with TestClient(_app(_settings(tmp_path, "dry_run", treasury_schema))) as client:
            for path in ("transfers", "intents", "balances", "balances/history"):
                assert client.get(f"/api/v1/treasury/{path}", headers=auth).status_code == 503


class TestEndpoints:
    def test_empty_ledger_is_empty_lists_not_errors(self, treasury_client: TestClient, auth) -> None:
        transfers = treasury_client.get("/api/v1/treasury/transfers", headers=auth)
        intents = treasury_client.get("/api/v1/treasury/intents", headers=auth)
        balances = treasury_client.get("/api/v1/treasury/balances", headers=auth)
        history = treasury_client.get("/api/v1/treasury/balances/history", headers=auth)

        assert transfers.status_code == intents.status_code == balances.status_code == history.status_code == 200
        assert transfers.json() == {"items": []}
        assert balances.json() == {"as_of": None, "total": "0", "items": []}

    @pytest.mark.asyncio
    async def test_balances_round_trip_with_clean_money_strings(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_capital_snapshots "
                    "(created_at, venue, currency, total, in_margin, protected_buffer, reserved, in_flight_out, reservable, degraded) "
                    "VALUES (:at, 'binance', 'USDT', 917.52201087, 0, 0, 0, 0, 917.52201087, false)"
                ),
                {"at": T0},
            )
            await session.commit()

        body = treasury_client.get("/api/v1/treasury/balances", headers=auth).json()

        assert body["total"] == "917.52201087"
        item = body["items"][0]
        # The handoff-spec contract: fixed point, trailing zeros trimmed, never
        # "0E-18" - and Decimal-parseable.
        assert item["in_margin"] == "0"
        assert Decimal(item["reservable"]) == Decimal("917.52201087")

        history = treasury_client.get("/api/v1/treasury/balances/history?hours=24&venue=binance", headers=auth).json()
        assert len(history["items"]) == 1

    def test_hours_validation_is_a_422(self, treasury_client: TestClient, auth) -> None:
        assert treasury_client.get("/api/v1/treasury/balances/history?hours=0", headers=auth).status_code == 422


class TestSeededLedger:
    @pytest.mark.asyncio
    async def test_transfers_and_intents_serialise_through_the_dtos(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('t-1', 't-1-key', 'settled', 'binance', 'okx', 'USDT', 'USDT', "
                    " 201.5, 200, 0, 'withdraw', 'open:MMTUSDT', :at, :at)"
                ),
                {"at": T0},
            )
            await session.execute(
                text(
                    "INSERT INTO treasury_funding_intents "
                    "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                    "VALUES ('i-1', 'okx', 'USDT', 200, 'ref', 'fund', 'fulfilled', :at)"
                ),
                {"at": T0},
            )
            await session.commit()

        transfer = treasury_client.get("/api/v1/treasury/transfers", headers=auth).json()["items"][0]
        assert transfer["transfer_id"] == "t-1"
        assert transfer["amount"] == "201.5"
        assert transfer["reason"] == "open:MMTUSDT"
        assert transfer["amount_received"] == "200"
        assert transfer["fee"] == "0"
        assert transfer["received_currency"] == "USDT"

        intent = treasury_client.get("/api/v1/treasury/intents?status=fulfilled", headers=auth).json()["items"][0]
        assert intent["idempotency_key"] == "i-1"
        assert intent["completed_at"] is None

    @pytest.mark.asyncio
    async def test_a_swap_hop_carries_both_currencies(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        # Swaps change currency mid-hop: a received amount without its currency
        # is a number, not a fact.
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('s-1', 's-1-key', 'settled', 'binance', 'binance', 'USDT', 'USDC', "
                    " 329.5, 0, 0, 'swap', 'funding', :at, :at)"
                ),
                {"at": T0},
            )
            await session.commit()

        item = treasury_client.get("/api/v1/treasury/transfers", headers=auth).json()["items"][0]
        assert item["currency"] == "USDT"
        assert item["received_currency"] == "USDC"
        assert item["amount_received"] == "0"

    @pytest.mark.asyncio
    async def test_an_unsettled_hop_has_null_costs(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('f-1', 'f-1-key', 'in_flight', 'binance', 'okx', 'USDT', 'USDT', "
                    " 50, 'withdraw', 'funding', :at, :at)"
                ),
                {"at": T0},
            )
            await session.commit()

        item = treasury_client.get("/api/v1/treasury/transfers?state=in_flight", headers=auth).json()["items"][0]
        assert item["amount_received"] is None
        assert item["fee"] is None

    @pytest.mark.asyncio
    async def test_fees_total_sums_settled_hops_and_nulls_honestly(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            hops = [
                ("sum:0", "settled", "USDT", "USDT", 201.5, 200, "withdraw"),
                ("sum:1", "settled", "USDT", "USDT", 100.3, 100, "withdraw"),
                ("gap:0", "settled", "USDT", "USDC", 329.5, 0, "swap"),
                ("wait:0", "in_flight", "USDT", "USDT", 50, None, "withdraw"),
                ("cap:0", "settled", "USDT", "USDC", 5.146754, 5.144, "swap"),
            ]
            for tid, state, cur, dst, amount, observed, rail in hops:
                await session.execute(
                    text(
                        "INSERT INTO treasury_transfers "
                        "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                        " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                        "VALUES (:tid, :tid, :state, 'binance', 'okx', :cur, :dst, :amount, "
                        " CAST(:observed AS numeric), CAST(:fee AS numeric), :rail, 'funding', :at, :at)"
                    ),
                    {
                        "tid": tid,
                        "state": state,
                        "cur": cur,
                        "dst": dst,
                        "amount": amount,
                        "observed": observed,
                        "fee": (0 if observed is not None else None),
                        "rail": rail,
                        "at": T0,
                    },
                )
            for key in ("sum", "gap", "wait", "cap"):
                await session.execute(
                    text(
                        "INSERT INTO treasury_funding_intents "
                        "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                        "VALUES (:key, 'okx', 'USDT', 100, 'ref', 'fund', 'fulfilled', :at)"
                    ),
                    {"key": key, "at": T0},
                )
            await session.commit()

        items = treasury_client.get("/api/v1/treasury/intents", headers=auth).json()["items"]
        by_key = {i["idempotency_key"]: i["fees_total"] for i in items}
        assert by_key["sum"] == "1.8"
        assert by_key["gap"] is None
        assert by_key["wait"] is None
        assert by_key["cap"] == "0.002754"

    @pytest.mark.asyncio
    async def test_underscore_keys_do_not_cross_aggregate(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        # LIKE would let intent "a_b" swallow the hops of "aXb" (`_` is a
        # metacharacter); the starts_with join must not.
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('aXb:0', 'aXb:0', 'settled', 'binance', 'okx', 'USDT', 'USDT', "
                    " 101.5, 100, 0, 'withdraw', 'funding', :at, :at)"
                ),
                {"at": T0},
            )
            for key in ("a_b", "aXb"):
                await session.execute(
                    text(
                        "INSERT INTO treasury_funding_intents "
                        "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                        "VALUES (:key, 'okx', 'USDT', 100, 'ref', 'fund', 'fulfilled', :at)"
                    ),
                    {"key": key, "at": T0},
                )
            await session.commit()

        items = treasury_client.get("/api/v1/treasury/intents", headers=auth).json()["items"]
        by_key = {i["idempotency_key"]: i["fees_total"] for i in items}
        assert by_key["aXb"] == "1.5"
        assert by_key["a_b"] is None

    @pytest.mark.asyncio
    async def test_venue_dictionary_labels_wallets_and_passes_exchanges(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('v-1', 'v-1-key', 'settled', 'binance', 'self', 'USDT', 'USDT', "
                    " 10, 'withdraw', 'funding', :at, :at)"
                ),
                {"at": T0},
            )
            await session.commit()

        items = treasury_client.get("/api/v1/treasury/venues", headers=auth).json()["items"]
        by_id = {i["venue"]: i for i in items}
        assert by_id["self"]["display_name"] == "Own wallet (Arbitrum)"
        assert by_id["self"]["kind"] == "own_wallet"
        assert by_id["binance"]["display_name"] == "binance"
        assert by_id["binance"]["kind"] == "exchange"

    @pytest.mark.asyncio
    async def test_outcome_answers_did_the_money_arrive(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        """`status` describes the intake, `outcome` the fate of the money."""
        async with treasury_session_factory() as session:
            hops = [
                # delivered: chain binance -> self -> aster, both hops settled
                ("ok:0:hop-0", "settled", "binance", "self", 201.5, 200),
                ("ok:0:hop-1", "settled", "self", "aster", 200, 199.9),
                # dead: swap settled, the hop AIMED at the dest never went
                ("dead:0:hop-0", "settled", "bitget", "bitget", 352.53, 352.11),
                ("dead:0:hop-1", "released", "bitget", "aster", 352.11, None),
                # not terminal yet - the in_flight branch
                ("wait:0", "in_flight", "binance", "aster", 300, None),
            ]
            for tid, state, src, dst, amount, observed in hops:
                await session.execute(
                    text(
                        "INSERT INTO treasury_transfers "
                        "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                        " amount, observed_amount, fee, rail_kind, reason, created_at, updated_at) "
                        "VALUES (:tid, :tid, :state, :src, :dst, 'USDT', 'USDT', :amount, "
                        " CAST(:observed AS numeric), CAST(:fee AS numeric), 'withdraw', 'funding', :at, :at)"
                    ),
                    {
                        "tid": tid,
                        "state": state,
                        "src": src,
                        "dst": dst,
                        "amount": amount,
                        "observed": observed,
                        "fee": (0 if observed is not None else None),
                        "at": T0,
                    },
                )
            for key, status, reason in (
                ("ok", "fulfilled", None),
                ("dead", "fulfilled", None),
                ("wait", "fulfilled", None),
                ("nope", "rejected", "insufficient_reservable"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO treasury_funding_intents "
                        "(idempotency_key, dest_venue, currency, amount, ref, kind, status, reason, created_at) "
                        "VALUES (:key, 'aster', 'USDT', 200, 'ref', 'fund', :status, "
                        " CAST(:reason AS varchar), :at)"
                    ),
                    {"key": key, "status": status, "reason": reason, "at": T0},
                )
            await session.commit()

        items = {
            i["idempotency_key"]: i
            for i in treasury_client.get("/api/v1/treasury/intents", headers=auth).json()["items"]
        }

        assert items["ok"]["outcome"] == "delivered"
        assert items["ok"]["hops_settled"] == 2 and items["ok"]["hops_total"] == 2
        assert items["ok"]["stranded_at"] is None  # an intermediate hop is not stranded money

        assert items["dead"]["status"] == "fulfilled"
        assert items["dead"]["outcome"] == "undelivered"
        assert items["dead"]["stranded_at"] == "bitget"
        assert items["dead"]["stranded_amount"] == "352.11"

        assert items["wait"]["outcome"] == "in_flight"
        assert items["nope"]["outcome"] == "rejected"
        assert items["nope"]["reason"] == "insufficient_reservable"

    @pytest.mark.asyncio
    async def test_a_covered_intent_is_not_an_undelivered_one(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        async with treasury_session_factory() as session:
            for tid, dest, amount in (
                ("covered:0", "bitget", 200),
                ("covered:1", "bitget", 44.48),
            ):
                await session.execute(
                    text(
                        "INSERT INTO treasury_transfers "
                        "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                        " amount, rail_kind, reason, created_at, updated_at) "
                        "VALUES (:tid, :tid, 'released', 'self', :dest, 'USDT', 'USDT', :amount, "
                        " 'withdraw', 'open:LOBSTERUSDT', :at, :at)"
                    ),
                    {"tid": tid, "dest": dest, "amount": amount, "at": T0},
                )
            # A leg with no parent intent at all - a manual sweep.
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('sweep-1', 'sweep-1', 'settled', 'binance', 'okx', 'USDT', 'USDT', 10, "
                    " 'withdraw', 'sweep', :at, :at)"
                ),
                {"at": T0},
            )
            for key, status in (("covered", "fulfilled"), ("noplan", "fulfilled")):
                await session.execute(
                    text(
                        "INSERT INTO treasury_funding_intents "
                        "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                        "VALUES (:key, 'bitget', 'USDT', 244.48, 'open:LOBSTERUSDT', 'entry', :status, :at)"
                    ),
                    {"key": key, "status": status, "at": T0},
                )
            await session.commit()

        intents = {
            i["idempotency_key"]: i
            for i in treasury_client.get("/api/v1/treasury/intents", headers=auth).json()["items"]
        }
        assert intents["covered"]["outcome"] == "covered_on_site"
        assert intents["covered"]["hops_total"] == 2 and intents["covered"]["hops_settled"] == 0
        # Nothing moved, so nothing is stranded - the alarm field stays empty.
        assert intents["covered"]["stranded_at"] is None
        # Fulfilled before a single leg was even planned: same verdict.
        assert intents["noplan"]["hops_total"] == 0
        assert intents["noplan"]["outcome"] == "covered_on_site"

        legs = {
            t["transfer_id"]: t
            for t in treasury_client.get("/api/v1/treasury/transfers", headers=auth).json()["items"]
        }
        assert legs["covered:0"]["intent_key"] == "covered"
        assert legs["covered:0"]["intent_status"] == "fulfilled"
        assert legs["covered:0"]["intent_outcome"] == "covered_on_site"
        # No parent is null, not a guess.
        assert legs["sweep-1"]["intent_key"] is None
        assert legs["sweep-1"]["intent_status"] is None
        assert legs["sweep-1"]["intent_outcome"] is None

    @pytest.mark.asyncio
    async def test_a_leg_belongs_to_the_longest_matching_intent_key(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        # Two intents where one key prefixes the other: the leg belongs to the
        # longer one, and the shorter must not claim it.
        async with treasury_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO treasury_transfers "
                    "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                    " amount, rail_kind, reason, created_at, updated_at) "
                    "VALUES ('k:extra:0', 'k:extra:0', 'settled', 'binance', 'okx', 'USDT', 'USDT', 10, "
                    " 'withdraw', 'funding', :at, :at)"
                ),
                {"at": T0},
            )
            for key, status in (("k", "rejected"), ("k:extra", "fulfilled")):
                await session.execute(
                    text(
                        "INSERT INTO treasury_funding_intents "
                        "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                        "VALUES (:key, 'okx', 'USDT', 10, 'ref', 'fund', :status, :at)"
                    ),
                    {"key": key, "status": status, "at": T0},
                )
            await session.commit()

        leg = treasury_client.get("/api/v1/treasury/transfers", headers=auth).json()["items"][0]
        assert leg["intent_key"] == "k:extra"
        assert leg["intent_status"] == "fulfilled"

    @pytest.mark.asyncio
    async def test_a_chain_whose_rails_failed_is_not_covered(
        self, treasury_client: TestClient, treasury_session_factory, auth
    ) -> None:
        """The counter-example to `covered_on_site`."""
        async with treasury_session_factory() as session:
            for tid in ("broke:0", "broke:1"):
                await session.execute(
                    text(
                        "INSERT INTO treasury_transfers "
                        "(transfer_id, idempotency_key, state, source_venue, dest_venue, currency, dst_currency, "
                        " amount, rail_kind, reason, created_at, updated_at) "
                        "VALUES (:tid, :tid, 'released', 'self', 'binance', 'USDT', 'USDT', 200, "
                        " 'withdraw', 'funding', :at, :at)"
                    ),
                    {"tid": tid, "at": T0},
                )
            await session.execute(
                text(
                    "INSERT INTO treasury_rail_events (transfer_id, kind, reason, created_at) "
                    "VALUES ('broke:0', 'failed', 'gateway_error: self withdraw failed: insufficient funds for gas', :at)"
                ),
                {"at": T0},
            )
            await session.execute(
                text(
                    "INSERT INTO treasury_funding_intents "
                    "(idempotency_key, dest_venue, currency, amount, ref, kind, status, created_at) "
                    "VALUES ('broke', 'binance', 'USDT', 200, 'open:XUSDT', 'entry', 'fulfilled', :at)"
                ),
                {"at": T0},
            )
            await session.commit()

        intents = {
            i["idempotency_key"]: i
            for i in treasury_client.get("/api/v1/treasury/intents", headers=auth).json()["items"]
        }
        assert intents["broke"]["status"] == "fulfilled"
        assert intents["broke"]["outcome"] == "rails_failed"

        legs = {
            t["transfer_id"]: t
            for t in treasury_client.get("/api/v1/treasury/transfers", headers=auth).json()["items"]
        }
        assert legs["broke:0"]["intent_outcome"] == "rails_failed"
