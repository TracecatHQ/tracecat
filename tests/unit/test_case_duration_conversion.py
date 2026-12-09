"""Value-change event anchors convert to change anchors that match the same
changes."""

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.change_fields import format_change_field, parse_change_field
from tracecat.cases.change_lines import FIXED_FIELDS, change_lines, created_lines
from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    FIXED_CHANGE_FIELDS,
    OCCURRENCE_EVENT_TYPES,
    TASK_CHANGE_ATTRIBUTES,
)
from tracecat.cases.durations.conversion import (
    MOVE_DONE_SETTING_KEY,
    convert_definition_anchors,
    record_move_done,
    to_change_anchor,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    field_has_creation_lines,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.durations.storage import (
    PLACEHOLDER_EVENT_TYPE,
    PLACEHOLDER_TIMESTAMP_PATH,
    StoredAnchor,
    anchor_columns,
    read_definition,
)
from tracecat.cases.enums import (
    CaseEventType,
    CasePriority,
    CaseStatus,
    CaseTaskStatus,
)
from tracecat.cases.event_schemas import (
    CaseSnapshot,
    CaseTaskSnapshot,
    TaskCreatedEvent,
    TaskStatusChangedEvent,
    TaskWorkflowChangedEvent,
)
from tracecat.cases.schemas import (
    CaseCreate,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.db.models import PlatformSetting
from tracecat.exceptions import TracecatValidationError

pytestmark = pytest.mark.usefixtures("db")

TAG_ID = uuid.UUID("6f1c0a52-3d1e-4f53-9a43-2b7d9c1e4a10")
DROPDOWN_ID = uuid.UUID("0b7f3e2c-8a14-4c6d-b1f9-5e2a7d3c9f81")
OPTION_ID = "c2d4e6f8-1a3b-4c5d-8e9f-0a1b2c3d4e5f"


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


def _event(
    event_type: CaseEventType,
    selection: CaseDurationAnchorSelection = CaseDurationAnchorSelection.FIRST,
    **filters: object,
) -> CaseDurationEventAnchor:
    return CaseDurationEventAnchor(
        event_type=event_type,
        filters=CaseDurationEventFilters.model_validate(filters),
        selection=selection,
    )


def _change(field: str, **kwargs: object) -> CaseDurationChangeAnchor:
    # Converted anchors skip creation values on fields that have them.
    return CaseDurationChangeAnchor.model_validate(
        {"field": field, "ignore_creation": field_has_creation_lines(field), **kwargs}
    )


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        (
            _event(CaseEventType.STATUS_CHANGED, new_values=["in_progress"]),
            _change("status", to_values=["in_progress"]),
        ),
        (
            _event(CaseEventType.CASE_CLOSED, CaseDurationAnchorSelection.LAST),
            _change("status", to_values=["closed"], selection="last"),
        ),
        (
            _event(CaseEventType.CASE_REOPENED),
            _change("status", from_values=["closed"]),
        ),
        (
            _event(CaseEventType.PRIORITY_CHANGED, new_values=["high", "critical"]),
            _change("priority", to_values=["high", "critical"]),
        ),
        (
            _event(CaseEventType.SEVERITY_CHANGED, new_values=["low"]),
            _change("severity", to_values=["low"]),
        ),
        (_event(CaseEventType.ASSIGNEE_CHANGED), _change("assignee")),
        (_event(CaseEventType.CASE_UPDATED), _change("summary")),
        (
            _event(CaseEventType.FIELDS_CHANGED, field_ids=["risk_score"]),
            _change("field:risk_score"),
        ),
        (_event(CaseEventType.VERDICT_CHANGED), _change("verdict")),
        (_event(CaseEventType.PARENT_CHANGED), _change("parent")),
        (
            _event(CaseEventType.SUB_CASES_ADDED),
            _change("sub_case:*", to_values=[True]),
        ),
        (
            _event(CaseEventType.TABLE_ROW_UNLINKED),
            _change("row:*", to_values=[False]),
        ),
        (
            _event(CaseEventType.ATTACHMENT_CREATED),
            _change("attachment:*", from_values=[None]),
        ),
        (
            _event(CaseEventType.ATTACHMENT_DELETED),
            _change("attachment:*", to_values=[None]),
        ),
        (_event(CaseEventType.TASK_STATUS_CHANGED), _change("task:*:status")),
    ],
)
def test_value_change_anchors_convert(
    anchor: CaseDurationEventAnchor, expected: CaseDurationChangeAnchor
) -> None:
    assert to_change_anchor(anchor, skip_event_types=frozenset()) == expected


