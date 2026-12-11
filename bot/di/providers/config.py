"""ConfigProvider - config VOs from raw dict."""

from dishka import Provider, Scope, provide

from bot.application.ports.fee_provider import FeeProvider
from bot.domain.services.config import ExitConfig, FilterConfig, ScoringConfig
from bot.infrastructure.config.loader import (
    AppSettings,
    build_app_settings,
    build_exit_config,
    build_filter_config,
    build_scoring_config,
)
from bot.infrastructure.fees.config_fee_provider import ConfigFeeProvider


class ConfigProvider(Provider):
    """Provides domain config VOs, AppSettings, and FeeProvider from raw config."""

    scope = Scope.APP

    def __init__(self, raw_config: dict) -> None:
        super().__init__()
        self._cfg = raw_config

    @provide
    def scoring_config(self) -> ScoringConfig:
        return build_scoring_config(self._cfg)

    @provide
    def filter_config(self) -> FilterConfig:
        # The baseline-floor gate's venue set is a profile fact, not JSON.
        # Source it from the registry so live/dry gate identically and a new
        # quantized venue is picked up by flipping its profile flag alone.
        from bot.infrastructure.exchanges.profiles import all_profiles

        quantized = frozenset(name for name, p in all_profiles().items() if p.funding_quantized)
        return build_filter_config(self._cfg, quantized_funding_venues=quantized)

    @provide
    def exit_config(self) -> ExitConfig:
        return build_exit_config(self._cfg)

    @provide
    def app_settings(self) -> AppSettings:
        return build_app_settings(self._cfg)

    @provide
    def fee_provider(self) -> FeeProvider:
        return ConfigFeeProvider.from_raw_config(self._cfg)
