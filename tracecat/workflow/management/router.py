import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

import orjson
import yaml
from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError
from slugify import slugify
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.audit.logger import (
    AuditEventDetails,
    audit_log,
)
from tracecat.auth.api_keys import generate_api_key
from tracecat.auth.dependencies import (
    WorkspaceActorRouteRole,
    WorkspaceUserRouteRole,
)
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.db.common import DBConstraints
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import WebhookApiKey, Workflow
from tracecat.dsl.common import apply_expects_order
from tracecat.dsl.schemas import DSLConfig
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import AnyWorkflowIDPath, WorkflowUUID
from tracecat.logger import logger
from tracecat.managed_resources.dependencies import ManagedWorkflowWriteGuard
from tracecat.pagination import CursorPaginatedResponse, CursorPaginationParams
from tracecat.settings.service import get_setting
from tracecat.tags.schemas import TagRead
from tracecat.validation.schemas import (
    ValidationDetail,
    ValidationResult,
    ValidationResultType,
)
from tracecat.validation.service import validate_entrypoint_expects
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks.schemas import (
    WebhookApiKeyGenerateResponse,
    WebhookCreate,
    WebhookRead,
    WebhookUpdate,
)
from tracecat.workflow.actions.schemas import ActionRead
from tracecat.workflow.case_triggers.schemas import (
    CaseTriggerConfig,
    CaseTriggerCreate,
    CaseTriggerRead,
    CaseTriggerUpdate,
    is_case_trigger_configured,
)
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.draft import (
    WorkflowEditError,
    build_workflow_edit_document,
    compute_workflow_edit_revision,
    persist_workflow_edit_document,
    validate_workflow_edit_document,
    workflow_edit_document_changed_sections,
)
from tracecat.workflow.management.folders.service import WorkflowFolderService
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import (
    ExternalWorkflowDefinition,
    WorkflowCommitResponse,
    WorkflowCreate,
    WorkflowDefinitionRead,
    WorkflowDefinitionReadMinimal,
    WorkflowDraftRead,
    WorkflowDraftUpdate,
    WorkflowEntrypointValidationRequest,
    WorkflowEntrypointValidationResponse,
    WorkflowLayout,
    WorkflowMoveToFolder,
    WorkflowRead,
    WorkflowReadMinimal,
    WorkflowTriggerSummary,
    WorkflowUpdate,
)
from tracecat.workflow.management.types import (
    WorkflowDefinitionMinimal,
    WorkflowTriggerSummaryMinimal,
)
from tracecat.workflow.management.utils import build_trigger_inputs_schema
from tracecat.workflow.schedules.schemas import ScheduleRead

router = APIRouter(prefix="/workflows")


