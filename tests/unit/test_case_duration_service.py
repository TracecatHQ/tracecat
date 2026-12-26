import json
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.sql_capture import capture_statements
from tracecat.cases.durations.probe_plan import AnchorProbe, plan_probes
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    filters_from_storage,
    is_legacy_anchor,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.durations.storage import (
    StoredAnchor,
    anchor_columns,
    read_definition,
)
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.cases.tags.service import CaseTagsService
from tracecat.db.models import (
    Case,
    CaseDuration,
    CaseEvent,
    CaseEventChange,
    Workspace,
)
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.db.rls import set_rls_context
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import CursorPaginationParams
from tracecat.tags.schemas import TagCreate

pytestmark = pytest.mark.usefixtures("db")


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
        patch.object(
            CasesService,
            "has_entitlement",
            new=AsyncMock(return_value=False),
        ),
    ):
        yield


async def _compute(
    service: CaseDurationService, case: Case | uuid.UUID
) -> list[CaseDurationComputation]:
    """One case's computed durations, through the batch path readers use."""
    case_id = case.id if isinstance(case, Case) else case
    case_obj = (
        await service.session.scalars(select(Case).where(Case.id == case_id))
    ).one()
    return (await service.compute_durations([case_obj]))[case_id]


async def _create_unconverted(
    definition_service: CaseDurationDefinitionService,
    params: CaseDurationDefinitionCreate,
) -> CaseDurationDefinitionRead:
    """Store a definition with its event anchors as given, as definitions were
    stored before value changes moved to change anchors. Those are still
    matched against case events until they are moved."""
    entity = CaseDurationDefinitionDB(
        workspace_id=definition_service.workspace_id,
        name=params.name,
        description=params.description,
        **anchor_columns(StoredAnchor(params.start_anchor), "start"),
        **anchor_columns(StoredAnchor(params.end_anchor), "end"),
    )
    definition_service.session.add(entity)
    await definition_service.session.flush()
    return read_definition(entity).shown


def make_case_create(
    *,
    summary: str = "Investigate suspicious login",
    description: str = "Track the suspicious user activity.",
    status: CaseStatus = CaseStatus.NEW,
    priority: CasePriority = CasePriority.MEDIUM,
    severity: CaseSeverity = CaseSeverity.MEDIUM,
) -> CaseCreate:
    """Build a CaseCreate payload while keeping type checkers happy."""
    return CaseCreate.model_validate(
        {
            "summary": summary,
            "description": description,
            "status": status,
            "priority": priority,
            "severity": severity,
        }
    )


@pytest.mark.anyio
async def test_delete_definition_uses_database_duration_cascade_without_loading(
    session: AsyncSession,
    svc_role,
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    definition = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Passive duration cascade",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CLOSED,
            ),
        )
    )
    case = await cases_service.create_case(make_case_create())
    duration = CaseDuration(
        workspace_id=case.workspace_id,
        case_id=case.id,
        definition_id=definition.id,
        started_at=datetime.now(UTC) - timedelta(minutes=5),
        ended_at=datetime.now(UTC),
        duration=timedelta(minutes=5),
    )
    session.add(duration)
    await session.commit()
    duration_id = duration.id
    session.expunge_all()

    loaded_durations: list[uuid.UUID] = []

    def record_duration_load(entity: CaseDuration, _context: object) -> None:
        loaded_durations.append(entity.id)

    event.listen(CaseDuration, "load", record_duration_load)
    try:
        await definition_service.delete_definition(definition.id)
    finally:
        event.remove(CaseDuration, "load", record_duration_load)

    assert loaded_durations == []
    assert (
        await session.scalar(
            select(CaseDuration.id).where(CaseDuration.id == duration_id)
        )
        is None
    )


@pytest.mark.anyio
async def test_definition_change_applies_on_next_read(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    definition = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )
    case = await cases_service.create_case(make_case_create())
    case = await cases_service.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
    assert (await duration_service.list_durations(case))[0].ended_at is None

    await definition_service.update_definition(
        definition.id,
        CaseDurationDefinitionUpdate(
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(new_values=[CaseStatus.CLOSED.value]),
            )
        ),
    )

    # No backfill: the next read computes with the edited anchor.
    assert (await duration_service.list_durations(case))[0].ended_at is not None


@pytest.mark.anyio
async def test_update_with_a_duplicate_name_leaves_the_anchors_unchanged(
    session: AsyncSession, svc_role
) -> None:
    """The name is checked before the anchors are written, so a rejected
    update leaves no anchor change pending in the session."""
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    resolved = CaseDurationEventAnchor(
        event_type=CaseEventType.STATUS_CHANGED,
        filters=CaseDurationEventFilters(new_values=[CaseStatus.RESOLVED.value]),
    )
    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Taken", start_anchor=created, end_anchor=resolved
        )
    )
    definition = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve", start_anchor=created, end_anchor=resolved
        )
    )

    with pytest.raises(TracecatValidationError, match="already exists"):
        await definition_service.update_definition(
            definition.id,
            CaseDurationDefinitionUpdate(
                name="Taken",
                end_anchor=CaseDurationEventAnchor(
                    event_type=CaseEventType.STATUS_CHANGED,
                    filters=CaseDurationEventFilters(
                        new_values=[CaseStatus.CLOSED.value]
                    ),
                ),
            ),
        )

    entity = (
        await session.execute(
            select(CaseDurationDefinitionDB).where(
                CaseDurationDefinitionDB.id == definition.id
            )
        )
    ).scalar_one()
    stored = read_definition(entity).shown
    assert stored.name == "Time to resolve"
    assert stored.end_anchor.model_dump() == resolved.model_dump()
    stored_filters = (
        await session.execute(
            select(CaseDurationDefinitionDB.end_field_filters).where(
                CaseDurationDefinitionDB.id == definition.id
            )
        )
    ).scalar_one()
    assert (
        stored_filters
        == anchor_columns(StoredAnchor(resolved), "end")["end_field_filters"]
    )


