"""ApiSettings - env-loaded configuration for the funding-dashboard REST API."""

from __future__ import annotations

import re
from pathlib import Path

import orjson
from pydantic import BaseModel, Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


# Mode IDs go straight into URL paths - restrict to a safe alphabet so a
# malformed JSON entry can't, e.g., introduce traversal segments.
_MODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class BotModeConfig(BaseModel):
    """Per-bot artefact bundle - one record per running bot deployment."""

    state_db_url: str
    config_path: Path
    gate_state_path: Path
    # Optional so existing config_api.json entries (written before the /health
    # endpoint) still validate. When absent, the registry derives the sibling
    # ``bot_heartbeat_<mode>.json`` next to ``gate_state_path``.
    bot_heartbeat_path: Path | None = None


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FUNDING_API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bearer_token: SecretStr = Field(..., description="Shared secret for dashboard/CLI consumers")
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "INFO"

    # CORS - comma-separated list, e.g.:
    #   FUNDING_API_CORS_ORIGINS=https://dashboard.example.com,https://localhost:5173
    cors_origins: str = ""

    # Daemon-level artefacts (shared across all bot deployments)
    # B: parquet dataset roots (`<dir>/dt=YYYY-MM-DD/*.parquet`).
    funding_path: Path = Path("data_ccxt/market/funding_rates")
    liquidity_path: Path = Path("data_ccxt/market/liquidity")
    prices_path: Path = Path("data_ccxt/market/prices_hourly")
    watchlist_path: Path = Path("data_ccxt/market/active_watchlist.json")
    heartbeat_path: Path = Path("data_ccxt/daemon_heartbeat.json")

    # Config of the engine that trades on this data. The spreads view quotes
    # its taker fees and its history rule; without it the view falls back to
    # the venues' entry-tier fees and says nothing about the rule.
    engine_config_path: Path | None = None

    # Bot-modes JSON config
    # Each running bot writes its own SQLite + has its own config + gate-state.
    # Empty / missing file -> zero bots; the API still serves global routes
    # (/funding/snapshot, /health/daemon, /health/freshness, /bots).
    bots_config_path: Path | None = None

    @property
    def bot_modes(self) -> dict[str, BotModeConfig]:
        """Return all bot deployments declared in the JSON config."""
        if (
            self.bots_config_path is None or not self.bots_config_path.exists()
        ):  # pragma: no cover - missing-config guard
            return {}
        try:
            payload = orjson.loads(self.bots_config_path.read_bytes())
        except ValueError, OSError:  # pragma: no cover - guards malformed/unreadable config
            return {}
        if not isinstance(payload, dict):  # pragma: no cover - guards non-object JSON
            return {}
        bots = payload.get("bots")
        if not isinstance(bots, dict):  # pragma: no cover - guards missing/malformed bots block
            return {}
        out: dict[str, BotModeConfig] = {}
        for mode_id, spec in bots.items():
            if not isinstance(mode_id, str) or not _MODE_ID_RE.match(
                mode_id
            ):  # pragma: no cover - per-row schema guard
                continue
            if not isinstance(spec, dict):  # pragma: no cover - per-row schema guard
                continue
            try:
                out[mode_id] = BotModeConfig(**spec)
            except ValidationError, TypeError:  # pragma: no cover - per-row pydantic guard
                continue
        return out
