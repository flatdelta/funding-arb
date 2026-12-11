"""Tests for the ExchangeProfile registry."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.ccxt_factory import UnsupportedExchangeError
from bot.infrastructure.exchanges.profiles import (
    BinanceProfile,
    all_profiles,
    profile_for,
    try_profile_for,
)


_REGISTERED_VENUES = (
    "apex",
    "aster",
    "backpack",
    "binance",
    "bingx",
    "bitget",
    "bybit",
    "coinw",
    "dydx",
    "edgex",
    "extended",
    "gate",
    "htx",
    "hyperliquid",
    "kucoin",
    "lighter",
    "mexc",
    "okx",
    "pacifica",
    "phemex",
)


class TestRegistryLookup:
    @pytest.mark.parametrize("name", _REGISTERED_VENUES)
    def test_profile_for_returns_record(self, name: str) -> None:
        profile = profile_for(Exchange(name))
        assert profile.name == name

    def test_profile_for_unknown_raises(self) -> None:
        with pytest.raises(UnsupportedExchangeError, match="bogus"):
            profile_for(Exchange("bogus"))

    def test_try_profile_for_unknown_returns_none(self) -> None:
        assert try_profile_for(Exchange("bogus")) is None

    def test_all_profiles_covers_known_venues(self) -> None:
        keys = set(all_profiles().keys())
        assert keys == set(_REGISTERED_VENUES)

    def test_all_profiles_returns_fresh_dict(self) -> None:
        snapshot = all_profiles()
        snapshot["new_venue"] = BinanceProfile()
        # Mutating the snapshot must not pollute the registry.
        assert "new_venue" not in all_profiles()


class TestProfileShape:
    """Each profile must answer all the structural questions consumers ask."""

    @pytest.mark.parametrize("name", _REGISTERED_VENUES)
    def test_required_fields_present(self, name: str) -> None:
        profile = profile_for(Exchange(name))
        # Identity + transport
        assert isinstance(profile.name, str)
        assert profile.ccxt_class_id is None or isinstance(profile.ccxt_class_id, str)
        assert isinstance(profile.is_dex, bool)
        # Credentials
        assert isinstance(profile.requires_passphrase, bool)
        assert isinstance(profile.requires_user_address, bool)
        # Funding
        fixed = profile.fixed_funding_interval_hours
        assert fixed is None or (isinstance(fixed, int) and fixed > 0)
        assert isinstance(profile.default_taker_fee, Decimal)
        assert isinstance(profile.default_maker_fee, Decimal)
        # Quote source
        assert isinstance(profile.ticker_has_bbo, bool)
        assert isinstance(profile.min_orderbook_depth, int) and profile.min_orderbook_depth >= 1


class TestSpecificFacts:
    """Spot-check facts that downstream consumers depend on."""

    def test_okx_requires_passphrase(self) -> None:
        assert profile_for(Exchange("okx")).requires_passphrase is True

    def test_aster_requires_user_address(self) -> None:
        assert profile_for(Exchange("aster")).requires_user_address is True

    def test_lighter_and_hyperliquid_have_fixed_1h_funding(self) -> None:
        assert profile_for(Exchange("lighter")).fixed_funding_interval_hours == 1
        assert profile_for(Exchange("hyperliquid")).fixed_funding_interval_hours == 1

    def test_binance_uses_usdm_ccxt_id(self) -> None:
        assert profile_for(Exchange("binance")).ccxt_class_id == "binanceusdm"

    def test_aster_ticker_has_no_bbo(self) -> None:
        """Quote callers must skip ticker for Aster and go straight to OB."""
        profile = profile_for(Exchange("aster"))
        assert profile.ticker_has_bbo is False
        assert profile.min_orderbook_depth >= 5

    def test_dex_classification_matches_venue(self) -> None:
        for dex in ("aster", "lighter", "hyperliquid"):
            assert profile_for(Exchange(dex)).is_dex is True, f"{dex} should be DEX"
        for cex in ("binance", "okx", "gate", "bingx", "htx"):
            assert profile_for(Exchange(cex)).is_dex is False, f"{cex} should be CEX"

    def test_htx_is_dry_run_cex(self) -> None:
        p = profile_for(Exchange("htx"))
        assert p.category == "cex"
        assert p.is_dex is False
        assert p.ccxt_class_id == "htx"
        assert p.supports_live_ccxt is False  # dry_run-only for now
        assert p.ticker_has_bbo is True  # fetch_ticker carries bid/ask
        assert p.fixed_funding_interval_hours is None  # API-resolved

    def test_gate_live_enabled(self) -> None:
        p = profile_for(Exchange("gate"))
        assert p.category == "cex" and p.ccxt_class_id == "gate"
        assert p.supports_live_ccxt is True

    def test_kucoin_uses_futures_ccxt_id(self) -> None:
        """CcxtPublicQuoteSource resolves the ccxt class off the profile; KuCoin futures is
        `kucoinfutures`, not `kucoin` (spot).
        """
        p = profile_for(Exchange("kucoin"))
        assert p.category == "cex" and p.is_dex is False
        assert p.ccxt_class_id == "kucoinfutures"
        assert p.supports_live_ccxt is True
        assert p.requires_passphrase is True
        assert p.ticker_has_bbo is True

    def test_phemex_reads_orderbook_not_ticker(self) -> None:
        """Phemex's unified fetch_ticker has no bid/ask + a mis-scaled last, so the quote path must
        skip it (ticker_has_bbo=False).
        """
        p = profile_for(Exchange("phemex"))
        assert p.category == "cex"
        assert p.ccxt_class_id == "phemex"
        assert p.ticker_has_bbo is False
        assert p.supports_live_ccxt is True

    def test_backpack_is_usdc_with_symbol_bridge(self) -> None:
        """Backpack is USDC-margined; canonical bot symbol stays `...USDT` and the profile bridges to
        USDC for the CCXT quote path (HL/Lighter precedent).
        """
        p = profile_for(Exchange("backpack"))
        assert p.category == "cex" and p.is_dex is False
        assert p.ccxt_class_id == "backpack"
        assert p.supports_live_ccxt is False
        assert p.ticker_has_bbo is False
        assert p.fixed_funding_interval_hours == 1
        # USDC symbol round-trip
        assert p.to_ccxt_symbol("SOLUSDT") == "SOL/USDC:USDC"
        assert p.from_ccxt_symbol("SOL/USDC:USDC") == "SOLUSDT"

    def test_hyperliquid_has_ccxt_class_for_quotes_native_for_live(self) -> None:
        """Hyperliquid's CCXT class powers public/dry-run quotes (CcxtPublicQuoteSource)."""
        profile = profile_for(Exchange("hyperliquid"))
        assert profile.ccxt_class_id == "hyperliquid"
        assert profile.supports_live_ccxt is False
        assert profile.requires_user_address is True


