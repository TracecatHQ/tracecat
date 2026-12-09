"""The change line backfill writes the lines old case events never got.

Events are inserted directly with the data shapes stored before change lines
existed, then the backfill runs against Postgres and the lines are read back.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.change_line_backfill import backfill as backfill_module
from tracecat.cases.change_line_backfill.backfill import (
    CaseEventChangeBackfill,
    report_from_heartbeat,
)
from tracecat.cases.change_line_backfill.types import (
    CaseEventChangeBackfillReport,
    CaseEventChangeBackfillSkipReason,
)
from tracecat.cases.change_lines import change_lines
from tracecat.cases.enums import (
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
    CaseVerdict,
)
from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    AttachmentCreatedEvent,
    CaseEventVariant,
    ClosedEvent,
    DropdownValueChangedEvent,
    FieldDiff,
    FieldsChangedEvent,
    ParentChangedEvent,
    PriorityChangedEvent,
    ReopenedEvent,
    SeverityChangedEvent,
    StatusChangedEvent,
    TableRowLinkedEvent,
    TagAddedEvent,
    TagRemovedEvent,
    TaskStatusChangedEvent,
    UpdatedEvent,
    VerdictChangedEvent,
)
from tracecat.cases.schemas import CaseRef
from tracecat.db.models import CaseEvent, CaseEventChange

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

_T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

type _Line = tuple[str, Any, Any]


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backfill_module, "_BATCH_PAUSE_SECONDS", 0)


def _stored(
    role: Role,
    case_id: uuid.UUID,
    event_type: CaseEventType,
    data: dict[str, Any] | None,
    *,
    minute: int,
    change_set_id: uuid.UUID | None = None,
) -> CaseEvent:
    """An event row as written before change lines existed."""
    assert role.workspace_id is not None
    return CaseEvent(
        workspace_id=role.workspace_id,
        case_id=case_id,
        type=event_type,
        data=data,
        change_set_id=change_set_id,
        created_at=_T0 + timedelta(minutes=minute),
    )


def _from(
    role: Role, case_id: uuid.UUID, event: CaseEventVariant, *, minute: int
) -> CaseEvent:
    """An event row stored the way the events service stores the model."""
    return _stored(
        role,
        case_id,
        event.type,
        event.model_dump(exclude={"type"}, mode="json"),
        minute=minute,
    )


async def _lines_by_event(
    session: AsyncSession, event_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[CaseEventChange]]:
    rows = await session.scalars(
        sa.select(CaseEventChange)
        .where(CaseEventChange.event_id.in_(event_ids))
        .order_by(CaseEventChange.field_key)
    )
    result: dict[uuid.UUID, list[CaseEventChange]] = {}
    for row in rows:
        result.setdefault(row.event_id, []).append(row)
    return result


def _values(lines: list[CaseEventChange]) -> list[_Line]:
    return [(line.field_key, line.old_value, line.new_value) for line in lines]


async def test_backfill_writes_change_lines_for_each_field_family(
    session: AsyncSession, svc_role: Role
) -> None:
    case_id = uuid.uuid4()
    assignee_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    task_id = uuid.uuid4()
    attachment_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    change_set_id = uuid.uuid4()

    models: list[tuple[CaseEventVariant, list[_Line]]] = [
        (
            StatusChangedEvent(old=CaseStatus.NEW, new=CaseStatus.IN_PROGRESS),
            [("status", "new", "in_progress")],
        ),
        (
            ClosedEvent(old=CaseStatus.IN_PROGRESS, new=CaseStatus.CLOSED),
            [("status", "in_progress", "closed")],
        ),
        (
            ReopenedEvent(old=CaseStatus.CLOSED, new=CaseStatus.IN_PROGRESS),
            [("status", "closed", "in_progress")],
        ),
        (
            PriorityChangedEvent(old=CasePriority.LOW, new=CasePriority.HIGH),
            [("priority", "low", "high")],
        ),
        (
            SeverityChangedEvent(old=CaseSeverity.LOW, new=CaseSeverity.CRITICAL),
            [("severity", "low", "critical")],
        ),
        (
            VerdictChangedEvent(old=None, new=CaseVerdict.TRUE_POSITIVE),
            [("verdict", None, "true_positive")],
        ),
        (
            AssigneeChangedEvent(old=None, new=assignee_id),
            [("assignee", None, str(assignee_id))],
        ),
        (
            UpdatedEvent(field="summary", old="Phish", new="Phishing"),
            [("summary", "Phish", "Phishing")],
        ),
        (
            FieldsChangedEvent(
                changes=[
                    FieldDiff(field="hostname", old=None, new="web-1"),
                    FieldDiff(field="score", old=3, new=8),
                ]
            ),
            [("field:hostname", None, "web-1"), ("field:score", 3, 8)],
        ),
        (
            TagAddedEvent(tag_id=tag_id, tag_ref="triage", tag_name="Triage"),
            [(f"tag:{tag_id}", False, True)],
        ),
        (
            TagRemovedEvent(tag_id=tag_id, tag_ref="triage", tag_name="Triage"),
            [(f"tag:{tag_id}", True, False)],
        ),
        (
            DropdownValueChangedEvent(
                definition_id="def-1",
                definition_ref="source",
                definition_name="Source",
                old_option_id="opt-1",
                new_option_id="opt-2",
            ),
            [("dropdown:def-1", "opt-1", "opt-2")],
        ),
        (
            TaskStatusChangedEvent(
                task_id=task_id,
                title="Contain",
                old=CaseTaskStatus.TODO,
                new=CaseTaskStatus.COMPLETED,
            ),
            [(f"task:{task_id}:status", "todo", "completed")],
        ),
        (
            AttachmentCreatedEvent(
                attachment_id=attachment_id,
                file_name="mail.eml",
                content_type="message/rfc822",
                size=42,
            ),
            [
                (
                    f"attachment:{attachment_id}",
                    None,
                    {
                        "file_name": "mail.eml",
                        "content_type": "message/rfc822",
                        "size": 42,
                    },
                )
            ],
        ),
        (
            ParentChangedEvent(old=None, new=CaseRef(id=parent_id, short_id="CASE-1")),
            [("parent", None, str(parent_id))],
        ),
        (
            TableRowLinkedEvent(table_id=table_id, row_id=row_id),
            [(f"row:{table_id}:{row_id}", False, True)],
        ),
    ]
    events = [
        _from(svc_role, case_id, model, minute=i) for i, (model, _) in enumerate(models)
    ]
    # Older shapes, written before the fields they now default.
    old_attachment_delete = _stored(
        svc_role,
        case_id,
        CaseEventType.ATTACHMENT_DELETED,
        {"attachment_id": str(attachment_id), "file_name": "mail.eml"},
        minute=100,
        change_set_id=change_set_id,
    )
    old_task_create = _stored(
        svc_role,
        case_id,
        CaseEventType.TASK_CREATED,
        {"task_id": str(task_id), "title": "Contain"},
        minute=101,
    )
    session.add_all([*events, old_attachment_delete, old_task_create])
    await session.commit()

    report = await CaseEventChangeBackfill(session).run()

    all_events = [*events, old_attachment_delete, old_task_create]
    lines = await _lines_by_event(session, [event.id for event in all_events])
    for event, (model, expected) in zip(events, models, strict=True):
        assert _values(lines[event.id]) == expected
        # The same lines the events service writes for the event.
        assert _values(lines[event.id]) == [
            (line.field_key, line.old, line.new)
            for line in sorted(change_lines(model), key=lambda line: line.field_key)
        ]
    assert _values(lines[old_attachment_delete.id]) == [
        (
            f"attachment:{attachment_id}",
            {"file_name": "mail.eml", "content_type": None, "size": None},
            None,
        )
    ]
    assert _values(lines[old_task_create.id]) == [
        (f"task:{task_id}", None, {"title": "Contain"})
    ]

    for event in all_events:
        for line in lines[event.id]:
            assert line.created_at == event.created_at
            assert line.workspace_id == event.workspace_id
            assert line.case_id == case_id
            assert line.change_set_id == event.change_set_id
            assert line.is_override is False
            assert line.supersedes_change_id is None
    assert lines[old_attachment_delete.id][0].change_set_id == change_set_id

    line_count = sum(len(event_lines) for event_lines in lines.values())
    assert report == CaseEventChangeBackfillReport(
        last_surrogate_id=old_task_create.surrogate_id,
        batches_processed=1,
        events_scanned=len(all_events),
        events_backfilled=len(all_events),
        lines_written=line_count,
        skipped={},
    )


async def test_backfill_skips_and_counts_events_it_cannot_backfill(
    session: AsyncSession, svc_role: Role
) -> None:
    case_id = uuid.uuid4()
    comment = {"comment_id": str(uuid.uuid4()), "thread_root_id": str(uuid.uuid4())}
    has_line = _from(
        svc_role,
        case_id,
        PriorityChangedEvent(old=CasePriority.LOW, new=CasePriority.HIGH),
        minute=0,
    )
    not_scanned = [
        _stored(svc_role, case_id, CaseEventType.COMMENT_CREATED, comment, minute=1),
        _stored(svc_role, case_id, CaseEventType.COMMENT_UPDATED, comment, minute=2),
        _stored(
            svc_role,
            case_id,
            CaseEventType.COMMENT_REPLY_DELETED,
            {**comment, "delete_mode": "hard"},
            minute=3,
        ),
        _stored(svc_role, case_id, CaseEventType.CASE_VIEWED, {}, minute=4),
        _stored(
            svc_role,
            case_id,
            CaseEventType.DURATION_CHANGED,
            {"duration_id": str(uuid.uuid4())},
            minute=5,
        ),
    ]
    created = _stored(svc_role, case_id, CaseEventType.CASE_CREATED, {}, minute=6)
    payload = _stored(svc_role, case_id, CaseEventType.PAYLOAD_CHANGED, {}, minute=7)
    empty_fields = _stored(
        svc_role, case_id, CaseEventType.FIELDS_CHANGED, {"changes": []}, minute=8
    )
    unparseable = _stored(
        svc_role,
        case_id,
        CaseEventType.STATUS_CHANGED,
        {"old": "not-a-status", "new": "closed"},
        minute=9,
    )
    null_data = _stored(svc_role, case_id, CaseEventType.TAG_ADDED, None, minute=10)
    backfillable = _from(
        svc_role,
        case_id,
        SeverityChangedEvent(old=CaseSeverity.LOW, new=CaseSeverity.HIGH),
        minute=11,
    )
    skipped = [created, payload, empty_fields, unparseable, null_data]
    session.add_all([has_line, *not_scanned, *skipped, backfillable])
    await session.flush()
    assert svc_role.workspace_id is not None
    existing = CaseEventChange(
        workspace_id=svc_role.workspace_id,
        case_id=case_id,
        event_id=has_line.id,
        field_key="priority",
        old_value="low",
        new_value="high",
    )
    session.add(existing)
    await session.commit()

    backfill = CaseEventChangeBackfill(session)
    report = await backfill.run()

    all_ids = [has_line.id, *(e.id for e in not_scanned + skipped), backfillable.id]
    lines = await _lines_by_event(session, all_ids)
    assert set(lines) == {has_line.id, backfillable.id}
    assert [line.id for line in lines[has_line.id]] == [existing.id]
    assert _values(lines[backfillable.id]) == [("severity", "low", "high")]
    assert report == CaseEventChangeBackfillReport(
        last_surrogate_id=backfillable.surrogate_id,
        batches_processed=1,
        events_scanned=len(skipped) + 1,
        events_backfilled=1,
        lines_written=1,
        parse_failure_types={
            CaseEventType.STATUS_CHANGED: 1,
            CaseEventType.TAG_ADDED: 1,
        },
        skipped={
            CaseEventChangeBackfillSkipReason.CASE_CREATED_WITHOUT_SNAPSHOT: 1,
            CaseEventChangeBackfillSkipReason.NO_CHANGES: 1,
            CaseEventChangeBackfillSkipReason.VALUES_NOT_STORED: 1,
        },
    )
    assert report.parse_failures == 2

    # A rerun reads only the events that still have no lines, and writes none.
    rerun = await backfill.run()
    assert rerun.lines_written == 0
    assert rerun.events_backfilled == 0
    assert rerun.events_scanned == len(skipped)
    after_rerun = await _lines_by_event(session, all_ids)
    assert {k: [line.id for line in v] for k, v in after_rerun.items()} == {
        k: [line.id for line in v] for k, v in lines.items()
    }


async def test_backfill_commits_batch_by_batch_and_resumes(
    session: AsyncSession, svc_role: Role
) -> None:
    case_id = uuid.uuid4()
    events = [
        _from(
            svc_role,
            case_id,
            UpdatedEvent(field="summary", old=f"v{i}", new=f"v{i + 1}"),
            minute=i,
        )
        for i in range(5)
    ]
    session.add_all(events)
    await session.commit()

    progress: list[CaseEventChangeBackfillReport] = []
    report = await CaseEventChangeBackfill(session).run(
        batch_size=2, on_progress=progress.append
    )

    assert [p.last_surrogate_id for p in progress] == [
        events[1].surrogate_id,
        events[3].surrogate_id,
        events[4].surrogate_id,
    ]
    assert [p.lines_written for p in progress] == [2, 4, 5]
    assert report == progress[-1]
    assert report.batches_processed == 3
    assert report.events_backfilled == 5
    lines = await _lines_by_event(session, [event.id for event in events])
    assert [_values(lines[event.id]) for event in events] == [
        [("summary", f"v{i}", f"v{i + 1}")] for i in range(5)
    ]

    # A retried activity resumes after the last batch it heartbeated and
    # keeps adding to that attempt's totals. A heartbeat from before
    # ``parse_failures`` was derived still holds it; decoding ignores it.
    later = _from(
        svc_role,
        case_id,
        UpdatedEvent(field="summary", old="v5", new="v6"),
        minute=10,
    )
    session.add(later)
    await session.commit()
    heartbeat = report_from_heartbeat(
        [
            {
                "last_surrogate_id": report.last_surrogate_id,
                "batches_processed": 3,
                "events_scanned": 5,
                "events_backfilled": 5,
                "lines_written": 5,
                "parse_failures": 1,
                "parse_failure_types": {"status_changed": 1},
                "skipped": {"no_changes": 2},
            }
        ]
    )
    assert heartbeat is not None
    resumed = await CaseEventChangeBackfill(session).run(resume_from=heartbeat)
    assert resumed == CaseEventChangeBackfillReport(
        last_surrogate_id=later.surrogate_id,
        batches_processed=4,
        events_scanned=6,
        events_backfilled=6,
        lines_written=6,
        parse_failure_types={CaseEventType.STATUS_CHANGED: 1},
        skipped={CaseEventChangeBackfillSkipReason.NO_CHANGES: 2},
    )
    assert resumed.parse_failures == 1
    assert report_from_heartbeat([]) is None


async def test_backfill_takes_the_batch_lock_for_every_batch(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retried attempt can overlap a timed-out one; each batch's transaction
    takes the same advisory lock, so their "has no lines" reads take turns."""
    case_id = uuid.uuid4()
    session.add_all(
        _from(
            svc_role,
            case_id,
            UpdatedEvent(field="summary", old=f"v{i}", new=f"v{i + 1}"),
            minute=i,
        )
        for i in range(3)
    )
    await session.commit()
    locked: list[int] = []
    real_lock = backfill_module.pg_advisory_xact_lock

    async def record_lock(lock_session: AsyncSession, key: int) -> None:
        locked.append(key)
        await real_lock(lock_session, key)

    monkeypatch.setattr(backfill_module, "pg_advisory_xact_lock", record_lock)

    report = await CaseEventChangeBackfill(session).run(batch_size=2)

    # Two batches with events, then the empty read that ends the run.
    assert report.batches_processed == 2
    assert locked == [backfill_module._BATCH_LOCK_KEY] * 3
