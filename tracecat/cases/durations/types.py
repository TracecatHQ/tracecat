"""Value objects for computing case durations and moving their anchors."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class EventMatch:
    """The event an anchor matched, and the time it counts from."""

    event_id: uuid.UUID
    at: datetime


@dataclass(frozen=True, slots=True)
class CaseDurationMoveReport:
    """What the one-off move of stored definitions to change anchors did."""

    definitions_seen: int
    definitions_moved: int
    definitions_failed: int