@pytest.mark.parametrize(
    "anchor",
    [
        # Occurrences change no field: they stay event anchors.
        _event(CaseEventType.CASE_CREATED),
        _event(CaseEventType.CASE_VIEWED),
        _event(CaseEventType.COMMENT_CREATED),
        # One change anchor names one field.
        _event(CaseEventType.FIELDS_CHANGED, field_ids=["a", "b"]),
        # Tags match by ref, which Git sync carries between workspaces.
        _event(CaseEventType.TAG_ADDED, tag_refs=["phishing"]),
        _event(CaseEventType.TAG_REMOVED, tag_refs=["phishing"]),
        # A converted dropdown anchor would name its dropdown and options by
        # ref in Git, and fail pulls once either is deleted.
        _event(
            CaseEventType.DROPDOWN_VALUE_CHANGED,
            dropdown_definition_id=str(DROPDOWN_ID),
            dropdown_option_ids=[OPTION_ID],
        ),
        # Older events of these types have no change lines.
        _event(CaseEventType.DESCRIPTION_CHANGED),
        _event(CaseEventType.PAYLOAD_CHANGED),
        _event(CaseEventType.TASK_UPDATED),
    ],
)
def test_other_anchors_stay_event_anchors(anchor: CaseDurationEventAnchor) -> None:
    assert to_change_anchor(anchor, skip_event_types=frozenset()) is None


@pytest.mark.parametrize("event_type", sorted(OCCURRENCE_EVENT_TYPES))
def test_occurrences_stay_event_anchors(event_type: CaseEventType) -> None:
    assert to_change_anchor(_event(event_type), skip_event_types=frozenset()) is None


def _legacy(
    event_type: CaseEventType, timestamp_path: str, **filters: object
) -> CaseDurationEventAnchor:
    """An event anchor stored with a timestamp path SQL can't match."""
    return CaseDurationEventAnchor.from_stored(
        event_type, timestamp_path=timestamp_path, field_filters=filters
    )


def test_legacy_anchors_stay_event_anchors() -> None:
    anchor = _legacy(
        CaseEventType.STATUS_CHANGED, "data.closed_at", new_values=["closed"]
    )

    assert to_change_anchor(anchor, skip_event_types=frozenset()) is None


