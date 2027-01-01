import itertools
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from typing import cast as typing_cast

import sqlalchemy as sa
from asyncpg import UndefinedColumnError
from pydantic import ValidationError
from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import UUID, insert
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, raiseload, selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.base import ExecutableOption
from sqlalchemy.sql.elements import ColumnElement
from tracecat_ee.cases.views.service import CaseViewsService

from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService
from tracecat.audit.types import AuditMetadata, AuditMetadataValue
from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.authz.controls import get_missing_scopes, require_scope
from tracecat.authz.service import is_assignable_to_workspace
from tracecat.cases.agent_invocations.queue import (
    invoke_comment_agent_turns_after_commit,
)
from tracecat.cases.agent_invocations.service import (
    CaseCommentAgentInvocationService,
)
from tracecat.cases.agent_sessions.service import (
    CaseAgentSessionInteractionService,
)
from tracecat.cases.attachments import CaseAttachmentService
from tracecat.cases.change_lines import created_lines
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownValueInput,
)
from tracecat.cases.dropdowns.service import (
    CaseDropdownValuesService,
)
from tracecat.cases.enums import (
    CaseAgentSessionInteractionOperation,
    CaseClosureProperty,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVerdict,
    CaseVersionField,
    MentionTargetType,
)
from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    CaseDeletedEvent,
    CaseEventVariant,
    CaseSnapshot,
    CaseSnapshotDropdown,
    CaseSnapshotTag,
    CaseTaskSnapshot,
    ClosedEvent,
    CommentCreatedEvent,
    CommentDeletedEvent,
    CommentReplyCreatedEvent,
    CommentReplyDeletedEvent,
    CommentReplyUpdatedEvent,
    CommentUpdatedEvent,
    CreatedEvent,
    DescriptionChangedEvent,
    DropdownValueChangedEvent,
    FieldDiff,
    FieldsChangedEvent,
    ParentChangedEvent,
    PayloadChangedEvent,
    PriorityChangedEvent,
    ReopenedEvent,
    SeverityChangedEvent,
    StatusChangedEvent,
    TaskAssigneeChangedEvent,
    TaskCreatedEvent,
    TaskDeletedEvent,
    TaskPriorityChangedEvent,
    TaskStatusChangedEvent,
    TaskUpdatedEvent,
    TaskWorkflowChangedEvent,
    UpdatedEvent,
    UserMentionedEvent,
    VerdictChangedEvent,
)
from tracecat.cases.events import CaseEventsService
from tracecat.cases.exact_search import MAX_CASE_NUMBER
from tracecat.cases.hierarchy import CaseHierarchyService, case_ref
from tracecat.cases.mentions import MentionToken, parse_mentions
from tracecat.cases.query import referenced_dropdown_refs
from tracecat.cases.schemas import (
    CaseAggregateRequest,
    CaseAggregateResponse,
    CaseBatchItemResult,
    CaseBatchResponse,
    CaseCommentAgentAttributionRead,
    CaseCommentAgentInvocationRead,
    CaseCommentCreate,
    CaseCommentMentionRead,
    CaseCommentRead,
    CaseCommentThreadRead,
    CaseCommentUpdate,
    CaseCommentWorkflowRead,
    CaseCommentWorkflowStatus,
    CaseCreate,
    CaseFieldCreate,
    CaseFieldRead,
    CaseFieldReadMinimal,
    CaseFieldUpdate,
    CaseHierarchyFilter,
    CaseReadMinimal,
    CaseSearchAggregateRead,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
    ClosureRequirementsDetail,
    SubCaseClosureRequirementsDetail,
    _normalize_case_field_read_type,
)
from tracecat.cases.search_adapters import legacy_case_filters
from tracecat.cases.search_fields import case_filter_metadata
from tracecat.cases.search_schemas import (
    CaseFilterMetadata,
    CaseQuery,
    CaseSearchOrder,
    CaseSearchRequest,
)
from tracecat.cases.search_service import (
    CaseSearchService,
    parse_case_short_id,
)
from tracecat.cases.tags.service import CaseTagsService
from tracecat.cases.triggers.audit import audit_comment_workflow_execution
from tracecat.cases.triggers.types import CaseCommentWorkflowTrigger
from tracecat.cases.versions.schemas import CaseVersionRestoreRead
from tracecat.cases.versions.service import CaseVersionsService
from tracecat.change_sets.actors import current_actor_identity
from tracecat.change_sets.values import (
    cap_jsonable,
    cap_value,
    json_equal,
    truncation_stub,
)
from tracecat.core.json_patch import json_patch
from tracecat.custom_fields import CustomFieldsService
from tracecat.custom_fields.schemas import CustomFieldCreate, CustomFieldUpdate
from tracecat.custom_fields.types import CustomFieldColumn
from tracecat.db.models import (
    AgentPreset,
    Case,
    CaseComment,
    CaseCommentAgentInvocation,
    CaseCommentMention,
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDropdownValue,
    CaseFields,
    CaseTag,
    CaseTagLink,
    CaseTask,
    Membership,
    ResponseAction,
    User,
    Workflow,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.db.session_events import AfterCommitQueue
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatException,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.expressions.expectations import (
    ExpectedField,
    create_expectation_model,
)
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID, generate_exec_id
from tracecat.managed_resources.guard import (
    ManagedResourceLockedError,
    ensure_unmanaged,
    hold_for_customer_write,
)
from tracecat.notifications.builtin import CASE_USER_MENTIONED, UserMentionedPayload
from tracecat.notifications.outbox import enqueue_notification
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.query.compiler import compile_aggregation, compile_filter
from tracecat.query.execution import query_execution_context
from tracecat.query.filters import Filter
from tracecat.query.lexical_types import SearchMode
from tracecat.query.resolver import ResolvedAggregationField
from tracecat.response_actions.service import ResponseActionsService
from tracecat.response_actions.types import CommentRunTarget
from tracecat.service import BaseWorkspaceService
from tracecat.tables.common import (
    coerce_integer_value,
    coerce_multi_select_value,
    coerce_numeric_value,
    coerce_select_value,
    coerce_to_date,
    coerce_to_utc_datetime,
    normalize_column_options,
)
from tracecat.tables.enums import SqlType
from tracecat.tables.service import (
    DYNAMIC_WORKSPACE_TENANT_COLUMN,
    TablesService,
    validate_identifier,
    visible_column_clauses,
)
from tracecat.tiers.enums import Entitlement
from tracecat.triage.enums import TriageTrigger
from tracecat.triage.hooks import enqueue_triage, ensure_payload_allowed
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspaces.schemas import WorkspaceSettings

_COMMENT_TOMBSTONE_CONTENT = "Comment deleted"


def _is_field_value_empty(value: Any) -> bool:
    """Check if a custom field value is empty for closure validation.

    Empty means None, whitespace-only string, empty list, or empty dict.
    False and 0 are valid (non-empty) values.
    """
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    return False


CASE_BATCH_LOCK_TIMEOUT = "5s"
CASE_BATCH_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
PENDING_CASE_NUMBER = 0


async def _validate_case_assignee(
    session: AsyncSession,
    assignee_id: uuid.UUID | None,
    *,
    workspace_id: uuid.UUID,
) -> None:
    """Require an assignee to be an active user assignable in the workspace."""
    if assignee_id is None:
        return
    users = User.__table__.c
    user_id = await session.scalar(
        select(users.id)
        .where(users.id == assignee_id, users.is_active.is_(True))
        .with_for_update(read=True, key_share=True)
    )
    if user_id is None or not await is_assignable_to_workspace(
        session, user_id=assignee_id, workspace_id=workspace_id
    ):
        raise TracecatValidationError("Assignee not found")


def _parse_case_ref(case_ref: str) -> uuid.UUID | int:
    """Parse a case UUID or short ID (``CASE-0042`` or ``42``).

    Returns the UUID, or the case number for a short ID.

    Raises:
        TracecatValidationError: If the reference is neither a UUID nor a short ID.
    """
    try:
        return uuid.UUID(case_ref)
    except ValueError:
        pass
    if (case_number := parse_case_short_id(case_ref)) is None:
        raise TracecatValidationError(
            f"Case ID {case_ref!r} must be a UUID or a short ID like CASE-0042"
        )
    return case_number


def _payload_changed_event(old: Any, new: Any) -> PayloadChangedEvent:
    """A payload change event, with the JSON Patch from ``old`` to ``new``.

    A patch too deeply nested for its model to validate is stored as a
    truncation stub, like one that is too large: storing it whole would make
    the event unreadable. A payload nested so deeply that diffing it reaches
    Python's recursion limit gets a stub of the new payload instead, as its
    patch can't be built. The payload change line keeps both payloads, as
    far as they can be stored.
    """
    try:
        patch = json_patch(old, new)
    except RecursionError:
        return PayloadChangedEvent(patch=truncation_stub(new), old=old, new=new)
    try:
        return PayloadChangedEvent(patch=cap_value(patch), old=old, new=new)
    except ValidationError:
        return PayloadChangedEvent(patch=truncation_stub(patch), old=old, new=new)


_CASE_COLUMNS = [attr.key for attr in sa.inspect(Case).column_attrs]
"""Every column of a case, to reread one after locking it."""


class CasesService(BaseWorkspaceService):
    service_name = "cases"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.tables = TablesService(session=self.session, role=self.role)
        self.fields = CaseFieldsService(session=self.session, role=self.role)
        self.events = CaseEventsService(session=self.session, role=self.role)
        self.hierarchy = CaseHierarchyService(session=self.session, role=self.role)
        self.versions = CaseVersionsService(session=self.session, role=self.role)
        self.attachments = CaseAttachmentService(session=self.session, role=self.role)
        self.tags = CaseTagsService(session=self.session, role=self.role)
        self.dropdowns = CaseDropdownValuesService(session=self.session, role=self.role)
        self.agent_session_interactions = CaseAgentSessionInteractionService(
            session=self.session,
            role=self.role,
        )

    async def resolve_case_id(self, case_ref: str | uuid.UUID) -> uuid.UUID:
        """Resolve a case UUID or short ID (``CASE-0042`` or ``42``) to a case UUID.

        UUIDs are returned as-is without a database lookup.

        Raises:
            TracecatValidationError: If the reference is neither a UUID nor a short ID.
            TracecatNotFoundError: If no case in this workspace has the short ID.
        """
        if isinstance(case_ref, uuid.UUID):
            return case_ref
        (case_id,) = await self.resolve_case_ids([case_ref])
        return case_id

    async def resolve_case_ids(self, case_refs: Sequence[str]) -> list[uuid.UUID]:
        """Resolve UUIDs and short IDs to case UUIDs, keeping input order.

        UUIDs are returned as-is. All short IDs are resolved in one query.

        Raises:
            TracecatValidationError: If a reference is neither a UUID nor a short ID.
            TracecatNotFoundError: If any short ID matches no case in this workspace.
        """
        parsed = [_parse_case_ref(case_ref) for case_ref in case_refs]
        # Numbers above the column's range cannot match and would fail to bind.
        case_numbers = {
            ref for ref in parsed if isinstance(ref, int) and ref <= MAX_CASE_NUMBER
        }
        ids_by_number: dict[int, uuid.UUID] = {}
        if case_numbers:
            rows = await self.session.execute(
                select(Case.case_number, Case.id).where(
                    Case.workspace_id == self.workspace_id,
                    Case.case_number.in_(case_numbers),
                )
            )
            ids_by_number = dict(rows.tuples().all())
        missing = list(
            dict.fromkeys(
                case_ref
                for case_ref, ref in zip(case_refs, parsed, strict=True)
                if isinstance(ref, int) and ref not in ids_by_number
            )
        )
        if missing:
            noun = "Case" if len(missing) == 1 else "Cases"
            raise TracecatNotFoundError(f"{noun} {', '.join(missing)} not found")
        return [
            ref if isinstance(ref, uuid.UUID) else ids_by_number[ref] for ref in parsed
        ]

    @require_scope("case:read")
    async def aggregate_cases(
        self, request: CaseAggregateRequest
    ) -> CaseAggregateResponse:
        """Filter, group, and aggregate workspace cases in PostgreSQL."""
        resolver = await self._search_service().prepare_resolver(
            (request.filters,),
            case_addons_enabled=(
                await self.has_entitlement(Entitlement.CASE_ADDONS)
                if referenced_dropdown_refs(request)
                else False
            ),
            extra_fields=[group.field for group in request.group_by]
            + [agg.field for agg in request.aggs if agg.field is not None],
        )
        statement = (
            sa.select(sa.literal(1))
            .select_from(Case)
            .where(Case.workspace_id == self.workspace_id)
        )
        if request.filters is not None:
            statement = statement.where(compile_filter(request.filters, resolver))

        requested_fields = dict.fromkeys(group.field for group in request.group_by)
        requested_fields.update(
            dict.fromkeys(agg.field for agg in request.aggs if agg.field is not None)
        )
        resolved_fields: dict[str, ResolvedAggregationField] = {}
        joined: set[str] = set()
        for field in requested_fields:
            resolved = resolver.resolve_aggregation(field)
            if resolved is None:
                raise TracecatValidationError(f"Unknown aggregation field {field!r}")
            resolved_fields[field] = resolved.field
            if (join := resolved.join) is not None and join.key not in joined:
                statement = statement.join(
                    join.target, join.onclause, isouter=join.is_outer
                )
                joined.add(join.key)

        statement = compile_aggregation(
            statement,
            request,
            resolved_fields,
            limit=request.limit,
            entity_id=Case.id,
            # All joins are represented by resolved_fields, including tags'
            # multi-valued marker. Filters only add correlated EXISTS queries.
            base_has_multi_valued_join=False,
        )
        transaction = (
            self.session.begin_nested()
            if self.session.in_transaction()
            else self.session.begin()
        )
        async with transaction:
            async with query_execution_context(self.session):
                result = await self.session.execute(statement)
            rows = result.mappings().all()

        return CaseAggregateResponse(
            groups=[dict(row) for row in rows[: request.limit]],
            truncated=len(rows) > request.limit,
        )

    async def get_task_counts(
        self, case_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Get task counts (completed/total) for cases."""
        return await self._search_service().get_task_counts(case_ids)

    def _search_service(self) -> CaseSearchService:
        return CaseSearchService(
            self.session, self.role, fields=self.fields, hierarchy=self.hierarchy
        )

    @require_scope("case:read")
    async def list_filter_fields(self) -> CaseFilterMetadata:
        """Describe searchable workspace fields using the executing resolver."""
        dropdown_refs: list[str] = []
        if await self.has_entitlement(Entitlement.CASE_ADDONS):
            dropdown_refs = list(
                await self.session.scalars(
                    select(CaseDropdownDefinition.ref)
                    .where(CaseDropdownDefinition.workspace_id == self.workspace_id)
                    .order_by(
                        CaseDropdownDefinition.position,
                        CaseDropdownDefinition.surrogate_id,
                    )
                )
            )
        return case_filter_metadata(
            self.workspace_id, await self.fields.get_field_schema(), dropdown_refs
        )

    @require_scope("case:read")
    async def query_cases(
        self, request: CaseSearchRequest
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """Execute the canonical validated search contract.

        A ``view_id`` runs that saved view: its criteria and sort replace the
        request's, and the request's ``filters`` narrow it further.
        """
        request = await CaseViewsService(self.session, self.role).apply_to_query(
            request
        )
        return await self._search_service().query_cases(
            request,
            case_addons_enabled=await self.has_entitlement(Entitlement.CASE_ADDONS),
        )

    @require_scope("case:read")
    async def query_case_aggregates(self, query: CaseQuery) -> CaseSearchAggregateRead:
        """Count the same authorized population as canonical search."""
        query = await CaseViewsService(self.session, self.role).apply_to_query(query)
        return await self._search_service().query_aggregates(
            query,
            case_addons_enabled=await self.has_entitlement(Entitlement.CASE_ADDONS),
        )

    @require_scope("case:read")
    async def search_cases(
        self,
        params: CursorPaginationParams,
        search_term: str | None = None,
        short_id: str | None = None,
        status: CaseStatus | Sequence[CaseStatus] | None = None,
        priority: CasePriority | Sequence[CasePriority] | None = None,
        severity: CaseSeverity | Sequence[CaseSeverity] | None = None,
        assignee_ids: Sequence[uuid.UUID] | None = None,
        include_unassigned: bool = False,
        tag_ids: list[uuid.UUID] | None = None,
        dropdown_filters: dict[str, list[str]] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        updated_before: datetime | None = None,
        updated_after: datetime | None = None,
        order_by: CaseSearchOrder | None = None,
        sort: Literal["asc", "desc"] | None = None,
        parent_id: uuid.UUID | None = None,
        hierarchy: CaseHierarchyFilter = "all",
        include_durations: bool = False,
        include_payload: bool = False,
        linked_row: tuple[uuid.UUID, uuid.UUID] | None = None,
        exclude_case_id: uuid.UUID | None = None,
        case_id: uuid.UUID | None = None,
        promote_exact_match: bool = False,
        match_none: bool = False,
        include_count: bool = True,
        payload_fields: Sequence[str] | None = None,
        payload_paths: Sequence[Sequence[str]] | None = None,
        include_rows: bool = False,
        field_ids: list[str] | None = None,
        filters: Filter | None = None,
        *,
        search_mode: SearchMode | None = None,
        search_columns: list[Literal["summary", "description"]] | None = None,
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """Adapt shipped search arguments to the canonical query executor."""
        executor = self._search_service()
        translated = legacy_case_filters(
            status=status,
            priority=priority,
            severity=severity,
            assignee_ids=assignee_ids,
            include_unassigned=include_unassigned,
            tag_refs=await executor.legacy_tag_refs(tag_ids),
            dropdown_filters=dropdown_filters,
            start_time=start_time,
            end_time=end_time,
            updated_before=updated_before,
            updated_after=updated_after,
        )
        request = CaseSearchRequest(
            limit=params.limit,
            cursor=params.cursor,
            reverse=params.reverse,
            search_term=search_term,
            search_mode=search_mode,
            search_columns=search_columns,
            short_id=short_id,
            case_id=case_id,
            parent_id=parent_id,
            hierarchy=hierarchy,
            filters=filters,
            order_by=order_by,
            sort=sort,
            include_rows=include_rows,
            field_ids=field_ids,
            include_durations=include_durations,
            include_payload=include_payload,
            payload_fields=list(payload_fields) if payload_fields is not None else None,
            payload_paths=[list(path) for path in payload_paths]
            if payload_paths is not None
            else None,
            include_count=include_count,
            promote_exact_match=promote_exact_match,
            match_none=match_none,
        )
        return await executor.query_cases(
            request,
            case_addons_enabled=await self.has_entitlement(Entitlement.CASE_ADDONS),
            legacy_filters=translated,
            linked_row=linked_row,
            exclude_case_id=exclude_case_id,
        )

    @require_scope("case:read")
    async def get_search_case_aggregates(
        self,
        *,
        search_term: str | None = None,
        search_mode: SearchMode | None = None,
        search_columns: list[Literal["summary", "description"]] | None = None,
        short_id: str | None = None,
        case_id: uuid.UUID | None = None,
        filters: Filter | None = None,
        status: CaseStatus | Sequence[CaseStatus] | None = None,
        priority: CasePriority | Sequence[CasePriority] | None = None,
        severity: CaseSeverity | Sequence[CaseSeverity] | None = None,
        assignee_ids: Sequence[uuid.UUID] | None = None,
        include_unassigned: bool = False,
        tag_ids: list[uuid.UUID] | None = None,
        dropdown_filters: dict[str, list[str]] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        updated_before: datetime | None = None,
        updated_after: datetime | None = None,
        parent_id: uuid.UUID | None = None,
        hierarchy: CaseHierarchyFilter = "all",
    ) -> CaseSearchAggregateRead:
        """Adapt legacy status counts to the canonical matching path."""
        executor = self._search_service()
        translated = legacy_case_filters(
            status=status,
            priority=priority,
            severity=severity,
            assignee_ids=assignee_ids,
            include_unassigned=include_unassigned,
            tag_refs=await executor.legacy_tag_refs(tag_ids),
            dropdown_filters=dropdown_filters,
            start_time=start_time,
            end_time=end_time,
            updated_before=updated_before,
            updated_after=updated_after,
        )
        return await executor.query_aggregates(
            CaseQuery(
                search_term=search_term,
                search_mode=search_mode,
                search_columns=search_columns,
                parent_id=parent_id,
                hierarchy=hierarchy,
                short_id=short_id,
                case_id=case_id,
                filters=filters,
            ),
            case_addons_enabled=await self.has_entitlement(Entitlement.CASE_ADDONS),
            legacy_filters=translated,
        )

    async def list_cases(
        self,
        limit: int,
        cursor: str | None = None,
        reverse: bool = False,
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
        | None = None,
        sort: Literal["asc", "desc"] | None = None,
        include_durations: bool = False,
        include_payload: bool = False,
        hierarchy: CaseHierarchyFilter = "all",
        include_count: bool = True,
        payload_fields: Sequence[str] | None = None,
        payload_paths: Sequence[Sequence[str]] | None = None,
        include_rows: bool = False,
        field_ids: list[str] | None = None,
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """List cases, including the legacy exact count unless opted out."""
        return await self.search_cases(
            params=CursorPaginationParams(limit=limit, cursor=cursor, reverse=reverse),
            order_by=order_by,
            sort=sort,
            include_durations=include_durations,
            include_payload=include_payload,
            hierarchy=hierarchy,
            include_count=include_count,
            payload_fields=payload_fields,
            payload_paths=payload_paths,
            include_rows=include_rows,
            field_ids=field_ids,
        )

    async def get_case(
        self,
        case_id: uuid.UUID,
        *,
        track_view: bool = False,
        for_update: bool = False,
    ) -> Case | None:
        """Get a case with its associated custom fields.

        Args:
            case_id: UUID of the case to retrieve
            track_view: Whether to record a view event
            for_update: Whether to acquire a row-level exclusive lock (SELECT FOR UPDATE).
                Use this when the caller intends to modify the case, to prevent
                concurrent updates from racing and causing database errors.

        Returns:
            Tuple containing the case and its fields (or None if no fields exist)

        Raises:
            TracecatNotFoundError: If the case doesn't exist
        """
        statement = (
            select(Case)
            .where(
                Case.workspace_id == self.workspace_id,
                Case.id == case_id,
            )
            .options(selectinload(Case.tags))
        )
        if for_update:
            statement = statement.with_for_update()

        result = await self.session.execute(statement)
        case = result.scalars().first()

        if case and track_view:
            try:
                await self.events.create_case_viewed_event(case)
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                self.logger.exception(
                    "Failed to record case viewed event",
                    case_id=case_id,
                    user_id=self.role.user_id,
                )

        return case

    async def case_exists(self, case_id: uuid.UUID) -> bool:
        """Return whether a case exists without loading its relationships."""
        statement = select(Case.id).where(
            Case.workspace_id == self.workspace_id,
            Case.id == case_id,
        )
        return (await self.session.execute(statement)).scalar_one_or_none() is not None

    async def _assign_next_case_number(self, case: Case) -> None:
        """Assign the next gapless number at the end of case creation."""
        next_case_number = await self.session.scalar(
            sa.update(Workspace)
            .where(Workspace.id == self.workspace_id)
            .values(last_case_number=Workspace.last_case_number + 1)
            .returning(Workspace.last_case_number)
        )
        if next_case_number is None:
            raise TracecatNotFoundError("Workspace not found")
        case.case_number = next_case_number
        await self.session.flush()

    @require_scope("case:create")
    @audit_log(resource_type="case", action="create")
    async def create_case(
        self,
        params: CaseCreate,
        *,
        tags: Sequence[str] = (),
        create_missing_tags: bool = False,
    ) -> Case:
        """Create a case, its tags, and its ``CASE_CREATED`` event in one commit.

        If ``params.assignee_id`` cannot be assigned in this workspace, logs a
        warning and creates the case unassigned instead of failing creation.

        Args:
            params: The case to create.
            tags: Tag IDs, refs, or names to add to the case. They commit with the
                case, so case triggers dispatched for ``CASE_CREATED`` always see
                them.
            create_missing_tags: Create tags that don't exist instead of failing.

        Raises:
            NoResultFound: If a tag doesn't exist and ``create_missing_tags`` is
                false. No case is created.
        """
        try:
            await ensure_payload_allowed(
                self.session, self.workspace_id, params.payload
            )
            assignee_id = params.assignee_id
            if assignee_id is not None:
                try:
                    await _validate_case_assignee(
                        self.session, assignee_id, workspace_id=self.workspace_id
                    )
                except TracecatValidationError:
                    self.logger.warning(
                        "Requested case assignee cannot be assigned in workspace; "
                        "creating case unassigned",
                        requested_assignee_id=str(assignee_id),
                        workspace_id=str(self.workspace_id),
                    )
                    assignee_id = None
            # Ensure the workspace-scoped `case_fields` schema/table exists before we
            # take locks on the `case` table (e.g. via INSERT/UPDATE). This avoids
            # deadlocks under concurrency when schema initialization requires a
            # ShareRowExclusiveLock on the referenced `case` table.
            await self.fields._ensure_schema_ready()

            # Resolve tags before writing the case so an unknown tag fails fast.
            resolved_tags = await self.tags.resolve_tags(
                tags, create_if_missing=create_missing_tags
            )

            parent = (
                await self.hierarchy.lock_parent_for_new_sub_case(params.parent_id)
                if params.parent_id is not None
                else None
            )

            now = datetime.now(UTC)
            case = Case(
                workspace_id=self.workspace_id,
                # The trigger recognizes zero as a transaction-local sentinel. The
                # real number is allocated after all potentially slow related writes.
                case_number=PENDING_CASE_NUMBER,
                summary=params.summary,
                description=params.description,
                priority=params.priority,
                severity=params.severity,
                verdict=params.verdict,
                status=params.status,
                assignee_id=assignee_id,
                payload=params.payload,
                parent_id=parent.id if parent is not None else None,
                created_at=now,
                updated_at=now,
            )

            self.session.add(case)
            # Generate the case ID without locking the workspace counter.
            await self.session.flush()

            await self.versions.create_initial_versions(
                case_id=case.id,
                summary=case.summary,
                description=case.description,
            )

            # Always create the fields row to ensure defaults are applied
            # Pass empty dict if no fields provided to trigger default value application
            await self.fields.upsert_field_values(case, params.fields or {})

            # The case as it is now, before its tags, dropdowns and number:
            # tags and dropdowns follow as their own events, so each change
            # line stays true on its own.
            snapshot = (await self._snapshots([case], numbered=False))[case.id]
            await self.events.create_event(
                case=case,
                event=CreatedEvent(snapshot=snapshot),
                # A line per value the creator set, so a later change to one
                # finds the line it supersedes.
                extra_lines=created_lines(snapshot, (params.fields or {}).keys()),
            )

            for tag in resolved_tags:
                await self.tags.link_tag(case, tag)

            if params.dropdown_values is not None:
                # Write paths use `dropdown_values` because they persist per-case
                # selections (definition_id -> option_id) on the case record.
                await self.dropdowns.apply_values(
                    case.id,
                    params.dropdown_values,
                    commit=False,
                    record_agent_interaction=False,
                )

            # Flush all related writes before entering the gapless counter's short
            # critical section. The counter update and case-number assignment remain
            # in this transaction, so a failed commit rolls both back together.
            await self.session.flush()
            await self._assign_next_case_number(case)

            if parent is not None:
                await self.hierarchy.record_parent_events([(case, None)], parent)

            await self.agent_session_interactions.record_from_context(
                case_id=case.id,
                operation=CaseAgentSessionInteractionOperation.CREATE,
            )
            await enqueue_triage(
                self.session, self.role, case.id, TriageTrigger.CASE_CREATED
            )

            # Commit once to persist case, fields, tags, and events atomically
            await self.session.commit()
            # Make sure to refresh the case to get the fields relationship loaded
            await self.session.refresh(case)
            return case
        except Exception:
            await self.session.rollback()
            raise

    async def _missing_closure_fields(
        self, case: Case, pending_fields: dict[str, Any] | None
    ) -> list[str]:
        """Return the empty required-on-closure fields."""
        field_schema = await self.fields.get_field_schema()
        required_field_names = [
            name
            for name, meta in field_schema.items()
            if meta.get("required_on_closure")
        ]
        if not required_field_names:
            return []
        current_fields = await self.fields.get_fields(case) or {}
        merged_fields = {**current_fields, **(pending_fields or {})}
        return [
            name
            for name in required_field_names
            if _is_field_value_empty(merged_fields.get(name))
        ]

    async def _validate_closure_requirements(
        self,
        case: Case,
        *,
        required_properties: Sequence[CaseClosureProperty],
        effective_verdict: CaseVerdict | None,
        pending_fields: dict[str, Any] | None,
        pending_dropdown_values: list[dict[str, Any]] | None,
    ) -> None:
        """Validate that all values required on closure are non-empty.

        Checks the merged state of current values + pending updates. Only runs
        when the CASE_ADDONS entitlement is active.

        Args:
            case: The case being updated.
            required_properties: Built-in properties required by the workspace.
            effective_verdict: The verdict after applying the pending update.
            pending_fields: Field values from the update request (merged on top of current).
            pending_dropdown_values: Dropdown values from the update request.

        Raises:
            TracecatValidationError: If any required value is empty.
        """
        if not await self.has_entitlement(Entitlement.CASE_ADDONS):
            return

        missing_properties: list[CaseClosureProperty] = []
        if (
            CaseClosureProperty.VERDICT in required_properties
            and effective_verdict is None
        ):
            missing_properties.append(CaseClosureProperty.VERDICT)
        missing_fields = await self._missing_closure_fields(case, pending_fields)
        missing_dropdowns: list[str] = []

        # --- Dropdown definitions ---
        stmt = select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == self.workspace_id,
            CaseDropdownDefinition.required_on_closure.is_(True),
        )
        result = await self.session.execute(stmt)
        required_defs = result.scalars().all()

        if required_defs:
            # Build map of current dropdown values for this case
            current_dropdown_map: dict[uuid.UUID, uuid.UUID | None] = {
                dv.definition_id: dv.option_id for dv in case.dropdown_values
            }
            # Overlay pending dropdown values
            if pending_dropdown_values:
                for pdv in pending_dropdown_values:
                    validated = CaseDropdownValueInput.model_validate(pdv)
                    def_id = validated.definition_id
                    if def_id is None:
                        # Resolve by ref
                        for rd in required_defs:
                            if rd.ref == validated.definition_ref:
                                def_id = rd.id
                                break
                    if def_id is not None:
                        option_id = validated.option_id
                        if option_id is None and validated.option_ref is not None:
                            option_id = await self.session.scalar(
                                select(CaseDropdownOption.id).where(
                                    CaseDropdownOption.definition_id == def_id,
                                    CaseDropdownOption.ref == validated.option_ref,
                                )
                            )
                        current_dropdown_map[def_id] = option_id

            for defn in required_defs:
                if not current_dropdown_map.get(defn.id):
                    missing_dropdowns.append(defn.name)

        if missing_fields or missing_dropdowns or missing_properties:
            detail = ClosureRequirementsDetail(
                missing_fields=missing_fields,
                missing_dropdowns=missing_dropdowns,
                missing_properties=missing_properties,
            ).model_dump_json()
            raise TracecatValidationError(detail)

    @require_scope("case:update")
    @audit_log(resource_type="case", action="update")
    async def update_case(
        self,
        case: Case,
        params: CaseUpdate,
        *,
        force_version_fields: frozenset[CaseVersionField] = frozenset(),
        restored_from_version_id: uuid.UUID | None = None,
    ) -> Case:
        """Update a case and optionally its custom fields.

        Args:
            case: The case object to update
            params: Optional case update parameters
            force_version_fields: Versioned fields that must append even when the
                restored content equals the mutable head.
            restored_from_version_id: The version a restore copies, recorded on
                the event of each field in ``force_version_fields``.

        Returns:
            Updated case with fields

        Raises:
            TracecatNotFoundError: If the case has no fields when trying to update fields
        """

        try:
            if {"summary", "description", "fields"} & params.model_fields_set:
                # Versioned text edits take turns here. Custom fields live in
                # their own row, so writing them doesn't touch the case; the
                # lock makes a field edit and a case delete take turns, so the
                # delete's snapshot has the committed values.
                await self.versions.lock_case(case.id)
                # Another update may have committed while this waited: reread
                # the case, so each event's old values are the committed ones.
                # Columns only, so no relationship has to load again.
                await self.session.refresh(case, attribute_names=_CASE_COLUMNS)
            await self._apply_case_update(
                case,
                params,
                force_version_fields=force_version_fields,
                restored_from_version_id=restored_from_version_id,
            )
            await self.agent_session_interactions.record_from_context(
                case_id=case.id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )
            # Commit once to persist all updates and emitted events atomically
            await self.session.commit()
            await self.session.refresh(case)
            return case
        except Exception:
            await self.session.rollback()
            raise

    @require_scope("case:update")
    async def restore_version(
        self,
        *,
        case_id: uuid.UUID,
        version_id: uuid.UUID,
    ) -> CaseVersionRestoreRead:
        """Restore one scoped field version through the normal update transaction."""
        case = (await self._lock_cases([case_id])).get(case_id)
        if case is None:
            raise TracecatNotFoundError(f"Case '{case_id}' not found")

        version = await self.versions.get_version(
            case_id=case_id,
            version_id=version_id,
        )
        if version is None:
            raise TracecatNotFoundError(
                f"Case version '{version_id}' not found for case '{case_id}'"
            )

        params = CaseUpdate.model_validate({version.field.value: version.content})
        await self.update_case(
            case,
            params,
            force_version_fields=frozenset({version.field}),
            restored_from_version_id=version.id,
        )
        return CaseVersionRestoreRead(
            case_id=case_id,
            restored_from_version_id=version.id,
            field=version.field,
        )

    async def _apply_case_update(
        self,
        case: Case,
        params: CaseUpdate,
        *,
        force_version_fields: frozenset[CaseVersionField] = frozenset(),
        restored_from_version_id: uuid.UUID | None = None,
    ) -> None:
        """Apply a case update without committing the active transaction."""
        # Update case parameters if provided
        set_fields = params.model_dump(exclude_unset=True)
        dropdown_values = set_fields.pop("dropdown_values", None)
        if (new_assignee_id := set_fields.get("assignee_id")) != case.assignee_id:
            await _validate_case_assignee(
                self.session, new_assignee_id, workspace_id=self.workspace_id
            )

        # Validate closure requirements before any mutations
        closure_settings: WorkspaceSettings = {}
        if (peek_status := set_fields.get("status")) and peek_status != case.status:
            if peek_status in (CaseStatus.CLOSED, CaseStatus.RESOLVED):
                closure_settings = (
                    await self.session.scalar(
                        select(Workspace.settings).where(
                            Workspace.id == self.workspace_id
                        )
                    )
                    or {}
                )
                await self._validate_closure_requirements(
                    case,
                    required_properties=closure_settings.get(
                        "case_closure_required_properties"
                    )
                    or (),
                    effective_verdict=params.verdict
                    if "verdict" in set_fields
                    else case.verdict,
                    pending_fields=set_fields.get("fields"),
                    pending_dropdown_values=dropdown_values,
                )

        # Check for status changes
        closed_status: CaseStatus | None = None
        if new_status := set_fields.pop("status", None):
            old_status = case.status
            if old_status != new_status:
                case.status = new_status
                if new_status in (CaseStatus.CLOSED, CaseStatus.RESOLVED):
                    closed_status = new_status
                # Record status change with detailed information about previous and new status
                if new_status == CaseStatus.CLOSED:
                    event = ClosedEvent(old=old_status, new=new_status)
                elif old_status == CaseStatus.CLOSED:
                    event = ReopenedEvent(old=old_status, new=new_status)
                else:
                    event = StatusChangedEvent(old=old_status, new=new_status)
                await self.events.create_event(case=case, event=event)

        # Check for priority changes
        if new_priority := set_fields.pop("priority", None):
            old_priority = case.priority
            if old_priority != new_priority:
                case.priority = new_priority
                # Record priority change with detailed information
                await self.events.create_event(
                    case=case,
                    event=PriorityChangedEvent(old=old_priority, new=new_priority),
                )

        # Check for severity changes
        if new_severity := set_fields.pop("severity", None):
            old_severity = case.severity
            if old_severity != new_severity:
                case.severity = new_severity
                # Record severity change with detailed information
                await self.events.create_event(
                    case=case,
                    event=SeverityChangedEvent(old=old_severity, new=new_severity),
                )

        # Verdict is nullable, so an explicit null clears it.
        if "verdict" in set_fields:
            new_verdict = set_fields.pop("verdict")
            old_verdict = case.verdict
            if old_verdict != new_verdict:
                case.verdict = new_verdict
                await self.events.create_event(
                    case=case,
                    event=VerdictChangedEvent(old=old_verdict, new=new_verdict),
                )

        if fields := set_fields.pop("fields", None):
            # If fields was set, we need to update the fields row
            # It must be a dictionary because we validated it in the model
            if not isinstance(fields, dict):
                raise ValueError("Fields must be a dict")

            normalized_fields = await self.fields.normalize_field_values(fields)
            # Get existing fields for diff calculation
            existing_fields = await self.fields.get_fields(case) or {}

            # Upsert the field values (handles both create and update)
            await self.fields.upsert_field_values(case, normalized_fields)

            # Calculate diffs for event
            diffs = []
            for field, value in normalized_fields.items():
                old_value = existing_fields.get(field)
                if not json_equal(old_value, value):
                    diffs.append(FieldDiff(field=field, old=old_value, new=value))
            if diffs:
                await self.events.create_event(
                    case=case,
                    event=FieldsChangedEvent(changes=diffs),
                )

        if dropdown_values is not None:
            # Update paths keep the same persisted payload shape as create:
            # `dropdown_values` contains concrete selections to set/clear.
            normalized_dropdown_values = [
                CaseDropdownValueInput.model_validate(value)
                for value in dropdown_values
            ]
            await self.dropdowns.apply_values(
                case,
                normalized_dropdown_values,
                commit=False,
            )

        # Handle the rest of the field updates
        events: list[CaseEventVariant] = []
        for key, value in set_fields.items():
            old = getattr(case, key, None)
            setattr(case, key, value)
            version_field = (
                CaseVersionField(key) if key in {"summary", "description"} else None
            )
            version_forced = version_field in force_version_fields
            version_id: uuid.UUID | None = None
            if version_field is not None and (old != value or version_forced):
                version = await self.versions.append_version(
                    case_id=case.id,
                    field=version_field,
                    content=value,
                )
                version_id = version.id
            restored_from = restored_from_version_id if version_forced else None

            if key == "assignee_id":
                # Only record event if the assignee actually changed
                if old != value:
                    events.append(AssigneeChangedEvent(old=old, new=value))
            elif key == "summary":
                if old != value or version_forced:
                    events.append(
                        UpdatedEvent(
                            field="summary",
                            old=old,
                            new=value,
                            version_id=version_id,
                            restored_from_version_id=restored_from,
                        )
                    )
            elif key == "description":
                if old != value or version_forced:
                    events.append(
                        DescriptionChangedEvent(
                            old=old,
                            new=value,
                            version_id=version_id,
                            restored_from_version_id=restored_from,
                        )
                    )
            elif key == "payload":
                # Only record event if payload actually changed
                if not json_equal(old, value):
                    # The ORM compares with ==, which takes 1 and true as equal.
                    flag_modified(case, "payload")
                    events.append(_payload_changed_event(old, value))
                    await enqueue_triage(
                        self.session,
                        self.role,
                        case.id,
                        TriageTrigger.PAYLOAD_CHANGED,
                    )

        # If there are any remaining changed fields, record a general update activity
        for event in events:
            await self.events.create_event(case=case, event=event)

        if closed_status is not None and case.parent_id is None:
            await self._close_sub_cases_with_parent(
                case, closed_status, closure_settings
            )

    async def _close_sub_cases_with_parent(
        self, parent: Case, status: CaseStatus, settings: WorkspaceSettings
    ) -> None:
        """Close a parent's open sub-cases with the parent's closing status.

        Empty required-on-closure values on each sub-case are
        filled from the parent, so sub-cases carry the parent's resolution.
        Runs in the caller's transaction; skipped when the workspace setting
        ``close_sub_cases_with_parent`` is false.
        """
        if settings.get("close_sub_cases_with_parent") is False:
            return
        sub_cases = await self.hierarchy.lock_open_sub_cases(parent.id)
        if not sub_cases:
            return

        events: list[tuple[Case, CaseEventVariant]] = []
        # Closure requirements are an Enterprise feature, so only entitled
        # orgs copy the parent's required values into its sub-cases.
        if await self.has_entitlement(Entitlement.CASE_ADDONS):
            events.extend(await self._fill_sub_case_closure_fields(parent, sub_cases))
            events.extend(
                await self._fill_sub_case_closure_dropdowns(parent, sub_cases)
            )
            requires_verdict = CaseClosureProperty.VERDICT in (
                settings.get("case_closure_required_properties") or ()
            )
            for sub_case in sub_cases:
                missing_properties: list[CaseClosureProperty] = []
                if requires_verdict and sub_case.verdict is None:
                    if parent.verdict is None:
                        missing_properties.append(CaseClosureProperty.VERDICT)
                    else:
                        sub_case.verdict = parent.verdict
                        events.append(
                            (
                                sub_case,
                                VerdictChangedEvent(old=None, new=parent.verdict),
                            )
                        )
                if missing_properties:
                    raise TracecatValidationError(
                        SubCaseClosureRequirementsDetail(
                            case_id=str(sub_case.id),
                            case_short_id=sub_case.short_id,
                            missing_fields=[],
                            missing_properties=missing_properties,
                        ).model_dump_json()
                    )
        for sub_case in sub_cases:
            old_status = sub_case.status
            sub_case.status = status
            event: CaseEventVariant = (
                ClosedEvent(old=old_status, new=status)
                if status == CaseStatus.CLOSED
                else StatusChangedEvent(old=old_status, new=status)
            )
            events.append((sub_case, event))
        await self.events.create_events(events)

    async def _fill_sub_case_closure_fields(
        self, parent: Case, sub_cases: Sequence[Case]
    ) -> list[tuple[Case, CaseEventVariant]]:
        """Copy the parent's required-on-closure field values into empty sub-case fields."""
        field_schema = await self.fields.get_field_schema()
        required = [
            name
            for name, meta in field_schema.items()
            if meta.get("required_on_closure")
        ]
        if not required:
            return []
        parent_fields = await self.fields.get_fields(parent) or {}
        source = {
            name: parent_fields[name]
            for name in required
            if not _is_field_value_empty(parent_fields.get(name))
        }
        if not source:
            return []
        current = await self.fields.batch_get_fields(
            [sub_case.id for sub_case in sub_cases], list(source)
        )
        events: list[tuple[Case, CaseEventVariant]] = []
        for sub_case in sub_cases:
            values = current.get(sub_case.id, {})
            missing = {
                name: value
                for name, value in source.items()
                if _is_field_value_empty(values.get(name))
            }
            if not missing:
                continue
            await self.fields.upsert_field_values(sub_case, missing)
            diffs = [
                FieldDiff(field=name, old=values.get(name), new=value)
                for name, value in missing.items()
            ]
            events.append((sub_case, FieldsChangedEvent(changes=diffs)))
        return events

    async def _fill_sub_case_closure_dropdowns(
        self, parent: Case, sub_cases: Sequence[Case]
    ) -> list[tuple[Case, CaseEventVariant]]:
        """Copy the parent's required-on-closure dropdown selections into unset sub-case dropdowns."""
        result = await self.session.execute(
            select(
                CaseDropdownDefinition.id,
                CaseDropdownDefinition.ref,
                CaseDropdownDefinition.name,
                CaseDropdownOption.id,
                CaseDropdownOption.label,
            )
            .join(
                CaseDropdownValue,
                CaseDropdownValue.definition_id == CaseDropdownDefinition.id,
            )
            .join(
                CaseDropdownOption,
                CaseDropdownOption.id == CaseDropdownValue.option_id,
            )
            .where(
                CaseDropdownDefinition.workspace_id == self.workspace_id,
                CaseDropdownDefinition.required_on_closure.is_(True),
                CaseDropdownValue.case_id == parent.id,
            )
        )
        parent_values = result.tuples().all()
        if not parent_values:
            return []

        sub_cases_by_id = {sub_case.id: sub_case for sub_case in sub_cases}
        definitions = {row[0]: row for row in parent_values}
        rows = [
            {
                "id": uuid.uuid4(),
                "case_id": case_id,
                "definition_id": definition_id,
                "option_id": option_id,
            }
            for case_id in sub_cases_by_id
            for definition_id, _, _, option_id, _ in parent_values
        ]
        written: list[tuple[uuid.UUID, uuid.UUID]] = []
        # Keep each statement well under the PostgreSQL bind parameter limit.
        for chunk in itertools.batched(rows, 1000):
            stmt = insert(CaseDropdownValue).values(list(chunk))
            stmt = stmt.on_conflict_do_update(
                constraint="uq_case_dropdown_value_case_definition",
                set_={"option_id": stmt.excluded.option_id},
                where=CaseDropdownValue.option_id.is_(None),
            ).returning(CaseDropdownValue.case_id, CaseDropdownValue.definition_id)
            written.extend((await self.session.execute(stmt)).tuples().all())

        events: list[tuple[Case, CaseEventVariant]] = []
        for case_id, definition_id in written:
            _, ref, name, option_id, label = definitions[definition_id]
            events.append(
                (
                    sub_cases_by_id[case_id],
                    DropdownValueChangedEvent(
                        definition_id=str(definition_id),
                        definition_ref=ref,
                        definition_name=name,
                        new_option_id=str(option_id),
                        new_option_label=label,
                    ),
                )
            )
        return events

    async def _audit_batch_event(
        self,
        *,
        action: Literal["update", "delete"],
        status: AuditEventStatus,
        data: dict[str, Any],
    ) -> None:
        """Emit a batch audit event without allowing audit failures to fail the batch."""
        try:
            async with AuditService.with_session(role=self.role) as service:
                await service.create_event(
                    resource_type="case",
                    action=action,
                    resource_id=None,
                    status=status,
                    data=data,
                )
        except Exception as exc:
            self.logger.warning(
                "Batch case audit log failed",
                action=action,
                status=status,
                error=str(exc),
            )

    async def _lock_cases(
        self,
        case_ids: list[uuid.UUID],
        *,
        load_dropdown_values: bool = False,
        key_share: bool = False,
    ) -> dict[uuid.UUID, Case]:
        """Lock and return workspace-scoped cases in deterministic ID order.

        Relationship loading is suppressed so a 1000-case batch does not
        materialize unrelated collections; `load_dropdown_values` opts into the
        one relationship closure validation reads.
        """
        options: list[ExecutableOption] = [raiseload("*")]
        if load_dropdown_values:
            options.append(selectinload(Case.dropdown_values))
        statement = (
            select(Case)
            .options(*options)
            .where(
                Case.workspace_id == self.workspace_id,
                Case.id.in_(sorted(case_ids)),
            )
            .order_by(Case.id)
            .with_for_update(key_share=key_share)
        )
        result = await self.session.execute(statement)
        return {case.id: case for case in result.scalars().all()}

    async def _run_case_batch(
        self,
        *,
        action: Literal["update", "delete"],
        case_ids: list[uuid.UUID],
        process: Callable[
            [list[uuid.UUID], dict[uuid.UUID, Case]],
            Awaitable[list[CaseBatchItemResult]],
        ],
        audit_extra: dict[str, Any] | None = None,
        extra_lock_ids: Sequence[uuid.UUID] = (),
        key_share: bool = False,
        load_dropdown_values: bool = False,
    ) -> CaseBatchResponse:
        """Run a batch case operation with shared auditing, locking, and commit.

        The cases and any ``extra_lock_ids`` are locked together in ID order so
        concurrent batches serialize without deadlocking. ``process`` runs with
        after-commit work deferred, so case triggers fire only once the whole
        batch commits.
        """
        case_ids = list(dict.fromkeys(case_ids))
        audit_data: dict[str, Any] = {
            "is_batch": True,
            **(audit_extra or {}),
            "case_ids": [str(case_id) for case_id in case_ids],
            "case_count": len(case_ids),
        }
        await self._audit_batch_event(
            action=action, status=AuditEventStatus.ATTEMPT, data=audit_data
        )
        try:
            await self.session.execute(
                sa.text(f"SET LOCAL lock_timeout = '{CASE_BATCH_LOCK_TIMEOUT}'")
            )
            try:
                locked = await self._lock_cases(
                    [*case_ids, *extra_lock_ids],
                    load_dropdown_values=load_dropdown_values,
                    key_share=key_share,
                )
            except DBAPIError as exc:
                if (
                    getattr(exc.orig, "sqlstate", None)
                    == CASE_BATCH_LOCK_NOT_AVAILABLE_SQLSTATE
                ):
                    raise TracecatConflictError(
                        f"Timed out waiting to lock cases for batch {action}"
                    ) from exc
                raise
            queue = AfterCommitQueue.of(self.session)
            with queue.checkpointed():
                with queue.deferred():
                    results = await process(case_ids, locked)
                await self.session.commit()
        except Exception:
            await self.session.rollback()
            await self._audit_batch_event(
                action=action,
                status=AuditEventStatus.FAILURE,
                data={
                    **audit_data,
                    "succeeded_count": 0,
                    "failed_count": len(case_ids),
                },
            )
            raise

        succeeded = sum(result.success for result in results)
        response = CaseBatchResponse(
            results=results, succeeded=succeeded, failed=len(results) - succeeded
        )
        await self._audit_batch_event(
            action=action,
            status=AuditEventStatus.SUCCESS
            if response.succeeded
            else AuditEventStatus.FAILURE,
            data={
                **audit_data,
                "succeeded_count": response.succeeded,
                "failed_count": response.failed,
            },
        )
        return response

    async def _apply_to_each_case(
        self,
        case_ids: list[uuid.UUID],
        locked: dict[uuid.UUID, Case],
        apply: Callable[[Case], Awaitable[None]],
    ) -> list[CaseBatchItemResult]:
        """Apply ``apply`` to each locked case in its own savepoint.

        A failing case rolls back only its own changes and after-commit work.
        """
        queue = AfterCommitQueue.of(self.session)
        results: list[CaseBatchItemResult] = []
        for case_id in case_ids:
            if (case := locked.get(case_id)) is None:
                results.append(
                    CaseBatchItemResult(
                        case_id=case_id, success=False, error="Case not found"
                    )
                )
                continue
            error: str | None = None
            try:
                with queue.checkpointed():
                    async with self.session.begin_nested():
                        await apply(case)
            except (TracecatNotFoundError, TracecatValidationError, ValueError) as exc:
                error = str(exc)
            except DBAPIError:
                error = "Database operation failed"
            results.append(
                CaseBatchItemResult(case_id=case_id, success=error is None, error=error)
            )
        return results

    @require_scope("case:update")
    async def batch_update_cases(
        self, case_ids: list[uuid.UUID], params: CaseUpdate
    ) -> CaseBatchResponse:
        """Update multiple cases atomically with isolated per-case failures."""

        async def apply(case: Case) -> None:
            await self._apply_case_update(case, params)
            await self.agent_session_interactions.record_from_context(
                case_id=case.id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )

        async def process(
            ids: list[uuid.UUID], locked: dict[uuid.UUID, Case]
        ) -> list[CaseBatchItemResult]:
            return await self._apply_to_each_case(ids, locked, apply)

        return await self._run_case_batch(
            action="update",
            case_ids=case_ids,
            process=process,
            key_share=True,
            load_dropdown_values=params.status
            in (CaseStatus.CLOSED, CaseStatus.RESOLVED),
        )

    async def _change_parent(
        self, case_ids: list[uuid.UUID], parent_id: uuid.UUID | None
    ) -> CaseBatchResponse:
        async def process(
            ids: list[uuid.UUID], locked: dict[uuid.UUID, Case]
        ) -> list[CaseBatchItemResult]:
            results, changed, parent = await self.hierarchy.plan_parent_changes(
                ids, locked, parent_id
            )
            await self.hierarchy.apply_parent_changes(changed, parent)
            for case in changed:
                await self.agent_session_interactions.record_from_context(
                    case_id=case.id,
                    operation=CaseAgentSessionInteractionOperation.UPDATE,
                )
            return results

        audit_extra: dict[str, Any] = {
            "operation": "set_parent" if parent_id is not None else "clear_parent"
        }
        if parent_id is not None:
            audit_extra["parent_id"] = str(parent_id)
        return await self._run_case_batch(
            action="update",
            case_ids=case_ids,
            process=process,
            audit_extra=audit_extra,
            extra_lock_ids=[parent_id] if parent_id is not None else (),
            key_share=True,
        )

    @require_scope("case:update")
    async def batch_set_parent(
        self, case_ids: list[uuid.UUID], parent_id: uuid.UUID
    ) -> CaseBatchResponse:
        """Group cases as sub-cases of a top-level parent case.

        Sub-cases are one level deep: the parent must not be a sub-case, and a
        case that has its own sub-cases cannot be grouped. Cases already under
        another parent are moved.

        Raises:
            TracecatNotFoundError: If the parent case does not exist.
            TracecatValidationError: If the parent case is itself a sub-case.
            TracecatConflictError: If the cases cannot be locked in time.
        """
        return await self._change_parent(case_ids, parent_id)

    @require_scope("case:update")
    async def batch_clear_parent(self, case_ids: list[uuid.UUID]) -> CaseBatchResponse:
        """Remove cases from their parent case, returning them to the top level."""
        return await self._change_parent(case_ids, None)

    async def _snapshots(
        self, cases: Sequence[Case], *, numbered: bool = True
    ) -> dict[uuid.UUID, CaseSnapshot]:
        """The current state of each case, read in three queries for any number.

        Args:
            cases: The cases.
            numbered: Whether the cases have their case number yet; a case
                being created gets it at the end of its transaction.
        """
        case_ids = [case.id for case in cases]
        fields = await self.fields.batch_get_all_fields(case_ids)
        tags: dict[uuid.UUID, list[CaseSnapshotTag]] = {}
        tag_rows = await self.session.execute(
            select(CaseTagLink.case_id, CaseTag.id, CaseTag.ref)
            .join(CaseTag, CaseTag.id == CaseTagLink.tag_id)
            .where(CaseTagLink.case_id.in_(case_ids))
            .order_by(CaseTag.ref)
            # Shared locks make a tag or dropdown definition delete, which
            # locks these rows to record their removal, take turns with the
            # case delete: either it commits first and this read skips its
            # rows, or it waits and finds them gone with the case.
            .with_for_update(of=CaseTagLink, read=True)
        )
        for case_id, tag_id, ref in tag_rows.tuples():
            tags.setdefault(case_id, []).append(CaseSnapshotTag(id=tag_id, ref=ref))
        dropdowns: dict[uuid.UUID, dict[str, CaseSnapshotDropdown]] = {}
        dropdown_rows = await self.session.execute(
            select(
                CaseDropdownValue.case_id,
                CaseDropdownDefinition.id,
                CaseDropdownDefinition.ref,
                CaseDropdownValue.option_id,
            )
            .join(
                CaseDropdownDefinition,
                CaseDropdownDefinition.id == CaseDropdownValue.definition_id,
            )
            # A cleared selection is left out, as empty custom fields are.
            .where(
                CaseDropdownValue.case_id.in_(case_ids),
                CaseDropdownValue.option_id.is_not(None),
            )
            .with_for_update(of=CaseDropdownValue, read=True)
        )
        for case_id, definition_id, ref, option_id in dropdown_rows.tuples():
            dropdowns.setdefault(case_id, {})[str(definition_id)] = (
                CaseSnapshotDropdown(
                    ref=ref,
                    option_id=str(option_id) if option_id is not None else None,
                )
            )
        return {
            case.id: CaseSnapshot(
                id=case.id,
                case_number=case.case_number if numbered else None,
                summary=case.summary,
                description=case.description,
                status=case.status,
                priority=case.priority,
                severity=case.severity,
                verdict=case.verdict,
                assignee_id=case.assignee_id,
                parent_id=case.parent_id,
                payload=cap_jsonable(case.payload),
                fields={
                    name: cap_jsonable(value)
                    for name, value in fields.get(case.id, {}).items()
                },
                tags=tags.get(case.id, []),
                dropdowns=dropdowns.get(case.id, {}),
            )
            for case in cases
        }

    async def _record_case_deleted(
        self, case: Case, snapshots: dict[uuid.UUID, CaseSnapshot]
    ) -> dict[uuid.UUID, CaseSnapshot]:
        """Record a case's last event, which outlives the case.

        Its sub-cases lose their parent when it is deleted (the foreign key
        sets it to null), so each gets a parent changed event in the same
        change set, keeping their history replayable.

        Returns:
            The taken snapshots of its sub-cases, updated to have no parent.
            The caller stores them once the delete has run, so a sub-case
            deleted later in the same batch matches; ``snapshots`` itself is
            left alone, in case this delete rolls back.
        """
        snapshot = snapshots[case.id]
        children = (
            await self.session.scalars(
                select(Case)
                .where(
                    Case.workspace_id == self.workspace_id, Case.parent_id == case.id
                )
                .order_by(Case.id)
                .with_for_update()
                # The events need only these; don't load each child's relations.
                .options(
                    load_only(Case.id, Case.workspace_id, Case.case_number),
                    raiseload("*"),
                )
            )
        ).all()
        orphaned: dict[uuid.UUID, CaseSnapshot] = {}
        if children:
            await self.events.create_events(
                [
                    (child, ParentChangedEvent(old=case_ref(case), new=None))
                    for child in children
                ]
            )
            for child in children:
                if (taken := snapshots.get(child.id)) is not None:
                    orphaned[child.id] = taken.model_copy(update={"parent_id": None})
        await self.events.create_event(
            case=case,
            event=CaseDeletedEvent(snapshot=snapshot),
            # Nothing is left for a triggered workflow to read.
            publish_case_trigger=False,
        )
        return orphaned

    @require_scope("case:delete")
    async def batch_delete_cases(self, case_ids: list[uuid.UUID]) -> CaseBatchResponse:
        """Delete multiple cases atomically with isolated per-case failures.

        Each case's events stay, ending with a case deleted event that holds
        the case's last state.
        """
        snapshots: dict[uuid.UUID, CaseSnapshot] = {}

        async def apply(case: Case) -> None:
            orphaned = await self._record_case_deleted(case, snapshots)
            # Rely on database ON DELETE CASCADE instead of ORM cascades, which
            # lazy-load every child collection per case. Reply comments must be
            # unlinked first: the (case_id, parent_id) self-FK is ON DELETE
            # RESTRICT, so a cascading case delete is order-sensitive with threads.
            await self.session.execute(
                sa.update(CaseComment)
                .where(
                    CaseComment.case_id == case.id,
                    CaseComment.parent_id.is_not(None),
                )
                .values(parent_id=None)
            )
            await self.session.execute(
                sa.delete(Case).where(
                    Case.id == case.id, Case.workspace_id == self.workspace_id
                )
            )
            # Only now that the delete ran: if it failed, its savepoint rolls
            # back and the sub-cases keep their parent.
            snapshots.update(orphaned)

        async def process(
            ids: list[uuid.UUID], locked: dict[uuid.UUID, Case]
        ) -> list[CaseBatchItemResult]:
            snapshots.update(await self._snapshots(list(locked.values())))
            # One change set for the batch, outside the per-case savepoints.
            await self.events.change_sets.current_id()
            return await self._apply_to_each_case(ids, locked, apply)

        return await self._run_case_batch(
            action="delete", case_ids=case_ids, process=process
        )

    @require_scope("case:delete")
    @audit_log(resource_type="case", action="delete")
    async def delete_case(self, case: Case) -> None:
        """Delete a case. Its events stay, ending with a case deleted event.

        Args:
            case: The case object to delete
        """
        # Lock and reload the row, so a concurrent update either lands before
        # the final snapshot or waits for the delete.
        locked = await self.session.scalar(
            select(Case)
            .where(Case.id == case.id, Case.workspace_id == self.workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            # Deleted concurrently: its own delete recorded the history.
            return
        snapshots = await self._snapshots([case])
        await self._record_case_deleted(case, snapshots)
        await self.session.delete(case)
        await self.session.commit()


# Field values read and recorded at a time when a field is deleted.
_REMOVED_VALUES_BATCH_SIZE = 1_000


def _sort_case_field_definitions(
    definitions: list[CaseFieldReadMinimal],
) -> list[CaseFieldReadMinimal]:
    """Sort case field definitions by explicit position, then table column order.

    Reserved columns stay first in their original table order. Positioned custom
    fields follow in ascending ``position`` order, and unpositioned custom fields
    follow in their original table order. Ties preserve original table order.
    """

    def _sort_key(indexed: tuple[int, CaseFieldReadMinimal]) -> tuple[int, int, int]:
        idx, field = indexed
        if field.reserved:
            return (0, 0, idx)
        if field.position is not None:
            return (1, field.position, idx)
        return (2, 0, idx)

    return [field for _, field in sorted(enumerate(definitions), key=_sort_key)]


class CaseFieldsService(CustomFieldsService):
    """Service that manages workspace-scoped case fields.

    CaseFields is the workspace-level definition storing schema metadata.
    The actual per-case values are stored in the workspace's custom fields schema in the `case_fields` table.
    """

    service_name = "case_fields"
    # Hardcoded to preserve existing workspace-scoped table names
    # (metadata table was renamed from case_fields to case_field)
    _table = "case_fields"
    _reserved_columns = {
        "id",
        "case_id",
        "created_at",
        "updated_at",
        DYNAMIC_WORKSPACE_TENANT_COLUMN,
    }

    async def _ensure_field_unmanaged(self, field_id: str) -> None:
        """Refuse a definition change to a managed case field.

        Setting a field's value on a case stays allowed; that is case data.

        Raises:
            ManagedResourceLockedError: The field is managed.
        """
        definition_id = await self.session.scalar(
            select(CaseFields.id).where(CaseFields.workspace_id == self.workspace_id)
        )
        if definition_id is None:
            return
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_FIELD,
            # Same derivation as the case field sync adapter's
            # ``case_field_local_id``, which cannot be imported here.
            local_id=uuid.uuid5(definition_id, field_id),
        )

    @require_scope("case:create")
    async def create_field(self, params: CustomFieldCreate) -> None:
        """Create a new case field column and update the schema.

        Extends the parent to persist the optional ``kind`` metadata
        (e.g. LONG_TEXT, URL) that controls UI rendering.
        """
        await hold_for_customer_write(self.session, self.workspace_id)
        await self._ensure_schema_ready()
        params.nullable = True
        await self.editor.create_column(params)

        display_name = (
            params.display_name
            if isinstance(params, CaseFieldCreate) and params.display_name
            else params.name
        )
        field_def: dict[str, Any] = {
            "type": params.type.value,
            "display_name": display_name,
        }

        if params.type in (SqlType.SELECT, SqlType.MULTI_SELECT) and params.options:
            field_def["options"] = normalize_column_options(params.options)

        if isinstance(params, CaseFieldCreate):
            if params.kind is not None:
                field_def["kind"] = params.kind.value

            if params.required_on_closure:
                field_def["required_on_closure"] = True

            if params.position is not None:
                field_def["position"] = params.position

        await self._update_field_schema(params.name, field_def)
        await self.session.commit()

    def _table_definition(self) -> sa.Table:
        """Return the SQLAlchemy Table definition for the case_fields workspace table."""
        return sa.Table(
            self.sanitized_table_name,
            sa.MetaData(),
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("case_id", UUID(as_uuid=True), unique=True, nullable=False),
            sa.Column(
                "created_at",
                sa.TIMESTAMP(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.TIMESTAMP(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                DYNAMIC_WORKSPACE_TENANT_COLUMN,
                UUID(as_uuid=True),
                nullable=False,
                server_default=self._workspace_tenant_default_sql(),
            ),
            # Use the actual Case table column to avoid metadata resolution issues
            sa.ForeignKeyConstraint(
                ["case_id"],
                [Case.__table__.c.id],
                name="fk_case_fields_case",
                ondelete="CASCADE",
            ),
            schema=self.schema_name,
        )

    async def get_field_schema(self) -> dict[str, Any]:
        """Get the field schema (column definitions) for this workspace.

        Returns a dict mapping field_id -> {type, options (only for SELECT/MULTI_SELECT)}
        """
        stmt = sa.select(CaseFields.schema).where(
            CaseFields.workspace_id == self.workspace_id
        )
        result = await self.session.execute(stmt)
        schema = result.scalar_one_or_none()
        return schema or {}

    async def normalize_field_values(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Normalize case field values to their storage types."""
        if not fields:
            return {}

        schema = await self.get_field_schema()
        reflected_types: dict[str, SqlType] = {}
        for column in await self.get_columns() or []:
            column_name = column.get("name")
            if (
                isinstance(column_name, str)
                and column_name not in self._reserved_columns
            ):
                reflected_types[column_name] = SqlType(
                    _normalize_case_field_read_type(column["type"]).value
                )
        normalized: dict[str, Any] = {}

        for field_name, value in fields.items():
            field_type = reflected_types.get(field_name)
            field_options: list[str] | None = None
            if isinstance(schema_def := schema.get(field_name), dict):
                field_options = schema_def.get("options")
                if raw_type := schema_def.get("type"):
                    schema_field_type = SqlType(
                        _normalize_case_field_read_type(raw_type).value
                    )
                    if field_type is None or (
                        schema_field_type is SqlType.SELECT
                        and field_type is SqlType.TEXT
                    ):
                        field_type = schema_field_type
                    elif (
                        schema_field_type is SqlType.MULTI_SELECT
                        and field_type is SqlType.JSONB
                    ):
                        field_type = schema_field_type

            if value is None or field_type is None:
                normalized[field_name] = value
            elif field_type is SqlType.INTEGER:
                normalized[field_name] = coerce_integer_value(value)
            elif field_type is SqlType.NUMERIC:
                normalized[field_name] = coerce_numeric_value(value)
            elif field_type is SqlType.TEXT:
                if isinstance(value, dict | list | tuple | set):
                    raise ValueError(
                        f"Custom field '{field_name}' expects TEXT but received "
                        f"{type(value).__name__}."
                    )
                normalized[field_name] = value if isinstance(value, str) else str(value)
            elif field_type is SqlType.SELECT:
                if isinstance(value, dict | list | tuple | set):
                    raise ValueError(
                        f"Custom field '{field_name}' expects SELECT but received "
                        f"{type(value).__name__}."
                    )
                normalized[field_name] = coerce_select_value(
                    value, options=field_options
                )
            elif field_type is SqlType.MULTI_SELECT:
                normalized[field_name] = coerce_multi_select_value(
                    value, options=field_options
                )
            elif field_type is SqlType.TIMESTAMPTZ:
                try:
                    normalized[field_name] = coerce_to_utc_datetime(value)
                except (TypeError, ValueError, OverflowError, OSError) as e:
                    raise ValueError(
                        f"Custom field '{field_name}' expects an ISO 8601 timestamp."
                    ) from e
            elif field_type is SqlType.DATE:
                try:
                    normalized[field_name] = coerce_to_date(value)
                except (TypeError, ValueError, OverflowError, OSError) as e:
                    raise ValueError(
                        f"Custom field '{field_name}' expects an ISO 8601 date."
                    ) from e
            else:
                normalized[field_name] = value

        return normalized

    async def _update_field_schema(
        self, field_id: str, field_def: dict[str, Any] | None
    ) -> None:
        """Update the field schema for a specific field.

        Args:
            field_id: The field name/id
            field_def: The field definition dict {type, options (for SELECT/MULTI_SELECT only)} or None to remove
        """
        stmt = (
            sa.select(CaseFields)
            .where(CaseFields.workspace_id == self.workspace_id)
            .with_for_update()
        )
        result = await self.session.execute(stmt)
        definition = result.scalar_one_or_none()

        if definition is None:
            definition = CaseFields(workspace_id=self.workspace_id, schema={})
            self.session.add(definition)
            await self.session.flush()

        current_schema = definition.schema or {}

        if field_def is None:
            current_schema.pop(field_id, None)
        else:
            current_schema[field_id] = field_def

        definition.schema = current_schema
        flag_modified(definition, "schema")
        await self.session.flush()

    @require_scope("case:update")
    async def update_field(
        self,
        field_id: str,
        params: CaseFieldUpdate | CustomFieldUpdate,
        *,
        commit: bool = True,
    ) -> None:
        """Update a custom field column and update the schema if needed."""
        await self._ensure_field_unmanaged(field_id)
        await self._ensure_schema_ready()

        # Update the physical column first so lock ordering (cases table lock
        # before CaseFields row FOR UPDATE) matches reorder_fields and avoids
        # AB/BA deadlocks.
        await self.editor.update_column(field_id, params)

        # Lock the workspace schema row before reading so concurrent metadata
        # updates (e.g. display_name edits vs reorder_fields) serialize cleanly.
        locked_definition = (
            await self.session.execute(
                sa.select(CaseFields)
                .where(CaseFields.workspace_id == self.workspace_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        current_schema = (
            dict(locked_definition.schema or {}) if locked_definition else {}
        )
        current_field_def = current_schema.get(field_id, {})

        # Determine the new field name (if renamed)
        new_field_id = params.name if params.name is not None else field_id

        # Build updated field definition
        # Preserve the type from current schema, or use params.type if provided
        field_type = params.type.value if params.type else current_field_def.get("type")

        # If field_type is still unknown (field exists physically but has no
        # schema entry), resolve from the physical column so that
        # metadata-only updates (e.g. required_on_closure) are not silently
        # dropped.
        if field_type is None:
            for col in await self.get_columns() or []:
                if col["name"] == new_field_id:
                    field_type = _normalize_case_field_read_type(col["type"]).value
                    break

        if field_type:
            new_field_def: dict[str, Any] = {"type": field_type}

            if isinstance(params, CaseFieldUpdate) and params.display_name is not None:
                new_field_def["display_name"] = params.display_name
            else:
                new_field_def["display_name"] = (
                    current_field_def.get("display_name") or field_id
                )

            # Update options if provided (even empty list clears options)
            if params.options is not None:
                normalized = normalize_column_options(params.options)
                if normalized:
                    new_field_def["options"] = normalized
            elif "options" in current_field_def:
                # Preserve existing options if not being updated
                new_field_def["options"] = current_field_def["options"]

            # Preserve kind metadata across updates
            if "kind" in current_field_def:
                new_field_def["kind"] = current_field_def["kind"]

            # Handle required_on_closure metadata
            if (
                isinstance(params, CaseFieldUpdate)
                and params.required_on_closure is not None
            ):
                if params.required_on_closure:
                    new_field_def["required_on_closure"] = True
            elif current_field_def.get("required_on_closure"):
                new_field_def["required_on_closure"] = True

            # Handle position metadata: omit preserves, null clears, int sets
            if (
                isinstance(params, CaseFieldUpdate)
                and "position" in params.model_fields_set
            ):
                if params.position is not None:
                    new_field_def["position"] = params.position
            elif isinstance(
                raw_pos := current_field_def.get("position"), int
            ) and not isinstance(raw_pos, bool):
                new_field_def["position"] = raw_pos

            # If field was renamed, remove old entry
            if new_field_id != field_id:
                await self._update_field_schema(field_id, None)

            # Update/add the field definition
            await self._update_field_schema(new_field_id, new_field_def)
            if new_field_id != field_id:
                await self._update_workspace_sync_mapping_for_field_rename(
                    field_id,
                    new_field_id,
                )

        if commit:
            await self.session.commit()

    async def _update_workspace_sync_mapping_for_field_rename(
        self,
        old_field_id: str,
        new_field_id: str,
    ) -> None:
        """Move case-field sync mappings to the renamed schema key."""
        definition = await self.session.scalar(
            sa.select(CaseFields).where(CaseFields.workspace_id == self.workspace_id)
        )
        if definition is None:
            return

        old_local_id = uuid.uuid5(definition.id, old_field_id)
        mappings = (
            await self.session.scalars(
                sa.select(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                    WorkspaceSyncResourceMapping.resource_type
                    == SyncResourceType.CASE_FIELD.value,
                    WorkspaceSyncResourceMapping.local_id == old_local_id,
                )
            )
        ).all()
        if not mappings:
            return

        new_local_id = uuid.uuid5(definition.id, new_field_id)
        for mapping in mappings:
            mapping.local_id = new_local_id
            self.session.add(mapping)
        await self.session.flush()

    @require_scope("case:delete")
    async def delete_field(self, field_id: str) -> None:
        """Delete a custom field and remove it from the schema."""
        await self._ensure_field_unmanaged(field_id)
        await self._ensure_schema_ready()
        if field_id in self._reserved_columns:
            raise ValueError(f"Field {field_id} is a reserved field")

        await self._record_values_removed(field_id)
        # Remove from schema first
        await self._update_field_schema(field_id, None)

        await self.editor.delete_column(field_id)
        await self.session.commit()

    async def _record_values_removed(self, field_id: str) -> None:
        """Record a fields changed event on each case that has a value for a field being deleted.

        Takes the lock the column drop needs (ACCESS EXCLUSIVE) first and
        holds it until the transaction ends, so the recorded values are the
        ones dropped. Taking a weaker lock first and upgrading later could
        deadlock with a case delete that reads the fields table.
        """
        await self.session.execute(
            sa.text(f"LOCK TABLE {self._full_table_name()} IN ACCESS EXCLUSIVE MODE")
        )
        if not any(column["name"] == field_id for column in await self.list_fields()):
            return
        values = sa.table(
            self.sanitized_table_name,
            sa.column("case_id"),
            sa.column(field_id),
            schema=self.schema_name,
        )
        events = CaseEventsService(self.session, self.role)
        # In batches, so a field set on many cases never loads every value.
        after: uuid.UUID | None = None
        while True:
            statement = (
                select(values.c.case_id, values.c[field_id])
                .where(values.c[field_id].is_not(None))
                .order_by(values.c.case_id)
                .limit(_REMOVED_VALUES_BATCH_SIZE)
            )
            if after is not None:
                statement = statement.where(values.c.case_id > after)
            rows = list((await self.session.execute(statement)).tuples())
            if not rows:
                return
            await events.record_removed_values(
                [
                    (
                        case_id,
                        FieldsChangedEvent(
                            changes=[FieldDiff(field=field_id, old=value, new=None)]
                        ),
                    )
                    for case_id, value in rows
                ]
            )
            after = rows[-1][0]

    async def ensure_workspace_row(self, case_id: uuid.UUID) -> uuid.UUID:
        """Ensure a workspace data row exists for the given case.

        Args:
            case_id: The case ID to ensure a row exists for

        Returns:
            The row ID for the case's field values

        Raises:
            TracecatException: If the row could not be created or retrieved
        """
        await self._ensure_schema_ready()
        table = self._table_definition()
        row_id = uuid.uuid4()

        # Use ON CONFLICT DO UPDATE SET id = id to ensure we always get a row ID back,
        # even if the row already exists. This prevents race conditions where two
        # concurrent requests both try to insert the same row.
        insert_stmt = insert(table).values(id=row_id, case_id=case_id)
        stmt = insert_stmt.on_conflict_do_update(
            index_elements=[table.c.case_id],
            set_={table.c.id: table.c.id},  # No-op update to ensure RETURNING works
        ).returning(table.c.id)

        result = await self.session.execute(stmt)
        inserted_id = result.scalar_one_or_none()

        if inserted_id is None:
            raise TracecatException(
                "Failed to ensure case fields workspace row for the given case."
            )

        return inserted_id

    async def get_fields(self, case: Case) -> dict[str, Any] | None:
        """Retrieve custom field values for a case."""
        columns = await self.get_columns()
        if columns is None:
            return None
        return await self._read_values(case, columns)

    async def _read_values(
        self, case: Case, columns: Sequence[CustomFieldColumn]
    ) -> dict[str, Any] | None:
        conn = await self.session.connection()
        stmt = (
            sa.select(*visible_column_clauses([column["name"] for column in columns]))
            .select_from(sa.table(self.sanitized_table_name, schema=self.schema_name))
            .where(sa.column("case_id") == case.id)
        )
        row = (await conn.execute(stmt)).mappings().first()
        return dict(row) if row else None

    async def _definitions(
        self, columns: Sequence[CustomFieldColumn]
    ) -> list[CaseFieldReadMinimal]:
        # Read after the columns: their read locks the table, so a field rename
        # (column DDL plus schema update, one transaction) cannot commit between.
        field_schema = await self.get_field_schema()
        definitions = [
            CaseFieldReadMinimal.from_column(column, field_schema=field_schema)
            for column in columns
        ]
        return _sort_case_field_definitions(definitions)

    async def list_field_definitions(self) -> list[CaseFieldReadMinimal]:
        """Return the workspace's case field definitions, ordered by position then table order."""
        return await self._definitions(await self.list_fields())

    @require_scope("case:update")
    async def reorder_fields(
        self, field_ids: Sequence[str]
    ) -> list[CaseFieldReadMinimal]:
        """Set contiguous 0-based positions for custom case fields.

        Listed fields are placed first in the given order; any unlisted custom
        fields follow in their current display order. Rejects duplicates,
        reserved fields, unknown field names, and managed fields whose position
        would change.
        """
        await hold_for_customer_write(self.session, self.workspace_id)
        if not field_ids:
            raise TracecatValidationError("At least one field ID must be provided")

        seen: set[str] = set()
        duplicates: list[str] = []
        for fid in field_ids:
            if fid in seen:
                duplicates.append(fid)
            seen.add(fid)
        if duplicates:
            raise TracecatValidationError(
                f"Duplicate field IDs in order: {', '.join(duplicates)}"
            )

        await self._ensure_schema_ready()
        columns = await self.list_fields()
        custom_columns = {
            col["name"]: col
            for col in columns
            if col["name"] not in self._reserved_columns
        }

        for fid in field_ids:
            self._assert_user_field_name_allowed(fid)
            if fid in self._reserved_columns:
                raise TracecatValidationError(f"Field '{fid}' is a reserved field")
            if fid not in custom_columns:
                raise TracecatValidationError(f"Unknown case field '{fid}'")

        current_definitions = await self._definitions(columns)
        current_custom_order = [
            defn.id for defn in current_definitions if not defn.reserved
        ]
        final_order = [
            *field_ids,
            *(fid for fid in current_custom_order if fid not in seen),
        ]

        stmt = (
            sa.select(CaseFields)
            .where(CaseFields.workspace_id == self.workspace_id)
            .with_for_update()
        )
        definition = (await self.session.execute(stmt)).scalar_one_or_none()
        current_schema: dict[str, Any] = (
            dict(definition.schema or {}) if definition else {}
        )

        # Leave any unchanged trailing suffix of unpositioned fields starting
        # at the earliest unpositioned managed field untouched so unpositioned
        # managed fields staying in place do not block swaps of earlier local
        # fields (and later unpositioned local fields stay after them in table
        # order). When no managed field is in the trailing suffix, every field
        # receives a contiguous 0..N-1 position.
        unchanged_unpos_tail_start = len(final_order)
        while unchanged_unpos_tail_start > 0:
            idx = unchanged_unpos_tail_start - 1
            fid = final_order[idx]
            existing_def = current_schema.get(fid)
            existing_pos = (
                existing_def.get("position") if isinstance(existing_def, dict) else None
            )
            if existing_pos is None and current_custom_order[idx] == fid:
                unchanged_unpos_tail_start = idx
            else:
                break

        trailing_unpositioned_start = len(final_order)
        for idx in range(unchanged_unpos_tail_start, len(final_order)):
            try:
                await self._ensure_field_unmanaged(final_order[idx])
            except ManagedResourceLockedError:
                trailing_unpositioned_start = idx
                break

        # Verify managed locks before mutating any field.
        for new_position, fid in enumerate(final_order[:trailing_unpositioned_start]):
            existing_def = current_schema.get(fid)
            existing_pos = (
                existing_def.get("position") if isinstance(existing_def, dict) else None
            )
            if existing_pos != new_position:
                await self._ensure_field_unmanaged(fid)

        if definition is None:
            definition = CaseFields(workspace_id=self.workspace_id, schema={})
            self.session.add(definition)
            await self.session.flush()

        for new_position, fid in enumerate(final_order[:trailing_unpositioned_start]):
            existing_def = current_schema.get(fid)
            updated_def: dict[str, Any] = (
                dict(existing_def) if isinstance(existing_def, dict) else {}
            )
            if "type" not in updated_def:
                updated_def["type"] = _normalize_case_field_read_type(
                    custom_columns[fid]["type"]
                ).value
            if not updated_def.get("display_name"):
                updated_def["display_name"] = fid
            updated_def["position"] = new_position
            current_schema[fid] = updated_def

        definition.schema = current_schema
        flag_modified(definition, "schema")
        await self.session.commit()
        return await self._definitions(columns)

    async def read_fields(self, case: Case) -> list[CaseFieldRead]:
        """Return the case's field definitions with its values."""
        columns = await self.get_columns()
        if columns is None:
            return []
        values = await self._read_values(case, columns) or {}
        return [
            CaseFieldRead(**definition.model_dump(), value=values.get(definition.id))
            for definition in await self._definitions(columns)
        ]

    async def batch_get_fields(
        self, case_ids: list[uuid.UUID], field_ids: Sequence[str]
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Batch-load custom field values for multiple cases.

        Only selects requested custom-field columns to keep case list hydration
        proportional to the visible field badges.
        """
        if not field_ids:
            return {}

        normalized_field_ids: list[str] = []
        for field_id in dict.fromkeys(field_ids):
            self._assert_user_field_name_allowed(field_id)
            normalized_field_id = validate_identifier(field_id)
            if normalized_field_id in self._reserved_columns:
                raise ValueError(f"Field {field_id} is a reserved field")
            normalized_field_ids.append(normalized_field_id)

        if not case_ids:
            return {}

        # Keep only fields that exist in the reflected columns, so stale or
        # missing schema metadata does not hide real columns. A missing table
        # has no values, and a read must not create it.
        available_fields = {
            column_name
            for column in await self.get_columns() or []
            if isinstance((column_name := column.get("name")), str)
            and column_name not in self._reserved_columns
        }
        requested_field_ids = [
            field_id
            for field_id in normalized_field_ids
            if field_id in available_fields
        ]
        if not requested_field_ids:
            return {}

        conn = await self.session.connection()
        stmt = (
            sa.select(
                sa.column("case_id"),
                *(sa.column(field_id) for field_id in requested_field_ids),
            )
            .select_from(sa.table(self.sanitized_table_name, schema=self.schema_name))
            .where(sa.column("case_id").in_(case_ids))
        )
        result = await conn.execute(stmt)
        rows = result.mappings().all()
        return {
            row["case_id"]: {
                k: v for k, v in dict(row).items() if k != "case_id" and v is not None
            }
            for row in rows
        }

    async def batch_get_row_timestamps(
        self, case_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[datetime, datetime]]:
        """When each case's field value row was created and last updated."""
        if not case_ids or await self.get_columns() is None:
            return {}
        conn = await self.session.connection()
        stmt = (
            sa.select(
                sa.column("case_id"), sa.column("created_at"), sa.column("updated_at")
            )
            .select_from(sa.table(self.sanitized_table_name, schema=self.schema_name))
            .where(sa.column("case_id").in_(case_ids))
        )
        result = await conn.execute(stmt)
        return {
            case_id: (created_at, updated_at)
            for case_id, created_at, updated_at in result.tuples()
        }

    async def set_row_timestamps(
        self, row_id: uuid.UUID, *, created_at: datetime, updated_at: datetime
    ) -> None:
        """Set a field value row's timestamps, for rows copied from elsewhere."""
        table = self._table_definition()
        await self.session.execute(
            sa.update(table)
            .where(table.c.id == row_id)
            .values(created_at=created_at, updated_at=updated_at)
        )

    async def batch_get_all_fields(
        self, case_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Load every custom field value of several cases, leaving out empty ones."""
        names = [
            column["name"]
            for column in await self.list_fields()
            if column["name"] not in self._reserved_columns
        ]
        return await self.batch_get_fields(case_ids, names)

    @require_scope("case:create", "case:update", require_all=False)
    async def upsert_field_values(
        self, case: Case, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Upsert custom field values for a case.

        This method ensures the workspace row exists and updates field values.
        It does NOT commit - the caller is responsible for committing the transaction
        to ensure atomicity with other operations (e.g., case creation/update).

        Args:
            case: The case to upsert field values for
            fields: Dictionary of field names to values

        Returns:
            Dictionary containing the updated row data

        Raises:
            TracecatException: If the case has no workspace or if field operations fail
            TracecatNotFoundError: If the row is not found after ensuring it exists
        """
        if case.workspace_id is None:
            raise TracecatException(
                "Cannot upsert case fields without an owning workspace."
            )
        for field_name in fields:
            self._assert_user_field_name_allowed(field_name)
        normalized_fields = await self.normalize_field_values(fields)
        row_id = await self.ensure_workspace_row(case.id)

        try:
            if normalized_fields:
                res = await self.editor.update_row(
                    row_id=row_id, data=normalized_fields
                )
                await self.session.flush()
                return res
            return await self.editor.get_row(row_id=row_id)
        except TracecatValidationError:
            raise
        except TracecatNotFoundError as e:
            self.logger.error(
                "Case fields row not found after upsert",
                row_id=row_id,
                case_id=case.id,
                fields=normalized_fields,
                error=str(e),
            )
            field_names = list(normalized_fields.keys()) if normalized_fields else []
            field_info = (
                f" Fields attempted: {', '.join(field_names)}." if field_names else ""
            )
            raise TracecatException(
                "Failed to save custom field values for case. The field row was upserted but could not be updated."
                f"{field_info} Please verify all custom fields exist in Settings > Cases > Custom Fields and have correct data types."
            ) from e
        except ProgrammingError as e:
            while cause := e.__cause__:
                e = cause
            if isinstance(e, UndefinedColumnError):
                raise TracecatException(
                    "Failed to create case fields. One or more custom fields do not exist. Please ensure these fields have been created and try again."
                ) from e
            raise TracecatException(
                "Failed to create case fields due to an unexpected error."
            ) from e


class CaseCommentsService(BaseWorkspaceService):
    """Service for managing case comments."""

    service_name = "case_comments"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.agent_session_interactions = CaseAgentSessionInteractionService(
            session=self.session,
            role=self.role,
        )

    def _thread_root_id(
        self, *, comment_id: uuid.UUID, parent_id: uuid.UUID | None
    ) -> uuid.UUID:
        return parent_id or comment_id

    def _comment_event(
        self,
        *,
        comment_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        content: str,
        wf_exec_id: str | None = None,
    ) -> CommentCreatedEvent | CommentReplyCreatedEvent:
        thread_root_id = self._thread_root_id(
            comment_id=comment_id, parent_id=parent_id
        )
        if parent_id is None:
            return CommentCreatedEvent(
                comment_id=comment_id,
                parent_id=parent_id,
                thread_root_id=thread_root_id,
                content=content,
                wf_exec_id=wf_exec_id,
            )
        return CommentReplyCreatedEvent(
            comment_id=comment_id,
            parent_id=parent_id,
            thread_root_id=thread_root_id,
            content=content,
            wf_exec_id=wf_exec_id,
        )

    def _comment_updated_event(
        self,
        *,
        comment_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        old_content: str,
        new_content: str,
        wf_exec_id: str | None = None,
    ) -> CommentUpdatedEvent | CommentReplyUpdatedEvent:
        thread_root_id = self._thread_root_id(
            comment_id=comment_id, parent_id=parent_id
        )
        if parent_id is None:
            return CommentUpdatedEvent(
                comment_id=comment_id,
                parent_id=parent_id,
                thread_root_id=thread_root_id,
                old_content=old_content,
                new_content=new_content,
                wf_exec_id=wf_exec_id,
            )
        return CommentReplyUpdatedEvent(
            comment_id=comment_id,
            parent_id=parent_id,
            thread_root_id=thread_root_id,
            old_content=old_content,
            new_content=new_content,
            wf_exec_id=wf_exec_id,
        )

    def _comment_deleted_event(
        self,
        *,
        comment_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        delete_mode: Literal["soft", "hard"],
        author_id: uuid.UUID | None,
        content: str,
        wf_exec_id: str | None = None,
    ) -> CommentDeletedEvent | CommentReplyDeletedEvent:
        thread_root_id = self._thread_root_id(
            comment_id=comment_id, parent_id=parent_id
        )
        if parent_id is None:
            return CommentDeletedEvent(
                content=content,
                comment_id=comment_id,
                parent_id=parent_id,
                thread_root_id=thread_root_id,
                delete_mode=delete_mode,
                author_id=author_id,
                wf_exec_id=wf_exec_id,
            )
        return CommentReplyDeletedEvent(
            content=content,
            comment_id=comment_id,
            parent_id=parent_id,
            thread_root_id=thread_root_id,
            delete_mode=delete_mode,
            author_id=author_id,
            wf_exec_id=wf_exec_id,
        )

    def _comment_audit_data(
        self,
        *,
        case_id: uuid.UUID,
        comment_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        delete_mode: Literal["soft", "hard"] | None = None,
        author_id: uuid.UUID | None = None,
        workflow: CommentRunTarget | None = None,
        wf_exec_id: str | None = None,
        workflow_status: CaseCommentWorkflowStatus | None = None,
    ) -> dict[str, AuditMetadataValue]:
        """Build identifier-only metadata for a case-comment audit event."""

        data: dict[str, AuditMetadataValue] = {
            "case_id": str(case_id),
            "comment_id": str(comment_id),
            "parent_id": str(parent_id) if parent_id is not None else None,
            "thread_root_id": str(
                self._thread_root_id(comment_id=comment_id, parent_id=parent_id)
            ),
            "is_reply": parent_id is not None,
        }
        if delete_mode is not None:
            data["delete_mode"] = delete_mode
            data["author_id"] = str(author_id) if author_id is not None else None
        if workflow is not None:
            data["workflow_id"] = str(workflow.id)
            data["is_workflow_comment"] = True
            data["uses_case_addons"] = True
        if wf_exec_id is not None:
            data["wf_exec_id"] = wf_exec_id
        if workflow_status is not None:
            data["workflow_status"] = workflow_status.value
        return data

    def _comment_workflow_data(
        self, comment: CaseComment
    ) -> CaseCommentWorkflowRead | None:
        workflow_id = getattr(comment, "workflow_id", None)
        workflow_title = getattr(comment, "workflow_title", None)
        workflow_status = getattr(comment, "workflow_status", None)
        if workflow_title is None or workflow_status is None:
            return None
        return CaseCommentWorkflowRead(
            workflow_id=workflow_id,
            title=workflow_title,
            alias=getattr(comment, "workflow_alias", None),
            action_name=getattr(comment, "workflow_action_name", None),
            wf_exec_id=getattr(comment, "workflow_wf_exec_id", None),
            status=CaseCommentWorkflowStatus(workflow_status),
        )

    async def _require_workflow_execute_scope(self) -> None:
        user_scopes = self.role.scopes if self.role.scopes is not None else frozenset()
        required = {"workflow:execute"}
        if missing := get_missing_scopes(user_scopes, required):
            raise ScopeDeniedError(
                required_scopes=list(required),
                missing_scopes=list(missing),
            )

    async def _get_comment_run_target(
        self,
        *,
        response_action_id: uuid.UUID | str | None,
        workflow_id: AnyWorkflowID | None,
    ) -> CommentRunTarget:
        """Resolve the response action a comment command runs; only response actions run."""
        service = ResponseActionsService(self.session, role=self.role)
        try:
            if response_action_id is not None:
                response_action = await service.get_response_action(response_action_id)
            else:
                assert workflow_id is not None
                response_action = await service.require_for_workflow(workflow_id)
        except TracecatNotFoundError as e:
            raise TracecatValidationError("Response action not found") from e
        if response_action.action_name is not None:
            return CommentRunTarget(
                id=response_action.id,
                title=response_action.title or response_action.action_name,
                alias=None,
                action_response_action_id=response_action.id,
                action_name=response_action.action_name,
                response_action_id=response_action.id,
            )
        if response_action.agent_preset_id is not None:
            return CommentRunTarget(
                id=response_action.id,
                title=response_action.title or "Agent",
                alias=None,
                action_response_action_id=response_action.id,
                action_name=None,
                response_action_id=response_action.id,
            )
        workflow = response_action.workflow
        if workflow is None:
            raise TracecatValidationError("Workflow not found")
        # Publishing sets the version; the trigger consumer fails the comment
        # when the workflow has no definition, so reject drafts up front.
        if workflow.version is None:
            raise TracecatValidationError("Workflow is not published")
        return CommentRunTarget(
            id=workflow.id,
            title=workflow.title,
            alias=workflow.alias,
            action_response_action_id=None,
            action_name=None,
            response_action_id=response_action.id,
        )

    async def _audit_comment_event(
        self,
        *,
        action: Literal["create", "update", "delete"],
        comment_id: uuid.UUID,
        status: AuditEventStatus,
        data: AuditMetadata,
    ) -> None:
        async with AuditService.with_session(
            role=self.role, session=self.session
        ) as svc:
            await svc.create_event(
                resource_type="case_comment",
                action=action,
                resource_id=comment_id,
                status=status,
                data=data,
            )

    async def _audit_comment_success_event(
        self,
        *,
        action: Literal["create", "update", "delete"],
        comment_id: uuid.UUID,
        data: AuditMetadata,
    ) -> None:
        """Emit post-commit success audits without failing the mutation."""
        try:
            await self._audit_comment_event(
                action=action,
                comment_id=comment_id,
                status=AuditEventStatus.SUCCESS,
                data=data,
            )
        except Exception as exc:
            self.logger.warning(
                "Failed to emit post-commit comment audit",
                action=action,
                comment_id=comment_id,
                error=str(exc),
            )

    async def get_comment(self, comment_id: uuid.UUID) -> CaseComment | None:
        """Get a comment by ID.

        Args:
            case: The case to get the comment for
            comment_id: The ID of the comment to get

        Returns:
            The comment if found, None otherwise
        """
        statement = select(CaseComment).where(
            CaseComment.workspace_id == self.workspace_id,
            CaseComment.id == comment_id,
        )

        result = await self.session.execute(statement)
        return result.scalars().first()

    async def get_comment_in_case(
        self, case_id: uuid.UUID, comment_id: uuid.UUID
    ) -> CaseComment | None:
        """Get a comment by ID scoped to a specific case."""
        statement = select(CaseComment).where(
            CaseComment.workspace_id == self.workspace_id,
            CaseComment.case_id == case_id,
            CaseComment.id == comment_id,
        )

        result = await self.session.execute(statement)
        return result.scalars().first()

    def serialize_comment(
        self,
        comment: CaseComment,
        *,
        user: User | None = None,
        mentions: Sequence[CaseCommentMentionRead] | None = None,
        agent: CaseCommentAgentAttributionRead | None = None,
    ) -> CaseCommentRead:
        """Serialize a comment for API responses with tombstone semantics."""
        comment_data = CaseCommentRead.model_validate(comment, from_attributes=True)
        comment_data.workflow = self._comment_workflow_data(comment)
        comment_data.agent = agent
        comment_data.user = (
            UserRead.model_validate(user, from_attributes=True) if user else None
        )
        comment_data.mentions = list(mentions or ())
        if comment.deleted_at is not None:
            comment_data.content = _COMMENT_TOMBSTONE_CONTENT
            comment_data.is_deleted = True
        return comment_data

    async def _list_mentions_for_comments(
        self,
        comment_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, list[CaseCommentMentionRead]]:
        """Batch-load mentions and their agent invocations by comment ID."""
        if not comment_ids:
            return {}

        statement = (
            select(CaseCommentMention, CaseCommentAgentInvocation)
            .outerjoin(
                CaseCommentAgentInvocation,
                sa.and_(
                    CaseCommentAgentInvocation.mention_id == CaseCommentMention.id,
                    CaseCommentAgentInvocation.workspace_id == self.workspace_id,
                ),
            )
            .where(
                CaseCommentMention.workspace_id == self.workspace_id,
                CaseCommentMention.comment_id.in_(comment_ids),
            )
            .order_by(
                CaseCommentMention.created_at,
                CaseCommentMention.surrogate_id,
            )
        )
        result = await self.session.execute(statement)
        mentions_by_comment_id: dict[uuid.UUID, list[CaseCommentMentionRead]] = {}
        for mention, invocation in result.tuples().all():
            invocation_data = (
                CaseCommentAgentInvocationRead.model_validate(
                    invocation,
                    from_attributes=True,
                )
                if invocation is not None
                else None
            )
            mention_data = CaseCommentMentionRead.model_validate(
                mention,
                from_attributes=True,
            )
            mention_data.invocation = invocation_data
            mentions_by_comment_id.setdefault(mention.comment_id, []).append(
                mention_data
            )
        return mentions_by_comment_id

    async def _list_reply_attributions_for_comments(
        self,
        comment_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, CaseCommentAgentAttributionRead]:
        """Batch-load agent attribution by generated reply comment ID."""
        if not comment_ids:
            return {}

        statement = select(
            CaseCommentAgentInvocation.reply_comment_id,
            CaseCommentAgentInvocation.id,
            CaseCommentAgentInvocation.preset_name,
            CaseCommentAgentInvocation.preset_slug,
            CaseCommentAgentInvocation.session_id,
        ).where(
            CaseCommentAgentInvocation.workspace_id == self.workspace_id,
            CaseCommentAgentInvocation.reply_comment_id.in_(comment_ids),
        )
        result = await self.session.execute(statement)
        attributions_by_comment_id: dict[
            uuid.UUID, CaseCommentAgentAttributionRead
        ] = {}
        for (
            reply_comment_id,
            invocation_id,
            preset_name,
            preset_slug,
            session_id,
        ) in result.tuples().all():
            if reply_comment_id is None:
                continue
            attributions_by_comment_id[reply_comment_id] = (
                CaseCommentAgentAttributionRead(
                    invocation_id=invocation_id,
                    preset_name=preset_name,
                    preset_slug=preset_slug,
                    session_id=session_id,
                )
            )
        return attributions_by_comment_id

    async def _serialize_comment_rows(
        self,
        rows: Sequence[tuple[CaseComment, User | None]],
    ) -> list[CaseCommentRead]:
        """Serialize comment rows with batch-loaded response metadata."""
        comment_ids = [comment.id for comment, _ in rows]
        mentions_by_comment_id = await self._list_mentions_for_comments(comment_ids)
        attributions_by_comment_id = await self._list_reply_attributions_for_comments(
            comment_ids
        )
        return [
            self.serialize_comment(
                comment,
                user=user,
                mentions=mentions_by_comment_id.get(comment.id),
                agent=attributions_by_comment_id.get(comment.id),
            )
            for comment, user in rows
        ]

    async def serialize_comment_with_mentions(
        self,
        comment: CaseComment,
        *,
        user: User | None = None,
    ) -> CaseCommentRead:
        """Serialize one comment with persisted mentions and agent attribution."""
        serialized = await self._serialize_comment_rows([(comment, user)])
        return serialized[0]

    async def _list_comment_rows(
        self,
        *,
        case_id: uuid.UUID,
        thread_root_id: uuid.UUID | None = None,
    ) -> list[tuple[CaseComment, User | None]]:
        """List case comments with user information."""
        live_reply = aliased(CaseComment)
        # Soft-deleted comments stay hidden unless they anchor live replies.
        predicates: list[ColumnElement[bool]] = [
            CaseComment.case_id == case_id,
            sa.or_(
                CaseComment.deleted_at.is_(None),
                sa.and_(
                    CaseComment.parent_id.is_(None),
                    sa.exists().where(
                        live_reply.workspace_id == CaseComment.workspace_id,
                        live_reply.parent_id == CaseComment.id,
                        live_reply.deleted_at.is_(None),
                    ),
                ),
            ),
        ]
        if thread_root_id is not None:
            predicates.append(
                sa.or_(
                    CaseComment.id == thread_root_id,
                    CaseComment.parent_id == thread_root_id,
                )
            )

        statement = (
            select(CaseComment, User)
            .outerjoin(User, cast(CaseComment.user_id, sa.UUID) == User.id)
            .where(*predicates)
            .order_by(CaseComment.created_at, CaseComment.surrogate_id)
        )
        result = await self.session.execute(statement)
        rows = result.tuples().all()
        return typing_cast(list[tuple[CaseComment, User | None]], rows)

    async def list_comments(self, case: Case) -> list[CaseCommentRead]:
        """List all comments for a case as a flat compatibility view."""
        rows = await self._list_comment_rows(case_id=case.id)
        return await self._serialize_comment_rows(rows)

    async def list_comment_threads(self, case: Case) -> list[CaseCommentThreadRead]:
        """List comments grouped by top-level thread."""
        await self._require_replies_entitlement()
        rows = await self._list_comment_rows(case_id=case.id)
        serialized_comments = await self._serialize_comment_rows(rows)
        threads_by_id: dict[uuid.UUID, CaseCommentThreadRead] = {}
        ordered_threads: list[CaseCommentThreadRead] = []

        for (comment, _), serialized in zip(rows, serialized_comments, strict=True):
            if comment.parent_id is None:
                if (thread := threads_by_id.get(comment.id)) is not None:
                    if thread.comment.parent_id is not None:
                        thread.replies.insert(0, thread.comment)
                        thread.reply_count = len(thread.replies)
                    thread.comment = serialized
                    if comment.updated_at > thread.last_activity_at:
                        thread.last_activity_at = comment.updated_at
                    continue

                thread = CaseCommentThreadRead(
                    comment=serialized,
                    replies=[],
                    reply_count=0,
                    last_activity_at=comment.updated_at,
                )
                threads_by_id[comment.id] = thread
                ordered_threads.append(thread)
                continue

            if (thread := threads_by_id.get(comment.parent_id)) is None:
                fallback_thread = CaseCommentThreadRead(
                    comment=serialized,
                    replies=[],
                    reply_count=0,
                    last_activity_at=comment.updated_at,
                )
                threads_by_id[comment.parent_id] = fallback_thread
                ordered_threads.append(fallback_thread)
                continue

            thread.replies.append(serialized)
            thread.reply_count += 1
            if comment.updated_at > thread.last_activity_at:
                thread.last_activity_at = comment.updated_at

        return ordered_threads

    async def get_comment_thread(
        self, comment_id: uuid.UUID
    ) -> CaseCommentThreadRead | None:
        """Get the containing thread for a comment ID."""
        await self._require_replies_entitlement()
        if (comment := await self.get_comment(comment_id)) is None:
            return None

        thread_root_id = comment.parent_id or comment.id
        rows = await self._list_comment_rows(
            case_id=comment.case_id,
            thread_root_id=thread_root_id,
        )
        if not rows:
            return None

        serialized_comments = await self._serialize_comment_rows(rows)

        thread_comment: CaseCommentRead | None = None
        replies: list[CaseCommentRead] = []
        last_activity_at: datetime | None = None

        for (row_comment, _), serialized in zip(rows, serialized_comments, strict=True):
            if row_comment.id == thread_root_id:
                thread_comment = serialized
            else:
                replies.append(serialized)
            if last_activity_at is None or row_comment.updated_at > last_activity_at:
                last_activity_at = row_comment.updated_at

        if thread_comment is None or last_activity_at is None:
            return None

        return CaseCommentThreadRead(
            comment=thread_comment,
            replies=replies,
            reply_count=len(replies),
            last_activity_at=last_activity_at,
        )

    async def _require_replies_entitlement(self) -> None:
        """Require case add-ons entitlement for reply/thread capabilities."""
        if not await self.has_entitlement(Entitlement.CASE_ADDONS):
            raise EntitlementRequired(Entitlement.CASE_ADDONS.value)

    async def _validate_parent_comment(
        self,
        *,
        case: Case,
        parent_id: uuid.UUID | None,
    ) -> None:
        """Validate one-level reply threading constraints."""
        if parent_id is None:
            return
        if (parent := await self.get_comment(parent_id)) is None:
            raise TracecatValidationError("Parent comment not found")
        if parent.case_id != case.id or parent.workspace_id != self.workspace_id:
            raise TracecatValidationError("Parent comment must belong to the same case")
        if parent.parent_id is not None:
            raise TracecatValidationError("Replies cannot have replies")
        if parent.deleted_at is not None:
            raise TracecatValidationError("Cannot reply to a deleted comment")

    async def _persist_comment_mentions(
        self,
        *,
        comment: CaseComment,
        content: str,
    ) -> list[MentionToken]:
        """Persist and return mentions of live agents and workspace members.

        Tokens naming anything else (a deleted agent, a user outside the
        workspace) stay plain text: they get no row and nobody is notified.
        """
        unique_tokens: list[MentionToken] = []
        seen_targets: set[tuple[MentionTargetType, uuid.UUID]] = set()
        for token in parse_mentions(content):
            target_key = (token.target_type, token.target_id)
            if target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            unique_tokens.append(token)

        agent_ids: set[uuid.UUID] = {
            token.target_id
            for token in unique_tokens
            if token.target_type == MentionTargetType.AGENT
        }
        user_ids: set[uuid.UUID] = {
            token.target_id
            for token in unique_tokens
            if token.target_type == MentionTargetType.USER
        }
        live_targets: set[tuple[MentionTargetType, uuid.UUID]] = set()
        if agent_ids:
            live_agent_ids = await self.session.scalars(
                select(AgentPreset.id).where(
                    AgentPreset.workspace_id == self.workspace_id,
                    AgentPreset.id.in_(agent_ids),
                    AgentPreset.deleted_at.is_(None),
                )
            )
            live_targets.update(
                (MentionTargetType.AGENT, id_) for id_ in live_agent_ids
            )
        if user_ids:
            member_ids = await self.session.scalars(
                select(Membership.user_id).where(
                    Membership.workspace_id == self.workspace_id,
                    Membership.user_id.in_(user_ids),
                )
            )
            live_targets.update((MentionTargetType.USER, id_) for id_ in member_ids)

        persisted = [
            token
            for token in unique_tokens
            if (token.target_type, token.target_id) in live_targets
        ]
        for token in persisted:
            self.session.add(
                CaseCommentMention(
                    workspace_id=self.workspace_id,
                    case_id=comment.case_id,
                    comment_id=comment.id,
                    target_type=token.target_type,
                    target_id=token.target_id,
                    label=token.label,
                )
            )
        return persisted

    async def _record_user_mentions(
        self, *, case: Case, comment: CaseComment, user_ids: list[uuid.UUID]
    ) -> None:
        """Add the ``user_mentioned`` event and queue the inbox notification.

        Both join the comment's transaction, so they exist only if it commits.
        """
        await CaseEventsService(session=self.session, role=self.role).create_event(
            case=case,
            event=UserMentionedEvent(
                comment_id=comment.id,
                parent_id=comment.parent_id,
                thread_root_id=self._thread_root_id(
                    comment_id=comment.id, parent_id=comment.parent_id
                ),
                user_ids=user_ids,
            ),
        )
        await enqueue_notification(
            self.session,
            workspace_id=self.workspace_id,
            notification_type=CASE_USER_MENTIONED,
            payload=UserMentionedPayload(
                case_id=case.id, comment_id=comment.id, user_ids=user_ids
            ),
            actor=current_actor_identity(self.role),
        )

    async def _can_invoke_comment_agents(self) -> bool:
        """Return whether this actor may turn a persisted mention into a run.

        Mention facts belong to the comment and persist even when execution is
        unavailable. Entitlements and scopes therefore gate invocation rows,
        not comment creation.
        """
        user_scopes = self.role.scopes or frozenset()
        return (
            not get_missing_scopes(user_scopes, {"agent:execute"})
            and await self.has_entitlement(Entitlement.AGENT_ADDONS)
            and await self.has_entitlement(Entitlement.CASE_ADDONS)
        )

    @require_scope("case:update")
    async def create_comment(
        self, case: Case, params: CaseCommentCreate
    ) -> CaseComment:
        """Create a new comment on a case.

        Args:
            case: The case to comment on
            params: The comment parameters

        Returns:
            The created comment
        """
        comment_id = uuid.uuid4()
        workflow: CommentRunTarget | None = None
        workflow_status: CaseCommentWorkflowStatus | None = None
        wf_exec_id: str | None = None
        if params.workflow_id is not None or params.response_action_id is not None:
            await self._require_replies_entitlement()
            await self._require_workflow_execute_scope()
            workflow = await self._get_comment_run_target(
                response_action_id=params.response_action_id,
                workflow_id=params.workflow_id,
            )
            workflow_status = CaseCommentWorkflowStatus.RUNNING
            wf_exec_id = generate_exec_id(WorkflowUUID.new(workflow.id))

        audit_data = self._comment_audit_data(
            case_id=case.id,
            comment_id=comment_id,
            parent_id=params.parent_id,
            workflow=workflow,
            wf_exec_id=wf_exec_id,
            workflow_status=workflow_status,
        )
        await self._audit_comment_event(
            action="create",
            comment_id=comment_id,
            status=AuditEventStatus.ATTEMPT,
            data=audit_data,
        )

        try:
            if params.parent_id is not None:
                await self._require_replies_entitlement()
            await self._validate_parent_comment(case=case, parent_id=params.parent_id)
            comment = CaseComment(
                id=comment_id,
                workspace_id=self.workspace_id,
                case_id=case.id,
                content=params.content,
                parent_id=params.parent_id,
                user_id=self.role.user_id,
                workflow_id=workflow.id if workflow is not None else None,
                workflow_title=workflow.title if workflow is not None else None,
                workflow_alias=workflow.alias if workflow is not None else None,
                workflow_action_name=(
                    workflow.action_name if workflow is not None else None
                ),
                workflow_wf_exec_id=wf_exec_id,
                workflow_status=workflow_status.value
                if workflow_status is not None
                else None,
            )

            self.session.add(comment)
            mentions = await self._persist_comment_mentions(
                comment=comment, content=params.content
            )
            await self.session.flush()
            invocations = (
                await CaseCommentAgentInvocationService(
                    session=self.session, role=self.role
                ).create_pending_for_comment(comment.id)
                if any(
                    mention.target_type == MentionTargetType.AGENT
                    for mention in mentions
                )
                and await self._can_invoke_comment_agents()
                else []
            )
            invoke_comment_agent_turns_after_commit(
                self.session,
                invocation_ids=[invocation.id for invocation in invocations],
                role=self.role,
            )
            comment_workflow = (
                CaseCommentWorkflowTrigger(
                    workflow_id=workflow.id,
                    response_action_id=workflow.action_response_action_id,
                    case_activity_response_action_id=workflow.response_action_id,
                    wf_exec_id=wf_exec_id,
                    comment_id=comment.id,
                    parent_id=comment.parent_id,
                    comment=comment.content,
                    triggered_by_type=self.role.type,
                    triggered_by_user_id=self.role.user_id,
                    triggered_by_service_id=self.role.service_id,
                )
                if workflow is not None and wf_exec_id is not None
                else None
            )
            await CaseEventsService(session=self.session, role=self.role).create_event(
                case=case,
                event=self._comment_event(
                    comment_id=comment.id,
                    parent_id=comment.parent_id,
                    content=comment.content,
                ),
                comment_workflow=comment_workflow,
            )
            mentioned_user_ids = [
                mention.target_id
                for mention in mentions
                if mention.target_type == MentionTargetType.USER
            ]
            if mentioned_user_ids:
                await self._record_user_mentions(
                    case=case, comment=comment, user_ids=mentioned_user_ids
                )
            if workflow is not None and wf_exec_id is not None:
                await audit_comment_workflow_execution(
                    self.session,
                    self.role,
                    status=AuditEventStatus.ATTEMPT,
                    workflow_id=workflow.id,
                    case_id=case.id,
                    comment_id=comment.id,
                    parent_id=comment.parent_id,
                    wf_exec_id=wf_exec_id,
                )
            await self.agent_session_interactions.record_from_context(
                case_id=case.id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )
            await self.session.commit()
            await self.session.refresh(comment)
        except Exception:
            await self._audit_comment_event(
                action="create",
                comment_id=comment_id,
                status=AuditEventStatus.FAILURE,
                data=audit_data,
            )
            raise

        await self._audit_comment_success_event(
            action="create",
            comment_id=comment_id,
            data=audit_data,
        )
        return comment

    @require_scope("case:update")
    async def _lock_comment(self, comment: CaseComment) -> Case:
        """Lock a comment's case, then the comment, and reread the comment.

        The case first, as a case delete takes them, so the two can't
        deadlock. Holding the comment means a concurrent edit or delete has
        committed, so the content recorded as replaced is the current one.

        Args:
            comment: The comment; reloaded in place.

        Returns:
            The comment's case.

        Raises:
            TracecatNotFoundError: If the case or the comment is gone.
        """
        case = await self.session.scalar(
            select(Case)
            .where(Case.workspace_id == self.workspace_id, Case.id == comment.case_id)
            .with_for_update(key_share=True)
        )
        if case is None:
            raise TracecatNotFoundError(f"Case {comment.case_id} not found")
        locked = await self.session.scalar(
            select(CaseComment)
            .where(
                CaseComment.workspace_id == self.workspace_id,
                CaseComment.id == comment.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            raise TracecatNotFoundError(f"Comment {comment.id} not found")
        return case

    async def update_comment(
        self,
        comment: CaseComment,
        params: CaseCommentUpdate,
    ) -> CaseComment:
        """Update an existing comment.

        Args:
            comment: The comment to update
            params: The updated comment parameters

        Returns:
            The updated comment

        Raises:
            TracecatNotFoundError: If the comment doesn't exist
            TracecatAuthorizationError: If the user doesn't own the comment
        """
        audit_data = self._comment_audit_data(
            case_id=comment.case_id,
            comment_id=comment.id,
            parent_id=comment.parent_id,
        )
        await self._audit_comment_event(
            action="update",
            comment_id=comment.id,
            status=AuditEventStatus.ATTEMPT,
            data=audit_data,
        )

        try:
            case = await self._lock_comment(comment)
            if self.role.user_id is None or comment.user_id != self.role.user_id:
                raise TracecatAuthorizationError("You cannot update this comment")
            if comment.deleted_at is not None:
                raise TracecatValidationError("Deleted comments cannot be updated")
            if comment.workflow_id is not None:
                raise TracecatValidationError(
                    "Workflow-backed comments cannot be edited"
                )
            if "parent_id" in params.model_fields_set:
                raise TracecatValidationError(
                    "Changing a comment parent is not supported"
                )
            if "content" not in params.model_fields_set:
                await self._audit_comment_event(
                    action="update",
                    comment_id=comment.id,
                    status=AuditEventStatus.SUCCESS,
                    data=audit_data,
                )
                return comment
            if params.content is None:
                raise TracecatValidationError("Comment content is required")
            old_content = comment.content
            comment.content = params.content
            comment.last_edited_at = datetime.now(UTC)
            await CaseEventsService(session=self.session, role=self.role).create_event(
                case=case,
                event=self._comment_updated_event(
                    comment_id=comment.id,
                    parent_id=comment.parent_id,
                    old_content=old_content,
                    new_content=comment.content,
                ),
            )
            await self.agent_session_interactions.record_from_context(
                case_id=comment.case_id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )
            await self.session.commit()
            await self.session.refresh(comment)
        except Exception:
            await self._audit_comment_event(
                action="update",
                comment_id=comment.id,
                status=AuditEventStatus.FAILURE,
                data=audit_data,
            )
            raise

        await self._audit_comment_success_event(
            action="update",
            comment_id=comment.id,
            data=audit_data,
        )
        return comment

    @require_scope("case:delete")
    async def delete_comment(self, comment: CaseComment) -> None:
        """Delete a comment.

        Args:
            case: The case the comment belongs to
            comment_id: The ID of the comment to delete

        Any role with ``case:delete`` (workspace admins, org owners/admins and
        workflows) may delete any comment, not just its own. Deletion is always
        soft: the row is kept with ``deleted_at`` set and hidden from comment
        listings, and the case event records the comment author.
        """
        case = await self._lock_comment(comment)
        if comment.deleted_at is not None:
            return

        delete_mode: Literal["soft", "hard"] = "soft"
        delete_audit_data = self._comment_audit_data(
            case_id=comment.case_id,
            comment_id=comment.id,
            parent_id=comment.parent_id,
            delete_mode=delete_mode,
            author_id=comment.user_id,
        )
        await self._audit_comment_event(
            action="delete",
            comment_id=comment.id,
            status=AuditEventStatus.ATTEMPT,
            data=delete_audit_data,
        )

        try:
            comment.deleted_at = datetime.now(UTC)
            await CaseEventsService(session=self.session, role=self.role).create_event(
                case=case,
                event=self._comment_deleted_event(
                    comment_id=comment.id,
                    parent_id=comment.parent_id,
                    delete_mode=delete_mode,
                    author_id=comment.user_id,
                    content=comment.content,
                ),
            )
            await self.session.commit()
        except Exception:
            await self._audit_comment_event(
                action="delete",
                comment_id=comment.id,
                status=AuditEventStatus.FAILURE,
                data=delete_audit_data,
            )
            raise

        await self._audit_comment_success_event(
            action="delete",
            comment_id=comment.id,
            data=delete_audit_data,
        )


class CaseTasksService(BaseWorkspaceService):
    """Service for managing case tasks."""

    service_name = "case_tasks"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.agent_session_interactions = CaseAgentSessionInteractionService(
            session=self.session,
            role=self.role,
        )

    async def list_tasks(self, case_id: uuid.UUID) -> Sequence[CaseTask]:
        """List all tasks for a case.

        Args:
            case_id: The ID of the case to get tasks for

        Returns:
            A sequence of tasks for the case, ordered by priority (highest first) then creation date
        """
        statement = (
            select(CaseTask)
            .where(
                CaseTask.workspace_id == self.workspace_id,
                CaseTask.case_id == case_id,
            )
            .order_by(
                CaseTask.priority.desc(),
                cast(CaseTask.created_at, sa.DateTime),
            )
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_task(self, task_id: uuid.UUID) -> CaseTask:
        """Get a task by ID.

        Args:
            task_id: The ID of the task to get

        Returns:
            The task

        Raises:
            TracecatNotFoundError: If the task is not found
        """
        statement = select(CaseTask).where(
            CaseTask.workspace_id == self.workspace_id,
            CaseTask.id == task_id,
        )
        result = await self.session.execute(statement)
        task = result.scalars().first()
        if not task:
            raise TracecatNotFoundError(f"Task {task_id} not found")
        return task

    async def _validate_default_trigger_values(
        self,
        workflow_id: uuid.UUID | None,
        default_trigger_values: dict[str, Any],
    ) -> None:
        """Validate default_trigger_values against workflow's expects schema.

        Args:
            workflow_id: The workflow ID to validate against
            default_trigger_values: The trigger values to validate

        Raises:
            TracecatNotFoundError: If the workflow is not found
            TracecatValidationError: If values don't match schema
        """

        if not workflow_id:
            raise TracecatValidationError(
                "Cannot set default_trigger_values without a response action"
            )
        # Fetch workflow
        stmt = select(Workflow).where(
            Workflow.workspace_id == self.workspace_id,
            Workflow.id == workflow_id,
        )
        result = await self.session.execute(stmt)
        workflow = result.scalars().first()

        if not workflow:
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")

        # Skip validation if workflow has no expects schema
        if not workflow.expects:
            return

        expects_schema = {
            field_name: ExpectedField.model_validate(field_schema)
            for field_name, field_schema in workflow.expects.items()
        }

        validator = create_expectation_model(
            expects_schema, model_name="DefaultTriggerValuesValidator"
        )

        try:
            validator(**default_trigger_values)
        except ValidationError as e:
            raise TracecatValidationError(
                f"Invalid default_trigger_values for workflow '{workflow.title}': {e}"
            ) from e

    async def _resolve_response_action(
        self,
        *,
        response_action_id: uuid.UUID | str | None,
        workflow_id: AnyWorkflowID | None,
    ) -> ResponseAction | None:
        """Return the response action a task asks for; only response actions attach."""
        service = ResponseActionsService(self.session, role=self.role)
        if response_action_id is not None:
            return await service.get_response_action(response_action_id)
        if workflow_id is not None:
            return await service.require_for_workflow(workflow_id)
        return None

    async def _validate_response_action_values(
        self, response_action: ResponseAction | None, values: dict[str, Any]
    ) -> None:
        """Validate default values; an action's arguments are checked when it runs."""
        if response_action is not None and response_action.workflow_id is None:
            return
        await self._validate_default_trigger_values(
            response_action.workflow_id if response_action is not None else None, values
        )

    @require_scope("case:create")
    async def create_task(self, case_id: uuid.UUID, params: CaseTaskCreate) -> CaseTask:
        """Create a new task for a case.

        Args:
            case_id: The ID of the case to create a task for
            params: The task parameters

        Returns:
            The created task

        Raises:
            TracecatNotFoundError: If the case is not found in the current workspace
        """
        statement = select(Case).where(
            Case.workspace_id == self.workspace_id,
            Case.id == case_id,
        )
        result = await self.session.execute(statement)
        case = result.scalars().first()
        if not case:
            raise TracecatNotFoundError(f"Case {case_id} not found")

        response_action = await self._resolve_response_action(
            response_action_id=params.response_action_id, workflow_id=params.workflow_id
        )
        # workflow_id stays written for app versions that predate response actions
        workflow_uuid = (
            response_action.workflow_id if response_action is not None else None
        )

        if params.default_trigger_values:
            await self._validate_response_action_values(
                response_action, params.default_trigger_values
            )

        await _validate_case_assignee(
            self.session, params.assignee_id, workspace_id=self.workspace_id
        )

        task = CaseTask(
            workspace_id=self.workspace_id,
            case_id=case_id,
            title=params.title,
            description=params.description,
            priority=params.priority,
            status=params.status,
            assignee_id=params.assignee_id,
            workflow_id=workflow_uuid,
            response_action_id=response_action.id
            if response_action is not None
            else None,
            default_trigger_values=params.default_trigger_values,
        )
        self.session.add(task)
        # Flush to get task ID before emitting event
        await self.session.flush()

        # Emit task created event
        events_svc = CaseEventsService(session=self.session, role=self.role)
        await events_svc.create_event(
            case=case,
            event=TaskCreatedEvent(
                task_id=task.id,
                title=task.title,
                task=CaseTaskSnapshot.model_validate(task),
            ),
        )

        # Update parent case's updated_at timestamp
        case.updated_at = datetime.now(UTC)

        await self.agent_session_interactions.record_from_context(
            case_id=case.id,
            operation=CaseAgentSessionInteractionOperation.UPDATE,
        )
        await self.session.commit()
        await self.session.refresh(task)
        return task

    @require_scope("case:update")
    async def update_task(self, task_id: uuid.UUID, params: CaseTaskUpdate) -> CaseTask:
        """Update a task.

        Args:
            task_id: The ID of the task to update
            params: The task update parameters

        Returns:
            The updated task

        Raises:
            TracecatNotFoundError: If the task is not found
        """
        case_id = await self.session.scalar(
            select(CaseTask.case_id).where(
                CaseTask.workspace_id == self.workspace_id, CaseTask.id == task_id
            )
        )
        if case_id is None:
            raise TracecatNotFoundError(f"Task {task_id} not found")
        # The case before the task, as delete_task takes them, so an edit and
        # a delete of one task can't deadlock. Edits of a case's tasks queue
        # here too, so each event's old values are the committed ones.
        case = await self.session.scalar(
            select(Case)
            .where(Case.workspace_id == self.workspace_id, Case.id == case_id)
            .with_for_update(key_share=True)
        )
        if case is None:
            raise TracecatNotFoundError(f"Case {case_id} not found")
        # Reloaded after the lock: a delete or edit that held it has landed.
        task = await self.session.scalar(
            select(CaseTask)
            .where(CaseTask.workspace_id == self.workspace_id, CaseTask.id == task_id)
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise TracecatNotFoundError(f"Task {task_id} not found")
        events_svc = CaseEventsService(session=self.session, role=self.role)

        # Update only provided fields and emit events
        set_fields = params.model_dump(exclude_unset=True)

        # Status change
        if (new_status := set_fields.pop("status", None)) is not None:
            old_status = task.status
            if old_status != new_status:
                task.status = new_status
                await events_svc.create_event(
                    case=case,
                    event=TaskStatusChangedEvent(
                        task_id=task.id,
                        title=task.title,
                        old=old_status,
                        new=new_status,
                    ),
                )

        # Assignee change
        if "assignee_id" in set_fields:
            new_assignee = set_fields.pop("assignee_id")
            old_assignee = task.assignee_id
            if old_assignee != new_assignee:
                await _validate_case_assignee(
                    self.session, new_assignee, workspace_id=self.workspace_id
                )
                task.assignee_id = new_assignee
                await events_svc.create_event(
                    case=case,
                    event=TaskAssigneeChangedEvent(
                        task_id=task.id,
                        title=task.title,
                        old=old_assignee,
                        new=new_assignee,
                    ),
                )

        # Priority change
        if (new_priority := set_fields.pop("priority", None)) is not None:
            old_priority = task.priority
            if old_priority != new_priority:
                task.priority = new_priority
                await events_svc.create_event(
                    case=case,
                    event=TaskPriorityChangedEvent(
                        task_id=task.id,
                        title=task.title,
                        old=old_priority,
                        new=new_priority,
                    ),
                )

        # Title, description, response action and its inputs share one event.
        changes: list[FieldDiff] = []

        # Response action change - handled separately to allow clearing (setting to None)
        response_action = task.response_action
        if (
            "response_action_id" in params.model_fields_set
            or "workflow_id" in params.model_fields_set
        ):
            old_wfid = task.workflow_id
            response_action = await self._resolve_response_action(
                response_action_id=params.response_action_id,
                workflow_id=params.workflow_id,
            )
            new_wfid = (
                response_action.workflow_id if response_action is not None else None
            )

            # Validate existing default_trigger_values against the new target
            # unless this request replaces them (those are validated below)
            if (
                response_action is not None
                and task.default_trigger_values
                and "default_trigger_values" not in params.model_fields_set
            ):
                await self._validate_response_action_values(
                    response_action, task.default_trigger_values
                )

            new_action_id = response_action.id if response_action is not None else None
            if task.response_action_id != new_action_id:
                changes.append(
                    FieldDiff(
                        field="response_action_id",
                        old=task.response_action_id,
                        new=new_action_id,
                    )
                )
            task.response_action_id = new_action_id
            if old_wfid != new_wfid:
                task.workflow_id = new_wfid
                await events_svc.create_event(
                    case=case,
                    event=TaskWorkflowChangedEvent(
                        task_id=task.id,
                        title=task.title,
                        old=WorkflowUUID.new(old_wfid) if old_wfid else None,
                        new=WorkflowUUID.new(new_wfid) if new_wfid else None,
                    ),
                )

        # default_trigger_values change - validate against the current target
        if "default_trigger_values" in params.model_fields_set:
            new_default_values = set_fields.pop("default_trigger_values", None)
            if new_default_values:
                await self._validate_response_action_values(
                    response_action, new_default_values
                )
            if not json_equal(task.default_trigger_values, new_default_values):
                changes.append(
                    FieldDiff(
                        field="default_trigger_values",
                        old=task.default_trigger_values,
                        new=new_default_values,
                    )
                )
                task.default_trigger_values = new_default_values
                # The ORM compares with ==, which takes 1 and true as equal.
                flag_modified(task, "default_trigger_values")

        if (new_title := set_fields.pop("title", None)) is not None:
            if task.title != new_title:
                changes.append(FieldDiff(field="title", old=task.title, new=new_title))
            task.title = new_title

        if (new_desc := set_fields.pop("description", None)) is not None:
            if task.description != new_desc:
                changes.append(
                    FieldDiff(field="description", old=task.description, new=new_desc)
                )
            task.description = new_desc

        if changes:
            await events_svc.create_event(
                case=case,
                event=TaskUpdatedEvent(
                    task_id=task.id,
                    title=task.title,
                    changes=changes,
                ),
            )

        # Update parent case's updated_at timestamp
        case.updated_at = datetime.now(UTC)

        await self.agent_session_interactions.record_from_context(
            case_id=case.id,
            operation=CaseAgentSessionInteractionOperation.UPDATE,
        )
        await self.session.commit()
        await self.session.refresh(task)
        return task

    @require_scope("case:delete")
    async def delete_task(self, task_id: uuid.UUID) -> None:
        """Delete a task.

        Args:
            task_id: The ID of the task to delete

        Raises:
            TracecatNotFoundError: If the task is not found
            TracecatValidationError: If the task comes from the case's type
        """
        case_id = await self.session.scalar(
            select(CaseTask.case_id).where(
                CaseTask.workspace_id == self.workspace_id, CaseTask.id == task_id
            )
        )
        if case_id is None:
            raise TracecatNotFoundError(f"Task {task_id} not found")
        # The case first, then the task: the order a case delete takes them
        # (the case, then its cascade to the tasks), so the two can't
        # deadlock. FOR NO KEY UPDATE allows updating the case below and
        # waits for a delete's FOR UPDATE.
        case = await self.session.scalar(
            select(Case)
            .where(Case.workspace_id == self.workspace_id, Case.id == case_id)
            .with_for_update(key_share=True)
        )
        if case is None:
            raise TracecatNotFoundError(f"Case {case_id} not found")
        # Locked and reloaded, so an update in flight lands before the final
        # snapshot below and one that comes later waits for the delete.
        task = await self.session.scalar(
            select(CaseTask)
            .where(CaseTask.workspace_id == self.workspace_id, CaseTask.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise TracecatNotFoundError(f"Task {task_id} not found")
        events_svc = CaseEventsService(session=self.session, role=self.role)

        # Emit delete event before deleting to capture title
        await events_svc.create_event(
            case=case,
            event=TaskDeletedEvent(
                task_id=task.id,
                title=task.title,
                task=CaseTaskSnapshot.model_validate(task),
            ),
        )

        # Update parent case's updated_at timestamp
        case.updated_at = datetime.now(UTC)

        await self.session.delete(task)
        await self.agent_session_interactions.record_from_context(
            case_id=case.id,
            operation=CaseAgentSessionInteractionOperation.UPDATE,
        )
        await self.session.commit()
