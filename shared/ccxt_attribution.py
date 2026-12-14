"""Broker attribution that ccxt adds to our traffic, and the switch for it."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Final


ATTRIBUTION_ENV: Final = "CCXT_ATTRIBUTION"

_ON: Final = frozenset({"", "on", "1", "true", "yes"})
_OFF: Final = frozenset({"off", "0", "false", "no"})

_KUCOIN: Final = ("KC-API-PARTNER", "KC-API-PARTNER-SIGN", "KC-API-PARTNER-VERIFY")

# ccxt exchange id -> the headers that carry ccxt's identifier.
HEADER_ATTRIBUTION: Final[Mapping[str, tuple[str, ...]]] = {
    "bybit": ("Referer",),  # POST requests: orders, leverage, transfers
    "bitget": ("X-CHANNEL-API-CODE",),  # every private request
    "gate": ("X-Gate-Channel-Id",),  # every request, public ones included
    "kucoin": _KUCOIN,  # every private request
    "kucoinfutures": _KUCOIN,
    "mexc": ("source",),  # every private request
    "bingx": ("X-SOURCE-KEY",),  # every private request
}

# ccxt exchange id -> the prefix ccxt gives a client order id it has to invent.
ORDER_ID_ATTRIBUTION: Final[Mapping[str, str]] = {
    "binanceusdm": "x-cvBPrNm9",
    "okx": "6b9ad766b55dBCDE",  # pragma: allowlist secret - ccxt's public broker id
    "phemex": "CCXT123456",
}


def attribution_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Read the switch. A value that is neither on nor off is an error, not a default."""
    env = os.environ if environ is None else environ
    raw = env.get(ATTRIBUTION_ENV, "").strip().lower()
    if raw in _ON:
        return True
    if raw in _OFF:
        return False
    raise ValueError(f"{ATTRIBUTION_ENV} must be 'on' or 'off', got {raw!r}")


def apply_attribution_switch(client: Any, environ: Mapping[str, str] | None = None) -> None:
    """Remove ccxt's identifier headers from ``client`` when the switch is off."""
    if attribution_enabled(environ):
        return
    names = HEADER_ATTRIBUTION.get(getattr(client, "id", ""), ())
    if not names:
        return
    for name in names:
        client.headers.pop(name, None)
    signed_by_ccxt = client.sign

    def sign(*args: Any, **kwargs: Any) -> Any:
        request = signed_by_ccxt(*args, **kwargs)
        headers = request.get("headers")
        if headers:
            for name in names:
                headers.pop(name, None)
        return request

    client.sign = sign