@router.get("", tags=["workflows"])
@require_scope("workflow:read")
async def list_workflows(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    filter_tags: list[str] | None = Query(
        default=None,
        description="Filter workflows by tags",
        alias="tag",
    ),
    # limit=0 returns all workflows
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_WORKFLOW_LIST_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
) -> CursorPaginatedResponse[WorkflowReadMinimal]:
    """List workflows."""
    service = WorkflowsManagementService(session, role=role)

    # Handle limit=0 to return all workflows
    if limit == 0:
        # Fetch all workflows without pagination
        workflows_with_defns = await service.list_all_workflows(
            tags=filter_tags, reverse=reverse
        )

        # Return unpaginated response
        return CursorPaginatedResponse(
            items=wfs_and_defns_to_response(workflows_with_defns),
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    # Get paginated workflows
    paginated_response = await service.list_workflows(
        CursorPaginationParams(limit=limit, cursor=cursor, reverse=reverse),
        tags=filter_tags,
    )

    # Return cursor paginated response with transformed items
    return CursorPaginatedResponse(
        items=wfs_and_defns_to_response(paginated_response.items),
        next_cursor=paginated_response.next_cursor,
        prev_cursor=paginated_response.prev_cursor,
        has_more=paginated_response.has_more,
        has_previous=paginated_response.has_previous,
    )


@router.post("/validate-entrypoint", tags=["workflows"])
@require_scope("workflow:read")
async def validate_workflow_entrypoint(
    _role: WorkspaceActorRouteRole,
    payload: WorkflowEntrypointValidationRequest,
) -> WorkflowEntrypointValidationResponse:
    """Validate a workflow entrypoint expects definition."""

    errors = validate_entrypoint_expects(payload.expects)
    validation_results = [ValidationResult.new(err) for err in errors]
    return WorkflowEntrypointValidationResponse(
        valid=len(validation_results) == 0,
        errors=validation_results,
    )


def wfs_and_defns_to_response(
    wfs_and_defns: Sequence[
        tuple[Workflow, WorkflowDefinitionMinimal | None]
        | tuple[
            Workflow,
            WorkflowDefinitionMinimal | None,
            WorkflowTriggerSummaryMinimal | None,
        ]
    ],
) -> list[WorkflowReadMinimal]:
    res = []
    for row in wfs_and_defns:
        if len(row) == 3:
            workflow, defn, trigger_summary = row
        else:
            workflow, defn = row
            trigger_summary = None
        tags = [
            TagRead.model_validate(tag, from_attributes=True) for tag in workflow.tags
        ]
        latest_defn = (
            WorkflowDefinitionReadMinimal.model_validate(defn, from_attributes=True)
            if defn
            else None
        )
        trigger_summary_read = (
            WorkflowTriggerSummary.model_validate(trigger_summary, from_attributes=True)
            if trigger_summary
            else None
        )
        res.append(
            WorkflowReadMinimal(
                id=WorkflowUUID.new(workflow.id).short(),
                title=workflow.title,
                description=workflow.description,
                status=workflow.status,
                icon_url=workflow.icon_url,
                created_at=workflow.created_at,
                updated_at=workflow.updated_at,
                version=workflow.version,
                tags=tags,
                alias=workflow.alias,
                error_handler=workflow.error_handler,
                latest_definition=latest_defn,
                folder_id=workflow.folder_id,
                trigger_summary=trigger_summary_read,
            )
        )
    return res


def _dsl_import_failure(error: ValidationResult) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "status": "failure",
            "message": "1 validation error(s)",
            "errors": [error.root.model_dump(mode="json", exclude_none=True)],
        },
    )


@router.post("", status_code=status.HTTP_201_CREATED, tags=["workflows"])
@require_scope("workflow:create")
async def create_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    title: str | None = Form(default=None, min_length=1, max_length=100),
    description: str | None = Form(default=None, max_length=1000),
    use_workflow_id: bool = Form(
        default=False,
        description="Use the workflow ID if it is provided in the YAML file",
    ),
    file: UploadFile | None = File(default=None),
) -> WorkflowReadMinimal:
    """Create a new Workflow.

    Optionally, you can provide a YAML file to create a workflow.
    You can also provide a title and description to create a blank workflow."""

    service = WorkflowsManagementService(session, role=role)
    if file:
        raw_data = await file.read()
        match file.content_type:
            case (
                "application/yaml"
                | "text/yaml"
                | "application/x-yaml"
                | "application/octet-stream"
            ):
                logger.info("Parsing YAML file", file=file.filename)
                try:
                    external_defn_data = yaml.safe_load(raw_data)
                except yaml.YAMLError as e:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Error parsing YAML file: {e!r}",
                    ) from e
            case "application/json":
                logger.info("Parsing JSON file", file=file.filename)
                try:
                    external_defn_data = orjson.loads(raw_data)
                except orjson.JSONDecodeError as e:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Error parsing JSON file: {e!r}",
                    ) from e
            case None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Content-Type header is required for file uploads.",
                )
            case _:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid file type {file.content_type}. Only YAML and JSON files are supported.",
                )

        logger.info("Importing workflow", external_defn_data=external_defn_data)
        try:
            workflow = await service.create_workflow_from_external_definition(
                external_defn_data, use_workflow_id=use_workflow_id
            )
        except BuiltinRegistryHasNoSelectionError as e:
            error = ValidationResult.new(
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
            raise _dsl_import_failure(error) from e
        except TracecatValidationError as e:
            raise _dsl_import_failure(ValidationResult.from_dsl_error(e)) from e
        except ValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=json.dumps(
                    {
                        "status": "failure",
                        "message": "Error validating external workflow definition",
                        "errors": e.errors(),
                    },
                    indent=2,
                ),
            ) from e
        except IntegrityError as e:
            if not is_unique_violation(
                e, "ix_workflow_id", DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE
            ):
                raise
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workflow already exists",
            ) from e
    else:
        workflow = await service.create_workflow(
            WorkflowCreate(title=title, description=description)
        )
    return WorkflowReadMinimal(
        id=WorkflowUUID.new(workflow.id).short(),
        title=workflow.title,
        description=workflow.description,
        status=workflow.status,
        icon_url=workflow.icon_url,
        created_at=workflow.created_at,
        updated_at=workflow.updated_at,
        version=workflow.version,
        error_handler=workflow.error_handler,
    )


