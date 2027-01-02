"""REST routes for agentic case triage."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import PageParams, PaginationError
from tracecat.triage.enums import (
    MitreTactic,
    TriageEvalOutcome,
    TriageStatus,
)
from tracecat.triage.metrics import TriageMetricsService
from tracecat.triage.mitre import list_mitre_catalog
from tracecat.triage.schemas import (
    CaseTriageRead,
    CaseTriageSettingsRead,
    CaseTriageSettingsUpdate,
    HypothesisCreate,
    HypothesisCreateRead,
    MitreCatalogRead,
    ToolCallDetailRead,
    TriageEvalMetricsRead,
    TriageEvalPage,
    TriageFunnelRead,
)
from tracecat.triage.service import CaseTriageService, CaseTriageSettingsService
from tracecat.triage.types import TriageEvalFilters

router = APIRouter(tags=["case-triage"])

StartQuery = Annotated[
    datetime | None, Query(description="Only cases created at or after this time.")
]
EndQuery = Annotated[
    datetime | None, Query(description="Only cases created before this time.")
]


@router.get("/case-triage/settings")
@require_scope("workspace:read")
async def get_case_triage_settings(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession
) -> CaseTriageSettingsRead:
    """Get the workspace's case triage settings, or the defaults if none are saved."""
    return await CaseTriageSettingsService(session, role=role).get_settings()


@router.patch("/case-triage/settings")
@require_scope("workspace:update")
async def update_case_triage_settings(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseTriageSettingsUpdate,
) -> CaseTriageSettingsRead:
    """Update the workspace's case triage settings."""
    try:
        return await CaseTriageSettingsService(session, role=role).update_settings(
            params
        )
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e


@router.get("/case-triage/funnel")
@require_scope("case:read")
async def get_case_triage_funnel(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    start: StartQuery = None,
    end: EndQuery = None,
) -> TriageFunnelRead:
    """Count the cases created in a time range at each stage of triage."""
    return await TriageMetricsService(session, role=role).get_funnel(
        start=start, end=end
    )


@router.get("/case-triage/evals/metrics")
@require_scope("case:read")
async def get_case_triage_eval_metrics(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    start: StartQuery = None,
    end: EndQuery = None,
) -> TriageEvalMetricsRead:
    """Compare triage's verdicts with the analysts' final verdicts."""
    return await TriageMetricsService(session, role=role).get_eval_metrics(
        start=start, end=end
    )


@router.get("/case-triage/evals")
@require_scope("case:read")
async def list_case_triage_evals(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
    start: StartQuery = None,
    end: EndQuery = None,
    search: Annotated[
        str | None,
        Query(max_length=255, description="Match the case title or short ID."),
    ] = None,
    triage_verdict: Annotated[list[CaseVerdict] | None, Query()] = None,
    final_verdict: Annotated[list[CaseVerdict] | None, Query()] = None,
    outcome: Annotated[list[TriageEvalOutcome] | None, Query()] = None,
    severity: Annotated[list[CaseSeverity] | None, Query()] = None,
    triage_status: Annotated[list[TriageStatus] | None, Query()] = None,
    auto_closed: Annotated[bool | None, Query()] = None,
    needs_review: Annotated[
        bool | None,
        Query(description="Saved triage verdict is suspicious or unknown."),
    ] = None,
) -> TriageEvalPage:
    """List triaged cases, newest first, with the triage and final verdicts.

    Values of one filter are alternatives; different filters must all match.
    """
    filters = TriageEvalFilters(
        search=search,
        triage_verdict=tuple(triage_verdict or ()),
        final_verdict=tuple(final_verdict or ()),
        outcome=tuple(outcome or ()),
        severity=tuple(severity or ()),
        status=tuple(triage_status or ()),
        auto_closed=auto_closed,
        needs_review=needs_review,
    )
    try:
        return await TriageMetricsService(session, role=role).list_eval_rows(
            PageParams(limit=limit, cursor=cursor),
            start=start,
            end=end,
            filters=filters,
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.get("/cases/{case_id}/triage")
@require_scope("case:read")
async def get_case_triage(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, case_id: uuid.UUID
) -> CaseTriageRead | None:
    """Get a case's triage state and hypotheses; null if it was never queued for triage."""
    try:
        return await CaseTriageService(session, role=role).get_triage(case_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get("/cases/{case_id}/triage/tool-calls/{tool_call_id}")
@require_scope("case:read")
async def get_case_triage_tool_call(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    tool_call_id: uuid.UUID,
) -> ToolCallDetailRead:
    """Get one tool call of a case's triage with its stored arguments and result."""
    try:
        return await CaseTriageService(session, role=role).get_tool_call(
            case_id, tool_call_id
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get("/case-triage/mitre")
@require_scope("case:read")
async def list_mitre_attack(
    *,
    role: WorkspaceActorRouteRole,
    tactic: Annotated[MitreTactic | None, Query()] = None,
    search: Annotated[
        str | None,
        Query(max_length=255, description="Match the technique ID or name."),
    ] = None,
) -> MitreCatalogRead:
    """List the bundled MITRE ATT&CK tactics and parent techniques."""
    return list_mitre_catalog(tactic=tactic, search=search)


@router.post("/cases/{case_id}/hypotheses", status_code=status.HTTP_201_CREATED)
@require_scope("case:update")
async def create_case_hypothesis(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    params: HypothesisCreate,
) -> HypothesisCreateRead:
    """Add an analyst's hypothesis to a case and queue a triage run that answers it.

    The run is queued only for a caller with `agent:execute`; without it the
    hypothesis is saved and answered by the case's next run.
    """
    try:
        return await CaseTriageService(session, role=role).create_hypothesis(
            case_id, params, created_by=role.user_id
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
