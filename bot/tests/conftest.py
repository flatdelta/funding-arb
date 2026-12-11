"""Set a consistent Decimal context so tests are not sensitive to the environment's default precision,
and provide shared fixtures.
"""

from __future__ import annotations

import decimal


def pytest_configure(config):
    """Pin Decimal precision for reproducible tests."""
    ctx = decimal.getcontext()
    ctx.prec = 28  # Python's default, stated explicitly
