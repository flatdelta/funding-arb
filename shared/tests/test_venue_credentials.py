from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from shared.venue_credentials import (
    ALERT_DAYS,
    CredentialRegistryError,
    VenueCredential,
    build_report,
    format_report,
    load_credentials,
    parse_credentials,
)


TODAY = date(2026, 8, 25)


def _cred(venue: str = "aster", **kw: object) -> VenueCredential:
    return VenueCredential(venue=venue, kind=kw.pop("kind", "agent_wallet"), **kw)  # type: ignore[arg-type]


# the three states stay three


def test_a_date_is_recorded() -> None:
    cred = _cred(valid_until=date(2027, 8, 25))
    assert cred.recorded is True
    assert cred.days_left(TODAY) == 365


def test_never_expires_is_recorded_and_has_no_countdown() -> None:
    cred = _cred(never_expires=True)
    assert cred.recorded is True
    assert cred.days_left(TODAY) is None


def test_absent_expiry_is_not_the_same_as_eternal() -> None:
    """The whole point of the file: 'we have not checked' must never read as 'it does not expire'."""
    cred = _cred()
    assert cred.recorded is False
    assert cred.days_left(TODAY) is None
    assert cred.alerts_on(TODAY) is False

    report = build_report([cred], today=TODAY)
    assert report.unrecorded == (cred,)
    assert report.ok == ()
    assert report.needs_attention is False


# alert cadence: once at 14, daily inside 3


@pytest.mark.parametrize(
    ("days", "alerts"),
    [
        (400, False),
        (15, False),
        (14, True),  # the single early warning
        (13, False),  # ...then silence, so day 14 is not trained away
        (4, False),
        (3, True),  # escalation begins
        (1, True),
        (0, True),  # dies today
        (-1, True),  # already dead
    ],
)
def test_alert_cadence(days: int, alerts: bool) -> None:
    from datetime import timedelta

    cred = _cred(valid_until=TODAY + timedelta(days=days))
    assert cred.alerts_on(TODAY) is alerts


def test_alert_days_are_the_documented_pair() -> None:
    assert ALERT_DAYS == (14, 3)


def test_report_splits_expired_from_expiring() -> None:
    dead = _cred("aster", valid_until=date(2026, 8, 20))
    soon = _cred("hyperliquid", valid_until=date(2026, 8, 28))
    fine = _cred("binance", kind="api_key", valid_until=date(2027, 1, 1))

    report = build_report([dead, soon, fine], today=TODAY)

    assert report.expired == (dead,)
    assert report.alerting == (soon,)
    assert report.ok == (fine,)
    assert report.needs_attention is True


def test_report_accepts_a_datetime_and_uses_its_day() -> None:
    cred = _cred(valid_until=date(2026, 8, 28))
    report = build_report([cred], today=datetime(2026, 8, 25, 23, 59, tzinfo=UTC))
    assert report.alerting == (cred,)


def test_report_orders_by_urgency() -> None:
    later = _cred("bybit", valid_until=date(2026, 8, 22))
    sooner = _cred("aster", valid_until=date(2026, 8, 20))
    assert build_report([later, sooner], today=TODAY).expired == (sooner, later)


# the gap the registry itself can have


def test_live_venues_without_an_entry_are_named() -> None:
    """Nine of eleven live venues had no recorded credential the day this was written."""
    report = build_report(
        [_cred("aster", valid_until=date(2027, 8, 25))],
        today=TODAY,
        live_venues=["binance", "okx", "ASTER"],
    )
    assert report.untracked_venues == ("binance", "okx")
    assert report.needs_attention is False


