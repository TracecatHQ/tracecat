import uuid
from datetime import datetime
from typing import Any, Literal, NoReturn, TypedDict

from asyncpg import DuplicateColumnError
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy.exc import DBAPIError, ProgrammingError
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.schemas import UserRead
from tracecat.auth.users import search_users
from tracecat.authz.controls import require_scope
from tracecat.cases.dependencies import PayloadPathsQuery
from tracecat.cases.dropdowns.service import CaseDropdownValuesService
from tracecat.cases.enums import (
    CasePriority,
    CaseSeverity,
    CaseStatus,
)
from tracecat.cases.errors import CASE_REQUEST_ERRORS, case_http_error
from tracecat.cases.event_schemas import (
    AssigneeChangedEventRead,
    CaseEventRead,
    CaseEventsWithUsers,
    CommentDeletedEventRead,
    CommentReplyDeletedEventRead,
    TaskAssigneeChangedEventRead,
)
from tracecat.cases.filters import parse_assignee_filter, resolve_tag_ids
from tracecat.cases.hierarchy import TOP_LEVEL, CaseHierarchyService
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.schemas import (
    CaseBatchClearParent,
    CaseBatchDelete,
    CaseBatchResponse,
    CaseBatchSetParent,
    CaseBatchUpdate,
    CaseCommentCreate,
    CaseCommentRead,
    CaseCommentThreadRead,
    CaseCommentUpdate,
    CaseCreate,
    CaseFieldCreate,
    CaseFieldReadMinimal,
    CaseFieldUpdate,
    CaseHierarchyFilter,
    CaseRead,
    CaseReadMinimal,
    CaseSearchAggregateRead,
    CaseTaskCreate,
    CaseTaskRead,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.search_schemas import (
    CaseFilterMetadata,
    CaseQuery,
    CaseQueryErrorResponse,
    CaseSearchOrder,
    CaseSearchRequest,
)
from tracecat.cases.service import (
    CaseCommentsService,
    CaseFieldsService,
    CasesService,
    CaseTasksService,
)
from tracecat.cases.tags.schemas import CaseTagRead
from tracecat.db.cancellation import cancel_statement_on_cancellation
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.errors import is_data_error
from tracecat.db.models import Case
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.query.errors import TracecatQueryTimeoutError
from tracecat.query.lexical_types import LexicalSearchError, SearchMode
from tracecat.tiers.enums import Entitlement

cases_router = APIRouter(prefix="/cases", tags=["cases"])
case_fields_router = APIRouter(prefix="/case-fields", tags=["cases"])


class ParsedCaseSearchFilters(TypedDict):
    assignee_ids: list[uuid.UUID] | None
    include_unassigned: bool
    tag_ids: list[uuid.UUID] | None
    dropdown_filters: dict[str, list[str]] | None


def _raise_comment_http_error(
    exc: TracecatValidationError | TracecatAuthorizationError,
) -> NoReturn:
    if isinstance(exc, TracecatValidationError):
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=str(exc)) from exc


def _raise_case_field_http_error(
    exc: ValueError | TracecatValidationError,
) -> NoReturn:
    """Convert case-field validation failures into HTTP 400 responses."""
    raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def _build_case_read(
    *,
    service: CasesService,
    session: AsyncDBSession,
    role: WorkspaceActorRouteRole,
    case: Case,
    include_rows: bool,
) -> CaseRead:
    """Assemble the full case representation returned by read and write routes."""
    final_fields = await service.fields.read_fields(case)

    # Tags are already loaded via selectinload
    tag_reads = [
        CaseTagRead.model_validate(tag, from_attributes=True) for tag in case.tags
    ]

    dropdown_service = CaseDropdownValuesService(session, role)
    dropdown_reads = []
    if await dropdown_service.has_entitlement(Entitlement.CASE_ADDONS):
        dropdown_reads = await dropdown_service.list_values_for_case(case.id)

    rows = []
    if include_rows:
        hydrated = await CaseTableRowsService(session, role).hydrate_case_rows(
            case_ids=[case.id], include_row_data=True
        )
        rows = hydrated.get(case.id, [])

    hierarchies = await CaseHierarchyService(session, role).get_hierarchy([case])
    hierarchy = hierarchies.get(case.id, TOP_LEVEL)

    return CaseRead(
        id=case.id,
        short_id=case.short_id,
        created_at=case.created_at,
        updated_at=case.updated_at,
        summary=case.summary,
        status=case.status,
        priority=case.priority,
        severity=case.severity,
        verdict=case.verdict,
        description=case.description,
        assignee=UserRead.model_validate(case.assignee, from_attributes=True)
        if case.assignee
        else None,
        fields=final_fields,
        payload=case.payload,
        tags=tag_reads,
        dropdown_values=dropdown_reads,
        rows=rows,
        parent=hierarchy.parent,
        num_sub_cases=hierarchy.num_sub_cases,
    )