class TestFundingRateNormalization:
    """Pin the per-venue funding-rate normalisation behaviour that `ParquetRateRepository._normalize`
    dispatches to.
    """

    def test_aster_prefers_rate_8h_when_nonzero(self) -> None:
        # Per-period rate=0.0001 but 8h-equivalent=0.0008 -> hourly = 0.0008/8 =
        # 0.0001.
        result = profile_for(Exchange("aster")).normalize_funding_rate_to_hourly(
            rate=Decimal("0.0001"), rate_8h=Decimal("0.0008"), csv_iv=Decimal(8)
        )
        assert result == Decimal("0.0001")

    def test_aster_falls_back_to_raw_rate_when_rate_8h_zero(self) -> None:
        # rate_8h=0 is a daemon cold-start anomaly; fall back to the raw `rate`
        # rather than dividing zero.
        result = profile_for(Exchange("aster")).normalize_funding_rate_to_hourly(
            rate=Decimal("0.0002"), rate_8h=Decimal(0), csv_iv=Decimal(8)
        )
        assert result == Decimal("0.0002")

    def test_lighter_divides_rate_by_eight(self) -> None:
        # CCXT's Lighter client returns `rate` as 8h-equivalent even though the
        # protocol settles funding hourly.
        result = profile_for(Exchange("lighter")).normalize_funding_rate_to_hourly(
            rate=Decimal("0.0008"), rate_8h=Decimal(0), csv_iv=Decimal(1)
        )
        assert result == Decimal("0.0001")

    def test_default_divides_by_csv_iv(self) -> None:
        # Hyperliquid inherits the BaseExchangeBehaviour default, which treats
        # `rate` as per-period and divides by the daemon-recorded interval.
        # csv_iv=1 -> identity.
        result = profile_for(Exchange("hyperliquid")).normalize_funding_rate_to_hourly(
            rate=Decimal("0.0003"), rate_8h=Decimal(0), csv_iv=Decimal(1)
        )
        assert result == Decimal("0.0003")

    def test_default_falls_back_to_8h_when_csv_iv_zero(self) -> None:
        # csv_iv=0 is a daemon-side anomaly; fall back to 8h to avoid
        # division-by-zero.
        result = profile_for(Exchange("hyperliquid")).normalize_funding_rate_to_hourly(
            rate=Decimal("0.0008"), rate_8h=Decimal(0), csv_iv=Decimal(0)
        )
        assert result == Decimal("0.0001")


class TestSymbolTranslation:
    """to_ccxt_symbol / from_ccxt_symbol - default USDT vs Lighter/HL USDC."""

    @pytest.mark.parametrize("name", ["binance", "okx", "aster"])
    def test_default_to_ccxt_symbol_is_usdt_perp(self, name: str) -> None:
        assert profile_for(Exchange(name)).to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"

    @pytest.mark.parametrize("name", ["binance", "okx", "aster"])
    def test_default_from_ccxt_symbol_strips_to_canonical(self, name: str) -> None:
        assert profile_for(Exchange(name)).from_ccxt_symbol("BTC/USDT:USDT") == "BTCUSDT"

    @pytest.mark.parametrize("name", ["lighter", "hyperliquid", "pacifica", "dydx", "extended", "edgex"])
    def test_usdc_venue_to_ccxt_symbol_uses_usdc(self, name: str) -> None:
        # Lighter and Hyperliquid perps settle in USDC, not USDT.
        assert profile_for(Exchange(name)).to_ccxt_symbol("0GUSDT") == "0G/USDC:USDC"

    @pytest.mark.parametrize("name", ["lighter", "hyperliquid", "pacifica", "dydx", "extended", "edgex"])
    def test_usdc_venue_from_ccxt_symbol_normalises_to_canonical(self, name: str) -> None:
        # CCXT's USDC-settled symbol collapses back to the bot's canonical
        # '{base}USDT' form - matching the data_daemon's normalisation.
        assert profile_for(Exchange(name)).from_ccxt_symbol("0G/USDC:USDC") == "0GUSDT"


class TestPhaseXMakerCapabilities:
    """Per-venue maker-execution caps on the profile."""

    @pytest.mark.parametrize("name", ["binance", "okx", "aster", "hyperliquid"])
    def test_phase_x_targets_support_post_only(self, name: str) -> None:
        assert profile_for(Exchange(name)).post_only_supported() is True

    @pytest.mark.parametrize("name", ["lighter"])
    def test_phase_x_non_targets_disabled_for_v1(self, name: str) -> None:
        assert profile_for(Exchange(name)).post_only_supported() is False

    def test_default_apply_post_only_uses_gtx_time_in_force(self) -> None:
        # Binance / Aster (Binance fork) encode post-only as TIF=GTX.
        profile = profile_for(Exchange("binance"))
        out = profile.apply_post_only({"reduceOnly": True})
        assert out == {"reduceOnly": True, "timeInForce": "GTX"}

    def test_default_apply_post_only_does_not_mutate_input(self) -> None:
        # The injection returns a new dict so the caller's params dict stays
        # intact (mirrors inject_position_side convention).
        profile = profile_for(Exchange("binance"))
        input_params = {"clientOrderId": "cli-1"}
        out = profile.apply_post_only(input_params)
        assert "timeInForce" not in input_params
        assert out["timeInForce"] == "GTX"

    def test_okx_apply_post_only_sets_post_only_param(self) -> None:
        # OKX's TIF enum doesn't include GTX; it uses the postOnly param.
        profile = profile_for(Exchange("okx"))
        out = profile.apply_post_only({})
        assert out == {"postOnly": True}
        assert "timeInForce" not in out

    def test_default_maker_offset_bps_is_decimal(self) -> None:
        for name in _REGISTERED_VENUES:
            offset = profile_for(Exchange(name)).default_maker_offset_bps()
            assert isinstance(offset, Decimal)
            assert offset >= 0

    def test_default_maker_timeout_is_positive_int(self) -> None:
        for name in _REGISTERED_VENUES:
            timeout = profile_for(Exchange(name)).default_maker_timeout_sec()
            assert isinstance(timeout, int)
            assert timeout > 0

    def test_aster_offset_is_at_most_default(self) -> None:
        # Aster's rebate structure rewards tight maker placement.
        aster_offset = profile_for(Exchange("aster")).default_maker_offset_bps()
        binance_offset = profile_for(Exchange("binance")).default_maker_offset_bps()
        assert aster_offset <= binance_offset

    def test_classify_post_only_error_recognises_binance_2010(self) -> None:
        # Binance returns -2010 with "Order would immediately match and take"
        # when a post-only limit would cross the spread.
        profile = profile_for(Exchange("binance"))
        exc = Exception("-2010 Order would immediately match and take")
        assert profile.classify_post_only_error(exc) == "would_cross"

    def test_classify_post_only_error_recognises_aster_2010(self) -> None:
        # Aster forks Binance error shape; default match handles it.
        profile = profile_for(Exchange("aster"))
        exc = Exception("-2010 Order would immediately match and take")
        assert profile.classify_post_only_error(exc) == "would_cross"

    def test_okx_classifies_51008(self) -> None:
        # OKX's post-only-cross signal is code 51008.
        profile = profile_for(Exchange("okx"))
        exc = Exception("51008 post-only would cross")
        assert profile.classify_post_only_error(exc) == "would_cross"

    def test_classify_returns_none_for_unrelated_error(self) -> None:
        for name in _REGISTERED_VENUES:
            profile = profile_for(Exchange(name))
            assert profile.classify_post_only_error(Exception("insufficient funds")) is None