@router.get("/{workflow_id}", tags=["workflows"])
@require_scope("workflow:read")
async def get_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WorkflowRead:
    """Return Workflow as title, description, list of Action JSONs, adjacency list of Action IDs."""
    # Get Workflow given workflow_id
    service = WorkflowsManagementService(session, role=role)
    workflow = await service.get_workflow(workflow_id)
    if not workflow:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        )
    return _build_workflow_read(workflow)


def _build_workflow_read(workflow: Workflow) -> WorkflowRead:
    """Serialize a fully loaded workflow (actions, webhook, schedules)."""
    actions = workflow.actions or []
    actions_responses = {
        str(action.id): ActionRead.model_validate(action, from_attributes=True)
        for action in actions
    }
    expects = apply_expects_order(workflow.expects, workflow.expects_order)
    # Add webhook/schedules
    try:
        expects_schema = build_trigger_inputs_schema(expects)
    except Exception as e:
        logger.warning(
            "Failed to build trigger inputs schema, falling back to None", error=e
        )
        expects_schema = None
    return WorkflowRead(
        id=WorkflowUUID.new(workflow.id).short(),
        workspace_id=workflow.workspace_id,
        title=workflow.title,
        description=workflow.description,
        status=workflow.status,
        version=workflow.version,
        expects=expects,
        expects_schema=expects_schema,
        returns=workflow.returns,
        entrypoint=workflow.entrypoint,
        config=DSLConfig(**workflow.config),
        actions=actions_responses,
        webhook=WebhookRead.model_validate(workflow.webhook, from_attributes=True),
        schedules=ScheduleRead.list_adapter().validate_python(workflow.schedules),
        alias=workflow.alias,
        git_sync_branch=workflow.git_sync_branch,
        error_handler=workflow.error_handler,
        folder_id=workflow.folder_id,
        trigger_position_x=workflow.trigger_position_x,
        trigger_position_y=workflow.trigger_position_y,
        graph_version=workflow.graph_version,
    )


@router.patch(
    "/{workflow_id}",
    status_code=status.HTTP_200_OK,
    tags=["workflows"],
)
@require_scope("workflow:update")
async def update_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: WorkflowUpdate,
) -> WorkflowRead:
    """Update a workflow."""
    service = WorkflowsManagementService(session, role=role)
    try:
        await service.update_workflow(workflow_id, params=params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": str(e), **(e.detail or {})},
        ) from e
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found"
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(e, DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE):
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE.msg(),
        ) from e
    workflow = await service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        )
    return _build_workflow_read(workflow)


@router.delete(
    "/{workflow_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["workflows"],
)
@require_scope("workflow:delete")
async def delete_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> None:
    """Delete a workflow."""

    service = WorkflowsManagementService(session, role=role)
    try:
        await service.delete_workflow(workflow_id)
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found"
        ) from e
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e


@router.post(
    "/{workflow_id}/commit",
    tags=["workflows"],
    dependencies=[ManagedWorkflowWriteGuard],
)
@require_scope("workflow:update")
async def commit_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WorkflowCommitResponse:
    """Commit a workflow.

    This deploys the workflow and updates its version, delegating to the shared
    ``WorkflowsManagementService.publish_workflow`` so the build/validate/lock/
    commit orchestration lives in one place (also used by the MCP publish tool
    and the internal publish route)."""

    mgmt_service = WorkflowsManagementService(session, role=role)
    try:
        result = await mgmt_service.publish_workflow(workflow_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Could not find workflow"
        ) from e

    if not result.ok:
        return WorkflowCommitResponse(
            workflow_id=workflow_id.short(),
            status="failure",
            message=f"{len(result.errors)} validation error(s)",
            errors=result.errors,
        )

    return WorkflowCommitResponse(
        workflow_id=workflow_id.short(),
        status="success",
        message="Workflow committed successfully.",
        metadata={"version": result.version},
    )


