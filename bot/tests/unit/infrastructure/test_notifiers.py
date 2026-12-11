"""Smoke coverage for NullNotifier + LogNotifier."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from bot.application.ports.notifier import Severity
from bot.infrastructure.notifications import notifiers as notifiers_mod
from bot.infrastructure.notifications.notifiers import LogNotifier, NullNotifier


@pytest.mark.asyncio
async def test_null_notifier_send_is_noop() -> None:
    notifier = NullNotifier()
    await notifier.send(severity=Severity.INFO, message="hi")
    await notifier.send(severity=Severity.WARNING, message="careful")
    await notifier.send(severity=Severity.ERROR, message="boom")


@pytest.mark.asyncio
async def test_log_notifier_dispatches_each_severity_to_correct_level() -> None:
    notifier = LogNotifier()
    with patch.object(notifiers_mod, "logger") as fake_log:
        await notifier.send(severity=Severity.INFO, message="info")
        await notifier.send(severity=Severity.WARNING, message="warn")
        await notifier.send(severity=Severity.ERROR, message="err")

    levels = [call.args[0] for call in fake_log.log.call_args_list]
    assert levels == [logging.INFO, logging.WARNING, logging.ERROR]


@pytest.mark.asyncio
async def test_log_notifier_unknown_severity_falls_back_to_info() -> None:
    """Defensive: any future Severity member without a level mapping should still emit at INFO rather
    than crash.
    """

    class _FakeSeverity:
        value = "phantom"

    notifier = LogNotifier()
    with patch.object(notifiers_mod, "logger") as fake_log:
        await notifier.send(severity=_FakeSeverity(), message="ghost")  # type: ignore[arg-type]
    assert fake_log.log.call_args.args[0] == logging.INFO