@pytest.mark.anyio
async def test_compute_case_durations_from_events(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    metric = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to Resolve",
            description="Elapsed time from creation to resolution",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    case = await cases_service.create_case(make_case_create())

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    values = await _compute(duration_service, case)
    assert len(values) == 1
    value = values[0]
    assert value.duration_id == metric.id
    assert value.start_event_id is not None
    assert value.started_at is not None
    assert value.end_event_id is None
    assert value.duration is None

    updated_case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.RESOLVED),
    )
    assert updated_case.status == CaseStatus.RESOLVED

    values = await _compute(duration_service, updated_case)
    assert len(values) == 1
    value = values[0]
    assert value.end_event_id is not None
    assert value.ended_at is not None
    assert value.duration is not None
    assert value.duration.total_seconds() >= 0
    assert value.started_at is not None
    assert value.duration == value.ended_at - value.started_at


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("start_event", "end_anchor", "setup", "non_matching", "matching"),
    [
        pytest.param(
            CaseEventType.CASE_CREATED,
            CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
            [],
            [CaseStatus.RESOLVED],
            CaseStatus.CLOSED,
            id="event-payload",
        ),
        pytest.param(
            CaseEventType.CASE_CREATED,
            CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value, CaseStatus.CLOSED.value]
                ),
            ),
            [],
            [],
            CaseStatus.RESOLVED,
            id="multiple-values",
        ),
        pytest.param(
            CaseEventType.CASE_CREATED,
            CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(new_values=[CaseStatus.CLOSED.value]),
            ),
            [],
            [],
            CaseStatus.CLOSED,
            id="closed-under-status-changed",
        ),
        pytest.param(
            CaseEventType.CASE_CLOSED,
            CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.IN_PROGRESS.value]
                ),
            ),
            [CaseStatus.CLOSED],
            [],
            CaseStatus.IN_PROGRESS,
            id="reopened-under-status-changed",
        ),
    ],
)
async def test_duration_status_filters(
    session: AsyncSession,
    svc_role,
    start_event: CaseEventType,
    end_anchor: CaseDurationEventAnchor,
    setup: list[CaseStatus],
    non_matching: list[CaseStatus],
    matching: CaseStatus,
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Filtered duration",
            start_anchor=CaseDurationEventAnchor(event_type=start_event),
            end_anchor=end_anchor,
        )
    )

    case = await cases_service.create_case(make_case_create())
    for status in [*setup, *non_matching]:
        case = await cases_service.update_case(case, CaseUpdate(status=status))

    values = await _compute(duration_service, case)
    assert len(values) == 1
    assert values[0].start_event_id is not None
    assert values[0].end_event_id is None
    assert values[0].duration is None

    case = await cases_service.update_case(case, CaseUpdate(status=matching))

    values = await _compute(duration_service, case)
    assert len(values) == 1
    value = values[0]
    assert value.start_event_id is not None
    assert value.end_event_id is not None
    assert value.ended_at is not None
    assert value.duration is not None


@pytest.mark.anyio
async def test_duration_filters_match_custom_field_changes(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await _create_unconverted(
        definition_service,
        CaseDurationDefinitionCreate(
            name="Time to severity score update",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.FIELDS_CHANGED,
                filters=CaseDurationEventFilters(field_ids=["severity_score"]),
            ),
        ),
    )

    case = await cases_service.create_case(make_case_create())
    unrelated_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.FIELDS_CHANGED,
        data={"changes": [{"field": "team", "old": "alpha", "new": "beta"}]},
        created_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    matching_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.FIELDS_CHANGED,
        data={
            "changes": [
                {"field": "severity_score", "old": 3, "new": 8},
                {"field": "team", "old": "alpha", "new": "beta"},
            ]
        },
        created_at=datetime.now(UTC) + timedelta(seconds=2),
    )
    session.add_all([unrelated_event, matching_event])
    await session.flush()

    values = await _compute(duration_service, case)
    assert len(values) == 1
    assert values[0].end_event_id == matching_event.id
    assert values[0].duration is not None


@pytest.mark.anyio
async def test_duration_supports_tag_events(session: AsyncSession, svc_role) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    tags_service = CaseTagsService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    tag = await tags_service.create_tag(TagCreate(name="Urgent", color="#ff0000"))

    metric = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Tag window",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.TAG_ADDED,
                filters=CaseDurationEventFilters(tag_refs=[tag.ref]),
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.TAG_REMOVED,
                filters=CaseDurationEventFilters(tag_refs=[tag.ref]),
            ),
        )
    )

    case = await cases_service.create_case(
        make_case_create(
            summary="Investigate missing data",
            description="Ensure data completeness",
        )
    )

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    values = await _compute(duration_service, case.id)
    assert len(values) == 1
    assert values[0].start_event_id is None
    assert values[0].end_event_id is None

    await tags_service.add_case_tag(case.id, str(tag.id))

    values = await _compute(duration_service, case.id)
    tag_duration = values[0]
    assert tag_duration.duration_id == metric.id
    assert tag_duration.start_event_id is not None
    assert tag_duration.end_event_id is None

    await tags_service.remove_case_tag(case.id, str(tag.id))

    values = await _compute(duration_service, case.id)
    tag_duration = values[0]
    assert tag_duration.start_event_id is not None
    assert tag_duration.end_event_id is not None
    assert tag_duration.duration is not None
    assert tag_duration.duration.total_seconds() >= 0


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_duration_definition_update_accepts_nested_anchor_models(
    session: AsyncSession, svc_role
) -> None:
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)

    definition = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to review",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    update_payload = CaseDurationDefinitionUpdate(
        start_anchor=CaseDurationEventAnchor(
            event_type=CaseEventType.STATUS_CHANGED,
            selection=CaseDurationAnchorSelection.LAST,
            filters=CaseDurationEventFilters(new_values=[CaseStatus.IN_PROGRESS.value]),
        ),
        end_anchor=CaseDurationEventAnchor(
            event_type=CaseEventType.STATUS_CHANGED,
            selection=CaseDurationAnchorSelection.FIRST,
            filters=CaseDurationEventFilters(new_values=[CaseStatus.RESOLVED.value]),
        ),
    )

    updated = await definition_service.update_definition(definition.id, update_payload)

    # Definitions show the event anchors as written.
    assert update_payload.start_anchor is not None
    assert update_payload.end_anchor is not None
    written = (
        update_payload.start_anchor.model_dump(),
        update_payload.end_anchor.model_dump(),
    )
    assert (updated.start_anchor.model_dump(), updated.end_anchor.model_dump()) == (
        written
    )
    persisted = await definition_service.get_definition(definition.id)
    assert (
        persisted.start_anchor.model_dump(),
        persisted.end_anchor.model_dump(),
    ) == written

    # Value-change event anchors are computed as the equivalent change anchors.
    entity = await session.scalar(
        select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.id == definition.id
        )
    )
    assert entity is not None
    computed = read_definition(entity).computed
    assert computed.start_anchor == CaseDurationChangeAnchor(
        field="status",
        to_values=[CaseStatus.IN_PROGRESS.value],
        selection=CaseDurationAnchorSelection.LAST,
    )
    assert computed.end_anchor == CaseDurationChangeAnchor(
        field="status",
        to_values=[CaseStatus.RESOLVED.value],
        selection=CaseDurationAnchorSelection.FIRST,
    )
    assert isinstance(persisted.end_anchor, CaseDurationEventAnchor)
    assert persisted.end_anchor.event_type == CaseEventType.STATUS_CHANGED
    assert persisted.end_anchor.selection == CaseDurationAnchorSelection.FIRST
    assert persisted.end_anchor.filters == CaseDurationEventFilters(
        new_values=[CaseStatus.RESOLVED.value]
    )


