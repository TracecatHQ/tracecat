from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple, cast

import sqlalchemy as sa
import yaml
from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import selectinload
from temporalio import activity

from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.audit.logger import AuditEventDetails, audit_log
from tracecat.authz.controls import has_scope, require_scope
from tracecat.case_types.references import ensure_workflows_not_referenced
from tracecat.cases.event_schemas import (
    CaseEventVariant,
    FieldDiff,
    TaskUpdatedEvent,
    TaskWorkflowChangedEvent,
)
from tracecat.cases.events import CaseEventsService
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.types import BUILTIN_NAME_PREFIX
from tracecat.contexts import ctx_logical_time
from tracecat.db.models import (
    Action,
    CaseTask,
    CaseTrigger,
    Form,
    ResponseAction,
    Schedule,
    Webhook,
    Workflow,
    WorkflowDefinition,
    WorkflowTag,
    WorkflowTagLink,
)
from tracecat.dsl.action import materialize_context
from tracecat.dsl.common import (
    DSLEntrypoint,
    DSLInput,
    build_action_statements_from_actions,
    edge_components_from_dep,
    expects_key_order,
)
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.schemas import (
    DSLConfig,
    ExecutionContext,
    FixedActionResult,
    RunContext,
)
from tracecat.dsl.validation import normalize_trigger_inputs
from tracecat.dsl.view import RFGraph
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    TracecatNotFoundError,
    TracecatValidationError,
    WorkflowAliasResolutionError,
)
from tracecat.expressions.eval import eval_templated_object
from tracecat.forms.storage import delete_file_blobs, lock_forms_for_deletion
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import (
    LEGACY_WF_ID_PATTERN,
    WF_ID_SHORT_PATTERN,
    WorkflowExecutionID,
    WorkflowUUID,
    exec_id_to_parts,
)
from tracecat.managed_resources.guard import (
    bypass_active,
    ensure_unmanaged,
    hold_for_customer_write,
)
from tracecat.pagination import (
    BaseCursorPaginator,
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.service import BaseWorkspaceService
from tracecat.temporal.errors import raise_application_error_from_classification
from tracecat.validation.schemas import (
    DSLValidationResult,
    ValidationDetail,
    ValidationResult,
    ValidationResultType,
)
from tracecat.validation.service import validate_dsl
from tracecat.webhooks import service as webhook_service
from tracecat.workflow.actions.schemas import (
    ActionControlFlow,
    ActionEdge,
    validate_control_flows,
)
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.executions.enums import ExecutionType, TriggerType
from tracecat.workflow.executions.rerun import (
    WorkflowRerunPlan,
    WorkflowRerunResponse,
    invalid_requested_refs,
    match_rerun_actions,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.graph.service import WorkflowGraphService
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.layout import (
    WorkflowActionLayoutInput,
    auto_generate_layout,
)
from tracecat.workflow.management.schemas import (
    ExternalWorkflowDefinition,
    GetErrorHandlerWorkflowIDActivityInputs,
    GraphOperation,
    GraphOperationType,
    ResolveWorkflowAliasActivityInputs,
    WorkflowCreate,
    WorkflowDSLCreateResponse,
    WorkflowUpdate,
)
from tracecat.workflow.management.types import (
    WorkflowDefinitionMinimal,
    WorkflowTriggerSummaryMinimal,
    build_workflow_trigger_summary,
)
from tracecat.workflow.schedules import bridge
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workspace_sync.enums import SyncResourceType


class _ModelKey(NamedTuple):
    """Stable cross-environment identity of a model selection.

    ``catalog_id`` is a per-environment UUID; this ``(provider, name)`` pair is
    what correlates the same model across environments. Used as the cache key
    when re-mapping catalog ids on import.
    """

    provider: str
    name: str


@dataclass
class WorkflowPublishResult:
    """Outcome of publishing (committing) a workflow draft.

    ``version`` is the newly committed definition version on success, or ``None``
    when ``errors`` is non-empty. Callers render ``errors`` (correctable
    validation problems) rather than treating publish failure as an exception.
    """

    version: int | None
    errors: list[ValidationResult]

    @property
    def ok(self) -> bool:
        return self.version is not None and not self.errors


def is_reserved_workflow_alias(
    alias: str | None, *, current_alias: str | None = None
) -> bool:
    """Return True when ``alias`` claims the reserved ``tc_`` prefix unlawfully."""
    return (
        isinstance(alias, str)
        and alias != current_alias
        and content_pack_enabled()
        and not bypass_active()
        and alias.startswith(BUILTIN_NAME_PREFIX)
    )


def assert_workflow_alias_allowed(
    alias: str | None, *, current_alias: str | None = None
) -> None:
    """Raise ``TracecatValidationError`` if a customer write claims a ``tc_`` alias."""
    if is_reserved_workflow_alias(alias, current_alias=current_alias):
        raise TracecatValidationError(
            f"Workflow alias '{alias}' uses the reserved "
            f"'{BUILTIN_NAME_PREFIX}' prefix for built-in resources",
            detail={
                "code": "reserved_builtin_prefix",
                "prefix": BUILTIN_NAME_PREFIX,
            },
        )


class WorkflowsManagementService(BaseWorkspaceService):
    """Manages CRUD operations for Workflows."""

    service_name = "workflows"

    def _workflow_update_audit_details(
        self, workflow_id: WorkflowID, params: WorkflowUpdate
    ) -> AuditEventDetails:
        return AuditEventDetails(
            data={"changed_fields": sorted(params.model_fields_set)}
        )

    @staticmethod
    def _workflow_fields_from_dsl(dsl: DSLInput) -> dict[str, Any]:
        """Project runtime-relevant workflow fields from a DSLInput."""
        return {
            "title": dsl.title,
            "description": dsl.description,
            "expects": dsl.entrypoint.model_dump(mode="json").get("expects"),
            "expects_order": expects_key_order(dsl.entrypoint.expects),
            "returns": dsl.returns,
            "config": dsl.config.model_dump(),
            "error_handler": dsl.error_handler,
        }

    @staticmethod
    def _build_schedule_summary_subqueries() -> tuple[sa.Subquery, sa.Subquery]:
        """Build schedule summary subqueries for list endpoints."""
        schedule_count_subq = (
            select(
                Schedule.workflow_id.label("workflow_id"),
                sa.func.count(Schedule.id).label("online_schedule_count"),
            )
            .where(Schedule.status == "online")
            .group_by(Schedule.workflow_id)
            .subquery()
        )

        ranked_schedule_subq = select(
            Schedule.workflow_id.label("workflow_id"),
            Schedule.cron.label("schedule_cron"),
            Schedule.every.label("schedule_every"),
            sa.func.row_number()
            .over(
                partition_by=Schedule.workflow_id,
                order_by=(
                    sa.case((Schedule.status == "online", 0), else_=1).asc(),
                    Schedule.updated_at.desc(),
                    Schedule.id.desc(),
                ),
            )
            .label("row_num"),
        ).subquery()

        schedule_preview_subq = (
            select(
                ranked_schedule_subq.c.workflow_id,
                ranked_schedule_subq.c.schedule_cron,
                ranked_schedule_subq.c.schedule_every,
            )
            .where(ranked_schedule_subq.c.row_num == 1)
            .subquery()
        )

        return schedule_count_subq, schedule_preview_subq

    @staticmethod
    def _build_webhook_summary_subquery() -> sa.Subquery:
        """Build webhook summary subquery for list endpoints."""
        return (
            select(
                Webhook.workflow_id.label("workflow_id"),
                sa.func.bool_or(Webhook.status == "online").label("webhook_active"),
            )
            .group_by(Webhook.workflow_id)
            .subquery()
        )

    async def list_all_workflows(
        self, *, tags: list[str] | None = None, reverse: bool = False
    ) -> list[
        tuple[
            Workflow,
            WorkflowDefinitionMinimal | None,
            WorkflowTriggerSummaryMinimal | None,
        ]
    ]:
        """List workflows with their latest definitions and trigger summaries.

        Args:
            tags: Optional list of tag names to filter workflows by

        Returns:
            List of tuples containing workflow, latest definition metadata,
            and trigger summary metadata.
        """
        # Subquery to get the latest definition for each workflow
        latest_defn_subq = (
            select(
                WorkflowDefinition.workflow_id,
                sa.func.max(WorkflowDefinition.version).label("latest_version"),
            )
            .group_by(sa.cast(WorkflowDefinition.workflow_id, sa.UUID))
            .subquery()
        )

        schedule_count_subq, schedule_preview_subq = (
            self._build_schedule_summary_subqueries()
        )
        webhook_summary_subq = self._build_webhook_summary_subquery()

        # Main query selecting workflow with trigger summary and latest definition
        stmt = (
            select(
                Workflow,
                WorkflowDefinition.id,
                WorkflowDefinition.version,
                WorkflowDefinition.created_at,
                webhook_summary_subq.c.webhook_active,
                CaseTrigger.event_types.label("case_trigger_event_types"),
                schedule_count_subq.c.online_schedule_count,
                schedule_preview_subq.c.schedule_cron,
                schedule_preview_subq.c.schedule_every,
            )
            .where(Workflow.workspace_id == self.workspace_id)
            .outerjoin(
                latest_defn_subq,
                sa.cast(Workflow.id, sa.UUID) == latest_defn_subq.c.workflow_id,
            )
            .outerjoin(
                WorkflowDefinition,
                and_(
                    WorkflowDefinition.workflow_id == Workflow.id,
                    WorkflowDefinition.version == latest_defn_subq.c.latest_version,
                ),
            )
            .outerjoin(
                CaseTrigger,
                and_(
                    sa.cast(Workflow.id, sa.UUID) == CaseTrigger.workflow_id,
                    CaseTrigger.status == "online",
                ),
            )
            .outerjoin(
                webhook_summary_subq,
                sa.cast(Workflow.id, sa.UUID) == webhook_summary_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_count_subq,
                sa.cast(Workflow.id, sa.UUID) == schedule_count_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_preview_subq,
                sa.cast(Workflow.id, sa.UUID) == schedule_preview_subq.c.workflow_id,
            )
        )

        if reverse:
            stmt = stmt.order_by(
                Workflow.created_at.asc(),
                Workflow.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                Workflow.created_at.desc(),
                Workflow.id.desc(),
            )

        if tags:
            tag_set = set(tags)
            # Join through the WorkflowTagLink table to WorkflowTag table
            stmt = (
                stmt.join(
                    WorkflowTagLink,
                    sa.cast(Workflow.id, sa.UUID) == WorkflowTagLink.workflow_id,
                )
                .join(
                    WorkflowTag,
                    and_(
                        WorkflowTag.id == WorkflowTagLink.tag_id,
                        WorkflowTag.name.in_(tag_set),
                    ),
                )
                # Ensure we get distinct workflows when multiple tags match
                .distinct()
            )

        # Add eager loading for tags since they're accessed in the router
        stmt = stmt.options(selectinload(Workflow.tags))

        results = await self.session.execute(stmt)
        res = []
        for (
            workflow,
            defn_id,
            defn_version,
            defn_created,
            webhook_active,
            case_trigger_event_types,
            online_schedule_count,
            schedule_cron,
            schedule_every,
        ) in results.all():
            if all((defn_id, defn_version, defn_created)):
                latest_defn = WorkflowDefinitionMinimal(
                    id=defn_id,
                    version=defn_version,
                    created_at=defn_created,
                )
            else:
                latest_defn = None
            trigger_summary = build_workflow_trigger_summary(
                online_schedule_count=online_schedule_count,
                schedule_cron=schedule_cron,
                schedule_every=schedule_every,
                webhook_active=webhook_active,
                case_trigger_event_types=case_trigger_event_types,
            )
            res.append((workflow, latest_defn, trigger_summary))
        return res

    async def list_workflows(
        self,
        params: CursorPaginationParams,
        *,
        tags: list[str] | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> CursorPaginatedResponse[
        tuple[
            Workflow,
            WorkflowDefinitionMinimal | None,
            WorkflowTriggerSummaryMinimal | None,
        ]
    ]:
        """List workflows with cursor-based pagination.

        Args:
            params: Cursor pagination parameters
            tags: Optional list of tag names to filter workflows by

        Returns:
            CursorPaginatedResponse containing workflow rows with latest definition
            and trigger summary metadata.
        """

        # Subquery to get the latest definition for each workflow
        latest_defn_subq = (
            select(
                WorkflowDefinition.workflow_id,
                sa.func.max(WorkflowDefinition.version).label("latest_version"),
            )
            .group_by(sa.cast(WorkflowDefinition.workflow_id, sa.UUID))
            .subquery()
        )

        schedule_count_subq, schedule_preview_subq = (
            self._build_schedule_summary_subqueries()
        )
        webhook_summary_subq = self._build_webhook_summary_subquery()

        # Main query selecting workflow with trigger summary and latest definition
        stmt = (
            select(
                Workflow,
                WorkflowDefinition.id,
                WorkflowDefinition.version,
                WorkflowDefinition.created_at.label("defn_created_at"),
                webhook_summary_subq.c.webhook_active,
                CaseTrigger.event_types.label("case_trigger_event_types"),
                schedule_count_subq.c.online_schedule_count,
                schedule_preview_subq.c.schedule_cron,
                schedule_preview_subq.c.schedule_every,
            )
            .where(Workflow.workspace_id == self.workspace_id)
            .outerjoin(
                latest_defn_subq,
                sa.cast(Workflow.id, sa.UUID) == latest_defn_subq.c.workflow_id,
            )
            .outerjoin(
                WorkflowDefinition,
                and_(
                    WorkflowDefinition.workflow_id == Workflow.id,
                    WorkflowDefinition.version == latest_defn_subq.c.latest_version,
                ),
            )
            .outerjoin(
                CaseTrigger,
                and_(
                    sa.cast(Workflow.id, sa.UUID) == CaseTrigger.workflow_id,
                    CaseTrigger.status == "online",
                ),
            )
            .outerjoin(
                webhook_summary_subq,
                sa.cast(Workflow.id, sa.UUID) == webhook_summary_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_count_subq,
                sa.cast(Workflow.id, sa.UUID) == schedule_count_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_preview_subq,
                sa.cast(Workflow.id, sa.UUID) == schedule_preview_subq.c.workflow_id,
            )
        )

        if status is not None:
            stmt = stmt.where(Workflow.status == status)
        if search:
            search_pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Workflow.title.ilike(search_pattern),
                    Workflow.description.ilike(search_pattern),
                )
            )

        # Apply tag filtering if specified
        if tags:
            tag_set = set(tags)
            stmt = (
                stmt.join(
                    WorkflowTagLink,
                    sa.cast(Workflow.id, sa.UUID) == WorkflowTagLink.workflow_id,
                )
                .join(
                    WorkflowTag,
                    and_(
                        WorkflowTag.id == WorkflowTagLink.tag_id,
                        WorkflowTag.name.in_(tag_set),
                    ),
                )
                .distinct()
            )

        # Use cursor paginator for workflows
        paginator = BaseCursorPaginator(self.session)

        # Since we're selecting multiple columns, we need to handle pagination differently
        # Apply cursor filter manually for complex queries
        if params.cursor:
            cursor_data = paginator.decode_cursor(params.cursor)
            cursor_id = uuid.UUID(cursor_data.id)

            # Extract the sort value (created_at timestamp) from cursor
            cursor_sort_value = cursor_data.sort_value
            cursor_has_sort_value = (
                cursor_data.sort_column == "created_at"
                and cursor_sort_value is not None
            )

            if cursor_has_sort_value:
                # Workflows are sorted by created_at DESC (see line 260)
                # Descending order logic:
                if params.reverse:
                    # Going backward: get records after cursor in sort order
                    stmt = stmt.where(
                        sa.or_(
                            Workflow.created_at > cursor_sort_value,
                            sa.and_(
                                Workflow.created_at == cursor_sort_value,
                                Workflow.id > cursor_id,
                            ),
                        )
                    )
                else:
                    # Going forward: get records before cursor in sort order
                    stmt = stmt.where(
                        sa.or_(
                            Workflow.created_at < cursor_sort_value,
                            sa.and_(
                                Workflow.created_at == cursor_sort_value,
                                Workflow.id < cursor_id,
                            ),
                        )
                    )
            else:
                # Fallback for old-format cursors or cursors without sort value
                # Use ID-only filtering to maintain backward compatibility
                if params.reverse:
                    stmt = stmt.where(Workflow.id > cursor_id)
                else:
                    stmt = stmt.where(Workflow.id < cursor_id)

        # Apply ordering
        if params.reverse:
            stmt = stmt.order_by(Workflow.created_at.asc(), Workflow.id.asc())
        else:
            stmt = stmt.order_by(Workflow.created_at.desc(), Workflow.id.desc())

        # Fetch limit + 1 to determine if there are more items
        stmt = stmt.limit(params.limit + 1)

        # Add eager loading for tags since they're accessed in the router
        stmt = stmt.options(selectinload(Workflow.tags))

        results = await self.session.execute(stmt)
        raw_items = list(results.all())

        # Check if there are more items
        has_more = len(raw_items) > params.limit
        if has_more:
            raw_items = raw_items[: params.limit]

        # Process results into the expected format
        items = []
        for (
            workflow,
            defn_id,
            defn_version,
            defn_created,
            webhook_active,
            case_trigger_event_types,
            online_schedule_count,
            schedule_cron,
            schedule_every,
        ) in raw_items:
            if all((defn_id, defn_version, defn_created)):
                latest_defn = WorkflowDefinitionMinimal(
                    id=defn_id,
                    version=defn_version,
                    created_at=defn_created,
                )
            else:
                latest_defn = None
            trigger_summary = build_workflow_trigger_summary(
                online_schedule_count=online_schedule_count,
                schedule_cron=schedule_cron,
                schedule_every=schedule_every,
                webhook_active=webhook_active,
                case_trigger_event_types=case_trigger_event_types,
            )
            items.append((workflow, latest_defn, trigger_summary))

        # Generate cursors
        next_cursor = None
        prev_cursor = None

        if items:
            if has_more:
                last_workflow = items[-1][0]  # Get the workflow from the tuple
                next_cursor = paginator.encode_cursor(
                    last_workflow.id,
                    sort_column="created_at",
                    sort_value=last_workflow.created_at,
                )

            if params.cursor:
                first_workflow = items[0][0]  # Get the workflow from the tuple
                prev_cursor = paginator.encode_cursor(
                    first_workflow.id,
                    sort_column="created_at",
                    sort_value=first_workflow.created_at,
                )

        # If we were doing reverse pagination, swap the cursors and reverse items
        if params.reverse:
            items = list(reversed(items))
            next_cursor, prev_cursor = prev_cursor, next_cursor

        return CursorPaginatedResponse(
            items=items,
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=params.cursor is not None,
        )

    async def get_workflow(
        self,
        workflow_id: WorkflowID,
        *,
        for_update: bool = False,
        normalize: bool = True,
    ) -> Workflow | None:
        workflow_uuid = WorkflowUUID.new(workflow_id)
        statement = (
            select(Workflow)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_uuid,
            )
            .options(
                selectinload(Workflow.actions),
                selectinload(Workflow.webhook).options(selectinload(Webhook.api_key)),
                selectinload(Workflow.case_trigger),
                selectinload(Workflow.schedules),
            )
        )
        if for_update:
            statement = statement.with_for_update()
        result = await self.session.execute(statement)
        workflow = result.scalar_one_or_none()
        if workflow and normalize:
            commit = not for_update
            await self._ensure_workflow_system_resources(workflow, commit=commit)
            await self._reconcile_graph_object_with_actions(workflow, commit=commit)
        return workflow

    async def _ensure_workflow_system_resources(
        self, workflow: Workflow, *, commit: bool = True
    ) -> bool:
        """Create missing default webhook/case trigger rows for legacy workflows."""

        changed = False

        if workflow.webhook is None:
            webhook = Webhook(workspace_id=self.workspace_id)
            webhook.workflow = workflow
            workflow.webhook = webhook
            self.session.add(webhook)
            changed = True

        if workflow.case_trigger is None:
            await CaseTriggersService(
                session=self.session, role=self.role
            )._ensure_case_trigger_exists(WorkflowUUID.new(workflow.id), commit=False)
            changed = True

        if changed:
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
            await self.session.refresh(workflow, ["webhook", "case_trigger"])

        return changed

    async def _reconcile_graph_object_with_actions(
        self, workflow: Workflow, *, commit: bool = True
    ) -> bool:
        """Remove stale upstream edge references from actions.

        The graph layout is stored in action.upstream_edges and workflow trigger
        coordinates. When actions are deleted out-of-band (e.g. manual DB edits),
        their IDs may remain in upstream_edges of other actions. This method
        normalizes the edge lists by removing references to non-existent actions
        and invalid trigger IDs.

        Returns:
            bool: True if any changes were persisted, False otherwise.
        """

        await self.session.refresh(workflow, ["actions"])

        if not workflow.actions:
            return False

        valid_action_ids = {str(action.id) for action in workflow.actions}
        trigger_id = f"trigger-{workflow.id}"
        changed = False

        for action in workflow.actions:
            edges = action.upstream_edges or []
            filtered_edges: list[dict[str, Any]] = []

            for edge in edges:
                source_id = str(edge.get("source_id", ""))
                source_type = edge.get("source_type", "udf")

                if source_type == "trigger":
                    if source_id != trigger_id:
                        changed = True
                        continue
                elif source_type == "udf":
                    if source_id not in valid_action_ids:
                        changed = True
                        continue
                else:
                    changed = True
                    continue

                filtered_edges.append(edge)

            if filtered_edges != edges:
                action.upstream_edges = filtered_edges
                self.session.add(action)

        if changed:
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
            await self.session.refresh(workflow, ["actions"])

        return changed

    async def resolve_workflow_alias(
        self, alias: str, *, use_committed: bool = True
    ) -> WorkflowID | None:
        """Resolve a workflow alias to a workflow ID.

        Args:
            alias: The workflow alias to resolve.
            use_committed: If True, resolve from committed WorkflowDefinition aliases.
                           If False, resolve from draft Workflow aliases (for draft executions).
        """
        if use_committed:
            # For published executions: resolve from the current committed definition.
            statement = (
                select(WorkflowDefinition.workflow_id)
                .join(
                    Workflow,
                    and_(
                        Workflow.id == WorkflowDefinition.workflow_id,
                        Workflow.version == WorkflowDefinition.version,
                    ),
                )
                .where(
                    WorkflowDefinition.workspace_id == self.workspace_id,
                    WorkflowDefinition.alias == alias,
                )
                .order_by(
                    WorkflowDefinition.created_at.desc(),
                    WorkflowDefinition.workflow_id.desc(),
                )
                .limit(1)
            )
            result = await self.session.execute(statement)
            if res := result.scalar_one_or_none():
                return WorkflowUUID.new(res)

            # Legacy fallback for workflows without a current version pointer.
            statement = (
                select(WorkflowDefinition.workflow_id)
                .join(Workflow, Workflow.id == WorkflowDefinition.workflow_id)
                .where(
                    WorkflowDefinition.workspace_id == self.workspace_id,
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.version.is_(None),
                    WorkflowDefinition.alias == alias,
                )
                .order_by(WorkflowDefinition.version.desc())
                .limit(1)
            )
        else:
            # For draft executions: resolve from draft Workflow table
            statement = select(Workflow.id).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.alias == alias,
            )
        result = await self.session.execute(statement)
        res = result.scalar_one_or_none()
        return WorkflowUUID.new(res) if res else None

    @require_scope("workflow:update")
    @audit_log(
        resource_type="workflow",
        action="update",
        attempt_metadata=_workflow_update_audit_details,
    )
    async def update_workflow(
        self, workflow_id: WorkflowID, params: WorkflowUpdate
    ) -> Workflow:
        workflow_uuid = WorkflowUUID.new(workflow_id)
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=workflow_uuid,
        )
        set_fields = params.model_dump(exclude_unset=True)
        statement = select(Workflow).where(
            Workflow.workspace_id == self.workspace_id,
            Workflow.id == workflow_uuid,
        )
        result = await self.session.execute(statement)
        workflow = result.scalar_one()
        new_alias = set_fields.get("alias")
        if isinstance(new_alias, str):
            assert_workflow_alias_allowed(new_alias, current_alias=workflow.alias)
        if "object" in set_fields:
            graph = RFGraph.model_validate(set_fields["object"])
            normalized_graph = graph.normalize_action_ids()
            set_fields["object"] = normalized_graph.model_dump(
                by_alias=True, mode="json"
            )
        if "expects" in set_fields:
            workflow.expects_order = expects_key_order(set_fields["expects"])

        for key, value in set_fields.items():
            # Safe because params has been validated
            setattr(workflow, key, value)
        self.session.add(workflow)
        await self.session.commit()
        await self.session.refresh(workflow)
        return workflow

    async def _record_task_workflows_cleared(self, workflow_uuid: WorkflowUUID) -> None:
        """Record what deleting a workflow clears on case tasks.

        The delete sets the workflow of each task that runs it to null, and
        cascades to the workflow's response actions, which sets their tasks'
        response action to null. Both go through foreign keys, so without
        this the cases would lose them with no trace.
        """
        action_ids = select(ResponseAction.id).where(
            ResponseAction.workspace_id == self.workspace_id,
            ResponseAction.workflow_id == workflow_uuid,
        )
        tasks = await self.session.execute(
            select(
                CaseTask.case_id,
                CaseTask.id,
                CaseTask.title,
                CaseTask.workflow_id,
                CaseTask.response_action_id,
                CaseTask.response_action_id.in_(action_ids),
            )
            .where(
                CaseTask.workspace_id == self.workspace_id,
                or_(
                    CaseTask.workflow_id == workflow_uuid,
                    CaseTask.response_action_id.in_(action_ids),
                ),
            )
            .order_by(CaseTask.case_id, CaseTask.id)
            # Held until the delete, so no task changes between this read and
            # the values the delete clears.
            .with_for_update()
        )
        items: list[tuple[uuid.UUID, CaseEventVariant]] = []
        for (
            case_id,
            task_id,
            title,
            workflow_id,
            action_id,
            action_removed,
        ) in tasks.tuples():
            if workflow_id == workflow_uuid:
                items.append(
                    (
                        case_id,
                        TaskWorkflowChangedEvent(
                            task_id=task_id, title=title, old=workflow_uuid, new=None
                        ),
                    )
                )
            if action_removed:
                items.append(
                    (
                        case_id,
                        TaskUpdatedEvent(
                            task_id=task_id,
                            title=title,
                            changes=[
                                FieldDiff(
                                    field="response_action_id", old=action_id, new=None
                                )
                            ],
                        ),
                    )
                )
        await CaseEventsService(self.session, self.role).record_removed_values(items)

    @require_scope("workflow:delete")
    @audit_log(resource_type="workflow", action="delete")
    async def delete_workflow(self, workflow_id: WorkflowID) -> None:
        """Delete a workflow and clean up associated resources.

        This method ensures that Temporal schedules are properly deleted
        before the database cascade deletion occurs.
        """
        workflow_uuid = WorkflowUUID.new(workflow_id)
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=workflow_uuid,
        )
        # Locked so no case task can start using it before the delete.
        statement = (
            select(Workflow)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_uuid,
            )
            .with_for_update()
        )
        result = await self.session.execute(statement)
        workflow = result.scalar_one()

        await ensure_workflows_not_referenced(
            self.session,
            self.workspace_id,
            [workflow_uuid],
            show_names=has_scope(self.role.scopes or frozenset(), "case:read"),
        )

        # Clean up Temporal schedules before cascade deletion
        # This prevents orphaned schedules in Temporal
        schedule_service = WorkflowSchedulesService(self.session, role=self.role)
        schedules = await schedule_service.list_schedules(workflow_uuid)

        for schedule in schedules:
            try:
                await bridge.delete_schedule(schedule.id)
                self.logger.info(
                    "Deleted Temporal schedule during workflow cleanup",
                    schedule_id=schedule.id,
                    workflow_id=workflow_uuid,
                )
            except Exception as e:
                # Log but don't fail the entire workflow deletion
                self.logger.warning(
                    "Failed to delete Temporal schedule during workflow cleanup",
                    schedule_id=schedule.id,
                    workflow_id=workflow_uuid,
                    error=str(e),
                )

        # The cascade removes the form and its file rows. Their blobs are
        # deleted after the commit, best effort.
        form_file_keys = await lock_forms_for_deletion(
            self.session, self.workspace_id, Form.workflow_id == workflow_uuid
        )

        await self._record_task_workflows_cleared(workflow_uuid)
        # Now delete the workflow (cascade will handle database schedule cleanup)
        await self.session.delete(workflow)
        await self.session.commit()
        await delete_file_blobs(form_file_keys)

    @require_scope("workflow:create")
    @audit_log(resource_type="workflow", action="create", resource_id_attr="id")
    async def create_workflow(self, params: WorkflowCreate) -> Workflow:
        """Create a new workflow."""
        await hold_for_customer_write(self.session, self.workspace_id)
        now = datetime.now().strftime("%b %d, %Y, %H:%M:%S")
        title = params.title or now
        description = params.description or f"New workflow created {now}"

        # registry_lock will be resolved when workflow is committed with actions
        workflow = Workflow(
            title=title,
            description=description,
            workspace_id=self.workspace_id,
        )
        # When we create a workflow, we automatically create a webhook
        # Add the Workflow to the session first to generate an ID
        self.session.add(workflow)
        await self.session.flush()  # Flush to generate workflow.id
        await self.session.refresh(workflow)

        # Create and associate Webhook with the Workflow
        webhook = Webhook(
            workspace_id=self.workspace_id,
            # workflow_id=workflow.id,
        )
        webhook.workflow = workflow
        self.session.add(webhook)
        workflow.webhook = webhook

        case_trigger = CaseTrigger(
            workspace_id=self.workspace_id,
            workflow_id=workflow.id,
            status="offline",
            event_types=[],
            tag_filters=[],
        )
        case_trigger.workflow = workflow
        self.session.add(case_trigger)
        workflow.case_trigger = case_trigger

        await self.session.commit()
        await self.session.refresh(workflow)
        return workflow

    @require_scope("workflow:create")
    async def create_workflow_from_dsl(
        self, dsl_data: dict[str, Any], *, skip_secret_validation: bool = False
    ) -> WorkflowDSLCreateResponse:
        """Create a new workflow from a Tracecat DSL data object."""
        raw_alias = dsl_data.get("alias") if isinstance(dsl_data, dict) else None
        assert_workflow_alias_allowed(raw_alias if isinstance(raw_alias, str) else None)

        construction_errors: list[DSLValidationResult] = []
        dsl: DSLInput | None = None
        try:
            # Convert the workflow into a WorkflowDefinition
            # XXX: When we commit from the workflow, we have action IDs
            dsl = DSLInput.model_validate(dsl_data)
            validate_control_flows(dsl.actions)
            self.logger.info("Creating workflow from database")
        except TracecatValidationError as e:
            self.logger.info("Custom validation error", error=e)
            construction_errors.append(
                DSLValidationResult(status="error", msg=str(e), detail=e.detail)
            )
        except ValidationError as e:
            self.logger.info("Pydantic validation error", error=e)
            construction_errors.append(
                DSLValidationResult(
                    status="error",
                    msg=str(e),
                    detail=ValidationDetail.list_from_pydantic(e),
                )
            )
        if construction_errors:
            return WorkflowDSLCreateResponse(
                errors=[ValidationResult.new(e) for e in construction_errors]
            )

        if dsl is None:
            raise ValueError("dsl should be defined if no construction errors")
        if not skip_secret_validation:
            if val_errors := await validate_dsl(
                session=self.session, dsl=dsl, role=self.role
            ):
                self.logger.info("Validation errors", errors=val_errors)
                return WorkflowDSLCreateResponse(errors=list(val_errors))

        self.logger.debug("Creating workflow from DSL", dsl=dsl)
        try:
            workflow = await self.create_db_workflow_from_dsl(dsl)
            return WorkflowDSLCreateResponse(workflow=workflow)
        except Exception as e:
            # Rollback the transaction on error
            self.logger.error(f"Error creating workflow: {e}")
            await self.session.rollback()
            raise e

    @require_scope("workflow:update")
    @audit_log(
        resource_type="workflow",
        action="publish",
    )
    async def publish_workflow(self, workflow_id: WorkflowID) -> WorkflowPublishResult:
        """Publish (commit) a workflow's current draft as a new versioned definition.

        Validates the draft (structural + semantic), freezes a registry lock over
        its actions, creates a new ``WorkflowDefinition``, and bumps the workflow's
        version. Correctable validation problems are returned as
        ``WorkflowPublishResult.errors`` (not raised) so every caller -- the MCP
        publish tool, the public commit route, and the internal route -- can render
        them in its own transport shape. Shared so the orchestration lives in one
        place instead of being duplicated per caller.

        Raises:
            TracecatNotFoundError: If the workflow does not exist.
            ManagedResourceLockedError: The workflow is managed.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=WorkflowUUID.new(workflow_id),
        )
        workflow = await self.get_workflow(workflow_id)
        if workflow is None:
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")
        if not workflow.version:
            # A webhook answers 404 until its own workflow is first published,
            # so the first publish lets requests reach the webhook's other
            # targets. No webhook row lock: a publish writes no webhook row,
            # and taking it after the workflow could deadlock with a delete,
            # which removes the webhook first. A concurrent change to the
            # webhook runs this check itself.
            webhook = await webhook_service.get_webhook(
                self.session, self.workspace_id, WorkflowUUID.new(workflow.id)
            )
            if webhook is not None:
                await webhook_service.authorize_webhook_reach(
                    self.session, self.role, webhook, lock=False, only_if_online=True
                )

        # Tier 1: build DSL from the current draft (structural validation).
        try:
            dsl = await self.build_dsl_from_workflow(workflow)
        except TracecatValidationError as e:
            return WorkflowPublishResult(
                version=None,
                errors=[ValidationResult.from_dsl_error(e)],
            )
        except ValidationError as e:
            return WorkflowPublishResult(
                version=None,
                errors=[
                    ValidationResult.new(
                        DSLValidationResult(
                            status="error",
                            msg=str(e),
                            detail=ValidationDetail.list_from_pydantic(e),
                        )
                    )
                ],
            )

        # Tier 2: semantic validation (secrets, args, references).
        if val_errors := await validate_dsl(
            session=self.session, dsl=dsl, role=self.role
        ):
            return WorkflowPublishResult(version=None, errors=list(val_errors))

        # Phase 1: resolve a registry lock over the DSL's actions so the
        # published definition is pinned to exact action versions.
        lock_service = RegistryLockService(self.session, self.role)
        action_names = {action.action for action in dsl.actions}
        try:
            registry_lock = await lock_service.resolve_lock_with_bindings(action_names)
        except BuiltinRegistryHasNoSelectionError as e:
            return WorkflowPublishResult(
                version=None,
                errors=[
                    ValidationResult.new(
                        type=ValidationResultType.DSL,
                        status="error",
                        msg=str(e),
                        detail=[
                            ValidationDetail(
                                type="registry.builtin_sync_pending",
                                msg=str(e),
                                loc=("registry_lock",),
                            )
                        ],
                    )
                ],
            )
        workflow.registry_lock = registry_lock.model_dump()

        # Phase 2/3: create the definition and bump the workflow version.
        defn_service = WorkflowDefinitionsService(self.session, self.role)
        defn = await defn_service.create_workflow_definition(
            workflow_id,
            dsl,
            alias=workflow.alias,
            registry_lock=registry_lock,
            commit=False,
        )
        workflow.version = defn.version
        self.session.add(workflow)
        self.session.add(defn)
        await self.session.commit()
        await self.session.refresh(workflow)
        await self.session.refresh(defn)
        return WorkflowPublishResult(version=defn.version, errors=[])

    async def build_dsl_from_workflow(self, workflow: Workflow) -> DSLInput:
        """Build a DSLInput from a Workflow."""

        # XXX: Invoking workflow.actions instantiates the actions relationship
        actions = workflow.actions
        # If it still falsy, raise a user facing error
        if not actions:
            raise TracecatValidationError(
                "Workflow has no actions. Please add an action to the workflow before saving."
            )
        action_statements = build_action_statements_from_actions(actions)
        return DSLInput(
            title=workflow.title,
            description=workflow.description,
            entrypoint=DSLEntrypoint(
                expects=workflow.expects, expects_order=workflow.expects_order
            ),
            actions=action_statements,
            config=DSLConfig(**workflow.config),
            returns=workflow.returns,
            error_handler=workflow.error_handler,
        )

    async def locked_action_results(
        self, workflow_id: WorkflowID, dsl: DSLInput
    ) -> dict[str, FixedActionResult]:
        """Results of the draft's locked actions, for a draft run to reuse.

        A lock that can't be reused (its source run is gone, the action failed
        there, or its type changed) is skipped, so that action runs fresh.
        """
        stmt = select(Action).where(
            Action.workspace_id == self.workspace_id,
            Action.workflow_id == WorkflowUUID.new(workflow_id),
            Action.locked_execution_id.is_not(None),
        )
        locked = (await self.session.execute(stmt)).scalars().all()
        refs_by_exec: dict[str, list[str]] = {}
        for action in locked:
            if action.locked_execution_id:
                refs_by_exec.setdefault(action.locked_execution_id, []).append(
                    action.ref
                )
        if not refs_by_exec:
            return {}

        from tracecat.workflow.executions.service import WorkflowExecutionsService

        exec_service = await WorkflowExecutionsService.connect(role=self.role)
        results: dict[str, FixedActionResult] = {}
        for exec_id, refs in refs_by_exec.items():
            try:
                if exec_id_to_parts(exec_id)[0] != WorkflowUUID.new(workflow_id):
                    raise ValueError("Locked run belongs to another workflow.")
                source = await exec_service.get_rerun_source(exec_id)
            except Exception as e:
                self.logger.warning(
                    "Skipping unusable action lock",
                    execution_id=exec_id,
                    error_type=type(e).__name__,
                )
                continue
            match = match_rerun_actions(source, dsl, fixed_action_refs=refs)
            results.update(match.fixed)
        return results

    @require_scope("workflow:execute")
    async def run_workflow(
        self,
        workflow_id: WorkflowID,
        *,
        inputs: Any | None = None,
        use_draft: bool = True,
        version: int | None = None,
        trigger_chain: Sequence[uuid.UUID] = (),
    ) -> WorkflowExecutionCreateResponse:
        """Run a workflow from its draft state or a published definition.

        This is the single entry point shared by the internal run endpoint (used
        by the chat SDK) and the MCP ``run_workflow`` tool.

        Args:
            workflow_id: Workflow UUID (short ``wf_...`` or full format).
            inputs: Trigger inputs passed to the workflow.
            use_draft: When ``True`` (default), build the DSL from the current
                draft graph and run it without publishing. When ``False``, run a
                published definition.
            version: Published definition version to run. Only applies when
                ``use_draft`` is ``False``; ``None`` runs the current published
                version. Ignored when ``use_draft`` is ``True`` (a draft has no
                version number).
            trigger_chain: The caller's trigger chain (``tracecat.triggers.chain``),
                continued by the run; empty for a person's run.

        Returns:
            WorkflowExecutionCreateResponse with the workflow and execution IDs.

        Raises:
            TracecatNotFoundError: If the workflow, or the requested published
                version, does not exist.
            TracecatValidationError: If the draft has no actions or fails
                validation, or if the trigger inputs do not match the
                workflow's input schema.
        """
        wf_id = WorkflowUUID.new(workflow_id)
        dsl, registry_lock, _ = await self._load_run_target(
            wf_id, use_draft=use_draft, version=version
        )
        self._validate_trigger_inputs(dsl, inputs)

        # Import here to avoid pulling the Temporal-client execution stack into
        # the management import chain.
        from tracecat.workflow.executions.service import WorkflowExecutionsService

        # Reuse this session so a run holds one connection from load to start.
        exec_service = await WorkflowExecutionsService.connect(
            role=self.role, session=self.session
        )
        if use_draft:
            return await exec_service.create_draft_workflow_execution_wait_for_start(
                dsl=dsl,
                wf_id=wf_id,
                payload=inputs,
                trigger_type=TriggerType.MANUAL,
                fixed_action_results=await self.locked_action_results(wf_id, dsl),
                trigger_chain=trigger_chain,
            )
        return await exec_service.create_workflow_execution_wait_for_start(
            dsl=dsl,
            wf_id=wf_id,
            payload=inputs,
            trigger_type=TriggerType.MANUAL,
            registry_lock=registry_lock,
            trigger_chain=trigger_chain,
        )

    async def _load_run_target(
        self, wf_id: WorkflowUUID, *, use_draft: bool, version: int | None
    ) -> tuple[DSLInput, RegistryLock | None, int | None]:
        """Load the draft or a published definition to run.

        Returns the DSL, its registry lock, and the published version (None for drafts).
        """
        if use_draft:
            workflow = await self.get_workflow(wf_id)
            if workflow is None:
                raise TracecatNotFoundError(f"Workflow {wf_id.short()} not found")
            # Raises TracecatValidationError on an empty/invalid draft graph.
            dsl = await self.build_dsl_from_workflow(workflow)
            # Run the same tiered validator used at commit time so a broken draft
            # returns a fixable error instead of failing mid-execution.
            if val_errors := await validate_dsl(
                session=self.session, dsl=dsl, role=self.role
            ):
                raise TracecatValidationError(
                    f"Draft workflow validation failed with {len(val_errors)} "
                    "error(s). Fix the draft or publish a working version first.",
                    detail=[err.root.model_dump(mode="json") for err in val_errors],
                )
            # Draft executions resolve the registry lock dynamically.
            return dsl, None, None
        defn_service = WorkflowDefinitionsService(self.session, self.role)
        defn = await defn_service.get_definition_by_workflow_id(wf_id, version=version)
        if defn is None:
            if version is not None:
                raise TracecatNotFoundError(
                    f"Workflow {wf_id.short()} has no published version {version}."
                )
            raise TracecatNotFoundError(
                f"Workflow {wf_id.short()} has no published definition. "
                "Publish the workflow before running a published version."
            )
        registry_lock = (
            RegistryLock.model_validate(defn.registry_lock)
            if defn.registry_lock
            else None
        )
        return DSLInput(**defn.content), registry_lock, defn.version

    @staticmethod
    def _validate_trigger_inputs(dsl: DSLInput, inputs: Any | None) -> None:
        """Validate trigger inputs against the entrypoint schema up front.

        A bad payload returns a fixable error here instead of failing inside the
        (async) workflow run. Dispatch does not re-check inputs against expects.
        """
        if expects := dsl.entrypoint.expects:
            try:
                normalize_trigger_inputs(
                    expects,
                    {} if inputs is None else inputs,
                    model_name="TriggerInputsValidator",
                )
            except ValidationError as e:
                raise TracecatValidationError(
                    "Trigger inputs do not match the workflow's input schema.",
                    detail=ValidationDetail.list_from_pydantic(e),
                ) from e

    async def rerun_workflow_execution(
        self,
        execution_id: WorkflowExecutionID,
        *,
        use_draft: bool = True,
        version: int | None = None,
        fixed_action_refs: list[str] | None = None,
        rerun_from_ref: str | None = None,
        dry_run: bool = False,
    ) -> WorkflowRerunPlan | WorkflowRerunResponse:
        """Rerun a past execution against the draft or a published version.

        The new run reuses the source run's trigger inputs. Actions that
        succeeded in the source run and exist in the target with the same ref
        and action type reuse the stored result instead of running.

        Args:
            execution_id: The past execution to rerun.
            use_draft: Rerun against the current draft. When ``False``, rerun
                against a published version.
            version: Published version when ``use_draft`` is ``False``.
                ``None`` uses the current published version.
            fixed_action_refs: Refs whose results to reuse. ``None`` reuses
                every match; refs that cannot be reused are rejected.
            rerun_from_ref: Run this action and everything downstream of it
                fresh, even when their results could be reused.
            dry_run: Return the match plan without starting a run.

        Raises:
            TracecatNotFoundError: If the execution, workflow, or version does
                not exist.
            TracecatValidationError: If the target fails validation, the source
                inputs fail the target's input schema, or a requested ref
                cannot be reused.
        """
        from tracecat.workflow.executions.service import (
            WorkflowExecutionNotFoundError,
            WorkflowExecutionsService,
        )

        try:
            wf_id, _ = exec_id_to_parts(execution_id)
        except ValueError as e:
            raise TracecatValidationError(str(e)) from e
        # Loads through workspace-scoped queries, so another workspace's run
        # is rejected before its history is read.
        dsl, registry_lock, resolved_version = await self._load_run_target(
            WorkflowUUID.new(wf_id), use_draft=use_draft, version=version
        )
        wf_id = WorkflowUUID.new(wf_id)
        exec_service = await WorkflowExecutionsService.connect(role=self.role)
        try:
            source = await exec_service.get_rerun_source(execution_id)
        except WorkflowExecutionNotFoundError as e:
            raise TracecatNotFoundError(str(e)) from e
        try:
            match = match_rerun_actions(
                source,
                dsl,
                fixed_action_refs=fixed_action_refs,
                rerun_from_ref=rerun_from_ref,
            )
        except ValueError as e:
            raise TracecatValidationError(str(e)) from e
        inputs_error: TracecatValidationError | None = None
        try:
            self._validate_trigger_inputs(dsl, source.trigger_inputs)
        except TracecatValidationError as e:
            inputs_error = e
        plan = WorkflowRerunPlan(
            source_execution_id=execution_id,
            workflow_id=wf_id.short(),
            use_draft=use_draft,
            version=resolved_version,
            actions=match.actions,
            fixed_action_refs=list(match.fixed),
            unmatched_refs=match.unmatched_refs,
            inputs_error=str(inputs_error) if inputs_error else None,
        )
        if dry_run:
            return plan
        if invalid := invalid_requested_refs(match, fixed_action_refs):
            raise TracecatValidationError(
                "These actions have no reusable result in the source run for "
                f"this target: {', '.join(invalid)}",
                detail={"refs": invalid},
            )
        if inputs_error is not None:
            raise inputs_error

        if use_draft:
            response = (
                await exec_service.create_draft_workflow_execution_wait_for_start(
                    dsl=dsl,
                    wf_id=wf_id,
                    payload=source.trigger_inputs,
                    trigger_type=TriggerType.MANUAL,
                    fixed_action_results=match.fixed,
                )
            )
        else:
            response = await exec_service.create_workflow_execution_wait_for_start(
                dsl=dsl,
                wf_id=wf_id,
                payload=source.trigger_inputs,
                trigger_type=TriggerType.MANUAL,
                registry_lock=registry_lock,
                fixed_action_results=match.fixed,
            )
        return WorkflowRerunResponse(
            message=response["message"],
            wf_id=WorkflowUUID.new(response["wf_id"]).short(),
            wf_exec_id=response["wf_exec_id"],
            plan=plan,
        )

    @require_scope("workflow:update")
    @audit_log(
        resource_type="workflow",
        action="update",
        resource_id_attr="id",
    )
    async def restore_workflow_definition(
        self, workflow: Workflow, definition: WorkflowDefinition
    ) -> Workflow:
        """Restore a workflow definition as the current mutable draft."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=workflow.id,
        )
        if definition.workflow_id != workflow.id:
            raise TracecatValidationError(
                "Workflow definition does not belong to the selected workflow"
            )

        # Re-read the row under FOR UPDATE so concurrent graph mutations
        # cannot race the action rewrite below. The expected `graph_version`
        # is whatever the caller observed; if the DB has moved on, abort.
        expected_graph_version = workflow.graph_version
        locked = await self.session.execute(
            select(Workflow.graph_version)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow.id,
            )
            .with_for_update()
        )
        current_graph_version = locked.scalar_one_or_none()
        if current_graph_version is None:
            raise TracecatValidationError("Workflow no longer exists")
        if current_graph_version != expected_graph_version:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "This workflow has been edited since you opened it. Refresh to see the latest version before restoring.",
                    "current_version": current_graph_version,
                },
            )

        dsl = DSLInput.model_validate(definition.content)
        assert_workflow_alias_allowed(definition.alias, current_alias=workflow.alias)
        for field, value in self._workflow_fields_from_dsl(dsl).items():
            setattr(workflow, field, value)
        workflow.alias = definition.alias
        workflow.version = definition.version
        workflow.registry_lock = definition.registry_lock
        workflow.graph_version += 1

        await self.session.execute(
            sa.delete(Action).where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
            )
        )
        await self.create_actions_from_dsl(dsl, workflow.id)
        await self.session.flush()
        await self.session.refresh(workflow, ["actions"])

        layout = auto_generate_layout(
            [
                WorkflowActionLayoutInput(
                    ref=action.ref, depends_on=list(action.depends_on)
                )
                for action in dsl.actions
            ]
        )
        ref_to_action_id = {action.ref: str(action.id) for action in workflow.actions}
        positions = [
            {
                "action_id": ref_to_action_id[item["ref"]],
                "x": item["x"],
                "y": item["y"],
            }
            for item in layout["actions"]
            if item["ref"] in ref_to_action_id
        ]
        graph_service = WorkflowGraphService(self.session, role=self.role)
        await graph_service.apply_operations_to_locked_workflow(
            workflow,
            base_version=workflow.graph_version,
            operations=[
                GraphOperation(
                    type=GraphOperationType.MOVE_NODES,
                    payload={"positions": positions},
                ),
                GraphOperation(
                    type=GraphOperationType.UPDATE_TRIGGER_POSITION,
                    payload={
                        "x": layout["trigger"]["x"],
                        "y": layout["trigger"]["y"],
                    },
                ),
            ],
        )
        await self.session.refresh(workflow)
        await self.session.refresh(workflow, ["actions", "webhook", "schedules"])
        return workflow

    async def correlate_agent_catalog_ids(self, dsl: DSLInput) -> DSLInput:
        """Re-map agent action model ``catalog_id``s to local catalog rows.

        A model selection's ``catalog_id`` is a per-environment UUID, but the
        ``(model_provider, model_name)`` tuple is stable across environments.
        On import we look up the local catalog row for that tuple and rewrite
        the ``catalog_id`` so the action resolves credentials here.

        Covers both ``ai.agent`` and ``ai.action`` — both carry the same
        ``AgentActionArgs`` model selection and pass ``catalog_id`` into
        execution.

        This is purely additive: when no local row matches, the stored
        ``catalog_id`` is left untouched (the workflow still imports). Other
        actions and selections without a ``catalog_id`` are skipped. When the
        incoming ``catalog_id`` is already visible and enabled locally it is
        kept as-is — a same-environment pull must not rewrite the user's
        selected row to another enabled row that wins the tuple resolver.

        Runs only on the import/sync boundaries (manual import and git-sync
        pull) where a ``catalog_id`` may have come from another environment —
        not on ordinary workflow saves, where the id is already local.
        """
        org_id = self.role.organization_id
        if org_id is None:
            return dsl

        # Both action types carry the same ``AgentActionArgs`` model selection.
        correlated_actions = (PlatformAction.AI_AGENT, PlatformAction.AI_ACTION)

        # Cheap early-out: no DB work unless a correlated action exists.
        if not any(act_stmt.action in correlated_actions for act_stmt in dsl.actions):
            return dsl

        catalog_svc = AgentCatalogService(session=self.session)
        # Cache resolutions by (provider, name) — a synced workflow may have
        # many agent actions on the same model; this avoids repeat DB queries.
        # ``None`` results (no match / ambiguous) are cached too.
        resolved: dict[_ModelKey, uuid.UUID | None] = {}
        # Cache whether an incoming catalog_id is already enabled locally.
        already_local: dict[str, bool] = {}
        rewritten = False
        new_actions = list(dsl.actions)
        for idx, act_stmt in enumerate(dsl.actions):
            if act_stmt.action not in correlated_actions:
                continue

            args = act_stmt.args
            # Model selection arrives nested under ``model`` and/or as flat
            # ``model_name`` / ``model_provider`` / ``catalog_id`` fields.
            # ``AgentActionArgs`` merges nested over flat per-key, so a mixed
            # shape (e.g. nested provider/name but a top-level ``catalog_id``)
            # keeps the flat ``catalog_id``. Mirror that merge here: read each
            # field from nested when present, else fall back to flat.
            nested = args.get("model")
            nested = nested if isinstance(nested, dict) else None
            # Per-key merge of nested over flat, matching AgentActionArgs.
            merged = {**args, **nested} if nested is not None else args

            catalog_id = merged.get("catalog_id")
            model_provider = merged.get("model_provider")
            model_name = merged.get("model_name")
            if not catalog_id or not model_provider or not model_name:
                continue

            # Preserve an already-local selection: if the incoming catalog_id is
            # itself visible and enabled here, keep it. Otherwise a
            # same-environment pull could rewrite the user's chosen row to a
            # different enabled row (e.g. an org vs platform duplicate) that
            # merely wins the (provider, name) tuple resolver's ordering.
            catalog_id_str = str(catalog_id)
            if catalog_id_str not in already_local:
                try:
                    parsed_id = uuid.UUID(catalog_id_str)
                except (ValueError, TypeError):
                    # Not a literal UUID (e.g. a template expression evaluated
                    # at runtime): leave the selection untouched.
                    already_local[catalog_id_str] = True
                else:
                    already_local[
                        catalog_id_str
                    ] = await catalog_svc.is_catalog_id_enabled(
                        org_id=org_id,
                        catalog_id=parsed_id,
                        workspace_id=self.workspace_id,
                    )
            if already_local[catalog_id_str]:
                continue

            key = _ModelKey(provider=str(model_provider), name=str(model_name))
            if key in resolved:
                local_id = resolved[key]
            else:
                local_id = await catalog_svc.resolve_catalog_id_by_model(
                    org_id=org_id,
                    model_provider=key.provider,
                    model_name=key.name,
                    workspace_id=self.workspace_id,
                )
                resolved[key] = local_id
            if local_id is None or str(local_id) == str(catalog_id):
                continue

            # Store the id as a string so it survives ``yaml.dump`` of the
            # action inputs (a ``uuid.UUID`` object serializes to a Python
            # object tag that ``yaml.safe_load`` rejects on export).
            new_catalog_id = str(local_id)
            new_args = dict(args)
            # Always set the flat ``catalog_id`` and, when the nested block
            # carries one, update it too. The runtime merges nested over flat
            # per-key, so keeping both copies in sync means the effective id is
            # correct whichever one wins.
            new_args["catalog_id"] = new_catalog_id
            if nested is not None and "catalog_id" in nested:
                new_model = dict(nested)
                new_model["catalog_id"] = new_catalog_id
                new_args["model"] = new_model
            new_actions[idx] = act_stmt.model_copy(update={"args": new_args})
            rewritten = True
            self.logger.info(
                "Re-mapped agent catalog_id on import",
                action_ref=act_stmt.ref,
                model_provider=model_provider,
                model_name=model_name,
                old_catalog_id=str(catalog_id),
                new_catalog_id=str(local_id),
            )

        if not rewritten:
            return dsl
        return dsl.model_copy(update={"actions": new_actions})

    @require_scope("workflow:create")
    @audit_log(
        resource_type="workflow",
        action="create",
        resource_id_attr="id",
    )
    async def create_workflow_from_external_definition(
        self,
        import_data: dict[str, Any],
        *,
        use_workflow_id: bool = False,
        trigger_position: tuple[float, float] | None = None,
        viewport: tuple[float, float, float] | None = None,
        action_positions: dict[str, tuple[float, float]] | None = None,
    ) -> Workflow:
        """Import an external workflow definition into the current workspace.

        Optionally validate the workflow definition before importing. (Default: False)
        """
        raw_alias = import_data.get("alias") if isinstance(import_data, dict) else None
        assert_workflow_alias_allowed(raw_alias if isinstance(raw_alias, str) else None)

        external_defn = ExternalWorkflowDefinition.model_validate(import_data)
        # NOTE: We do not support adding invalid workflows

        dsl = external_defn.definition
        # `ai.agent` model selections carry a per-environment ``catalog_id``.
        # Best-effort re-map it to the equivalent local model so imported
        # workflows resolve credentials in this environment.
        dsl = await self.correlate_agent_catalog_ids(dsl)
        imported_trigger_position, imported_viewport, imported_action_positions = (
            external_defn.extract_layout_positions()
        )
        trigger_position = (
            trigger_position
            if trigger_position is not None
            else imported_trigger_position
        )
        viewport = viewport if viewport is not None else imported_viewport
        action_positions = (
            action_positions
            if action_positions is not None
            else imported_action_positions
        )
        self.logger.trace("Constructed DSL from external definition", dsl=dsl)
        # We need to be able to control:
        # 1. The workspace the workflow is imported into
        # 2. The owner of the workflow
        # 3. The ID of the workflow

        workflow = await self.create_db_workflow_from_dsl(
            dsl,
            workflow_id=external_defn.workflow_id if use_workflow_id else None,
            created_at=external_defn.created_at,
            updated_at=external_defn.updated_at,
            trigger_position=trigger_position,
            viewport=viewport,
            action_positions=action_positions,
        )
        if external_defn.case_trigger is not None and (
            external_defn.case_trigger.is_configured()
        ):
            if external_defn.case_trigger.status == "online":
                defn_service = WorkflowDefinitionsService(
                    session=self.session, role=self.role
                )
                defn = await defn_service.create_initial_workflow_definition(
                    WorkflowUUID.new(workflow.id),
                    dsl,
                    alias=workflow.alias,
                    registry_lock=(
                        RegistryLock.model_validate(workflow.registry_lock)
                        if workflow.registry_lock
                        else None
                    ),
                    commit=False,
                )
                workflow.version = defn.version
                self.session.add(workflow)
                await self.session.flush()

            case_trigger_service = CaseTriggersService(self.session, role=self.role)
            await case_trigger_service.upsert_case_trigger(
                WorkflowUUID.new(workflow.id),
                external_defn.case_trigger,
                create_missing_tags=True,
                commit=False,
            )
            await self.session.commit()
            # Keep server-generated fields loaded for response serialization.
            await self.session.refresh(workflow)
        return workflow

    @require_scope("workflow:create")
    async def create_db_workflow_from_dsl(
        self,
        dsl: DSLInput,
        *,
        workflow_id: WorkflowID | None = None,
        workflow_alias: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        trigger_position: tuple[float, float] | None = None,
        viewport: tuple[float, float, float] | None = None,
        action_positions: dict[str, tuple[float, float]] | None = None,
        commit: bool = True,
    ) -> Workflow:
        """Create a new workflow and associated actions in the database from a DSLInput."""
        assert_workflow_alias_allowed(workflow_alias)
        await hold_for_customer_write(self.session, self.workspace_id)
        self.logger.info("Creating workflow from DSL", dsl=dsl)

        # Resolve registry_lock with action bindings from the DSL
        action_names = {action.action for action in dsl.actions}
        lock_service = RegistryLockService(self.session, self.role)
        resolved_lock = await lock_service.resolve_lock_with_bindings(action_names)
        registry_lock = resolved_lock.model_dump()

        workflow_kwargs = {
            "workspace_id": self.workspace_id,
            "registry_lock": registry_lock,
            **self._workflow_fields_from_dsl(dsl),
        }
        if workflow_id:
            workflow_kwargs["id"] = workflow_id
        if created_at:
            workflow_kwargs["created_at"] = created_at
        if updated_at:
            workflow_kwargs["updated_at"] = updated_at
        if workflow_alias:
            workflow_kwargs["alias"] = workflow_alias
        if trigger_position is not None:
            workflow_kwargs["trigger_position_x"] = trigger_position[0]
            workflow_kwargs["trigger_position_y"] = trigger_position[1]
        if viewport is not None:
            workflow_kwargs["viewport_x"] = viewport[0]
            workflow_kwargs["viewport_y"] = viewport[1]
            workflow_kwargs["viewport_zoom"] = viewport[2]
        workflow = Workflow(**workflow_kwargs)

        # Add the Workflow to the session first and flush to ensure ID is persisted
        self.session.add(workflow)
        await self.session.flush()
        self.logger.debug("Workflow created", workflow_id=workflow.id)

        # Create and associate Webhook with the Workflow
        webhook = Webhook(
            workspace_id=self.workspace_id,
            workflow_id=workflow.id,
        )
        self.session.add(webhook)
        workflow.webhook = webhook

        case_trigger = CaseTrigger(
            workspace_id=self.workspace_id,
            workflow_id=workflow.id,
            status="offline",
            event_types=[],
            tag_filters=[],
        )
        self.session.add(case_trigger)
        workflow.case_trigger = case_trigger

        # Create actions from DSL (actions have workflow_id set, relationship managed by FK)
        await self.create_actions_from_dsl(dsl, workflow.id, action_positions)

        # Commit the transaction
        if commit:
            await self.session.commit()
            await self.session.refresh(workflow)
        return workflow

    async def create_actions_from_dsl(
        self,
        dsl: DSLInput,
        workflow_id: uuid.UUID,
        action_positions: dict[str, tuple[float, float]] | None = None,
    ) -> list[Action]:
        """Create Action entities from DSL and add to session.

        Builds upstream_edges from depends_on relationships.
        For root actions (no depends_on), creates trigger->action edge.
        """
        # Create all actions and build ref->action mapping
        actions: list[Action] = []
        ref_to_action: dict[str, Action] = {}
        for act_stmt in dsl.actions:
            control_flow = ActionControlFlow.from_statement(act_stmt)
            pos = (action_positions or {}).get(act_stmt.ref)
            new_action = Action(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                workflow_id=workflow_id,
                type=act_stmt.action,
                inputs=yaml.dump(act_stmt.args),
                title=act_stmt.title,
                description=act_stmt.description,
                control_flow=control_flow.model_dump(),
                position_x=pos[0] if pos else 0.0,
                position_y=pos[1] if pos else 0.0,
            )
            actions.append(new_action)
            ref_to_action[act_stmt.ref] = new_action

        # Build upstream_edges (separate loop handles forward references in depends_on)
        trigger_id = f"trigger-{workflow_id}"
        for act_stmt in dsl.actions:
            action = ref_to_action[act_stmt.ref]
            upstream_edges: list[ActionEdge] = []

            if act_stmt.depends_on:
                for dep_ref in act_stmt.depends_on:
                    src_ref, edge_type = edge_components_from_dep(dep_ref)
                    if dep_action := ref_to_action.get(src_ref):
                        upstream_edges.append(
                            ActionEdge(
                                source_id=str(dep_action.id),
                                source_type="udf",
                                source_handle=edge_type.value,
                            )
                        )
            else:
                upstream_edges.append(
                    ActionEdge(
                        source_id=trigger_id,
                        source_type="trigger",
                    )
                )
            action.upstream_edges = cast(list[dict[str, Any]], upstream_edges)

        for action in actions:
            self.session.add(action)
        await self.session.flush()
        return actions

    @staticmethod
    @activity.defn
    async def resolve_workflow_alias_activity(
        ctx: RunContext,
        operand: ExecutionContext,
        input: ResolveWorkflowAliasActivityInputs,
    ) -> WorkflowID | None:
        # Resolve expr
        # Materialize any StoredObjects in operand before evaluation
        materialized = await materialize_context(operand)
        token = ctx_logical_time.set(ctx.logical_time)
        try:
            evaluated_alias = eval_templated_object(
                input.workflow_alias, operand=materialized
            )
        finally:
            ctx_logical_time.reset(token)
        if not isinstance(evaluated_alias, str):
            raise TypeError(
                f"Workflow alias expression must evaluate to a string. Got {type(evaluated_alias).__name__}"
            )
        async with WorkflowsManagementService.with_session(input.role) as service:
            return await service.resolve_workflow_alias(
                evaluated_alias, use_committed=input.use_committed
            )

    @staticmethod
    @activity.defn
    async def get_error_handler_workflow_id(
        input: GetErrorHandlerWorkflowIDActivityInputs,
    ) -> WorkflowID | None:
        args = input.args
        id_or_alias = None
        if args.dsl:
            # 1. If a DSL was provided, we must use its error handler
            if not args.dsl.error_handler:
                activity.logger.info("DSL has no error handler")
                return None
            id_or_alias = args.dsl.error_handler
        else:
            # 2. Otherwise, get error handler from the committed definition
            # This ensures schedules use the committed error handler
            async with WorkflowDefinitionsService.with_session(
                role=args.role
            ) as defn_service:
                defn = await defn_service.get_definition_by_workflow_id(args.wf_id)
            if not defn:
                activity.logger.info("No committed definition found")
                return None
            dsl = defn.content
            if not dsl or not dsl.get("error_handler"):
                activity.logger.info("Committed definition has no error handler")
                return None
            id_or_alias = dsl["error_handler"]

        # 3. Convert the error handler to an ID
        if re.match(LEGACY_WF_ID_PATTERN, id_or_alias):
            # TODO: Legacy workflow ID for backwards compatibility. Slowly deprecate.
            handler_wf_id = WorkflowUUID.from_legacy(id_or_alias)
        elif re.match(WF_ID_SHORT_PATTERN, id_or_alias):
            # Short workflow ID
            handler_wf_id = WorkflowUUID.new(id_or_alias)
        else:
            use_committed = args.execution_type == ExecutionType.PUBLISHED
            async with WorkflowsManagementService.with_session(
                role=args.role
            ) as service:
                handler_wf_id = await service.resolve_workflow_alias(
                    id_or_alias, use_committed=use_committed
                )
            if not handler_wf_id:
                error = WorkflowAliasResolutionError(
                    "The configured workflow alias does not resolve"
                )
                classification = RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.WORKFLOW_DEFINITION_NOT_FOUND,
                    message="The configured error handler workflow could not be found",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=error,
                )
                raise_application_error_from_classification(classification)
        return handler_wf_id