class TestOrderParamKey:
    """Each venue exposes the right client-id field name for place/lookup."""

    def test_binance_uses_default_new_client_order_id(self) -> None:
        # Default profile (binance) inherits the binance-shape name.
        profile = profile_for(Exchange("binance"))
        assert profile.place_order_param_key() == "newClientOrderId"
        assert profile.lookup_order_param_key() == "origClientOrderId"

    def test_bitget_uses_client_oid(self) -> None:
        profile = profile_for(Exchange("bitget"))
        assert profile.place_order_param_key() == "clientOid"
        assert profile.lookup_order_param_key() == "clientOid"

    def test_bybit_uses_order_link_id(self) -> None:
        # Bybit's native API stores client id under `orderLinkId`, distinct
        # from bitget's `clientOid`.
        profile = profile_for(Exchange("bybit"))
        assert profile.place_order_param_key() == "orderLinkId"
        assert profile.lookup_order_param_key() == "orderLinkId"

    def test_phemex_uses_unified_client_order_id(self) -> None:
        # ccxt phemex maps unified clientOrderId -> native clOrdID on create
        # and cancel/fetch alike; the newClientOrderId default would drop it.
        profile = profile_for(Exchange("phemex"))
        assert profile.place_order_param_key() == "clientOrderId"
        assert profile.lookup_order_param_key() == "clientOrderId"

    def test_mexc_uses_unified_client_order_id(self) -> None:
        # ccxt's mexc CONTRACT create_order maps unified `clientOrderId` to
        # native `externalOid`; the Binance-shape `newClientOrderId` default is
        # a SPOT-only field on MEXC and would silently drop the id.
        profile = profile_for(Exchange("mexc"))
        assert profile.place_order_param_key() == "clientOrderId"
        assert profile.lookup_order_param_key() == "clientOrderId"


class TestMexcLiveBehaviour:
    def test_live_ccxt_enabled(self) -> None:
        assert profile_for(Exchange("mexc")).supports_live_ccxt is True

    def test_client_order_id_fits_external_oid(self) -> None:
        # externalOid caps at 32 chars; sanitizer must turn a 36-char UUID into
        # exactly 32 (dash-stripped), deterministically.
        profile = profile_for(Exchange("mexc"))
        uuid = "dc70fdf1-a31c-4f8e-8e24-dd3a1ab9197b"
        out = profile.sanitize_client_order_id(uuid)
        assert out == uuid.replace("-", "")
        assert len(out) == 32

    def test_margin_mode_call_skipped(self) -> None:
        # Margin mode rides per order (openType, cross default); a plain
        # set_margin_mode maps to switch-leverage and rejects pre-open.
        assert profile_for(Exchange("mexc")).margin_mode_call_supported() is False

    def test_leverage_calls_cover_both_sides_cross(self) -> None:
        calls = profile_for(Exchange("mexc")).leverage_calls(1)
        assert calls == [
            {"openType": 2, "positionType": 1},
            {"openType": 2, "positionType": 2},
        ]

    def test_other_venues_keep_margin_mode_call(self) -> None:
        for venue in ("binance", "okx", "bybit", "bitget"):
            assert profile_for(Exchange(venue)).margin_mode_call_supported() is True

    def test_amounts_convert_through_contract_size(self) -> None:
        # MEXC trades in contracts (vol) like OKX: DOGE contractSize=100 -> 200
        # tokens = 2 contracts.
        profile = profile_for(Exchange("mexc"))
        assert profile.convert_amount_to_native(Decimal("100"), Decimal("200")) == Decimal("2")
        assert profile.convert_filled_to_tokens(Decimal("100"), Decimal("2")) == Decimal("200")
        assert profile.convert_amount_to_native(Decimal("1"), Decimal("7")) == Decimal("7")
        assert profile.convert_filled_to_tokens(Decimal("1"), Decimal("7")) == Decimal("7")


class TestGateLiveBehaviour:
    def test_client_order_id_fits_text_field(self) -> None:
        # Native `text` must start with "t-" and caps at 28 chars.
        profile = profile_for(Exchange("gate"))
        uuid = "dc70fdf1-a31c-4f8e-8e24-dd3a1ab9197b"
        out = profile.sanitize_client_order_id(uuid)
        assert out.startswith("t-")
        assert len(out) == 28
        assert out == "t-" + uuid.replace("-", "")[:26]

    def test_amounts_convert_through_contract_size(self) -> None:
        # Gate perps trade in contracts (DOGE contractSize=10).
        profile = profile_for(Exchange("gate"))
        assert profile.convert_amount_to_native(Decimal("10"), Decimal("100")) == Decimal("10")
        assert profile.convert_filled_to_tokens(Decimal("10"), Decimal("10")) == Decimal("100")
        assert profile.convert_amount_to_native(Decimal("1"), Decimal("7")) == Decimal("7")
        assert profile.convert_filled_to_tokens(Decimal("1"), Decimal("7")) == Decimal("7")

    def test_client_order_id_param_keys(self) -> None:
        profile = profile_for(Exchange("gate"))
        assert profile.place_order_param_key() == "clientOrderId"
        assert profile.lookup_order_param_key() == "clientOrderId"

    def test_margin_mode_skipped_cross_via_leverage(self) -> None:
        # ccxt gate has no set_margin_mode; cross rides through the
        # set_leverage params (leverage=0 + cross_leverage_limit inside ccxt).
        profile = profile_for(Exchange("gate"))
        assert profile.margin_mode_call_supported() is False
        assert profile.leverage_calls(3) == [{"marginMode": "cross"}]


