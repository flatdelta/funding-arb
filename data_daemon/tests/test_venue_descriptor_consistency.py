"""Lock the shared ``VenueDescriptor`` CEX facts to the daemon source values."""

from __future__ import annotations

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    CEX_SOURCE_REGISTRY,
    create_cex_source,
)
from shared.venues import VENUES


def _cex_descriptors() -> list[tuple[str, object]]:
    return [(name, desc) for name, desc in VENUES.items() if not desc.is_dex]


def test_every_cex_descriptor_has_a_daemon_source() -> None:
    missing = []
    for name, _ in _cex_descriptors():
        try:
            create_cex_source(name)
        except ValueError:
            missing.append(name)
    assert not missing, f"CEX descriptors with no daemon CEX source: {missing}"


def test_descriptor_ccxt_id_matches_daemon_cex_source() -> None:
    # Only for venues that HAVE a ccxt class; a native-shim CEX declares
    # ccxt_class_id=None and has no ccxt_id to compare against.
    for name, desc in _cex_descriptors():
        klass = CEX_SOURCE_REGISTRY.get(name)
        if klass is None:
            assert desc.ccxt_class_id is None, f"{name}: no ccxt source but ccxt_class_id set"
            continue
        assert desc.ccxt_class_id == klass.ccxt_id, name


def test_descriptor_key_matches_daemon_canonical_exchange_name() -> None:
    # The registry key, the descriptor `name`, and the source's canonical
    # `exchange_name` (the token written to parquet) must all agree - otherwise
    # the bot reads funding rows under a venue token the descriptor doesn't know.
    for name, _ in _cex_descriptors():
        source = create_cex_source(name)  # __init__ does no network I/O
        assert source.exchange_name == name, f"{name}: source.exchange_name={source.exchange_name!r}"


def test_protocol_fixed_interval_matches_daemon_default() -> None:
    # For venues whose funding interval is protocol-fixed (e.g. Backpack=1h),
    # the daemon's `default_interval` fallback must equal the descriptor's fixed
    # value.
    for name, desc in _cex_descriptors():
        if desc.fixed_funding_interval_hours is None:
            continue
        klass = CEX_SOURCE_REGISTRY[name]
        assert klass.default_interval == desc.fixed_funding_interval_hours, name
