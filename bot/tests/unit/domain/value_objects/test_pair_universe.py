"""The pair universe: what build_all generates, and under which flag."""

from __future__ import annotations

import pytest

from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair


DEX = (Exchange("aster"), Exchange("hyperliquid"))
CEX = (Exchange("binance"), Exchange("kucoin"), Exchange("bybit"))


class TestGoldenDefault:
    def test_no_flag_is_todays_universe_bit_for_bit(self) -> None:
        pairs = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX)

        expected = []
        for dex in DEX:
            for cex in CEX:
                expected.append(ExchangePair(long_exchange=dex, short_exchange=cex, dex_side=ExchangeKind.DEX))
                expected.append(ExchangePair(long_exchange=cex, short_exchange=dex, dex_side=ExchangeKind.DEX))
        # Order included: the scan ranks over this list, and a silent
        # reordering would shuffle tie-breaks.
        assert pairs == expected

    def test_explicit_false_equals_default(self) -> None:
        assert ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX) == ExchangePair.build_all(
            dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=False
        )


class TestCexCexFlag:
    def test_flag_adds_both_orientations_of_every_cex_pair(self) -> None:
        pairs = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=True)

        cex_cex = [p for p in pairs if p.dex_side is None]
        got = {(p.long_exchange.name, p.short_exchange.name) for p in cex_cex}
        want = {(a.name, b.name) for a in CEX for b in CEX if a != b}
        assert got == want

    def test_dex_cex_half_is_unchanged_by_the_flag(self) -> None:
        base = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX)
        flagged = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=True)
        assert [p for p in flagged if p.dex_side is not None] == base

    def test_no_dex_dex_ever(self) -> None:
        pairs = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=True)
        dex_names = {e.name for e in DEX}
        assert not [p for p in pairs if p.long_exchange.name in dex_names and p.short_exchange.name in dex_names]

    def test_no_self_pairs_and_no_duplicates(self) -> None:
        pairs = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=True)
        assert all(p.long_exchange != p.short_exchange for p in pairs)
        assert len(pairs) == len(set(pairs))

    def test_count_formula(self) -> None:
        # 2*D*C dex-cex + C*(C-1) cex-cex.
        d, c = len(DEX), len(CEX)
        pairs = ExchangePair.build_all(dex_exchanges=DEX, cex_exchanges=CEX, allow_cex_cex=True)
        assert len(pairs) == 2 * d * c + c * (c - 1)

    def test_pure_cex_universe_needs_no_dex(self) -> None:
        # The bt experiment config: trading_dex=[], cex-cex only.
        pairs = ExchangePair.build_all(dex_exchanges=(), cex_exchanges=CEX, allow_cex_cex=True)
        assert len(pairs) == len(CEX) * (len(CEX) - 1)
        assert all(p.dex_side is None for p in pairs)


class TestHomogeneousPairValueObject:
    def test_cex_cex_pair_is_valid_with_dex_side_none(self) -> None:
        p = ExchangePair(long_exchange=Exchange("bybit"), short_exchange=Exchange("kucoin"), dex_side=None)
        assert p.dex_side is None

    def test_same_exchange_still_refused(self) -> None:
        from bot.domain.value_objects.symbol import ExchangeMismatchError

        with pytest.raises(ExchangeMismatchError):
            ExchangePair(long_exchange=Exchange("bybit"), short_exchange=Exchange("bybit"), dex_side=None)