async def _read_case_field(
    service: CaseFieldsService, field_id: str
) -> CaseFieldReadMinimal:
    """Load a single case field definition by its column name."""
    columns = await service.list_fields()
    field_schema = await service.get_field_schema()
    for column in columns:
        if column["name"] == field_id:
            return CaseFieldReadMinimal.from_column(column, field_schema=field_schema)
    raise HTTPException(
        status_code=HTTP_404_NOT_FOUND,
        detail=f"Case field with ID {field_id} not found",
    )


def _parse_dropdown_filter(
    dropdown: list[str] | None,
) -> dict[str, list[str]] | None:
    parsed_dropdown_filters: dict[str, list[str]] | None = None
    if dropdown:
        parsed_dropdown_filters = {}
        for entry in dropdown:
            if ":" not in entry:
                raise HTTPException(
                    status_code=HTTP_400_BAD_REQUEST,
                    detail=f"Invalid dropdown filter format: {entry!r}. Expected 'definition_ref:option_ref'.",
                )
            def_ref, opt_ref = entry.split(":", 1)
            parsed_dropdown_filters.setdefault(def_ref, []).append(opt_ref)
    return parsed_dropdown_filters


async def _parse_case_search_filters(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    assignee_id: list[str] | None,
    tags: list[str] | None,
    dropdown: list[str] | None,
) -> ParsedCaseSearchFilters:
    include_assignees = parse_assignee_filter(assignee_id)

    return {
        "assignee_ids": include_assignees["assignee_ids"],
        "include_unassigned": include_assignees["include_unassigned"],
        "tag_ids": await resolve_tag_ids(tags=tags, role=role, session=session),
        "dropdown_filters": _parse_dropdown_filter(dropdown),
    }


CASE_SEARCH_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": CaseQueryErrorResponse, "description": "The query is invalid."},
    404: {"description": "view_id names no view the caller can see."},
    503: {"description": "Full-text search is not ready yet."},
}


# Case Management


@cases_router.get("")
@require_scope("case:read")
async def list_cases(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    payload_paths: PayloadPathsQuery,
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(None, description="Cursor for pagination"),
    reverse: bool = Query(False, description="Reverse pagination direction"),
    order_by: Literal[
        "created_at",
        "updated_at",
        "priority",
        "severity",
        "status",
        "tasks",
        "assignee",
        "tags",
    ]
    | None = Query(
        None,
        description="Column name to order by (e.g. created_at, updated_at, priority, severity, status, tasks, assignee, tags). Default: created_at",
    ),
    sort: Literal["asc", "desc"] | None = Query(
        None, description="Direction to sort (asc or desc)"
    ),
    include_rows: bool = Query(False, description="Include linked table rows"),
    field_ids: list[str] | None = Query(
        None, description="Include only the requested custom field IDs"
    ),
    include_durations: bool = Query(False, description="Include case duration values"),
    include_payload: bool = Query(False, description="Include case payload"),
    payload_fields: list[str] | None = Query(
        None,
        description=(
            "Return only these literal top-level payload keys, automatically including "
            "the subset regardless of include_payload. Dots are literal; nested values "
            "are returned whole. Missing keys are omitted and null values preserved. "
            "An empty list acts as omitted; an empty string selects the literal empty key."
        ),
    ),
    include_count: bool = Query(
        True,
        description="Include the exact filtered total_estimate for compatibility. Set false when fetching aggregate counts separately; total_estimate will be null.",
    ),
    hierarchy: CaseHierarchyFilter = Query(
        "all",
        description="Return every case, or only top-level cases without a parent.",
    ),
) -> CursorPaginatedResponse[CaseReadMinimal]:
    """List cases with default filtering and sorting options."""
    service = CasesService(session, role)

    try:
        cases = await service.list_cases(
            limit=limit,
            cursor=cursor,
            reverse=reverse,
            order_by=order_by,
            sort=sort,
            include_durations=include_durations,
            include_payload=include_payload,
            payload_fields=payload_fields,
            payload_paths=payload_paths,
            include_rows=include_rows,
            field_ids=field_ids,
            include_count=include_count,
            hierarchy=hierarchy,
        )
    except (ValueError, TracecatValidationError) as e:
        logger.warning(f"Invalid request for list cases: {e}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except (HTTPException, EntitlementRequired):
        raise
    except Exception as e:
        logger.error(f"Failed to list cases: {e}")
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve cases",
        ) from e
    return cases


