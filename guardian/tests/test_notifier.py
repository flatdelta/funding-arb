from __future__ import annotations

from guardian.infrastructure.bot_adapters import Severity
from guardian.infrastructure.notifier import LogNotifier, TelegramNotifierAdapter, build_notifier


class _Inner:
    def __init__(self) -> None:
        self.sent: list[tuple[Severity, str]] = []
        self.closed = False

    async def send(self, *, severity: Severity, message: str) -> None:
        self.sent.append((severity, message))

    async def close(self) -> None:
        self.closed = True


async def test_adapter_maps_severities_and_closes() -> None:
    inner = _Inner()
    adapter = TelegramNotifierAdapter(inner)  # type: ignore[arg-type]
    await adapter.send(severity="error", message="a")
    await adapter.send(severity="info", message="b")
    await adapter.send(severity="bogus", message="c")
    assert inner.sent == [(Severity.ERROR, "a"), (Severity.INFO, "b"), (Severity.WARNING, "c")]
    await adapter.close()
    assert inner.closed


async def test_log_notifier_accepts_every_severity() -> None:
    n = LogNotifier()
    await n.send(severity="info", message="x")
    await n.send(severity="warning", message="x")
    await n.send(severity="error", message="x")
    await n.send(severity="weird", message="x")


def test_build_notifier_picks_telegram_only_with_both_values() -> None:
    assert isinstance(build_notifier(bot_token="", chat_id="1"), LogNotifier)
    assert isinstance(build_notifier(bot_token="t", chat_id=""), LogNotifier)
    assert isinstance(build_notifier(bot_token="t", chat_id="1"), TelegramNotifierAdapter)