@pytest.mark.anyio
async def test_duration_anchor_selection_first_vs_last(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to first resolution",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
                selection=CaseDurationAnchorSelection.FIRST,
            ),
        )
    )
    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to last resolution",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
                selection=CaseDurationAnchorSelection.LAST,
            ),
        )
    )

    case = await cases_service.create_case(make_case_create())

    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.IN_PROGRESS),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.RESOLVED),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.IN_PROGRESS),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.RESOLVED),
    )

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    values = await _compute(duration_service, case)
    assert len(values) == 2

    first_metric = next(v for v in values if v.name == "Time to first resolution")
    last_metric = next(v for v in values if v.name == "Time to last resolution")

    assert first_metric.end_event_id is not None
    assert last_metric.end_event_id is not None
    assert first_metric.end_event_id != last_metric.end_event_id
    assert first_metric.duration is not None
    assert last_metric.duration is not None
    assert last_metric.duration >= first_metric.duration


@pytest.mark.anyio
async def test_duration_handles_reopen_cycles_without_negative_time(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to reopen",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CLOSED,
                selection=CaseDurationAnchorSelection.LAST,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_REOPENED,
                selection=CaseDurationAnchorSelection.FIRST,
            ),
        )
    )

    case = await cases_service.create_case(make_case_create())

    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.CLOSED),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.IN_PROGRESS),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.CLOSED),
    )
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.IN_PROGRESS),
    )

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    values = await _compute(duration_service, case)
    assert len(values) == 1
    metric = values[0]

    assert metric.start_event_id is not None
    assert metric.end_event_id is not None
    assert metric.started_at is not None
    assert metric.ended_at is not None
    assert metric.duration is not None
    assert metric.duration.total_seconds() >= 0


@pytest.mark.anyio
async def test_compute_time_series_returns_metrics(
    session: AsyncSession, svc_role
) -> None:
    """Test that compute_time_series returns OTEL-aligned metrics for analytics."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to Resolve",
            description="Elapsed time from creation to resolution",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    case = await cases_service.create_case(
        make_case_create(
            summary="Test case for metrics",
            description="Testing compute_time_series output",
            priority=CasePriority.HIGH,
            severity=CaseSeverity.CRITICAL,
        )
    )

    await cases_service.update_case(case, CaseUpdate(status=CaseStatus.RESOLVED))

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    metrics = await duration_service.compute_time_series([case])

    assert len(metrics) == 1
    metric = metrics[0]

    # Verify metric identity
    assert metric.metric_name == "case_duration_seconds"
    assert metric.duration_name == "Time to Resolve"
    assert metric.duration_slug == "time_to_resolve"  # slugified with underscore

    # Verify case identifiers (for drill-down)
    assert metric.case_id == str(case.id)
    assert metric.case_short_id == case.short_id

    # Verify case dimensions (for groupby)
    assert metric.case_status == CaseStatus.RESOLVED.value
    assert metric.case_priority == CasePriority.HIGH.value
    assert metric.case_severity == CaseSeverity.CRITICAL.value

    # Verify metric value and timestamp
    assert metric.timestamp is not None
    assert metric.value is not None
    assert metric.value >= 0


@pytest.mark.anyio
async def test_compute_time_series_formats_duration_slug(
    session: AsyncSession, svc_role
) -> None:
    """Ensure duration_slug is properly slugified with underscore separator."""
    cases_service = CasesService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    case = await cases_service.create_case(
        make_case_create(
            summary="Test slug formatting",
            description="Verify duration_slug formatting",
        )
    )

    started_at = datetime.now(tz=UTC)
    ended_at = started_at + timedelta(minutes=5)

    computation = CaseDurationComputation(
        duration_id=uuid.uuid4(),
        name="Time To Resolve",  # Mixed case with spaces
        description=None,
        start_event_id=None,
        end_event_id=None,
        started_at=started_at,
        ended_at=ended_at,
        duration=ended_at - started_at,
    )

    metrics = duration_service._format_time_series(
        [case],
        {case.id: [computation]},
    )

    assert len(metrics) == 1
    metric = metrics[0]
    assert metric.duration_name == "Time To Resolve"  # original name preserved
    assert metric.duration_slug == "time_to_resolve"  # slugified with underscore
    assert metric.timestamp == ended_at
    assert metric.value == 300.0  # 5 minutes in seconds


@pytest.mark.anyio
async def test_compute_time_series_excludes_incomplete_durations(
    session: AsyncSession, svc_role
) -> None:
    """Test that compute_time_series excludes durations without an end event."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to Resolve",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    # Case without resolution - should not appear in metrics
    case = await cases_service.create_case(
        make_case_create(
            summary="Incomplete case",
            description="This case is not resolved",
        )
    )

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    metrics = await duration_service.compute_time_series([case])

    # No metrics since the duration is incomplete (no end event)
    assert len(metrics) == 0


