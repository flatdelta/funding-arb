"""Schema-as-code for the cross-process JSON contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


DAEMON_HEARTBEAT_FILENAME = "daemon_heartbeat.json"
BOT_GATE_STATE_FILENAME_TEMPLATE = "bot_gate_state_{mode}.json"
BOT_HEARTBEAT_FILENAME_TEMPLATE = "bot_heartbeat_{mode}.json"


# Heartbeat


@dataclass(frozen=True, slots=True)
class RateBudgetEntry:
    """One venue's request-budget block inside the daemon heartbeat."""

    used: float
    limit: float
    pct: float
    at: str  # ISO-8601


@dataclass(frozen=True, slots=True)
class HeartbeatSnapshot:
    """On-disk representation of ``data_ccxt/daemon_heartbeat.json``."""

    ts: str  # ISO-8601 - already a serialised value on the writer side
    tick: int
    cex: list[str] = field(default_factory=list)
    dex: list[str] = field(default_factory=list)
    errors_last_hour: dict[str, dict[str, int]] | None = None
    errors_by_window: dict[str, dict[str, dict[str, int]]] | None = None
    # The venue's own request-budget counter, read off the response headers the
    # daemon already receives. ``{venue: {used, limit, pct, at}}``.
    rate_budget: dict[str, dict[str, Any]] | None = None
    # The inner block's keys are typed by ``RateBudgetEntry`` below -
    # ``dict[str, Any]`` here because the payload is parsed from JSON and this
    # dataclass predates the field. ``tick`` counts COMPLETED ticks, so on its
    # own it cannot tell a wedge from a phase still running - the hourly
    # price+liquidity phase held it still for 17 minutes and read as a wedge
    # every hour.
    phase: str | None = None
    phase_started_at: str | None = None  # ISO-8601, or None while idle
    # Phases that outran their budget since process start. Counted, never
    # cancelled: aborting an hourly collection to sharpen a metric would lose
    # the cycle's data.
    phase_overruns: int | None = None
    last_overrun_phase: str | None = None
    last_overrun_ts: str | None = None


def heartbeat_to_payload(snapshot: HeartbeatSnapshot) -> dict[str, Any]:
    """Serialise a HeartbeatSnapshot to the JSON dict the daemon writes."""
    payload: dict[str, Any] = {
        "ts": snapshot.ts,
        "tick": snapshot.tick,
        "cex": list(snapshot.cex),
        "dex": list(snapshot.dex),
    }
    if snapshot.errors_last_hour is not None:
        payload["errors_last_hour"] = snapshot.errors_last_hour
    if snapshot.errors_by_window is not None:
        payload["errors_by_window"] = snapshot.errors_by_window
    if snapshot.rate_budget is not None:
        payload["rate_budget"] = snapshot.rate_budget
    if snapshot.phase is not None:
        payload["phase"] = snapshot.phase
    if snapshot.phase_started_at is not None:
        payload["phase_started_at"] = snapshot.phase_started_at
    if snapshot.phase_overruns is not None:
        payload["phase_overruns"] = snapshot.phase_overruns
    if snapshot.last_overrun_phase is not None:
        payload["last_overrun_phase"] = snapshot.last_overrun_phase
    if snapshot.last_overrun_ts is not None:
        payload["last_overrun_ts"] = snapshot.last_overrun_ts
    return payload


def heartbeat_from_payload(payload: object) -> HeartbeatSnapshot | None:
    """Parse the daemon's JSON payload back into a HeartbeatSnapshot."""
    if not isinstance(payload, dict):
        return None
    try:
        ts = payload["ts"]
        tick = int(payload["tick"])
    except KeyError, ValueError, TypeError:
        return None
    if not isinstance(ts, str):
        return None
    cex = list(payload.get("cex") or [])
    dex = list(payload.get("dex") or [])
    errors_last_hour = _normalise_error_buckets(payload.get("errors_last_hour"))
    errors_by_window = _normalise_error_windows(payload.get("errors_by_window"))
    rate_budget = _normalise_rate_budget(payload.get("rate_budget"))
    return HeartbeatSnapshot(
        ts=ts,
        tick=tick,
        cex=cex,
        dex=dex,
        errors_last_hour=errors_last_hour,
        errors_by_window=errors_by_window,
        rate_budget=rate_budget,
        phase=_opt_str(payload.get("phase")),
        phase_started_at=_opt_str(payload.get("phase_started_at")),
        phase_overruns=_opt_int(payload.get("phase_overruns")),
        last_overrun_phase=_opt_str(payload.get("last_overrun_phase")),
        last_overrun_ts=_opt_str(payload.get("last_overrun_ts")),
    )


