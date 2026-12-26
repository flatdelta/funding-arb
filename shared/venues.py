"""Single source of truth for per-venue *facts* shared across contexts."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class VenueDescriptor:
    """The cross-context facts about one venue."""

    name: str
    """Canonical venue token used everywhere (e.g. ``"binance"``)."""

    is_dex: bool
    """Whether the venue is a DEX. Mirrors the bot profile's ``is_dex`` and the daemon's CEX-vs-DEX
    source split.
    """

    ccxt_class_id: str | None
    """CCXT exchange class id (e.g. ``"binanceusdm"``). Both the bot profile's ``ccxt_class_id`` and
    the daemon source's ``ccxt_id`` read this same value; ``None`` would mean a venue with no CCXT
    class (none currently).
    """

    settles_in_usdc: bool
    """Whether the venue's perps are USDC-margined (Backpack, Hyperliquid, Lighter) rather than
    USDT-margined.
    """

    fixed_funding_interval_hours: int | None
    """Protocol-FIXED funding interval in hours, or ``None`` when the venue publishes a per-symbol /
    variable interval that must be resolved from the API (most CEXes, and aster). This mirrors the
    bot profile field of the same name.
    """

    default_taker_fee: Decimal
    """Taker fee of the venue's entry tier, as a fraction of the notional. The profile's
    ``default_taker_fee`` is what the engine charges when a config names no rate; the api needs the
    same number to put a cost next to a spread and must not import the bot.
    """

    @property
    def quote_currency(self) -> str:
        """``"USDC"`` for USDC-settled venues, else ``"USDT"``."""
        return "USDC" if self.settles_in_usdc else "USDT"


# Registry: one row per venue integrated on both sides
# Keep alphabetical. The key MUST equal the descriptor's ``name``.
VENUES: dict[str, VenueDescriptor] = {
    # apex (Apex Omni): dry_run scan only - funding comes from the daemon's
    # parquet (ApexDexSource, hourly rate -> rate_8h = rate*8), public quotes
    # via CcxtPublicQuoteSource's order-book path (ccxt.apex tickers carry no
    # bid/ask). USDT-settled.
    "apex": VenueDescriptor(
        name="apex",
        is_dex=True,
        ccxt_class_id="apex",
        settles_in_usdc=False,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.0002"),
    ),
    # aster has a CCXT entry (used for public quotes via CcxtPublicQuoteSource),
    # but live trading routes through the native V3 EIP-712 gateway, not CCXT.
    "aster": VenueDescriptor(
        name="aster",
        is_dex=True,
        ccxt_class_id="aster",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.00045"),
    ),
    "backpack": VenueDescriptor(
        name="backpack",
        is_dex=False,
        ccxt_class_id="backpack",
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.0005"),
    ),
    "binance": VenueDescriptor(
        name="binance",
        is_dex=False,
        ccxt_class_id="binanceusdm",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0004"),
    ),
    "bingx": VenueDescriptor(
        name="bingx",
        is_dex=False,
        ccxt_class_id="bingx",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0005"),
    ),
    "bitget": VenueDescriptor(
        name="bitget",
        is_dex=False,
        ccxt_class_id="bitget",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0006"),
    ),
    "bybit": VenueDescriptor(
        name="bybit",
        is_dex=False,
        ccxt_class_id="bybit",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.00055"),
    ),
    # dydx (v4 Cosmos appchain perp DEX): dry_run scan only. Funding from the
    # daemon parquet (DydxSource, v4 indexer REST, hourly nextFundingRate ->
    # rate_8h = rate*8).
    "dydx": VenueDescriptor(
        name="dydx",
        is_dex=True,
        ccxt_class_id="dydx",
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.0005"),
    ),
    # extended (x10 / StarkNet perp DEX): dry_run scan only. The only venue with
    # no ccxt class - ccxt_class_id=None.
    "extended": VenueDescriptor(
        name="extended",
        is_dex=True,
        ccxt_class_id=None,
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.0004"),
    ),
    # edgex (StarkEx perp DEX): dry_run scan only. No ccxt class (like extended)
    # - quotes/tradability/filters via the native EdgexPublicClient adapter.
    "edgex": VenueDescriptor(
        name="edgex",
        is_dex=True,
        ccxt_class_id=None,
        settles_in_usdc=True,
        fixed_funding_interval_hours=4,
        default_taker_fee=Decimal("0.00038"),
    ),
    "coinw": VenueDescriptor(
        name="coinw",
        is_dex=False,
        ccxt_class_id=None,
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0006"),
    ),
    "gate": VenueDescriptor(
        name="gate",
        is_dex=False,
        ccxt_class_id="gate",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0005"),
    ),
    "htx": VenueDescriptor(
        name="htx",
        is_dex=False,
        ccxt_class_id="htx",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0004"),
    ),
    # hyperliquid has a CCXT class (public quotes / dry-run); live trading uses
    # the native HyperliquidGateway, not CCXT. USDC-settled, hourly funding.
    "hyperliquid": VenueDescriptor(
        name="hyperliquid",
        is_dex=True,
        ccxt_class_id="hyperliquid",
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.000432"),
    ),
    "kucoin": VenueDescriptor(
        name="kucoin",
        is_dex=False,
        ccxt_class_id="kucoinfutures",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0006"),
    ),
    "lighter": VenueDescriptor(
        name="lighter",
        is_dex=True,
        ccxt_class_id="lighter",
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0"),
    ),
    # mexc: CEX, dry_run scan only. Daemon collects funding/prices/OI via
    # MexcCexSource (bulk fetch_tickers info.fundingRate - ccxt has no bulk
    # fetch_funding_rates for MEXC). 8h funding, no per-contract interval exposed
    # -> None (daemon 8h default).
    "mexc": VenueDescriptor(
        name="mexc",
        is_dex=False,
        ccxt_class_id="mexc",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0002"),
    ),
    "okx": VenueDescriptor(
        name="okx",
        is_dex=False,
        ccxt_class_id="okx",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0005"),
    ),
    # pacifica (Solana order-book perp DEX): dry_run scan only. Funding from
    # the daemon parquet (PacificaDexSource, true hourly rate).
    "pacifica": VenueDescriptor(
        name="pacifica",
        is_dex=True,
        ccxt_class_id="pacifica",
        settles_in_usdc=True,
        fixed_funding_interval_hours=1,
        default_taker_fee=Decimal("0.0004"),
    ),
    "phemex": VenueDescriptor(
        name="phemex",
        is_dex=False,
        ccxt_class_id="phemex",
        settles_in_usdc=False,
        fixed_funding_interval_hours=None,
        default_taker_fee=Decimal("0.0006"),
    ),
}


def descriptor_for(name: str) -> VenueDescriptor:
    """Return the descriptor for ``name`` or raise ``KeyError``."""
    try:
        return VENUES[name]
    except KeyError:
        raise KeyError(f"no VenueDescriptor for {name!r}; known: {sorted(VENUES)}") from None


def try_descriptor_for(name: str) -> VenueDescriptor | None:
    """Return the descriptor for ``name``, or ``None`` if not registered."""
    return VENUES.get(name)
