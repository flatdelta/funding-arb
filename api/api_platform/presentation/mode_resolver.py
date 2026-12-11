"""Resolve a path-parameter ``mode`` string against the registry of configured bot deployments."""

from __future__ import annotations

from collections.abc import Iterable

from api.api_platform.application.errors import ModeNotConfiguredError


def resolve_bot_mode(mode_str: str, known: Iterable[str]) -> str:
    known_set = set(known)
    if mode_str not in known_set:
        configured = sorted(known_set)
        raise ModeNotConfiguredError(
            f"bot mode {mode_str!r} is not configured on this API instance; configured: {configured}"
        )
    return mode_str