class TestBingxLiveBehaviour:
    def test_live_ccxt_enabled(self) -> None:
        p = profile_for(Exchange("bingx"))
        assert p.supports_live_ccxt is True
        assert p.category == "cex" and p.ccxt_class_id == "bingx"

    def test_client_order_id_param_keys(self) -> None:
        # create maps unified clientOrderId -> native clientOrderID, but
        # fetch_order passes params raw - lookup needs the capital-ID name.
        profile = profile_for(Exchange("bingx"))
        assert profile.place_order_param_key() == "clientOrderId"
        assert profile.lookup_order_param_key() == "clientOrderID"
        # 36-char dashed UUIDs pass verbatim - no sanitize.
        uuid = "dc70fdf1-a31c-4f8e-8e24-dd3a1ab9197b"
        assert profile.sanitize_client_order_id(uuid) == uuid

    def test_lookup_placeholder_is_empty_string(self) -> None:
        # ccxt serialises id=None into a literal `orderId=None` which the query
        # endpoint 109400-rejects; id="" makes it drop the field so
        # clientOrderID-only lookups (place-timeout recovery) resolve.
        assert profile_for(Exchange("bingx")).lookup_order_id_placeholder() == ""

    def test_other_venues_keep_none_placeholder(self) -> None:
        for venue in ("binance", "okx", "mexc", "phemex", "kucoin", "gate"):
            assert profile_for(Exchange(venue)).lookup_order_id_placeholder() is None

    def test_orders_carry_position_side_both(self) -> None:
        # One-way mode: opens and reduceOnly closes need positionSide=both.
        profile = profile_for(Exchange("bingx"))
        out = profile.inject_position_side(side="buy", reduce_only=False, params={"a": 1})
        assert out == {"a": 1, "positionSide": "BOTH"}
        out = profile.inject_position_side(side="sell", reduce_only=True, params={})
        assert out == {"positionSide": "BOTH"}

    def test_leverage_single_call_side_both(self) -> None:
        # One-way mode: side=both sets both buckets in one call (hedge mode
        # would 109400-reject both and demand LONG/SHORT/all).
        assert profile_for(Exchange("bingx")).leverage_calls(2) == [{"side": "BOTH"}]


class TestLighterLiveBehaviour:
    def test_client_order_id_is_deterministic_31bit_int(self) -> None:
        profile = profile_for(Exchange("lighter"))
        uuid_str = "dc70fdf1-a31c-4f8e-8e24-dd3a1ab9197b"
        a = profile.sanitize_client_order_id(uuid_str)
        b = profile.sanitize_client_order_id(uuid_str)
        assert a == b  # deterministic: place/cancel/lookup agree
        assert a.isdigit() and 0 < int(a) <= 0x7FFFFFFF
        # distinct inputs -> distinct ids (probabilistically; pin two)
        assert profile.sanitize_client_order_id("other-uuid") != a

    def test_param_keys_use_unified_client_order_id(self) -> None:
        profile = profile_for(Exchange("lighter"))
        assert profile.place_order_param_key() == "clientOrderId"
        assert profile.lookup_order_param_key() == "clientOrderId"

    def test_orders_carry_zero_integrator_fields(self) -> None:
        # ccxt's sign glue reads the integrator keys unconditionally; zeros
        # disable the 10bps builder fee to ccxt's account (718718) that
        # builderFee=True would route on this ZERO-fee venue.
        out = profile_for(Exchange("lighter")).inject_position_side(side="buy", reduce_only=False, params={"x": 1})
        assert out == {
            "x": 1,
            "integrator_account_index": 0,
            "integrator_taker_fee": 0,
            "integrator_maker_fee": 0,
        }

    def test_margin_and_leverage_call_shapes(self) -> None:
        profile = profile_for(Exchange("lighter"))
        assert profile.margin_mode_extra_params(4) == {"leverage": 4}
        assert profile.leverage_calls(4) == [{"marginMode": "cross"}]

    def test_isolated_only_market_resolves_to_isolated(self) -> None:
        profile = profile_for(Exchange("lighter"))
        iso_market = {"info": {"market_config": {"market_margin_mode": 1}}}
        cross_market = {"info": {"market_config": {"market_margin_mode": 0}}}
        assert profile.resolve_margin_mode("cross", iso_market) == "isolated"
        assert profile.resolve_margin_mode("cross", cross_market) == "cross"
        # Missing metadata -> trust the request (fail open, venue decides).
        assert profile.resolve_margin_mode("cross", None) == "cross"
        assert profile.resolve_margin_mode("cross", {"info": {}}) == "cross"
        # Other venues keep the request untouched.
        assert profile_for(Exchange("binance")).resolve_margin_mode("cross", iso_market) == "cross"

    def test_market_orders_require_price(self) -> None:
        # No native MARKET type: ccxt sends an aggressive IOC limit, so the
        # gateway must pass the max-cross bound instead of None.
        assert profile_for(Exchange("lighter")).market_order_requires_price() is True
        for venue in ("binance", "okx", "bingx", "gate"):
            assert profile_for(Exchange(venue)).market_order_requires_price() is False

    def test_position_delta_fill_resolution_enabled(self) -> None:
        cfg = profile_for(Exchange("lighter")).position_fill_resolution()
        assert cfg is not None
        assert cfg.confirm_budget_sec >= 10

    def test_builder_fee_disabled_in_merged_config(self) -> None:
        from bot.application.trading_mode import TradingMode

        env = {
            "LIGHTER_PRIVATE_KEY": "k" * 80,
            "LIGHTER_ACCOUNT_INDEX": "735420",
            "LIGHTER_API_KEY_INDEX": "4",
            "LIGHTER_SIGNER_LIBRARY_PATH": "vendor/lighter/lighter-signer-linux-amd64.so",
        }
        cfg = profile_for(Exchange("lighter")).merge_ccxt_config({}, env, TradingMode.LIVE)
        opts = cfg["options"]
        assert opts["builderFee"] is False
        # UI key rides in the NESTED auths slot (ccxt >=4.5.50 model); the
        # top-level privateKey is a presence-flag dummy only.
        assert opts["auths"]["735420"]["4"]["lighterPrivateKey"] == "k" * 80
        assert cfg["privateKey"] == "0x" + "00" * 32
        assert opts["accountIndex"] == 735420 and opts["apiKeyIndex"] == 4

    def test_amounts_are_base_units(self) -> None:
        # contractSize=1.0 - base token units, identity conversion.
        profile = profile_for(Exchange("bingx"))
        assert profile.convert_amount_to_native(Decimal("1"), Decimal("29")) == Decimal("29")
        assert profile.convert_filled_to_tokens(Decimal("1"), Decimal("29")) == Decimal("29")


