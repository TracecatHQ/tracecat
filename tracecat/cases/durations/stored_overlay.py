"""Stored ``case_duration`` records, kept next to durations computed on read.

Kept for rollback compatibility; removed in the contract release, with the
``case_duration`` table. Reads compute durations from case events, but:

- The API released before that change reads the stored records, so syncs
  keep writing the values reads compute (``store_computed_durations``).
- Durations keep their stored record's ID, and their order, as they were
  before durations were computed on read, and a record edited by hand
  through the deprecated record endpoints shows its stored values until a
  later event the definition's anchors use, as the stored-record reads
  showed them (``overlay_stored_records``).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.constants import CHANGE_ANCHOR_EVENT_TYPES
from tracecat.cases.durations.schemas import (
    CaseDurationChangeAnchor,
    CaseDurationComputation,
    CaseDurationRead,
    anchor_event_types,
)
from tracecat.cases.durations.storage import StoredDefinition
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseDuration, CaseEvent

_NO_RECORD = datetime.max.replace(tzinfo=UTC)
"""Sorts durations with no stored record after those with one."""

type _CaseDefinitionKey = tuple[uuid.UUID, uuid.UUID]
"""A case ID and a definition ID."""


async def store_computed_durations(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    computations: Sequence[CaseDurationComputation],
) -> None:
    """Store a case's computed durations as its ``case_duration`` records,
    and remove records of definitions not computed."""
    if computations:
        stmt = pg_insert(CaseDuration).values(
            [
                {
                    "workspace_id": workspace_id,
                    "case_id": case_id,
                    "definition_id": computation.duration_id,
                    "start_event_id": computation.start_event_id,
                    "end_event_id": computation.end_event_id,
                    "started_at": computation.started_at,
                    "ended_at": computation.ended_at,
                    "duration": computation.duration,
                }
                for computation in computations
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["case_id", "definition_id"],
            set_={
                "start_event_id": stmt.excluded.start_event_id,
                "end_event_id": stmt.excluded.end_event_id,
                "started_at": stmt.excluded.started_at,
                "ended_at": stmt.excluded.ended_at,
                "duration": stmt.excluded.duration,
                "updated_at": func.now(),
            },
        )
        # RETURNING + populate_existing refreshes any CaseDuration rows
        # already loaded in this session, which the bulk upsert bypasses.
        upserted = await session.scalars(
            stmt.returning(CaseDuration),
            execution_options={"populate_existing": True},
        )
        upserted.all()

    delete_stmt = delete(CaseDuration).where(
        CaseDuration.workspace_id == workspace_id,
        CaseDuration.case_id == case_id,
    )
    if computations:
        seen = [computation.duration_id for computation in computations]
        delete_stmt = delete_stmt.where(CaseDuration.definition_id.not_in(seen))
    await session.execute(delete_stmt)


async def overlay_stored_records(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: Sequence[uuid.UUID],
    definitions: Sequence[StoredDefinition],
    computed: Mapping[uuid.UUID, Sequence[CaseDurationComputation]],
) -> dict[uuid.UUID, list[CaseDurationRead]]:
    """Durations computed for cases, in the read model, with their stored
    records applied.

    Args:
        session: The workspace's session.
        workspace_id: The workspace.
        case_ids: The cases.
        definitions: The definitions computed, in definition order.
        computed: Each case's computed durations, one per definition.

    Returns:
        Each case's durations: those with a stored record first, in the
        order the records were stored, then the rest in definition order. A
        record edited by hand shows its stored values while the edit is
        current (see ``_edit_is_current``), and a record removed by hand is
        left out until then.
    """
    definition_ids = [definition.id for definition in definitions]
    event_types = {
        definition.id: _definition_event_types(definition) for definition in definitions
    }
    records = await _stored_records(session, workspace_id, case_ids, definition_ids)
    edits = await _latest_hand_edits(session, workspace_id, case_ids, definition_ids)
    # Only edited records need the time of the latest anchor event.
    anchor_events = await _latest_anchor_events(
        session,
        workspace_id,
        {case_id for case_id, _ in edits},
        {
            event_type
            for _, definition_id in edits
            for event_type in event_types[definition_id]
        },
    )
    position = {definition_id: i for i, definition_id in enumerate(definition_ids)}

    results: dict[uuid.UUID, list[CaseDurationRead]] = {}
    for case_id in case_ids:
        reads: list[tuple[datetime, int, CaseDurationRead]] = []
        for computation in computed[case_id]:
            key = (case_id, computation.duration_id)
            record = records.get(key)
            edited_at = edits.get(key)
            if edited_at is not None and _edit_is_current(
                edited_at,
                case_id,
                event_types[computation.duration_id],
                anchor_events,
            ):
                # A record removed by hand stays removed until then.
                if record is None:
                    continue
                read = CaseDurationRead.model_validate(record)
            else:
                read = _computed_read_model(
                    case_id, computation, record_id=record.id if record else None
                )
            reads.append(
                (
                    record.created_at if record else _NO_RECORD,
                    position[computation.duration_id],
                    read,
                )
            )
        reads.sort(key=lambda item: (item[0], item[1]))
        results[case_id] = [read for _, _, read in reads]
    return results


def _definition_event_types(definition: StoredDefinition) -> frozenset[CaseEventType]:
    """The event types either of a definition's anchors, as shown, uses.

    A converted side counts as the event anchor it was converted from, whose
    events the stored-record sync ran after before durations moved to change
    anchors. A change anchor built as one counts every event type that can
    write a change line it matches.
    """
    event_types: set[CaseEventType] = set()
    for anchor in (definition.anchors.start.shown, definition.anchors.end.shown):
        if isinstance(anchor, CaseDurationChangeAnchor):
            event_types.update(CHANGE_ANCHOR_EVENT_TYPES)
        else:
            event_types.update(anchor_event_types(anchor))
    return frozenset(event_types)


def _edit_is_current(
    edited_at: datetime,
    case_id: uuid.UUID,
    event_types: Collection[CaseEventType],
    anchor_events: Mapping[tuple[uuid.UUID, CaseEventType], datetime],
) -> bool:
    """Whether no event of the definition's event types came after the edit.

    A stored-record sync ran only after such an event, so until one comes
    the stored record shows the edit.
    """
    return all(
        at < edited_at
        for event_type in event_types
        if (at := anchor_events.get((case_id, event_type))) is not None
    )


def _computed_read_model(
    case_id: uuid.UUID,
    computation: CaseDurationComputation,
    *,
    record_id: uuid.UUID | None,
) -> CaseDurationRead:
    """A computed duration in the read model.

    Identified by its stored record's ID when one exists, as before durations
    were computed on read, otherwise by its definition's ID.
    """
    return CaseDurationRead(
        id=record_id or computation.duration_id,
        case_id=case_id,
        definition_id=computation.duration_id,
        start_event_id=computation.start_event_id,
        end_event_id=computation.end_event_id,
        started_at=computation.started_at,
        ended_at=computation.ended_at,
        duration=computation.duration,
    )


async def _stored_records(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: Sequence[uuid.UUID],
    definition_ids: Sequence[uuid.UUID],
) -> dict[_CaseDefinitionKey, CaseDuration]:
    """The cases' stored duration records, by case and definition."""
    result = await session.scalars(
        select(CaseDuration).where(
            CaseDuration.workspace_id == workspace_id,
            CaseDuration.case_id.in_(case_ids),
            CaseDuration.definition_id.in_(definition_ids),
        )
    )
    return {(record.case_id, record.definition_id): record for record in result}


