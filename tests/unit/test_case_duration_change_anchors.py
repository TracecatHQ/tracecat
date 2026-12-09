"""Case durations anchored on field changes (change lines), not event types."""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.durations.conversion import apply_anchor_write, to_change_anchor
from tracecat.cases.durations.materialization import _event_types_require_sync
from tracecat.cases.durations.probe_plan import plan_probes
from tracecat.cases.durations.schemas import (
    CaseDurationActorFilter,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationChangeVia,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.durations.storage import (
    PLACEHOLDER_EVENT_TYPE,
    PLACEHOLDER_TIMESTAMP_PATH,
    StoredAnchor,
    StoredAnchorPair,
    anchor_columns,
    change_anchor_from_storage,
    change_anchor_to_storage,
    read_stored_anchors,
)
from tracecat.cases.durations.types import ComputedDefinition, MoveState
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.db.models import Case, CaseEvent, CaseEventChange, ChangeSet
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.exceptions import TracecatValidationError

# Change anchors built as such are accepted once the move is done.
pytestmark = pytest.mark.usefixtures("db", "case_duration_move_done")


@pytest.fixture(autouse=True)
def stub_case_duration_entitlements() -> Iterator[None]:
    with (
        patch.object(
            CaseDurationDefinitionService,
            "has_entitlement",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            CaseDurationService,
            "has_entitlement",
            new=AsyncMock(return_value=True),
        ),
    ):
        yield


async def _case(session: AsyncSession, role: Role) -> Case:
    return await CasesService(session=session, role=role).create_case(
        CaseCreate.model_validate(
            {
                "summary": "Suspicious login",
                "description": "Check the login.",
                "status": "new",
                "priority": "medium",
                "severity": "medium",
            }
        )
    )


async def _line(
    session: AsyncSession,
    case: Case,
    field_key: str,
    new: Any,
    *,
    minutes: int,
    old: Any = None,
    change_set_id: uuid.UUID | None = None,
    is_override: bool = False,
    event_type: CaseEventType = CaseEventType.CASE_UPDATED,
) -> uuid.UUID:
    """Write a case event and its one change line, ``minutes`` after the case
    was created."""
    at = case.created_at + timedelta(minutes=minutes)
    event = CaseEvent(
        id=uuid.uuid4(),
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=event_type,
        data={},
        change_set_id=change_set_id,
        created_at=at,
    )
    line = CaseEventChange(
        workspace_id=case.workspace_id,
        case_id=case.id,
        event_id=event.id,
        change_set_id=change_set_id,
        field_key=field_key,
        old_value=old,
        new_value=new,
        is_override=is_override,
        created_at=at,
    )
    session.add_all([event, line])
    await session.flush()
    return event.id


async def _change_set(
    session: AsyncSession,
    case: Case,
    actor_type: ChangeActorType,
    via: ChangeVia | None = None,
) -> uuid.UUID:
    change_set = ChangeSet(
        id=uuid.uuid4(),
        workspace_id=case.workspace_id,
        actor_type=actor_type,
        via=via,
    )
    session.add(change_set)
    await session.flush()
    return change_set.id


async def _compute(
    session: AsyncSession,
    role: Role,
    case: Case,
    start: CaseDurationChangeAnchor | CaseDurationEventAnchor,
    end: CaseDurationChangeAnchor | CaseDurationEventAnchor,
) -> CaseDurationComputation:
    definitions = CaseDurationDefinitionService(session=session, role=role)
    definition = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name=f"Duration {uuid.uuid4()}", start_anchor=start, end_anchor=end
        )
    )
    service = CaseDurationService(session=session, role=role)
    results = await service.compute_durations([case], definition_ids=[definition.id])
    return results[case.id][0]


def _status(**kwargs: Any) -> CaseDurationChangeAnchor:
    return CaseDurationChangeAnchor(field="status", **kwargs)