@cases_router.get("/search/fields")
@require_scope("case:read")
async def list_case_filter_fields(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession
) -> CaseFilterMetadata:
    """List filterable workspace fields with authoritative operators and limits."""
    return await CasesService(session, role).list_filter_fields()


# Search and status counts the UI aborts when a newer search supersedes them.
# The API cancels these POST requests when their client disconnects.
_SEARCH_PATH = "/search"
_SEARCH_AGGREGATE_PATH = "/search/aggregate"
CASE_SEARCH_PATH_SUFFIXES = (
    cases_router.prefix + _SEARCH_PATH,
    cases_router.prefix + _SEARCH_AGGREGATE_PATH,
)


@cases_router.post(_SEARCH_PATH, responses=CASE_SEARCH_ERROR_RESPONSES)
@require_scope("case:read")
async def query_cases(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, params: CaseSearchRequest
) -> CursorPaginatedResponse[CaseReadMinimal]:
    """Search with typed AND/OR/NOT filters and independent result details."""
    try:
        # A superseded search is cancelled when its client disconnects
        # (CancelOnDisconnectMiddleware); stop its statement too.
        return await cancel_statement_on_cancellation(
            session, lambda: CasesService(session, role).query_cases(params)
        )
    except LexicalSearchError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except CASE_REQUEST_ERRORS as exc:
        raise case_http_error(exc) from exc


@cases_router.post(_SEARCH_AGGREGATE_PATH, responses=CASE_SEARCH_ERROR_RESPONSES)
@require_scope("case:read")
async def query_case_aggregates(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, params: CaseQuery
) -> CaseSearchAggregateRead:
    """Count the same typed matching conditions as search."""
    try:
        return await cancel_statement_on_cancellation(
            session, lambda: CasesService(session, role).query_case_aggregates(params)
        )
    except LexicalSearchError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except CASE_REQUEST_ERRORS as exc:
        raise case_http_error(exc) from exc