@router.get("/{workflow_id}/export", tags=["workflows"])
@require_scope("workflow:read")
async def export_workflow(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    format: Literal["json", "yaml"] = Query(
        default="json", description="Export format: 'json' or 'yaml'"
    ),
    version: int | None = Query(
        default=None,
        description="Workflow definition version. If not provided, the latest version is exported.",
    ),
    draft: bool = Query(
        default=False,
        description="Export current draft state instead of saved definition.",
    ),
):
    """
    Export a workflow's current state and optionally its definitions and logs.

    Supported formats are JSON and YAML.

    When `draft=True`, exports the current draft state from the workflow canvas
    without requiring a saved definition. When `draft=False` (default), exports
    from a saved workflow definition version.
    """
    # Check if workflow exports are enabled
    if not await get_setting(
        "app_workflow_export_enabled", session=session, default=True
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workflow exports are disabled",
        )

    logger.info(
        "Exporting workflow",
        workflow_id=workflow_id,
        format=format,
        version=version,
        draft=draft,
    )

    if draft:
        # Build DSL from current workflow state (no saved definition required)
        mgmt_service = WorkflowsManagementService(session, role=role)
        workflow = await mgmt_service.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow not found",
            )
        try:
            dsl = await mgmt_service.build_dsl_from_workflow(workflow)
        except TracecatValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot export draft: {e}",
            ) from e
        except ValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot export draft: {e}",
            ) from e
        case_trigger = None
        if workflow.case_trigger and is_case_trigger_configured(
            status=workflow.case_trigger.status,
            event_types=workflow.case_trigger.event_types,
            tag_filters=workflow.case_trigger.tag_filters,
        ):
            case_trigger = CaseTriggerConfig.model_validate(
                {
                    "status": workflow.case_trigger.status,
                    "event_types": workflow.case_trigger.event_types,
                    "tag_filters": workflow.case_trigger.tag_filters,
                }
            )

        external_defn = ExternalWorkflowDefinition(
            workspace_id=workflow.workspace_id,
            workflow_id=WorkflowUUID.new(workflow.id),
            definition=dsl,
            layout=WorkflowLayout.from_workflow(workflow),
            case_trigger=case_trigger,
        )
    else:
        # Existing behavior: fetch from WorkflowDefinition
        service = WorkflowDefinitionsService(session, role=role)
        defn = await service.get_definition_by_workflow_id(workflow_id, version=version)
        if not defn:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow definition not found",
            )
        external_defn = ExternalWorkflowDefinition.from_database(defn)
    filename = f"{external_defn.workflow_id}__{slugify(external_defn.definition.title)}.{format}"
    if format == "json":
        return Response(
            content=external_defn.model_dump_json(indent=2, exclude_none=True),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    elif format == "yaml":
        return Response(
            content=yaml.dump(
                external_defn.model_dump(mode="json", exclude_none=True), indent=2
            ),
            media_type="application/yaml",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{format!r} is not a supported export format",
        )


# ----- Workflow Definitione ----- #


@router.get("/{workflow_id}/definitions", tags=["workflows"])
@require_scope("workflow:read")
async def list_workflow_definitions(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> list[WorkflowDefinitionRead]:
    """List all workflow definitions for a Workflow."""
    service = WorkflowDefinitionsService(session, role=role)
    defns = await service.list_workflow_defitinions(workflow_id=workflow_id)
    return WorkflowDefinitionRead.list_adapter().validate_python(defns)


@router.post(
    "/{workflow_id}/definitions/{version}/restore",
    tags=["workflows"],
    dependencies=[ManagedWorkflowWriteGuard],
    response_model=WorkflowRead,
)
@require_scope("workflow:update")
async def restore_workflow_definition(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    version: int = Path(..., ge=1),
) -> WorkflowRead:
    """Restore a saved workflow definition as the current published version."""
    mgmt_service = WorkflowsManagementService(session, role=role)
    workflow = await mgmt_service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow not found",
        )

    defn_service = WorkflowDefinitionsService(session, role=role)
    definition = await defn_service.get_definition_by_workflow_id(
        workflow_id, version=version
    )
    if definition is None or definition.workflow_id != workflow.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow definition not found",
        )

    try:
        await mgmt_service.restore_workflow_definition(workflow, definition)
    except (TracecatValidationError, ValidationError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(e, DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE):
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE.msg(),
        ) from e
    return await get_workflow(role=role, session=session, workflow_id=workflow_id)