@pytest.mark.parametrize(
    ("anchor", "skipped", "converts"),
    [
        # Status lines come from status changes, closes and reopens.
        (
            _event(CaseEventType.STATUS_CHANGED, new_values=["resolved"]),
            CaseEventType.CASE_CLOSED,
            False,
        ),
        (_event(CaseEventType.CASE_CLOSED), CaseEventType.STATUS_CHANGED, False),
        (_event(CaseEventType.CASE_REOPENED), CaseEventType.CASE_CLOSED, False),
        (_event(CaseEventType.CASE_CLOSED), CaseEventType.PRIORITY_CHANGED, True),
        # Custom field lines come from field changes.
        (
            _event(CaseEventType.FIELDS_CHANGED, field_ids=["risk_score"]),
            CaseEventType.FIELDS_CHANGED,
            False,
        ),
        (
            _event(CaseEventType.TASK_STATUS_CHANGED),
            CaseEventType.TASK_PRIORITY_CHANGED,
            True,
        ),
    ],
)
def test_anchors_on_a_skipped_field_stay_event_anchors(
    anchor: CaseDurationEventAnchor, skipped: CaseEventType, converts: bool
) -> None:
    converted = to_change_anchor(anchor, skip_event_types=frozenset({skipped}))

    assert (converted is not None) is converts
    assert to_change_anchor(anchor, skip_event_types=frozenset()) is not None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_converted_anchor_matches_what_the_event_anchor_matched(
    session: AsyncSession, svc_role: Role
) -> None:
    """A case created with high priority: the event anchor never matched its
    creation, and the converted anchor ignores it too, so both match only the
    later change to high."""
    cases_service = CasesService(session=session, role=svc_role)
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    durations = CaseDurationService(session=session, role=svc_role)
    case = await cases_service.create_case(
        CaseCreate.model_validate(
            {
                "summary": "Escalated alert",
                "description": "Created high.",
                "status": "new",
                "priority": "high",
                "severity": "medium",
            }
        )
    )
    case = await cases_service.update_case(case, CaseUpdate(priority=CasePriority.LOW))
    case = await cases_service.update_case(case, CaseUpdate(priority=CasePriority.HIGH))
    case = await cases_service.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
    created = _event(CaseEventType.CASE_CREATED)
    to_high = _event(CaseEventType.PRIORITY_CHANGED, new_values=["high"])

    # Stored as before the move: an event anchor, read from case events.
    assert svc_role.workspace_id is not None
    legacy = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Time to high (events)",
        **anchor_columns(StoredAnchor(created), "start"),
        **anchor_columns(StoredAnchor(to_high), "end"),
    )
    session.add(legacy)
    await session.flush()
    # Written through the service: converted to a change anchor.
    converted = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to high (lines)", start_anchor=created, end_anchor=to_high
        )
    )
    assert (await _stored(session, converted.id)).end_anchor is not None

    results = await durations.compute_durations(
        [case], definition_ids=[legacy.id, converted.id]
    )
    by_definition = {result.duration_id: result for result in results[case.id]}

    legacy_end = by_definition[legacy.id].end_event_id
    assert legacy_end is not None
    assert by_definition[converted.id].end_event_id == legacy_end
    assert by_definition[converted.id].ended_at == by_definition[legacy.id].ended_at


def test_a_legacy_anchor_keeps_its_partner_an_event_anchor() -> None:
    legacy = _legacy(
        CaseEventType.STATUS_CHANGED, "data.resolved_at", new_values=["in_progress"]
    )
    closed = _event(CaseEventType.CASE_CLOSED)

    pair = convert_definition_anchors(legacy, closed, skip_event_types=frozenset())
    start, end = pair.start, pair.end

    assert (start.anchor, end.anchor) == (legacy, closed)
    assert start.converted_from is None and end.converted_from is None


