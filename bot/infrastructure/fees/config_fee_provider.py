"""ConfigFeeProvider - resolves fees from a static config dict."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.services.config import FeeSchedule
from bot.domain.value_objects.percentages import FeeRate
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.profiles import all_profiles


class ConfigFeeProvider:
    def __init__(
        self,
        schedules: dict[Exchange, FeeSchedule],
        *,
        default: FeeSchedule | None = None,
    ) -> None:
        self._schedules = schedules
        self._default = default or FeeSchedule(
            maker=FeeRate.from_bps(5),
            taker=FeeRate.from_bps(5),
        )

    def get_fees(self, exchange: Exchange) -> FeeSchedule:
        return self._schedules.get(exchange, self._default)

    # Factory from legacy config dict

    @classmethod
    def from_raw_config(cls, cfg: dict) -> ConfigFeeProvider:
        """Build from a raw config dict, falling back to profile defaults."""
        schedules: dict[Exchange, FeeSchedule] = {}

        # Seed every registered profile with its declared defaults so a venue
        # with no config-side override still gets the right rate.
        for name, profile in all_profiles().items():
            schedules[Exchange(name)] = FeeSchedule(
                maker=FeeRate(profile.default_maker_fee),
                taker=FeeRate(profile.default_taker_fee),
            )

        # Per-venue overrides from raw config - DEX block.
        dex_maker = cfg.get("dex_maker_fees", {})
        dex_taker = cfg.get("dex_taker_fees", {})
        for name in set(list(dex_maker.keys()) + list(dex_taker.keys())):
            existing = schedules.get(Exchange(name))
            maker = Decimal(str(dex_maker.get(name, existing.maker.fraction if existing else 0)))
            taker = Decimal(str(dex_taker.get(name, existing.taker.fraction if existing else 0)))
            schedules[Exchange(name)] = FeeSchedule(
                maker=FeeRate(maker),
                taker=FeeRate(taker),
            )

        # Per-venue overrides - CEX block (taker-only knob, maker stays at the
        # profile default unless explicitly listed via dex_maker_fees).
        cex_taker = cfg.get("cex_taker_fees", {})
        for name, taker_val in cex_taker.items():
            existing = schedules.get(Exchange(name))
            maker_default = existing.maker.fraction if existing else Decimal("0.0002")
            schedules[Exchange(name)] = FeeSchedule(
                maker=FeeRate(maker_default),
                taker=FeeRate(Decimal(str(taker_val))),
            )

        return cls(schedules)