@router.get("/{workflow_id}/definition", tags=["workflows"])
@require_scope("workflow:read")
async def get_workflow_definition(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    version: int | None = None,
) -> WorkflowDefinitionRead:
    """Get the latest version of a workflow definition."""
    service = WorkflowDefinitionsService(session, role=role)
    definition = await service.get_definition_by_workflow_id(
        workflow_id, version=version
    )
    if definition is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found"
        )
    return WorkflowDefinitionRead.model_validate(definition)


# ----- Workflow Draft ----- #


def _workflow_draft_read(workflow: Workflow) -> WorkflowDraftRead:
    document = build_workflow_edit_document(workflow)
    return WorkflowDraftRead(
        workflow_id=WorkflowUUID.new(workflow.id).short(),
        draft_revision=compute_workflow_edit_revision(document),
        document=document,
    )


def _workflow_edit_error_to_http(error: WorkflowEditError) -> HTTPException:
    if error.conflict:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "type": "conflict",
                "message": error.message,
                "current_revision": error.current_revision,
            },
        )
    if error.code == "validation_error" and error.details is not None:
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=error.details
        )
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error.message)


@router.get("/{workflow_id}/draft", tags=["workflows"])
@require_scope("workflow:read")
async def get_workflow_draft(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WorkflowDraftRead:
    """Return the workflow's current draft as a canonical editable document.

    The document has the same shape accepted by ``PUT /workflows/{id}/draft``
    (metadata, definition, layout, schedules, case trigger), and
    ``draft_revision`` is a content hash suitable for optimistic concurrency.
    """
    service = WorkflowsManagementService(session, role=role)
    workflow = await service.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        )
    try:
        return _workflow_draft_read(workflow)
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_http(e) from e


@router.put(
    "/{workflow_id}/draft",
    tags=["workflows"],
    dependencies=[ManagedWorkflowWriteGuard],
)
@require_scope("workflow:update")
async def replace_workflow_draft(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: WorkflowDraftUpdate,
) -> WorkflowDraftRead:
    """Replace the workflow's draft with the supplied document.

    Validates the definition, then rewrites the action graph, layout,
    schedules, and case trigger in one transaction. Omit ``schedules`` from
    the document to leave the workflow's schedules untouched (they can be
    managed independently via ``/schedules``). Publishing is separate: call
    ``POST /workflows/{id}/commit`` afterwards to create a new version.
    """
    service = WorkflowsManagementService(session, role=role)
    workflow = await service.get_workflow(workflow_id, for_update=True)
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        )
    wf_id = WorkflowUUID.new(workflow.id)
    updated_document = params.document
    try:
        current_document = build_workflow_edit_document(workflow)
        current_revision = compute_workflow_edit_revision(current_document)
        if "schedules" not in updated_document.model_fields_set:
            updated_document = updated_document.model_copy(
                update={"schedules": current_document.schedules}
            )
        if (
            params.base_revision is not None
            and params.base_revision != current_revision
        ):
            raise WorkflowEditError(
                "Draft revision mismatch",
                conflict=True,
                current_revision=current_revision,
            )
        changed_sections = workflow_edit_document_changed_sections(
            current_document, updated_document
        )
        await validate_workflow_edit_document(
            updated_document,
            workflow_id=wf_id,
            existing_layout_action_refs={
                action_layout.ref for action_layout in current_document.layout.actions
            },
            validate_definition="definition" in changed_sections,
            changed_sections=changed_sections,
            session=session,
            role=role,
        )
        await persist_workflow_edit_document(
            role=role,
            service=service,
            workflow=workflow,
            original_document=current_document,
            updated_document=updated_document,
            changed_sections=changed_sections,
        )
        await session.refresh(workflow, ["actions", "schedules", "case_trigger"])
        return _workflow_draft_read(workflow)
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_http(e) from e


# ----- Workflow Webhooks ----- #