@cases_router.get("/search")
@require_scope("case:read")
async def search_cases(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    payload_paths: PayloadPathsQuery,
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(None, description="Cursor for pagination"),
    reverse: bool = Query(False, description="Reverse pagination direction"),
    search_term: str | None = Query(
        None,
        description="Text to search for in case summary, description, short ID, or case UUID",
    ),
    search_mode: SearchMode | None = Query(
        None,
        description="Explicit full_text or literal; omitted mode preserves legacy search.",
    ),
    search_columns: list[Literal["summary", "description"]] | None = Query(
        None, description="Selected text fields; omitted searches both."
    ),
    short_id: str | None = Query(
        None,
        description="Search by exact case short ID (e.g. 42 or CASE-0042)",
    ),
    case_id: uuid.UUID | None = Query(None, description="Filter by exact case UUID"),
    promote_exact_match: bool = Query(
        False,
        description="Place a complete case reference first, even outside view filters. Workspace authorization and explicit identity/relationship constraints remain strict. Filtered counts exclude cases outside the view.",
    ),
    match_none: bool = Query(
        False,
        description="The ordinary filter population is empty; exact promotion may still match.",
    ),
    status: list[CaseStatus] | None = Query(None, description="Filter by case status"),
    priority: list[CasePriority] | None = Query(
        None, description="Filter by case priority"
    ),
    severity: list[CaseSeverity] | None = Query(
        None, description="Filter by case severity"
    ),
    tags: list[str] | None = Query(
        None,
        description="Filter by tag IDs or slugs (matches cases with any of the tags)",
    ),
    dropdown: list[str] | None = Query(
        None,
        description="Filter by dropdown values. Format: definition_ref:option_ref (AND across definitions, OR within)",
    ),
    start_time: datetime | None = Query(
        None, description="Return cases created at or after this timestamp"
    ),
    end_time: datetime | None = Query(
        None, description="Return cases created at or before this timestamp"
    ),
    updated_after: datetime | None = Query(
        None, description="Return cases updated at or after this timestamp"
    ),
    updated_before: datetime | None = Query(
        None, description="Return cases updated at or before this timestamp"
    ),
    assignee_id: list[str] | None = Query(
        None, description="Filter by assignee ID or 'unassigned'"
    ),
    order_by: CaseSearchOrder | None = Query(
        None,
        description="Full-text defaults to relevance; legacy/literal defaults to created_at. Explicit columns preserve their ordering.",
    ),
    sort: Literal["asc", "desc"] | None = Query(
        None, description="Direction to sort (asc or desc)"
    ),
    include_rows: bool = Query(False, description="Include linked table rows"),
    field_ids: list[str] | None = Query(
        None, description="Include only the requested custom field IDs"
    ),
    include_durations: bool = Query(False, description="Include case duration values"),
    include_payload: bool = Query(False, description="Include case payload"),
    payload_fields: list[str] | None = Query(
        None,
        description=(
            "Return only these literal top-level payload keys, automatically including "
            "the subset regardless of include_payload. Dots are literal; nested values "
            "are returned whole. Missing keys are omitted and null values preserved. "
            "An empty list acts as omitted; an empty string selects the literal empty key."
        ),
    ),
    include_count: bool = Query(
        True,
        description="Include the exact filtered total_estimate for compatibility. Set false on all pages when fetching aggregate counts separately; total_estimate will be null.",
    ),
    hierarchy: CaseHierarchyFilter = Query(
        "all",
        description="Return every case, or only top-level cases without a parent.",
    ),
    parent_id: uuid.UUID | None = Query(
        None, description="Return only the sub-cases of this parent case"
    ),
) -> CursorPaginatedResponse[CaseReadMinimal]:
    """Search cases with cursor-based pagination, filtering, and sorting."""
    service = CasesService(session, role)

    pagination_params = CursorPaginationParams(
        limit=limit,
        cursor=cursor,
        reverse=reverse,
    )
    parsed_filters = await _parse_case_search_filters(
        role=role,
        session=session,
        assignee_id=assignee_id,
        tags=tags,
        dropdown=dropdown,
    )

    try:
        cases = await service.search_cases(
            pagination_params,
            search_term=search_term,
            search_mode=search_mode,
            search_columns=search_columns,
            short_id=short_id,
            case_id=case_id,
            promote_exact_match=promote_exact_match,
            match_none=match_none,
            status=status,
            priority=priority,
            severity=severity,
            assignee_ids=parsed_filters["assignee_ids"],
            include_unassigned=parsed_filters["include_unassigned"],
            tag_ids=parsed_filters["tag_ids"],
            dropdown_filters=parsed_filters["dropdown_filters"],
            start_time=start_time,
            end_time=end_time,
            updated_after=updated_after,
            updated_before=updated_before,
            order_by=order_by,
            sort=sort,
            include_durations=include_durations,
            include_payload=include_payload,
            payload_fields=payload_fields,
            payload_paths=payload_paths,
            include_rows=include_rows,
            field_ids=field_ids,
            include_count=include_count,
            parent_id=parent_id,
            hierarchy=hierarchy,
        )
    except LexicalSearchError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, TracecatValidationError) as e:
        logger.warning(f"Invalid request for search cases: {e}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except (HTTPException, EntitlementRequired, TracecatQueryTimeoutError):
        raise
    except Exception as e:
        logger.error(f"Failed to search cases: {e}")
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve cases",
        ) from e
    return cases