class TestKucoinLiveBehaviour:
    def test_amounts_convert_through_contract_size(self) -> None:
        # KuCoin Futures trades in contracts (DOGE contractSize=100) - without
        # division a token-quantity order is 100x oversized.
        profile = profile_for(Exchange("kucoin"))
        assert profile.convert_amount_to_native(Decimal("100"), Decimal("200")) == Decimal("2")
        assert profile.convert_filled_to_tokens(Decimal("100"), Decimal("2")) == Decimal("200")
        assert profile.convert_amount_to_native(Decimal("1"), Decimal("7")) == Decimal("7")
        assert profile.convert_filled_to_tokens(Decimal("1"), Decimal("7")) == Decimal("7")

    def test_orders_carry_cross_margin_mode(self) -> None:
        # Orders whose marginMode mismatches the symbol setting are rejected
        # with 330005 - the profile injects cross on every order.
        profile = profile_for(Exchange("kucoin"))
        out = profile.inject_position_side(side="long", reduce_only=False, params={"x": 1})
        assert out == {"x": 1, "marginMode": "cross"}

    def test_client_order_id_param_is_client_oid(self) -> None:
        profile = profile_for(Exchange("kucoin"))
        assert profile.place_order_param_key() == "clientOid"
        assert profile.lookup_order_param_key() == "clientOid"


class TestPhemexLiveBehaviour:
    def test_live_ccxt_enabled(self) -> None:
        assert profile_for(Exchange("phemex")).supports_live_ccxt is True

    def test_margin_mode_requires_leverage_param(self) -> None:
        # ccxt set_margin_mode for USDT markets raises ArgumentsRequired
        # without a leverage param - the profile must supply it.
        assert profile_for(Exchange("phemex")).margin_mode_extra_params(3) == {"leverage": 3}

    def test_margin_mode_call_kept(self) -> None:
        # Unlike mexc, phemex has a working standalone margin-mode call.
        assert profile_for(Exchange("phemex")).margin_mode_call_supported() is True

    def test_amounts_are_token_units(self) -> None:
        # USDT-M "g" contracts: contractSize=1, token units 1:1 - the base
        # identity conversion must remain (no OKX/mexc-style division).
        profile = profile_for(Exchange("phemex"))
        assert profile.convert_amount_to_native(Decimal("1"), Decimal("40")) == Decimal("40")
        assert profile.convert_filled_to_tokens(Decimal("1"), Decimal("40")) == Decimal("40")

    def test_position_fill_resolution_budgets(self) -> None:
        # Budgets sized against the measured api-data lag (30-70s): the
        # close-price budget must sit ABOVE the worst measured lag, and other
        # venues must stay opted out (None -> regular fill-poll).
        cfg = profile_for(Exchange("phemex")).position_fill_resolution()
        assert cfg is not None
        assert cfg.price_budget_sec > 70
        assert cfg.confirm_budget_sec >= 10
        for venue in ("binance", "okx", "bybit", "bitget", "mexc"):
            assert profile_for(Exchange(venue)).position_fill_resolution() is None


class TestCategory:
    def test_cex_profiles_are_categorised(self) -> None:
        assert profile_for(Exchange("binance")).category == "cex"
        assert profile_for(Exchange("okx")).category == "cex"

    def test_dex_profiles_are_categorised(self) -> None:
        for name in ("aster", "lighter", "hyperliquid"):
            assert profile_for(Exchange(name)).category == "dex"

    def test_category_consumer_filters_cex_set(self) -> None:
        from bot.infrastructure.market_data.parquet_rate_repository import (
            _cex_exchange_names,
        )

        names = set(_cex_exchange_names())
        assert names == {
            "binance",
            "okx",
            "bybit",
            "bitget",
            "gate",
            "bingx",
            "htx",
            "kucoin",
            "phemex",
            "backpack",
            "mexc",
            "coinw",
        }