@pytest.mark.anyio
async def test_status_from_and_to_pick_the_right_changes(
    session: AsyncSession, svc_role: Role
) -> None:
    case = await _case(session, svc_role)
    await _line(session, case, "status", "in_progress", old="new", minutes=1)
    on_hold = await _line(
        session, case, "status", "on_hold", old="in_progress", minutes=2
    )
    resumed = await _line(
        session, case, "status", "in_progress", old="on_hold", minutes=5
    )
    await _line(session, case, "status", "on_hold", old="in_progress", minutes=7)

    result = await _compute(
        session,
        svc_role,
        case,
        start=_status(to_values=["on_hold"]),
        end=_status(from_values=["on_hold"]),
    )

    assert result.start_event_id == on_hold
    assert result.end_event_id == resumed
    assert result.duration == timedelta(minutes=3)


@pytest.mark.anyio
async def test_from_value_is_the_lines_stored_old_value(
    session: AsyncSession, svc_role: Role
) -> None:
    """``from_values`` match the value the change replaced, as its writer saw
    it and stored it, not the new value of the line before it. A writer that
    read the case before another change committed stores the value it saw."""
    case = await _case(session, svc_role)
    start = await _line(session, case, "priority", "high", minutes=1)
    # This writer saw "low", not the "high" the line before it set.
    end = await _line(session, case, "priority", "critical", old="low", minutes=2)
    to_high = CaseDurationChangeAnchor(field="priority", to_values=["high"])

    from_high = await _compute(
        session,
        svc_role,
        case,
        start=to_high,
        end=CaseDurationChangeAnchor(field="priority", from_values=["high"]),
    )
    from_low = await _compute(
        session,
        svc_role,
        case,
        start=to_high,
        end=CaseDurationChangeAnchor(field="priority", from_values=["low"]),
    )

    assert (from_high.start_event_id, from_high.end_event_id) == (start, None)
    assert (from_low.start_event_id, from_low.end_event_id) == (start, end)


async def _status_events_in_one_transaction(
    session: AsyncSession, case: Case
) -> tuple[uuid.UUID, uuid.UUID]:
    """Two status changes written in one transaction, so with the same time:
    new to in progress, then in progress to closed. Their lines' random IDs
    sort the other way round."""
    at = case.created_at + timedelta(minutes=1)
    events: list[CaseEvent] = []
    for old, new in (("new", "in_progress"), ("in_progress", "closed")):
        event = CaseEvent(
            id=uuid.uuid4(),
            workspace_id=case.workspace_id,
            case_id=case.id,
            type=CaseEventType.STATUS_CHANGED,
            data={"old": old, "new": new},
            created_at=at,
        )
        session.add(event)
        # One flush per event, so the first gets the lower surrogate ID.
        await session.flush()
        events.append(event)
    first, second = events
    session.add_all(
        [
            CaseEventChange(
                id=uuid.UUID(int=2**128 - 1),
                workspace_id=case.workspace_id,
                case_id=case.id,
                event_id=first.id,
                field_key="status",
                old_value="new",
                new_value="in_progress",
                created_at=at,
            ),
            CaseEventChange(
                id=uuid.UUID(int=1),
                workspace_id=case.workspace_id,
                case_id=case.id,
                event_id=second.id,
                field_key="status",
                old_value="in_progress",
                new_value="closed",
                created_at=at,
            ),
        ]
    )
    await session.flush()
    assert first.surrogate_id < second.surrogate_id
    return first.id, second.id


@pytest.mark.anyio
async def test_changes_in_one_transaction_match_in_event_order(
    session: AsyncSession, svc_role: Role
) -> None:
    """Lines of events written together are ordered by their events, as event
    anchors order events, so a change anchor matches the same event."""
    case = await _case(session, svc_role)
    first, second = await _status_events_in_one_transaction(session, case)
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    # Any status change: stored anchors may leave out the filter.
    any_status = CaseDurationEventAnchor.from_stored(CaseEventType.STATUS_CHANGED)
    # Stored before the move, so it is matched on case events.
    assert svc_role.workspace_id is not None
    by_events = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="First status change (events)",
        **anchor_columns(StoredAnchor(created), "start"),
        **anchor_columns(StoredAnchor(any_status), "end"),
    )
    session.add(by_events)
    await session.flush()
    service = CaseDurationService(session=session, role=svc_role)
    events_result = (
        await service.compute_durations([case], definition_ids=[by_events.id])
    )[case.id][0]

    first_change = await _compute(session, svc_role, case, start=created, end=_status())
    last_change = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=_status(selection=CaseDurationAnchorSelection.LAST),
    )

    assert events_result.end_event_id == first
    assert first_change.end_event_id == first
    assert last_change.end_event_id == second