@cases_router.get("/search/aggregate")
@require_scope("case:read")
async def search_case_aggregates(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    search_term: str | None = Query(
        None,
        description="Text to search for in case summary, description, short ID, or case UUID",
    ),
    search_mode: SearchMode | None = Query(
        None,
        description="Explicit full_text or literal; omitted mode preserves legacy search.",
    ),
    search_columns: list[Literal["summary", "description"]] | None = Query(
        None, description="Selected text fields; omitted searches both."
    ),
    short_id: str | None = Query(None),
    case_id: uuid.UUID | None = Query(None),
    status: list[CaseStatus] | None = Query(None, description="Filter by case status"),
    priority: list[CasePriority] | None = Query(
        None, description="Filter by case priority"
    ),
    severity: list[CaseSeverity] | None = Query(
        None, description="Filter by case severity"
    ),
    tags: list[str] | None = Query(
        None,
        description="Filter by tag IDs or slugs (matches cases with any of the tags)",
    ),
    dropdown: list[str] | None = Query(
        None,
        description="Filter by dropdown values. Format: definition_ref:option_ref (AND across definitions, OR within)",
    ),
    start_time: datetime | None = Query(
        None, description="Return cases created at or after this timestamp"
    ),
    end_time: datetime | None = Query(
        None, description="Return cases created at or before this timestamp"
    ),
    updated_after: datetime | None = Query(
        None, description="Return cases updated at or after this timestamp"
    ),
    updated_before: datetime | None = Query(
        None, description="Return cases updated at or before this timestamp"
    ),
    assignee_id: list[str] | None = Query(
        None, description="Filter by assignee ID or 'unassigned'"
    ),
    hierarchy: CaseHierarchyFilter = Query(
        "all",
        description="Return every case, or only top-level cases without a parent.",
    ),
    parent_id: uuid.UUID | None = Query(
        None, description="Return only the sub-cases of this parent case"
    ),
) -> CaseSearchAggregateRead:
    """Return global case totals and per-stage counts for the current filters."""
    service = CasesService(session, role)
    parsed_filters = await _parse_case_search_filters(
        role=role,
        session=session,
        assignee_id=assignee_id,
        tags=tags,
        dropdown=dropdown,
    )

    try:
        return await service.get_search_case_aggregates(
            search_term=search_term,
            search_mode=search_mode,
            search_columns=search_columns,
            short_id=short_id,
            case_id=case_id,
            status=status,
            priority=priority,
            severity=severity,
            assignee_ids=parsed_filters["assignee_ids"],
            include_unassigned=parsed_filters["include_unassigned"],
            tag_ids=parsed_filters["tag_ids"],
            dropdown_filters=parsed_filters["dropdown_filters"],
            start_time=start_time,
            end_time=end_time,
            updated_after=updated_after,
            updated_before=updated_before,
            parent_id=parent_id,
            hierarchy=hierarchy,
        )
    except LexicalSearchError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, TracecatValidationError) as e:
        logger.warning(f"Invalid request for case aggregate counts: {e}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except (HTTPException, EntitlementRequired, TracecatQueryTimeoutError):
        raise
    except Exception as e:
        logger.error(f"Failed to fetch case aggregate counts: {e}")
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve case aggregate counts",
        ) from e


@cases_router.post("/batch-update")
@require_scope("case:update")
async def batch_update_cases(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseBatchUpdate,
) -> CaseBatchResponse:
    """Update multiple cases with per-case results."""
    service = CasesService(session, role)
    try:
        return await service.batch_update_cases(params.case_ids, params.update)
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=exc.detail or str(exc),
        ) from exc


@cases_router.post("/batch-delete")
@require_scope("case:delete")
async def batch_delete_cases(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseBatchDelete,
) -> CaseBatchResponse:
    """Delete multiple cases with per-case results."""
    service = CasesService(session, role)
    try:
        return await service.batch_delete_cases(params.case_ids)
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=exc.detail or str(exc),
        ) from exc


@cases_router.post("/batch-set-parent")
@require_scope("case:update")
async def batch_set_parent(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseBatchSetParent,
) -> CaseBatchResponse:
    """Group cases as sub-cases of a parent case with per-case results."""
    service = CasesService(session, role)
    try:
        return await service.batch_set_parent(params.case_ids, params.parent_id)
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=exc.detail or str(exc),
        ) from exc


@cases_router.post("/batch-clear-parent")
@require_scope("case:update")
async def batch_clear_parent(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseBatchClearParent,
) -> CaseBatchResponse:
    """Remove cases from their parent case with per-case results."""
    service = CasesService(session, role)
    try:
        return await service.batch_clear_parent(params.case_ids)
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=exc.detail or str(exc),
        ) from exc


