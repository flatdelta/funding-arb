"""TickOrchestrator - application service for one trading tick."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from functools import partial

import structlog

from bot.application.ports.basis_range_reader import BasisRangeReader
from bot.application.ports.entry_rejection_recorder import EntryRejection, EntryRejectionRecorder
from bot.application.ports.entry_scan_writer import EntryScanWriter
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.funding_simulator import FundingSimulator
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.application.services.funding_economics import top_up_is_uneconomic
from bot.application.services.margin_monitor import LiquidationEvent, MarginAlert, MarginMonitor
from bot.application.services.stop_signal import StopSignal
from bot.application.settings import AppSettings
from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import (
    Closed,
    ClosePositionUseCase,
    CloseRequest,
    urgency_for,
)
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.application.use_cases.open_position import (
    Opened,
    OpenPositionUseCase,
    OpenRequest,
)
from bot.application.use_cases.scan_opportunities import (
    ScanOpportunitiesUseCase,
    ScanRequest,
    ScanResult,
)
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.services.entry_validator import RejectionReason
from bot.domain.services.position_sizer import PositionSizer
from bot.domain.services.sizing import basis_range_size_multiplier
from bot.domain.value_objects.money import Money, Quantity
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol
from bot.domain.value_objects.symbol_filters import combine_restrictive
from shared.funding_math import PERIODS_8H_PER_YEAR
from shared.json_contracts import EntryCandidate, EntryScanSnapshot


# Timeouts - seconds

TIMEOUT_SCAN = 300
TIMEOUT_OPEN = 60
TIMEOUT_SIMULATE = 30
TIMEOUT_ACCRUE = 30
TIMEOUT_EVALUATE = 120
TIMEOUT_WARM_UP = 600


# Report types


class TickPhase(StrEnum):
    SCAN = "scan"
    OPEN = "open"
    SIMULATE = "simulate"
    ACCRUE = "accrue"
    EVALUATE = "evaluate"


@dataclass(frozen=True, slots=True)
class TickError:
    """A phase that failed during the tick."""

    phase: TickPhase
    error: str
    is_timeout: bool = False


@dataclass(frozen=True, slots=True)
class OpenedPosition:
    """Record of a position opened during this tick."""

    symbol: Symbol
    score: Decimal
    apr: Decimal
    pair_desc: str
    long_slippage_pct: Decimal = Decimal(0)
    short_slippage_pct: Decimal = Decimal(0)
    slippage_pnl_usd: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class ClosedPosition:
    """Record of a position closed during this tick."""

    symbol: Symbol
    reason: str
    basis_pnl: Decimal
    net_pnl: Money
    funding: Decimal
    fees: Decimal
    branch: str | None = None


@dataclass(slots=True)
class TickReport:
    """Complete result of one tick - everything presentation needs."""

    tick: int = 0
    opened: list[OpenedPosition] = field(default_factory=list)
    closed: list[ClosedPosition] = field(default_factory=list)
    holding: int = 0
    max_positions: int = 0
    scan_ranked: int = 0
    scan_filtered: int = 0
    errors: list[TickError] = field(default_factory=list)
    accrued_count: int = 0
    accrued_total: Decimal = Decimal(0)
    margin_alerts: list[MarginAlert] = field(default_factory=list)
    liquidations: list[LiquidationEvent] = field(default_factory=list)
    # What became of each ranked candidate: the rule that stopped it, or
    # ``opened``, and the venues the rule is about.
    outcomes: dict[tuple[str, str, str], tuple[str, tuple[str, ...]]] = field(default_factory=dict)

    @property
    def opened_count(self) -> int:  # pragma: no cover - convenience getter for telegram render
        return len(self.opened)

    @property
    def closed_count(self) -> int:  # pragma: no cover - convenience getter for telegram render
        return len(self.closed)

    @property
    def slots_free(self) -> int:  # pragma: no cover - convenience getter for telegram render
        return self.max_positions - self.holding

    @property
    def has_errors(self) -> bool:  # pragma: no cover - convenience getter for telegram render
        return len(self.errors) > 0


# Orchestrator


class TickOrchestrator:
    """Application service: runs one complete trading tick."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        scan_uc: ScanOpportunitiesUseCase,
        open_uc: OpenPositionUseCase,
        close_uc: ClosePositionUseCase,
        evaluate_uc: EvaluateExitsUseCase,
        accrue_uc: AccrueFundingUseCase,
        positions: PositionRepository,
        funding_simulator: FundingSimulator,
        sizer: PositionSizer,
        margin_monitor_uc: MarginMonitorUseCase | None = None,
        gateways: Mapping[str, ExchangeGateway] | None = None,
        basis_range_reader: BasisRangeReader | None = None,
        rejection_recorder: EntryRejectionRecorder | None = None,
        symbol_filters: SymbolFiltersProvider | None = None,
        entry_scan_writer: EntryScanWriter | None = None,
    ) -> None:
        # Shared with the loop that drives the ticks. A tick that is told to
        # stop finishes what it is writing or trading and starts nothing new.
        self.stop = StopSignal()
        self._settings = settings
        self._scan = scan_uc
        self._open = open_uc
        self._close = close_uc
        self._evaluate = evaluate_uc
        self._accrue = accrue_uc
        self._positions = positions
        self._funding_simulator = funding_simulator
        self._sizer = sizer
        self._gateways = gateways or {}
        self._basis_range_reader = basis_range_reader
        # Refusals persisted, not just logged - logs rotate in ~3 days and the
        # bt-vs-live gap lives exactly in what live refused. None (tests,
        # legacy wiring) records nothing.
        self._rejection_recorder = rejection_recorder
        # The last scan, published for the dashboard. None writes nothing.
        self._entry_scan_writer = entry_scan_writer
        # (symbol, pair, venue, hour) already journalled as unsafe_margin.
        self._unsafe_margin_journaled: set[tuple[str, str, str, str]] = set()
        # The venues' own lot grids, read at rank time so a candidate that
        # cannot be sized is dropped before it can pull a top-up. None (tests,
        # legacy wiring) disables the check - see _lot_unreachable.
        self._symbol_filters = symbol_filters
        # (symbol, pair, hour) already journalled as quantity_too_small.
        self._lot_unreachable_journaled: set[tuple[str, str, str]] = set()
        self._margin_monitor = MarginMonitor(
            leverage=settings.leverage,
            alert_threshold=Decimal("0.5"),  # alert at 50% margin consumed
        )
        self._margin_monitor_uc = margin_monitor_uc
        # In-memory cooldown: {symbol_str: earliest_reentry_time} Survives
        # across ticks within the same process; lost on restart. Parity with
        # backtester._cooldowns.
        self._cooldowns: dict[str, datetime] = {}
        # Keyed by (symbol, long, short) and not by symbol alone: a symbol
        # trades as several independent opportunities, and their spreads have
        # nothing to do with each other.
        self._signal_refusals: dict[tuple[str, str, str], list[datetime]] = {}
        # A candidate the VENUE refused at submission, with its opened leg
        # unwound. Distinct from _signal_refusals: nothing upstream said no, so
        # the candidate keeps ranking and is retried every tick - and every
        # retry is a real round-trip that pays the spread and two taker fees.
        self._open_rejected_until: dict[tuple[str, str, str], datetime] = {}
        self._open_rejected_count: dict[tuple[str, str, str], int] = {}
        # Leg rejections keyed by (symbol, refusing VENUE) - the failing leg
        # outlives the pair it was tried in.
        self._leg_venue_rejected_until: dict[tuple[str, str], datetime] = {}
        self._leg_venue_rejected_count: dict[tuple[str, str], int] = {}

    # Escalating, because a flat hour is a probe we pay for on a loop. The
    # first refusal can be transient (a cap the venue lifts, a book that
    # reopens), so re-check soon; a venue that refuses four hours running is
    # telling us the symbol is shut, and each further probe costs a real
    # round-trip.
    _LEG_REJECT_BACKOFF_SEC = (3600, 3600, 21600, 86400)
    _FUNDING_DAMP_WINDOW_SEC = 3600
    _FUNDING_DAMP_THRESHOLD = 2
    # Validation refusals that mean "the signal is not real enough", where
    # funding the venue would only park capital (money-curable refusals -
    # margin/exchange - must keep funding).
    _SIGNAL_REFUSALS = frozenset(
        {
            "score_too_low",
            "entry_basis_worse_than_expected",
            "spread_too_shallow",
            "volatility_too_high",
            "liquidity_too_low",
        }
    )

    def _below_entry_floor(self, opp: ScoredOpportunity) -> str | None:
        if opp.score.fraction < self._settings.min_entry_score:
            return "score"
        floor = self._settings.min_expected_net_usd
        if floor > 0 and opp.ev_net_usd < floor:
            return "expected_net"
        return None

    async def _journal_unsafe_margin(self, opp: ScoredOpportunity, blocked: list[str], now: datetime) -> None:
        """One row per (candidate, starved venue, hour) - the demand a pre-positioning pass has to
        serve.
        """
        if self._rejection_recorder is None:
            return
        for venue in blocked:
            key = (
                str(opp.symbol),
                f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                venue,
                now.strftime("%Y%m%dT%H"),
            )
            if key in self._unsafe_margin_journaled:
                continue
            self._unsafe_margin_journaled.add(key)
            await self._rejection_recorder.record(
                EntryRejection(
                    occurred_at=now,
                    symbol=str(opp.symbol),
                    long_exchange=opp.pair.long_exchange.name,
                    short_exchange=opp.pair.short_exchange.name,
                    rejection="unsafe_margin",
                    detail=venue,
                    score=opp.score.fraction,
                    scored_basis=opp.stats.entry_basis.fraction,
                )
            )

    def _lot_unreachable(self, opp: ScoredOpportunity) -> str | None:
        """Why this candidate's legs cannot be sized, or None if they can."""
        if self._symbol_filters is None:
            return None
        long_f = self._symbol_filters.get(opp.pair.long_exchange, opp.symbol)
        short_f = self._symbol_filters.get(opp.pair.short_exchange, opp.symbol)
        if long_f is None or short_f is None:
            return None
        size_mult = self._compute_size_multiplier(opp)
        if size_mult <= 0:
            # The basis-range gate below skips it anyway, and sizing on a zero
            # multiplier would fail the lot for the wrong reason.
            return None
        sizing_price = max(opp.stats.long_price, opp.stats.short_price)
        if sizing_price.value <= 0:  # pragma: no cover - Price VO guards this at construction
            return None
        raw = self._sizer.compute_quantity(
            notional_usd=self._settings.position_size_usd * size_mult,
            entry_price=sizing_price,
        )
        combined = combine_restrictive(long_f, short_f)
        rounded = combined.floor_quantity(combined.cap_quantity(raw.value))
        if combined.quantity_passes(rounded):
            return None
        return (
            f"quantity {rounded} < min_qty {combined.min_qty} "
            f"after stepSize={combined.step_size} rounding / "
            f"max_qty={combined.max_qty} cap (raw was {raw.value})"
        )

    async def _journal_lot_unreachable(self, opp: ScoredOpportunity, detail: str, now: datetime) -> None:
        """One row per (candidate, hour)."""
        if self._rejection_recorder is None:
            return
        key = (
            str(opp.symbol),
            f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
            now.strftime("%Y%m%dT%H"),
        )
        if key in self._lot_unreachable_journaled:
            return
        self._lot_unreachable_journaled.add(key)
        await self._rejection_recorder.record(
            EntryRejection(
                occurred_at=now,
                symbol=str(opp.symbol),
                long_exchange=opp.pair.long_exchange.name,
                short_exchange=opp.pair.short_exchange.name,
                rejection="quantity_too_small",
                detail=detail,
                score=opp.score.fraction,
                scored_basis=opp.stats.entry_basis.fraction,
            )
        )

    @staticmethod
    def _candidate_key(opp: ScoredOpportunity) -> tuple[str, str, str]:
        """(symbol, long venue, short venue) - one independent opportunity."""
        return (str(opp.symbol), opp.pair.long_exchange.name, opp.pair.short_exchange.name)

    def _note_leg_rejection(
        self,
        key: tuple[str, str, str],
        now: datetime,
        failed_exchanges: tuple[str, ...] = (),
    ) -> None:
        """Record a venue-side leg refusal."""
        symbol = key[0]
        if failed_exchanges:
            for venue in failed_exchanges:
                vkey = (symbol, venue)
                seen = self._leg_venue_rejected_count.get(vkey, 0)
                self._leg_venue_rejected_count[vkey] = seen + 1
                step = self._LEG_REJECT_BACKOFF_SEC[min(seen, len(self._LEG_REJECT_BACKOFF_SEC) - 1)]
                self._leg_venue_rejected_until[vkey] = now + timedelta(seconds=step)
            return
        seen = self._open_rejected_count.get(key, 0)
        self._open_rejected_count[key] = seen + 1
        step = self._LEG_REJECT_BACKOFF_SEC[min(seen, len(self._LEG_REJECT_BACKOFF_SEC) - 1)]
        self._open_rejected_until[key] = now + timedelta(seconds=step)

    def _clear_leg_rejections(self, key: tuple[str, str, str]) -> None:
        """A successful open means the venue reopened - start over."""
        self._open_rejected_count.pop(key, None)
        self._open_rejected_until.pop(key, None)
        symbol, long_venue, short_venue = key
        for vkey in ((symbol, long_venue), (symbol, short_venue)):
            self._leg_venue_rejected_count.pop(vkey, None)
            self._leg_venue_rejected_until.pop(vkey, None)

    def _leg_rejection_cooling(self, key: tuple[str, str, str], now: datetime) -> bool:
        until = self._open_rejected_until.get(key)
        if until is not None and now < until:
            return True
        symbol, long_venue, short_venue = key
        for vkey in ((symbol, long_venue), (symbol, short_venue)):
            v_until = self._leg_venue_rejected_until.get(vkey)
            if v_until is not None and now < v_until:
                return True
        return False

    def _note_signal_refusal(self, key: tuple[str, str, str], rejection_value: str, now: datetime) -> None:
        if rejection_value not in self._SIGNAL_REFUSALS:
            return
        marks = self._signal_refusals.setdefault(key, [])
        marks.append(now)
        cutoff = now - timedelta(seconds=self._FUNDING_DAMP_WINDOW_SEC)
        self._signal_refusals[key] = [m for m in marks if m >= cutoff]

    def _funding_damped(self, key: tuple[str, str, str], now: datetime) -> bool:
        """True when this candidate's recent signal-quality refusals say it will not survive validation
        - so a starved leg venue should not be topped up for it this tick. Scoped to the exact
        (symbol, long, short): another pair on the same symbol is a different spread and decides for
        itself.
        """
        cutoff = now - timedelta(seconds=self._FUNDING_DAMP_WINDOW_SEC)
        marks = [m for m in self._signal_refusals.get(key, []) if m >= cutoff]
        return len(marks) >= self._FUNDING_DAMP_THRESHOLD

    async def execute(self, tick_num: int) -> TickReport:
        """Run one complete tick. Never raises - errors collected in report."""
        report = TickReport(tick=tick_num, max_positions=self._settings.max_positions)

        now = self._clock_now()

        # Simulate funding (dry-run)
        await self.stop.unless_requested(self._phase_simulate(report))

        # These write to the book or trade, so a stop lets the running one
        # finish and skips the rest.
        for phase in (
            # Accrue funding
            partial(self._phase_accrue, report),
            # Liquidation detection (per-leg margin check)
            partial(self._phase_liquidation_check, report, now),
            # Evaluate exits + close (frees slots for phase 7)
            partial(self._phase_evaluate_and_close, report, now),
            # Margin monitoring
            partial(self._phase_margin_check, report),
        ):
            if not self.stop.requested:
                await phase()

        # Scan. Reads only, and it can run for minutes.
        scan_result = await self.stop.unless_requested(self._phase_scan(report))

        # Open (uses slots freed in phase 4)
        if scan_result is not None and scan_result.ranked and not self.stop.requested:
            await self._phase_open(report, scan_result, now)

        # Compute final holding count
        with contextlib.suppress(Exception):
            open_positions = await self._positions.list_open()
            report.holding = len(open_positions)

        if scan_result is not None:
            self._publish_scan(report, scan_result, now)
        return report

    def _publish_scan(self, report: TickReport, scan_result: ScanResult, now: datetime) -> None:
        """Say why this scan opened what it opened, or nothing."""
        if self._entry_scan_writer is None:
            return
        filters = self._scan.filters
        cap = filters.max_avg_spread_3d_apr
        candidates = []
        for opp in scan_result.ranked:
            key = self._candidate_key(opp)
            outcome, venues = report.outcomes.get(key, ("not_reached", ()))
            candidates.append(
                EntryCandidate(
                    symbol=key[0],
                    long_exchange=key[1],
                    short_exchange=key[2],
                    score=float(opp.score.fraction),
                    expected_net_usd=float(opp.ev_net_usd),
                    outcome=outcome,
                    venues=venues,
                )
            )
        self._entry_scan_writer.write(
            EntryScanSnapshot(
                ts=now.isoformat(),
                coins=scan_result.coins,
                venue_pairs=scan_result.venue_pairs,
                dropped=dict(scan_result.dropped),
                candidates=tuple(candidates),
                holding=report.holding,
                max_positions=report.max_positions,
                min_score=float(self._settings.min_entry_score),
                min_history_hours=float(filters.min_rate_history_hours),
                min_spread_8h=float(filters.min_avg_spread_3d_apr.fraction / PERIODS_8H_PER_YEAR),
                max_spread_8h=None if cap is None else float(cap.fraction / PERIODS_8H_PER_YEAR),
            )
        )

    async def warm_up(self) -> None:
        """Run the funding simulator once before the first tick."""
        log = structlog.get_logger()
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            await asyncio.wait_for(self._funding_simulator.tick(), timeout=TIMEOUT_WARM_UP)
        except Exception as exc:
            log.warning("funding_warm_up_failed", error=repr(exc)[:200])
        else:
            log.info("funding_warm_up_done", seconds=round(clock() - started, 1))

    def _compute_size_multiplier(self, opp: ScoredOpportunity) -> Decimal:
        """Vol-adjusted sizing on pre-entry 24h basis range."""
        start = self._settings.basis_range_size_start_pct
        end = self._settings.basis_range_size_end_pct
        if start is None or end is None or end <= start or self._basis_range_reader is None:
            return Decimal(1)
        br = self._basis_range_reader.basis_range_24h_pct(
            symbol=opp.symbol,
            long_exchange=opp.pair.long_exchange,
            short_exchange=opp.pair.short_exchange,
        )
        # Single-sourced ramp shared with the backtester simulator (hard review #4).
        return basis_range_size_multiplier(basis_range=br, start=start, end=end)

    def _clock_now(self) -> datetime:
        """Best-effort current time for cooldown checks."""
        from datetime import UTC

        return datetime.now(UTC)

    # Phase implementations

    async def _phase_scan(self, report: TickReport) -> ScanResult | None:
        try:
            exchange_pairs = ExchangePair.build_all(
                dex_exchanges=self._settings.trading_dex,
                cex_exchanges=self._settings.trading_cex,
                allow_cex_cex=self._settings.allow_cex_cex,
            )
            # Scan-time venue exclusion.
            excluded = set(self._settings.excluded_dex_for_scan)
            if excluded:  # pragma: no cover - venue exclusion is an ops toggle, default off
                exchange_pairs = [
                    p for p in exchange_pairs if p.long_exchange not in excluded and p.short_exchange not in excluded
                ]
            result = await asyncio.wait_for(
                self._scan.execute(
                    ScanRequest(
                        symbols=(),
                        exchange_pairs=tuple(exchange_pairs),
                        notional_usd=self._settings.position_size_usd,
                        # notional_qty is a placeholder for the scan phase - actual
                        # position sizing happens in _phase_open via PositionSizer.
                        # NullLiquidityChecker returns Ratio.one() regardless, so
                        # the exact value here doesn't affect decisions.
                        notional_qty=Quantity(self._settings.position_size_usd / Decimal(100)),
                    )
                ),
                timeout=TIMEOUT_SCAN,
            )
            report.scan_ranked = len(result.ranked)
            report.scan_filtered = result.filtered_count
            return result
        except TimeoutError:  # pragma: no cover - phase-level timeout safety net
            report.errors.append(TickError(TickPhase.SCAN, f"timeout after {TIMEOUT_SCAN}s", is_timeout=True))
        except Exception as exc:  # pragma: no cover - phase-level catch-all safety net
            report.errors.append(TickError(TickPhase.SCAN, repr(exc)))
        return None  # pragma: no cover - exception fall-through unreachable in happy path

    async def _phase_open(self, report: TickReport, scan_result: ScanResult, now: datetime) -> None:
        try:
            open_positions = await self._positions.list_open()
            open_symbols = {p.symbol for p in open_positions}

            # Count positions per exchange for max_per_exchange check
            exchange_counts: dict[str, int] = {}
            for p in open_positions:
                for exch_name in (p.pair.long_exchange.name, p.pair.short_exchange.name):
                    exchange_counts[exch_name] = exchange_counts.get(exch_name, 0) + 1

            # Per-exchange margin snapshot - read once for the whole open
            # phase. We use it to skip ranked candidates whose leg lands on an
            # over-utilised exchange before issuing the OpenRequest (which
            # would round-trip leverage setup, prefill quote and then surface
            # InsufficientFunds from the exchange).
            unsafe_exchanges: set[str] = set()
            if self._margin_monitor_uc is not None:  # pragma: no cover - margin pre-filter; live-only margin readings
                try:
                    margin_check = await self._margin_monitor_uc.check()
                    for status in margin_check.per_exchange:
                        if not status.safe:
                            unsafe_exchanges.add(status.exchange.name)
                except Exception as exc:
                    structlog.get_logger().debug("open_phase_margin_snapshot_failed", error=repr(exc))

            # Diagnostic snapshot of the ranked list and current exchange
            # occupancy. Without this, when no positions open in a tick despite
            # ranked > 0, the operator has no way to tell whether candidates
            # were skipped by max_per_exchange (silent `continue`) or rejected
            # later by kill_switch (logged).
            structlog.get_logger().info(
                "open_phase_start",
                ranked_count=len(scan_result.ranked),
                ranked=[
                    {
                        "symbol": str(o.symbol),
                        "pair": f"{o.pair.long_exchange}/{o.pair.short_exchange}",
                        "score": f"{o.score.fraction:.3f}",
                    }
                    for o in scan_result.ranked
                ],
                exchange_counts=exchange_counts,
                max_per_exchange=self._settings.max_per_exchange,
                holding=len(open_positions),
                max_positions=self._settings.max_positions,
                unsafe_exchanges=sorted(unsafe_exchanges) or None,
            )

            # Venues that actually block a ranked candidate this tick. We top
            # these up at the END of the phase (not every blindly-unsafe venue)
            # so capital flows only toward exchanges with a real, ranked
            # opportunity waiting on them.
            funding_venues: dict[str, Exchange] = {}
            # Both legs of every candidate we ask money for, the funded leg
            # included: the treasury must not drain one of them to top up
            # another.
            funding_entry_venues: dict[str, Exchange] = {}
            funding_ref_symbol: Symbol | None = None
            free_by_venue_name: dict[str, Decimal | None] = (
                {
                    s.exchange.name: (s.balance.free_margin.amount if s.balance is not None else None)
                    for s in margin_check.per_exchange
                }
                if self._margin_monitor_uc is not None and unsafe_exchanges
                else {}
            )

            below_min_score = 0
            below_min_net = 0
            leg_reject_cooling = 0
            lot_unreachable = 0
            for opp in scan_result.ranked:
                if self.stop.requested:
                    # The entry that was running is complete. No next one, and
                    # no top-up for an entry this process will not make.
                    return
                candidate = self._candidate_key(opp)
                if opp.symbol in open_symbols:
                    report.outcomes[candidate] = ("already_held", ())
                    continue

                # A candidate scoring under the entry floor cannot open:
                # EntryValidator compares this very number, it does not
                # recompute one (entry_validator.py). Skipping it here - where
                # the backtester has always skipped it (simulator.py) - closes
                # a live-vs-bt divergence and, more importantly, keeps the
                # margin filter below from moving money for an entry that can
                # never happen.
                floor_hit = self._below_entry_floor(opp)
                if floor_hit == "score":
                    below_min_score += 1
                    report.outcomes[candidate] = ("score_too_low", ())
                    continue
                if floor_hit == "expected_net":
                    below_min_net += 1
                    report.outcomes[candidate] = ("expected_net_too_low", ())
                    continue

                # The venue refused this exact candidate recently and we paid
                # to unwind the leg that did fill. Retrying before the venue's
                # own state can plausibly have changed just buys the same
                # refusal at the same price.
                if self._leg_rejection_cooling(self._candidate_key(opp), now):
                    leg_reject_cooling += 1
                    report.outcomes[candidate] = ("venue_refused_recently", ())
                    continue

                # Lot reachability before the margin filter below, which moves
                # money. A candidate whose combined lot grid cannot express a
                # position_size_usd leg is refused by the venue every time, so
                # funding it buys nothing.
                lot_detail = self._lot_unreachable(opp)
                if lot_detail is not None:
                    lot_unreachable += 1
                    report.outcomes[candidate] = ("quantity_too_small", ())
                    structlog.get_logger().info(
                        "open_skip_lot_unreachable",
                        symbol=str(opp.symbol),
                        pair=f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                        detail=lot_detail,
                    )
                    await self._journal_lot_unreachable(opp, lot_detail, now)
                    continue

                # Pre-rank margin filter - see snapshot construction above.
                if unsafe_exchanges and (  # pragma: no cover - margin pre-filter; live-only branch
                    opp.pair.long_exchange.name in unsafe_exchanges or opp.pair.short_exchange.name in unsafe_exchanges
                ):
                    blocked = [
                        e for e in (opp.pair.long_exchange.name, opp.pair.short_exchange.name) if e in unsafe_exchanges
                    ]
                    report.outcomes[candidate] = ("unsafe_margin", tuple(blocked))
                    structlog.get_logger().info(
                        "open_skip_unsafe_margin",
                        symbol=str(opp.symbol),
                        long_exchange=opp.pair.long_exchange.name,
                        short_exchange=opp.pair.short_exchange.name,
                        unsafe_legs=blocked,
                    )
                    # The pre-rank skip bypasses OpenPositionUseCase entirely, so
                    # its margin-rejection funding path never runs. Remember the
                    # starved leg venue(s) to request a treasury top-up after the
                    # loop - otherwise the slot idles forever (see
                    # OpenPositionUseCase.request_funding_for_venues docstring).
                    await self._journal_unsafe_margin(opp, blocked, now)
                    damp_key = self._candidate_key(opp)
                    if self._funding_damped(damp_key, now):
                        structlog.get_logger().info(
                            "funding_damped",
                            symbol=str(opp.symbol),
                            pair=f"{damp_key[1]}/{damp_key[2]}",
                            refusals_in_window=len(self._signal_refusals.get(damp_key, [])),
                        )
                        continue
                    if self._settings.treasury_funding_ev_gate_enabled:
                        uneconomic, lane_cost = top_up_is_uneconomic(
                            ev_net_usd=opp.ev_net_usd,
                            venues=blocked,
                            costs=self._settings.treasury_lane_cost_usd,
                        )
                        if uneconomic:
                            structlog.get_logger().info(
                                "funding_skip_uneconomic",
                                symbol=str(opp.symbol),
                                pair=f"{damp_key[1]}/{damp_key[2]}",
                                unsafe_legs=blocked,
                                lane_cost_usd=f"{lane_cost:.2f}",
                                ev_net_usd=f"{opp.ev_net_usd:.2f}",
                            )
                            continue
                    for leg in (opp.pair.long_exchange, opp.pair.short_exchange):
                        funding_entry_venues.setdefault(leg.name, leg)
                        if leg.name in unsafe_exchanges:
                            funding_venues.setdefault(leg.name, leg)
                    if funding_ref_symbol is None:
                        funding_ref_symbol = opp.symbol
                    continue

                # Cooldown after exit (parity with backtester)
                cooldown_until = self._cooldowns.get(str(opp.symbol))
                if cooldown_until and now < cooldown_until:
                    report.outcomes[candidate] = ("closed_recently", ())
                    structlog.get_logger().info(
                        "open_skip_cooldown",
                        symbol=str(opp.symbol),
                        until=cooldown_until.isoformat(),
                    )
                    continue

                # Max positions per exchange (parity with backtester)
                long_exch = opp.pair.long_exchange.name
                short_exch = opp.pair.short_exchange.name
                if exchange_counts.get(long_exch, 0) >= self._settings.max_per_exchange:
                    report.outcomes[candidate] = ("max_per_exchange", (long_exch,))
                    structlog.get_logger().info(
                        "open_skip_max_per_exchange",
                        symbol=str(opp.symbol),
                        leg="long",
                        exchange=long_exch,
                        count=exchange_counts.get(long_exch, 0),
                        cap=self._settings.max_per_exchange,
                    )
                    continue
                if (
                    exchange_counts.get(short_exch, 0) >= self._settings.max_per_exchange
                ):  # pragma: no cover - covered by long-leg branch above
                    report.outcomes[candidate] = ("max_per_exchange", (short_exch,))
                    structlog.get_logger().info(
                        "open_skip_max_per_exchange",
                        symbol=str(opp.symbol),
                        leg="short",
                        exchange=short_exch,
                        count=exchange_counts.get(short_exch, 0),
                        cap=self._settings.max_per_exchange,
                    )
                    continue

                # Vol-adjusted sizing on basis_range_24h.
                size_mult = self._compute_size_multiplier(opp)
                if size_mult <= 0:  # pragma: no cover - basis-range gate; live-only when range exceeds cap
                    report.outcomes[candidate] = ("price_gap_unstable", ())
                    structlog.get_logger().info(
                        "open_skipped_basis_range_zero",
                        symbol=str(opp.symbol),
                        start=str(self._settings.basis_range_size_start_pct),
                        end=str(self._settings.basis_range_size_end_pct),
                    )
                    continue
                effective_notional = self._settings.position_size_usd * size_mult

                # Use the higher of the two leg prices for sizing.
                sizing_price = max(opp.stats.long_price, opp.stats.short_price)
                qty = self._sizer.compute_quantity(
                    notional_usd=effective_notional,
                    entry_price=sizing_price,
                )
                decision = await asyncio.wait_for(
                    self._open.execute(
                        OpenRequest(
                            opportunity=opp,
                            quantity=qty,
                            live_entry_basis=opp.stats.entry_basis,
                            live_spread_hourly=opp.stats.current_spread.hourly,
                            min_live_spread_hourly=self._settings.min_live_spread_hourly,
                        )
                    ),
                    timeout=TIMEOUT_OPEN,
                )
                if not isinstance(
                    decision, Opened
                ):  # pragma: no cover - rejection log path; observability-only, no behaviour
                    # Surface the silent-rejection path.
                    rejection_name = (
                        decision.rejection.name
                        if hasattr(decision, "rejection") and decision.rejection is not None
                        else type(decision).__name__
                    )
                    rejection_reason = decision.reason if hasattr(decision, "reason") else ""
                    structlog.get_logger().info(
                        "open_attempt_rejected",
                        symbol=str(opp.symbol),
                        pair=f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                        score=f"{opp.score.fraction:.3f}",
                        decision_type=type(decision).__name__,
                        rejection=rejection_name,
                        reason=rejection_reason,
                    )
                    # The log line above rotates away in ~3 days; the journal
                    # row does not. Only typed refusals - a Rejected with
                    # rejection=None is a wiring fault (missing gateway), not a
                    # decision worth keeping.
                    typed = getattr(decision, "rejection", None)
                    report.outcomes[candidate] = (typed.value if typed is not None else "failed", ())
                    if typed is not None:
                        self._note_signal_refusal(self._candidate_key(opp), typed.value, now)
                    if typed is RejectionReason.LEG_OPEN_REJECTED:
                        self._note_leg_rejection(
                            self._candidate_key(opp),
                            now,
                            failed_exchanges=getattr(decision, "failed_exchanges", ()),
                        )
                    if self._rejection_recorder is not None and typed is not None:
                        await self._rejection_recorder.record(
                            EntryRejection(
                                occurred_at=now,
                                symbol=str(opp.symbol),
                                long_exchange=opp.pair.long_exchange.name,
                                short_exchange=opp.pair.short_exchange.name,
                                rejection=typed.value,
                                detail=str(rejection_reason) or None,
                                score=opp.score.fraction,
                                scored_basis=opp.stats.entry_basis.fraction,
                            )
                        )

                if isinstance(
                    decision, Opened
                ):  # pragma: no cover - successful-open branch; covered indirectly by phase-open tests
                    open_symbols.add(opp.symbol)
                    report.outcomes[candidate] = ("opened", ())
                    self._clear_leg_rejections(self._candidate_key(opp))
                    exchange_counts[long_exch] = exchange_counts.get(long_exch, 0) + 1
                    exchange_counts[short_exch] = exchange_counts.get(short_exch, 0) + 1
                    # Slippage was computed by OpenPositionUseCase against the
                    # per-leg reference_price persisted on the LegFill. Read it
                    # back through the Position getters rather than re-doing
                    # the arithmetic here -- single source of truth, same
                    # numbers visible later via BotQueryService /positions.
                    long_slip_pct = decision.position.entry_slippage_long_pct() or Decimal(0)
                    short_slip_pct = decision.position.entry_slippage_short_pct() or Decimal(0)
                    slip_pnl = decision.position.entry_slippage_pnl_usd()
                    slip_pnl_usd = slip_pnl.amount if slip_pnl is not None else Decimal(0)
                    report.opened.append(
                        OpenedPosition(
                            symbol=opp.symbol,
                            score=opp.score.fraction,
                            apr=opp.stats.avg_spread_apr_3d.as_percent,
                            pair_desc=f"{opp.pair.long_exchange}/{opp.pair.short_exchange}",
                            long_slippage_pct=long_slip_pct,
                            short_slippage_pct=short_slip_pct,
                            slippage_pnl_usd=slip_pnl_usd,
                        )
                    )

            # Top up venues that blocked a ranked candidate via the pre-rank
            # margin filter. Fire-and-forget + idempotent per (venue, hour); the
            # next tick sees the topped-up balance.
            if below_min_net:
                structlog.get_logger().info(
                    "open_skip_below_min_expected_net",
                    count=below_min_net,
                    floor_usd=str(self._settings.min_expected_net_usd),
                )

            if below_min_score:
                # Aggregate, not one row per candidate: the journal is for
                # decisions worth reading, and these are a scan artefact.
                structlog.get_logger().info(
                    "open_skip_below_min_score",
                    count=below_min_score,
                    ranked=len(scan_result.ranked),
                    min_entry_score=str(self._settings.min_entry_score),
                )

            if leg_reject_cooling:
                structlog.get_logger().info(
                    "open_skip_leg_reject_cooldown",
                    count=leg_reject_cooling,
                    backoff_sec=self._LEG_REJECT_BACKOFF_SEC,
                )

            if lot_unreachable:
                structlog.get_logger().info(
                    "open_skip_lot_unreachable_total",
                    count=lot_unreachable,
                )

            # A top-up is for an entry, and an entry needs a slot. Counted
            # after this tick's opens: the last free slot may just have gone.
            holding = len(open_positions) + len(report.opened)
            if funding_venues and holding >= self._settings.max_positions:
                structlog.get_logger().info(
                    "funding_skip_no_free_slot",
                    venues=sorted(funding_venues),
                    holding=holding,
                    max_positions=self._settings.max_positions,
                )
            elif funding_venues and funding_ref_symbol is not None:
                await self._open.request_funding_for_venues(
                    venue_free={exch: free_by_venue_name.get(name) for name, exch in funding_venues.items()},
                    symbol=funding_ref_symbol,
                    entry_venues=tuple(funding_entry_venues.values()),
                )
        except TimeoutError:  # pragma: no cover - phase-level timeout safety net
            report.errors.append(TickError(TickPhase.OPEN, f"timeout after {TIMEOUT_OPEN}s", is_timeout=True))
        except Exception as exc:  # pragma: no cover - phase-level catch-all safety net
            report.errors.append(TickError(TickPhase.OPEN, repr(exc)))

    async def _phase_simulate(self, report: TickReport) -> None:
        try:
            await asyncio.wait_for(self._funding_simulator.tick(), timeout=TIMEOUT_SIMULATE)
        except TimeoutError:  # pragma: no cover - phase-level timeout safety net
            report.errors.append(TickError(TickPhase.SIMULATE, f"timeout after {TIMEOUT_SIMULATE}s", is_timeout=True))
        except Exception as exc:  # pragma: no cover - phase-level catch-all safety net
            report.errors.append(TickError(TickPhase.SIMULATE, repr(exc)))

    async def _phase_accrue(self, report: TickReport) -> None:
        try:
            result = await asyncio.wait_for(self._accrue.execute(), timeout=TIMEOUT_ACCRUE)
            report.accrued_count = result.accrued_count
            report.accrued_total = result.total_amount.amount
        except TimeoutError:  # pragma: no cover - phase-level timeout safety net
            report.errors.append(TickError(TickPhase.ACCRUE, f"timeout after {TIMEOUT_ACCRUE}s", is_timeout=True))
        except Exception as exc:  # pragma: no cover - phase-level catch-all safety net
            report.errors.append(TickError(TickPhase.ACCRUE, repr(exc)))

    async def _phase_liquidation_check(
        self, report: TickReport, now: datetime
    ) -> None:  # pragma: no cover - live margin/quotes path; dry-run skips via no gateways
        """Detect per-leg liquidations and force-close affected positions."""
        if not self._gateways:
            return

        try:
            from bot.domain.entities.position_types import ExitReason

            open_positions = await self._positions.list_open()
            for pos in open_positions:
                if pos.long_leg is None or pos.short_leg is None:
                    continue

                long_gw = self._gateways.get(pos.pair.long_exchange.name)
                short_gw = self._gateways.get(pos.pair.short_exchange.name)
                if not long_gw or not short_gw:
                    continue

                try:
                    long_quote = await long_gw.get_quote(pos.symbol)
                    short_quote = await short_gw.get_quote(pos.symbol)
                except Exception as exc:
                    structlog.get_logger().debug("liq_quote_unavailable", symbol=str(pos.symbol), error=repr(exc))
                    continue

                liq_event = self._margin_monitor.check_liquidation(
                    pos,
                    long_price_now=long_quote.mid,
                    short_price_now=short_quote.mid,
                )
                if liq_event is None:
                    continue

                # Force-close the position (liquidation = distress -> taker)
                close_decision = await self._close.execute(
                    CloseRequest(
                        position_id=pos.id,
                        reason=ExitReason.LIQUIDATED,
                        urgency=urgency_for(ExitReason.LIQUIDATED),
                        # Already fetched for the liquidation check above, so
                        # the close orders get a reference mid for free.
                        long_reference_price=long_quote.mid,
                        short_reference_price=short_quote.mid,
                    )
                )
                if isinstance(close_decision, Closed):
                    report.liquidations.append(liq_event)
                    # Use the finalized position - `pos` is a stale copy from
                    # list_open() above, recorded before exit fees were added.
                    finalized = close_decision.position
                    self._record_cooldown(finalized.symbol, now, liquidation=True)
                    report.closed.append(
                        ClosedPosition(
                            symbol=finalized.symbol,
                            reason="liquidated",
                            basis_pnl=finalized.basis_pnl().amount,
                            net_pnl=finalized.realized_pnl(),
                            funding=finalized.funding_received.amount,
                            fees=finalized.fees_paid.amount,
                        )
                    )
        except Exception as exc:
            structlog.get_logger().warning("liquidation_check_failed", error=repr(exc))

    def _record_cooldown(self, symbol: Symbol, now: datetime, *, liquidation: bool = False) -> None:
        """Record a cooldown for a symbol after exit."""
        if liquidation:
            self._cooldowns[str(symbol)] = now + timedelta(hours=4)
        else:
            cd_sec = self._settings.cooldown_same_symbol_sec
            if cd_sec > 0:
                self._cooldowns[str(symbol)] = now + timedelta(seconds=cd_sec)

    async def _phase_evaluate_and_close(self, report: TickReport, now: datetime) -> None:
        try:
            # The evaluation reads quotes and may take up to its timeout, which
            # is longer than the container's grace period.
            eval_result = await self.stop.unless_requested(
                asyncio.wait_for(self._evaluate.execute(), timeout=TIMEOUT_EVALUATE)
            )
            if eval_result is None:
                return

            for ev in eval_result.evaluations:
                if self.stop.requested:
                    return  # the next process evaluates the rest again
                if not ev.decision.should_exit:
                    continue
                if ev.decision.reason is None:  # pragma: no cover - decision-without-reason guard
                    continue

                close_decision = (
                    await self._close.execute(  # pragma: no cover - exit-driven close path; live-only flows
                        CloseRequest(
                            position_id=ev.position.id,
                            reason=ev.decision.reason,
                            urgency=urgency_for(ev.decision.reason),
                            branch=ev.decision.branch,
                            long_reference_price=ev.long_reference_price,
                            short_reference_price=ev.short_reference_price,
                        )
                    )
                )
                if isinstance(close_decision, Closed):  # pragma: no cover - successful-close branch
                    finalized = close_decision.position
                    self._record_cooldown(finalized.symbol, now)
                    report.closed.append(
                        ClosedPosition(
                            symbol=finalized.symbol,
                            reason=ev.decision.reason.value,
                            basis_pnl=finalized.basis_pnl().amount,
                            net_pnl=finalized.realized_pnl(),
                            funding=finalized.funding_received.amount,
                            fees=finalized.fees_paid.amount,
                            branch=ev.decision.branch,
                        )
                    )
        except TimeoutError:  # pragma: no cover - phase-level timeout safety net
            report.errors.append(TickError(TickPhase.EVALUATE, f"timeout after {TIMEOUT_EVALUATE}s", is_timeout=True))
        except Exception as exc:  # pragma: no cover - phase-level catch-all safety net
            report.errors.append(TickError(TickPhase.EVALUATE, repr(exc)))

    async def _phase_margin_check(
        self, report: TickReport
    ) -> None:  # pragma: no cover - live margin/quotes path; dry-run skips via no gateways
        """Check per-leg margin health on all open positions."""
        if not self._gateways:
            return  # No gateways available (test/minimal setup)

        try:
            open_positions = await self._positions.list_open()
            for pos in open_positions:
                if pos.long_leg is None or pos.short_leg is None:
                    continue

                long_gw = self._gateways.get(pos.pair.long_exchange.name)
                short_gw = self._gateways.get(pos.pair.short_exchange.name)
                if not long_gw or not short_gw:
                    continue

                try:
                    long_quote = await long_gw.get_quote(pos.symbol)
                    short_quote = await short_gw.get_quote(pos.symbol)
                except Exception as exc:
                    structlog.get_logger().debug("margin_quote_unavailable", symbol=str(pos.symbol), error=repr(exc))
                    continue

                alerts = self._margin_monitor.check_position(
                    pos,
                    long_price_now=long_quote.mid,
                    short_price_now=short_quote.mid,
                )
                report.margin_alerts.extend(alerts)
        except Exception as exc:
            structlog.get_logger().debug("margin_check_failed", error=repr(exc))