@pytest.mark.anyio
async def test_compute_durations_batch_multiple_cases(
    session: AsyncSession, svc_role
) -> None:
    """Test that compute_durations efficiently handles multiple cases."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    metric = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to Resolve",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    # Create multiple cases with different states
    case1 = await cases_service.create_case(
        make_case_create(
            summary="Case 1 - resolved",
            description="First case",
            priority=CasePriority.HIGH,
            severity=CaseSeverity.HIGH,
        )
    )
    await cases_service.update_case(case1, CaseUpdate(status=CaseStatus.RESOLVED))

    case2 = await cases_service.create_case(
        make_case_create(
            summary="Case 2 - in progress",
            description="Second case",
        )
    )
    await cases_service.update_case(case2, CaseUpdate(status=CaseStatus.IN_PROGRESS))

    case3 = await cases_service.create_case(
        make_case_create(
            summary="Case 3 - resolved",
            description="Third case",
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    await cases_service.update_case(case3, CaseUpdate(status=CaseStatus.RESOLVED))

    # Batch compute durations for all cases
    assert not isinstance(duration_service, CaseDurationDefinitionService)
    durations_by_case = await duration_service.compute_durations([case1, case2, case3])

    assert len(durations_by_case) == 3
    assert case1.id in durations_by_case
    assert case2.id in durations_by_case
    assert case3.id in durations_by_case

    # Case 1 should have completed duration
    case1_durations = durations_by_case[case1.id]
    assert len(case1_durations) == 1
    assert case1_durations[0].duration_id == metric.id
    assert case1_durations[0].duration is not None

    # Case 2 should have incomplete duration (not resolved)
    case2_durations = durations_by_case[case2.id]
    assert len(case2_durations) == 1
    assert case2_durations[0].duration is None

    # Case 3 should have completed duration
    case3_durations = durations_by_case[case3.id]
    assert len(case3_durations) == 1
    assert case3_durations[0].duration is not None


@pytest.mark.anyio
async def test_compute_durations_batch_applies_start_bound_per_case(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await _create_unconverted(
        definition_service,
        CaseDurationDefinitionCreate(
            name="Time from progress to resolve",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.IN_PROGRESS.value]
                ),
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        ),
    )

    case1 = await cases_service.create_case(make_case_create(summary="Case 1"))
    case2 = await cases_service.create_case(make_case_create(summary="Case 2"))
    case3 = await cases_service.create_case(make_case_create(summary="Case 3"))
    base_time = datetime.now(UTC)

    case1_early_resolved = CaseEvent(
        workspace_id=case1.workspace_id,
        case_id=case1.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.NEW.value, "new": CaseStatus.RESOLVED.value},
        created_at=base_time + timedelta(seconds=1),
    )
    case1_start = CaseEvent(
        workspace_id=case1.workspace_id,
        case_id=case1.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.NEW.value, "new": CaseStatus.IN_PROGRESS.value},
        created_at=base_time + timedelta(seconds=2),
    )
    case1_end = CaseEvent(
        workspace_id=case1.workspace_id,
        case_id=case1.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.IN_PROGRESS.value, "new": CaseStatus.RESOLVED.value},
        created_at=base_time + timedelta(seconds=3),
    )
    case2_start = CaseEvent(
        workspace_id=case2.workspace_id,
        case_id=case2.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.NEW.value, "new": CaseStatus.IN_PROGRESS.value},
        created_at=base_time + timedelta(seconds=4),
    )
    case2_end = CaseEvent(
        workspace_id=case2.workspace_id,
        case_id=case2.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.IN_PROGRESS.value, "new": CaseStatus.RESOLVED.value},
        created_at=base_time + timedelta(seconds=5),
    )
    case3_end_without_start = CaseEvent(
        workspace_id=case3.workspace_id,
        case_id=case3.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": CaseStatus.NEW.value, "new": CaseStatus.RESOLVED.value},
        created_at=base_time + timedelta(seconds=6),
    )
    session.add_all(
        [
            case1_early_resolved,
            case1_start,
            case1_end,
            case2_start,
            case2_end,
            case3_end_without_start,
        ]
    )
    await session.flush()

    durations_by_case = await duration_service.compute_durations([case1, case2, case3])

    case1_duration = durations_by_case[case1.id][0]
    assert case1_duration.start_event_id == case1_start.id
    assert case1_duration.end_event_id == case1_end.id
    assert case1_duration.end_event_id != case1_early_resolved.id
    assert case1_duration.duration is not None

    case2_duration = durations_by_case[case2.id][0]
    assert case2_duration.start_event_id == case2_start.id
    assert case2_duration.end_event_id == case2_end.id
    assert case2_duration.duration is not None

    case3_duration = durations_by_case[case3.id][0]
    assert case3_duration.start_event_id is None
    assert case3_duration.end_event_id == case3_end_without_start.id
    assert case3_duration.duration is None


@pytest.mark.anyio
async def test_compute_time_series_multiple_cases_with_mixed_completion(
    session: AsyncSession, svc_role
) -> None:
    """Test compute_time_series with multiple cases, some complete and some incomplete."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to Resolve",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )

    # Resolved case
    case1 = await cases_service.create_case(
        make_case_create(
            summary="Resolved case",
            description="This case is resolved",
            priority=CasePriority.HIGH,
            severity=CaseSeverity.HIGH,
        )
    )
    await cases_service.update_case(case1, CaseUpdate(status=CaseStatus.RESOLVED))

    # Unresolved case
    case2 = await cases_service.create_case(
        make_case_create(
            summary="Unresolved case",
            description="This case is not resolved",
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )

    assert not isinstance(duration_service, CaseDurationDefinitionService)
    metrics = await duration_service.compute_time_series([case1, case2])

    # Only the resolved case should have a metric
    assert len(metrics) == 1
    assert metrics[0].case_id == str(case1.id)
    assert metrics[0].case_priority == CasePriority.HIGH.value


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(
            {
                "event_type": CaseEventType.FIELDS_CHANGED,
                "field_filters": {"data.changes.field": ["severity_score"]},
            },
            id="legacy-dot-path-filters",
        ),
        pytest.param(
            {
                "event_type": CaseEventType.CASE_CREATED,
                "timestamp_path": "data.created_at",
            },
            id="custom-timestamp-path",
        ),
    ],
)
def test_duration_anchor_rejects_legacy_fields(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CaseDurationEventAnchor.model_validate(payload)


@pytest.mark.parametrize(
    "event_type",
    [
        CaseEventType.PRIORITY_CHANGED,
        CaseEventType.SEVERITY_CHANGED,
        CaseEventType.STATUS_CHANGED,
        CaseEventType.TAG_ADDED,
        CaseEventType.TAG_REMOVED,
        CaseEventType.FIELDS_CHANGED,
        CaseEventType.DROPDOWN_VALUE_CHANGED,
    ],
)
def test_duration_anchor_rejects_empty_required_filters(
    event_type: CaseEventType,
) -> None:
    with pytest.raises(ValidationError):
        CaseDurationEventAnchor(event_type=event_type)


@pytest.mark.parametrize(
    "event_type",
    [
        CaseEventType.CASE_CREATED,
        CaseEventType.CASE_CLOSED,
        CaseEventType.CASE_REOPENED,
        CaseEventType.CASE_VIEWED,
    ],
)
def test_duration_anchor_allows_empty_filters_for_unfiltered_events(
    event_type: CaseEventType,
) -> None:
    anchor = CaseDurationEventAnchor(event_type=event_type)

    assert anchor.filters == CaseDurationEventFilters()


@pytest.mark.anyio
async def test_duration_storage_maps_known_legacy_ui_filters(
    session: AsyncSession, svc_role
) -> None:
    CaseDurationDefinitionService(session=session, role=svc_role)

    filters, unsupported = filters_from_storage(
        CaseEventType.FIELDS_CHANGED,
        {"data.changes.field": ["severity_score"]},
    )

    assert not unsupported
    assert filters == CaseDurationEventFilters(field_ids=["severity_score"])


@pytest.mark.anyio
async def test_duration_storage_marks_arbitrary_legacy_filters_unsupported(
    session: AsyncSession, svc_role
) -> None:
    CaseDurationDefinitionService(session=session, role=svc_role)

    filters, unsupported = filters_from_storage(
        CaseEventType.FIELDS_CHANGED,
        {"data.items.name": ["foo"]},
    )

    assert unsupported
    assert filters == CaseDurationEventFilters()


@pytest.mark.anyio
async def test_duration_storage_allows_empty_legacy_filters(
    session: AsyncSession, svc_role
) -> None:
    CaseDurationDefinitionService(session=session, role=svc_role)
    assert svc_role.workspace_id is not None
    entity = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy status duration",
        start_event_type=CaseEventType.STATUS_CHANGED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.CASE_CLOSED,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )

    anchor = read_definition(entity).anchors.start.shown

    assert isinstance(anchor, CaseDurationEventAnchor)
    assert not anchor.has_unsupported_filters
    assert anchor.filters == CaseDurationEventFilters()
    assert anchor.stored_field_filters == {}
    assert not is_legacy_anchor(anchor)


