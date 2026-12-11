"""Events are immutable facts about things that HAVE happened in the domain. They are named in the past
tense (PositionOpened, not OpenPosition).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class DomainEvent:
    """Base class for all domain events. Subclass and add fields."""

    occurred_at: datetime
