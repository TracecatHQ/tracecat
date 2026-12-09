"""Which SQL probes a batch of duration definitions needs.

Definitions that share an anchor share a probe, so a batch runs one
``LATERAL`` subquery per distinct anchor rather than one per definition (see
``tracecat.cases.durations.probe_sql``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationDefinitionRead,
    is_legacy_anchor,
)

type AnchorKey = str
"""What makes two anchors match the same events, so they can share a probe:
the anchor as JSON."""


@dataclass(frozen=True, slots=True)
class AnchorProbe:
    """One anchor to match on every case in a batch.

    ``bounds`` lines up with the batch's case IDs: each case's earliest
    allowed event time, or None where that case has no bound.
    """

    anchor: CaseDurationAnchor
    bounds: list[datetime | None]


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


def requires_event_scan(definition: CaseDurationDefinitionRead) -> bool:
    """Whether a definition has a legacy anchor, matched by a Python scan."""
    return is_legacy_anchor(definition.start_anchor) or is_legacy_anchor(
        definition.end_anchor
    )


def anchor_key(anchor: CaseDurationAnchor) -> AnchorKey:
    """What makes two anchors match the same events, so they share a probe.

    Only probed anchors get a key: anchors with legacy filters or timestamp
    paths are scanned in Python instead.
    """
    return anchor.model_dump_json()


def plan_probes(definitions: Sequence[CaseDurationDefinitionRead]) -> ProbePlan:
    """Share probes between definitions.

    Definitions with the same start anchor share a start probe. An end probe
    is shared only by definitions that also share the start anchor, because
    the start match bounds it.

    Raises:
        ValueError: If a definition needs a Python scan. Its anchors' keys
            leave out what makes them unprobeable, so they could wrongly share
            a probe with a probeable anchor.
    """
    if scanned := [d.id for d in definitions if requires_event_scan(d)]:
        raise ValueError(f"Definitions {scanned} need a Python scan, not a probe")
    start_slots: dict[AnchorKey, int] = {}
    end_slots: dict[tuple[AnchorKey, AnchorKey], int] = {}
    start_anchors: list[CaseDurationAnchor] = []
    end_probes: list[EndProbe] = []
    rows: list[PlannedDefinition] = []
    for definition in definitions:
        start_key = anchor_key(definition.start_anchor)
        if start_key not in start_slots:
            start_slots[start_key] = len(start_anchors)
            start_anchors.append(definition.start_anchor)
        start_slot = start_slots[start_key]
        end_key = (anchor_key(definition.end_anchor), start_key)
        if end_key not in end_slots:
            end_slots[end_key] = len(end_probes)
            end_probes.append(EndProbe(definition.end_anchor, start_slot))
        rows.append(PlannedDefinition(definition, start_slot, end_slots[end_key]))
    return ProbePlan(start_anchors=start_anchors, end_probes=end_probes, rows=rows)
