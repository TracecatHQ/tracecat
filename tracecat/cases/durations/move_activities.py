"""The one-off move of stored duration definitions to change anchors, and the
Temporal activities ``CaseDurationMoveWorkflow`` runs it with.

The move is additive: each converted change anchor is stored next to the
event anchor it came from, which stays as it was, so app versions from
before change anchors keep reading every moved definition.
"""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity

from tracecat.cases.durations.conversion import (
    MOVE_LOCK_KEY,
    convert_stored_definition,
    move_state,
    record_move_done,
)
from tracecat.cases.durations.storage import UnreadableDurationDefinitionError
from tracecat.cases.durations.types import CaseDurationMoveReport
from tracecat.cases.enums import CaseEventType
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import pg_advisory_xact_lock
from tracecat.db.models import CaseDurationDefinition
from tracecat.logger import logger

_LOCK_TIMEOUT = "1min"


async def move_definitions(
    session: AsyncSession,
    *,
    skip_event_types: frozenset[CaseEventType],
) -> CaseDurationMoveReport:
    """Convert every workspace's value-change event anchors, and record that
    the move is done, with the event types it skipped, in the same
    transaction, so writes convert from then on and skip the same fields.

    Needs a session that bypasses row-level security: it reads every
    workspace's definitions. Idempotent: anchors already converted, and
    anchors that stay event anchors, are left as they are. A definition that
    can't be read is logged and left as it is, so one bad row doesn't hold
    up every other workspace.

    Args:
        skip_event_types: Event types the change line backfill couldn't
            parse some events of. Anchors on a field one of them writes
            lines for stay event anchors (see ``convert_stored_definition``).
    """
    if skip_event_types:
        logger.warning(
            "Leaving case duration anchors on fields that event types with "
            "unparsed events write as event anchors",
            event_types=sorted(skip_event_types),
        )
    # Fail fast rather than wait on a long transaction; the activity retries.
    await session.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    # Writes that read the move as not done hold this lock shared until they
    # commit (see ``move_state_for_write``). Taking it first means the
    # select below sees what they wrote, and writes after it see the move as
    # done.
    await pg_advisory_xact_lock(session, MOVE_LOCK_KEY)
    definitions = (
        await session.scalars(
            select(CaseDurationDefinition)
            .order_by(CaseDurationDefinition.workspace_id, CaseDurationDefinition.id)
            # Edits wait for the move to commit, so it overwrites none.
            .with_for_update()
        )
    ).all()
    moved = 0
    failed = 0
    for definition in definitions:
        try:
            if convert_stored_definition(definition, skip_event_types=skip_event_types):
                moved += 1
        except UnreadableDurationDefinitionError as exc:
            failed += 1
            logger.warning(
                "Left a case duration definition unmoved",
                definition_id=str(definition.id),
                workspace_id=str(definition.workspace_id),
                error=str(exc),
            )
    await record_move_done(session, skip_event_types=skip_event_types)
    await session.commit()
    report = CaseDurationMoveReport(
        definitions_seen=len(definitions),
        definitions_moved=moved,
        definitions_failed=failed,
    )
    logger.info("Moved case duration definitions to change anchors", report=report)
    return report


@activity.defn
async def move_case_duration_definitions_activity(
    skip_event_types: list[CaseEventType],
) -> CaseDurationMoveReport:
    """Move every workspace's definitions and record that the move is done.

    Args:
        skip_event_types: Event types the change line backfill couldn't parse
            some events of; anchors on a field they write lines for stay
            event anchors.
    """
    async with get_async_session_bypass_rls_context_manager() as session:
        return await move_definitions(
            session, skip_event_types=frozenset(skip_event_types)
        )


@activity.defn
async def case_duration_move_done_activity() -> bool:
    """Whether the move is already recorded as done."""
    async with get_async_session_bypass_rls_context_manager() as session:
        return (await move_state(session)).done