def test_parse_reads_the_public_halves() -> None:
    (cred,) = parse_credentials(
        {
            "credentials": [
                {
                    "venue": "Aster",
                    "kind": "agent_wallet",
                    "identifier": "0xabc",
                    "issued_at": "2026-08-25",
                    "valid_until": "2027-08-25",
                    "scopes": ["read", "withdraw"],
                    "note": "365d",
                }
            ]
        }
    )
    assert (cred.venue, cred.identifier, cred.valid_until) == ("aster", "0xabc", date(2027, 8, 25))
    assert cred.issued_at == date(2026, 8, 25)
    assert cred.scopes == ("read", "withdraw")


def test_parse_defaults_a_bare_entry() -> None:
    (cred,) = parse_credentials({"credentials": [{"venue": "lighter"}]})
    assert (cred.kind, cred.identifier, cred.scopes, cred.recorded) == ("api_key", "", (), False)


def test_parse_ignores_a_malformed_scopes_field() -> None:
    (cred,) = parse_credentials({"credentials": [{"venue": "okx", "scopes": "read"}]})
    assert cred.scopes == ()


def test_parse_defaults_a_missing_credentials_key() -> None:
    assert parse_credentials({}) == ()


@pytest.mark.parametrize(
    ("doc", "match"),
    [
        ([], "must be a JSON object"),
        ({"credentials": {"aster": {}}}, "must be a list"),
        ({"credentials": ["aster"]}, "must be objects"),
        ({"credentials": [{}]}, "without a venue"),
        ({"credentials": [{"venue": "aster", "valid_until": 2027}]}, "ISO date string"),
        ({"credentials": [{"venue": "aster", "valid_until": "2027-13-01"}]}, "valid_until"),
        ({"credentials": [{"venue": "aster", "issued_at": "yesterday"}]}, "issued_at"),
        (
            {"credentials": [{"venue": "aster", "never_expires": True, "valid_until": "2027-01-01"}]},
            "mutually exclusive",
        ),
    ],
)
def test_a_registry_we_cannot_read_raises(doc: object, match: str) -> None:
    with pytest.raises(CredentialRegistryError, match=match):
        parse_credentials(doc)


def test_load_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(CredentialRegistryError, match="no credential registry"):
        load_credentials(tmp_path / "absent.json")


def test_load_unparsable_file_raises(tmp_path: Path) -> None:
    p = tmp_path / "creds.json"
    p.write_text("{not json")
    with pytest.raises(CredentialRegistryError):
        load_credentials(p)


def test_load_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "creds.json"
    p.write_text(json.dumps({"credentials": [{"venue": "aster", "valid_until": "2027-08-25"}]}))
    assert load_credentials(p)[0].valid_until == date(2027, 8, 25)


# the shipped registry is itself valid


def test_the_committed_registry_parses_and_knows_aster() -> None:
    creds = load_credentials(Path(__file__).resolve().parents[2] / "config_venue_credentials.json")
    aster = next(c for c in creds if c.venue == "aster")
    assert aster.valid_until == date(2027, 8, 25)
    assert aster.identifier.startswith("0x")


# the rendered block


def test_format_names_every_bucket() -> None:
    report = build_report(
        [
            _cred("aster", valid_until=date(2026, 8, 20)),
            _cred("hyperliquid", valid_until=date(2026, 8, 28)),
            _cred("lighter"),
            _cred("edgex", never_expires=True),
            _cred("bybit", kind="api_key", valid_until=date(2027, 1, 1)),
        ],
        today=TODAY,
        live_venues=["binance"],
    )

    text = format_report(report, today=TODAY)

    assert "EXPIRED  aster" in text and "died 5d ago" in text
    assert "EXPIRING hyperliquid" in text and "in 3d" in text
    assert "UNKNOWN  lighter" in text and "check the venue UI" in text
    assert "UNTRACKED venues (no registry entry): binance" in text
    assert "edgex: agent_wallet never expires" in text
    assert "bybit: api_key 129d left" in text


def test_format_uses_the_note_when_there_is_one() -> None:
    report = build_report([_cred("hyperliquid", note="read it off the HL UI")], today=TODAY)
    assert "read it off the HL UI" in format_report(report, today=TODAY)
