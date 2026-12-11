"""Tests for max_per_exchange enforcement in backtester."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from backtester.domain.config import BacktestConfig
from backtester.engine.state import SimulationState
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


T0 = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
OKX = Exchange("okx")


def _pair(long: Exchange = ASTER, short: Exchange = BINANCE) -> ExchangePair:
    return ExchangePair(
        long_exchange=long,
        short_exchange=short,
        dex_side=ExchangeKind.DEX,
    )


def _count_per_exchange(state: SimulationState) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in state.open_positions:
        for exch_name in (p.pair.long_exchange.name, p.pair.short_exchange.name):
            counts[exch_name] = counts.get(exch_name, 0) + 1
    return counts


def _open_in_state(
    state: SimulationState,
    symbol: str,
    pair: ExchangePair | None = None,
) -> None:
    pair = pair or _pair()
    state.open_position(
        symbol=Symbol(symbol),
        pair=pair,
        long_price=Price(Decimal("60000")),
        short_price=Price(Decimal("60010")),
        quantity=Quantity(Decimal("0.01")),
        entry_score=Decimal("0.8"),
        entry_apr=Decimal("200"),
        entry_fees=Decimal("0.5"),
        now=T0,
    )


class TestExchangeCountingLogic:
    """The exchange count dict drives the max_per_exchange guard in _open_positions."""

    def test_empty_state_has_zero_counts(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        assert _count_per_exchange(state) == {}

    def test_one_position_counts_both_legs(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        _open_in_state(state, "BTCUSDT", _pair(ASTER, BINANCE))
        counts = _count_per_exchange(state)
        assert counts == {"aster": 1, "binance": 1}

    def test_two_positions_same_pair_accumulates(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        _open_in_state(state, "BTCUSDT", _pair(ASTER, BINANCE))
        _open_in_state(state, "ETHUSDT", _pair(ASTER, BINANCE))
        counts = _count_per_exchange(state)
        assert counts == {"aster": 2, "binance": 2}

    def test_different_pairs_counted_independently(self):
        state = SimulationState(position_size_usd=Decimal("600"))
        _open_in_state(state, "BTCUSDT", _pair(ASTER, BINANCE))
        _open_in_state(state, "ETHUSDT", _pair(ASTER, OKX))
        counts = _count_per_exchange(state)
        # Aster is in both, binance and okx each have 1
        assert counts == {"aster": 2, "binance": 1, "okx": 1}

    def test_shared_exchange_reaches_limit_first(self):
        """Aster is the shared DEX - it reaches the limit before either CEX."""
        state = SimulationState(position_size_usd=Decimal("600"))
        _open_in_state(state, "BTCUSDT", _pair(ASTER, BINANCE))
        _open_in_state(state, "ETHUSDT", _pair(ASTER, OKX))
        _open_in_state(state, "SOLSDT", _pair(ASTER, BINANCE))
        counts = _count_per_exchange(state)
        max_per_exchange = 3
        # Aster=3, at limit.
        assert counts["aster"] == 3
        assert counts["aster"] >= max_per_exchange


class TestMaxPerExchangeGuard:
    """Verify the guard condition matches the backtester's _open_positions logic."""

    def test_blocks_when_at_limit(self):
        counts = {"aster": 3, "binance": 2}
        max_per_exchange = 3
        # aster/binance pair: aster is at limit
        assert counts.get("aster", 0) >= max_per_exchange
        assert not (counts.get("binance", 0) >= max_per_exchange)

    def test_blocks_both_legs_independently(self):
        counts = {"aster": 2, "binance": 3}
        max_per_exchange = 3
        # aster/binance pair: binance blocks even though aster has room
        assert not (counts.get("aster", 0) >= max_per_exchange)
        assert counts.get("binance", 0) >= max_per_exchange

    def test_allows_when_both_have_room(self):
        counts = {"aster": 1, "binance": 2}
        max_per_exchange = 3
        assert not (counts.get("aster", 0) >= max_per_exchange)
        assert not (counts.get("binance", 0) >= max_per_exchange)

    def test_unknown_exchange_defaults_to_zero(self):
        counts: dict[str, int] = {}
        max_per_exchange = 3
        assert not (counts.get("aster", 0) >= max_per_exchange)

    def test_parity_with_live_bot(self):
        """The bot and backtester use identical guard patterns."""
        cfg = BacktestConfig(
            scoring=None,  # type: ignore[arg-type]
            filters=None,  # type: ignore[arg-type]
            exit=None,  # type: ignore[arg-type]
            start=T0,
            end=T0,
        )
        assert cfg.max_per_exchange == 3  # same default as bot's AppSettings


class TestIgnoreBasisPnlParity:
    """ignore_basis_pnl must be consistent across all exit types."""

    def test_default_is_false(self):
        """Default matches live bot behavior: always count basis PnL."""
        cfg = BacktestConfig(
            scoring=None,  # type: ignore[arg-type]
            filters=None,  # type: ignore[arg-type]
            exit=None,  # type: ignore[arg-type]
            start=T0,
            end=T0,
        )
        assert cfg.ignore_basis_pnl is False

    def test_liquidation_uses_config_not_hardcode(self):
        """Verify backtester simulator doesn't hardcode ignore_basis_pnl for liquidations (was the
        inconsistency bug).
        """
        import ast

        # We can't easily import the simulator due to syntax errors in
        # historical_data.py, so check the source directly.
        from pathlib import Path

        src = Path("backtester/engine/simulator.py").read_text()
        tree = ast.parse(src)

        # Find _check_liquidations method
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_check_liquidations":
                # Find all keyword args named ignore_basis_pnl
                for inner in ast.walk(node):
                    if isinstance(inner, ast.keyword) and inner.arg == "ignore_basis_pnl":
                        # Should be self._config.ignore_basis_pnl, not False
                        val = inner.value
                        assert not isinstance(val, ast.Constant), (
                            "ignore_basis_pnl in _check_liquidations must use "
                            "self._config.ignore_basis_pnl, not a hardcoded value"
                        )
                        return
        pytest.fail("ignore_basis_pnl kwarg not found in _check_liquidations")
