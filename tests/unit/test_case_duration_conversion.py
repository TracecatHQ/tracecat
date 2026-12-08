"""Value-change event anchors convert to change anchors that match the same
changes."""

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.durations.conversion import to_change_anchor
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationDefinitionCreate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.enums import CaseEventType, CasePriority, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB

pytestmark = pytest.mark.usefixtures("db")

TAG_ID = uuid.uuid4()
DROPDOWN_ID = uuid.uuid4()
OPTION_ID = str(uuid.uuid4())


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
    return CaseDurationChangeAnchor.model_validate(
        {"field": field, "ignore_creation": True, **kwargs}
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
    ],
)
def test_other_anchors_stay_event_anchors(anchor: CaseDurationEventAnchor) -> None:
    assert to_change_anchor(anchor, tag_ids_by_ref={"phishing": TAG_ID}) is None


def test_legacy_anchors_stay_event_anchors() -> None:
    anchor = _event(CaseEventType.STATUS_CHANGED, new_values=["closed"])
    anchor._timestamp_path = "data.closed_at"

    assert to_change_anchor(anchor, tag_ids_by_ref={}) is None


@pytest.mark.anyio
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
        **definitions._anchor_attributes(created, "start"),
        **definitions._anchor_attributes(to_high, "end"),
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