@pytest.mark.anyio
async def test_updating_one_side_of_a_legacy_pair_keeps_it_an_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    """The server converts on write, so it must not turn a client's valid
    event anchor into a pair the client can't save."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    assert svc_role.workspace_id is not None
    legacy = _legacy(
        CaseEventType.STATUS_CHANGED, "data.closed_at", new_values=["closed"]
    )
    stored = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy close",
        **anchor_columns(StoredAnchor(_event(CaseEventType.CASE_CREATED)), "start"),
        **anchor_columns(StoredAnchor(legacy), "end"),
    )
    session.add(stored)
    await session.flush()

    updated = await definitions.update_definition(
        stored.id,
        CaseDurationDefinitionUpdate(
            start_anchor=_event(CaseEventType.PRIORITY_CHANGED, new_values=["high"])
        ),
    )

    assert isinstance(updated.start_anchor, CaseDurationEventAnchor)
    assert updated.start_anchor.event_type is CaseEventType.PRIORITY_CHANGED


def test_ignore_creation_needs_a_field_with_creation_values() -> None:
    assert CaseDurationChangeAnchor(field="priority", ignore_creation=True)
    assert CaseDurationChangeAnchor(field="field:risk", ignore_creation=True)
    with pytest.raises(ValidationError, match="no values set at creation"):
        CaseDurationChangeAnchor(field="status", ignore_creation=True)
    with pytest.raises(ValidationError, match="no values set at creation"):
        CaseDurationChangeAnchor(field=f"tag:{TAG_ID}", ignore_creation=True)


def test_field_lists_match_the_change_line_writer() -> None:
    """The anchor field grammar and the lines case creation writes come from
    tracecat.cases.constants; they must match what change_lines writes."""
    assert set(FIXED_FIELDS) == FIXED_CHANGE_FIELDS
    snapshot = CaseSnapshot.model_validate(
        {
            "id": str(uuid.uuid4()),
            "short_id": "CASE-0001",
            "summary": "Summary",
            "description": "Description",
            "status": "new",
            "priority": "high",
            "severity": "low",
            "verdict": "true_positive",
            "assignee_id": str(uuid.uuid4()),
            "payload": {"a": 1},
            "fields": {"risk": 5},
        }
    )
    keys = {line.field_key for line in created_lines(snapshot, ["risk"])}
    assert keys == CREATED_LINE_FIXED_FIELDS | {"field:risk"}


def test_task_attributes_match_the_change_line_writer() -> None:
    """Every task attribute a line is written for can be named, and no more:
    creation writes all but status and workflow, which their own events do."""
    task_id = uuid.uuid4()
    created = TaskCreatedEvent(
        task_id=task_id,
        title="Contain host",
        task=CaseTaskSnapshot(
            title="Contain host",
            description="Isolate it.",
            priority=CasePriority.HIGH,
            status=CaseTaskStatus.TODO,
            assignee_id=uuid.uuid4(),
            workflow_id=uuid.uuid4(),
            response_action_id=uuid.uuid4(),
            default_trigger_values={"host": "h1"},
        ),
    )
    prefix = f"task:{task_id}:"
    written = {
        line.field_key.removeprefix(prefix)
        for line in change_lines(created)
        if line.field_key.startswith(prefix)
    }
    for event in (
        TaskStatusChangedEvent(
            task_id=task_id,
            title="t",
            old=CaseTaskStatus.TODO,
            new=CaseTaskStatus.COMPLETED,
        ),
        TaskWorkflowChangedEvent(task_id=task_id, title="t", old=None, new=None),
    ):
        written |= {line.field_key.removeprefix(prefix) for line in change_lines(event)}

    assert written == TASK_CHANGE_ATTRIBUTES


@pytest.mark.parametrize(
    "field",
    [
        "status",
        "field:risk_score",
        f"tag:{TAG_ID}",
        f"dropdown:{DROPDOWN_ID}",
        "task:*:status",
        "attachment:*",
        "row:*",
        "sub_case:*",
    ],
)
def test_change_fields_round_trip(field: str) -> None:
    parsed = parse_change_field(field)
    assert parsed is not None
    assert format_change_field(parsed) == field


def test_change_field_uuids_are_stored_canonically() -> None:
    anchor = CaseDurationChangeAnchor(field=f"tag:{TAG_ID.hex.upper()}")
    assert anchor.field == f"tag:{TAG_ID}"


@pytest.mark.anyio
async def test_writes_keep_event_anchors_until_the_move_is_done(
    session: AsyncSession, svc_role: Role
) -> None:
    """Older events have no change lines until the backfill runs, so a write
    before the move stores the event anchor as given."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to close",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.CASE_CLOSED),
        )
    )

    assert isinstance(created.end_anchor, CaseDurationEventAnchor)


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_converted_task_anchor_skips_task_creation(
    session: AsyncSession, svc_role: Role
) -> None:
    """Creating a task writes lines for its priority; the old task priority
    event anchor never matched that, and neither does the converted one."""
    cases_service = CasesService(session=session, role=svc_role)
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    durations = CaseDurationService(session=session, role=svc_role)
    case = await cases_service.create_case(
        CaseCreate.model_validate(
            {
                "summary": "Phishing",
                "description": "Check it.",
                "status": "new",
                "priority": "medium",
                "severity": "medium",
            }
        )
    )
    task = await CaseTasksService(session=session, role=svc_role).create_task(
        case.id, CaseTaskCreate(title="Contain", priority=CasePriority.HIGH)
    )
    definition = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to task priority change",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.TASK_PRIORITY_CHANGED),
        )
    )
    stored = await _stored(session, definition.id)
    assert read_definition(stored).computed.end_anchor == _change("task:*:priority")

    results = await durations.compute_durations([case], definition_ids=[definition.id])
    assert results[case.id][0].end_event_id is None

    await CaseTasksService(session=session, role=svc_role).update_task(
        task.id, CaseTaskUpdate(priority=CasePriority.LOW)
    )
    results = await durations.compute_durations([case], definition_ids=[definition.id])
    assert results[case.id][0].end_event_id is not None


