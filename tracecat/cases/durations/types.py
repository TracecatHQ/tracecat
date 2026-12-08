"""Value objects for computing case durations from case events."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracecat.cases.durations.schemas import (
        CaseDurationAnchor,
        CaseDurationDefinitionRead,
    )

type AnchorKey = tuple[Any, ...]
"""What makes two anchors match the same events, so they can share a probe."""


@dataclass(frozen=True, slots=True)
class AnchorProbe:
    """One anchor to match on every case in a batch.

    ``bounds`` lines up with the batch's case IDs: each case's earliest
    allowed event time, or None where that case has no bound.
    """

    anchor: CaseDurationAnchor
    bounds: list[datetime | None]


@dataclass(frozen=True, slots=True)
class EventMatch:
    """The event an anchor matched, and the time it counts from."""

    event_id: uuid.UUID
    at: datetime


@dataclass(frozen=True, slots=True)
class EndProbe:
    """An end anchor and the start probe whose matches bound it."""

    anchor: CaseDurationAnchor
    start_slot: int


@dataclass(frozen=True, slots=True)
class PlannedDefinition:
    """A definition and the positions of its start and end probes."""

    definition: CaseDurationDefinitionRead
    start_slot: int
    end_slot: int


@dataclass(frozen=True, slots=True)
class ProbePlan:
    """The distinct probes a set of definitions needs, and who uses which."""

    start_anchors: list[CaseDurationAnchor]
    end_probes: list[EndProbe]
    rows: list[PlannedDefinition]


@dataclass(frozen=True, slots=True)
class CaseDurationMoveReport:
    """What the one-off move of stored definitions to change anchors did."""

    definitions_seen: int
    definitions_moved: int
    definitions_failed: int
