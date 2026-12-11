"""BacktestResult - output of one backtest run."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.domain.entities.position_types import ExitReason
from bot.domain.value_objects.symbol import Symbol


@dataclass(frozen=True)
class CompletedTrade:
    """One completed trade in the backtest."""

    symbol: Symbol
    long_exchange: str
    short_exchange: str
    opened_at: datetime
    closed_at: datetime
    entry_score: Decimal
    entry_apr: Decimal  # avg_spread_apr_3d at entry
    hold_hours: Decimal
    funding_pnl: Decimal  # funding income
    basis_pnl: Decimal  # price-based PnL (often ignored)
    total_fees: Decimal
    net_pnl: Decimal  # funding + basis - fees
    exit_reason: ExitReason
    exit_branch: str | None = None
    entry_long_interval_h: int = 0
    entry_short_interval_h: int = 0
    entry_long_to_settle_h: Decimal = Decimal(0)
    entry_short_to_settle_h: Decimal = Decimal(0)


@dataclass
class BacktestResult:
    """Summary of a complete backtest run."""

    trades: list[CompletedTrade] = field(default_factory=list)
    total_pnl: Decimal = Decimal(0)
    total_funding: Decimal = Decimal(0)
    total_fees: Decimal = Decimal(0)
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    max_drawdown_usd: Decimal = Decimal(0)
    peak_equity: Decimal = Decimal(0)

    # Populated at the end
    duration_days: Decimal = Decimal(0)
    annualized_return_pct: Decimal = Decimal(0)
    monthly_return_pct: Decimal = Decimal(0)

    def finalize(
        self, initial_capital: Decimal, days: Decimal
    ) -> None:  # pragma: no cover - sweep finalize; covered by sweep test
        """Compute derived metrics after all trades are recorded."""
        self.total_trades = len(self.trades)
        self.winning_trades = sum(1 for t in self.trades if t.net_pnl > 0)
        self.losing_trades = sum(1 for t in self.trades if t.net_pnl <= 0)
        self.total_pnl = sum((t.net_pnl for t in self.trades), Decimal(0))
        self.total_funding = sum((t.funding_pnl for t in self.trades), Decimal(0))
        self.total_fees = sum((t.total_fees for t in self.trades), Decimal(0))
        self.duration_days = days

        if initial_capital > 0 and days > 0:
            return_frac = self.total_pnl / initial_capital
            self.monthly_return_pct = (return_frac / days) * Decimal(30) * Decimal(100)
            self.annualized_return_pct = (return_frac / days) * Decimal(365) * Decimal(100)

    @property
    def win_rate(self) -> Decimal:
        if self.total_trades == 0:
            return Decimal(0)
        return Decimal(self.winning_trades) / Decimal(self.total_trades)

    @property
    def profit_factor(self) -> Decimal:
        gains = sum((t.net_pnl for t in self.trades if t.net_pnl > 0), Decimal(0))
        losses = abs(sum((t.net_pnl for t in self.trades if t.net_pnl < 0), Decimal(0)))
        if losses == 0:  # pragma: no cover - zero-loss synthetic-edge corner case
            return Decimal("999") if gains > 0 else Decimal(0)
        return gains / losses


# Aggregation across multiple stochastic runs


def _percentile(sorted_values: list[Decimal], pct: int) -> Decimal:
    """Linear-interpolated percentile on a pre-sorted list. Matches
    statistics.quantiles(method="inclusive") for the four standard cuts we expose, but works on
    Decimals (statistics coerces to float).
    """
    if not sorted_values:  # pragma: no cover - empty-list guard
        return Decimal(0)
    if len(sorted_values) == 1:  # pragma: no cover - single-value shortcut
        return sorted_values[0]
    rank = (Decimal(pct) / Decimal(100)) * Decimal(len(sorted_values) - 1)
    lo = int(rank)
    frac = rank - Decimal(lo)
    if lo + 1 >= len(sorted_values):  # pragma: no cover - 100th-percentile boundary
        return sorted_values[-1]
    return sorted_values[lo] + frac * (sorted_values[lo + 1] - sorted_values[lo])


@dataclass(frozen=True)
class AggregatedBacktestResult:
    """Stochastic backtest output across N runs."""

    runs: int
    individual: tuple[BacktestResult, ...]

    mean_total_pnl: Decimal
    median_total_pnl: Decimal
    p25_total_pnl: Decimal
    p75_total_pnl: Decimal
    p95_total_pnl: Decimal
    stddev_total_pnl: Decimal

    mean_win_rate: Decimal
    mean_total_trades: Decimal

    @classmethod
    def from_runs(cls, results: list[BacktestResult]) -> AggregatedBacktestResult:
        if not results:  # pragma: no cover - empty-results validation guard
            raise ValueError("AggregatedBacktestResult.from_runs requires at least one run")
        pnls = sorted(r.total_pnl for r in results)
        win_rates = [r.win_rate for r in results]
        trade_counts = [Decimal(r.total_trades) for r in results]
        n = Decimal(len(results))
        mean_pnl = sum(pnls, Decimal(0)) / n
        # statistics.pstdev wants floats; we round-trip via str to keep the
        # Decimal-clean reporting layer happy.
        stddev_pnl = Decimal(str(statistics.pstdev(float(p) for p in pnls))) if len(pnls) > 1 else Decimal(0)
        return cls(
            runs=len(results),
            individual=tuple(results),
            mean_total_pnl=mean_pnl,
            median_total_pnl=_percentile(pnls, 50),
            p25_total_pnl=_percentile(pnls, 25),
            p75_total_pnl=_percentile(pnls, 75),
            p95_total_pnl=_percentile(pnls, 95),
            stddev_total_pnl=stddev_pnl,
            mean_win_rate=sum(win_rates, Decimal(0)) / n,
            mean_total_trades=sum(trade_counts, Decimal(0)) / n,
        )