async def _stored(
    session: AsyncSession, definition_id: uuid.UUID
) -> CaseDurationDefinitionDB:
    return (
        await session.scalars(
            select(CaseDurationDefinitionDB).where(
                CaseDurationDefinitionDB.id == definition_id
            )
        )
    ).one()


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_a_converted_anchor_keeps_its_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    """Conversion is additive: the event columns keep the event anchor, so an
    app version without change anchors still reads the definition."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    to_high = _event(CaseEventType.PRIORITY_CHANGED, new_values=["high"])
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to high",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=to_high,
        )
    )

    entity = await _stored(session, created.id)
    assert read_definition(entity).computed.end_anchor == _change(
        "priority", to_values=["high"]
    )
    # The definition shows the event anchor it was written as.
    assert created.end_anchor.model_dump() == to_high.model_dump()
    assert entity.end_event_type is CaseEventType.PRIORITY_CHANGED
    assert entity.end_field_filters == {"new_values": ["high"]}
    assert entity.end_anchor is not None
    assert entity.end_anchor["converted_from"] == {
        "event_type": "priority_changed",
        "timestamp_path": "created_at",
        "field_filters": {"new_values": ["high"]},
        "selection": "first",
    }
    # The occurrence side stays an event anchor with no document.
    assert entity.start_event_type is CaseEventType.CASE_CREATED
    assert entity.start_anchor is None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_an_event_anchor_edited_after_a_rollback_wins(
    session: AsyncSession, svc_role: Role
) -> None:
    """An older app version edits only the event columns. The converted
    document then no longer matches them, so the edit is what's read."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to high",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.PRIORITY_CHANGED, new_values=["high"]),
        )
    )
    entity = await _stored(session, created.id)
    # What an older version writes: the event columns only.
    entity.end_field_filters = {"new_values": ["critical"]}
    await session.commit()

    read = await definitions.get_definition(created.id)

    assert isinstance(read.end_anchor, CaseDurationEventAnchor)
    assert read.end_anchor.event_type is CaseEventType.PRIORITY_CHANGED
    assert read.end_anchor.filters.new_values == ["critical"]


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_updates_keep_or_clear_the_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to high",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.PRIORITY_CHANGED, new_values=["high"]),
        )
    )
    entity = await _stored(session, created.id)

    # Writing back the converted anchor, as the UI does, keeps the event one.
    await definitions.update_definition(
        created.id,
        CaseDurationDefinitionUpdate(
            start_anchor=created.start_anchor, end_anchor=created.end_anchor
        ),
    )
    await session.refresh(entity)
    assert entity.end_event_type is CaseEventType.PRIORITY_CHANGED
    assert entity.end_anchor is not None

    # A change anchor that isn't its conversion clears the stale event anchor.
    await definitions.update_definition(
        created.id,
        CaseDurationDefinitionUpdate(
            end_anchor=_change("priority", to_values=["critical"])
        ),
    )
    await session.refresh(entity)
    assert entity.end_event_type is PLACEHOLDER_EVENT_TYPE
    assert entity.end_timestamp_path == PLACEHOLDER_TIMESTAMP_PATH
    assert entity.end_field_filters == {}

    # An event anchor that stays one clears the document.
    await definitions.update_definition(
        created.id,
        CaseDurationDefinitionUpdate(end_anchor=_event(CaseEventType.CASE_VIEWED)),
    )
    await session.refresh(entity)
    assert entity.end_event_type is CaseEventType.CASE_VIEWED
    assert entity.end_anchor is None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_a_name_only_save_keeps_legacy_anchor_columns(
    session: AsyncSession, svc_role: Role
) -> None:
    """The edit dialog resends both anchors as the read model shows them,
    which leaves out a legacy timestamp path and raw filters. Saving only a
    new name must keep them."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    assert svc_role.workspace_id is not None
    legacy_start = _legacy(
        CaseEventType.STATUS_CHANGED, "data.closed_at", new_values=["closed"]
    )
    unsupported_end = CaseDurationEventAnchor.from_stored(
        CaseEventType.CASE_CLOSED, field_filters={"data.reason": "done"}
    )
    assert unsupported_end.has_unsupported_filters
    stored = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy close",
        **anchor_columns(StoredAnchor(legacy_start), "start"),
        **anchor_columns(StoredAnchor(unsupported_end), "end"),
    )
    session.add(stored)
    await session.commit()

    # What the dialog sends: the read model as JSON, with a new name.
    read = (await definitions.get_definition(stored.id)).model_dump(mode="json")
    await definitions.update_definition(
        stored.id,
        CaseDurationDefinitionUpdate.model_validate(
            {
                "name": "Legacy close (renamed)",
                "start_anchor": read["start_anchor"],
                "end_anchor": read["end_anchor"],
            }
        ),
    )

    entity = await _stored(session, stored.id)
    await session.refresh(entity)
    assert entity.name == "Legacy close (renamed)"
    assert entity.start_event_type is CaseEventType.STATUS_CHANGED
    assert entity.start_timestamp_path == "data.closed_at"
    assert entity.start_field_filters == {"new_values": ["closed"]}
    assert entity.start_anchor is None
    assert entity.end_event_type is CaseEventType.CASE_CLOSED
    assert entity.end_field_filters == {"data.reason": "done"}
    assert entity.end_anchor is None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_a_rollback_edit_to_a_legacy_anchor_reads_both_sides_as_events(
    session: AsyncSession, svc_role: Role
) -> None:
    """An older app version left one side legacy after a rollback. The other
    side reads as the event anchor it was converted from, so the pair stays
    one the legacy scan can compute."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    durations = CaseDurationService(session=session, role=svc_role)
    to_high = _event(CaseEventType.PRIORITY_CHANGED, new_values=["high"])
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time from high to close",
            start_anchor=to_high,
            end_anchor=_event(CaseEventType.STATUS_CHANGED, new_values=["closed"]),
        )
    )
    entity = await _stored(session, created.id)
    assert isinstance(
        read_definition(entity).computed.start_anchor, CaseDurationChangeAnchor
    )
    # What an older version writes: a legacy timestamp path on the end side.
    entity.end_timestamp_path = "data.closed_at"
    await session.commit()

    read = await definitions.get_definition(created.id)

    assert read.start_anchor.model_dump() == to_high.model_dump()
    assert isinstance(read.end_anchor, CaseDurationEventAnchor)
    assert read.end_anchor.is_legacy
    # Computing it doesn't raise on a change anchor paired with a legacy one.
    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate.model_validate(
            {
                "summary": "Rollback",
                "description": "Rollback edit.",
                "status": "new",
                "priority": "low",
                "severity": "low",
            }
        )
    )
    results = await durations.compute_durations([case], definition_ids=[created.id])
    assert [result.duration_id for result in results[case.id]] == [created.id]
    # The converted document stays where it was.
    await session.refresh(entity)
    assert entity.start_anchor is not None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_converted_definitions_read_as_written(
    session: AsyncSession, svc_role: Role
) -> None:
    """The API, MCP and the UI show a converted side as the event anchor it was
    written as, which older clients can render; only durations are computed
    from the change anchor."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to close",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.CASE_CLOSED),
        )
    )

    listed = await definitions.list_definitions(definition_ids=[created.id])
    fetched = await definitions.get_definition(created.id)

    expected_end = {
        "kind": "event",
        "event_type": "case_closed",
        "filters": {
            "new_values": [],
            "tag_refs": [],
            "field_ids": [],
            "dropdown_definition_id": None,
            "dropdown_option_ids": [],
        },
        "selection": "first",
    }
    for read in (created, listed[0], fetched):
        assert read.model_dump(mode="json")["end_anchor"] == expected_end
    entity = await _stored(session, created.id)
    assert read_definition(entity).computed.end_anchor == _change(
        "status", to_values=["closed"]
    )


@pytest.mark.anyio
async def test_a_resent_unmoved_anchor_stays_an_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    """A side the move left as an event anchor, such as one on a type with
    events the backfill couldn't parse, stays one when the dialog saves it
    unchanged after the move."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to close",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.CASE_CLOSED),
        )
    )
    await record_move_done(session, skip_event_types=frozenset())
    await session.commit()
    try:
        read = (await definitions.get_definition(created.id)).model_dump(mode="json")
        await definitions.update_definition(
            created.id,
            CaseDurationDefinitionUpdate.model_validate(
                {
                    "name": "Time to close (renamed)",
                    "start_anchor": read["start_anchor"],
                    "end_anchor": read["end_anchor"],
                }
            ),
        )
        entity = await _stored(session, created.id)
        await session.refresh(entity)
        assert entity.name == "Time to close (renamed)"
        assert entity.end_anchor is None
        assert entity.end_event_type is CaseEventType.CASE_CLOSED
    finally:
        await session.execute(
            delete(PlatformSetting).where(PlatformSetting.key == MOVE_DONE_SETTING_KEY)
        )
        await session.commit()


