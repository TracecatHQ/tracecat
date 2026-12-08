"""Value-change event anchors convert to change anchors that match the same
changes."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.change_fields import format_change_field, parse_change_field
from tracecat.cases.change_lines import FIXED_FIELDS, change_lines, created_lines
from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    FIXED_CHANGE_FIELDS,
    TASK_CHANGE_ATTRIBUTES,
    TASK_CREATED_LINE_ATTRIBUTES,
)
from tracecat.cases.durations.conversion import (
    convert_definition_anchors,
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
from tracecat.cases.durations.storage import anchor_columns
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
            _event(CaseEventType.TAG_ADDED, tag_refs=["phishing"]),
            _change(f"tag:{TAG_ID}", to_values=[True]),
        ),
        (
            _event(CaseEventType.TAG_REMOVED, tag_refs=["phishing"]),
            _change(f"tag:{TAG_ID}", to_values=[False]),
        ),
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
        (
            _event(
                CaseEventType.DROPDOWN_VALUE_CHANGED,
                dropdown_definition_id=str(DROPDOWN_ID),
                dropdown_option_ids=[OPTION_ID],
            ),
            _change(f"dropdown:{DROPDOWN_ID}", to_values=[OPTION_ID]),
        ),
    ],
)
def test_value_change_anchors_convert(
    anchor: CaseDurationEventAnchor, expected: CaseDurationChangeAnchor
) -> None:
    assert to_change_anchor(anchor, tag_ids_by_ref={"phishing": TAG_ID}) == expected


@pytest.mark.parametrize(
    "anchor",
    [
        # Occurrences change no field: they stay event anchors.
        _event(CaseEventType.CASE_CREATED),
        _event(CaseEventType.CASE_VIEWED),
        _event(CaseEventType.COMMENT_CREATED),
        # One change anchor names one field.
        _event(CaseEventType.TAG_ADDED, tag_refs=["phishing", "malware"]),
        _event(CaseEventType.FIELDS_CHANGED, field_ids=["a", "b"]),
        # A tag ref the workspace doesn't have.
        _event(CaseEventType.TAG_ADDED, tag_refs=["unknown"]),
        # Older events of these types have no change lines.
        _event(CaseEventType.DESCRIPTION_CHANGED),
        _event(CaseEventType.PAYLOAD_CHANGED),
        _event(CaseEventType.TASK_UPDATED),
    ],
)
def test_other_anchors_stay_event_anchors(anchor: CaseDurationEventAnchor) -> None:
    assert to_change_anchor(anchor, tag_ids_by_ref={"phishing": TAG_ID}) is None


def test_legacy_anchors_stay_event_anchors() -> None:
    anchor = _event(CaseEventType.STATUS_CHANGED, new_values=["closed"])
    anchor._timestamp_path = "data.closed_at"

    assert to_change_anchor(anchor, tag_ids_by_ref={}) is None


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
        **anchor_columns(created, "start"),
        **anchor_columns(to_high, "end"),
    )
    session.add(legacy)
    await session.flush()
    # Written through the service: converted to a change anchor.
    converted = await definitions.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to high (lines)", start_anchor=created, end_anchor=to_high
        )
    )
    assert isinstance(converted.end_anchor, CaseDurationChangeAnchor)

    results = await durations.compute_durations(
        [case], definition_ids=[legacy.id, converted.id]
    )
    by_definition = {result.duration_id: result for result in results[case.id]}

    legacy_end = by_definition[legacy.id].end_event_id
    assert legacy_end is not None
    assert by_definition[converted.id].end_event_id == legacy_end
    assert by_definition[converted.id].ended_at == by_definition[legacy.id].ended_at


@pytest.mark.anyio
async def test_a_legacy_anchor_keeps_its_partner_an_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    legacy = _event(CaseEventType.STATUS_CHANGED, new_values=["in_progress"])
    legacy._timestamp_path = "data.resolved_at"
    closed = _event(CaseEventType.CASE_CLOSED)

    start, end = await convert_definition_anchors(
        session, svc_role.workspace_id, legacy, closed
    )

    assert (start, end) == (legacy, closed)


@pytest.mark.anyio
async def test_updating_one_side_of_a_legacy_pair_keeps_it_an_event_anchor(
    session: AsyncSession, svc_role: Role
) -> None:
    """The server converts on write, so it must not turn a client's valid
    event anchor into a pair the client can't save."""
    definitions = CaseDurationDefinitionService(session=session, role=svc_role)
    assert svc_role.workspace_id is not None
    legacy = _event(CaseEventType.STATUS_CHANGED, new_values=["closed"])
    legacy._timestamp_path = "data.closed_at"
    stored = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy close",
        **anchor_columns(_event(CaseEventType.CASE_CREATED), "start"),
        **anchor_columns(legacy, "end"),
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
    assert definition.end_anchor == _change("task:*:priority")

    results = await durations.compute_durations([case], definition_ids=[definition.id])
    assert results[case.id][0].end_event_id is None

    await CaseTasksService(session=session, role=svc_role).update_task(
        task.id, CaseTaskUpdate(priority=CasePriority.LOW)
    )
    results = await durations.compute_durations([case], definition_ids=[definition.id])
    assert results[case.id][0].end_event_id is not None


_FRONTEND_FIELDS = (
    Path(__file__).resolve().parents[2]
    / "frontend/src/components/cases/case-duration-fields.ts"
)


def _frontend_list(name: str) -> set[str]:
    """The string items of one array constant in the frontend field module."""
    source = _FRONTEND_FIELDS.read_text()
    match = re.search(rf"const {name}\b[^=]*=\s*\[(.*?)\]", source, re.DOTALL)
    assert match, f"{name} not found in {_FRONTEND_FIELDS}"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


@pytest.mark.parametrize(
    ("frontend_name", "backend"),
    [
        ("FIXED_CHANGE_FIELD_NAMES", FIXED_CHANGE_FIELDS),
        ("CREATION_VALUE_FIXED_FIELDS", CREATED_LINE_FIXED_FIELDS),
        ("TASK_CHANGE_ATTRIBUTE_NAMES", TASK_CHANGE_ATTRIBUTES),
        ("CREATION_VALUE_TASK_ATTRIBUTES", TASK_CREATED_LINE_ATTRIBUTES),
    ],
)
def test_frontend_field_lists_match_the_backend(
    frontend_name: str, backend: frozenset[str]
) -> None:
    """The duration builder mirrors these lists; a field added on one side
    only would show as unknown in the UI or be rejected by the API."""
    assert _frontend_list(frontend_name) == backend