def _normalise_rate_budget(raw: object) -> dict[str, dict[str, Any]] | None:
    """Coerce a ``{venue: {used, limit, pct, at}}`` block."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, dict[str, Any]] = {}
    for venue, block in raw.items():
        if not isinstance(venue, str) or not isinstance(block, dict):
            continue
        entry = {k: block.get(k) for k in ("used", "limit", "pct", "at") if block.get(k) is not None}
        if {"used", "limit", "pct"} <= set(entry):
            out[venue] = entry
    return out or None


def _normalise_error_buckets(raw: object) -> dict[str, dict[str, int]] | None:
    """Coerce a ``{source: {category: count}}`` block; ``None`` on shape mismatch."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    out: dict[str, dict[str, int]] = {}
    for source, counts in raw.items():
        if not isinstance(counts, dict):  # pragma: no cover - per-row schema guard
            return None
        inner: dict[str, int] = {}
        for category, count in counts.items():
            if not isinstance(count, int):  # pragma: no cover - non-int count guard
                return None
            inner[str(category)] = count
        out[str(source)] = inner
    return out


def _normalise_error_windows(raw: object) -> dict[str, dict[str, dict[str, int]]] | None:
    """Coerce a ``{label: {source: {category: count}}}`` block; ``None`` on mismatch."""
    if raw is None:
        return None
    if not isinstance(raw, dict):  # pragma: no cover - non-dict shape guard
        return None
    out: dict[str, dict[str, dict[str, int]]] = {}
    for label, buckets in raw.items():
        normalised = _normalise_error_buckets(buckets)
        if normalised is None:  # pragma: no cover - propagates per-label schema guard
            return None
        out[str(label)] = normalised
    return out


# Gate state


@dataclass(frozen=True, slots=True)
class LatestPriceEntry:
    """One (symbol, exchange) mark in the 60s latest-prices snapshot."""

    symbol: str
    exchange: str
    price: float
    # Exchange-reported price time (ISO-8601) - the staleness signal the
    # stale-leg UI relies on. None when the venue supplies none.
    price_time: str | None = None


@dataclass(frozen=True, slots=True)
class LatestPricesSnapshot:
    """On-disk shape of ``data_ccxt/market/latest_prices.json``."""

    ts: str  # ISO-8601 collection-cycle time
    prices: list[LatestPriceEntry] = field(default_factory=list)


def latest_prices_to_payload(snapshot: LatestPricesSnapshot) -> dict[str, Any]:
    return {
        "ts": snapshot.ts,
        "prices": [
            {
                "symbol": e.symbol,
                "exchange": e.exchange,
                "price": e.price,
                **({"price_time": e.price_time} if e.price_time is not None else {}),
            }
            for e in snapshot.prices
        ],
    }