@pytest.mark.anyio
async def test_change_anchors_are_rejected_until_the_move_is_done(
    session: AsyncSession, svc_role: Role
) -> None:
    """Until the move is done, old events may have no change lines and app
    versions from before change anchors can be rolled back to, so every
    written change anchor is rejected."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)

    assert not (await definitions.get_capabilities()).change_anchors
    with pytest.raises(TracecatValidationError, match="about a day after"):
        await definitions.create_definition(
            CaseDurationDefinitionCreate(
                name="Time to close",
                start_anchor=_event(CaseEventType.CASE_CREATED),
                end_anchor=_change("status", to_values=["closed"]),
            )
        )
    await session.rollback()
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to close",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_event(CaseEventType.CASE_CLOSED),
        )
    )
    with pytest.raises(TracecatValidationError, match="about a day after"):
        await definitions.update_definition(
            created.id,
            CaseDurationDefinitionUpdate(
                end_anchor=_change("status", to_values=["resolved"])
            ),
        )
    await session.rollback()
    # Even the change anchor the stored case_closed anchor converts to.
    with pytest.raises(TracecatValidationError, match="about a day after"):
        await definitions.update_definition(
            created.id,
            CaseDurationDefinitionUpdate(
                end_anchor=_change("status", to_values=["closed"])
            ),
        )
    await session.rollback()
    entity = await _stored(session, created.id)
    assert entity.end_event_type is CaseEventType.CASE_CLOSED
    assert entity.end_anchor is None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_change_anchors_are_available_once_the_move_is_done(
    session: AsyncSession, svc_role: Role
) -> None:
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)

    assert (await definitions.get_capabilities()).change_anchors
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_change("status", to_values=["resolved"]),
        )
    )
    assert created.end_anchor == _change("status", to_values=["resolved"])


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_a_change_anchor_given_event_columns_after_a_rollback_reads_them(
    session: AsyncSession, svc_role: Role
) -> None:
    """An older app version rewrites the placeholder event columns of a side
    built as a change anchor, leaving its document: the older version's
    edit wins."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_change("status", to_values=["resolved"]),
        )
    )
    entity = await _stored(session, created.id)
    assert entity.end_event_type is PLACEHOLDER_EVENT_TYPE
    # What an older version writes: the event columns only.
    entity.end_event_type = CaseEventType.CASE_CLOSED
    entity.end_timestamp_path = "created_at"
    entity.end_field_filters = {}
    await session.commit()

    read = await definitions.get_definition(created.id)

    expected = _event(CaseEventType.CASE_CLOSED).model_dump()
    assert read.end_anchor.model_dump() == expected
    await session.refresh(entity)
    assert read_definition(entity).computed.end_anchor.model_dump() == expected


