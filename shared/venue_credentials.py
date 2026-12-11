from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path


DEFAULT_CREDENTIALS_PATH = Path("config_venue_credentials.json")

# Warn once this far out, then escalate to daily inside the second one.
ALERT_DAYS: tuple[int, int] = (14, 3)


class CredentialRegistryError(ValueError):
    """The registry file exists but does not parse - never silently ignored."""


@dataclass(frozen=True, slots=True)
class VenueCredential:
    """One credential we authenticate with on one venue."""

    venue: str
    kind: str
    identifier: str = ""
    valid_until: date | None = None
    never_expires: bool = False
    issued_at: date | None = None
    scopes: tuple[str, ...] = ()
    note: str = ""

    @property
    def recorded(self) -> bool:
        return self.never_expires or self.valid_until is not None

    def days_left(self, today: date) -> int | None:
        """Whole days until it stops working. None when unrecorded or eternal."""
        if self.valid_until is None:
            return None
        return (self.valid_until - today).days

    def alerts_on(self, today: date, alert_days: Sequence[int] = ALERT_DAYS) -> bool:
        left = self.days_left(today)
        if left is None:
            return False
        if left <= min(alert_days):  # includes already-expired (negative)
            return True
        return left in set(alert_days)


@dataclass(frozen=True, slots=True)
class CredentialReport:
    """What the registry says today, split so nothing hides in an average."""

    expired: tuple[VenueCredential, ...] = ()
    alerting: tuple[VenueCredential, ...] = ()
    ok: tuple[VenueCredential, ...] = ()
    unrecorded: tuple[VenueCredential, ...] = ()
    untracked_venues: tuple[str, ...] = ()

    @property
    def needs_attention(self) -> bool:
        """True when a human should look now."""
        return bool(self.expired or self.alerting)


def _as_date(raw: object, *, field: str, venue: str) -> date | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise CredentialRegistryError(f"{venue}.{field}: expected an ISO date string, got {type(raw).__name__}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise CredentialRegistryError(f"{venue}.{field}: {exc}") from exc


def parse_credentials(raw: object) -> tuple[VenueCredential, ...]:
    """Parse the registry document."""
    if not isinstance(raw, dict):
        raise CredentialRegistryError("registry must be a JSON object")
    entries = raw.get("credentials", [])
    if not isinstance(entries, list):
        raise CredentialRegistryError("'credentials' must be a list")

    out: list[VenueCredential] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise CredentialRegistryError(f"credential entries must be objects, got {type(entry).__name__}")
        venue = str(entry.get("venue", "")).strip().lower()
        if not venue:
            raise CredentialRegistryError("credential entry without a venue")
        never = bool(entry.get("never_expires", False))
        valid_until = _as_date(entry.get("valid_until"), field="valid_until", venue=venue)
        if never and valid_until is not None:
            raise CredentialRegistryError(f"{venue}: never_expires and valid_until are mutually exclusive")
        scopes = entry.get("scopes", [])
        out.append(
            VenueCredential(
                venue=venue,
                kind=str(entry.get("kind", "api_key")),
                identifier=str(entry.get("identifier", "")),
                valid_until=valid_until,
                never_expires=never,
                issued_at=_as_date(entry.get("issued_at"), field="issued_at", venue=venue),
                scopes=tuple(str(s) for s in scopes) if isinstance(scopes, list) else (),
                note=str(entry.get("note", "")),
            )
        )
    return tuple(out)


def load_credentials(path: Path | str = DEFAULT_CREDENTIALS_PATH) -> tuple[VenueCredential, ...]:
    p = Path(path)
    if not p.exists():
        raise CredentialRegistryError(f"no credential registry at {p}")
    try:
        raw = json.loads(p.read_text())
    except json.JSONDecodeError as exc:
        raise CredentialRegistryError(f"{p}: {exc}") from exc
    return parse_credentials(raw)


def build_report(
    credentials: Iterable[VenueCredential],
    *,
    today: date | datetime,
    live_venues: Iterable[str] = (),
    alert_days: Sequence[int] = ALERT_DAYS,
) -> CredentialReport:
    """Bucket the registry against a day, and name the venues it forgot."""
    day = today.date() if isinstance(today, datetime) else today
    creds = tuple(credentials)

    expired, alerting, ok, unrecorded = [], [], [], []
    for cred in creds:
        left = cred.days_left(day)
        if left is None:
            (ok if cred.never_expires else unrecorded).append(cred)
        elif left < 0:
            expired.append(cred)
        elif cred.alerts_on(day, alert_days):
            alerting.append(cred)
        else:
            ok.append(cred)

    known = {c.venue for c in creds}
    untracked = tuple(sorted({str(v).lower() for v in live_venues} - known))

    def _by_urgency(items: list[VenueCredential]) -> tuple[VenueCredential, ...]:
        return tuple(sorted(items, key=lambda c: (c.valid_until or date.max, c.venue)))

    return CredentialReport(
        expired=_by_urgency(expired),
        alerting=_by_urgency(alerting),
        ok=_by_urgency(ok),
        unrecorded=tuple(sorted(unrecorded, key=lambda c: c.venue)),
        untracked_venues=untracked,
    )


def format_report(report: CredentialReport, *, today: date) -> str:
    """One plain-text block - the same body for the log and for Telegram."""
    lines: list[str] = []
    lines.extend(
        f"EXPIRED  {c.venue}: {c.kind} {c.identifier} died {abs(c.days_left(today) or 0)}d ago ({c.valid_until})"
        for c in report.expired
    )
    lines.extend(
        f"EXPIRING {c.venue}: {c.kind} {c.identifier} in {c.days_left(today)}d ({c.valid_until})"
        for c in report.alerting
    )
    lines.extend(
        f"UNKNOWN  {c.venue}: {c.kind} expiry not recorded - {c.note or 'check the venue UI'}"
        for c in report.unrecorded
    )
    if report.untracked_venues:
        lines.append(f"UNTRACKED venues (no registry entry): {', '.join(report.untracked_venues)}")
    lines.extend(
        f"ok       {c.venue}: {c.kind} "
        + ("never expires" if c.never_expires else f"{c.days_left(today)}d left ({c.valid_until})")
        for c in report.ok
    )
    return "\n".join(lines)


__all__ = [
    "ALERT_DAYS",
    "DEFAULT_CREDENTIALS_PATH",
    "CredentialRegistryError",
    "CredentialReport",
    "VenueCredential",
    "build_report",
    "format_report",
    "load_credentials",
    "parse_credentials",
]
