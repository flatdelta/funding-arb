"""Read ``data_ccxt/bot_gate_state_<mode>.json``."""

from __future__ import annotations

from datetime import UTC, datetime

import orjson

from api.system_view.domain.views import GateStateView
from api.system_view.infrastructure.path_registry import BotGateStatePathRegistry
from shared.json_contracts import (
    GateStateSnapshot,
    PreLiqSnapshot,
    gate_state_from_payload,
    gate_state_to_payload,
)


# Beyond this age the state is flagged ``stale=true`` regardless of file
# contents - bot may have crashed without updating last_check_at.
DEFAULT_STALE_THRESHOLD_SECONDS = 300


class GateStateReader:
    def __init__(
        self,
        registry: BotGateStatePathRegistry,
        stale_threshold_seconds: int = DEFAULT_STALE_THRESHOLD_SECONDS,
    ) -> None:
        self._registry = registry
        self._stale_threshold = stale_threshold_seconds

    def read(self, mode: str, now: datetime | None = None) -> GateStateView:
        anchor = now if now is not None else datetime.now(UTC)
        path = self._registry.path_for(mode)

        if not path.exists():
            return self._unavailable()
        try:
            raw = orjson.loads(path.read_bytes())
        except ValueError, OSError:
            return self._unavailable()

        snapshot = gate_state_from_payload(raw)
        if snapshot is None:
            return self._unavailable()

        # Wire form is the same dict the writer emits - the API view exposes it
        # verbatim so the dashboard can render whatever blocks the bot actually
        # populated. Older bot versions that omit a block keep working (the
        # block comes back as ``None`` here).
        wire = gate_state_to_payload(snapshot)
        return GateStateView(
            available=True,
            stale=self._is_stale(snapshot.pre_liq, anchor),
            kill_switch=wire.get("kill_switch"),
            halt_switch=wire.get("halt_switch"),
            pre_liq=wire.get("pre_liq"),
        )

    def _is_stale(self, pre_liq: PreLiqSnapshot | None, anchor: datetime) -> bool:
        """Stale iff ``pre_liq`` is missing or its ``last_check_at`` is older than the threshold.
        Mirrors the pre-G.4 reader's behaviour, expressed on the typed snapshot.
        """
        if pre_liq is None:
            return True
        return (anchor - pre_liq.last_check_at).total_seconds() > self._stale_threshold

    @staticmethod
    def _unavailable() -> GateStateView:
        return GateStateView(
            available=False,
            stale=True,
            kill_switch=None,
            halt_switch=None,
            pre_liq=None,
        )

    @staticmethod
    def parse_snapshot(raw: object) -> GateStateSnapshot | None:
        """Parse a raw JSON payload into a typed ``GateStateSnapshot``."""
        return gate_state_from_payload(raw)  # pragma: no cover - thin wrapper over already-tested parser