@pytest.mark.anyio
async def test_probe_planner_rejects_definitions_that_need_a_scan(
    session: AsyncSession, svc_role
) -> None:
    """A scanned anchor's key leaves out its legacy filters, so it must never
    reach the planner, where it could share a probe with a probeable anchor."""
    CaseDurationDefinitionService(session=session, role=svc_role)
    assert svc_role.workspace_id is not None
    entity = CaseDurationDefinitionDB(
        id=uuid.uuid4(),
        workspace_id=svc_role.workspace_id,
        name="Legacy dot-path duration",
        start_event_type=CaseEventType.FIELDS_CHANGED,
        start_timestamp_path="created_at",
        start_field_filters={"data.items.name": ["foo"]},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.CASE_CLOSED,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    definition = read_definition(entity).computed
    assert is_legacy_anchor(definition.start_anchor)

    with pytest.raises(ValueError, match="need a Python scan"):
        plan_probes([definition])


@pytest.mark.anyio
async def test_legacy_empty_status_filters_match_any_status_change(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    assert svc_role.workspace_id is not None
    definition = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Any status duration",
        start_event_type=CaseEventType.CASE_CREATED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.STATUS_CHANGED,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(definition)
    await session.flush()

    case = await cases_service.create_case(make_case_create())
    case = await cases_service.update_case(
        case,
        CaseUpdate(status=CaseStatus.IN_PROGRESS),
    )

    values = await _compute(duration_service, case)

    assert len(values) == 1
    assert values[0].end_event_id is not None
    assert values[0].ended_at is not None
    assert values[0].duration is not None


@pytest.mark.anyio
async def test_legacy_empty_field_filters_match_any_field_change(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    assert svc_role.workspace_id is not None
    definition = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Any field duration",
        start_event_type=CaseEventType.CASE_CREATED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.FIELDS_CHANGED,
        end_timestamp_path="created_at",
        end_field_filters={},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(definition)
    await session.flush()

    case = await cases_service.create_case(make_case_create())
    field_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.FIELDS_CHANGED,
        data={"changes": [{"field": "legacy_field", "old": None, "new": "value"}]},
        created_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    session.add(field_event)
    await session.flush()

    values = await _compute(duration_service, case)

    assert len(values) == 1
    assert values[0].end_event_id == field_event.id
    assert values[0].ended_at == field_event.created_at
    assert values[0].duration is not None


@pytest.mark.anyio
async def test_legacy_scalar_filter_matches_value_collected_from_list(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    case = await cases_service.create_case(make_case_create())
    case_created_result = await session.execute(
        select(CaseEvent).where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.CASE_CREATED,
        )
    )
    created_event = case_created_result.scalar_one()
    nonmatching_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"items": [{"name": "bar"}]},
        created_at=created_event.created_at + timedelta(seconds=1),
    )
    matching_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"items": [{"name": "foo"}]},
        created_at=created_event.created_at + timedelta(seconds=2),
    )
    session.add_all([nonmatching_event, matching_event])

    assert svc_role.workspace_id is not None
    definition = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy scalar filter duration",
        start_event_type=CaseEventType.CASE_CREATED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.STATUS_CHANGED,
        end_timestamp_path="created_at",
        end_field_filters={"data.items.name": "foo"},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(definition)
    await session.flush()

    values = await _compute(duration_service, case)

    assert len(values) == 1
    assert values[0].end_event_id == matching_event.id
    assert values[0].duration == matching_event.created_at - created_event.created_at


@pytest.mark.anyio
async def test_legacy_custom_timestamp_path_uses_event_scan_fallback(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    case = await cases_service.create_case(make_case_create())
    case_created_result = await session.execute(
        select(CaseEvent).where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.CASE_CREATED,
        )
    )
    created_event = case_created_result.scalar_one()
    first_custom_end = created_event.created_at + timedelta(hours=1)
    later_custom_end = created_event.created_at + timedelta(hours=2)
    later_created_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.STATUS_CHANGED,
        data={
            "old": CaseStatus.NEW.value,
            "new": CaseStatus.RESOLVED.value,
            "resolved_at": later_custom_end.isoformat(),
        },
        created_at=created_event.created_at + timedelta(seconds=1),
    )
    first_custom_event = CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.STATUS_CHANGED,
        data={
            "old": CaseStatus.IN_PROGRESS.value,
            "new": CaseStatus.RESOLVED.value,
            "resolved_at": first_custom_end.isoformat(),
        },
        created_at=created_event.created_at + timedelta(seconds=2),
    )
    session.add_all([later_created_event, first_custom_event])

    assert svc_role.workspace_id is not None
    definition = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Legacy custom timestamp duration",
        start_event_type=CaseEventType.CASE_CREATED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.STATUS_CHANGED,
        end_timestamp_path="data.resolved_at",
        end_field_filters={"data.new": CaseStatus.RESOLVED.value},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(definition)
    await session.flush()

    values = await _compute(duration_service, case)

    assert len(values) == 1
    value = values[0]
    assert value.end_event_id == first_custom_event.id
    assert value.ended_at == first_custom_end
    assert value.duration == first_custom_end - created_event.created_at


@pytest.mark.anyio
async def test_list_durations_for_cases_matches_per_case_lists(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )
    open_case = await cases_service.create_case(make_case_create(summary="Open"))
    resolved_case = await cases_service.create_case(make_case_create(summary="Done"))
    resolved_case = await cases_service.update_case(
        resolved_case, CaseUpdate(status=CaseStatus.RESOLVED)
    )

    by_case = await duration_service.list_durations_for_cases(
        [open_case, resolved_case]
    )

    assert by_case == {
        open_case.id: await duration_service.list_durations(open_case),
        resolved_case.id: await duration_service.list_durations(resolved_case),
    }
    assert by_case[open_case.id][0].ended_at is None
    assert by_case[resolved_case.id][0].ended_at is not None


def _status_event(
    case: Case, old: CaseStatus, new: CaseStatus, at: datetime
) -> CaseEvent:
    return CaseEvent(
        workspace_id=case.workspace_id,
        case_id=case.id,
        type=CaseEventType.STATUS_CHANGED,
        data={"old": old.value, "new": new.value},
        created_at=at,
    )