async def _latest_hand_edits(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: Sequence[uuid.UUID],
    definition_ids: Sequence[uuid.UUID],
) -> dict[_CaseDefinitionKey, datetime]:
    """When each case's stored record for a definition was last edited by hand.

    Hand edits are ``duration_changed`` events. A removal names the
    definition only in ``old``.
    """
    definition_id = func.coalesce(
        CaseEvent.data["new"]["definition_id"].astext,
        CaseEvent.data["old"]["definition_id"].astext,
    )
    rows = await session.execute(
        select(CaseEvent.case_id, definition_id, func.max(CaseEvent.created_at))
        .where(
            CaseEvent.workspace_id == workspace_id,
            CaseEvent.case_id.in_(case_ids),
            CaseEvent.type == CaseEventType.DURATION_CHANGED,
            definition_id.in_([str(item) for item in definition_ids]),
        )
        .group_by(CaseEvent.case_id, definition_id)
    )
    return {
        (case_id, uuid.UUID(edited_definition_id)): edited_at
        for case_id, edited_definition_id, edited_at in rows.tuples()
    }


async def _latest_anchor_events(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_ids: set[uuid.UUID],
    event_types: set[CaseEventType],
) -> dict[tuple[uuid.UUID, CaseEventType], datetime]:
    """Each case's latest event of each type."""
    if not case_ids or not event_types:
        return {}
    rows = await session.execute(
        select(CaseEvent.case_id, CaseEvent.type, func.max(CaseEvent.created_at))
        .where(
            CaseEvent.workspace_id == workspace_id,
            CaseEvent.case_id.in_(case_ids),
            CaseEvent.type.in_(event_types),
        )
        .group_by(CaseEvent.case_id, CaseEvent.type)
    )
    return {(case_id, event_type): at for case_id, event_type, at in rows.tuples()}