async def _status_events_in_overlapping_transactions(
    session: AsyncSession, case: Case
) -> tuple[uuid.UUID, uuid.UUID]:
    """Two status changes in overlapping transactions: the first starts at
    minute 1 and sets in progress, the second starts at minute 2 and sets on
    hold. The second writes its line at minute 3, before the first writes
    its own at minute 4, so the lines' statement times sort the other way
    round from their events' transaction times. Both read the case before
    the other committed, so both store new as the old value."""
    events: list[CaseEvent] = []
    for event_minute, line_minute, new in ((1, 4, "in_progress"), (2, 3, "on_hold")):
        event = CaseEvent(
            id=uuid.uuid4(),
            workspace_id=case.workspace_id,
            case_id=case.id,
            type=CaseEventType.STATUS_CHANGED,
            data={"old": "new", "new": new},
            created_at=case.created_at + timedelta(minutes=event_minute),
        )
        line = CaseEventChange(
            workspace_id=case.workspace_id,
            case_id=case.id,
            event_id=event.id,
            field_key="status",
            old_value="new",
            new_value=new,
            created_at=case.created_at + timedelta(minutes=line_minute),
        )
        session.add_all([event, line])
        await session.flush()
        events.append(event)
    first, second = events
    return first.id, second.id


@pytest.mark.anyio
async def test_changes_in_overlapping_transactions_match_in_event_time_order(
    session: AsyncSession, svc_role: Role
) -> None:
    """Lines are ordered by their events' times, not their own, so FIRST and
    LAST pick the events an event anchor picks. Each line's from value is
    the one its writer saw, as its event recorded."""
    case = await _case(session, svc_role)
    first, second = await _status_events_in_overlapping_transactions(session, case)
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    any_status = CaseDurationEventAnchor.from_stored(CaseEventType.STATUS_CHANGED)
    last_status = CaseDurationEventAnchor.from_stored(
        CaseEventType.STATUS_CHANGED, selection=CaseDurationAnchorSelection.LAST
    )
    # Stored before the move, so they are matched on case events.
    assert svc_role.workspace_id is not None
    by_events = [
        CaseDurationDefinitionDB(
            workspace_id=svc_role.workspace_id,
            name=name,
            **anchor_columns(StoredAnchor(created), "start"),
            **anchor_columns(StoredAnchor(end), "end"),
        )
        for name, end in (
            ("First status change (events)", any_status),
            ("Last status change (events)", last_status),
        )
    ]
    session.add_all(by_events)
    await session.flush()
    service = CaseDurationService(session=session, role=svc_role)
    events_results = (
        await service.compute_durations(
            [case], definition_ids=[definition.id for definition in by_events]
        )
    )[case.id]
    events_ends = {result.duration_id: result.end_event_id for result in events_results}

    first_change = await _compute(session, svc_role, case, start=created, end=_status())
    last_change = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=_status(selection=CaseDurationAnchorSelection.LAST),
    )
    # Both writers replaced new, as both events record; neither left in
    # progress, though the second came after the first in event order.
    left_in_progress = await _compute(
        session, svc_role, case, start=created, end=_status(from_values=["in_progress"])
    )
    left_new_last = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=_status(from_values=["new"], selection=CaseDurationAnchorSelection.LAST),
    )

    assert events_ends == {by_events[0].id: first, by_events[1].id: second}
    assert first_change.end_event_id == first
    assert last_change.end_event_id == second
    assert left_in_progress.end_event_id is None
    assert left_new_last.end_event_id == second


@pytest.mark.anyio
def _converted_reopen(
    selection: CaseDurationAnchorSelection = CaseDurationAnchorSelection.FIRST,
) -> CaseDurationChangeAnchor:
    reopen = to_change_anchor(
        CaseDurationEventAnchor(
            event_type=CaseEventType.CASE_REOPENED, selection=selection
        ),
        skip_event_types=frozenset(),
    )
    assert reopen is not None
    return reopen