@cases_router.get("/{case_id}")
@require_scope("case:read")
async def get_case(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    include_rows: bool = Query(False, description="Include linked table rows"),
) -> CaseRead:
    """Get a specific case."""
    service = CasesService(session, role)
    case = await service.get_case(case_id, track_view=True)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    return await _build_case_read(
        service=service,
        session=session,
        role=role,
        case=case,
        include_rows=include_rows,
    )


@cases_router.post("", status_code=HTTP_201_CREATED)
@require_scope("case:create")
async def create_case(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseCreate,
) -> CaseRead:
    """Create a new case."""
    service = CasesService(session, role)
    try:
        case = await service.create_case(params)
    except (ValueError, TracecatValidationError) as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return await _build_case_read(
        service=service,
        session=session,
        role=role,
        case=case,
        include_rows=False,
    )


@cases_router.patch("/{case_id}", status_code=HTTP_200_OK)
@require_scope("case:update")
async def update_case(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseUpdate,
    case_id: uuid.UUID,
    include_rows: bool = Query(False, description="Include linked table rows"),
) -> CaseRead:
    """Update a case."""
    service = CasesService(session, role)
    case = await service.get_case(case_id, for_update=True)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    try:
        updated_case = await service.update_case(case, params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except DBAPIError as e:
        if is_data_error(e):
            raise
        logger.exception("Database error occurred during case operation")
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database operation failed",
        ) from e
    return await _build_case_read(
        service=service,
        session=session,
        role=role,
        case=updated_case,
        include_rows=include_rows,
    )


@cases_router.delete("/{case_id}", status_code=HTTP_204_NO_CONTENT)
@require_scope("case:delete")
async def delete_case(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> None:
    """Delete a case."""
    service = CasesService(session, role)
    case = await service.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    await service.delete_case(case)


# Case Comments
# Support comments as a first class activity type.
# We anticipate having other complex comment functionality in the future.
@cases_router.get("/{case_id}/comments", status_code=HTTP_200_OK)
@require_scope("case:read")
async def list_comments(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> list[CaseCommentRead]:
    """List all comments for a case."""
    # Get the case first
    service = CasesService(session, role)
    case = await service.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    # Execute join query directly in the endpoint
    comments_svc = CaseCommentsService(session, role)
    return await comments_svc.list_comments(case)


@cases_router.get("/{case_id}/comments/threads", status_code=HTTP_200_OK)
@require_scope("case:read")
async def list_comment_threads(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> list[CaseCommentThreadRead]:
    """List case comment threads."""
    service = CasesService(session, role)
    case = await service.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    comments_svc = CaseCommentsService(session, role)
    return await comments_svc.list_comment_threads(case)


@cases_router.post("/{case_id}/comments", status_code=HTTP_201_CREATED)
@require_scope("case:update")
async def create_comment(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    params: CaseCommentCreate,
) -> CaseCommentRead:
    """Create a new comment on a case."""
    cases_svc = CasesService(session, role)
    case = await cases_svc.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    comments_svc = CaseCommentsService(session, role)
    try:
        comment = await comments_svc.create_comment(case, params)
    except (TracecatAuthorizationError, TracecatValidationError) as exc:
        _raise_comment_http_error(exc)
    return await comments_svc.serialize_comment_with_mentions(comment)


@cases_router.patch(
    "/{case_id}/comments/{comment_id}",
    status_code=HTTP_200_OK,
)
@require_scope("case:update")
async def update_comment(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    comment_id: uuid.UUID,
    params: CaseCommentUpdate,
) -> CaseCommentRead:
    """Update an existing comment."""
    cases_svc = CasesService(session, role)
    case = await cases_svc.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    comments_svc = CaseCommentsService(session, role)
    comment = await comments_svc.get_comment_in_case(case.id, comment_id)
    if comment is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Comment with ID {comment_id} not found",
        )
    try:
        updated_comment = await comments_svc.update_comment(comment, params)
    except (TracecatAuthorizationError, TracecatValidationError) as exc:
        _raise_comment_http_error(exc)
    return await comments_svc.serialize_comment_with_mentions(updated_comment)


@cases_router.delete(
    "/{case_id}/comments/{comment_id}", status_code=HTTP_204_NO_CONTENT
)
@require_scope("case:delete")
async def delete_comment(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    comment_id: uuid.UUID,
) -> None:
    """Delete a comment."""
    cases_svc = CasesService(session, role)
    case = await cases_svc.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    comments_svc = CaseCommentsService(session, role)
    comment = await comments_svc.get_comment_in_case(case.id, comment_id)
    if comment is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Comment with ID {comment_id} not found",
        )
    try:
        await comments_svc.delete_comment(comment)
    except (TracecatAuthorizationError, TracecatValidationError) as exc:
        _raise_comment_http_error(exc)


# Case Fields


@case_fields_router.get("")
@require_scope("case:read")
async def list_fields(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[CaseFieldReadMinimal]:
    """List all case fields."""
    service = CaseFieldsService(session, role)
    columns = await service.list_fields()
    field_schema = await service.get_field_schema()
    return [
        CaseFieldReadMinimal.from_column(column, field_schema=field_schema)
        for column in columns
    ]


@case_fields_router.post("", status_code=HTTP_201_CREATED)
@require_scope("case:create")
async def create_field(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseFieldCreate,
) -> CaseFieldReadMinimal:
    """Create a new case field."""
    service = CaseFieldsService(session, role)
    try:
        await service.create_field(params)
    except TracecatNotFoundError as exc:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, TracecatValidationError) as exc:
        _raise_case_field_http_error(exc)
    except ProgrammingError as e:
        # Drill down to the root cause
        while (cause := e.__cause__) is not None:
            e = cause
        if isinstance(e, DuplicateColumnError):
            raise HTTPException(
                status_code=HTTP_409_CONFLICT,
                detail=f"A field with the name '{params.name}' already exists",
            ) from e
        raise
    return await _read_case_field(service, params.name)


@case_fields_router.patch("/{field_id}", status_code=HTTP_200_OK)
@require_scope("case:update")
async def update_field(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    field_id: str,
    params: CaseFieldUpdate,
) -> CaseFieldReadMinimal:
    """Update a case field."""
    service = CaseFieldsService(session, role)
    try:
        await service.update_field(field_id, params)
    except TracecatNotFoundError as exc:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, TracecatValidationError) as exc:
        _raise_case_field_http_error(exc)
    except ProgrammingError as err:
        while (cause := err.__cause__) is not None:
            err = cause
        if isinstance(err, DuplicateColumnError):
            raise HTTPException(
                status_code=HTTP_409_CONFLICT,
                detail=f"A field with the name '{params.name}' already exists",
            ) from err
        raise
    return await _read_case_field(service, params.name or field_id)


