from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.entities.pair_stats import PairStats


HOURS_PER_YEAR = Decimal(8760)


@dataclass(frozen=True)
class RankingModel:
    """Standardised linear ranking. `predict` returns the model's estimate of a candidate's realised
    net PnL as a fraction of one leg's notional - only its ORDER is used, so the scale is
    informational.
    """

    features: tuple[str, ...]
    mean: tuple[float, ...]
    std: tuple[float, ...]
    weights: tuple[float, ...]
    intercept: float = 0.0

    def __post_init__(self) -> None:
        n = len(self.features)
        if not (len(self.mean) == len(self.std) == len(self.weights) == n) or n == 0:
            raise ValueError(
                f"ranking model is malformed: {n} features but "
                f"{len(self.mean)} means, {len(self.std)} stds, {len(self.weights)} weights"
            )
        if any(s == 0 for s in self.std):
            raise ValueError("ranking model has a zero standard deviation - refit it")

    def predict(self, values: dict[str, float]) -> float:
        out = self.intercept
        for name, mu, sd, w in zip(self.features, self.mean, self.std, self.weights, strict=True):
            out += w * (values[name] - mu) / sd
        return out


def feature_values(
    stats: PairStats,
    *,
    long_taker: Decimal,
    short_taker: Decimal,
    long_slippage_bps: Decimal,
    short_slippage_bps: Decimal,
) -> dict[str, float]:
    """The decision-time features, named and scaled exactly as `scripts/trade_label_study.py` produced
    them for the fit.
    """
    spread = stats.current_spread
    cost = 2 * (long_taker + short_taker) + 2 * (long_slippage_bps + short_slippage_bps) / Decimal(10_000)
    return {
        "current_apr": float(spread.apr.fraction),
        "avg_apr_3d": float(stats.avg_spread_apr_3d.fraction),
        "avg_apr_7d": float(stats.avg_spread_apr_7d.fraction),
        "stability_3d": float(stats.stability_3d.fraction),
        "streak_hours": float(stats.streak_hours),
        "spread_decay_4h": float(stats.spread_decay_4h.fraction),
        "entry_basis": float(stats.entry_basis.fraction),
        "round_trip_cost": float(cost),
        "data_hours": float(stats.data_hours),
        "long_interval_h": float(spread.long_rate.interval_hours),
        "short_interval_h": float(spread.short_rate.interval_hours),
    }


def build_ranking_model(raw: dict | None) -> RankingModel | None:
    """Parse the `ranking_model` config block (as written by `scripts/trade_label_study.py --fit-out`).
    None/absent -> ranking by score, unchanged.
    """
    if not raw:
        return None
    return RankingModel(
        features=tuple(raw["features"]),
        mean=tuple(float(v) for v in raw["mean"]),
        std=tuple(float(v) for v in raw["std"]),
        weights=tuple(float(v) for v in raw["weights"]),
        intercept=float(raw.get("intercept", 0.0)),
    )
