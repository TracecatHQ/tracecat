"""Value objects for computing case durations and moving their anchors."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from tracecat.cases.enums import CaseEventType

if TYPE_CHECKING:
    # The schemas module imports this one for ``EventMatch``.
    from tracecat.cases.durations.schemas import CaseDurationAnchor


@dataclass(frozen=True, slots=True)
class EventMatch:
    """The event an anchor matched, and the time it counts from."""

    event_id: uuid.UUID
    at: datetime


@dataclass(frozen=True, slots=True)
class ComputedDefinition:
    """A duration definition with the anchors durations are computed from.

    A side converted from an event anchor is its change anchor here, while
    the API shows it as the event anchor (see
    ``tracecat.cases.durations.storage.StoredDefinition``).
    """

    id: uuid.UUID
    name: str
    description: str | None
    start_anchor: CaseDurationAnchor
    end_anchor: CaseDurationAnchor


@dataclass(frozen=True, slots=True)
class MoveState:
    """Whether stored definitions moved to change anchors, and how writes
    store anchors because of it (see
    ``tracecat.cases.durations.conversion``)."""

    done: bool
    """Once the move is done, writes convert value-change event anchors and
    accept change anchors. Until then, they store event anchors as given and
    reject change anchors."""
    skip_event_types: frozenset[CaseEventType] = frozenset()
    """Event types the change line backfill couldn't parse some events of.
    An anchor on a field these write lines for stays an event anchor."""


MOVE_NOT_DONE = MoveState(done=False)


@dataclass(frozen=True, slots=True)
class CaseDurationMoveReport:
    """What the one-off move of stored definitions to change anchors did."""

    definitions_seen: int
    definitions_moved: int
    definitions_failed: int