@pytest.mark.anyio
async def test_shared_end_anchor_is_bounded_by_each_definitions_start(
    session: AsyncSession, svc_role
) -> None:
    """Two definitions share an end anchor but not a start anchor: each end
    must be bounded by its own definition's start match."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    resolved = CaseDurationEventAnchor(
        event_type=CaseEventType.STATUS_CHANGED,
        filters=CaseDurationEventFilters(new_values=[CaseStatus.RESOLVED.value]),
    )
    from_created = await _create_unconverted(
        definition_service,
        CaseDurationDefinitionCreate(
            name="Created to resolved",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=resolved,
        ),
    )
    from_progress = await _create_unconverted(
        definition_service,
        CaseDurationDefinitionCreate(
            name="In progress to resolved",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.IN_PROGRESS.value]
                ),
            ),
            end_anchor=resolved,
        ),
    )
    case = await cases_service.create_case(make_case_create())
    base = datetime.now(UTC)
    early = _status_event(
        case, CaseStatus.NEW, CaseStatus.RESOLVED, base + timedelta(seconds=1)
    )
    progress = _status_event(
        case, CaseStatus.RESOLVED, CaseStatus.IN_PROGRESS, base + timedelta(seconds=2)
    )
    late = _status_event(
        case, CaseStatus.IN_PROGRESS, CaseStatus.RESOLVED, base + timedelta(seconds=3)
    )
    session.add_all([early, progress, late])
    await session.flush()

    by_definition = {
        duration.definition_id: duration
        for duration in await duration_service.list_durations(case)
    }

    assert by_definition[from_created.id].end_event_id == early.id
    assert by_definition[from_progress.id].start_event_id == progress.id
    assert by_definition[from_progress.id].end_event_id == late.id


@pytest.mark.anyio
async def test_sql_and_event_scan_definitions_keep_definition_order(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    first = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="First, SQL",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
        )
    )
    assert svc_role.workspace_id is not None
    legacy = CaseDurationDefinitionDB(
        workspace_id=svc_role.workspace_id,
        name="Second, event scan",
        start_event_type=CaseEventType.CASE_CREATED,
        start_timestamp_path="created_at",
        start_field_filters={},
        start_selection=CaseDurationAnchorSelection.FIRST,
        end_event_type=CaseEventType.STATUS_CHANGED,
        end_timestamp_path="data.resolved_at",
        end_field_filters={"data.new": CaseStatus.RESOLVED.value},
        end_selection=CaseDurationAnchorSelection.FIRST,
    )
    session.add(legacy)
    await session.flush()
    third = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Third, SQL",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_REOPENED),
        )
    )
    case = await cases_service.create_case(make_case_create())

    durations = await duration_service.list_durations(case)

    # Definitions created in one transaction share created_at, so the order
    # comes from list_definitions; the merge must keep it.
    definitions = await definition_service.list_definitions()
    assert [duration.definition_id for duration in durations] == [
        definition.id for definition in definitions
    ]
    assert {duration.definition_id for duration in durations} == {
        first.id,
        legacy.id,
        third.id,
    }


@pytest.mark.anyio
async def test_duration_reads_use_two_probe_statements_for_any_definition_count(
    session: AsyncSession, svc_role
) -> None:
    """Adding definitions adds probes to the same two statements, not queries."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    case = await cases_service.create_case(make_case_create())
    statuses = [
        CaseStatus.IN_PROGRESS,
        CaseStatus.ON_HOLD,
        CaseStatus.RESOLVED,
        CaseStatus.CLOSED,
        CaseStatus.OTHER,
    ]

    async def statements_for_read() -> int:
        engine = (await session.connection()).sync_engine
        with capture_statements(engine) as statements:
            await duration_service.list_durations(case)
        return len(statements)

    counts: list[int] = []
    for index, status in enumerate(statuses):
        await definition_service.create_definition(
            CaseDurationDefinitionCreate(
                name=f"Created to {status.value}",
                start_anchor=CaseDurationEventAnchor(
                    event_type=CaseEventType.CASE_CREATED
                ),
                end_anchor=CaseDurationEventAnchor(
                    event_type=CaseEventType.STATUS_CHANGED,
                    filters=CaseDurationEventFilters(new_values=[status.value]),
                ),
            )
        )
        if index in (0, len(statuses) - 1):
            counts.append(await statements_for_read())

    assert counts[0] == counts[1]


@pytest.mark.anyio
async def test_list_durations_for_cases_computes_only_requested_definitions(
    session: AsyncSession, svc_role
) -> None:
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    shown = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Shown",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
        )
    )
    await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Hidden",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_REOPENED),
        )
    )
    case = await cases_service.create_case(make_case_create())

    by_case = await duration_service.list_durations_for_cases(
        [case], definition_ids=[shown.id, uuid.uuid4()]
    )
    assert [d.definition_id for d in by_case[case.id]] == [shown.id]

    assert await duration_service.list_durations_for_cases(
        [case], definition_ids=[]
    ) == {case.id: []}
    assert len((await duration_service.list_durations_for_cases([case]))[case.id]) == 2


def test_malformed_typed_filters_read_as_legacy() -> None:
    """A typed filter key with a value of the wrong shape, as a hand-edited
    Git spec can have, reads as a legacy filter instead of failing."""
    filters, unsupported = filters_from_storage(
        CaseEventType.STATUS_CHANGED, {"new_values": "closed"}
    )

    assert unsupported
    assert filters == CaseDurationEventFilters()


@pytest.mark.anyio
async def test_durations_are_identified_by_definition_in_definition_order(
    session: AsyncSession, svc_role
) -> None:
    """A duration's ID is its definition's ID, in definition order, even when
    the case still has a ``case_duration`` row an older version stored. Such
    a row's own ID is not found."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    first = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="First",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED),
        )
    )
    second = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Second",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_REOPENED),
        )
    )
    case = await cases_service.create_case(make_case_create())
    case = await cases_service.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
    # What an older version left: a stored row for the second definition
    # only, which that version listed first, under the row's own ID.
    stored = CaseDuration(
        id=uuid.uuid4(),
        workspace_id=case.workspace_id,
        case_id=case.id,
        definition_id=second.id,
        started_at=datetime.now(UTC) - timedelta(days=1),
        ended_at=datetime.now(UTC),
        duration=timedelta(days=1),
    )
    session.add(stored)
    await session.commit()

    durations = await duration_service.list_durations(case)

    definition_ids = [d.id for d in await definition_service.list_definitions()]
    assert set(definition_ids) == {first.id, second.id}
    assert [(d.id, d.definition_id) for d in durations] == [
        (definition_id, definition_id) for definition_id in definition_ids
    ]
    by_definition = {d.definition_id: d for d in durations}
    closed = by_definition[first.id]
    assert closed.case_id == case.id
    assert closed.started_at is not None and closed.ended_at is not None
    assert closed.duration == closed.ended_at - closed.started_at
    # Computed from events, not the stored row's values.
    assert by_definition[second.id].ended_at is None
    assert await duration_service.get_duration(case, first.id) == closed
    with pytest.raises(TracecatNotFoundError):
        await duration_service.get_duration(case, stored.id)
    with pytest.raises(TracecatNotFoundError):
        await duration_service.get_duration(case, uuid.uuid4())


_CASE_DURATION_TABLE = re.compile(r"\bcase_duration\b")


@pytest.mark.anyio
async def test_case_writes_duration_reads_and_case_delete_skip_case_duration(
    session: AsyncSession, svc_role
) -> None:
    """Creating and updating cases, reading their durations (list, get,
    search with durations, time series) and deleting a case send no
    statement that names ``case_duration``. The database cascade removes
    the row an older version stored for the deleted case."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)
    definition = await definition_service.create_definition(
        CaseDurationDefinitionCreate(
            name="Time to resolve",
            start_anchor=CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.RESOLVED.value]
                ),
            ),
        )
    )
    case = await cases_service.create_case(make_case_create())
    # What an older version stored for the case.
    legacy = CaseDuration(
        workspace_id=case.workspace_id, case_id=case.id, definition_id=definition.id
    )
    session.add(legacy)
    await session.commit()
    legacy_id = legacy.id

    with (
        patch.object(CasesService, "has_entitlement", new=AsyncMock(return_value=True)),
        capture_statements() as statements,
    ):
        await cases_service.create_case(make_case_create(summary="Second"))
        for status in (CaseStatus.IN_PROGRESS, CaseStatus.RESOLVED):
            case = await cases_service.update_case(case, CaseUpdate(status=status))
        await duration_service.list_durations(case)
        await duration_service.get_duration(case, definition.id)
        searched = await cases_service.search_cases(
            CursorPaginationParams(limit=10, cursor=None, reverse=False),
            include_durations=True,
        )
        await duration_service.compute_time_series([case])
        await cases_service.delete_case(case)

    # The reads ran SQL with durations, so the capture covers them.
    assert statements
    assert searched.items
    assert all(item.durations for item in searched.items)
    assert [s for s in statements if _CASE_DURATION_TABLE.search(s)] == []
    assert (
        await session.scalar(
            select(CaseDuration.id).where(CaseDuration.id == legacy_id)
        )
        is None
    )


