"""Applies hard, non-negotiable filters to a list of PairStats. Anything that fails even one of these
is dropped entirely; the scorer then ranks the rest on soft tradeoffs.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal

from structlog import get_logger

from bot.domain.entities.pair_stats import PairStats
from bot.domain.services.config import FilterConfig


logger = get_logger()


# Legs of a real pair quote within a few percent of each other; a factor beyond
# this is a different instrument (denomination mismatch), not a tradable
# spread. Deliberately loose - the smallest real mismatch we have seen is
# 1000x, and a legitimate pair never approaches 5x.
_MAX_LEG_PRICE_RATIO = Decimal("5")


class OpportunityFilter:
    """Pure filter - stateless; construction holds only the threshold config."""

    def __init__(self, config: FilterConfig) -> None:
        self._cfg = config

    def apply(self, opportunities: Iterable[PairStats]) -> Sequence[PairStats]:
        """Return only the opportunities that pass every hard filter."""
        return self.attribute(opportunities)[0]

    def attribute(self, opportunities: Iterable[PairStats]) -> tuple[Sequence[PairStats], dict[str, int]]:
        """The opportunities that pass, and how many each rule rejected."""
        out: list[PairStats] = []
        rejects: dict[str, int] = {
            "low_history": 0,
            "low_avg_spread": 0,
            "high_avg_spread": 0,
            "low_stability": 0,
            "high_spread_decay": 0,
            "low_current_vs_avg": 0,
            "funding_asymmetry": 0,
            "quantized_funding_baseline": 0,
            "entry_basis_too_wide": 0,
            "leg_price_mismatch": 0,
        }
        considered = 0
        for p in opportunities:
            considered += 1
            reason = self._reject_reason(p)
            if reason is not None:
                rejects[reason] += 1
                continue
            out.append(p)
        if considered:
            logger.info(
                "phase3_attribution",
                considered=considered,
                passed=len(out),
                **rejects,
            )
        return out, rejects

    def _reject_reason(self, p: PairStats) -> str | None:
        """Return None if pair passes; otherwise the failing-rule name."""
        cfg = self._cfg
        # Denomination mismatch, checked first because it invalidates every
        # number downstream. The same token is quoted under different
        # denominations on different venues (binance lists 1000CAT while mexc
        # lists CAT), and our dataset can end up holding both under one symbol:
        # CATUSDT reads 0.000001 on mexc and 802-1070 on bitget.
        long_px, short_px = p.long_price.value, p.short_price.value
        if max(long_px, short_px) / min(long_px, short_px) > _MAX_LEG_PRICE_RATIO:
            return "leg_price_mismatch"
        if p.data_hours < cfg.min_rate_history_hours:
            return "low_history"
        if p.avg_spread_apr_3d.fraction < cfg.min_avg_spread_3d_apr.fraction:
            return "low_avg_spread"
        if cfg.max_avg_spread_3d_apr is not None and (
            p.avg_spread_apr_3d.fraction > cfg.max_avg_spread_3d_apr.fraction
        ):
            return "high_avg_spread"
        if p.stability_3d.fraction < cfg.min_rate_stability_3d.fraction:
            return "low_stability"
        # Spread decay: reject if too much decay from 4h peak. 1.0 threshold =
        # disabled.
        if p.spread_decay_4h.fraction > cfg.max_spread_decay_4h.fraction:
            return "high_spread_decay"
        # Current vs average: reject if current rate is dead but 3d average is
        # still high (average hasn't caught up to the collapse yet). Only
        # applies when avg > 0 and current >= 0.
        if cfg.current_vs_avg_min_ratio > 0 and p.avg_spread_apr_3d.fraction > 0:
            current_apr = p.current_spread.apr.fraction
            if current_apr >= 0:
                ratio = current_apr / p.avg_spread_apr_3d.fraction
                if ratio < cfg.current_vs_avg_min_ratio:
                    return "low_current_vs_avg"
        # R2: funding asymmetry guard.
        if cfg.max_funding_asymmetry_ratio is not None:
            l_abs = abs(p.current_spread.long_rate.hourly)
            s_abs = abs(p.current_spread.short_rate.hourly)
            max_r = max(l_abs, s_abs)
            min_r = min(l_abs, s_abs)
            if min_r == 0:
                if max_r > 0:
                    # One leg has zero rate - infinite asymmetry.
                    return "funding_asymmetry"
            elif max_r / min_r >= cfg.max_funding_asymmetry_ratio:
                return "funding_asymmetry"
        # Quantized-funding baseline-floor. A leg on a venue that reports
        # funding on a coarse grid (lighter) is a low-resolution signal when it
        # sits on a baseline value, so the computed spread fakes an edge.
        floor = cfg.quantized_funding_min_apr.fraction
        if floor > 0 and cfg.quantized_funding_venues:
            for venue_name, leg_rate in (
                (p.pair.long_exchange.name, p.current_spread.long_rate),
                (p.pair.short_exchange.name, p.current_spread.short_rate),
            ):
                if venue_name in cfg.quantized_funding_venues and abs(leg_rate.apr.fraction) < floor:
                    return "quantized_funding_baseline"
        # entry_basis is signed; a less-negative number is better
        if p.entry_basis.fraction < cfg.max_entry_spread_pct.fraction:  # pragma: no cover - entry-basis tail guard
            return "entry_basis_too_wide"
        return None

    def _passes(self, p: PairStats) -> bool:  # pragma: no cover - backward-compat shim
        """Backward-compat shim - kept for any external callers / tests."""
        return self._reject_reason(p) is None