def latest_prices_from_payload(payload: object) -> LatestPricesSnapshot | None:
    """None on any structural problem - the reader falls back to parquet."""
    if not isinstance(payload, dict):
        return None
    ts = payload.get("ts")
    raw = payload.get("prices")
    if not isinstance(ts, str) or not isinstance(raw, list):
        return None
    entries: list[LatestPriceEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        try:
            entry = LatestPriceEntry(
                symbol=str(item["symbol"]),
                exchange=str(item["exchange"]),
                price=float(item["price"]),
                price_time=(str(item["price_time"]) if item.get("price_time") is not None else None),
            )
        except KeyError, ValueError, TypeError:
            return None
        entries.append(entry)
    return LatestPricesSnapshot(ts=ts, prices=entries)


@dataclass(frozen=True, slots=True)
class KillSwitchSnapshot:
    active: bool
    since: datetime | None
    reason: str | None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HaltSwitchSnapshot:
    halted: bool
    since: datetime | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class PreLiqSnapshot:
    threshold: float
    last_check_at: datetime
    current_max_margin_ratio: float | None
    # Venues currently failing the margin ENTRY gate (utilization over
    # threshold or free margin under the floor) - the per-venue detail behind
    # kill_switch.active.
    unsafe_exchanges: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GateStateSnapshot:
    kill_switch: KillSwitchSnapshot | None
    halt_switch: HaltSwitchSnapshot | None
    pre_liq: PreLiqSnapshot | None


def gate_state_to_payload(snapshot: GateStateSnapshot) -> dict[str, Any]:
    """Serialise a GateStateSnapshot to the JSON dict the bot writes."""
    payload: dict[str, Any] = {}
    if snapshot.kill_switch is not None:  # pragma: no cover - writer always populates all three blocks
        payload["kill_switch"] = {
            "active": snapshot.kill_switch.active,
            "since": _iso_or_none(snapshot.kill_switch.since),
            "reason": snapshot.kill_switch.reason,
            "reasons": list(snapshot.kill_switch.reasons),
        }
    if snapshot.halt_switch is not None:  # pragma: no cover - writer always populates all three blocks
        payload["halt_switch"] = {
            "halted": snapshot.halt_switch.halted,
            "since": _iso_or_none(snapshot.halt_switch.since),
            "reason": snapshot.halt_switch.reason,
        }
    if snapshot.pre_liq is not None:  # pragma: no cover - writer always populates all three blocks
        payload["pre_liq"] = {
            "threshold": snapshot.pre_liq.threshold,
            "last_check_at": snapshot.pre_liq.last_check_at.isoformat(),
            "current_max_margin_ratio": snapshot.pre_liq.current_max_margin_ratio,
            "unsafe_exchanges": list(snapshot.pre_liq.unsafe_exchanges),
        }
    return payload


def gate_state_from_payload(payload: object) -> GateStateSnapshot | None:
    """Parse the bot's JSON payload back into a GateStateSnapshot."""
    if not isinstance(payload, dict):
        return None
    return GateStateSnapshot(
        kill_switch=_parse_kill(payload.get("kill_switch")),
        halt_switch=_parse_halt(payload.get("halt_switch")),
        pre_liq=_parse_pre_liq(payload.get("pre_liq")),
    )


def _parse_str_tuple(raw: object) -> tuple[str, ...]:
    """Lenient list-of-strings: absent/malformed -> () (older writers)."""
    if not isinstance(raw, list):
        return ()
    return tuple(x for x in raw if isinstance(x, str))


def _parse_kill(raw: object) -> KillSwitchSnapshot | None:
    if not isinstance(raw, dict):  # pragma: no cover - shape guard
        return None
    active = raw.get("active")
    if not isinstance(active, bool):  # pragma: no cover - active-field shape guard
        return None
    ok, since = _parse_iso_or_none(raw.get("since"))
    if not ok:  # pragma: no cover - malformed since-iso guard
        return None
    reason = raw.get("reason")
    if reason is not None and not isinstance(reason, str):  # pragma: no cover - reason-field shape guard
        return None
    return KillSwitchSnapshot(active=active, since=since, reason=reason, reasons=_parse_str_tuple(raw.get("reasons")))


def _parse_halt(raw: object) -> HaltSwitchSnapshot | None:
    if not isinstance(raw, dict):  # pragma: no cover - shape guard
        return None
    halted = raw.get("halted")
    if not isinstance(halted, bool):  # pragma: no cover - halted-field shape guard
        return None
    ok, since = _parse_iso_or_none(raw.get("since"))
    if not ok:  # pragma: no cover - malformed since-iso guard
        return None
    reason = raw.get("reason")
    if reason is not None and not isinstance(reason, str):  # pragma: no cover - reason-field shape guard
        return None
    return HaltSwitchSnapshot(halted=halted, since=since, reason=reason)


def _parse_pre_liq(raw: object) -> PreLiqSnapshot | None:
    if not isinstance(raw, dict):  # pragma: no cover - shape guard
        return None
    threshold = raw.get("threshold")
    if not isinstance(threshold, (int, float)):  # pragma: no cover - threshold-field shape guard
        return None
    last = raw.get("last_check_at")
    if not isinstance(last, str):  # pragma: no cover - last-field shape guard
        return None
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:  # pragma: no cover - malformed last-check-at iso
        return None
    cmm = raw.get("current_max_margin_ratio")
    if cmm is not None and not isinstance(cmm, (int, float)):  # pragma: no cover - cmm shape guard
        return None
    return PreLiqSnapshot(
        threshold=float(threshold),
        last_check_at=last_dt,
        current_max_margin_ratio=float(cmm) if cmm is not None else None,
        unsafe_exchanges=_parse_str_tuple(raw.get("unsafe_exchanges")),
    )


# Bot heartbeat (per-mode liveness)


# States the WRITER (bot) may self-report. The reader/API adds "unknown" on top
# (unavailable file, or a live-claiming state gone stale) - it is never written
# to disk.
BOT_HEARTBEAT_WRITER_STATES = frozenset({"starting", "running", "halted", "stopped", "error"})


@dataclass(frozen=True, slots=True)
class BotHeartbeatSnapshot:
    """On-disk representation of ``data_ccxt/bot_heartbeat_<mode>.json``."""

    ts: str
    state: str
    detail: str | None = None
    loop_tick: int | None = None
    uptime_seconds: int | None = None
    version: str | None = None
    # Phase-watchdog telemetry: count of tick phases (scan/open/...) that blew
    # their timeout budget since process start, plus the most recent one.
    # Before these fields the only trace was bot logs - the operator saw "scan
    # timed out" in dry_run while every API error counter read zero.
    phase_timeouts: int | None = None
    last_phase_timeout_ts: str | None = None
    last_phase_timeout_phase: str | None = None


def bot_heartbeat_to_payload(snapshot: BotHeartbeatSnapshot) -> dict[str, Any]:
    """Serialise a BotHeartbeatSnapshot to the JSON dict the bot writes."""
    payload: dict[str, Any] = {"ts": snapshot.ts, "state": snapshot.state}
    if snapshot.detail is not None:
        payload["detail"] = snapshot.detail
    if snapshot.loop_tick is not None:
        payload["loop_tick"] = snapshot.loop_tick
    if snapshot.uptime_seconds is not None:
        payload["uptime_seconds"] = snapshot.uptime_seconds
    if snapshot.version is not None:
        payload["version"] = snapshot.version
    if snapshot.phase_timeouts is not None:
        payload["phase_timeouts"] = snapshot.phase_timeouts
    if snapshot.last_phase_timeout_ts is not None:
        payload["last_phase_timeout_ts"] = snapshot.last_phase_timeout_ts
    if snapshot.last_phase_timeout_phase is not None:
        payload["last_phase_timeout_phase"] = snapshot.last_phase_timeout_phase
    return payload


def bot_heartbeat_from_payload(payload: object) -> BotHeartbeatSnapshot | None:
    """Parse the bot's JSON payload back into a BotHeartbeatSnapshot."""
    if not isinstance(payload, dict):
        return None
    ts = payload.get("ts")
    state = payload.get("state")
    if not isinstance(ts, str) or not isinstance(state, str):
        return None
    return BotHeartbeatSnapshot(
        ts=ts,
        state=state,
        detail=_opt_str(payload.get("detail")),
        loop_tick=_opt_int(payload.get("loop_tick")),
        uptime_seconds=_opt_int(payload.get("uptime_seconds")),
        version=_opt_str(payload.get("version")),
        phase_timeouts=_opt_int(payload.get("phase_timeouts")),
        last_phase_timeout_ts=_opt_str(payload.get("last_phase_timeout_ts")),
        last_phase_timeout_phase=_opt_str(payload.get("last_phase_timeout_phase")),
    )


# Entry scan (why the engine opens nothing)


@dataclass(frozen=True, slots=True)
class EntryCandidate:
    """A pair that passed the scan, and what became of it in that tick."""

    symbol: str
    long_exchange: str
    short_exchange: str
    score: float
    expected_net_usd: float
    # ``opened``, or the rule that stopped it. ``not_reached`` when the opening
    # phase ended before this candidate's turn.
    outcome: str
    # The venues the rule is about; empty when it is about the pair.
    venues: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EntryScanSnapshot:
    """On-disk result of the engine's last finished scan for new entries."""

    ts: str  # ISO-8601
    coins: int
    venue_pairs: int
    dropped: dict[str, int]
    candidates: tuple[EntryCandidate, ...]
    holding: int
    max_positions: int
    min_score: float
    min_history_hours: float
    # Bounds on the average spread, as fractions per 8 hours.
    min_spread_8h: float
    max_spread_8h: float | None


def entry_scan_path(gate_state_path: Path) -> Path:
    """The scan file sits next to the gate state, whose path both the engine and the API already have,
    so neither config needs another key.
    """
    return gate_state_path.parent / f"{gate_state_path.stem}.entry_scan.json"


def entry_scan_to_payload(snapshot: EntryScanSnapshot) -> dict[str, Any]:
    return asdict(snapshot)


def entry_scan_from_payload(payload: object) -> EntryScanSnapshot | None:
    """Parse the file back; ``None`` when it is not what the engine writes."""
    if not isinstance(payload, dict):
        return None
    try:
        return EntryScanSnapshot(
            ts=datetime.fromisoformat(payload["ts"]).isoformat(),
            coins=int(payload["coins"]),
            venue_pairs=int(payload["venue_pairs"]),
            dropped={str(reason): int(count) for reason, count in payload["dropped"].items()},
            candidates=tuple(
                EntryCandidate(**{**item, "venues": tuple(item["venues"])}) for item in payload["candidates"]
            ),
            holding=int(payload["holding"]),
            max_positions=int(payload["max_positions"]),
            min_score=float(payload["min_score"]),
            min_history_hours=float(payload["min_history_hours"]),
            min_spread_8h=float(payload["min_spread_8h"]),
            max_spread_8h=None if payload["max_spread_8h"] is None else float(payload["max_spread_8h"]),
        )
    except KeyError, TypeError, ValueError, AttributeError:
        return None


def _opt_str(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def _opt_int(raw: object) -> int | None:
    # bool is an int subclass - exclude it so a stray ``true`` doesn't become 1.
    if isinstance(raw, bool):  # pragma: no cover - defensive: writer never emits bool here
        return None
    return raw if isinstance(raw, int) else None


def _iso_or_none(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _parse_iso_or_none(raw: object) -> tuple[bool, datetime | None]:
    """Return ``(ok, value)`` where ``ok=False`` flags a malformed value."""
    if raw is None:
        return True, None
    if not isinstance(raw, str):  # pragma: no cover - non-string iso guard
        return False, None
    try:
        return True, datetime.fromisoformat(raw)
    except ValueError:  # pragma: no cover - malformed iso guard
        return False, None


__all__ = [
    "BOT_GATE_STATE_FILENAME_TEMPLATE",
    "BOT_HEARTBEAT_FILENAME_TEMPLATE",
    "BOT_HEARTBEAT_WRITER_STATES",
    "DAEMON_HEARTBEAT_FILENAME",
    "BotHeartbeatSnapshot",
    "EntryCandidate",
    "EntryScanSnapshot",
    "GateStateSnapshot",
    "HaltSwitchSnapshot",
    "HeartbeatSnapshot",
    "KillSwitchSnapshot",
    "PreLiqSnapshot",
    "bot_heartbeat_from_payload",
    "bot_heartbeat_to_payload",
    "entry_scan_from_payload",
    "entry_scan_path",
    "entry_scan_to_payload",
    "gate_state_from_payload",
    "gate_state_to_payload",
    "heartbeat_from_payload",
    "heartbeat_to_payload",
]