async def _resolved_case(session: AsyncSession, svc_role: Role):
    cases_service = CasesService(session=session, role=svc_role)
    case = await cases_service.create_case(
        CaseCreate.model_validate(
            {
                "summary": "Alert",
                "description": "Resolved later.",
                "status": "new",
                "priority": "low",
                "severity": "low",
            }
        )
    )
    return await cases_service.update_case(case, CaseUpdate(status=CaseStatus.RESOLVED))


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_older_versions_read_a_built_change_anchor_as_never_matching(
    session: AsyncSession, svc_role: Role
) -> None:
    """Older app versions read only the event columns. A change anchor built
    as one stores placeholder ones there: a case_created anchor on a
    timestamp path no event has, so the duration has no value, rather than
    a row they can't read. Saving those columns unchanged keeps the change
    anchor."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    durations = CaseDurationService(session=session, role=svc_role)
    created = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=_event(CaseEventType.CASE_CREATED),
            end_anchor=_change("status", to_values=["resolved"]),
        )
    )
    case = await _resolved_case(session, svc_role)
    [computed] = (
        await durations.compute_durations([case], definition_ids=[created.id])
    )[case.id]
    assert computed.ended_at is not None

    entity = await _stored(session, created.id)
    # What an older version saves: the event columns, unchanged.
    entity.name = "Time to resolve (renamed)"
    entity.end_field_filters = {}
    await session.commit()
    assert (await definitions.get_definition(created.id)).end_anchor == _change(
        "status", to_values=["resolved"]
    )

    # What an older version computes: the event columns, without the
    # document it doesn't know.
    entity.end_anchor = None
    await session.commit()
    old_end = read_definition(entity).computed.end_anchor
    assert isinstance(old_end, CaseDurationEventAnchor)
    assert old_end.is_legacy
    [old] = (await durations.compute_durations([case], definition_ids=[created.id]))[
        case.id
    ]
    assert old.started_at == computed.started_at
    assert old.ended_at is None and old.duration is None


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_a_change_anchor_stored_with_no_event_type_still_reads(
    session: AsyncSession, svc_role: Role
) -> None:
    """Development databases can hold change anchors stored before
    placeholders, with no event type and no placeholder record."""
    assert svc_role.workspace_id is not None
    resolved = _change("status", to_values=["resolved"])
    document = resolved.model_dump(mode="json")
    entity = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Time to resolve",
        **anchor_columns(StoredAnchor(_event(CaseEventType.CASE_CREATED)), "start"),
        end_event_type=None,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
        end_anchor={"version": 2, **document},
    )
    session.add(entity)
    await session.commit()
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    durations = CaseDurationService(session=session, role=svc_role)

    assert (await definitions.get_definition(entity.id)).end_anchor == resolved
    case = await _resolved_case(session, svc_role)
    [computed] = (
        await durations.compute_durations([case], definition_ids=[entity.id])
    )[case.id]
    assert computed.ended_at is not None