@case_fields_router.delete("/{field_id}", status_code=HTTP_204_NO_CONTENT)
@require_scope("case:delete")
async def delete_field(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    field_id: str,
) -> None:
    """Delete a case field."""
    service = CaseFieldsService(session, role)
    try:
        await service.delete_field(field_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (ValueError, TracecatValidationError) as exc:
        _raise_case_field_http_error(exc)


# Case Events


@cases_router.get(
    "/{case_id}/events",
    status_code=HTTP_200_OK,
    response_model_exclude_none=True,
)
@require_scope("case:read")
async def list_events_with_users(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> CaseEventsWithUsers:
    """List all users for a case."""
    service = CasesService(session, role)
    case = await service.get_case(case_id)
    if case is None:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Case with ID {case_id} not found",
        )
    db_events = await service.events.list_events(case)
    # Get user ids
    user_ids: set[uuid.UUID] = set()
    events: list[CaseEventRead] = []

    for db_evt in db_events:
        evt = CaseEventRead.model_validate(
            {
                "type": db_evt.type,
                "user_id": db_evt.user_id,
                "created_at": db_evt.created_at,
                **db_evt.data,
            }
        )
        root_evt = evt.root
        if isinstance(root_evt, AssigneeChangedEventRead):
            if root_evt.old is not None:
                user_ids.add(root_evt.old)
            if root_evt.new is not None:
                user_ids.add(root_evt.new)
        if isinstance(root_evt, TaskAssigneeChangedEventRead):
            if root_evt.old is not None:
                user_ids.add(root_evt.old)
            if root_evt.new is not None:
                user_ids.add(root_evt.new)
        if (
            isinstance(root_evt, CommentDeletedEventRead | CommentReplyDeletedEventRead)
            and root_evt.author_id is not None
        ):
            user_ids.add(root_evt.author_id)
        if root_evt.user_id is not None:
            user_ids.add(root_evt.user_id)
        events.append(evt)

    # Get users
    users = (
        [
            UserRead.model_validate(u, from_attributes=True)
            for u in await search_users(session=session, user_ids=user_ids)
        ]
        if user_ids
        else []
    )

    return CaseEventsWithUsers(events=events, users=users)


# Case Tasks


@cases_router.get(
    "/{case_id}/tasks",
    status_code=HTTP_200_OK,
)
@require_scope("case:read")
async def list_tasks(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> list[CaseTaskRead]:
    """List all tasks for a case."""
    service = CaseTasksService(session, role)
    tasks = await service.list_tasks(case_id)
    return [
        CaseTaskRead(
            id=task.id,
            created_at=task.created_at,
            updated_at=task.updated_at,
            case_id=task.case_id,
            title=task.title,
            description=task.description,
            priority=task.priority,
            status=task.status,
            assignee=UserRead.model_validate(task.assignee, from_attributes=True)
            if task.assignee
            else None,
            workflow_id=WorkflowUUID.new(task.workflow_id).short()
            if task.workflow_id
            else None,
            default_trigger_values=task.default_trigger_values,
            response_action_id=task.response_action_id,
            action_name=task.response_action.action_name
            if task.response_action
            else None,
        )
        for task in tasks
    ]


@cases_router.post(
    "/{case_id}/tasks",
    status_code=HTTP_201_CREATED,
)
@require_scope("case:create")
async def create_task(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    params: CaseTaskCreate,
) -> CaseTaskRead:
    """Create a new task for a case."""
    service = CaseTasksService(session, role)
    try:
        task = await service.create_task(case_id, params)
        return CaseTaskRead(
            id=task.id,
            created_at=task.created_at,
            updated_at=task.updated_at,
            case_id=task.case_id,
            title=task.title,
            description=task.description,
            priority=task.priority,
            status=task.status,
            assignee=UserRead.model_validate(task.assignee, from_attributes=True)
            if task.assignee
            else None,
            workflow_id=WorkflowUUID.new(task.workflow_id).short()
            if task.workflow_id
            else None,
            default_trigger_values=task.default_trigger_values,
            response_action_id=task.response_action_id,
            action_name=task.response_action.action_name
            if task.response_action
            else None,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Case not found",
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to create task")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="Failed to create task",
        ) from e


@cases_router.patch(
    "/{case_id}/tasks/{task_id}",
    status_code=HTTP_200_OK,
)
@require_scope("case:update")
async def update_task(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    task_id: uuid.UUID,
    params: CaseTaskUpdate,
) -> CaseTaskRead:
    """Update a task."""
    service = CaseTasksService(session, role)
    try:
        existing = await service.get_task(task_id)
        if existing.case_id != case_id:
            raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Task not found")
        task = await service.update_task(task_id, params)
        return CaseTaskRead(
            id=task.id,
            created_at=task.created_at,
            updated_at=task.updated_at,
            case_id=task.case_id,
            title=task.title,
            description=task.description,
            priority=task.priority,
            status=task.status,
            assignee=UserRead.model_validate(task.assignee, from_attributes=True)
            if task.assignee
            else None,
            workflow_id=WorkflowUUID.new(task.workflow_id).short()
            if task.workflow_id
            else None,
            default_trigger_values=task.default_trigger_values,
            response_action_id=task.response_action_id,
            action_name=task.response_action.action_name
            if task.response_action
            else None,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Task not found",
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        logger.exception(f"Failed to update task: {e}")
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST,
            detail="Failed to update task",
        ) from e


@cases_router.delete(
    "/{case_id}/tasks/{task_id}",
    status_code=HTTP_204_NO_CONTENT,
)
@require_scope("case:delete")
async def delete_task(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    task_id: uuid.UUID,
) -> None:
    """Delete a task."""
    service = CaseTasksService(session, role)
    try:
        existing = await service.get_task(task_id)
        if existing.case_id != case_id:
            raise HTTPException(status_code=HTTP_404_NOT_FOUND, detail="Task not found")
        await service.delete_task(task_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail="Task not found",
        ) from e
    except Exception as e:
        logger.exception(f"Failed to delete task: {e}")
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete task",
        ) from e