@pytest.mark.anyio
async def test_converted_reopen_skips_a_second_overlapping_close(
    session: AsyncSession, svc_role: Role
) -> None:
    """Two overlapping closes each store new, the status they replaced, so
    neither is a reopen, as no ``case_reopened`` event was recorded for
    either. Only the real reopen after them matches."""
    case = await _case(session, svc_role)
    await _line(session, case, "status", "closed", old="new", minutes=1)
    await _line(session, case, "status", "closed", old="new", minutes=2)
    reopened = await _line(
        session, case, "status", "in_progress", old="closed", minutes=3
    )

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=_converted_reopen(),
    )

    assert result.end_event_id == reopened


@pytest.mark.anyio
async def test_converted_reopen_skips_a_change_that_overlapped_a_close(
    session: AsyncSession, svc_role: Role
) -> None:
    """A status change whose writer read the case before a close committed
    stores new as its old value and records ``status_changed``, not
    ``case_reopened``, though it follows the close in event order. It is not
    a reopen."""
    case = await _case(session, svc_role)
    await _line(
        session,
        case,
        "status",
        "closed",
        old="new",
        minutes=1,
        event_type=CaseEventType.CASE_CLOSED,
    )
    await _line(
        session,
        case,
        "status",
        "in_progress",
        old="new",
        minutes=2,
        event_type=CaseEventType.STATUS_CHANGED,
    )

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=_converted_reopen(),
    )

    assert result.end_event_id is None


@pytest.mark.anyio
async def test_converted_reopen_matches_both_overlapping_reopens(
    session: AsyncSession, svc_role: Role
) -> None:
    """Two writers that both read the case as closed each record a
    ``case_reopened`` event and store closed as their old value. Both are
    reopens, so FIRST and LAST pick the events an event anchor picks."""
    case = await _case(session, svc_role)
    await _line(
        session,
        case,
        "status",
        "closed",
        old="new",
        minutes=1,
        event_type=CaseEventType.CASE_CLOSED,
    )
    first = await _line(
        session,
        case,
        "status",
        "in_progress",
        old="closed",
        minutes=2,
        event_type=CaseEventType.CASE_REOPENED,
    )
    second = await _line(
        session,
        case,
        "status",
        "on_hold",
        old="closed",
        minutes=3,
        event_type=CaseEventType.CASE_REOPENED,
    )
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    last_reopen = CaseDurationEventAnchor(
        event_type=CaseEventType.CASE_REOPENED,
        selection=CaseDurationAnchorSelection.LAST,
    )
    # Stored before the move, so it is matched on case events.
    assert svc_role.workspace_id is not None
    by_events = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Last reopen (events)",
        **anchor_columns(StoredAnchor(created), "start"),
        **anchor_columns(StoredAnchor(last_reopen), "end"),
    )
    session.add(by_events)
    await session.flush()
    service = CaseDurationService(session=session, role=svc_role)
    events_result = (
        await service.compute_durations([case], definition_ids=[by_events.id])
    )[case.id][0]

    first_change = await _compute(
        session, svc_role, case, start=created, end=_converted_reopen()
    )
    last_change = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=_converted_reopen(CaseDurationAnchorSelection.LAST),
    )

    assert events_result.end_event_id == second
    assert first_change.end_event_id == first
    assert last_change.end_event_id == second


@pytest.mark.anyio
async def test_from_closed_skips_a_close_that_overlapped_a_close(
    session: AsyncSession, svc_role: Role
) -> None:
    """A built anchor from closed doesn't match a second overlapping close:
    its writer replaced new, though the line before it set closed."""
    case = await _case(session, svc_role)
    await _line(session, case, "status", "closed", old="new", minutes=1)
    await _line(session, case, "status", "closed", old="new", minutes=2)

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=_status(from_values=["closed"]),
    )

    assert result.end_event_id is None


@pytest.mark.anyio
async def test_null_from_value_matches_a_field_set_for_the_first_time(
    session: AsyncSession, svc_role: Role
) -> None:
    case = await _case(session, svc_role)
    first = await _line(session, case, "assignee", "user-a", minutes=1)
    await _line(session, case, "assignee", None, old="user-a", minutes=2)
    again = await _line(session, case, "assignee", "user-b", minutes=3)

    assignments = CaseDurationChangeAnchor(field="assignee", from_values=[None])
    first_result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=assignments,
    )
    last_result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=assignments.model_copy(
            update={"selection": CaseDurationAnchorSelection.LAST}
        ),
    )

    assert first_result.end_event_id == first
    # Unassigned at minute 2, so minute 3 is also from no value.
    assert last_result.end_event_id == again


