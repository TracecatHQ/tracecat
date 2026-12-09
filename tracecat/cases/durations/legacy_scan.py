"""Compute durations with legacy anchors by scanning case events in Python.

A legacy anchor has filters or a timestamp path from before the typed
filters (see ``CaseDurationEventAnchor.is_legacy``), which SQL can't match.
Writes keep a legacy anchor from pairing with a change anchor, and reads
show such a pair as event anchors where they can, so a scanned definition
has only event anchors. One that doesn't anyway computes no duration.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationComputation,
    CaseDurationEventAnchor,
    anchor_event_types,
)
from tracecat.cases.durations.types import ComputedDefinition, EventMatch
from tracecat.cases.enums import CaseEventType
from tracecat.concurrency import cooperative_every
from tracecat.db.models import CaseEvent
from tracecat.logger import logger
from tracecat.tables.common import coerce_to_utc_datetime


async def compute_scanned_durations(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: Sequence[uuid.UUID],
    definitions: Sequence[ComputedDefinition],
) -> dict[uuid.UUID, list[CaseDurationComputation]]:
    """Compute each definition for each case from the case's events.

    A definition that pairs a legacy anchor with a change anchor, which the
    scan can't evaluate, computes no duration.
    """
    if not definitions:
        return {case_id: [] for case_id in case_ids}
    if unscannable := [str(d.id) for d in definitions if not _is_scannable(d)]:
        logger.warning(
            "Case duration definitions pair a legacy anchor with a change "
            "anchor; computing no duration for them",
            workspace_id=str(workspace_id),
            definition_ids=unscannable,
        )
    event_types = {
        event_type
        for definition in definitions
        for anchor in (definition.start_anchor, definition.end_anchor)
        if isinstance(anchor, CaseDurationEventAnchor)
        for event_type in anchor_event_types(anchor)
    }
    events_by_case = await _list_case_events_for_cases(
        session, workspace_id, case_ids, event_types
    )
    results_by_case: dict[uuid.UUID, list[CaseDurationComputation]] = {}
    async for case_id in cooperative_every(case_ids, every=8):
        results_by_case[case_id] = await _compute_durations_from_events(
            events_by_case.get(case_id, []), definitions
        )
    return results_by_case


def _is_scannable(definition: ComputedDefinition) -> bool:
    """Whether both anchors are event anchors, which the scan can match."""
    return isinstance(definition.start_anchor, CaseDurationEventAnchor) and isinstance(
        definition.end_anchor, CaseDurationEventAnchor
    )


async def _list_case_events_for_cases(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: Sequence[uuid.UUID],
    event_types: set[CaseEventType],
) -> dict[uuid.UUID, list[CaseEvent]]:
    """The cases' events of the given types, oldest first."""
    stmt = (
        select(CaseEvent)
        .where(
            CaseEvent.workspace_id == workspace_id,
            CaseEvent.case_id.in_(case_ids),
            CaseEvent.type.in_(event_types),
        )
        .order_by(
            CaseEvent.case_id.asc(),
            CaseEvent.created_at.asc(),
            CaseEvent.surrogate_id.asc(),
        )
    )
    result = await session.execute(stmt)
    events_by_case: dict[uuid.UUID, list[CaseEvent]] = {
        case_id: [] for case_id in case_ids
    }
    for event in result.scalars().all():
        events_by_case[event.case_id].append(event)
    return events_by_case


async def _compute_durations_from_events(
    events: Sequence[CaseEvent],
    definitions: Sequence[ComputedDefinition],
) -> list[CaseDurationComputation]:
    results: list[CaseDurationComputation] = []
    async for definition in cooperative_every(definitions, every=32):
        start_anchor = definition.start_anchor
        end_anchor = definition.end_anchor
        if not isinstance(start_anchor, CaseDurationEventAnchor) or not isinstance(
            end_anchor, CaseDurationEventAnchor
        ):
            results.append(CaseDurationComputation.from_matches(definition, None, None))
            continue
        start_match = await _find_matching_event(events, start_anchor)
        end_match = await _find_matching_event(
            events,
            end_anchor,
            earliest_after=start_match.at if start_match else None,
        )
        results.append(
            CaseDurationComputation.from_matches(definition, start_match, end_match)
        )
    return results


async def _find_matching_event(
    events: Sequence[CaseEvent],
    anchor: CaseDurationEventAnchor,
    *,
    earliest_after: datetime | None = None,
) -> EventMatch | None:
    best_match: EventMatch | None = None
    created_at_ordered = anchor.timestamp_path == "created_at"
    reverse_scan = (
        created_at_ordered and anchor.selection is CaseDurationAnchorSelection.LAST
    )
    event_iter = reversed(events) if reverse_scan else events
    event_types = anchor_event_types(anchor)
    filters = anchor.event_path_filters

    async for event in cooperative_every(event_iter, every=128):
        if reverse_scan and earliest_after and event.created_at < earliest_after:
            break
        if event.type not in event_types:
            continue
        if not _matches_filters(event, filters):
            continue
        timestamp = _extract_timestamp(event, anchor)
        if timestamp is None:
            continue
        if earliest_after and timestamp < earliest_after:
            continue
        if created_at_ordered:
            return EventMatch(event.id, timestamp)

        if (
            best_match is None
            or (
                anchor.selection is CaseDurationAnchorSelection.FIRST
                and timestamp < best_match.at
            )
            or (
                anchor.selection is CaseDurationAnchorSelection.LAST
                and timestamp >= best_match.at
            )
        ):
            best_match = EventMatch(event.id, timestamp)

    return best_match


def _matches_filters(event: CaseEvent, filters: dict[str, Any]) -> bool:
    for path, expected in filters.items():
        actual_normalized = _normalize_filter_value(_resolve_field(event, path))
        expected_normalized = _normalize_filter_value(expected)
        if isinstance(expected_normalized, list):
            if actual_normalized is None:
                return False
            if isinstance(actual_normalized, list):
                if not any(item in expected_normalized for item in actual_normalized):
                    return False
            elif actual_normalized not in expected_normalized:
                return False
        elif isinstance(actual_normalized, list):
            if expected_normalized not in actual_normalized:
                return False
        elif actual_normalized != expected_normalized:
            return False
    return True


def _normalize_filter_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple | set):
        return [_normalize_filter_value(item) for item in value]
    return value


def _extract_timestamp(
    event: CaseEvent, anchor: CaseDurationEventAnchor
) -> datetime | None:
    value = _resolve_field(event, anchor.timestamp_path)
    try:
        return coerce_to_utc_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _resolve_field(event: CaseEvent, path: str) -> Any:
    value: Any = event
    for part in path.split("."):
        if isinstance(value, list):
            collected = []
            for item in value:
                if isinstance(item, dict):
                    resolved = item.get(part)
                else:
                    resolved = getattr(item, part, None)
                if resolved is not None:
                    collected.append(resolved)
            if not collected:
                return None
            value = collected
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
        if value is None:
            return None
    return value
