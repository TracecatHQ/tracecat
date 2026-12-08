"""Write change lines for case events recorded before change lines existed.

Each case event now writes its ``case_event_change`` lines in the same flush
(see ``tracecat.cases.events``). Events recorded before that have none. This
backfill parses each such event with the case feed's event schema and writes
the lines ``change_lines`` gives it, dated and attributed like the event.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.change_line_backfill.types import (
    CaseEventChangeBackfillReport,
    CaseEventChangeBackfillSkipReason,
)
from tracecat.cases.change_lines import change_lines
from tracecat.cases.enums import CaseEventType
from tracecat.cases.event_schemas import (
    CaseEventVariant,
    CreatedEvent,
    DescriptionChangedEvent,
    PayloadChangedEvent,
)
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import CaseEvent, CaseEventChange
from tracecat.logger import logger

BATCH_SIZE = 5000
"""Events read, and their lines written, per transaction."""
_BATCH_PAUSE_SECONDS = 0.2
"""Pause between batches, so the backfill leaves room for live traffic."""
_LOCK_TIMEOUT = "10min"
_BATCH_LOCK_KEY = derive_lock_key_from_parts("case-event-change-backfill")
"""Held for each batch's transaction. A retried attempt can start while a
timed-out one is still running; the lock makes their batches take turns, so
each one's "has no lines" check sees the other's committed lines."""

_EXCLUDED_TYPES = frozenset(
    {
        # Decided: old comments get no lines, not even a "not recorded" stub.
        CaseEventType.COMMENT_CREATED,
        CaseEventType.COMMENT_UPDATED,
        CaseEventType.COMMENT_DELETED,
        CaseEventType.COMMENT_REPLY_CREATED,
        CaseEventType.COMMENT_REPLY_UPDATED,
        CaseEventType.COMMENT_REPLY_DELETED,
        # Changes nothing.
        CaseEventType.CASE_VIEWED,
        # Only written since change lines exist.
        CaseEventType.DURATION_CHANGED,
    }
)
_BACKFILL_TYPES = tuple(t for t in CaseEventType if t not in _EXCLUDED_TYPES)
"""The event types the backfill reads; the others are never scanned."""

_EVENT_ADAPTER: TypeAdapter[CaseEventVariant] = TypeAdapter(CaseEventVariant)
_REPORT_ADAPTER = TypeAdapter(CaseEventChangeBackfillReport)


@dataclass(frozen=True, slots=True)
class _StoredEvent:
    surrogate_id: int
    id: uuid.UUID
    workspace_id: uuid.UUID
    case_id: uuid.UUID
    type: CaseEventType
    data: dict[str, Any] | None
    change_set_id: uuid.UUID | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class _BatchResult:
    lines: list[CaseEventChange]
    events_backfilled: int
    parse_failures: int
    skipped: Counter[CaseEventChangeBackfillSkipReason]


def report_from_heartbeat(
    details: Sequence[object],
) -> CaseEventChangeBackfillReport | None:
    """The progress a previous attempt heartbeated, if any.

    Args:
        details: The activity's heartbeat details, decoded without a type.

    Returns:
        The report to resume from, or None to start from the first event.
    """
    if not details:
        return None
    return _REPORT_ADAPTER.validate_python(details[0])


def _skip_reason(event: CaseEventVariant) -> CaseEventChangeBackfillSkipReason | None:
    match event:
        case CreatedEvent(snapshot=None):
            return CaseEventChangeBackfillSkipReason.CASE_CREATED_WITHOUT_SNAPSHOT
        # Their values are excluded from the stored event and go to the
        # change line only, so an event without lines has nothing to write.
        case (
            PayloadChangedEvent(old=None, new=None)
            | DescriptionChangedEvent(old=None, new=None)
        ):
            return CaseEventChangeBackfillSkipReason.VALUES_NOT_STORED
        case _:
            return None


def _batch_lines(events: Sequence[_StoredEvent]) -> _BatchResult:
    lines: list[CaseEventChange] = []
    events_backfilled = 0
    parse_failures = 0
    skipped: Counter[CaseEventChangeBackfillSkipReason] = Counter()
    for stored in events:
        try:
            # The same shape the case feed validates.
            event = _EVENT_ADAPTER.validate_python(
                {"type": stored.type, **(stored.data or {})}
            )
        except ValidationError:
            parse_failures += 1
            continue
        if (reason := _skip_reason(event)) is not None:
            skipped[reason] += 1
            continue
        event_lines = change_lines(event)
        if not event_lines:
            skipped[CaseEventChangeBackfillSkipReason.NO_CHANGES] += 1
            continue
        events_backfilled += 1
        lines.extend(
            CaseEventChange(
                workspace_id=stored.workspace_id,
                case_id=stored.case_id,
                event_id=stored.id,
                change_set_id=stored.change_set_id,
                field_key=line.field_key,
                old_value=line.old,
                new_value=line.new,
                supersedes_change_id=None,
                is_override=False,
                # The column defaults to the time of the write.
                created_at=stored.created_at,
            )
            for line in event_lines
        )
    return _BatchResult(
        lines=lines,
        events_backfilled=events_backfilled,
        parse_failures=parse_failures,
        skipped=skipped,
    )


class CaseEventChangeBackfill:
    """Backfill change lines for old case events, one transaction per batch."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _next_batch(
        self, *, after_surrogate_id: int, batch_size: int
    ) -> list[_StoredEvent]:
        # case_id leads an index on the lines, so this probe stays narrow.
        has_lines = exists().where(
            CaseEventChange.case_id == CaseEvent.case_id,
            CaseEventChange.event_id == CaseEvent.id,
        )
        rows = await self.session.execute(
            select(
                CaseEvent.surrogate_id,
                CaseEvent.id,
                CaseEvent.workspace_id,
                CaseEvent.case_id,
                CaseEvent.type,
                CaseEvent.data,
                CaseEvent.change_set_id,
                CaseEvent.created_at,
            )
            .where(
                CaseEvent.surrogate_id > after_surrogate_id,
                CaseEvent.type.in_(_BACKFILL_TYPES),
                ~has_lines,
            )
            .order_by(CaseEvent.surrogate_id)
            .limit(batch_size)
        )
        return [
            _StoredEvent(
                surrogate_id=surrogate_id,
                id=event_id,
                workspace_id=workspace_id,
                case_id=case_id,
                type=event_type,
                data=data,
                change_set_id=change_set_id,
                created_at=created_at,
            )
            for (
                surrogate_id,
                event_id,
                workspace_id,
                case_id,
                event_type,
                data,
                change_set_id,
                created_at,
            ) in rows.tuples()
        ]

    async def run(
        self,
        *,
        batch_size: int = BATCH_SIZE,
        resume_from: CaseEventChangeBackfillReport | None = None,
        on_progress: Callable[[CaseEventChangeBackfillReport], None] | None = None,
    ) -> CaseEventChangeBackfillReport:
        """Write the missing lines across all workspaces, committing per batch.

        Events that already have a line are never read, so a rerun writes
        only what is still missing. Events that fail to parse are counted and
        skipped.

        Args:
            batch_size: Events per batch, ordered by ``surrogate_id``.
            resume_from: Progress from an earlier attempt: start after its
                ``last_surrogate_id`` and add to its totals.
            on_progress: Called with the totals after each committed batch.

        Returns:
            The totals for the whole run.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be positive")

        report = resume_from or CaseEventChangeBackfillReport()
        skipped: Counter[CaseEventChangeBackfillSkipReason] = Counter(report.skipped)
        while True:
            # A stalled attempt holding the lock fails this one rather than
            # blocking it, unseen, behind the keep-alive heartbeat.
            await self.session.execute(
                text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
            )
            await pg_advisory_xact_lock(self.session, _BATCH_LOCK_KEY)
            events = await self._next_batch(
                after_surrogate_id=report.last_surrogate_id, batch_size=batch_size
            )
            if not events:
                await self.session.commit()
                break
            batch = _batch_lines(events)
            self.session.add_all(batch.lines)
            await self.session.commit()
            # Nothing written is read again: keep the identity map small.
            self.session.expunge_all()

            skipped.update(batch.skipped)
            report = CaseEventChangeBackfillReport(
                last_surrogate_id=events[-1].surrogate_id,
                batches_processed=report.batches_processed + 1,
                events_scanned=report.events_scanned + len(events),
                events_backfilled=report.events_backfilled + batch.events_backfilled,
                lines_written=report.lines_written + len(batch.lines),
                parse_failures=report.parse_failures + batch.parse_failures,
                skipped=dict(sorted(skipped.items())),
            )
            if on_progress is not None:
                on_progress(report)
            logger.info(
                "Processed case event change backfill batch",
                batch_number=report.batches_processed,
                last_surrogate_id=report.last_surrogate_id,
                events=len(events),
                events_backfilled=batch.events_backfilled,
                lines_written=len(batch.lines),
                parse_failures=batch.parse_failures,
                skipped=sum(batch.skipped.values()),
            )
            await asyncio.sleep(_BATCH_PAUSE_SECONDS)
        return report