@pytest.mark.anyio
async def test_task_wildcard_matches_any_task(
    session: AsyncSession, svc_role: Role
) -> None:
    case = await _case(session, svc_role)
    await _line(session, case, f"task:{uuid.uuid4()}", {"title": "Triage"}, minutes=1)
    first_done = await _line(
        session, case, f"task:{uuid.uuid4()}:status", "completed", minutes=2
    )
    await _line(session, case, f"task:{uuid.uuid4()}:status", "completed", minutes=3)

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=CaseDurationChangeAnchor(field="task:*:status", to_values=["completed"]),
    )

    assert result.end_event_id == first_done


@pytest.mark.anyio
async def test_actor_filter_matches_change_sets(
    session: AsyncSession, svc_role: Role
) -> None:
    case = await _case(session, svc_role)
    agent = await _change_set(session, case, ChangeActorType.AGENT)
    workflow_user = await _change_set(
        session, case, ChangeActorType.USER, ChangeVia.WORKFLOW
    )
    person = await _change_set(session, case, ChangeActorType.USER)
    await _line(
        session, case, "field:risk_score", "high", minutes=1, change_set_id=agent
    )
    await _line(
        session, case, "field:risk_score", "low", minutes=2, change_set_id=workflow_user
    )
    human = await _line(
        session,
        case,
        "field:risk_score",
        "medium",
        minutes=3,
        change_set_id=person,
        is_override=True,
    )
    # A line with no change set never matches an actor filter.
    await _line(session, case, "field:risk_score", "critical", minutes=4)

    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    direct_human = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=CaseDurationChangeAnchor(
            field="field:risk_score",
            actor=CaseDurationActorFilter(
                types=[ChangeActorType.USER], via=[CaseDurationChangeVia.DIRECT]
            ),
        ),
    )
    override = await _compute(
        session,
        svc_role,
        case,
        start=created,
        end=CaseDurationChangeAnchor(
            field="field:risk_score", actor=CaseDurationActorFilter(overrides_only=True)
        ),
    )

    assert direct_human.end_event_id == human
    assert override.end_event_id == human


@pytest.mark.anyio
async def test_end_change_is_bounded_by_the_start(
    session: AsyncSession, svc_role: Role
) -> None:
    case = await _case(session, svc_role)
    await _line(session, case, "status", "closed", minutes=1)
    start = await _line(session, case, "priority", "high", minutes=2)
    end = await _line(session, case, "status", "closed", old="new", minutes=3)

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationChangeAnchor(field="priority", to_values=["high"]),
        end=_status(to_values=["closed"]),
    )

    assert (result.start_event_id, result.end_event_id) == (start, end)


@pytest.mark.anyio
async def test_change_anchor_on_real_status_updates(
    session: AsyncSession, svc_role: Role
) -> None:
    """Status updates through the case service write the lines anchors read."""
    cases_service = CasesService(session=session, role=svc_role)
    case = await _case(session, svc_role)
    case = await cases_service.update_case(
        case, CaseUpdate(status=CaseStatus.IN_PROGRESS)
    )
    case = await cases_service.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
    closed_event = await session.scalar(
        select(CaseEvent.id).where(
            CaseEvent.case_id == case.id, CaseEvent.type == CaseEventType.CASE_CLOSED
        )
    )

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=_status(from_values=["in_progress"], to_values=["closed"]),
    )

    assert result.end_event_id == closed_event
    assert result.duration is not None


