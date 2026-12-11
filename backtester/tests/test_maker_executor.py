"""Unit tests for M5 BacktestExecutor."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from backtester.domain.config import MakerFillModelConfig
from backtester.engine.maker_executor import (
    BacktestExecutor,
    MakerFillParams,
    maker_fill_params_for,
)
from bot.application.services.maker_execution_policy import (
    LegSpec,
    MakerCapabilities,
    MakerConfig,
    Quote,
)
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)
BINANCE = Exchange("binance")
SYM = Symbol("BTCUSDT")


# Fixtures


def _quote(*, bid: str = "100", ask: str = "101") -> Quote:
    return Quote(bid=Decimal(bid), ask=Decimal(ask), mid=(Decimal(bid) + Decimal(ask)) / 2, ts=T0)


def _caps(*, offset_bps: str = "5", timeout_sec: int = 5) -> MakerCapabilities:
    return MakerCapabilities(
        post_only_supported=True,
        default_offset_bps=Decimal(offset_bps),
        default_timeout_sec=timeout_sec,
    )


def _leg(*, side: Side = Side.LONG, qty: str = "10") -> LegSpec:
    return LegSpec(
        side=side,
        symbol=SYM,
        exchange=BINANCE,
        quantity=Quantity(Decimal(qty)),
    )


def _params(
    *,
    capture_rate: str = "0.6",
    maker_fee: str = "0",
    taker_fee: str = "0.0004",
    slippage_bps: str = "10",
) -> MakerFillParams:
    return MakerFillParams(
        capture_rate=Decimal(capture_rate),
        maker_fee_rate=Decimal(maker_fee),
        taker_fee_rate=Decimal(taker_fee),
        slippage_bps=Decimal(slippage_bps),
    )


class _ScriptedRng:
    """A `random.Random`-shaped fake that returns scripted floats."""

    def __init__(self, draws: list[float]) -> None:
        self._draws = list(draws)

    def random(self) -> float:
        return self._draws.pop(0)


# Tests: capture-rate model


class TestCaptureRate:
    def test_maker_fill_when_rng_below_rate(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.5]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(),
            quote=_quote(),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="0.6"),
            now=T0,
        )
        assert result.outcome == "filled"
        assert result.fallback_count == 0
        assert len(result.fills) == 1
        assert result.fills[0].is_maker is True

    def test_taker_fill_when_rng_above_rate(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.7]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(),
            quote=_quote(),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="0.6"),
            now=T0,
        )
        assert result.fallback_count == 1
        assert result.fills[0].is_maker is False

    def test_zero_capture_rate_always_taker(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.0, 0.01, 0.99]))  # type: ignore[arg-type]
        for _ in range(3):
            result = ex.simulate_leg(
                spec=_leg(),
                quote=_quote(),
                caps=_caps(),
                maker_config=MakerConfig(),
                params=_params(capture_rate="0"),
                now=T0,
            )
            assert result.fills[0].is_maker is False

    def test_one_capture_rate_always_maker(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.0, 0.5, 0.999]))  # type: ignore[arg-type]
        for _ in range(3):
            result = ex.simulate_leg(
                spec=_leg(),
                quote=_quote(),
                caps=_caps(),
                maker_config=MakerConfig(),
                params=_params(capture_rate="1"),
                now=T0,
            )
            assert result.fills[0].is_maker is True


class TestKillSwitch:
    def test_disabled_config_skips_capture_roll(self) -> None:
        # rng draw would put us in the maker band, but kill-switch forces taker.
        ex = BacktestExecutor(rng=_ScriptedRng([0.1]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(),
            quote=_quote(),
            caps=_caps(),
            maker_config=MakerConfig(enabled=False),
            params=_params(capture_rate="0.9"),
            now=T0,
        )
        assert result.fills[0].is_maker is False
        assert result.fallback_count == 1


# Tests: fill economics


class TestFillEconomics:
    def test_maker_fill_at_limit_price_zero_slippage(self) -> None:
        # Long: limit = ask * (1 - bps/10000). bps=5 -> 101 * 0.9995 =
        # 100.9495.
        ex = BacktestExecutor(rng=_ScriptedRng([0.0]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(side=Side.LONG),
            quote=_quote(bid="100", ask="101"),
            caps=_caps(offset_bps="5"),
            maker_config=MakerConfig(),
            params=_params(capture_rate="1"),
            now=T0,
        )
        expected_limit = Decimal("101") * (Decimal(1) - Decimal(5) / Decimal(10_000))
        assert result.fills[0].price == expected_limit

    def test_taker_long_pays_above_mid(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.99]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(side=Side.LONG),
            quote=_quote(bid="100", ask="101"),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="0", slippage_bps="10"),
            now=T0,
        )
        mid = Decimal("100.5")
        expected = mid * (Decimal(1) + Decimal(10) / Decimal(10_000))
        assert result.fills[0].price == expected

    def test_taker_short_receives_below_mid(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.99]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(side=Side.SHORT),
            quote=_quote(bid="100", ask="101"),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="0", slippage_bps="10"),
            now=T0,
        )
        mid = Decimal("100.5")
        expected = mid * (Decimal(1) - Decimal(10) / Decimal(10_000))
        assert result.fills[0].price == expected

    def test_maker_fee_can_be_negative_rebate(self) -> None:
        # Aster-style rebate.
        ex = BacktestExecutor(rng=_ScriptedRng([0.0]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(),
            quote=_quote(),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="1", maker_fee="-0.00001"),
            now=T0,
        )
        assert result.fills[0].fee_usd < 0
        assert result.total_fees_usd < 0

    def test_synthetic_fill_id_has_bt_prefix(self) -> None:
        ex = BacktestExecutor(rng=_ScriptedRng([0.0]))  # type: ignore[arg-type]
        result = ex.simulate_leg(
            spec=_leg(),
            quote=_quote(),
            caps=_caps(),
            maker_config=MakerConfig(),
            params=_params(capture_rate="1"),
            now=T0,
        )
        assert result.fills[0].exchange_fill_id.startswith("bt-")


# Tests - determinism


class TestDeterminism:
    def test_same_seed_same_sequence(self) -> None:
        spec = _leg()
        q = _quote()
        caps = _caps()
        mc = MakerConfig()
        p = _params(capture_rate="0.5")

        def run() -> list[bool]:
            ex = BacktestExecutor(rng=random.Random(42))
            return [
                ex.simulate_leg(spec=spec, quote=q, caps=caps, maker_config=mc, params=p, now=T0).fills[0].is_maker
                for _ in range(20)
            ]

        assert run() == run()


# Tests: config validation


class TestConfigValidation:
    def test_default_is_disabled(self) -> None:
        cfg = MakerFillModelConfig()
        assert cfg.enabled is False

    def test_valid_multi_venue_capture_rates_accepted(self) -> None:
        cfg = MakerFillModelConfig(
            enabled=True,
            capture_rate_by_exchange={
                "aster": Decimal("0.8"),
                "binance": Decimal("0.6"),
                "okx": Decimal("0.55"),
            },
        )
        assert cfg.capture_rate_by_exchange["binance"] == Decimal("0.6")

    def test_default_capture_rate_out_of_range_rejected(self) -> None:
        with pytest.raises(ValueError, match="default_capture_rate"):
            MakerFillModelConfig(default_capture_rate=Decimal("1.5"))
        with pytest.raises(ValueError, match="default_capture_rate"):
            MakerFillModelConfig(default_capture_rate=Decimal("-0.1"))

    def test_per_venue_capture_rate_out_of_range_rejected(self) -> None:
        with pytest.raises(ValueError, match="aster"):
            MakerFillModelConfig(
                capture_rate_by_exchange={"aster": Decimal("1.2")},
            )

    def test_unknown_model_rejected(self) -> None:
        with pytest.raises(ValueError, match="unsupported maker_fill_model"):
            MakerFillModelConfig(model="price_cross_within_timeout")


# Tests: profile resolution helper


class TestProfileResolution:
    def test_uses_profile_default_fees(self) -> None:
        # binance profile defaults: see bot/infrastructure/exchanges/profiles/binance.py.
        params = maker_fill_params_for(
            exchange_name="binance",
            config_capture_rate_by_exchange={"binance": Decimal("0.55")},
            default_capture_rate=Decimal("0.6"),
            slippage_bps=Decimal("8"),
        )
        assert params.capture_rate == Decimal("0.55")
        assert params.taker_fee_rate > 0
        assert params.slippage_bps == Decimal("8")

    def test_falls_back_to_default_capture_rate(self) -> None:
        params = maker_fill_params_for(
            exchange_name="okx",
            config_capture_rate_by_exchange={},
            default_capture_rate=Decimal("0.4"),
            slippage_bps=Decimal("12"),
        )
        assert params.capture_rate == Decimal("0.4")