async def _get_webhook_key_audit_target(
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowUUID,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    if role.workspace_id is None:
        return None, None
    webhook = await webhook_service.get_webhook(
        session=session,
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
    )
    if webhook is None:
        return None, None
    api_key_id = await session.scalar(
        select(WebhookApiKey.id).where(WebhookApiKey.webhook_id == webhook.id)
    )
    return webhook.id, api_key_id


async def _generate_webhook_key_audit_details(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> AuditEventDetails:
    webhook_id, api_key_id = await _get_webhook_key_audit_target(
        role, session, workflow_id
    )
    return AuditEventDetails(
        action="create" if api_key_id is None else "rotate",
        resource_id=api_key_id,
        data={
            "webhook_id": str(webhook_id) if webhook_id is not None else None,
        },
    )


# Shared by revoke and delete: both endpoints have identical signatures, so
# one callback satisfies both decorators.
async def _webhook_key_target_audit_details(
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> AuditEventDetails:
    webhook_id, api_key_id = await _get_webhook_key_audit_target(
        role, session, workflow_id
    )
    return AuditEventDetails(
        resource_id=api_key_id,
        data={
            "webhook_id": str(webhook_id) if webhook_id is not None else None,
        },
    )


async def _webhook_key_audit_result(
    _result: WebhookApiKeyGenerateResponse,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> AuditEventDetails:
    _, api_key_id = await _get_webhook_key_audit_target(role, session, workflow_id)
    return AuditEventDetails(resource_id=api_key_id)


@router.post(
    "/{workflow_id}/webhook",
    status_code=status.HTTP_201_CREATED,
    tags=["triggers"],
    dependencies=[ManagedWorkflowWriteGuard],
)
@require_scope("workflow:update")
async def create_webhook(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: WebhookCreate,
) -> WebhookRead:
    """Create a webhook for a workflow."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace ID is required"
        )
    try:
        webhook = await webhook_service.create_webhook(
            role=role,
            session=session,
            workflow_id=workflow_id,
            params=params,
        )
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return WebhookRead.model_validate(webhook, from_attributes=True)


@router.get(
    "/{workflow_id}/webhook",
    tags=["triggers"],
)
@require_scope("workflow:read")
async def get_webhook(
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WebhookRead:
    """Get the webhook from a workflow."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace ID is required"
        )
    webhook = await webhook_service.get_webhook(
        session=session,
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
    )
    if webhook is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found"
        )
    return WebhookRead.model_validate(webhook, from_attributes=True)


@router.patch(
    "/{workflow_id}/webhook",
    tags=["triggers"],
    status_code=status.HTTP_200_OK,
)
@require_scope("workflow:update")
async def update_webhook(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: WebhookUpdate,
) -> WebhookRead:
    """Update the webhook for a workflow. We currently supprt only one webhook per workflow."""
    try:
        webhook = await webhook_service.update_webhook(
            role=role,
            session=session,
            workflow_id=workflow_id,
            params=params,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return WebhookRead.model_validate(webhook, from_attributes=True)


# ----- Workflow Case Triggers ----- #


@router.post(
    "/{workflow_id}/case-trigger",
    status_code=status.HTTP_201_CREATED,
    tags=["triggers"],
    response_model=CaseTriggerRead,
)
@require_scope("workflow:create")
async def create_case_trigger(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: CaseTriggerCreate,
) -> CaseTriggerRead:
    """Create or replace the case trigger configuration for a workflow."""
    service = CaseTriggersService(session, role=role)
    try:
        case_trigger = await service.upsert_case_trigger(workflow_id, params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return CaseTriggerRead.model_validate(case_trigger, from_attributes=True)


@router.get(
    "/{workflow_id}/case-trigger",
    tags=["triggers"],
    response_model=CaseTriggerRead,
)
@require_scope("workflow:read")
async def get_case_trigger(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> CaseTriggerRead:
    """Get the case trigger configuration for a workflow."""
    service = CaseTriggersService(session, role=role)
    try:
        case_trigger = await service.get_case_trigger(workflow_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return CaseTriggerRead.model_validate(case_trigger, from_attributes=True)


@router.patch(
    "/{workflow_id}/case-trigger",
    tags=["triggers"],
    status_code=status.HTTP_200_OK,
    response_model=CaseTriggerRead,
)
@require_scope("workflow:update")
async def update_case_trigger(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: CaseTriggerUpdate,
) -> CaseTriggerRead:
    """Update the case trigger configuration for a workflow."""
    service = CaseTriggersService(session, role=role)
    try:
        case_trigger = await service.update_case_trigger(workflow_id, params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return CaseTriggerRead.model_validate(case_trigger, from_attributes=True)


@router.post(
    "/{workflow_id}/webhook/api-key",
    tags=["triggers"],
    status_code=status.HTTP_201_CREATED,
)
@require_scope("workflow:update")
@audit_log(
    resource_type="webhook_api_key",
    action="create",
    attempt_metadata=_generate_webhook_key_audit_details,
    terminal_metadata=_webhook_key_audit_result,
)
async def generate_webhook_api_key(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WebhookApiKeyGenerateResponse:
    """Create or rotate the API key for a webhook."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace ID is required"
        )
    webhook = await webhook_service.get_webhook(
        session=session,
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
    )
    if webhook is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found"
        )
    # Lock the webhook row and reload api_key so concurrent first-key requests
    # serialize instead of racing on the unique webhook_id constraint.
    await session.refresh(webhook, with_for_update=True)
    now = datetime.now(UTC)
    generated = generate_api_key()
    preview = generated.preview()
    api_key = webhook.api_key
    if api_key is None:
        api_key = WebhookApiKey(
            workspace_id=role.workspace_id,
            webhook_id=webhook.id,
            hashed=generated.hashed,
            salt=generated.salt_b64,
            preview=preview,
        )
        webhook.api_key = api_key
    else:
        api_key.workspace_id = role.workspace_id
        api_key.hashed = generated.hashed
        api_key.salt = generated.salt_b64
        api_key.preview = preview
        api_key.last_used_at = None
        api_key.revoked_at = None
        api_key.revoked_by = None
    api_key.created_at = now
    api_key.updated_at = now
    session.add(api_key)
    await session.commit()
    return WebhookApiKeyGenerateResponse(
        api_key=generated.raw,
        preview=preview,
        created_at=now,
    )


@router.post(
    "/{workflow_id}/webhook/api-key/revoke",
    tags=["triggers"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("workflow:update")
@audit_log(
    resource_type="webhook_api_key",
    action="revoke",
    attempt_metadata=_webhook_key_target_audit_details,
)
async def revoke_webhook_api_key(
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> None:
    """Revoke the current API key for a webhook."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace ID is required"
        )
    webhook = await webhook_service.get_webhook(
        session=session,
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
    )
    if webhook is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found"
        )
    now = datetime.now(UTC)
    api_key = webhook.api_key
    if api_key is None or api_key.revoked_at is not None:
        return
    api_key.revoked_at = now
    api_key.revoked_by = role.user_id
    api_key.updated_at = now
    session.add(api_key)
    await session.commit()


@router.delete(
    "/{workflow_id}/webhook/api-key",
    tags=["triggers"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("workflow:delete")
@audit_log(
    resource_type="webhook_api_key",
    action="delete",
    attempt_metadata=_webhook_key_target_audit_details,
)
async def delete_webhook_api_key(
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> None:
    """Delete the current API key for a webhook."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace ID is required"
        )
    webhook = await webhook_service.get_webhook(
        session=session,
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
    )
    if webhook is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found"
        )
    # Lock the webhook row and reload api_key before reading it so a delete
    # serializes with concurrent key generation/rotation.
    await session.refresh(webhook, with_for_update=True)
    api_key = webhook.api_key
    if api_key is None:
        return
    await session.delete(api_key)
    webhook.api_key = None
    await session.commit()


@router.post(
    "/{workflow_id}/move", tags=["workflows"], status_code=status.HTTP_204_NO_CONTENT
)
@require_scope("workflow:update")
async def move_workflow_to_folder(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    params: WorkflowMoveToFolder,
) -> None:
    """Move a workflow to a different folder.

    If folder_id is null, the workflow will be moved to the root (no folder).
    """
    service = WorkflowFolderService(session, role=role)

    # Verify the folder exists if provided
    path = params.folder_path
    if path is not None and path != "/":
        folder = await service.get_folder_by_path(path)
        if not folder:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found"
            )
    else:
        folder = None

    try:
        await service.move_workflow(workflow_id, folder)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