@pytest.mark.anyio
async def test_from_value_of_a_fields_first_change_is_its_old_value(
    session: AsyncSession, svc_role: Role
) -> None:
    """Creating a case writes no status line; the first status change stores
    the status it replaced, which ``from_values`` match."""
    cases_service = CasesService(session=session, role=svc_role)
    case = await _case(session, svc_role)
    case = await cases_service.update_case(
        case, CaseUpdate(status=CaseStatus.IN_PROGRESS)
    )
    first_change = await session.scalar(
        select(CaseEvent.id).where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.STATUS_CHANGED,
        )
    )

    result = await _compute(
        session,
        svc_role,
        case,
        start=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        end=_status(from_values=["new"], to_values=["in_progress"]),
    )

    assert first_change is not None
    assert result.end_event_id == first_change


@pytest.mark.anyio
async def test_change_anchor_round_trips_through_storage(
    session: AsyncSession, svc_role: Role
) -> None:
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    start = CaseDurationChangeAnchor(
        field=f"tag:{uuid.uuid4()}",
        to_values=[True],
        actor=CaseDurationActorFilter(types=[ChangeActorType.AGENT]),
    )
    # An occurrence anchor: it stays an event anchor.
    end = CaseDurationEventAnchor(event_type=CaseEventType.CASE_VIEWED)

    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(name="Tagged", start_anchor=start, end_anchor=end)
    )
    stored = await session.scalar(
        select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.id == created.id
        )
    )

    assert stored is not None
    assert stored.start_event_type is PLACEHOLDER_EVENT_TYPE
    assert stored.start_timestamp_path == PLACEHOLDER_TIMESTAMP_PATH
    assert stored.start_field_filters == {}
    assert stored.start_anchor == change_anchor_to_storage(start)
    assert stored.start_anchor["placeholder"]["event_type"] == "case_created"
    assert stored.end_anchor is None
    assert (await definitions.get_definition(created.id)).start_anchor == start
    assert change_anchor_from_storage(change_anchor_to_storage(start)) == start


@pytest.mark.anyio
async def test_change_anchor_cannot_pair_with_a_legacy_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    entity = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy",
        start_event_type=CaseEventType.FIELDS_CHANGED,
        start_timestamp_path="created_at",
        start_field_filters={"data.items.name": ["foo"]},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.CASE_CLOSED,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(entity)
    await session.flush()
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)

    with pytest.raises(TracecatValidationError, match="legacy event anchor"):
        await definitions.update_definition(
            entity.id,
            CaseDurationDefinitionUpdate(end_anchor=_status(to_values=["resolved"])),
        )


def _placeholder(
    selection: CaseDurationAnchorSelection = CaseDurationAnchorSelection.FIRST,
) -> CaseDurationEventAnchor:
    """A built change anchor's placeholder, as older app versions read it."""
    return CaseDurationEventAnchor.from_stored(
        PLACEHOLDER_EVENT_TYPE,
        timestamp_path=PLACEHOLDER_TIMESTAMP_PATH,
        field_filters={},
        selection=selection,
    )