class TestBuildRealGatewayDispatch:
    def test_default_path_constructs_ccxt_live_gateway(self) -> None:
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.ccxt_live_gateway import CcxtLiveGateway
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        symbol_filters = MagicMock()
        ctx = GatewayBuildContext(
            exchange=Exchange("binance"),
            mode=TradingMode.TESTNET,
            symbol_filters=symbol_filters,
            aster_api=None,
        )
        # BinanceProfile inherits the default - CCXT path.
        gw = profile_for(Exchange("binance")).build_real_gateway(ctx)
        assert isinstance(gw, CcxtLiveGateway)

    def test_aster_path_constructs_native_gateway(self) -> None:
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        aster_api = MagicMock()
        symbol_filters = MagicMock()
        ctx = GatewayBuildContext(
            exchange=Exchange("aster"),
            mode=TradingMode.LIVE,
            symbol_filters=symbol_filters,
            aster_api=aster_api,
        )
        gw = profile_for(Exchange("aster")).build_real_gateway(ctx)
        assert isinstance(gw, AsterV3Gateway)

    def test_aster_path_raises_when_api_missing(self) -> None:
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        ctx = GatewayBuildContext(
            exchange=Exchange("aster"),
            mode=TradingMode.LIVE,
            symbol_filters=MagicMock(),
            aster_api=None,
        )
        with pytest.raises(RuntimeError, match=r"AsterProfile\.build_real_gateway called without aster_api"):
            profile_for(Exchange("aster")).build_real_gateway(ctx)

    @pytest.mark.asyncio
    async def test_hyperliquid_path_constructs_native_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """HyperliquidProfile.build_real_gateway reads env credentials and returns a
        HyperliquidGateway.
        """
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.hyperliquid.gateway import HyperliquidGateway
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        # Plausible-format credentials (validated by eth_account on real use;
        # here only string-shape matters since we don't sign).
        monkeypatch.setenv("HYPERLIQUID_USER_ADDRESS", "0x" + "a" * 40)
        monkeypatch.setenv("HYPERLIQUID_AGENT_PRIVATE_KEY", "0x" + "b" * 64)

        ctx = GatewayBuildContext(
            exchange=Exchange("hyperliquid"),
            mode=TradingMode.LIVE,
            symbol_filters=MagicMock(),
            aster_api=None,
        )
        gw = profile_for(Exchange("hyperliquid")).build_real_gateway(ctx)
        assert isinstance(gw, HyperliquidGateway)
        await gw.close()  # release the aiohttp session

    @pytest.mark.asyncio
    async def test_edgex_path_constructs_native_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.edgex.gateway import EdgexGateway
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        monkeypatch.setenv("EDGEX_ACCOUNT_ID", "12345")
        monkeypatch.setenv("EDGEX_API_KEY", "key")
        monkeypatch.setenv("EDGEX_API_PASSPHRASE", "pass")
        monkeypatch.setenv("EDGEX_API_SECRET", "secret")  # pragma: allowlist secret
        monkeypatch.setenv("EDGEX_TRADING_PRIVATE_KEY", "0x" + "c" * 64)

        ctx = GatewayBuildContext(
            exchange=Exchange("edgex"),
            mode=TradingMode.LIVE,
            symbol_filters=MagicMock(),
            aster_api=None,
        )
        gw = profile_for(Exchange("edgex")).build_real_gateway(ctx)
        assert isinstance(gw, EdgexGateway)
        await gw.close()  # release the SDK's aiohttp session

    @pytest.mark.asyncio
    async def test_hyperliquid_testnet_uses_testnet_suffix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TESTNET mode reads ``HYPERLIQUID_TESTNET_*`` env vars (not the live names) so the same
        profile object handles both modes.
        """
        from unittest.mock import MagicMock

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.hyperliquid.gateway import HyperliquidGateway
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        monkeypatch.setenv("HYPERLIQUID_TESTNET_USER_ADDRESS", "0x" + "c" * 40)
        monkeypatch.setenv("HYPERLIQUID_TESTNET_AGENT_PRIVATE_KEY", "0x" + "d" * 64)
        # Ensure live names are not set so a wrong suffix would KeyError.
        monkeypatch.delenv("HYPERLIQUID_USER_ADDRESS", raising=False)
        monkeypatch.delenv("HYPERLIQUID_AGENT_PRIVATE_KEY", raising=False)

        ctx = GatewayBuildContext(
            exchange=Exchange("hyperliquid"),
            mode=TradingMode.TESTNET,
            symbol_filters=MagicMock(),
            aster_api=None,
        )
        gw = profile_for(Exchange("hyperliquid")).build_real_gateway(ctx)
        assert isinstance(gw, HyperliquidGateway)
        await gw.close()


class TestMakeMetadataClient:
    @pytest.mark.parametrize("name", ("binance", "okx", "aster", "lighter", "hyperliquid", "extended", "edgex"))
    def test_constructs_ccxt_client_for_each_venue(self, name: str) -> None:
        # `extended` has no ccxt class - its profile overrides
        # make_metadata_client to return the native ExtendedPublicClient, which
        # is duck-typed to the same load_markets/close surface.
        client = profile_for(Exchange(name)).make_metadata_client()
        assert client is not None
        # Returned object must look like a CCXT client - duck-typed via
        # presence of `load_markets` and `close`.
        assert hasattr(client, "load_markets")
        assert hasattr(client, "close")

    def test_bootstrap_symbol_filters_routes_through_make_metadata_client(self) -> None:
        # Sanity: the default `bootstrap_symbol_filters` calls
        # `make_metadata_client`, so subclasses get the consolidated path
        # automatically.
        from unittest.mock import patch

        from bot.infrastructure.exchanges.profiles import BinanceProfile

        bin_profile = BinanceProfile()
        # `bootstrap_symbol_filters` is async; we just need to verify it
        # *would* call make_metadata_client without exercising the network.
        with patch.object(BinanceProfile, "make_metadata_client", return_value=None) as mock_make:
            import asyncio

            from bot.infrastructure.exchanges.profile import FilterBootstrapContext

            ctx = FilterBootstrapContext(
                exchange=Exchange("binance"),
                aster_api=None,
                aster_loader=object(),
                ccxt_loader=object(),
            )
            asyncio.run(bin_profile.bootstrap_symbol_filters(ctx))
        mock_make.assert_called_once()


class TestBootstrapSymbolFiltersDispatch:
    @pytest.mark.asyncio
    async def test_aster_path_calls_native_loader(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from bot.infrastructure.exchanges.profile import FilterBootstrapContext

        aster_api = MagicMock()
        aster_loader = MagicMock()
        aster_loader.load = AsyncMock()
        ccxt_loader = MagicMock()
        ctx = FilterBootstrapContext(
            exchange=Exchange("aster"),
            aster_api=aster_api,
            aster_loader=aster_loader,
            ccxt_loader=ccxt_loader,
        )
        client = await profile_for(Exchange("aster")).bootstrap_symbol_filters(ctx)
        # Aster path returns None (no retained client).
        assert client is None
        aster_loader.load.assert_awaited_once_with(aster_api)

    @pytest.mark.asyncio
    async def test_aster_path_skips_when_api_missing(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from bot.infrastructure.exchanges.profile import FilterBootstrapContext

        aster_loader = MagicMock()
        aster_loader.load = AsyncMock()
        ctx = FilterBootstrapContext(
            exchange=Exchange("aster"),
            aster_api=None,
            aster_loader=aster_loader,
            ccxt_loader=MagicMock(),
        )
        # No api -> no-op (Aster not configured for this deployment).
        result = await profile_for(Exchange("aster")).bootstrap_symbol_filters(ctx)
        assert result is None
        aster_loader.load.assert_not_called()


class TestSettlementCurrency:
    """The venue's own answer to "what is my equity denominated in"."""

    def test_lighter_settles_in_usdc(self) -> None:
        assert profile_for(Exchange("lighter")).settlement_currency() == "USDC"

    @pytest.mark.parametrize("venue", ["binance", "okx", "phemex", "kucoin", "gate", "bingx", "bitget"])
    def test_usdt_venues_keep_the_default(self, venue: str) -> None:
        assert profile_for(Exchange(venue)).settlement_currency() == "USDT"

    def test_the_gateway_is_built_with_the_venue_s_currency(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The declaration is worthless if the construction path drops it - which is exactly what
        happened: the parameter existed with a USDT default and no call site ever passed it.
        """
        from unittest.mock import MagicMock

        import bot.infrastructure.exchanges.ccxt_factory as factory
        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.profile import GatewayBuildContext

        monkeypatch.setattr(factory, "build_ccxt_client", lambda exchange, mode: MagicMock())
        ctx = GatewayBuildContext(
            exchange=Exchange("lighter"),
            mode=TradingMode.LIVE,
            symbol_filters=MagicMock(),
            aster_api=None,
        )

        gateway = profile_for(Exchange("lighter")).build_real_gateway(ctx)

        assert gateway._settlement_currency == "USDC"


class TestLighterFundingPage:
    """ccxt maps lighter's positionFunding endpoint but never wires it to fetchFundingHistory, which
    raises `not supported yet`.
    """

    @staticmethod
    def _client(rows):
        client = MagicMock()
        client.market = MagicMock(return_value={"id": "33", "info": {"market_id": "33"}})
        client.options = {"accountIndex": 735420}
        client.private_get_positionfunding = AsyncMock(return_value={"code": 200, "position_fundings": rows})
        return client

    @pytest.mark.asyncio
    async def test_settlements_arrive_in_ccxt_shape(self) -> None:
        # The live row that exposed the bug, verbatim.
        client = self._client(
            [
                {
                    "timestamp": 1786348800,
                    "market_id": 33,
                    "funding_id": 1367482,
                    "change": "0.812378",
                    "rate": "-0.002634",
                    "position_size": "448.2",
                    "position_side": "long",
                }
            ]
        )

        page = await profile_for(Exchange("lighter")).fetch_funding_page(
            client, ccxt_symbol="KAITO/USDC:USDC", since_ms=1786347000000, limit=100
        )

        assert page == [{"timestamp": 1786348800000, "id": 1367482, "amount": "0.812378"}]

    @pytest.mark.asyncio
    async def test_seconds_become_milliseconds(self) -> None:
        """The paging loop compares against a millisecond anchor; leaving lighter's seconds alone would
        put every settlement before it.
        """
        client = self._client([{"timestamp": 1786348800, "funding_id": 1, "change": "1"}])

        page = await profile_for(Exchange("lighter")).fetch_funding_page(
            client, ccxt_symbol="KAITO/USDC:USDC", since_ms=0, limit=10
        )

        assert page[0]["timestamp"] == 1786348800 * 1000

    @pytest.mark.asyncio
    async def test_the_venue_limit_is_respected(self) -> None:
        """positionFunding rejects limit outside 1..100."""
        client = self._client([])

        await profile_for(Exchange("lighter")).fetch_funding_page(
            client, ccxt_symbol="KAITO/USDC:USDC", since_ms=0, limit=1000
        )

        assert client.private_get_positionfunding.await_args.args[0]["limit"] == 100

    @pytest.mark.asyncio
    async def test_an_empty_answer_is_an_empty_page(self) -> None:
        client = self._client([])
        client.private_get_positionfunding = AsyncMock(return_value={"code": 200})

        page = await profile_for(Exchange("lighter")).fetch_funding_page(
            client, ccxt_symbol="KAITO/USDC:USDC", since_ms=0, limit=10
        )

        assert page == []


class TestAccountEquityAndMaintenance:
    """Where each venue keeps its uPnL-inclusive equity and maintenance margin."""

    @staticmethod
    def _equity(venue: str, raw: dict, ccy: str = "USDT"):
        return profile_for(Exchange(venue)).account_equity(raw, settlement_currency=ccy)

    @staticmethod
    def _maintenance(venue: str, raw: dict, ccy: str = "USDT"):
        return profile_for(Exchange(venue)).maintenance_margin(raw, settlement_currency=ccy)

    # venues where ccxt's total is already equity
    @pytest.mark.parametrize("venue", ["binance", "okx", "kucoin", "bitget", "aster", "hyperliquid"])
    def test_equity_defaults_to_ccxt_total(self, venue: str) -> None:
        assert self._equity(venue, {"info": {"anything": 1}}) is None

    @pytest.mark.parametrize("venue", ["kucoin", "bitget", "mexc", "bingx"])
    def test_no_maintenance_field_means_the_rate_fallback(self, venue: str) -> None:
        assert self._maintenance(venue, {"info": {"data": [{"asset": "USDT", "currency": "USDT"}]}}) is None

    # bybit: unified account, coin row
    def test_bybit_reads_the_coin_row_equity_and_position_mm(self) -> None:
        raw = {
            "info": {
                "result": {
                    "list": [
                        {
                            "totalEquity": "1532.17",
                            "coin": [
                                {"coin": "USDC", "equity": "0.00000165", "walletBalance": "0.00000165"},
                                {
                                    "coin": "USDT",
                                    "equity": "1472.42",
                                    "walletBalance": "1532.42",
                                    "unrealisedPnl": "-60",
                                    "totalPositionMM": "4.2",
                                },
                            ],
                        }
                    ]
                }
            }
        }
        assert self._equity("bybit", raw) == Decimal("1472.42")
        assert self._maintenance("bybit", raw) == Decimal("4.2")

    def test_bybit_empty_string_is_absent_not_zero(self) -> None:
        raw = {"info": {"result": {"list": [{"coin": [{"coin": "USDT", "equity": "", "totalPositionMM": ""}]}]}}}
        assert self._equity("bybit", raw) is None
        assert self._maintenance("bybit", raw) is None

    def test_bybit_missing_shapes_are_none(self) -> None:
        for raw in ({}, {"info": None}, {"info": {"result": {}}}, {"info": {"result": {"list": []}}}):
            assert self._equity("bybit", raw) is None
            assert self._maintenance("bybit", raw) is None

    # gate: wallet + unrealised, wrapped in a list
    def test_gate_adds_unrealised_pnl_to_total(self) -> None:
        raw = {"info": [{"total": "672.46", "unrealised_pnl": "-13.31", "maintenance_margin": "2.9"}]}
        assert self._equity("gate", raw) == Decimal("659.15")
        assert self._maintenance("gate", raw) == Decimal("2.9")

    def test_gate_bare_account_object_and_missing_pnl(self) -> None:
        assert self._equity("gate", {"info": {"total": "10"}}) == Decimal("10")
        assert self._equity("gate", {"info": {"unrealised_pnl": "1"}}) is None
        assert self._equity("gate", {"info": []}) is None
        assert self._maintenance("gate", {"info": []}) is None

    # bingx / mexc: per-asset rows
    def test_bingx_reads_the_asset_row_equity(self) -> None:
        raw = {
            "info": {
                "data": [
                    {"asset": "USDT", "equity": "1521.84", "balance": "1581.84", "unrealizedProfit": "-60"},
                    {"asset": "USDC", "equity": "0"},
                ]
            }
        }
        assert self._equity("bingx", raw) == Decimal("1521.84")
        assert self._equity("bingx", {"info": {"data": "nope"}}) is None
        assert self._equity("bingx", {"info": []}) is None

    def test_mexc_reads_the_currency_row_equity(self) -> None:
        raw = {
            "info": {
                "data": [
                    {"currency": "USDC", "equity": "0"},
                    {"currency": "USDT", "equity": "344.58", "availableBalance": "104.58", "positionMargin": "300"},
                ]
            }
        }
        assert self._equity("mexc", raw) == Decimal("344.58")
        assert self._equity("mexc", {"info": {"data": []}}) is None

    # lighter: collateral + per-position unrealised
    def test_lighter_adds_position_unrealised_to_collateral(self) -> None:
        raw = {
            "info": {
                "accounts": [
                    {
                        "collateral": "363.0",
                        "positions": [{"unrealized_pnl": "-12.5"}, {"unrealized_pnl": "0.5"}, "junk"],
                        "cross_maintenance_margin_requirement": "7.25",
                    }
                ]
            }
        }
        assert self._equity("lighter", raw, "USDC") == Decimal("351.0")
        assert self._maintenance("lighter", raw, "USDC") == Decimal("7.25")

    def test_lighter_missing_shapes_are_none(self) -> None:
        assert self._equity("lighter", {"info": {"accounts": [{"positions": []}]}}, "USDC") is None
        assert self._equity("lighter", {"info": {"accounts": [{"collateral": "5"}]}}, "USDC") == Decimal("5")
        assert self._equity("lighter", {"info": {}}, "USDC") is None
        assert self._maintenance("lighter", {}, "USDC") is None

    # binance / okx: maintenance from the account object
    def test_binance_total_maint_margin(self) -> None:
        assert self._maintenance("binance", {"info": {"totalMaintMargin": "1.20"}}) == Decimal("1.20")
        assert self._maintenance("binance", {"info": []}) is None

    def test_okx_details_row_mmr(self) -> None:
        raw = {"info": {"data": [{"details": [{"ccy": "BTC", "mmr": "9"}, {"ccy": "USDT", "mmr": "1.5"}]}]}}
        assert self._maintenance("okx", raw) == Decimal("1.5")
        assert self._maintenance("okx", {"info": {"data": []}}) is None
        assert self._maintenance("okx", {"info": {"data": [{"details": []}]}}) is None


class TestBalanceInfoHelpers:
    def test_decimal_or_none_rejects_garbage(self) -> None:
        from bot.infrastructure.exchanges.profile import decimal_or_none

        assert decimal_or_none("abc") is None
        assert decimal_or_none(None) is None
        assert decimal_or_none("") is None
        assert decimal_or_none(3) == Decimal(3)

    def test_find_entry_is_case_insensitive_and_shape_safe(self) -> None:
        from bot.infrastructure.exchanges.profile import find_entry

        rows = [{"asset": "usdt", "x": 1}, "junk", {"asset": "USDC"}]
        assert find_entry(rows, "asset", "USDT") == {"asset": "usdt", "x": 1}
        assert find_entry(rows, "asset", "BTC") is None
        assert find_entry({"asset": "USDT"}, "asset", "USDT") is None

    def test_balance_info_needs_a_mapping(self) -> None:
        from bot.infrastructure.exchanges.profile import balance_info, first_mapping

        assert balance_info("nope") is None
        assert first_mapping(["junk"]) is None
        assert first_mapping(None) is None


class TestApplyTimeInForce:
    """The venue spelling of an explicit IOC/FOK on a LIMIT order."""

    def test_default_uses_ccxt_unified_time_in_force(self) -> None:
        profile = profile_for(Exchange("binance"))
        params = {"reduceOnly": True}
        out = profile.apply_time_in_force(params, "IOC")
        assert out == {"reduceOnly": True, "timeInForce": "IOC"}
        assert "timeInForce" not in params

    @pytest.mark.parametrize(
        ("tif", "spelled"),
        [("IOC", "ImmediateOrCancel"), ("FOK", "FillOrKill"), ("GTC", "GoodTillCancel"), ("GTX", "GTX")],
    )
    def test_phemex_spells_the_enum_out(self, tif: str, spelled: str) -> None:
        out = profile_for(Exchange("phemex")).apply_time_in_force({}, tif)
        assert out == {"timeInForce": spelled}

    @pytest.mark.parametrize(
        ("tif", "spelled"),
        [("IOC", "IMMEDIATE_OR_CANCEL"), ("FOK", "FILL_OR_KILL"), ("GTC", "GOOD_TIL_CANCEL")],
    )
    def test_apex_spells_the_enum_out(self, tif: str, spelled: str) -> None:
        """ccxt 4.5.56 uppercases apex's timeInForce param and then compares it against the lowercase
        literal 'ioc', so the unified name never reaches apex's own enum - it is forwarded verbatim
        to a venue that does not know the word.
        """
        out = profile_for(Exchange("apex")).apply_time_in_force({}, tif)
        assert out == {"timeInForce": spelled}

    @pytest.mark.parametrize("name", sorted(all_profiles()))
    def test_every_venue_answers_with_a_non_empty_spelling(self, name: str) -> None:
        """A venue onboarded later must not fall through to an empty or dropped TIF: whatever the
        profile does, an IOC has to arrive as something the gateway can send.
        """
        out = profile_for(Exchange(name)).apply_time_in_force({"reduceOnly": True}, "IOC")
        assert out["reduceOnly"] is True
        assert isinstance(out["timeInForce"], str) and out["timeInForce"]
