"""Round-trip tests for the cross-process JSON contracts."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import orjson
import pytest

from data_daemon.domain.models import Heartbeat
from data_daemon.infrastructure.persistence.json_heartbeat_writer import (
    JsonHeartbeatWriter,
)
from shared.json_contracts import (
    BotHeartbeatSnapshot,
    EntryCandidate,
    EntryScanSnapshot,
    GateStateSnapshot,
    HaltSwitchSnapshot,
    HeartbeatSnapshot,
    KillSwitchSnapshot,
    PreLiqSnapshot,
    bot_heartbeat_from_payload,
    bot_heartbeat_to_payload,
    entry_scan_from_payload,
    entry_scan_path,
    entry_scan_to_payload,
    gate_state_from_payload,
    gate_state_to_payload,
    heartbeat_from_payload,
    heartbeat_to_payload,
)


_TS = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
_TS_ISO = _TS.isoformat()


# Heartbeat


class TestHeartbeatRoundTrip:
    def test_minimal_heartbeat_roundtrips(self) -> None:
        original = HeartbeatSnapshot(ts=_TS_ISO, tick=42, cex=["binance"], dex=["aster"])
        recovered = heartbeat_from_payload(heartbeat_to_payload(original))
        assert recovered == original

    def test_rate_budget_rides_the_wire_when_set(self) -> None:
        """{venue: {used, limit, pct, at}} - emitted only when the daemon has readings, absent
        otherwise (additive rollout).
        """
        budget = {"binance": {"used": 777.0, "limit": 2400.0, "pct": 32.4, "at": _TS_ISO}}
        original = HeartbeatSnapshot(ts=_TS_ISO, tick=42, cex=["binance"], dex=[], rate_budget=budget)

        payload = heartbeat_to_payload(original)

        assert payload["rate_budget"] == budget
        assert heartbeat_from_payload(payload) == original
        bare = heartbeat_to_payload(HeartbeatSnapshot(ts=_TS_ISO, tick=1))
        assert "rate_budget" not in bare

    def test_a_venue_missing_a_number_is_dropped_not_zeroed(self) -> None:
        # An absent venue means unmetered; a zero would read as "budget free"
        # and silence the alert this field exists to feed.
        payload = {
            "ts": _TS_ISO,
            "tick": 1,
            "rate_budget": {
                "binance": {"used": 5.0, "limit": 2400.0, "pct": 0.2, "at": _TS_ISO},
                "okx": {"at": _TS_ISO},  # no counter -> not a reading
            },
        }
        recovered = heartbeat_from_payload(payload)
        assert recovered is not None
        assert set(recovered.rate_budget or {}) == {"binance"}

    def test_every_writer_field_survives_the_parser(self) -> None:
        """A field added to the snapshot must round-trip, or say why."""
        populated = HeartbeatSnapshot(
            ts=_TS_ISO,
            tick=7,
            cex=["binance"],
            dex=["aster"],
            errors_last_hour={"binance": {"rate_limit": 1}},
            errors_by_window={"1h": {"binance": {"rate_limit": 1}}},
            rate_budget={"binance": {"used": 5.0, "limit": 2400.0, "pct": 0.2, "at": _TS_ISO}},
            phase="liquidity",
            phase_started_at=_TS_ISO,
            phase_overruns=3,
            last_overrun_phase="liquidity",
            last_overrun_ts=_TS_ISO,
        )
        # Every field is non-default, so anything the parser drops shows up as
        # a difference rather than as a matching default.
        for f in dataclasses.fields(populated):
            assert getattr(populated, f.name) not in (None, [], {}), (
                f"{f.name} is unpopulated in this fixture - extend it, or the "
                f"round trip below cannot tell 'dropped' from 'defaulted'"
            )
        assert heartbeat_from_payload(heartbeat_to_payload(populated)) == populated

    def test_full_heartbeat_roundtrips(self) -> None:
        original = HeartbeatSnapshot(
            ts=_TS_ISO,
            tick=99,
            cex=["binance", "okx"],
            dex=["aster", "lighter"],
            errors_last_hour={"binance": {"rate_limit": 2, "timeout": 0}},
            errors_by_window={
                "1h": {"binance": {"rate_limit": 2}},
                "24h": {"binance": {"rate_limit": 14}},
            },
        )
        recovered = heartbeat_from_payload(heartbeat_to_payload(original))
        assert recovered == original

    def test_writer_emits_canonical_payload(self, tmp_path: Path) -> None:
        """Daemon's JsonHeartbeatWriter must produce a payload that ``heartbeat_from_payload`` parses
        back to an equal snapshot.
        """
        path = tmp_path / "daemon_heartbeat.json"
        writer = JsonHeartbeatWriter(str(path))
        original = Heartbeat(
            ts=_TS_ISO,
            tick=7,
            cex=["okx"],
            dex=["aster"],
            errors_last_hour={"okx": {"rate_limit": 1, "timeout": 0, "validation": 0, "generic": 0}},
        )
        writer.write(original)

        on_disk = orjson.loads(path.read_bytes())
        recovered = heartbeat_from_payload(on_disk)
        assert recovered == original

    def test_optional_blocks_omitted_on_wire_when_unset(self) -> None:
        """``errors_last_hour`` / ``errors_by_window`` stay out of the payload when ``None`` so older
        readers see the legacy 4-field shape.
        """
        snapshot = HeartbeatSnapshot(ts=_TS_ISO, tick=1)
        payload = heartbeat_to_payload(snapshot)
        assert "errors_last_hour" not in payload
        assert "errors_by_window" not in payload

    def test_malformed_payload_returns_none(self) -> None:
        assert heartbeat_from_payload({}) is None
        assert heartbeat_from_payload({"ts": _TS_ISO}) is None  # missing tick
        assert heartbeat_from_payload({"ts": 12345, "tick": 1}) is None  # ts not a string
        assert heartbeat_from_payload("not a dict") is None

    def test_extra_fields_ignored(self) -> None:
        """Forward-compat: a daemon that learns to write a new optional field doesn't break older
        readers.
        """
        payload = {
            "ts": _TS_ISO,
            "tick": 1,
            "cex": [],
            "dex": [],
            "future_field_we_dont_know_yet": {"foo": 1},
        }
        recovered = heartbeat_from_payload(payload)
        assert recovered is not None
        assert recovered.tick == 1


# Gate state


class TestGateStateRoundTrip:
    def test_full_gate_state_roundtrips(self) -> None:
        original = GateStateSnapshot(
            kill_switch=KillSwitchSnapshot(active=True, since=_TS, reason="manual"),
            halt_switch=HaltSwitchSnapshot(halted=False, since=None, reason=None),
            pre_liq=PreLiqSnapshot(threshold=0.4, last_check_at=_TS, current_max_margin_ratio=0.32),
        )
        recovered = gate_state_from_payload(gate_state_to_payload(original))
        assert recovered == original

    def test_partial_payload_pre_liq_missing_parses(self) -> None:
        recovered = gate_state_from_payload(
            {
                "kill_switch": {"active": False, "since": None, "reason": None},
                "halt_switch": {"halted": False, "since": None, "reason": None},
            }
        )
        assert recovered is not None
        assert recovered.kill_switch is not None
        assert recovered.halt_switch is not None
        assert recovered.pre_liq is None

    def test_malformed_block_silently_drops_block_only(self) -> None:
        """Block parse failure must not take down sibling blocks."""
        recovered = gate_state_from_payload(
            {
                "kill_switch": {"active": False, "since": None, "reason": None},
                "halt_switch": {"halted": False, "since": None, "reason": None},
                "pre_liq": {"threshold": 0.4, "last_check_at": "not-an-iso-string"},
            }
        )
        assert recovered is not None
        assert recovered.kill_switch is not None
        assert recovered.halt_switch is not None
        assert recovered.pre_liq is None

    def test_top_level_non_dict_returns_none(self) -> None:
        assert gate_state_from_payload(None) is None
        assert gate_state_from_payload([1, 2]) is None
        assert gate_state_from_payload("string") is None

    def test_writer_emits_only_present_blocks(self) -> None:
        """``gate_state_to_payload`` must skip ``None`` blocks so the wire is the same shape as what
        the legacy bot wrote (no nullable keys).
        """
        partial = GateStateSnapshot(
            kill_switch=KillSwitchSnapshot(active=False, since=None, reason=None),
            halt_switch=HaltSwitchSnapshot(halted=False, since=None, reason=None),
            pre_liq=None,
        )
        payload = gate_state_to_payload(partial)
        assert "kill_switch" in payload
        assert "halt_switch" in payload
        assert "pre_liq" not in payload

    def test_kill_switch_invalid_active_drops_block(self) -> None:
        """Type mismatch on a required field invalidates the block but not the snapshot."""
        recovered = gate_state_from_payload(
            {
                "kill_switch": {"active": "yes", "since": None, "reason": None},
                "halt_switch": {"halted": False, "since": None, "reason": None},
                "pre_liq": {
                    "threshold": 0.4,
                    "last_check_at": _TS_ISO,
                    "current_max_margin_ratio": 0.1,
                },
            }
        )
        assert recovered is not None
        assert recovered.kill_switch is None  # "yes" is not a bool
        assert recovered.halt_switch is not None
        assert recovered.pre_liq is not None


# Bot heartbeat


class TestBotHeartbeatRoundTrip:
    def test_full_snapshot_round_trips(self) -> None:
        original = BotHeartbeatSnapshot(
            ts=_TS_ISO,
            state="running",
            detail=None,
            loop_tick=42,
            uptime_seconds=3600,
            version="1.4.2",
            phase_timeouts=3,
            last_phase_timeout_ts=_TS_ISO,
            last_phase_timeout_phase="scan",
        )
        recovered = bot_heartbeat_from_payload(bot_heartbeat_to_payload(original))
        assert recovered == original

    def test_minimal_snapshot_round_trips(self) -> None:
        # A writer that emits only the required fields still parses; the
        # optional telemetry comes back as None.
        original = BotHeartbeatSnapshot(ts=_TS_ISO, state="starting")
        payload = bot_heartbeat_to_payload(original)
        assert payload == {"ts": _TS_ISO, "state": "starting"}
        assert bot_heartbeat_from_payload(payload) == original

    def test_error_state_carries_detail(self) -> None:
        original = BotHeartbeatSnapshot(ts=_TS_ISO, state="error", detail="boom")
        recovered = bot_heartbeat_from_payload(bot_heartbeat_to_payload(original))
        assert recovered is not None
        assert recovered.state == "error"
        assert recovered.detail == "boom"

    def test_rejects_structural_problems(self) -> None:
        assert bot_heartbeat_from_payload("not a dict") is None
        assert bot_heartbeat_from_payload({"state": "running"}) is None  # missing ts
        assert bot_heartbeat_from_payload({"ts": _TS_ISO}) is None  # missing state
        assert bot_heartbeat_from_payload({"ts": 123, "state": "running"}) is None  # ts not str
        assert bot_heartbeat_from_payload({"ts": _TS_ISO, "state": 5}) is None  # state not str

    def test_malformed_optional_fields_coerce_to_none(self) -> None:
        recovered = bot_heartbeat_from_payload(
            {
                "ts": _TS_ISO,
                "state": "running",
                "detail": 99,  # not a str
                "loop_tick": "not-int",  # not an int
                "uptime_seconds": True,  # bool excluded
                "version": None,
                "phase_timeouts": "many",  # not an int
                "last_phase_timeout_ts": 123,  # not a str
                "last_phase_timeout_phase": [],  # not a str
            }
        )
        assert recovered is not None
        assert recovered.detail is None
        assert recovered.loop_tick is None
        assert recovered.uptime_seconds is None
        assert recovered.version is None
        assert recovered.phase_timeouts is None
        assert recovered.last_phase_timeout_ts is None
        assert recovered.last_phase_timeout_phase is None


# Module exports


class TestModuleSurface:
    def test_back_compat_aliases(self) -> None:
        """Existing import paths (``data_daemon.domain.models.Heartbeat``,
        ``bot.application.dto.gate_state.*``) must still resolve to the shared canonical types.
        """
        from bot.application.dto import gate_state as bot_dto

        assert bot_dto.GateStateSnapshot is GateStateSnapshot
        assert bot_dto.KillSwitchSnapshot is KillSwitchSnapshot
        assert Heartbeat is HeartbeatSnapshot


@pytest.mark.parametrize("label", ["1h", "4h", "24h", "7d"])
def test_heartbeat_window_labels_preserved(label: str) -> None:
    snapshot = HeartbeatSnapshot(
        ts=_TS_ISO,
        tick=1,
        errors_by_window={label: {"binance": {"rate_limit": 3}}},
    )
    recovered = heartbeat_from_payload(heartbeat_to_payload(snapshot))
    assert recovered is not None
    assert recovered.errors_by_window == {label: {"binance": {"rate_limit": 3}}}


class TestRateBudgetMalformedShapes:
    def test_non_string_venue_and_non_dict_block_are_skipped(self) -> None:
        # A key that is not a venue name and a block that is not a block are
        # dropped row-wise - the good venue survives alone.
        payload = {
            "ts": _TS_ISO,
            "tick": 1,
            "rate_budget": {
                123: {"used": 1.0, "limit": 10.0, "pct": 10.0, "at": _TS_ISO},
                "okx": "not-a-dict",
                "binance": {"used": 5.0, "limit": 2400.0, "pct": 0.2, "at": _TS_ISO},
            },
        }
        recovered = heartbeat_from_payload(payload)
        assert recovered is not None
        assert set(recovered.rate_budget or {}) == {"binance"}


def test_gate_state_new_fields_round_trip() -> None:
    from datetime import UTC, datetime

    from shared.json_contracts import (
        GateStateSnapshot,
        HaltSwitchSnapshot,
        KillSwitchSnapshot,
        PreLiqSnapshot,
        gate_state_from_payload,
        gate_state_to_payload,
    )

    t0 = datetime(2026, 8, 5, 10, 0, tzinfo=UTC)
    snap = GateStateSnapshot(
        kill_switch=KillSwitchSnapshot(
            active=True,
            since=t0,
            reason="lighter: free_margin=0.00 < min 360",
            reasons=("lighter: free_margin=0.00 < min 360", "bingx: margin_ratio=0.830 > 0.75"),
        ),
        halt_switch=HaltSwitchSnapshot(halted=False, since=None, reason=None),
        pre_liq=PreLiqSnapshot(
            threshold=0.75,
            last_check_at=t0,
            current_max_margin_ratio=0.83,
            unsafe_exchanges=("bingx", "lighter"),
        ),
    )
    back = gate_state_from_payload(gate_state_to_payload(snap))
    assert back is not None
    assert back.kill_switch.reasons == snap.kill_switch.reasons
    assert back.kill_switch.since == t0
    assert back.pre_liq.unsafe_exchanges == ("bingx", "lighter")


def test_gate_state_old_payload_without_new_keys_still_parses() -> None:
    from shared.json_contracts import gate_state_from_payload

    old = {
        "kill_switch": {"active": True, "since": None, "reason": "x"},
        "halt_switch": {"halted": False, "since": None, "reason": None},
        "pre_liq": {"threshold": 0.75, "last_check_at": "2026-08-05T10:00:00+00:00", "current_max_margin_ratio": 0.8},
    }
    snap = gate_state_from_payload(old)
    assert snap is not None
    assert snap.kill_switch.reasons == ()
    assert snap.pre_liq.unsafe_exchanges == ()


# Latest-prices snapshot


class TestLatestPricesContract:
    def test_round_trip(self):
        from shared.json_contracts import (
            LatestPriceEntry,
            LatestPricesSnapshot,
            latest_prices_from_payload,
            latest_prices_to_payload,
        )

        snap = LatestPricesSnapshot(
            ts="2026-08-17T12:00:00+00:00",
            prices=[
                LatestPriceEntry("BTCUSDT", "binance", 63000.0, "2026-08-17T11:59:58+00:00"),
                LatestPriceEntry("ZBTUSDT", "aster", 0.086, None),
            ],
        )

        assert latest_prices_from_payload(latest_prices_to_payload(snap)) == snap
        # Absent price_time is ABSENT on the wire, not null-padded.
        assert "price_time" not in latest_prices_to_payload(snap)["prices"][1]

    def test_structural_garbage_is_none_not_an_exception(self):
        from shared.json_contracts import latest_prices_from_payload

        assert latest_prices_from_payload(None) is None
        assert latest_prices_from_payload({"ts": 5, "prices": []}) is None
        assert latest_prices_from_payload({"ts": "x", "prices": "nope"}) is None
        assert latest_prices_from_payload({"ts": "x", "prices": [42]}) is None
        assert latest_prices_from_payload({"ts": "x", "prices": [{"symbol": "A"}]}) is None


# Entry scan


def _entry_scan(**changes: Any) -> EntryScanSnapshot:
    return dataclasses.replace(
        EntryScanSnapshot(
            ts="2026-12-26T12:00:00+00:00",
            coins=3,
            venue_pairs=2,
            dropped={"tradability": 4, "low_avg_spread": 1},
            candidates=(
                EntryCandidate(
                    symbol="ABCUSDT",
                    long_exchange="aster",
                    short_exchange="okx",
                    score=0.61,
                    expected_net_usd=1.5,
                    outcome="unsafe_margin",
                    venues=("okx",),
                ),
            ),
            holding=1,
            max_positions=6,
            min_score=0.55,
            min_history_hours=14.0,
            min_spread_8h=0.00175,
            max_spread_8h=None,
        ),
        **changes,
    )


@pytest.mark.parametrize("cap", [None, 0.0027])
def test_entry_scan_survives_the_file(cap: float | None) -> None:
    scan = _entry_scan(max_spread_8h=cap)
    assert entry_scan_from_payload(json.loads(json.dumps(entry_scan_to_payload(scan)))) == scan


@pytest.mark.parametrize(
    "broken",
    [
        [],
        {},
        {"ts": "yesterday"},
        {"dropped": [1]},
        {"candidates": [{"symbol": "ABCUSDT", "venues": []}]},
    ],
)
def test_an_entry_scan_file_of_another_shape_is_none(broken: Any) -> None:
    payload = {**entry_scan_to_payload(_entry_scan()), **broken} if broken else broken
    assert entry_scan_from_payload(payload) is None


def test_the_entry_scan_file_sits_next_to_the_gate_state() -> None:
    gate = Path("data_ccxt/bot_gate_state_dry_run.json")
    assert entry_scan_path(gate) == Path("data_ccxt/bot_gate_state_dry_run.entry_scan.json")