@pytest.mark.anyio
async def test_built_side_reads_as_its_placeholder_next_to_a_legacy_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    """An older app version's Git pull can store a legacy anchor next to a
    built change anchor. The built side then reads as its placeholder, as
    the older version reads it, so reads and computes don't fail."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Built",
            start_anchor=_status(to_values=["in_progress"]),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_VIEWED),
        )
    )
    entity = await session.scalar(
        select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.id == created.id
        )
    )
    assert entity is not None
    # What an older version writes: event columns only, the start untouched.
    entity.end_timestamp_path = "data.viewed_at"
    await session.commit()
    case = await _case(session, svc_role)

    shown = await definitions.get_definition(created.id)
    results = await CaseDurationService(
        session=session, role=svc_role
    ).compute_durations([case], definition_ids=[created.id])

    assert shown.start_anchor == _placeholder()
    assert results[case.id][0].started_at is None
    await session.refresh(entity)
    assert entity.start_anchor is not None


def test_writing_a_built_sides_placeholder_keeps_the_change_anchor() -> None:
    """Older app versions export a built side as its placeholder. Writing
    that back, as a Git pull of their file does, keeps the change anchor."""
    start = _status(to_values=["in_progress"])
    end = CaseDurationEventAnchor(event_type=CaseEventType.CASE_VIEWED)
    entity = CaseDurationDefinitionDB(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Built",
        **StoredAnchorPair(StoredAnchor(start), StoredAnchor(end)).columns(),
    )
    document = entity.start_anchor

    changed = apply_anchor_write(
        entity,
        read_stored_anchors(entity),
        _placeholder(),
        end,
        move=MoveState(done=True, skip_event_types=frozenset()),
    )

    assert not changed
    assert entity.start_anchor == document
    assert read_stored_anchors(entity).start.anchor == start


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("end_anchor", "expected_reasons"),
    [
        pytest.param(
            _status(to_values=["resolved"]),
            [],
            id="same-change-anchor",
        ),
        pytest.param(
            _status(to_values=["closed"]),
            ["duration_definition_updated"],
            id="changed-change-anchor",
        ),
        pytest.param(
            CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
            ["duration_definition_updated"],
            id="change-to-event-anchor",
        ),
    ],
)
async def test_update_backfills_when_a_change_anchor_changes(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    end_anchor: CaseDurationChangeAnchor | CaseDurationEventAnchor,
    expected_reasons: list[str],
) -> None:
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Resolved",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=_status(to_values=["resolved"]),
        )
    )
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "tracecat.cases.durations.service.enqueue_case_duration_sync_after_commit",
        lambda *args, **kwargs: calls.append(kwargs),
    )

    await definitions.update_definition(
        created.id, CaseDurationDefinitionUpdate(end_anchor=end_anchor)
    )

    assert [call["reason"] for call in calls] == expected_reasons


@pytest.mark.anyio
async def test_any_case_event_syncs_stored_change_anchor_durations(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    # Event anchors only. The end is stored converted to a change anchor,
    # which computes what the event anchor did, so it syncs on the event
    # anchor's types, as before the move, not on every event.
    await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Closed",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
        )
    )
    assert not await _event_types_require_sync(
        session,
        workspace_id=svc_role.workspace_id,
        event_types={CaseEventType.PRIORITY_CHANGED.value},
    )
    assert await _event_types_require_sync(
        session,
        workspace_id=svc_role.workspace_id,
        event_types={CaseEventType.CASE_CLOSED.value},
    )

    await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Resolved",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=_status(to_values=["resolved"]),
        )
    )

    assert await _event_types_require_sync(
        session,
        workspace_id=svc_role.workspace_id,
        event_types={CaseEventType.PRIORITY_CHANGED.value},
    )
    # Events that write no change line a change anchor matches don't sync:
    # hand edits of stored records, occurrences and response activity.
    for event_type in (
        CaseEventType.DURATION_CHANGED,
        CaseEventType.CASE_VIEWED,
        CaseEventType.COMMENT_CREATED,
        CaseEventType.RESPONSE_ACTION_RUN,
    ):
        assert not await _event_types_require_sync(
            session,
            workspace_id=svc_role.workspace_id,
            event_types={event_type.value},
        )


def test_planner_shares_identical_change_probes() -> None:
    plan = plan_probes(
        [
            ComputedDefinition(
                id=uuid.uuid4(),
                name=name,
                description=None,
                start_anchor=_status(to_values=["closed"]),
                end_anchor=_status(to_values=["new"]),
            )
            for name in ("a", "b")
        ]
    )

    assert len(plan.start_anchors) == 1
    assert len(plan.end_probes) == 1


@pytest.mark.parametrize(
    "field",
    ["status", "field:risk_score", "task:*:status", "attachment:*", "row:*"],
)
def test_change_anchor_accepts_known_fields(field: str) -> None:
    assert CaseDurationChangeAnchor(field=field).field == field


@pytest.mark.parametrize(
    "field",
    [
        "statuses",
        "tag:not-a-uuid",
        "task:*:color",
        "task:abc:status",
        "",
        "field:status\n",
        "field:risk-score",
    ],
)
def test_change_anchor_rejects_unknown_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        CaseDurationChangeAnchor(field=field)


def test_change_anchor_rejects_empty_value_lists() -> None:
    with pytest.raises(ValidationError, match="cannot be empty"):
        CaseDurationChangeAnchor(field="status", to_values=[])


def test_actor_filter_rejects_the_unknown_actor_type() -> None:
    """Change sets never record an unknown actor, so it would match nothing."""
    with pytest.raises(ValidationError, match="matches no change"):
        CaseDurationActorFilter(types=[ChangeActorType.UNKNOWN])
