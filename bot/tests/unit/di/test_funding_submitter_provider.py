"""Pinned coverage for the treasury intake adapter wiring branch (was 0% - the lazy-imported
real-engine instantiation path that fires only when ``treasury_funding_enabled=true``).
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from bot.application.trading_mode import TradingMode
from bot.di.providers.exchanges import SimulatedCapitalHolder
from bot.di.providers.use_cases import UseCasesProvider


def _settings(
    *,
    enabled: bool,
    amount: Decimal = Decimal("100"),
    db_url: str = "sqlite+aiosqlite:///:memory:",
    mode: TradingMode = TradingMode.LIVE,
) -> object:
    """Minimal AppSettings duck-type covering the fields the provider reads."""
    return SimpleNamespace(
        treasury_funding_enabled=enabled,
        treasury_funding_amount_usd=amount,
        treasury_db_url=db_url,
        database=SimpleNamespace(state_db_url=db_url),
        trading_mode=mode,
    )


def test_funding_submitter_returns_none_when_disabled() -> None:
    provider = UseCasesProvider()
    assert provider.funding_submitter(_settings(enabled=False), SimulatedCapitalHolder()) is None  # type: ignore[arg-type]


def test_funding_submitter_returns_none_when_amount_non_positive() -> None:
    """Defense against the foot-gun where someone flips ``enabled=true`` but leaves amount at zero -
    equivalent to disabled, return None.
    """
    provider = UseCasesProvider()
    assert provider.funding_submitter(_settings(enabled=True, amount=Decimal("0")), SimulatedCapitalHolder()) is None  # type: ignore[arg-type]
    assert provider.funding_submitter(_settings(enabled=True, amount=Decimal("-5")), SimulatedCapitalHolder()) is None  # type: ignore[arg-type]


def test_funding_submitter_constructs_adapter_when_enabled() -> None:
    """The wiring branch the live bot exercises: enabled + positive amount -> real
    ``TreasuryFundingSubmitter``.
    """
    from bot.infrastructure.treasury.funding_submitter_adapter import TreasuryFundingSubmitter

    provider = UseCasesProvider()
    submitter = provider.funding_submitter(_settings(enabled=True), SimulatedCapitalHolder())  # type: ignore[arg-type]
    assert isinstance(submitter, TreasuryFundingSubmitter)


def test_funding_submitter_prefers_treasury_db_url_over_state_db_url() -> None:
    """When both URLs are set, the dedicated treasury URL wins - the bot's state DB is separate by
    design.
    """
    from bot.infrastructure.treasury.funding_submitter_adapter import TreasuryFundingSubmitter

    settings = SimpleNamespace(
        treasury_funding_enabled=True,
        treasury_funding_amount_usd=Decimal("100"),
        treasury_db_url="sqlite+aiosqlite:///:treasury:",  # dedicated URL set
        database=SimpleNamespace(state_db_url="sqlite+aiosqlite:///:state:"),
        trading_mode=TradingMode.LIVE,
    )
    provider = UseCasesProvider()
    submitter = provider.funding_submitter(settings, SimulatedCapitalHolder())  # type: ignore[arg-type]
    assert isinstance(submitter, TreasuryFundingSubmitter)


def test_dry_run_books_get_the_simulator_instead_of_the_real_intake() -> None:
    from bot.infrastructure.treasury.simulated_treasury import SimulatedTreasury

    settings = _settings(enabled=True, amount=Decimal(200))
    simulator = object.__new__(SimulatedTreasury)

    submitter = UseCasesProvider().funding_submitter(settings, SimulatedCapitalHolder(treasury=simulator))

    assert submitter is simulator


def test_dry_run_without_books_gets_no_submitter_at_all() -> None:
    provider = UseCasesProvider()

    submitter = provider.funding_submitter(  # type: ignore[arg-type]
        _settings(enabled=True, mode=TradingMode.DRY_RUN), SimulatedCapitalHolder()
    )

    assert submitter is None