def _iter_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield a JSON EXPLAIN node and all of its descendant plan nodes."""
    yield node
    for child in node.get("Plans", ()):
        yield from _iter_plan_nodes(child)


@pytest.mark.anyio
async def test_find_matching_events_db_no_lower_bound_and_mixed_bounds_in_one_batch(
    session: AsyncSession, svc_role
) -> None:
    """Probes handle unbounded cases (including pre-epoch timestamps) and mixed
    bounded/unbounded cases in one batch for both event and change anchors."""
    cases_service = CasesService(session=session, role=svc_role)
    definition_service = CaseDurationDefinitionService(session=session, role=svc_role)
    duration_service = CaseDurationService(session=session, role=svc_role)

    case_unbounded = await cases_service.create_case(make_case_create(summary="A"))
    case_bounded = await cases_service.create_case(make_case_create(summary="B"))
    case_after_all = await cases_service.create_case(make_case_create(summary="C"))

    t_pre_epoch = datetime(1960, 1, 1, 0, 0, tzinfo=UTC)
    t_early = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t_mid = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    t_late = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    t_after = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    seeded_events = [
        (case_unbounded.id, t_pre_epoch, CaseStatus.RESOLVED.value),
        (case_unbounded.id, t_late, CaseStatus.RESOLVED.value),
        (case_bounded.id, t_early, CaseStatus.RESOLVED.value),
        (case_bounded.id, t_late, CaseStatus.RESOLVED.value),
        (case_after_all.id, t_early, CaseStatus.RESOLVED.value),
    ]
    event_ids: list[uuid.UUID] = []
    for cid, ts, new_status in seeded_events:
        ev_id = uuid.uuid4()
        event_ids.append(ev_id)
        session.add(
            CaseEvent(
                id=ev_id,
                workspace_id=svc_role.workspace_id,
                case_id=cid,
                type=CaseEventType.STATUS_CHANGED,
                data={"old": CaseStatus.NEW.value, "new": new_status},
                created_at=ts,
                updated_at=ts,
            )
        )
        session.add(
            CaseEventChange(
                workspace_id=svc_role.workspace_id,
                case_id=cid,
                event_id=ev_id,
                field_key="status",
                old_value=CaseStatus.NEW.value,
                new_value=new_status,
                created_at=ts,
            )
        )
    await session.flush()

    event_anchor = CaseDurationEventAnchor(
        event_type=CaseEventType.STATUS_CHANGED,
        filters=CaseDurationEventFilters(new_values=[CaseStatus.RESOLVED.value]),
    )
    change_anchor = CaseDurationChangeAnchor(
        field="status",
        to_values=[CaseStatus.RESOLVED.value],
    )
    batch_ids = [case_unbounded.id, case_bounded.id, case_after_all.id]

    # 1. All unbounded (None bounds): every case gets its earliest match,
    # including pre-epoch timestamps (asyncpg encodes UTC datetime.min as -infinity).
    unbounded_results = await duration_service._find_matching_events_db(
        batch_ids,
        [
            AnchorProbe(event_anchor, [None, None, None]),
            AnchorProbe(change_anchor, [None, None, None]),
        ],
    )
    for matches in unbounded_results:
        assert matches[case_unbounded.id].event_id == event_ids[0]
        assert matches[case_unbounded.id].at == t_pre_epoch
        assert matches[case_bounded.id].event_id == event_ids[2]
        assert matches[case_after_all.id].event_id == event_ids[4]

    # 2. Mixed bounds in one batch: None, t_mid, and t_after.
    mixed_results = await duration_service._find_matching_events_db(
        batch_ids,
        [
            AnchorProbe(event_anchor, [None, t_mid, t_after]),
            AnchorProbe(change_anchor, [None, t_mid, t_after]),
        ],
    )
    for matches in mixed_results:
        assert matches[case_unbounded.id].event_id == event_ids[0]
        assert matches[case_bounded.id].event_id == event_ids[3]
        assert matches[case_bounded.id].at == t_late
        assert case_after_all.id not in matches

    # 3. End-to-end compute_durations where one case has a start match and
    # another has no start match in the same batch (so end_probes gets mixed bounds).
    session.add(
        CaseEvent(
            id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            case_id=case_bounded.id,
            type=CaseEventType.STATUS_CHANGED,
            data={
                "old": CaseStatus.NEW.value,
                "new": CaseStatus.IN_PROGRESS.value,
            },
            created_at=t_mid,
            updated_at=t_mid,
        )
    )
    await session.flush()

    await _create_unconverted(
        definition_service,
        CaseDurationDefinitionCreate(
            name="In progress to resolved",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.STATUS_CHANGED,
                filters=CaseDurationEventFilters(
                    new_values=[CaseStatus.IN_PROGRESS.value]
                ),
            ),
            end_anchor=event_anchor,
        ),
    )

    computed = await duration_service.compute_durations([case_unbounded, case_bounded])
    unbounded_comp = computed[case_unbounded.id][0]
    bounded_comp = computed[case_bounded.id][0]
    assert unbounded_comp.started_at is None
    assert unbounded_comp.ended_at == t_pre_epoch
    assert unbounded_comp.duration is None
    assert bounded_comp.started_at == t_mid
    assert bounded_comp.ended_at == t_late
    assert bounded_comp.duration == t_late - t_mid


@pytest.mark.anyio
async def test_duration_probes_keep_created_at_index_cond_under_rls(
    session: AsyncSession, svc_role
) -> None:
    """Under enforced RLS as a non-owner role, both event_match and change_match
    keep created_at in Index Cond on ix_case_event_anchor_lookup."""
    assert svc_role.workspace_id is not None
    assert svc_role.organization_id is not None

    hot_case_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    other_ws_case_id = uuid.uuid4()
    base_time = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    session.add_all(
        [
            Workspace(
                id=other_ws_id,
                organization_id=svc_role.organization_id,
                name=f"other-rls-dur-ws-{other_ws_id.hex[:8]}",
            ),
            Case(
                id=hot_case_id,
                workspace_id=svc_role.workspace_id,
                case_number=9001,
                summary="Hot duration case",
                description="Many events",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.MEDIUM,
            ),
            Case(
                id=other_ws_case_id,
                workspace_id=other_ws_id,
                case_number=9002,
                summary="Other workspace case",
                description="Hidden by RLS",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.MEDIUM,
            ),
        ]
    )
    await session.flush()

    # Seed 2,000 events + change lines on hot_case, 5,000 across 10 other cases
    # in the same workspace, and 1 event in another workspace.
    await session.execute(
        text(
            """
            INSERT INTO case_event (id, workspace_id, case_id, type, data, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                :ws_id,
                :case_id,
                'STATUS_CHANGED',
                CASE WHEN g = 1950 THEN '{"new": "resolved"}'::jsonb
                     ELSE '{"new": "in_progress"}'::jsonb END,
                CAST(:base_time AS timestamptz) + (g * interval '1 minute'),
                CAST(:base_time AS timestamptz) + (g * interval '1 minute')
            FROM generate_series(1, 2000) AS g
            """
        ),
        {
            "ws_id": svc_role.workspace_id,
            "case_id": hot_case_id,
            "base_time": base_time,
        },
    )
    await session.execute(
        text(
            """
            WITH other_cases AS (
                SELECT gen_random_uuid() AS cid FROM generate_series(1, 10)
            )
            INSERT INTO case_event (id, workspace_id, case_id, type, data, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                :ws_id,
                oc.cid,
                'STATUS_CHANGED',
                '{"new": "in_progress"}'::jsonb,
                CAST(:base_time AS timestamptz) + (g * interval '1 minute'),
                CAST(:base_time AS timestamptz) + (g * interval '1 minute')
            FROM other_cases oc
            CROSS JOIN generate_series(1, 500) AS g
            """
        ),
        {"ws_id": svc_role.workspace_id, "base_time": base_time},
    )
    await session.execute(
        text(
            """
            INSERT INTO case_event (id, workspace_id, case_id, type, data, created_at, updated_at)
            VALUES (
                gen_random_uuid(),
                :other_ws_id,
                :other_case_id,
                'STATUS_CHANGED',
                '{"new": "resolved"}'::jsonb,
                :event_time,
                :event_time
            )
            """
        ),
        {
            "other_ws_id": other_ws_id,
            "other_case_id": other_ws_case_id,
            "event_time": base_time + timedelta(minutes=1950),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO case_event_change (
                id, workspace_id, case_id, event_id, field_key,
                old_value, new_value, is_override, created_at
            )
            SELECT
                gen_random_uuid(),
                workspace_id,
                case_id,
                id,
                'status',
                '"new"'::jsonb,
                CASE WHEN data->>'new' = 'resolved' THEN '"resolved"'::jsonb
                     ELSE '"in_progress"'::jsonb END,
                false,
                created_at
            FROM case_event
            WHERE workspace_id = :ws_id
            """
        ),
        {"ws_id": svc_role.workspace_id},
    )

    for table in ("case_event", "case_event_change"):
        for ddl in enable_workspace_table_rls(table).split(";"):
            if ddl.strip():
                await session.execute(text(ddl))

    await session.execute(text("ANALYZE case_event"))
    await session.execute(text("ANALYZE case_event_change"))

    rls_role = f"rls_dur_{uuid.uuid4().hex[:10]}"
    await session.execute(text(f'CREATE ROLE "{rls_role}" NOSUPERUSER NOBYPASSRLS'))
    await session.execute(text(f'GRANT USAGE ON SCHEMA public TO "{rls_role}"'))
    await session.execute(
        text(
            f'GRANT SELECT ON case_event, case_event_change, change_set TO "{rls_role}"'
        )
    )

    cutoff = base_time + timedelta(minutes=1900)
    expected_time = base_time + timedelta(minutes=1950)
    event_anchor = CaseDurationEventAnchor(
        event_type=CaseEventType.STATUS_CHANGED,
        filters=CaseDurationEventFilters(new_values=[CaseStatus.RESOLVED.value]),
    )
    change_anchor = CaseDurationChangeAnchor(
        field="status",
        to_values=[CaseStatus.RESOLVED.value],
    )

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    captured: list[tuple[str, Any]] = []

    def _capture(_conn: Any, _cursor: Any, stmt: str, params: Any, *_rest: Any) -> None:
        if "case_event" in stmt:
            captured.append((stmt, params))

    await session.execute(text(f'SET LOCAL ROLE "{rls_role}"'))
    try:
        await set_rls_context(
            session,
            org_id=svc_role.organization_id,
            workspace_id=svc_role.workspace_id,
            user_id=svc_role.user_id,
            bypass=False,
        )
        duration_service = CaseDurationService(session=session, role=svc_role)

        # Confirm RLS hides other_ws_id rows from the non-owner role.
        visible_other = await session.scalar(
            select(CaseEvent.id).where(CaseEvent.case_id == other_ws_case_id)
        )
        assert visible_other is None

        event.listen(sync_conn, "before_cursor_execute", _capture)
        try:
            event_matches = await duration_service._find_matching_events_db(
                [hot_case_id], [AnchorProbe(event_anchor, [cutoff])]
            )
            change_matches = await duration_service._find_matching_events_db(
                [hot_case_id], [AnchorProbe(change_anchor, [cutoff])]
            )
            unbounded_matches = await duration_service._find_matching_events_db(
                [hot_case_id], [AnchorProbe(event_anchor, [None])]
            )
        finally:
            event.remove(sync_conn, "before_cursor_execute", _capture)

        assert event_matches[0][hot_case_id].at == expected_time
        assert change_matches[0][hot_case_id].at == expected_time
        assert unbounded_matches[0][hot_case_id].at == expected_time
        assert len(captured) == 3

        raw_conn = await (await session.connection()).get_raw_connection()
        driver_conn = raw_conn.driver_connection
        assert driver_conn is not None

        for label, (sql, params) in zip(
            ("event_match", "change_match", "event_match_unbounded"),
            captured,
            strict=True,
        ):
            rows = await driver_conn.fetch(f"EXPLAIN (FORMAT JSON) {sql}", *params)
            raw_plan = rows[0][0]
            parsed_plan = (
                json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
            )
            plan_root = parsed_plan[0]["Plan"]
            anchor_scans = [
                node
                for node in _iter_plan_nodes(plan_root)
                if node.get("Index Name") == "ix_case_event_anchor_lookup"
            ]
            assert anchor_scans, (
                f"{label} did not use ix_case_event_anchor_lookup:\n"
                f"{json.dumps(plan_root, indent=2)}"
            )
            assert any(
                "created_at" in str(node.get("Index Cond", "")) for node in anchor_scans
            ), (
                f"{label} lost created_at from Index Cond under RLS:\n"
                f"{json.dumps(plan_root, indent=2)}"
            )
    finally:
        await session.execute(text("RESET ROLE"))
