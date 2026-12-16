"""Standalone MCP server for Tracecat workflow management.

Exposes workflow operations to external MCP clients (Claude Desktop, Cursor, etc.).
Users authenticate via their existing Tracecat OIDC login.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import uuid
from collections import defaultdict, deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import (
    Annotated,
    Any,
    Literal,
    NamedTuple,
    NotRequired,
    TypedDict,
    cast,
    get_args,
)

import orjson
import yaml
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from google.protobuf.json_format import MessageToDict
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    WithJsonSchema,
)
from redis.asyncio import Redis as AsyncRedis
from slugify import slugify
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.session_views.service import AgentSessionViewsService
from tracecat_ee.cases.views.schemas import (
    CaseViewCreate,
    CaseViewListRead,
    CaseViewPinUpdate,
    CaseViewRead,
    CaseViewSort,
    CaseViewUpdate,
)
from tracecat_ee.cases.views.service import CaseViewsService
from tracecat_ee.tunnels.gateways import TunnelGatewayUnavailableError
from tracecat_ee.tunnels.pangolin import PangolinError
from tracecat_ee.tunnels.schemas import (
    NativeTunnelCreate,
    NativeTunnelCreated,
    NativeTunnelEnrollment,
    TunnelRead,
    TunnelStatusRead,
    TunnelTarget,
)
from tracecat_ee.tunnels.service import TunnelsService
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate
from tracecat_ee.workflow_run_views.service import WorkflowRunViewsService

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.authoring_context import (
    ActionContextResponse,
    ActionDiscoveryResponse,
    EnabledModelInfo,
    build_enabled_models,
    build_example_from_schema,
    build_secret_hints,
    build_variable_hints,
    evaluate_configuration,
    load_oauth_inventory,
    load_secret_inventory,
    optional_secret_names,
    secrets_to_requirements,
)
from tracecat.agent.authoring_context import (
    WorkflowAuthoringContextResponse as SharedWorkflowAuthoringContextResponse,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.match_service import AgentCatalogMatchService
from tracecat.agent.catalog.schemas import AgentCatalogRead, CatalogModelMatchRead
from tracecat.agent.common.stream_types import StreamEventType, UnifiedStreamEvent
from tracecat.agent.folders.service import AgentFolderService
from tracecat.agent.peers.constants import (
    DEFAULT_PEER_MAX_HOPS,
    DEFAULT_PEER_MAX_TURNS,
)
from tracecat.agent.peers.schemas import (
    AgentPeerGroupCreate,
    AgentPeerGroupMemberRead,
    AgentPeerGroupRead,
)
from tracecat.agent.peers.service import AgentPeerGroupService
from tracecat.agent.preset.approvers import AgentPresetApproverService
from tracecat.agent.preset.schemas import (
    AgentPresetApproverRead,
    AgentPresetApproverRef,
    AgentPresetApproversUpdate,
    AgentPresetChannelToolGroup,
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetSkillBindingBase,
    AgentPresetUpdate,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.builtin_views import BuiltinAgentSessionViewsService
from tracecat.agent.session.schemas import AgentSessionCreate
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.search_schemas import AgentSessionSearchItem
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import (
    AgentSessionEntity,
    AgentSessionStatusGroup,
)
from tracecat.agent.session.view_schemas import (
    AgentSessionViewOrder,
    AgentSessionViewQuery,
    AgentSessionViewRead,
)
from tracecat.agent.skill.folders.service import SkillFolderService
from tracecat.agent.skill.schemas import (
    SkillCreate,
    SkillDownloadPreparedResponse,
    SkillDraftAttachUploadedBlobOp,
    SkillDraftDeleteFileOp,
    SkillDraftFileRead,
    SkillDraftOperation,
    SkillDraftPatch,
    SkillDraftRead,
    SkillPath,
    SkillReadMinimal,
    SkillUploadSessionCreate,
    SkillVersionRead,
)
from tracecat.agent.skill.service import SkillService
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.events import StreamDelta, StreamEnd, StreamError
from tracecat.agent.subagents import AgentSubagentsConfig, AttachedSubagentRef
from tracecat.agent.tools import create_tool_from_registry
from tracecat.agent.types import OutputType
from tracecat.audit.logger import AuditEventDetails, audit_log
from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.build_info import AppVersionRead, get_app_version_info
from tracecat.case_types.schemas import (
    CaseTypeCreate,
    CaseTypeDefinition,
    CaseTypePreviewCreate,
    CaseTypePreviewRead,
    CaseTypeRead,
    CaseTypeReadMinimal,
    CaseTypeUpdate,
)
from tracecat.case_types.service import (
    CaseTypesService,
    RenderedTask,
    record_case_task_run,
    render_case_task_run_text,
    render_case_tasks,
)
from tracecat.case_types.store import read_case_type_ref
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownDefinitionCreate,
    CaseDropdownDefinitionRead,
    CaseDropdownDefinitionUpdate,
    CaseDropdownOptionCreate,
    CaseDropdownOptionRead,
    CaseDropdownOptionUpdate,
    CaseDropdownValueInput,
    CaseDropdownValueRead,
)
from tracecat.cases.dropdowns.service import (
    CaseDropdownDefinitionsService,
    CaseDropdownValuesService,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationCapabilities,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
)
from tracecat.cases.durations.service import CaseDurationDefinitionService
from tracecat.cases.enums import (
    CaseEventType,
    CaseFieldKind,
    CaseListLayout,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
    CaseVerdict,
    CaseViewVisibility,
)
from tracecat.cases.event_schemas import CaseEventsWithUsers, CaseStateRead
from tracecat.cases.events import CaseEventsService
from tracecat.cases.replay import CaseStateService
from tracecat.cases.schemas import (
    DEFAULT_CASE_TYPE,
    CaseBatchResponse,
    CaseCommentCreate,
    CaseCommentRead,
    CaseCommentThreadRead,
    CaseCommentUpdate,
    CaseCreate,
    CaseFieldCreate,
    CaseFieldRead,
    CaseFieldReadMinimal,
    CaseFieldUpdate,
    CaseParentRead,
    CaseReadMinimal,
    CaseTaskCreate,
    CaseTaskGroupRead,
    CaseTaskUpdate,
    CaseTypeRef,
    CaseUpdate,
)
from tracecat.cases.search_schemas import CaseSearchOrder, CaseSearchRequest
from tracecat.cases.service import (
    CaseCommentsService,
    CaseFieldsService,
    CasesService,
    CaseTasksService,
)
from tracecat.cases.tags.schemas import CaseTagRead
from tracecat.cases.tags.service import CaseTagsService
from tracecat.change_sets.overrides import (
    OverridesService,
    export_override_records,
)
from tracecat.change_sets.schemas import OverrideListRead, OverrideRecord
from tracecat.change_sets.types import OverrideExportCutOff, OverrideFilters
from tracecat.chat.schemas import BasicChatRequest
from tracecat.content_pack.schemas import (
    ConnectionTestRead,
    ConnectionTestRequest,
    ContentPackRead,
)
from tracecat.content_pack.service import (
    ContentPackDisabledError,
    ContentPackService,
)
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import (
    Action,
    CaseTask,
    Table,
    Workflow,
    WorkflowDefinition,
    WorkspaceVariable,
)
from tracecat.dsl.common import DSLInput, build_action_statements_from_actions
from tracecat.dsl.schemas import ActionStatement
from tracecat.dsl.validation import (
    format_input_schema_validation_error,
    normalize_trigger_inputs,
)
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    RegistryActionValidationError,
    RegistryError,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatCredentialsNotFoundError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.forms.access import can_read_form_config
from tracecat.forms.enums import FormStatus
from tracecat.forms.exceptions import FormError
from tracecat.forms.schemas import FormConfig, FormRead, FormReadMinimal, FormUpdate
from tracecat.forms.service import FormsService
from tracecat.identifiers.workflow import (
    WorkflowExecutionID,
    WorkflowIDShort,
    WorkflowUUID,
    exec_id_to_parts,
)
from tracecat.integrations.enums import IntegrationStatus, OAuthGrantType
from tracecat.integrations.providers import all_providers
from tracecat.integrations.service import IntegrationService
from tracecat.logger import logger
from tracecat.managed_resources.guard import (
    LOCKED_MESSAGE,
    ManagedResourceLockedError,
    ensure_unmanaged,
)
from tracecat.mcp.action_discovery import list_action_entry_page
from tracecat.mcp.auth import (
    create_mcp_auth,
    get_token_identity,
    list_workspaces_for_request,
    resolve_org_role_for_request,
    resolve_role_for_request,
)
from tracecat.mcp.config import (
    TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS,
    TRACECAT_MCP__MAX_INPUT_SIZE_BYTES,
    TRACECAT_MCP__RATE_LIMIT_BURST,
    TRACECAT_MCP__RATE_LIMIT_RPS,
)
from tracecat.mcp.extensions import load_mcp_extensions
from tracecat.mcp.json_patch import apply_json_patch_operations
from tracecat.mcp.middleware import (
    MCPClientConnectionMiddleware,
    MCPErrorHandlingMiddleware,
    MCPInputSizeLimitMiddleware,
    MCPLoggingMiddleware,
    MCPRateLimitingMiddleware,
    MCPRequestAuditMiddleware,
    MCPTimeoutMiddleware,
    ToolRefusalLogFilter,
)
from tracecat.mcp.schemas import (
    JsonPatchOperation,
    LayoutActionPosition,
    LayoutPosition,
    LayoutViewport,
    MCPPaginatedResponse,
    MCPTriggerListResponse,
    MCPTruncationInfo,
    MCPTruncationSummary,
    ValidationResponse,
    WorkflowActionDetailResponse,
    WorkflowActionIndexEntry,
    WorkflowActionListResponse,
    WorkflowActionLockResponse,
    WorkflowActionRunEntry,
    WorkflowActionRunsResponse,
    WorkflowActionSummary,
    WorkflowEditDocument,
    WorkflowEditResponse,
    WorkflowGraphResponse,
    WorkflowLayout,
    WorkflowYamlPayload,
)
from tracecat.mcp.workflow_graph import build_workflow_graph
from tracecat.notifications.enums import NotificationResourceType, SubscriptionState
from tracecat.notifications.schemas import (
    MessageCreate,
    NotificationPreferenceRead,
    NotificationRead,
    NotificationUpdate,
    UnreadCount,
)
from tracecat.notifications.service import (
    MessageRateLimitError,
    NotificationInboxService,
    NotificationPreferencesService,
    NotificationSendService,
)
from tracecat.notifications.subscriptions.schemas import (
    MySubscriptionRead,
    SubscriberRead,
)
from tracecat.notifications.subscriptions.service import (
    NotificationSubscriptionService,
)
from tracecat.notifications.types import ResourceRef
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
    Page,
    PageParams,
    PaginationError,
)
from tracecat.redis.auth import create_redis_client
from tracecat.redis.client import resolve_redis_url
from tracecat.registry.actions.schemas import TemplateAction
from tracecat.registry.actions.service import (
    RegistryActionsService,
)
from tracecat.registry.actions.service import (
    validate_action_template as validate_template_action_impl,
)
from tracecat.registry.constants import (
    DEFAULT_LOCAL_REGISTRY_ORIGIN,
    DEFAULT_REGISTRY_ORIGIN,
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.repositories.schemas import RegistryRepositorySync
from tracecat.registry.repositories.service import RegistryReposService
from tracecat.registry.repository import Repository
from tracecat.response_actions.case_events import prepare_case_response_run
from tracecat.response_actions.check_runs import (
    case_task_run_inputs,
    start_check_run,
    start_run,
)
from tracecat.response_actions.defend import list_defend_techniques as list_defend
from tracecat.response_actions.enums import (
    DefendTactic,
    ResponseActionKind,
    ResponseActionSortBy,
)
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import (
    DefendCatalogRead,
    ResponseActionCall,
    ResponseActionCheckRunCreate,
    ResponseActionClassification,
    ResponseActionCreate,
    ResponseActionRead,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.service import SecretsService, secret_key_names
from tracecat.storage import blob
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    retrieve_stored_object,
)
from tracecat.tables.common import coerce_optional_to_utc_datetime
from tracecat.tables.enums import SqlType
from tracecat.tables.folders.service import TableFolderService
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowHistoryRead,
    TableRowInsert,
    TableRowStateRead,
    TableSchemaEventsRead,
    TableUpdate,
)
from tracecat.tables.service import TablesService
from tracecat.tags.schemas import TagCreate, TagRead, TagUpdate
from tracecat.tags.service import TagsService
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.schemas import OrganizationLimitsRead
from tracecat.tiers.service import OrgLimitsService
from tracecat.triggers.dependencies import TRIGGERS_ENTITLEMENT
from tracecat.triggers.enums import (
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.runs.schemas import (
    TriggerRunOrigin,
    TriggerRunRead,
    TriggerStoppedEventRead,
)
from tracecat.triggers.runs.service import TriggerRunsService
from tracecat.triggers.schemas import (
    TRIGGER_SEARCH_MAX_LENGTH,
    BindingTarget,
    EventSourceConfig,
    EventSourceCreate,
    EventSourceRead,
    EventSourceUpdate,
    ManagedSnsSettingsRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerConfig,
    TriggerCreate,
    TriggerOrderBy,
    TriggerRead,
    TriggerSortDirection,
    TriggerUpdate,
)
from tracecat.triggers.service import (
    TriggersService,
    managed_sns_settings,
    read_event_source,
)
from tracecat.validation.schemas import (
    ValidationDetail,
    ValidationResult,
)
from tracecat.validation.service import validate_dsl
from tracecat.variables.schemas import VariableCreate, VariableUpdate
from tracecat.variables.service import VariablesService
from tracecat.views.schemas import ViewSort, ViewVisibility
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks.schemas import WebhookMethod, WebhookRead, WebhookUpdate
from tracecat.workflow.case_triggers.schemas import (
    CASE_TRIGGER_EVENT_TYPES,
    CaseTriggerConfig,
    CaseTriggerRead,
    CaseTriggerUpdate,
)
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.events.activity import WorkflowActivityService
from tracecat.workflow.events.schemas import WorkflowActivityPage
from tracecat.workflow.executions.correlation import (
    CASE_TASK_CORRELATION_KIND,
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.enums import (
    WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES,
    ExecutionType,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.executions.rerun import WorkflowRerunPlan
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionActionResultResponse,
    WorkflowExecutionDetailResponse,
    WorkflowExecutionEventCompact,
    WorkflowExecutionSummaryResponse,
)
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.executions.shaping import (
    DEFAULT_ACTION_RESULT_WINDOW_BYTES,
    MAX_ACTION_RESULT_WINDOW_BYTES,
    build_execution_events,
    build_execution_summary,
    select_execution_events,
    strip_event_results,
    window_result_text,
)
from tracecat.workflow.executions.view_schemas import (
    WorkflowRunViewOrder,
    WorkflowRunViewQuery,
    WorkflowRunViewRead,
)
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.draft import (
    WorkflowEditError,
    apply_layout_to_workflow,
    build_workflow_edit_document,
    canonicalize_workflow_edit_document,
    compute_workflow_edit_revision,
    extract_layout_positions,
    normalize_workflow_edit_document_for_persisted_revision,
    parse_workflow_edit_request,
    persist_workflow_edit_document,
    replace_workflow_definition_from_dsl,
    replace_workflow_schedules,
    validate_workflow_edit_document,
    validate_workflow_patch_payload,
    workflow_edit_document_changed_sections,
    workflow_edit_document_payload,
)
from tracecat.workflow.management.folders.service import WorkflowFolderService
from tracecat.workflow.management.layout import (
    WorkflowActionLayoutInput,
    auto_generate_layout,
    graph_requires_relayout,
)
from tracecat.workflow.management.management import (
    WorkflowsManagementService,
    assert_workflow_alias_allowed,
)
from tracecat.workflow.management.schemas import WorkflowCreate, WorkflowUpdate
from tracecat.workflow.schedules.schemas import (
    ScheduleRead,
)
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workflow.tags.service import WorkflowTagsService
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspaces.schemas import (
    WorkspaceSettingsRead,
    WorkspaceSettingsUpdate,
    WorkspaceUpdate,
)
from tracecat.workspaces.service import WorkspaceService

type MCPWorkflowUUID = Annotated[
    WorkflowUUID,
    WithJsonSchema(
        {
            "type": "string",
            "title": "Workflow ID",
            "description": "Tracecat workflow UUID or short workflow ID.",
        }
    ),
]


_PRESET_REASONING_EFFORT_DESCRIPTION = (
    "Reasoning effort agent runs request, from off to max. A level the model "
    "does not support runs as the nearest lower supported level. Omit it on "
    "create to default to medium (rounded to the nearest supported level; off "
    "for non-reasoning models)."
)
_PRESET_ENABLE_THINKING_DESCRIPTION = (
    "Deprecated: use reasoning_effort. true sets high, false sets off; "
    "reasoning_effort wins when both are given."
)
_PRESET_UPDATE_ENABLE_THINKING_DESCRIPTION = (
    "Deprecated: use reasoning_effort. true keeps a level above off and turns "
    "off into high; false sets off. reasoning_effort wins when both are given."
)
_PRESET_USE_IN_CHAT_DESCRIPTION = (
    "Make this preset selectable in workspace chat. Only set this when the user "
    "explicitly asks to enable or disable the preset in chat; otherwise omit it."
)
_PRESET_TOOL_TUNNELS_DESCRIPTION = (
    "Workspace tunnel name keyed by registry action name, for actions that "
    "reach private hosts (e.g. an on-prem API). MCP servers set their tunnel "
    "on the MCP integration instead."
)
_PRESET_RESOURCE_BINDINGS_DESCRIPTION = (
    "Tables and cases the agent may use, each as `kind` (`table` or `case`), "
    "`resource_id`, and `access` (`read` or `write`; write includes read). "
    "The agent gets tools pinned to each resource and cannot reach others "
    "through them. Binding needs `table:read` or `case:read`, plus "
    "`table:update` or `case:update` for `write`. Get table IDs from "
    "`list_tables` and case IDs from `list_cases`."
)


def _coerce_uuid_arg(value: uuid.UUID | str, field_name: str) -> uuid.UUID:
    """Coerce a UUID argument for direct Python callers and tests."""
    if isinstance(value, uuid.UUID):
        return value
    display_name = field_name.replace("_id", " ID").replace("_", " ")
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ToolError(f"Invalid {display_name}") from exc


def _validation_result_payload(vr: ValidationResult) -> MCPValidationErrorPayload:
    """Serialize a validation result for user-facing error output."""
    payload = cast(
        dict[str, object], vr.root.model_dump(mode="json", exclude_none=True)
    )
    if "msg" in payload and "message" not in payload:
        payload["message"] = payload["msg"]
    raw_detail = payload.get("detail")
    if isinstance(raw_detail, list):
        payload["details"] = [
            (
                {
                    "type": detail.get("type", ""),
                    "msg": detail.get("msg", str(detail)),
                    "loc": list(detail.get("loc", ()) or ()),
                }
                if isinstance(detail, dict)
                else {
                    "type": getattr(detail, "type", ""),
                    "msg": getattr(detail, "msg", str(detail)),
                    "loc": list(getattr(detail, "loc", ()) or ()),
                }
            )
            for detail in raw_detail
        ]
    return cast(MCPValidationErrorPayload, payload)


def _raise_dsl_validation_tool_error(
    validation_results: Collection[ValidationResult],
) -> None:
    if validation_results:
        raise ToolError(
            json.dumps(
                {
                    "type": "validation_error",
                    "message": f"{len(validation_results)} validation error(s)",
                    "status": "error",
                    "errors": [
                        _validation_result_payload(result)
                        for result in validation_results
                    ],
                },
                default=str,
            )
        )


def _validate_trigger_inputs_payload(
    dsl_input: DSLInput,
    parsed_inputs: object | None,
) -> object | None:
    """Validate already-parsed trigger inputs using the DSL entrypoint schema."""
    expects = dsl_input.entrypoint.expects
    if not expects:
        return parsed_inputs

    try:
        normalize_trigger_inputs(
            expects,
            {} if parsed_inputs is None else parsed_inputs,
            model_name="TriggerInputsValidator",
        )
    except ValidationError as exc:
        details = ValidationDetail.list_from_pydantic(exc)
        raise ToolError(
            json.dumps(
                {
                    "type": "validation_error",
                    "message": format_input_schema_validation_error(details),
                    "status": "error",
                    "details": [
                        {
                            "type": detail.type,
                            "msg": detail.msg,
                            "loc": (
                                list(detail.loc) if detail.loc is not None else None
                            ),
                        }
                        for detail in details
                    ],
                    "input_schema": {
                        field_name: field.model_dump(mode="json")
                        for field_name, field in expects.items()
                    },
                },
                default=str,
            )
        ) from exc

    return parsed_inputs


async def _resolve_workspace_role(workspace_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
    """Resolve workspace UUID + role from current token."""
    workspace_id = _coerce_uuid_arg(workspace_id, "workspace_id")
    try:
        role = await resolve_role_for_request(workspace_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return workspace_id, role


async def _resolve_org_role(
    org_id: uuid.UUID | None = None,
) -> Role:
    """Resolve a role with organization context for the caller's token.

    Queries the caller's active OrganizationMembership rows directly. Errors
    with a clear message on the multi-org case; multi-org callers must pass
    org_id explicitly unless the token itself is scoped to exactly one
    organization (see `resolve_org_role_for_request`).
    """
    try:
        return await resolve_org_role_for_request(organization_id=org_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _role_workspace_id(role: Role) -> uuid.UUID:
    """Return the resolved workspace id for an MCP workspace role."""
    if role.workspace_id is None:
        raise ToolError("Resolved role is missing workspace context")
    return role.workspace_id


def _role_organization_id(role: Role) -> uuid.UUID:
    """Return the resolved organization id for an MCP workspace role."""
    if role.organization_id is None:
        raise ToolError("Resolved role is missing organization context")
    return role.organization_id


def _role_user_id(role: Role) -> uuid.UUID:
    """Return the authenticated user id for an MCP workspace role."""
    if role.user_id is None:
        raise ToolError("Resolved role is missing user context")
    return role.user_id


def _normalize_folder_path_arg(path: str, *, allow_root: bool = True) -> str:
    """Normalize a user-supplied folder path."""
    raw = path.strip()
    if not raw:
        raise ToolError("Path is required")
    if raw == "/":
        if allow_root:
            return raw
        raise ToolError("Root path '/' is not valid for this operation")
    if not raw.startswith("/"):
        raise ToolError("Path must start with '/'")

    parts = [part for part in raw.split("/") if part]
    if any(part in {".", ".."} for part in parts):
        raise ToolError("Path cannot contain '.' or '..' segments")
    if not parts:
        if allow_root:
            return "/"
        raise ToolError("Root path '/' is not valid for this operation")
    return f"/{'/'.join(parts)}/"


def _get_supported_output_type_literals() -> list[str]:
    """Return the supported primitive output_type literal values."""
    output_type_value = getattr(OutputType, "__value__", OutputType)
    for arg in get_args(output_type_value):
        literal_values = get_args(arg)
        if literal_values and all(isinstance(value, str) for value in literal_values):
            return sorted(literal_values)
    return []


def _build_output_type_context() -> dict[str, Any]:
    """Return compact authoring guidance for preset output_type."""
    return {
        "supported_literals": _get_supported_output_type_literals(),
        "accepts_json_schema": True,
        "examples": {
            "primitive": "str",
            "structured": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "severity": {"type": "string"},
                },
                "required": ["summary"],
            },
        },
        "notes": [
            "Set an output_type only when the user explicitly asks for "
            "structured output. Otherwise leave it unset.",
            "When the user does ask: use a literal string output_type for a "
            "primitive response, or a JSON Schema object for structured output.",
            "Prefer no output_type at all. The agent's side effects — cases "
            "opened, messages sent, rows written — are its output.",
            "Define an output_type only when a downstream deterministic step "
            "must branch on the returned value. If nothing consumes it, it is "
            "ceremony that duplicates data the tool calls already recorded, and "
            "the two copies can silently disagree.",
            "An agent whose job is to communicate (Slack, Teams, chat, opening "
            "a case) should call the tool that does it rather than returning a "
            "message-shaped object for something else to send.",
            "Ask the user before adding an output_type schema.",
            "Omitting output_type on update_agent_preset leaves the existing "
            "value unchanged. Pass clear_output_type=true on update_agent_preset "
            "to remove it. core.presets.update_preset still cannot clear it; "
            "the REST PATCH accepts an explicit null.",
        ],
    }


async def _build_integrations_inventory(role: Role) -> IntegrationsInventoryResponse:
    """Build integration inventory for workflow and preset authoring."""
    async with IntegrationService.with_session(role=role) as svc:
        # Report workspace-level integration status (matching the /integrations
        # UI and runtime/validation readiness checks), not per-user rows. An
        # OAuth provider configured by any workspace member counts as available.
        # authorization_code integrations are per-user, so multiple rows can
        # share a provider key; keep the most-progressed status deterministically.
        integrations = await svc.list_integrations()
        status_rank = {
            IntegrationStatus.NOT_CONFIGURED: 0,
            IntegrationStatus.CONFIGURED: 1,
            IntegrationStatus.REAUTH_REQUIRED: 2,
            IntegrationStatus.CONNECTED: 3,
        }
        existing: dict[tuple[str, OAuthGrantType], Any] = {}
        for integration in integrations:
            key = (integration.provider_id, integration.grant_type)
            current = existing.get(key)
            if current is None or status_rank.get(
                integration.status, 0
            ) > status_rank.get(current.status, 0):
                existing[key] = integration
        mcp_integrations = await svc.list_mcp_integrations()
        oauth_providers: list[OAuthProviderInventoryItem] = []
        for provider_impl in all_providers():
            metadata = provider_impl.metadata
            integration = existing.get((provider_impl.id, provider_impl.grant_type))
            oauth_providers.append(
                OAuthProviderInventoryItem(
                    provider_id=provider_impl.id,
                    name=metadata.name,
                    description=metadata.description,
                    grant_type=provider_impl.grant_type.value,
                    enabled=metadata.enabled,
                    requires_config=metadata.requires_config,
                    integration_status=(
                        integration.status.value
                        if integration
                        else IntegrationStatus.NOT_CONFIGURED.value
                    ),
                )
            )

        for custom_provider in await svc.list_custom_providers():
            integration = existing.get(
                (custom_provider.provider_id, custom_provider.grant_type)
            )
            oauth_providers.append(
                OAuthProviderInventoryItem(
                    provider_id=custom_provider.provider_id,
                    name=custom_provider.name,
                    description=custom_provider.description or "Custom OAuth provider",
                    grant_type=custom_provider.grant_type.value,
                    enabled=True,
                    requires_config=True,
                    integration_status=(
                        integration.status.value
                        if integration
                        else IntegrationStatus.NOT_CONFIGURED.value
                    ),
                )
            )

        return IntegrationsInventoryResponse(
            mcp_integrations=[
                IntegrationMCPItem(
                    id=integration.id,
                    name=integration.name,
                    slug=integration.slug,
                    description=integration.description,
                    server_type=integration.server_type,
                    auth_type=integration.auth_type.value,
                    oauth_integration_id=integration.oauth_integration_id,
                    tunnel_id=integration.tunnel_id,
                    timeout=integration.timeout,
                    attachable_to_agent_preset=True,
                )
                for integration in mcp_integrations
            ],
            oauth_providers=oauth_providers,
            notes=[
                "Only mcp_integrations can be attached directly to agent presets via mcp_integration_ids.",
                "oauth_providers describe broader workspace integration availability and connection status.",
            ],
        )


class ResolvedPresetModel(NamedTuple):
    model_name: str
    model_provider: str
    catalog_id: uuid.UUID


async def _resolve_agent_preset_model(
    role: Role,
    *,
    model_name: str | None,
    model_provider: str | None,
) -> ResolvedPresetModel:
    """Resolve explicit or default model inputs for preset creation."""
    if role.workspace_id is None:
        raise ToolError("Preset creation requires workspace context.")

    if model_name is not None or model_provider is not None:
        if not model_name or not model_provider:
            raise ToolError(
                "model_name and model_provider must both be provided when setting an explicit model"
            )
        async with AgentModelAccessService.with_session(role=role) as access_svc:
            enabled = await access_svc.get_workspace_models(role.workspace_id)
        matches = [
            row
            for row in enabled
            if row.model_name == model_name and row.model_provider == model_provider
        ]
        if not matches:
            raise ToolError(
                f"Model '{model_name}' for provider '{model_provider}' is not enabled for this workspace"
            )
        entry = next((m for m in matches if m.custom_provider_id is None), matches[0])
        return ResolvedPresetModel(entry.model_name, entry.model_provider, entry.id)

    async with AgentManagementService.with_session(role=role) as svc:
        default_selection = await svc.get_default_model_selection()
    if default_selection is None:
        raise ToolError(
            "No default model is enabled for this organization. Set an enabled "
            "catalog model as the default, or pass model_name and model_provider explicitly."
        )
    async with AgentModelAccessService.with_session(role=role) as access_svc:
        if not await access_svc.is_catalog_enabled(
            default_selection.catalog_id, workspace_id=role.workspace_id
        ):
            raise ToolError("Default model is not enabled for this workspace.")
    return ResolvedPresetModel(
        default_selection.model_name,
        default_selection.model_provider,
        default_selection.catalog_id,
    )


_WORKFLOW_YAML_TOP_LEVEL_KEYS = frozenset(
    {"definition", "layout", "schedules", "case_trigger"}
)


class MCPMessageResponse(BaseModel):
    """Common message-only MCP response."""

    message: str


class CaseDropdownOptionInput(BaseModel):
    """Option payload for MCP case dropdown creation."""

    label: str = Field(min_length=1, max_length=255)
    ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Slug identifier. Defaults to the slugified label.",
    )
    icon_name: str | None = Field(default=None, max_length=100)
    color: str | None = Field(default=None, max_length=50)
    position: int | None = Field(
        default=None, description="Sort position. Defaults to the list order."
    )


class WorkspaceSummaryResponse(BaseModel):
    """Workspace visible to the MCP caller."""

    id: uuid.UUID
    name: str
    org_id: uuid.UUID
    org_slug: str


class WorkspaceAttachmentTypesResponse(BaseModel):
    """Attachment file types allowed in a workspace."""

    workspace_id: uuid.UUID
    allowed_extensions: list[str] | None = Field(
        description="Workspace override, or null when using system defaults."
    )
    allowed_mime_types: list[str] | None = Field(
        description="Workspace override, or null when using system defaults."
    )
    effective_allowed_extensions: list[str]
    effective_allowed_mime_types: list[str]


_ATTACHMENT_EXTENSION_PATTERN = re.compile(r"^\.[a-z0-9][a-z0-9_+-]*$")
_ATTACHMENT_MIME_TYPE_PATTERN = re.compile(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$"
)


def _normalize_attachment_extensions(values: list[str]) -> list[str]:
    """Lowercase, dot-prefix, validate, and dedupe attachment extensions."""
    normalized: list[str] = []
    for value in values:
        ext = value.strip().lower()
        if ext and not ext.startswith("."):
            ext = f".{ext}"
        if not _ATTACHMENT_EXTENSION_PATTERN.fullmatch(ext):
            raise ToolError(
                f"Invalid file extension {value!r}. Use a value like '.pdf' or 'pdf'."
            )
        if ext not in normalized:
            normalized.append(ext)
    return normalized


def _normalize_attachment_mime_types(values: list[str]) -> list[str]:
    """Lowercase, validate, and dedupe attachment MIME types."""
    normalized: list[str] = []
    for value in values:
        mime_type = value.strip().lower()
        if not _ATTACHMENT_MIME_TYPE_PATTERN.fullmatch(mime_type):
            raise ToolError(
                f"Invalid MIME type {value!r}. Use a value like 'application/pdf' "
                "without wildcards or parameters."
            )
        if mime_type not in normalized:
            normalized.append(mime_type)
    return normalized


class MCPValidationDetailPayload(TypedDict):
    """JSON-safe validation detail payload."""

    type: str
    msg: str
    loc: list[object] | None


class MCPValidationErrorPayload(TypedDict, total=False):
    """JSON-safe validation error payload."""

    type: object
    status: object
    msg: object
    message: object
    details: list[MCPValidationDetailPayload]
    input_schema: dict[str, object]


class WorkflowSummaryResponse(BaseModel):
    """Compact workflow metadata returned by create/get/list tools."""

    id: WorkflowUUID
    title: str | None = None
    description: str | None = None
    status: str | None = None
    version: int | None = None
    alias: str | None = None
    entrypoint: str | None = None
    latest_definition_version: int | None = None


class InlineWorkflowDefinitionResponse(BaseModel):
    """Inline workflow definition transport metadata."""

    definition_transport: Literal["inline", "too_large"]
    definition_size_bytes: int
    inline_limit_bytes: int
    definition_yaml: str | None = None

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(*args, **kwargs)


class WorkflowMetadataResponse(WorkflowSummaryResponse):
    """Workflow metadata, optionally with inline definition data."""

    draft_revision: str | None = None
    draft_document: WorkflowEditDocument | None = None
    definition_transport: Literal["inline", "too_large"] | None = None
    definition_size_bytes: int | None = None
    inline_limit_bytes: int | None = None
    definition_yaml: str | None = None

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(*args, **kwargs)


class WorkflowUpdateResponse(BaseModel):
    """Workflow update confirmation."""

    message: str
    mode: str


class WorkflowFolderCreatedResponse(BaseModel):
    """Created workflow folder response."""

    path: str
    folder_id: uuid.UUID
    created_paths: list[str]
    already_existed: bool


class WorkflowTreeFolderItem(BaseModel):
    """Folder item in the workflow tree response."""

    type: Literal["folder"]
    path: str
    name: str
    depth: int


class WorkflowTreeWorkflowItem(BaseModel):
    """Workflow item in the workflow tree response."""

    type: Literal["workflow"]
    workflow_id: WorkflowIDShort
    title: str
    alias: str | None = None
    status: str
    folder_path: str
    depth: int
    tags: list[dict[str, Any]] = Field(default_factory=list)


WorkflowTreeItem = WorkflowTreeFolderItem | WorkflowTreeWorkflowItem


class WorkflowTreeResponse(MCPPaginatedResponse[WorkflowTreeItem]):
    """Paginated workflow tree response."""

    root_path: str
    depth: int | Literal["unlimited"]


class WorkflowMoveItem(BaseModel):
    """Workflow move candidate/result item."""

    workflow_id: WorkflowUUID
    title: str


class WorkflowMoveError(BaseModel):
    """Per-workflow move error."""

    workflow_id: WorkflowUUID | str
    error: str


class WorkflowMoveResponse(BaseModel):
    """Bulk workflow move response."""

    destination_path: str
    requested_count: int
    moved_count: int | None = None
    movable_count: int | None = None
    moved_workflows: list[WorkflowMoveItem] = Field(default_factory=list)
    movable_workflows: list[WorkflowMoveItem] = Field(default_factory=list)
    errors: list[WorkflowMoveError] = Field(default_factory=list)


class FolderOperationResponse(BaseModel):
    """Folder lifecycle operation response."""

    folder_id: uuid.UUID
    path: str
    message: str


class FolderDeleteResponse(BaseModel):
    """Folder delete operation response."""

    folder_id: uuid.UUID
    path: str
    recursive: bool
    message: str


class AgentFolderCreatedResponse(BaseModel):
    """Created agent folder response."""

    path: str
    folder_id: uuid.UUID
    created_paths: list[str]
    already_existed: bool


class AgentTreeFolderItem(BaseModel):
    """Folder item in the agent tree response."""

    type: Literal["folder"]
    path: str
    name: str
    depth: int


class AgentTreePresetItem(BaseModel):
    """Agent preset item in the agent tree response."""

    type: Literal["preset"]
    preset_slug: str
    name: str
    folder_path: str
    depth: int
    model_provider: str | None = None
    model_name: str | None = None
    tags: list[dict[str, Any]] = Field(default_factory=list)


AgentTreeItem = AgentTreeFolderItem | AgentTreePresetItem


class AgentTreeResponse(MCPPaginatedResponse[AgentTreeItem]):
    """Paginated agent tree response."""

    root_path: str
    depth: int | Literal["unlimited"]


class AgentPresetMoveItem(BaseModel):
    """Agent preset move candidate/result item."""

    preset_slug: str
    name: str


class AgentPresetMoveError(BaseModel):
    """Per-agent-preset move error."""

    preset_slug: str
    error: str


class AgentPresetMoveResponse(BaseModel):
    """Bulk agent preset move response."""

    destination_path: str
    requested_count: int
    moved_count: int | None = None
    movable_count: int | None = None
    moved_presets: list[AgentPresetMoveItem] = Field(default_factory=list)
    movable_presets: list[AgentPresetMoveItem] = Field(default_factory=list)
    errors: list[AgentPresetMoveError] = Field(default_factory=list)


class SkillTreeFolderItem(BaseModel):
    """Folder item in the skill tree response."""

    type: Literal["folder"]
    path: str
    name: str
    depth: int


class SkillFolderCreatedResponse(BaseModel):
    """Result of creating a skill folder."""

    path: str
    folder_id: uuid.UUID
    created_paths: list[str] = Field(default_factory=list)
    already_existed: bool


class SkillTreeSkillItem(BaseModel):
    """Skill item in the skill tree response."""

    type: Literal["skill"]
    name: str
    skill_slug: str
    description: str | None = None
    current_version_id: uuid.UUID | None = None
    folder_path: str
    depth: int
    tags: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


SkillTreeItem = SkillTreeFolderItem | SkillTreeSkillItem


class SkillTreeResponse(MCPPaginatedResponse[SkillTreeItem]):
    """Paginated skill tree response."""

    root_path: str
    depth: int | Literal["unlimited"]


class SkillMoveItem(BaseModel):
    """Skill move candidate/result item."""

    skill_slug: str
    name: str


class SkillMoveError(BaseModel):
    """Per-skill move error."""

    skill_slug: str
    error: str


class SkillMoveResponse(BaseModel):
    """Bulk skill move response."""

    destination_path: str
    requested_count: int
    moved_count: int | None = None
    movable_count: int | None = None
    moved_skills: list[SkillMoveItem] = Field(default_factory=list)
    movable_skills: list[SkillMoveItem] = Field(default_factory=list)
    errors: list[SkillMoveError] = Field(default_factory=list)


class WorkflowPublishResponse(BaseModel):
    """Workflow publish result."""

    workflow_id: WorkflowUUID
    status: Literal["success", "failure"]
    message: str
    version: int | None = None
    errors: list[MCPValidationErrorPayload] = Field(default_factory=list)


class ActionNamesPayload(BaseModel):
    """Selected workflow action names for authoring context."""

    action_names: list[str] = Field(default_factory=list)


class WorkflowAuthoringContextResponse(SharedWorkflowAuthoringContextResponse):
    """MCP workflow authoring context response.

    Extends the shared response (action schemas + variable/secret hints) with the
    MCP-only ``truncation`` summary for embedded collections.
    """

    truncation: MCPTruncationSummary | None = None


class TemplateValidationResponse(BaseModel):
    """Template action validation response."""

    valid: bool
    action_name: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class CustomRegistrySyncResult(BaseModel):
    """Per-repository custom registry sync result."""

    success: bool
    synced_at: datetime
    repository_id: uuid.UUID
    origin: str
    version: str | None = None
    commit_sha: str | None = None
    actions_count: int | None = None
    forced: bool = False
    error: str | None = None


class CustomRegistrySyncResponse(BaseModel):
    """Aggregate custom registry sync response."""

    success: bool
    synced_at: datetime
    results: list[CustomRegistrySyncResult] = Field(default_factory=list)


class ActionCatalogAction(BaseModel):
    """Action listed in a catalog namespace."""

    name: str
    description: str


class ActionCatalogNamespace(BaseModel):
    """Action catalog namespace section."""

    actions: list[ActionCatalogAction] = Field(default_factory=list)
    action_count: int = 0
    configured: bool = True
    missing_secrets: list[str] = Field(default_factory=list)


class ActionCatalogResponse(BaseModel):
    """Workspace action catalog response."""

    workspace_id: uuid.UUID
    total_actions: int
    namespaces: dict[str, ActionCatalogNamespace]


class WorkflowRunStartedResponse(BaseModel):
    """Workflow execution start response."""

    workflow_id: WorkflowUUID
    execution_id: WorkflowExecutionID
    message: str
    agent_session_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Session of the agent the run started, when a response action "
            "runs an agent. Find it with `search_agent_sessions`."
        ),
    )


class WorkflowRerunToolResponse(BaseModel):
    """Result of rerunning a past workflow execution."""

    started: bool
    execution_id: WorkflowExecutionID | None = None
    message: str
    plan: WorkflowRerunPlan


class WorkflowExecutionCancelResponse(BaseModel):
    """Workflow execution cancellation request response."""

    execution_id: WorkflowExecutionID
    message: str


class CaseTaskRunStartedResponse(WorkflowRunStartedResponse):
    """Case-task workflow execution start response."""

    task_id: uuid.UUID


class CaseFullResponse(BaseModel):
    """MCP-friendly full case response."""

    id: uuid.UUID
    short_id: str
    created_at: str
    updated_at: str
    summary: str
    status: str
    priority: str
    severity: str
    verdict: str | None = None
    description: str | None = None
    assignee: UserRead | None = None
    payload: dict[str, Any] | None = None
    fields: list[CaseFieldRead] = Field(default_factory=list)
    tags: list[CaseTagRead] = Field(default_factory=list)
    dropdown_values: list[CaseDropdownValueRead] = Field(default_factory=list)
    parent: CaseParentRead | None = None
    num_sub_cases: int = 0
    case_type: CaseTypeRef = DEFAULT_CASE_TYPE


class CaseTaskResponse(BaseModel):
    """MCP-friendly case task response."""

    id: uuid.UUID
    created_at: str
    updated_at: str
    case_id: uuid.UUID
    title: str
    description: str | None = None
    priority: str
    status: str
    assignee: UserRead | None = None
    workflow_id: WorkflowIDShort | None = None
    response_action_id: uuid.UUID | None = None
    action_name: str | None = None
    default_trigger_values: dict[str, Any] | None = None
    position: int | None = None
    group: CaseTaskGroupRead | None = None


class TableSummaryResponse(BaseModel):
    """Compact table response."""

    id: uuid.UUID
    name: str
    audit_enabled: bool = Field(
        description=(
            "The table's row history setting. History is also off while the "
            "operator's TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is off."
        )
    )


class TableColumnResponse(BaseModel):
    """Table column metadata response."""

    id: uuid.UUID
    name: str
    type: str
    nullable: bool
    default: Any | None = None
    is_index: bool = False
    options: list[str] | None = None


class TableResponse(TableSummaryResponse):
    """Table metadata response."""

    columns: list[TableColumnResponse] = Field(default_factory=list)


class TableFolderCreatedResponse(BaseModel):
    """Created table folder response."""

    path: str
    folder_id: uuid.UUID
    created_paths: list[str]
    already_existed: bool


class TableTreeFolderItem(BaseModel):
    """Folder item in the table tree response."""

    type: Literal["folder"]
    path: str
    name: str
    depth: int


class TableTreeTableItem(BaseModel):
    """Table item in the table tree response."""

    type: Literal["table"]
    table_id: uuid.UUID
    name: str
    folder_path: str
    depth: int


TableTreeItem = TableTreeFolderItem | TableTreeTableItem


class TableTreeResponse(MCPPaginatedResponse[TableTreeItem]):
    """Paginated table tree response."""

    root_path: str
    depth: int | Literal["unlimited"]


class TableMoveItem(BaseModel):
    """Table move candidate/result item."""

    table_id: uuid.UUID
    name: str


class TableMoveError(BaseModel):
    """Per-table move error."""

    table_id: str
    error: str


class TableMoveResponse(BaseModel):
    """Bulk table move response."""

    destination_path: str
    requested_count: int
    moved_count: int | None = None
    movable_count: int | None = None
    moved_tables: list[TableMoveItem] = Field(default_factory=list)
    movable_tables: list[TableMoveItem] = Field(default_factory=list)
    errors: list[TableMoveError] = Field(default_factory=list)


class TableRowResponse(BaseModel):
    """Dynamic table row response with optional system columns."""

    model_config = ConfigDict(extra="allow")

    id: uuid.UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: datetime | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    updated_at: datetime | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(*args, **kwargs)


class TableRowPayload(BaseModel):
    """Dynamic table row write payload."""

    model_config = ConfigDict(extra="allow")


class TableRowsInsertResponse(BaseModel):
    """Batch table row insert response."""

    rows_inserted: int


class TableRowsUpdateResponse(BaseModel):
    """Batch table row update response."""

    rows_updated: int


def _table_row_payload_to_dict(
    row: TableRowPayload | Mapping[str, Any],
) -> dict[str, Any]:
    """Normalize a dynamic table row write payload."""

    if isinstance(row, TableRowPayload):
        return row.model_dump()
    return dict(row)


class CSVExportResponse(BaseModel):
    """CSV staged download response."""

    table_id: uuid.UUID
    name: str
    suggested_relative_path: str
    download_url: str | None = None
    expires_at: str | None = None
    transport: str | None = None


class VariableSummaryResponse(BaseModel):
    """Workspace variable summary response."""

    id: uuid.UUID
    name: str
    description: str | None = None
    environment: str
    keys: list[str]


class VariableResponse(VariableSummaryResponse):
    """Workspace variable response including values."""

    values: dict[str, Any]


class SecretMetadataResponse(BaseModel):
    """Secret metadata response without secret values."""

    id: uuid.UUID
    name: str
    type: str
    environment: str
    keys: list[str]
    tags: dict[str, str] | None = None


class CaseCreatedResponse(BaseModel):
    """Case creation response."""

    message: str
    id: uuid.UUID
    short_id: str


class AgentPresetListItem(BaseModel):
    """Compact agent preset listing item."""

    slug: str
    name: str


class IntegrationMCPItem(BaseModel):
    """MCP integration item used by authoring context."""

    id: uuid.UUID
    name: str
    slug: str
    description: str | None = None
    server_type: str
    auth_type: str
    oauth_integration_id: uuid.UUID | None = None
    tunnel_id: uuid.UUID | None = None
    timeout: float | None = None
    attachable_to_agent_preset: bool = True


class OAuthProviderInventoryItem(BaseModel):
    """OAuth provider inventory item."""

    provider_id: str
    name: str
    description: str | None = None
    grant_type: str
    enabled: bool
    requires_config: bool
    integration_status: str


class IntegrationsInventoryResponse(BaseModel):
    """Workspace integration inventory."""

    mcp_integrations: list[IntegrationMCPItem] = Field(default_factory=list)
    oauth_providers: list[OAuthProviderInventoryItem] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    truncation: MCPTruncationSummary | None = None


class AgentPresetAuthoringContextResponse(BaseModel):
    """Agent preset authoring context."""

    default_model: str | None = Field(default=None)
    models: list[dict[str, Any]] = Field(default_factory=list)
    enabled_models: list[EnabledModelInfo] = Field(default_factory=list)
    provider_status_org: dict[str, bool] = Field(default_factory=dict)
    provider_status_workspace: dict[str, bool] = Field(default_factory=dict)
    agent_credentials: dict[str, Any] = Field(default_factory=dict)
    workspace_variables: list[dict[str, Any]] = Field(default_factory=list)
    workspace_secret_hints: list[dict[str, Any]] = Field(default_factory=list)
    integrations: IntegrationsInventoryResponse
    output_type_context: dict[str, Any]
    notes: list[str] = Field(default_factory=list)
    truncation: MCPTruncationSummary | None = Field(default=None)


class AgentPresetWithChannelToolsRead(AgentPresetRead):
    """A preset with the tools its channel connections grant."""

    channel_tools: list[AgentPresetChannelToolGroup] = Field(
        default_factory=list,
        description=(
            "Granted by the agent's channel connections, not selected in `actions`. "
            "Set approval per tool name in `tool_approvals`; `requires_approval` is "
            "the default. Registry actions under `supersedes` go unused while connected."
        ),
    )
    channel_tools_failed_plugins: list[str] = Field(
        default_factory=list,
        description="Plugins that failed to describe their tools; `channel_tools` may miss them.",
    )


class TemplateUploadPreparedResponse(BaseModel):
    """Prepared staged template upload metadata."""

    artifact_id: uuid.UUID
    upload_url: str
    expires_at: str
    relative_path: str


class SkillUploadFileMetadata(BaseModel):
    """Local skill file metadata used to prepare a direct upload."""

    path: SkillPath
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    size_bytes: int = Field(
        ge=0,
        le=config.TRACECAT__MAX_SKILL_FILE_SIZE_BYTES,
    )
    content_type: str = Field(min_length=1, max_length=255)


class SkillUploadPreparedFile(BaseModel):
    """Short-lived direct-upload instructions for one skill file."""

    path: str
    sha256: str
    size_bytes: int
    content_type: str
    upload_id: uuid.UUID
    upload_url: str
    method: Literal["PUT"] = "PUT"
    headers: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime


class SkillUploadPreparedResponse(BaseModel):
    """Prepared direct-upload plan for a local skill directory."""

    workspace_id: uuid.UUID
    skill_id: uuid.UUID
    base_revision: int
    created: bool
    files: list[SkillUploadPreparedFile]


class SkillUploadedFile(BaseModel):
    """Uploaded skill file ready to attach to the draft."""

    path: SkillPath
    upload_id: uuid.UUID


class AgentApprovalItemResponse(BaseModel):
    """Pending agent tool approval item."""

    tool_call_id: str
    tool_name: str
    args: Any


class AgentAwaitingApprovalResponse(BaseModel):
    """Agent response when tool approval is required."""

    status: Literal["awaiting_approval"]
    session_id: uuid.UUID
    items: list[AgentApprovalItemResponse]
    partial_output: str | None = None


class TemplateFileArtifact(BaseModel):
    artifact_id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    client_id: str
    session_id: str
    relative_path: str
    blob_key: str
    expires_at: datetime
    used: bool = Field(default=False)
    sha256: str | None = Field(default=None)


_TEMPLATE_FILE_ARTIFACT_KEY_PREFIX = "mcp:template-artifacts"
_WORKFLOW_FILE_ALLOWED_EXTENSIONS = {".yaml", ".yml"}
_TEMPLATE_FILE_WARNING = (
    "Template validation only supports staged uploads for remote MCP clients. "
    "Local filesystem paths are not supported."
)
_CSV_FILE_WARNING = (
    "CSV exports are delivered through staged blob downloads for remote MCP "
    "clients. Local filesystem export/import paths are not supported."
)
_SKILL_FILE_WARNING = (
    "Inline base64 skill uploads are not supported. Local skill directories "
    "must use prepare_skill_upload plus direct HTTP PUTs and "
    "complete_skill_upload. "
    "Read an existing skill with `get_skill` before editing or resolving a "
    "revision conflict; pass `path` to fetch one file."
    " For whole-directory hydration, prefer `prepare_skill_download` plus the "
    "local helper over per-file reads."
)
_INLINE_WORKFLOW_YAML_MAX_BYTES = TRACECAT_MCP__MAX_INPUT_SIZE_BYTES
_workflow_artifact_redis: AsyncRedis | None = None


def _mcp_file_transfer_ttl_seconds() -> int:
    """Return the TTL for staged MCP file transfer URLs and artifacts."""
    return TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS


def _inline_workflow_yaml_max_bytes() -> int:
    """Return the maximum inline workflow YAML size."""
    return _INLINE_WORKFLOW_YAML_MAX_BYTES


def _get_workflow_artifact_redis() -> AsyncRedis:
    """Get the Redis client used for MCP file artifact metadata."""
    global _workflow_artifact_redis
    if _workflow_artifact_redis is None:
        _workflow_artifact_redis = create_redis_client(resolve_redis_url())
    return _workflow_artifact_redis


def _template_artifact_redis_key(artifact_id: uuid.UUID | str) -> str:
    """Build the Redis key for a template file artifact."""
    return f"{_TEMPLATE_FILE_ARTIFACT_KEY_PREFIX}:{artifact_id}"


def _current_mcp_client_id() -> str:
    """Return the current MCP client id when available."""
    try:
        return get_token_identity().client_id or "anonymous"
    except ValueError:
        return "anonymous"


def _get_context_session_id(ctx: Context | None) -> str:
    """Return the current MCP session id."""
    if ctx is None:
        raise ToolError("MCP file tools require MCP context")
    return ctx.session_id


def _get_context_transport(ctx: Context | None) -> str:
    """Return the current transport name, defaulting to streamable-http."""
    if ctx is None or ctx.transport is None:
        return "streamable-http"
    return ctx.transport


def _require_remote_mcp_context(ctx: Context | None, *, tool_name: str) -> None:
    """Require the tool to be called over Tracecat's remote MCP transport."""
    if ctx is None:
        raise ToolError(f"{tool_name} requires MCP context")
    if _get_context_transport(ctx) != "streamable-http":
        raise ToolError(
            f"{tool_name} is only supported for remote streamable-http MCP clients"
        )


def _workflow_file_bucket() -> str:
    """Return the bucket used for staged MCP file blobs."""
    return config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW


def _template_file_bucket() -> str:
    """Return the bucket used for staged template file blobs."""
    return config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW


def _compute_sha256(content: bytes) -> str:
    """Compute the SHA-256 digest for the given bytes."""
    return hashlib.sha256(content).hexdigest()


def _workflow_edit_error_to_tool_error(error: WorkflowEditError) -> ToolError:
    """Map a transport-neutral edit error onto the historical ToolError payload.

    Preserves the exact ToolError content the edit/import/update tools produced
    before the edit-document engine was extracted: structured validation errors
    are JSON-encoded, everything else uses the plain message.
    """
    if error.code == "validation_error" and error.details is not None:
        return ToolError(json.dumps(error.details, default=str))
    return ToolError(error.message)


def _normalize_workflow_file_relative_path(relative_path: str) -> str:
    """Validate and normalize a relative YAML file path."""
    raw = relative_path.replace("\\", "/").strip()
    if not raw:
        raise ToolError("relative_path is required")
    if raw.startswith("/"):
        raise ToolError("relative_path must be relative")

    path = PurePosixPath(raw)
    parts = path.parts
    if not parts:
        raise ToolError("relative_path must include a file name")
    if any(part in {"", ".", ".."} for part in parts):
        raise ToolError("relative_path cannot contain empty, '.' or '..' segments")
    if any(":" in part for part in parts):
        raise ToolError("relative_path cannot contain ':' segments")

    if path.suffix.lower() not in _WORKFLOW_FILE_ALLOWED_EXTENSIONS:
        raise ToolError("YAML file path must end with .yaml or .yml")
    return path.as_posix()


def _validate_staged_skill_paths(paths: Sequence[str]) -> list[str]:
    """Normalize a complete skill path set and reject ambiguous trees."""

    if not paths:
        raise ToolError("Skill upload must include at least one file")
    if len(paths) > config.TRACECAT__MAX_SKILL_FILES_COUNT:
        raise ToolError(
            "Skill upload contains too many files "
            f"({len(paths)} > {config.TRACECAT__MAX_SKILL_FILES_COUNT})"
        )

    normalized_paths: list[str] = []
    seen_paths: set[str] = set()
    for path in paths:
        try:
            normalized_path = SkillService._normalize_path(path)
        except TracecatValidationError as exc:
            raise ToolError(str(exc)) from exc
        if normalized_path in seen_paths:
            raise ToolError(f"Skill upload contains duplicate path '{normalized_path}'")
        seen_paths.add(normalized_path)
        normalized_paths.append(normalized_path)

    if "SKILL.md" not in seen_paths:
        raise ToolError("Skill upload must include a root SKILL.md")

    for normalized_path in normalized_paths:
        parts = PurePosixPath(normalized_path).parts
        for index in range(1, len(parts)):
            ancestor = "/".join(parts[:index])
            if ancestor in seen_paths:
                raise ToolError(
                    f"Skill upload path '{normalized_path}' conflicts with "
                    f"file path '{ancestor}'"
                )
    return normalized_paths


def _validate_staged_skill_files(
    files: Sequence[SkillUploadFileMetadata],
) -> list[str]:
    """Validate paths and declared sizes for a complete staged skill tree."""

    normalized_paths = _validate_staged_skill_paths([file.path for file in files])
    total_size_bytes = sum(file.size_bytes for file in files)
    manifest_size_bytes = next(
        (
            file.size_bytes
            for file, path in zip(files, normalized_paths, strict=True)
            if path == "SKILL.md"
        ),
        None,
    )
    if (
        manifest_size_bytes is not None
        and manifest_size_bytes > config.TRACECAT__MAX_SKILL_MANIFEST_SIZE_BYTES
    ):
        raise ToolError(
            "Root SKILL.md exceeds the size limit "
            f"({manifest_size_bytes} > "
            f"{config.TRACECAT__MAX_SKILL_MANIFEST_SIZE_BYTES} bytes)"
        )
    if total_size_bytes > config.TRACECAT__MAX_SKILL_TOTAL_SIZE_BYTES:
        raise ToolError(
            "Skill upload exceeds the aggregate size limit "
            f"({total_size_bytes} > "
            f"{config.TRACECAT__MAX_SKILL_TOTAL_SIZE_BYTES} bytes)"
        )
    return normalized_paths


def _skill_validation_tool_error(error: TracecatValidationError) -> ToolError:
    """Preserve structured skill validation details for agent recovery."""

    if error.detail is not None:
        return ToolError(f"{error}: {error.detail}")
    return ToolError(str(error))


def _workflow_file_artifact_expires_at() -> datetime:
    """Return the expiry timestamp for a staged MCP file artifact."""
    return datetime.now(UTC) + timedelta(seconds=_mcp_file_transfer_ttl_seconds())


def _workflow_file_artifact_remaining_seconds(expires_at: datetime) -> int:
    """Return the remaining TTL in seconds for a staged MCP file artifact."""
    remaining = int((expires_at - datetime.now(UTC)).total_seconds())
    return max(remaining, 1)


async def _store_template_file_artifact(artifact: TemplateFileArtifact) -> None:
    """Persist template file artifact metadata in Redis."""
    redis = _get_workflow_artifact_redis()
    payload = orjson.dumps(artifact.model_dump(mode="json"))
    await redis.set(
        _template_artifact_redis_key(artifact.artifact_id),
        payload,
        ex=_workflow_file_artifact_remaining_seconds(artifact.expires_at),
    )


async def _load_template_file_artifact(
    artifact_id: uuid.UUID,
) -> TemplateFileArtifact | None:
    """Load template file artifact metadata from Redis."""
    redis = _get_workflow_artifact_redis()
    raw = await redis.get(_template_artifact_redis_key(artifact_id))
    if raw is None:
        return None
    return TemplateFileArtifact.model_validate(orjson.loads(raw))


async def _update_template_file_artifact(artifact: TemplateFileArtifact) -> None:
    """Update an existing template file artifact in Redis."""
    await _store_template_file_artifact(artifact)


def _normalize_workflow_yaml_payload(raw_payload: Any) -> dict[str, Any]:
    """Normalize YAML payload shape for MCP workflow update APIs."""
    if raw_payload is None:
        raise ToolError("Workflow definition YAML is empty")
    if not isinstance(raw_payload, dict):
        raise ToolError("Workflow definition YAML must decode to an object")
    if "definition" in raw_payload:
        return raw_payload
    if _WORKFLOW_YAML_TOP_LEVEL_KEYS.intersection(raw_payload.keys()):
        return raw_payload
    return {"definition": raw_payload}


def _parse_workflow_yaml_payload(definition_yaml: str) -> WorkflowYamlPayload:
    """Parse and validate workflow definition YAML payload."""
    try:
        raw = yaml.safe_load(definition_yaml)
    except yaml.YAMLError as exc:
        raise ToolError(f"Invalid YAML: {exc}") from exc
    normalized = _normalize_workflow_yaml_payload(raw)
    return WorkflowYamlPayload.model_validate(normalized)


async def _build_workflow_yaml_envelope(
    *,
    role: Role,
    service: WorkflowsManagementService,
    workflow: Workflow,
    workflow_id: WorkflowUUID,
    draft: bool,
) -> dict[str, Any]:
    """Build the MCP workflow YAML envelope for a workflow."""
    payload: dict[str, Any] = {
        "layout": {
            "trigger": {
                "x": workflow.trigger_position_x,
                "y": workflow.trigger_position_y,
            },
            "viewport": {
                "x": workflow.viewport_x,
                "y": workflow.viewport_y,
                "zoom": workflow.viewport_zoom,
            },
            "actions": [
                {
                    "ref": action.ref,
                    "x": action.position_x,
                    "y": action.position_y,
                }
                for action in sorted(workflow.actions, key=lambda action: action.ref)
            ],
        },
        "schedules": [
            schedule.model_dump(
                mode="json",
                exclude={
                    "id",
                    "workspace_id",
                    "workflow_id",
                    "created_at",
                    "updated_at",
                },
            )
            for schedule in ScheduleRead.list_adapter().validate_python(
                workflow.schedules
            )
        ],
    }

    try:
        case_trigger = await CaseTriggersService(
            service.session, role=role
        ).get_case_trigger(WorkflowUUID.new(workflow.id))
        payload["case_trigger"] = {
            "status": case_trigger.status,
            "event_types": case_trigger.event_types,
            "tag_filters": case_trigger.tag_filters,
        }
    except TracecatNotFoundError:
        payload["case_trigger"] = None
    except Exception as e:
        logger.warning(
            "Could not load case trigger for workflow",
            workflow_id=workflow_id,
            error=str(e),
        )
        payload["case_trigger"] = None

    if draft:
        try:
            dsl = await service.build_dsl_from_workflow(workflow)
            payload["definition"] = dsl.model_dump(mode="json", exclude_none=True)
        except Exception as e:
            logger.warning(
                "Could not build DSL for workflow",
                workflow_id=workflow_id,
                error=str(e),
            )
            payload["definition_error"] = (
                "Failed to build workflow definition. Check server logs for details."
            )
    else:
        definition_service = WorkflowDefinitionsService(service.session, role=role)
        if (
            defn := await definition_service.get_definition_by_workflow_id(
                WorkflowUUID.new(workflow.id)
            )
        ) is None:
            raise ToolError(
                f"No published definition found for workflow {workflow_id}. "
                "Publish the workflow before exporting with draft=False."
            )
        payload["version"] = defn.version
        payload["definition"] = DSLInput.model_validate(defn.content).model_dump(
            mode="json", exclude_none=True
        )

    return payload


def _serialize_workflow_yaml_envelope(payload: dict[str, Any]) -> str:
    """Serialize the workflow envelope to YAML."""
    return yaml.dump(payload, indent=2, sort_keys=False)


async def _build_inline_workflow_response(
    *,
    role: Role,
    service: WorkflowsManagementService,
    workflow: Workflow,
    workflow_id: WorkflowUUID,
    draft: bool,
) -> InlineWorkflowDefinitionResponse:
    """Build the optional inline workflow YAML response payload."""
    yaml_payload = await _build_workflow_yaml_envelope(
        role=role,
        service=service,
        workflow=workflow,
        workflow_id=workflow_id,
        draft=draft,
    )
    definition_yaml = _serialize_workflow_yaml_envelope(yaml_payload)
    definition_size_bytes = len(definition_yaml.encode("utf-8"))
    inline_limit_bytes = _inline_workflow_yaml_max_bytes()
    if definition_size_bytes > inline_limit_bytes:
        return InlineWorkflowDefinitionResponse(
            definition_transport="too_large",
            definition_size_bytes=definition_size_bytes,
            inline_limit_bytes=inline_limit_bytes,
        )
    return InlineWorkflowDefinitionResponse(
        definition_transport="inline",
        definition_size_bytes=definition_size_bytes,
        inline_limit_bytes=inline_limit_bytes,
        definition_yaml=definition_yaml,
    )


def _parse_uploaded_text_file(content: bytes, *, label: str) -> tuple[str, str]:
    """Validate uploaded text file bytes and decode to UTF-8 text."""
    if not content:
        raise ToolError(f"Uploaded {label} is empty")
    if len(content) > config.TRACECAT__MAX_FILE_SIZE_BYTES:
        raise ToolError(f"Uploaded {label} exceeds the maximum allowed size")
    try:
        return content.decode("utf-8"), _compute_sha256(content)
    except UnicodeDecodeError as exc:
        raise ToolError(f"Uploaded {label} must be UTF-8 encoded") from exc


async def _require_template_file_artifact(
    *,
    artifact_id: uuid.UUID,
    role: Role,
    ctx: Context | None,
) -> TemplateFileArtifact:
    """Load and authorize a template file artifact."""
    artifact = await _load_template_file_artifact(artifact_id)
    if artifact is None:
        raise ToolError("Template file artifact not found or expired")
    if artifact.used:
        raise ToolError("Template file artifact has already been consumed")
    if artifact.expires_at <= datetime.now(UTC):
        raise ToolError("Template file artifact has expired")
    if artifact.workspace_id != role.workspace_id:
        raise ToolError("Template file artifact is not valid for this workspace")
    if artifact.organization_id != role.organization_id:
        raise ToolError("Template file artifact is not valid for this organization")
    if artifact.user_id != role.user_id:
        raise ToolError("Template file artifact is not valid for this user")
    if artifact.client_id != _current_mcp_client_id():
        raise ToolError("Template file artifact is not valid for this MCP client")
    # Streamable HTTP runs statelessly so subsequent tool calls can land on a
    # different replica and receive a different request-local session ID. The
    # artifact is still bound to its organization, workspace, authenticated
    # MCP client, unguessable ID, and short expiry.
    return artifact


async def _consume_template_file_artifact(
    *,
    artifact: TemplateFileArtifact,
    sha256: str,
) -> None:
    """Mark a template file artifact as used."""
    artifact.used = True
    artifact.sha256 = sha256
    await _update_template_file_artifact(artifact)


def _ensure_inline_workflow_yaml_size(definition_yaml: str) -> None:
    """Reject inline workflow YAML payloads that exceed the supported size."""
    size = len(definition_yaml.encode("utf-8"))
    limit = _inline_workflow_yaml_max_bytes()
    if size > limit:
        raise ToolError(
            "definition_yaml exceeds the inline workflow limit "
            f"({size} bytes > {limit} bytes); use edit_workflow for targeted "
            "RFC 6902 JSON Patch edits or send a smaller inline definition_yaml"
        )


async def _apply_case_trigger_payload(
    *,
    service: CaseTriggersService,
    workflow_id: WorkflowUUID,
    case_trigger_payload: Mapping[str, object],
    update_mode: Literal["replace", "patch"],
) -> None:
    """Apply case-trigger configuration based on update mode."""
    if update_mode == "replace":
        config = CaseTriggerConfig.model_validate(case_trigger_payload)
        await service.upsert_case_trigger(
            workflow_id,
            config,
            create_missing_tags=True,
            commit=False,
        )
        return

    patch = CaseTriggerUpdate.model_validate(case_trigger_payload)
    if not patch.model_dump(exclude_unset=True):
        return
    try:
        await service.update_case_trigger(
            workflow_id,
            patch,
            create_missing_tags=True,
            commit=False,
        )
    except TracecatNotFoundError:
        config = CaseTriggerConfig(
            status=patch.status or "offline",
            event_types=patch.event_types or [],
            tag_filters=patch.tag_filters or [],
        )
        await service.upsert_case_trigger(
            workflow_id,
            config,
            create_missing_tags=True,
            commit=False,
        )


def _validate_actions_for_layout(
    actions: Any,
) -> Sequence[WorkflowActionLayoutInput]:
    """Validate the raw ``definition.actions`` shape before auto-layout.

    ``auto_generate_layout`` assumes each action is a mapping with a ``ref``
    key, so a malformed shape (e.g. a mapping instead of a list, or a list of
    scalars) would otherwise surface as a raw ``TypeError``/``KeyError``. Guard
    those correctable authoring mistakes and raise a clear ``ToolError`` so they
    become validation-style errors rather than generic failures.
    """
    if not isinstance(actions, list):
        raise ToolError(
            "Workflow definition.actions must be a list of action objects "
            "(each with a 'ref')"
        )
    for action in actions:
        if not isinstance(action, Mapping):
            raise ToolError(
                "Workflow definition.actions must be a list of action objects "
                "(each with a 'ref')"
            )
        ref = action.get("ref")
        if not isinstance(ref, str) or not ref:
            raise ToolError(
                "Each action in definition.actions must include a non-empty "
                "string 'ref'"
            )
    return cast(Sequence[WorkflowActionLayoutInput], actions)


def _build_import_data_from_workflow_yaml(
    *,
    definition_yaml: str,
    title: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Parse workflow YAML into import data for workflow creation."""
    try:
        import_data = yaml.safe_load(definition_yaml)
    except yaml.YAMLError as exc:
        raise ToolError(f"Invalid YAML: {exc}") from exc
    normalized = _normalize_workflow_yaml_payload(import_data)

    definition = normalized.get("definition")
    if not isinstance(definition, dict):
        raise ToolError("Workflow definition YAML must include a definition object")
    if "title" not in definition and title is not None:
        definition["title"] = title
    if "description" not in definition:
        definition["description"] = description or ""

    actions = definition.get("actions", [])
    if actions:
        generated = auto_generate_layout(_validate_actions_for_layout(actions))
        layout = normalized.get("layout")
        viewport = layout.get("viewport") if isinstance(layout, Mapping) else None
        normalized["layout"] = {**generated, "viewport": viewport}
    return normalized


async def _create_workflow_from_import_data(
    *,
    role: Role,
    import_data: dict[str, Any],
    use_workflow_id: bool = False,
) -> Workflow:
    """Create a workflow from normalized import data."""
    layout_data = import_data.get("layout")
    trigger_position, viewport, action_positions = extract_layout_positions(layout_data)
    try:
        async with WorkflowsManagementService.with_session(role=role) as svc:
            return await svc.create_workflow_from_external_definition(
                import_data,
                use_workflow_id=use_workflow_id,
                trigger_position=trigger_position,
                viewport=viewport,
                action_positions=action_positions,
            )
    except BuiltinRegistryHasNoSelectionError as exc:
        raise ToolError(str(exc)) from exc


def _workflow_yaml_update_audit_details(
    *,
    role: Role,
    service: WorkflowsManagementService,
    workflow: Workflow,
    workflow_id: WorkflowUUID,
    update_params: WorkflowUpdate,
    yaml_payload: WorkflowYamlPayload | None,
    definition_yaml: str | None,
    update_mode: Literal["replace", "patch"],
) -> AuditEventDetails:
    changed_fields = set(update_params.model_fields_set)
    if yaml_payload is not None:
        changed_fields.update(
            field
            for field in ("definition", "layout", "schedules", "case_trigger")
            if getattr(yaml_payload, field) is not None
        )
    return AuditEventDetails(data={"changed_fields": sorted(changed_fields)})


def _layout_inputs_from_statements(
    actions: Sequence[ActionStatement],
) -> list[WorkflowActionLayoutInput]:
    return [
        WorkflowActionLayoutInput(ref=action.ref, depends_on=list(action.depends_on))
        for action in actions
    ]


def _generated_workflow_layout(
    actions: Sequence[ActionStatement],
    *,
    viewport: LayoutViewport | None,
) -> WorkflowLayout:
    generated = auto_generate_layout(_layout_inputs_from_statements(actions))
    return WorkflowLayout(
        trigger=LayoutPosition.model_validate(generated["trigger"]),
        viewport=viewport,
        actions=[
            LayoutActionPosition.model_validate(action)
            for action in generated["actions"]
        ],
    )


def _relayout_edit_document_if_graph_changed(
    original: WorkflowEditDocument,
    updated: WorkflowEditDocument,
) -> WorkflowEditDocument:
    """Re-run auto-layout when an edit adds actions or rewires ``depends_on``."""
    if not graph_requires_relayout(
        _layout_inputs_from_statements(original.definition.actions),
        _layout_inputs_from_statements(updated.definition.actions),
    ):
        return updated
    layout = _generated_workflow_layout(
        updated.definition.actions,
        viewport=updated.layout.viewport,
    )
    return updated.model_copy(update={"layout": layout})


def _resolve_workflow_yaml_update_layout(
    *,
    workflow: Workflow,
    definition: DSLInput,
    layout: WorkflowLayout | None,
) -> WorkflowLayout | None:
    """Pick the layout to persist alongside a replaced YAML definition.

    Graph changes always get a fresh auto-layout. Otherwise an explicit layout
    wins, and without one the current positions are kept.
    """
    current_actions = build_action_statements_from_actions(workflow.actions or [])
    if not definition.actions:
        return layout
    if graph_requires_relayout(
        _layout_inputs_from_statements(current_actions),
        _layout_inputs_from_statements(definition.actions),
    ):
        return _generated_workflow_layout(
            definition.actions,
            viewport=layout.viewport if layout is not None else None,
        )
    if layout is not None and layout.actions:
        return layout
    return WorkflowLayout(
        trigger=layout.trigger if layout is not None else None,
        viewport=layout.viewport if layout is not None else None,
        actions=[
            LayoutActionPosition(
                ref=action.ref, x=action.position_x, y=action.position_y
            )
            for action in workflow.actions or []
        ],
    )


async def _ensure_workflow_unmanaged(
    session: AsyncSession, workspace_id: uuid.UUID, workflow_id: WorkflowUUID
) -> None:
    """Refuse an MCP edit of a managed workflow with a readable tool error.

    Call it in the edit's own transaction: the check holds the ownership lock
    until that transaction ends, so no rollout can take the workflow over
    between the check and the write.
    """
    try:
        await ensure_unmanaged(
            session,
            workspace_id=workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=workflow_id,
        )
    except ManagedResourceLockedError as exc:
        raise ToolError(LOCKED_MESSAGE) from exc


@audit_log(
    resource_type="workflow",
    action="update",
    attempt_metadata=_workflow_yaml_update_audit_details,
)
async def _apply_workflow_yaml_update(
    *,
    role: Role,
    service: WorkflowsManagementService,
    workflow: Workflow,
    workflow_id: WorkflowUUID,
    update_params: WorkflowUpdate,
    yaml_payload: WorkflowYamlPayload | None,
    definition_yaml: str | None,
    update_mode: Literal["replace", "patch"],
) -> None:
    """Apply workflow YAML sections and metadata updates."""
    if yaml_payload is not None and yaml_payload.definition is not None:
        validation_results = await validate_dsl(
            session=service.session,
            dsl=yaml_payload.definition,
            role=role,
        )
        _raise_dsl_validation_tool_error(validation_results)
        yaml_payload.layout = _resolve_workflow_yaml_update_layout(
            workflow=workflow,
            definition=yaml_payload.definition,
            layout=yaml_payload.layout,
        )

    update_action_positions: dict[str, tuple[float, float]] | None = None
    if yaml_payload is not None and yaml_payload.layout is not None:
        _, _, update_action_positions = extract_layout_positions(yaml_payload.layout)

    async with service.events.recording_update(workflow_id):
        if yaml_payload is not None and yaml_payload.definition is not None:
            # The action graph is being rewritten. Bump graph_version so a builder
            # holding a stale base_version gets a 409 from the graph API instead of
            # silently applying graph operations against the old action graph. The
            # workflow row is held under FOR UPDATE for the lifetime of this session,
            # so this increment cannot race a concurrent graph mutation.
            workflow.graph_version += 1
            await replace_workflow_definition_from_dsl(
                service=service,
                workflow=workflow,
                dsl=yaml_payload.definition,
                action_positions=update_action_positions,
            )
            await service.session.refresh(workflow, ["actions"])

        if yaml_payload is not None and yaml_payload.layout is not None:
            await service.session.refresh(workflow, ["actions"])
            apply_layout_to_workflow(workflow=workflow, layout=yaml_payload.layout)
            for action in workflow.actions:
                service.session.add(action)

        if yaml_payload is not None and yaml_payload.schedules is not None:
            schedule_service = WorkflowSchedulesService(service.session, role=role)
            await replace_workflow_schedules(
                service=schedule_service,
                workflow_id=workflow_id,
                schedules=yaml_payload.schedules,
            )
            # The deleted Schedule rows are already flushed, but the eagerly-loaded
            # workflow.schedules collection still references them; expire it so the
            # save-update cascade from session.add(workflow) below does not touch
            # deleted instances.
            service.session.expire(workflow, ["schedules"])

        if yaml_payload is not None and yaml_payload.case_trigger is not None:
            case_trigger_service = CaseTriggersService(service.session, role=role)
            await _apply_case_trigger_payload(
                service=case_trigger_service,
                workflow_id=workflow_id,
                case_trigger_payload=yaml_payload.case_trigger,
                update_mode=update_mode,
            )

        update_data = update_params.model_dump(exclude_unset=True)
        if update_data:
            new_alias = update_data.get("alias")
            if isinstance(new_alias, str):
                assert_workflow_alias_allowed(new_alias, current_alias=workflow.alias)
            for key, value in update_data.items():
                setattr(workflow, key, value)
        service.session.add(workflow)
    await service.session.commit()
    await service.session.refresh(workflow)


async def _validate_template_action_text(
    *,
    role: Role,
    template_text: str,
    check_db: bool,
) -> TemplateValidationResponse:
    """Validate a template action payload from YAML text."""
    action_name: str | None = None

    try:
        raw_template = yaml.safe_load(template_text)
    except yaml.YAMLError as exc:
        return TemplateValidationResponse(
            valid=False,
            action_name=action_name,
            errors=[{"type": "yaml_error", "message": str(exc)}],
        )

    try:
        template = TemplateAction.model_validate(raw_template)
        action_name = template.definition.action
    except ValidationError as exc:
        return TemplateValidationResponse(
            valid=False,
            action_name=action_name,
            errors=[
                {
                    "type": "schema_validation_error",
                    "message": "Template action schema validation failed",
                    "details": [
                        {
                            "type": err.get("type"),
                            "msg": err.get("msg"),
                            "loc": list(err.get("loc", ())),
                        }
                        for err in exc.errors(include_url=False)
                    ],
                }
            ],
        )
    except TracecatValidationError as exc:
        return TemplateValidationResponse(
            valid=False,
            action_name=action_name,
            errors=[
                {
                    "type": "schema_validation_error",
                    "message": str(exc),
                }
            ],
        )

    repo = Repository(role=role)
    repo.init(include_base=True, include_templates=True)
    repo.register_template_action(template, origin="mcp")
    bound_action = repo.store[template.definition.action]

    async with RegistryActionsService.with_session(role=role) as svc:
        errs = await validate_template_action_impl(
            bound_action,
            repo,
            check_db=check_db,
            ra_service=svc,
        )

    return TemplateValidationResponse(
        valid=len(errs) == 0,
        action_name=action_name,
        errors=[err.model_dump(mode="json") for err in errs],
    )


def _build_table_csv_file_name(table_name: str, table_id: uuid.UUID) -> str:
    """Build a stable CSV export file name for a table."""
    slug = slugify(table_name, separator="-") or "table"
    return f"{slug}--{table_id.hex[:8]}.csv"


def _build_csv_export_payload(
    *,
    table: Table,
    relative_path: str,
    extra: dict[str, Any] | None = None,
) -> CSVExportResponse:
    """Build the common response payload for CSV export tools."""
    return CSVExportResponse(
        table_id=table.id,
        name=table.name,
        suggested_relative_path=relative_path,
        **(extra or {}),
    )


auth = create_mcp_auth()

_CASE_EVENT_TYPE_VALUES = [event_type.value for event_type in CASE_TRIGGER_EVENT_TYPES]
_CASE_EVENT_TYPE_VALUES_CSV = ", ".join(_CASE_EVENT_TYPE_VALUES)

# Named placeholders substituted into the prompt literals below. The prompt
# literals are deliberately NOT f-strings and are never run through
# `str.format`: they carry `${{ ... }}` expression examples whose braces both
# mechanisms would mangle. Plain `str.replace` on these exact names leaves every
# other brace in the text untouched.
_PROMPT_PLACEHOLDERS: dict[str, str] = {
    "{_TEMPLATE_FILE_WARNING}": _TEMPLATE_FILE_WARNING,
    "{_CSV_FILE_WARNING}": _CSV_FILE_WARNING,
    "{_SKILL_FILE_WARNING}": _SKILL_FILE_WARNING,
    "{_CASE_EVENT_TYPE_VALUES_CSV}": _CASE_EVENT_TYPE_VALUES_CSV,
}


def _render_prompt_text(template: str) -> str:
    """Substitute the named `_PROMPT_PLACEHOLDERS` into a prompt literal."""
    for placeholder, value in _PROMPT_PLACEHOLDERS.items():
        template = template.replace(placeholder, value)
    return template


# ---------------------------------------------------------------------------
# Server instructions — sent to every MCP client on connection
# ---------------------------------------------------------------------------

_MCP_INSTRUCTIONS = """\
Tracecat workflow management server.

## MCP tools
Use `list_workspaces` to discover available workspaces, then pass \
`workspace_id` to workspace-scoped tools.

## MCP tools vs workflow actions
MCP tools manage Tracecat objects directly. Workflow action names are used only \
inside workflow YAML under `definition.actions[*].action`.

- MCP examples: `create_workflow`, `edit_workflow`, `create_case`, \
`search_table_rows`
- Action namespaces: `core.*` built-ins, `ai.*` LLM actions, and \
`tools.<integration_slug>.<action_name>` third-party integration actions
- Discover actions with `list_actions`; inspect exact schemas with \
`get_action_context` or `get_workflow_authoring_context`
- `tracecat://platform/dsl-reference` is a workflow YAML/DSL reference, not an \
MCP tool argument reference. MCP tool schemas and tool docstrings are the source \
of truth for tool calls.
- Action priority: integration action > core action > Python. Before writing \
any API call, search `list_actions` with a short product or action-name \
substring, and follow `next_cursor` until a suitable action is found or \
`has_more` is false. Use its \
`tools.<integration_slug>.*` action when one exists; otherwise use \
`core.http_request`, `core.http_paginate`, or `core.transform.*`. Use \
`core.script.run_python` only for a self-contained step no action covers, and \
never call an API from Python when an action can make the call.
- Do not invent `tools.*` action names; use names from `list_actions`. If a \
generic request fits several integrations, show the candidates first.
- For `ai.agent`, prefer the `model` object. Use legacy top-level \
`model_name`/`model_provider` only when requested.
- For `ai.preset_agent`, tools come from the preset and its skills; the \
`actions` input swaps the preset's registry actions for one run.
- Leave `output_type` unset on `ai.*` actions unless structured output is \
explicitly requested.

## Expression syntax (used in action `args:` values)
- `${{ TRIGGER.<field> }}` — workflow trigger input
- `${{ ACTIONS.<ref>.result }}` — output from a completed action
- `${{ SECRETS.<name>.<KEY> }}` — secret value
- `${{ VARS.<name>.<key> }}` — workspace variable
- `${{ var.<key> }}` — current `for_each` iteration item (there is no `LOCAL` \
context)
- `${{ FN.<func>(<args>) }}` — built-in function call (e.g. FN.length, FN.join, FN.now)
- Operators include `||`, `&&`, comparisons, and arithmetic
- Ternary is Python-style: `${{ true_value if condition else false_value }}`. \
`->` is NOT a ternary; it is a trailing typecast: `${{ TRIGGER.count -> int }}`, \
casting to `int`, `float`, `str`, or `bool`
- Literals: `None`, `True`, `False` — capitalized. `null`, `true`, and `false` \
do not parse — `${{ TRIGGER.x || false }}` is a parse error. \
Use `${{ TRIGGER.x || False }}`, `${{ TRIGGER.x || 0 }}`, or `${{ TRIGGER.x || "" }}`.
- There is NO inline `for` comprehension syntax in expressions. \
Use `core.transform.map` or `core.transform.filter` for list transformations; \
see loop guidance below for workflow fan-out.

### OAuth tokens in expressions
Integration OAuth tokens resolve through a secret named `<provider_id>_oauth` \
with key `<PROVIDER_ID_UPPER>_USER_TOKEN` for the `authorization_code` grant or \
`<PROVIDER_ID_UPPER>_SERVICE_TOKEN` for `client_credentials`. The expression \
validator rejects any other key name.
- Built-in provider IDs are stable lowercase-with-underscores (`slack`, \
`google_drive`, `microsoft_sentinel`). Custom providers get a `custom_` prefix.
- Discover exact provider IDs with `list_integrations`; never derive one from a \
display name.
- Use the grant `list_integrations` reports as configured. Validation walks \
both sides of a `||`, so a two-key fallback passes only when the provider has \
both grants configured:

```yaml
headers:
  Authorization: "Bearer ${{ SECRETS.azure_log_analytics_oauth.AZURE_LOG_ANALYTICS_USER_TOKEN || SECRETS.azure_log_analytics_oauth.AZURE_LOG_ANALYTICS_SERVICE_TOKEN }}"
```

## Conditions and transforms before Python
Take the cheapest rung that does the job: an inline expression in `args`, then \
`run_if` on the action, then a `core.transform.*` action for shaping, then \
`core.script.run_python` only when the work is genuinely data-heavy.

When several sibling branches genuinely need the same guard, repeating the \
one-line `run_if` is fine — do not add a `core.script.run_python` router action \
just to evaluate it once; that trades a duplicated expression for an extra \
scheduled action and a serialization hop.

## Loop and batching guidance
- Default to `core.transform.scatter` for workflow-level fan-out. Add \
`core.transform.gather` only when a downstream step needs combined results.
- More than 10 concurrent DB-backed table/case branches can exhaust Postgres \
connection slots ("remaining connection slots are reserved for roles with the \
SUPERUSER attribute"). Scatter's `interval` staggers stream creation but is not \
a DB throttle. Replace high-fanout `scatter -> gather` DB writes with \
`core.table.insert_rows` or run-python batching.
- One `core.table.insert_rows` action (up to 1000 rows per batch) beats \
scattering one insert per row.
- Avoid action-level `for_each` by default; large or unbounded loops hurt the \
scheduler.
- Use `core.loop.start` / `core.loop.end` for while-style workflow loops where \
the next iteration depends on prior action output.

## Graph shape
`depends_on` is execution order, not data wiring: an action can read any upstream
ancestor's `ACTIONS.<ref>.result`, so add an edge only when it must wait.
- Prefer operational readability over parallelism: one linear chain ordered the
  way the process reads. Branch only for independent work; rejoin only when a
  later step needs both. Multiple parents mean a deliberate join.
- A skipped or failed parent already stops its success-edge dependents. Before
  adding or editing any `run_if`, call `get_workflow_graph` and inspect every
  upstream action. State only the new condition; never `&&`/`||` a `gated_by`
  condition back in. Keep it short.
- Joins: `join_strategy: all` (default) needs all parents run; a skipped
  branch makes it unreachable unless the join repeats its `run_if`. `any`
  runs if any parent succeeds, even if others skip.
- Canvas layout is automatic; omit `layout`.

## Key DSL fields (inside each action under `actions:`)
- `ref` — unique slug identifier for the action
- `action` — action type (e.g. `core.http_request`)
- `args` — action arguments as key-value pairs
- `depends_on` — refs this action waits for
- `run_if` — conditional expression to skip execution
- `for_each` — iterate over a list
- `retry_policy` — {max_attempts, timeout}
- `join_strategy` — `all` (default) or `any`

## Recommended authoring sequence
1. `get_workflow_authoring_context` — get action schemas, secrets, and variables
2. `create_workflow` for new workflows, or `get_workflow` for current draft state
3. Prefer `edit_workflow` for focused existing-workflow edits
4. `validate_workflow`, then publish and run only when appropriate
5. Debug runs with `list_workflow_executions` and `get_workflow_execution`

## Workflow definition editing
- Default to `edit_workflow` for focused edits to an existing workflow; its \
docstring carries the full RFC 6902 patch rules.
- Patch paths are rooted at `draft_document`, so action edits use \
`/definition/actions/N/...`, not `/actions/N/...`.

## Template and CSV file tools
- {_TEMPLATE_FILE_WARNING}
- `prepare_template_file_upload` is required for remote `/mcp` template validation uploads.
- {_CSV_FILE_WARNING}
- `export_csv` returns a short-lived download URL for remote `/mcp` clients.

## Skill file tools
- {_SKILL_FILE_WARNING}
- Call `prepare_skill_upload` with file metadata, upload the raw bytes to each
  returned URL, then call `complete_skill_upload` with the upload IDs.

## Agent preset versions
- Always use the latest subagent and skill. Do NOT pin agent preset versions
  (`subagents[].preset_version`) unless the user explicitly asks to.
- Skills always run their latest published version. After `publish_skill`,
  do NOT call `update_agent_preset`; touch `skills` only to attach/detach.

## Structured argument quick reference
Tool docstrings are the source of truth for every other argument shape.
- Webhook status: `"online"` or `"offline"`; methods are uppercase HTTP verbs; \
allowlisted CIDRs are CIDR strings.
- Case trigger status: `"online"` or `"offline"`; valid event types are \
listed on `update_case_trigger`.
- Keep table names, column names, and case field names under 63 characters.

Read the `tracecat://platform/dsl-reference` resource for the full DSL specification.
Read the `tracecat://platform/authoring-guide` resource for worked graph-shape, \
loop, batching, condition-ladder, and agent-preset guidance.

## Canonical upstream references
Fetch these when you need detail; this prompt does not restate them.
- https://docs.tracecat.com/automations/core-concepts/expressions
- https://docs.tracecat.com/automations/core-concepts/functions
- https://docs.tracecat.com/automations/core-concepts/secrets
- https://docs.tracecat.com/automations/integrations/oauth-integrations
- https://docs.tracecat.com/automations/triggers/case-triggers
- https://docs.tracecat.com/automations/tables
- https://docs.tracecat.com/cheatsheets/common-mistakes
"""

_MCP_INSTRUCTIONS_RENDERED = _render_prompt_text(_MCP_INSTRUCTIONS)

mcp = FastMCP(
    "tracecat-workflows",
    auth=auth,
    instructions=_MCP_INSTRUCTIONS_RENDERED,
    on_duplicate="error",
)

# ---------------------------------------------------------------------------
# Middleware pipeline (registration order = execution order)
# ---------------------------------------------------------------------------

mcp.add_middleware(
    MCPRateLimitingMiddleware(
        max_requests_per_second=TRACECAT_MCP__RATE_LIMIT_RPS,
        burst_capacity=TRACECAT_MCP__RATE_LIMIT_BURST,
    )
)
mcp.add_middleware(MCPInputSizeLimitMiddleware())
mcp.add_middleware(MCPRequestAuditMiddleware())
mcp.add_middleware(MCPClientConnectionMiddleware())
mcp.add_middleware(MCPTimeoutMiddleware())
mcp.add_middleware(
    MCPErrorHandlingMiddleware(include_traceback=False, transform_errors=True)
)
mcp.add_middleware(
    MCPLoggingMiddleware(methods=["tools/call"], include_payload_length=True)
)
# FastMCP logs a tool's refusal itself, before the middleware above sees it.
logging.getLogger("fastmcp.server.server").addFilter(ToolRefusalLogFilter())


# ---------------------------------------------------------------------------
# MCP Resources — structured reference material for LLM clients
# ---------------------------------------------------------------------------

_DSL_REFERENCE_TEXT = """\
# Tracecat Workflow DSL Reference

This resource covers workflow YAML/DSL syntax and examples. For MCP arguments,
use each tool schema and docstring.

## Workflow YAML Structure

A workflow definition YAML has four optional top-level sections:

```yaml
definition:
  title: "My Workflow"
  description: "What this workflow does"
  entrypoint:
    expects:           # Trigger input schema (optional)
      alert_id:
        type: str
        description: "The alert ID to investigate"
      severity:
        type: str
        default: "medium"
    ref: first_action   # Which action to start with (optional, defaults to first action)
  actions:
    - ref: first_action
      action: core.http_request
      description: "Fetch the alert details"
      args:
        url: "https://api.example.com/alerts/${{ TRIGGER.alert_id }}"
        method: GET
    - ref: post_alert
      action: core.http_request
      depends_on:
        - first_action
      args:
        url: "https://api.example.com/alerts"
        method: POST
        payload:
          alert_id: "${{ TRIGGER.alert_id }}"
          result: "${{ ACTIONS.first_action.result }}"
  returns: "${{ ACTIONS.post_alert.result }}"

layout:                # Optional UI positioning
  trigger:
    x: 0
    y: 0
  actions:
    - ref: first_action
      x: 0
      y: 150
    - ref: post_alert
      x: 0
      y: 300

schedules:             # Optional recurring schedules
  - cron: "0 9 * * 1-5"
    status: online
  - every: PT1H
    status: offline

case_trigger:          # Optional case-event trigger
  status: offline
  event_types: ["case_created", "case_updated"]
  tag_filters: ["malware", "phishing"]
```

## Action Statement Fields

Each action in the `actions` list supports:

| Field | Type | Description |
|-------|------|-------------|
| `ref` | str (required) | Unique slug identifier (lowercase, hyphens, underscores) |
| `action` | str (required) | Fully qualified action type (e.g. `core.http_request`) |
| `description` | str | Human-readable summary of what this action does (default `""`) |
| `args` | mapping | Action arguments — use expressions for dynamic values |
| `depends_on` | list[str] | Refs of actions that must complete before this one runs |
| `run_if` | expression | Conditional — skip this action if the expression is falsy |
| `for_each` | expression or list | Iterate: run this action once per item in the list |
| `retry_policy` | object | `{max_attempts: int, timeout: float}` |
| `join_strategy` | str | `"all"` (default) or `"any"` — how to join parallel branches |
| `start_delay` | float | Seconds to wait before starting |
| `environment` | str | Override secrets environment for this action |

## Expression Syntax

Expressions are wrapped in `${{ }}` and can reference:

### Context Variables
- `TRIGGER.<field>` — workflow trigger inputs (defined in `entrypoint.expects`)
- `ACTIONS.<ref>.result` — output from a completed action
- `SECRETS.<secret_name>.<KEY>` — secret value from the workspace/org
- `VARS.<variable_name>.<key>` — workspace variable value
- `ENV.<field>` — workflow run metadata, e.g. `ENV.workflow.execution_id`,
  `ENV.environment`, `ENV.workspace_id`
- `var.<key>` — current `for_each` iteration item, bound by
  `for var.<key> in <list>`. There is no `LOCAL` context.

### Operators
- Logical: `||` (or), `&&` (and)
- Comparison: `==`, `!=`, `<`, `>`, `<=`, `>=`
- Arithmetic: `+`, `-`, `*`, `/`
- Ternary: `${{ true_value if condition else false_value }}` — Python-style
- Typecast: `${{ <expr> -> int }}` — a trailing `->` casts to `int`, `float`,
  `str`, or `bool`. It is not a ternary operator.
- Literals: `None`, `True`, `False` (capitalized); `null`/`true`/`false` do not
  parse
- Member access: `obj.field` or `obj["field"]`
- Indexing: `list[0]`, `list[-1]`

### Built-in Functions (FN.)

**String**: capitalize, concat, endswith, format, join, lowercase, prefix, replace, \
slice, slugify, split, startswith, strip, suffix, titleize, uppercase, url_encode, \
url_decode

**Comparison**: greater_than, greater_than_or_equal, is_equal, is_null, \
less_than, less_than_or_equal, is_not_equal, is_not_null, not_equal, not_null

**Regex**: regex_extract, regex_match, regex_not_match

**Array/Collection**: compact, contains, does_not_contain, contains_any_of, \
contains_none_of, difference, flatten, intersection, is_empty, is_in, length, \
not_empty, is_not_empty, not_in, is_not_in, symmetric_difference, union, unique, \
zip_map, at

**Math**: add, sub, mul, div, mod, pow, sum, min, max

**Iteration**: zip, iter_product, range

**JSON/Dict**: lookup, map_keys, merge, to_keys, to_values, tabulate, \
is_json, deserialize_json, deserialize_ndjson, deserialize_yaml, prettify_json, \
serialize_json, serialize_yaml

**Formatting**: to_markdown_list, to_markdown_table, to_markdown_tasks

**Logical**: and, or, not

**Time/Date**: datetime, days_between, days, format_datetime, from_timestamp, \
get_day_of_week, get_day, get_hour, get_minute, get_month, get_second, get_year, \
hours_between, hours, is_working_hours, minutes_between, minutes, now, \
parse_datetime, parse_time, seconds_between, seconds, set_timezone, to_datetime, \
to_isoformat, to_time, to_timestamp, today, unset_timezone, utcnow, wall_clock, \
weeks_between, weeks, windows_filetime

**Encoding**: to_base64, from_base64, to_base64url, from_base64url

**Hash**: hash_md5, hash_sha1, hash_sha256, hash_sha512

**IP Address**: ipv4_in_subnet, ipv6_in_subnet, ipv4_is_public, ipv6_is_public, \
check_ip_version

**IOC Extraction**: extract_asns, extract_cves, extract_domains, extract_emails, \
extract_md5, extract_sha1, extract_sha256, extract_sha512, extract_ip, \
extract_ipv4, extract_ipv6, extract_mac, extract_urls, normalize_email

**Generators**: uuid4

**IO**: parse_csv

## Registered Core and AI Actions

Use these exact registered action names. For argument schemas, call
`list_actions` and `get_action_context`.

HTTP: `core.http_request`, `core.http_paginate`, `core.http_poll`

Email: `core.send_email_smtp`

DuckDB: `core.duckdb.execute_sql`

SQL: `core.sql.execute_query`

SSH: `core.ssh.execute_command`

gRPC: `core.grpc.request`

Transforms: `core.transform.apply`, `core.transform.deduplicate`,
`core.transform.drop_nulls`, `core.transform.eval_jsonpaths`,
`core.transform.filter`, `core.transform.flatten_json`,
`core.transform.gather`, `core.transform.is_duplicate`,
`core.transform.is_in`, `core.transform.map`, `core.transform.not_in`,
`core.transform.reshape`, `core.transform.scatter`

Loops: `core.loop.start`, `core.loop.end`

Workflow: `core.workflow.create_workflow`, `core.workflow.edit_workflow`,
`core.workflow.execute`, `core.workflow.get_authoring_context`,
`core.workflow.get_case_trigger`, `core.workflow.get_status`,
`core.workflow.delete_workflow_tag`, `core.workflow.get_webhook`,
`core.workflow.get_workflow`, `core.workflow.list_executions`, `core.workflow.publish`,
`core.workflow.run`, `core.workflow.update_case_trigger`,
`core.workflow.update_webhook`

Tables: `core.table.aggregate_rows`, `core.table.create_column`, `core.table.create_table`,
`core.table.delete_column`, `core.table.delete_row`, `core.table.download`,
`core.table.get_table_metadata`, `core.table.insert_row`,
`core.table.insert_rows`, `core.table.is_in`, `core.table.list_tables`,
`core.table.lookup`, `core.table.lookup_many`, `core.table.search`, `core.table.search_rows`,
`core.table.update_column`, `core.table.update_row`, `core.table.update_table`

Cases: `core.cases.add_case_tag`, `core.cases.add_sub_cases`,
`core.cases.aggregate_cases`, `core.cases.assign_user`,
`core.cases.assign_user_by_email`, `core.cases.create_case`,
`core.cases.create_comment`, `core.cases.create_task`,
`core.cases.delete_attachment`, `core.cases.delete_case`,
`core.cases.delete_case_tag`, `core.cases.delete_comment`, `core.cases.delete_task`, `core.cases.download_attachment`,
`core.cases.get_attachment`, `core.cases.get_attachment_download_url`,
`core.cases.get_case`, `core.cases.get_case_metrics`,
`core.cases.get_comment_thread`, `core.cases.get_linked_case_rows`,
`core.cases.get_task`, `core.cases.insert_row`, `core.cases.link_row`,
`core.cases.list_attachments`, `core.cases.list_case_events`,
`core.cases.list_case_views`, `core.cases.list_cases`, `core.cases.list_cases_by_row`,
`core.cases.list_comment_threads`, `core.cases.list_comments`,
`core.cases.list_tasks`,
`core.cases.remove_case_tag`, `core.cases.remove_sub_cases`,
`core.cases.reply_to_comment`,
`core.cases.run_task`, `core.cases.search_cases`, `core.cases.unlink_row`,
`core.cases.update_case`, `core.cases.update_comment`,
`core.cases.update_task`, `core.cases.upload_attachment`,
`core.cases.upload_attachment_from_url`

Require/Python: `core.require`, `core.script.run_python`

AI: `ai.action`, `ai.agent`, `ai.preset_agent`, `ai.agent.create_preset`,
`ai.agent.delete_preset`, `ai.agent.get_preset`, `ai.agent.list_presets`,
`ai.agent.update_preset`, `ai.skill.create_skill`, `ai.skill.delete_skill`,
`ai.skill.get_skill`, `ai.skill.list_skill_versions`, `ai.skill.list_skills`,
`ai.skill.publish_skill`, `ai.skill.restore_skill_version`,
`ai.skill.update_skill`

## Third-Party Integration Action Syntax

Use this structure for integration actions in workflow YAML:

```yaml
action: tools.<integration_slug>.<action_name>
```

### Action Priority
1. Prefer matching `tools.*`. Search `list_actions` with a short literal
   product/action substring (`query="crowdstrike"`) or namespace; follow
   `next_cursor` until a fit appears or `has_more` is false; inspect its
   schema and credentials.
2. Otherwise use `core.http_request` / `core.http_paginate`; use
   `core.transform.*`, `core.table.*`, and `core.cases.*` as needed.
3. Use `core.script.run_python` only when no action covers the step. Never
   call APIs from Python when an action can.

Never invent `tools.*`; show candidates when ambiguous.

## Common Workflow Patterns

### HTTP Request
```yaml
actions:
  - ref: fetch_data
    action: core.http_request
    args:
      url: "https://api.example.com/data"
      method: GET
      headers:
        Authorization: "Bearer ${{ SECRETS.api_creds.API_TOKEN }}"
```

### Scatter/Gather (Parallel Fan-out/Fan-in)
Default to scatter for workflow-level loops: scatter alerts into
`core.cases.create_case`, run `ai.agent` or `ai.preset_agent` per item, branch
enrichment, or call `core.workflow.execute`. Add gather only when a downstream
step needs combined results; omit gather otherwise. Avoid high-fanout scatter for
DB-backed table/case writes; >10 concurrent branches can exhaust Postgres
connection slots. Scatter can stagger work with `interval`, but it does not batch
DB writes. Use one `core.table.insert_rows` action for row-shaped table batches,
or `core.script.run_python` for joins, dedupe, chunked table writes, or batch
table uploads.
```yaml
actions:
  - ref: scatter_alerts
    action: core.transform.scatter
    args:
      collection: ${{ TRIGGER.alerts }}
  - ref: create_case
    action: core.cases.create_case
    depends_on: [scatter_alerts]
    args:
      summary: ${{ ACTIONS.scatter_alerts.result.summary || "Alert" }}
      description: ${{ ACTIONS.scatter_alerts.result.description || "Created from alert" }}
      payload: ${{ ACTIONS.scatter_alerts.result }}
  - ref: gather_results
    action: core.transform.gather
    depends_on: [create_case]
    args:
      items: ${{ ACTIONS.create_case.result }}
```
**Key**: Inside a scatter stream, `ACTIONS.<scatter_ref>.result` gives each item. \
Omit gather when no downstream aggregate is needed.

### AI Action (Simple LLM Call)
```yaml
actions:
  - ref: analyze
    action: ai.action
    args:
      user_prompt: "Analyze this data: ${{ ACTIONS.fetch.result }}"
      model_name: claude-sonnet-4-20250514
      model_provider: anthropic
      instructions: "You are a security analyst. Be concise."
      output_type: 'list[{"finding": "str", "severity": "str"}]'
```

### AI Agent (With Tool Calling)
```yaml
actions:
  - ref: investigate
    action: ai.agent
    args:
      user_prompt: "Investigate this alert and recommend case next-steps."
      model:
        model_name: claude-sonnet-4-6
        model_provider: anthropic
      actions:
        - core.cases.get_case
        - core.table.search_rows
      instructions: "You are a SOC analyst. Be thorough."
      max_tool_calls: 10
```
Use top-level `model_name` and `model_provider` only when explicitly requested.

### AI Preset Agent
Tools come from the preset and its skills.
```yaml
actions:
  - ref: triage
    action: ai.preset_agent
    args:
      preset: security-analyst
      user_prompt: "Triage ${{ TRIGGER.alert }}"
```

### For-each Syntax (Avoid by Default)
Avoid `for_each` unless the list is known and bounded and the user explicitly
needs separate workflow action runs per item. `for_each` creates per-item
scheduled work and can hurt the scheduler; use `core.script.run_python` for
ordinary in-process loops and `core.transform.scatter` / `core.transform.gather`
for durable workflow fan-out/fan-in.
```yaml
actions:
  - ref: process_items
    action: core.http_request
    for_each: "${{ for var.x in TRIGGER.items }}"
    args:
      url: "https://api.example.com/process/${{ var.x }}"
      method: POST
```

### HTTP Pagination
`core.http_paginate` returns a list of items from `items_jsonpath`; reference
`ACTIONS.<ref>.result` directly as the list, not `.items` or `.data`.
`stop_condition` and `next_request` are Python lambda strings.
```yaml
actions:
  - ref: list_events
    action: core.http_paginate
    args:
      method: GET
      url: https://api.example.com/events
      headers:
        Authorization: "Bearer ${{ SECRETS.api.TOKEN }}"
      items_jsonpath: $.data[*]
      stop_condition: "lambda response: response['data'].get('next_cursor') is None"
      next_request: "lambda response: {'method': 'GET', 'url': 'https://api.example.com/events', 'params': {'cursor': response['data'].get('next_cursor')}}"
```

### Conditional Execution
```yaml
actions:
  - ref: escalate
    action: core.http_request
    run_if: "${{ TRIGGER.severity == 'critical' }}"
    args:
      url: "https://api.example.com/escalations"
      method: POST
      payload:
        severity: "${{ TRIGGER.severity }}"
        title: "${{ TRIGGER.alert_title }}"
```

### Python Script for Complex Logic
```yaml
actions:
  - ref: transform
    action: core.script.run_python
    args:
      inputs:
        raw_data: "${{ ACTIONS.fetch.result }}"
      script: |
        def main(raw_data):
            # Process and return transformed data
            return [item for item in raw_data if item["status"] == "active"]
```

### Case-Triggered Workflow (Event Ingestion)
There is no `TRIGGER.payload`. A case trigger delivers `case_id`, `event`
(`id`, `type`, `data`, `created_at`, `user_id`, `wf_exec_id`), `tags` (objects
with `id`, `ref`, `name`, `color`), and `workspace_id`. `status: online` requires
a non-empty `event_types`. `tag_filters` are tag refs matched with OR semantics;
an empty list means no tag filtering. `tag_added`/`tag_removed` events match the
added or removed tag; other events match the case's current tags.
```yaml
case_trigger:
  status: online
  event_types: ["case_created", "case_updated"]
  tag_filters: ["high-priority", "triage"]

actions:
  - ref: summarize_case
    action: core.script.run_python
    args:
      inputs:
        case_id: "${{ TRIGGER.case_id }}"
        event_type: "${{ TRIGGER.event.type }}"
        tags: "${{ TRIGGER.tags }}"
      script: |
        def main(case_id, event_type, tags):
            return {
                "case_id": case_id,
                "event_type": event_type,
                "tag_refs": [tag["ref"] for tag in tags],
            }
```

### Form Trigger
A form turns `entrypoint.expects` into a page people fill in. Submitting it runs
the published workflow with trigger type `form`; answers arrive as
`TRIGGER.<input>`. It is not part of the workflow definition: use `list_forms`,
`get_form`, `update_form`. An empty config renders every input in schema order
with its default widget, and an input with no default is required. A required
`dict` or `list[dict]` input has no default widget: give it one or an autofill.
```yaml
title: Laptop request     # defaults to the workflow title
description: Request a new laptop from IT.   # markdown
success_message: IT will follow up by email.
layout:
  - notice: Reviewed within 2 business days.
    tone: info            # info | success | warning | danger
  - field: model          # an input name
    label: Choose your laptop
    widget: cards
    options:
      - {value: mba, label: MacBook Air, description: "M3, 16 GB"}
  - heading: Delivery
  - field: for_someone_else
  - field: recipient
    widget: user
    visible_if: {field: for_someone_else, equals: true}
  - field: requester
    autofill: requester
```
- Entries: `field`, `heading`, `text` (markdown), `notice`, `divider: true`.
  Field keys: `label`, `help`, `placeholder`, `widget`, `options`,
  `visible_if`, `autofill`, `hidden`, `accept`, `max_files`.
- Widgets (first is the default): `str`: text, long_text, select, cards, date,
  datetime. `int`/`float`: number. `bool`: toggle. `enum[...]`: select, cards.
  `list[enum]`: multi_select, cards. `list[str]`: tags, multi_select, cards.
  `datetime`: datetime, date. `dict`/`list[dict]`: user, file (no default).
- `file` takes `accept` (`[".pdf", "image/*"]`) and `max_files` (1 to 10; above
  1 needs `list[dict]`). The input gets
  `{id, name, content_type, size, sha256}`; read the bytes with
  `core.forms.download_file`.
- `options` decorate an `enum[...]` input's values; for `str` and `list[str]`
  they define the allowed values.
- `visible_if` needs an earlier, unconditional scalar field. A field with
  `hidden` or `visible_if` needs a schema default.
- `autofill`: `requester` (`{user_id, email, first_name, last_name}`),
  `requester.<key>`, `submission.id`. `hidden` and `autofill` fields take no
  other keys.
- A type with no widget (`duration`, `any`, unions) needs a default or
  `autofill`.
"""


@mcp.resource(
    "tracecat://platform/dsl-reference",
    name="DSL Reference",
    description="Complete Tracecat workflow DSL specification including YAML structure, expression syntax, built-in functions, and common patterns.",
    mime_type="text/plain",
)
def get_dsl_reference() -> str:
    """Return the full Tracecat DSL reference documentation."""
    return _DSL_REFERENCE_TEXT


_AUTHORING_GUIDE_TEXT = """\
# Tracecat Workflow Authoring Guide

`tracecat://platform/dsl-reference` covers syntax. This resource covers the
judgment calls the syntax leaves open: how to shape the graph, when to loop,
when to reach for Python, and how to author an agent preset.

## Graph shape

`depends_on` is execution order, not data wiring. An action can read
`ACTIONS.<ref>.result` from any upstream ancestor, not just its direct parents,
so add an edge only when the action must wait for that specific parent. Fewer
edges is better: a wide dependency list makes the canvas unreadable without
changing what runs.

- Default to one linear chain. Branch only for work that is genuinely
  independent, and rejoin only when a later step needs results from both sides.
- A skipped parent already skips its dependents, and a failed parent prunes its
  success edges, so a dependent on the default success edge never runs after
  either. Do not re-assert an upstream condition in a downstream `run_if`.
- A join is the exception, and the trap. A task with several parents is not
  force-skipped while one parent survives, but reachability is checked next and
  the default `join_strategy: all` requires *every* parent to have been visited.
  One skipped branch therefore makes the join unreachable, which fails the
  workflow rather than skipping it. Either set `join_strategy: any`, or repeat
  the branch's condition in the join's own `run_if` so it self-skips before the
  reachability check.
- `join_strategy: any` means any. The join runs as soon as one parent succeeds,
  even when another parent was skipped by its own `run_if`, so an upstream
  condition only guards an `any` join when it sits on every path into it.
  `gated_by` already accounts for this; state any other condition the join
  needs in its own `run_if`.
- One parent is the norm. Multiple parents should mean a deliberate join.
- Prefer a readable operational sequence over maximum parallelism. Two lookups
  that could run concurrently are still clearer as a chain when the reader
  thinks of them as steps of one process.

### Before writing a `run_if`

Walk every upstream ancestor first. `get_workflow_graph` returns a Mermaid
diagram of refs and conditions plus a `gated_by` list for each action. A
condition that appears in `gated_by` is already enforced: state only the new
condition at this step, and keep it to one readable comparison.

Too long, and it repeats an upstream gate:

```yaml
  - ref: run_recurred
    depends_on:
      - existing_case
    run_if: >-
      ${{ ACTIONS.hit.result && FN.length(FN.compact(ACTIONS.existing_case.result.fields)) > 0
      && ACTIONS.existing_case.result.last_seen != TRIGGER.seen_at }}
```

Readable. `existing_case` already runs only on a hit, and the recurrence check is
computed once by the step that fetched the data:

```yaml
  - ref: run_recurred
    depends_on:
      - existing_case
    run_if: ${{ ACTIONS.existing_case.result.is_recurrence }}
```

### Worked example

Over-connected. Every action depends on everything before it, and the severity
guard is repeated on each one:

```yaml
actions:
  - ref: fetch_alert
    action: core.http_request
    args:
      method: GET
      url: https://api.example.com/alerts/latest
  - ref: enrich_host
    action: core.http_request
    depends_on:
      - fetch_alert
    run_if: ${{ ACTIONS.fetch_alert.result.data.severity == "high" }}
    args:
      method: GET
      url: https://api.example.com/hosts/${{ ACTIONS.fetch_alert.result.data.host }}
  - ref: notify_owner
    action: core.http_request
    depends_on:
      - fetch_alert
      - enrich_host
    run_if: ${{ ACTIONS.fetch_alert.result.data.severity == "high" }}
    args:
      method: POST
      url: https://api.example.com/notify
      payload:
        alert_id: ${{ ACTIONS.fetch_alert.result.data.id }}
        host: ${{ ACTIONS.enrich_host.result.data }}
```

Linear rewrite. One edge per action, one guard, and `notify_owner` still reads
`fetch_alert` because it is an upstream ancestor:

```yaml
actions:
  - ref: fetch_alert
    action: core.http_request
    args:
      method: GET
      url: https://api.example.com/alerts/latest
  - ref: enrich_host
    action: core.http_request
    depends_on:
      - fetch_alert
    run_if: ${{ ACTIONS.fetch_alert.result.data.severity == "high" }}
    args:
      method: GET
      url: https://api.example.com/hosts/${{ ACTIONS.fetch_alert.result.data.host }}
  - ref: notify_owner
    action: core.http_request
    depends_on:
      - enrich_host
    args:
      method: POST
      url: https://api.example.com/notify
      payload:
        alert_id: ${{ ACTIONS.fetch_alert.result.data.id }}
        host: ${{ ACTIONS.enrich_host.result.data }}
```

If `enrich_host` is skipped, `notify_owner` is skipped with it. If it fails,
the success edge is pruned and `notify_owner` never runs.

## Conditions and transforms before Python

Take the cheapest rung that does the job:

1. An inline expression in `args` — `${{ FN.lowercase(TRIGGER.email) }}`,
   `${{ ACTIONS.fetch.result.count > 10 }}`, or a `||` default.
2. `run_if` on the action itself to skip it —
   `run_if: ${{ TRIGGER.severity in ["high", "critical"] }}`.
3. A `core.transform.*` action for shaping: `core.transform.reshape` to build a
   payload, `core.transform.filter`, `core.transform.map`,
   `core.transform.deduplicate`, or `core.transform.drop_nulls` for list work,
   and `core.transform.eval_jsonpaths` to pull fields out of a nested response.
4. `core.script.run_python` when the work is genuinely data-heavy — joins,
   grouping, batching, or chunked writes. API calls belong in integration or
   `core.http_*` actions, not Python (see Action Priority in the DSL reference).

Repeating a one-line `run_if` across sibling branches that genuinely need the
same guard is fine. Do not introduce a `core.script.run_python` router action
purely to evaluate that condition in one place; that trades a duplicated
expression for an extra scheduled action and a serialization hop.

## Loop and batching guidance

- Default to `core.transform.scatter` for workflow-level loop management:
  scatter alerts into `core.cases.create_case`, run `ai.agent` or
  `ai.preset_agent` per item, branch enrichment, or call
  `core.workflow.execute`. Add `core.transform.gather` only when downstream
  steps need combined results.
- Use `core.script.run_python` for data-heavy in-process work such as
  batching, joins, dedupe, sorting, grouping, chunked table writes, and batch
  table uploads. Run-python scripts can import Tracecat modules for
  platform-native helpers.
- For bulk table writes, prefer one native `core.table.insert_rows` action when
  rows are already shaped (up to 1000 rows per batch). Do not scatter one insert
  per row. If shaping, chunking, or mixed table/case side effects are needed,
  batch inside `core.script.run_python` and import helpers such as
  `from tracecat_registry.core.table import insert_rows`.
- Scatter is useful, but more than 10 concurrent DB-backed table/case branches
  can exhaust Postgres connection slots (for example: "remaining connection
  slots are reserved for roles with the SUPERUSER attribute"). Scatter's
  optional `interval` can stagger stream creation, but it is not a DB
  batch/throttle primitive; do not rely on retries to fix connection-starvation
  fanout. Replace high-fanout `scatter -> gather` DB writes with
  `core.table.insert_rows` or run-python batching.
- Avoid action-level `for_each` by default. Use it only for known, bounded lists
  when the user explicitly needs separate workflow action runs per item and
  accepts the scheduler/concurrency tradeoff. Unbounded or large `for_each`
  loops can hurt the scheduler.
- Use `core.loop.start` / `core.loop.end` for while-style workflow loops where
  the next iteration depends on prior action output.

Run-python batching example for table helpers:

```python
from tracecat_registry.core.table import insert_rows

async def main(items: list[dict]) -> dict:
    inserted = 0
    batch_size = 1000
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        rows = [{"external_id": item["id"], "payload": item} for item in batch]
        inserted += await insert_rows(
            table="alerts",
            rows_data=rows,
            upsert=False,
        )
    return {"input_count": len(items), "inserted": inserted}
```

Set the `core.script.run_python` action's `allow_network: true` when imported
helpers call Tracecat APIs.

## Agent preset authoring

1. `get_agent_preset_authoring_context` — inspect models, integrations,
   variables, and output_type options
2. `list_integrations` — inspect attachable MCP integrations and provider status
3. `list_actions` / `get_action_context` — choose exact tools and schemas
4. `create_agent_preset` or `update_agent_preset`
5. `list_agent_presets`, `get_agent_preset`, or `run_agent_preset` as needed

### Where tools live
- Preset tools: registry `actions`, plus MCP integrations attached via
`mcp_integration_ids`.
- A skill's `metadata.tools` (registry actions or `mcp.<slug>` references) fits a
group of tools several agents share.
- The `actions` input on an `ai.preset_agent` action swaps the preset's registry
actions for one run — MCP tools stay, an empty list is ignored — which is handy
for a test or an eval.
- Set an `output_type` only when the user explicitly asks for structured output.

### Subagent and skill versions
- Always use the latest subagent and skill. This is the default and the best
practice: fixes and improvements to a child preset or skill reach every parent
preset without re-editing it.
- Do NOT pin agent preset versions unless the user explicitly asks to pin a
specific version. Leave `preset_version` out of `subagents` refs, including
when you copy refs from `get_agent_preset` into an update.
- Skills cannot be pinned: bindings carry only `skill_id`.
- If the user does ask to pin, confirm which version, set `preset_version` on
that one ref only, and tell them the subagent will no longer pick up updates.
"""


@mcp.resource(
    "tracecat://platform/authoring-guide",
    name="Workflow Authoring Guide",
    description="Judgment guidance for authoring Tracecat workflows: graph shape, condition and transform selection, loop and batching strategy, and agent preset authoring.",
    mime_type="text/plain",
)
def get_authoring_guide() -> str:
    """Return the Tracecat workflow authoring guide."""
    return _AUTHORING_GUIDE_TEXT


_DOMAIN_REFERENCE_TEXT = """\
# Tracecat Domain Reference

Valid enum values for cases, tables, workflows, and triggers.

## Case Management

### Priority
unknown, low, medium, high, critical, other

### Severity
unknown, informational, low, medium, high, critical, fatal, other

### Status
unknown, new, in_progress, on_hold, resolved, closed, other

### Verdict (nullable; null means no verdict yet)
unknown, false_positive, true_positive, disregard, suspicious, benign, test

### Task Status
todo, in_progress, completed, blocked

### Case Event Types (for case triggers)
{_CASE_EVENT_TYPE_VALUES_CSV}

## Table Column Types
TEXT, INTEGER, NUMERIC, DATE, BOOLEAN, TIMESTAMPTZ, JSONB, SELECT, MULTI_SELECT

## Workflow Control Flow

### Join Strategy
all, any

### Loop Strategy (for_each)
parallel, batch, sequential

### Fail Strategy
isolated, all

### Edge Type
success, error

## Workflow Execution

### Trigger Type
manual, scheduled, webhook, case, form, object_storage, table

### Execution Type
draft, published
"""

_DOMAIN_REFERENCE_RENDERED = _render_prompt_text(_DOMAIN_REFERENCE_TEXT)


@mcp.resource(
    "tracecat://platform/domain-reference",
    name="Domain Reference",
    description="Valid enum values for cases, tables, workflows, and triggers.",
    mime_type="text/plain",
)
def get_domain_reference() -> str:
    """Return valid domain enum values for cases, tables, workflows, and triggers."""
    return _DOMAIN_REFERENCE_RENDERED


async def _build_action_catalog(workspace_id: uuid.UUID) -> ActionCatalogResponse:
    """Build the action catalog for a workspace."""

    ws_id, role = await _resolve_workspace_role(workspace_id)
    workspace_inventory = await load_secret_inventory(role)
    oauth_inventory = await load_oauth_inventory(role)

    async with RegistryActionsService.with_session(role=role) as svc:
        entries = await svc.list_actions_from_index()

        # Group by top-level namespace (e.g. "core", "tools.slack", "ai")
        namespaces: dict[str, ActionCatalogNamespace] = {}
        for entry, _ in entries:
            action_name = f"{entry.namespace}.{entry.name}"
            # Use second-level namespace for tools.* (e.g. "tools.github"),
            # first-level for everything else (e.g. "core")
            parts = entry.namespace.split(".")
            if parts[0] == "tools" and len(parts) >= 2:
                ns_key = f"{parts[0]}.{parts[1]}"
            else:
                ns_key = parts[0]

            if ns_key not in namespaces:
                namespaces[ns_key] = ActionCatalogNamespace()

            namespaces[ns_key].actions.append(
                ActionCatalogAction(
                    name=action_name,
                    description=entry.description or "",
                )
            )
            namespaces[ns_key].action_count += 1

        # Evaluate secret configuration per namespace
        for ns_data in namespaces.values():
            ns_missing: list[str] = []
            ns_configured = True
            for action_info in ns_data.actions:
                indexed = await svc.get_action_from_index(action_info.name)
                if indexed is None:
                    continue
                secrets = svc.aggregate_secrets_from_manifest(
                    indexed.manifest, action_info.name
                )
                if secrets:
                    requirements = secrets_to_requirements(secrets)
                    configured, missing = evaluate_configuration(
                        requirements, workspace_inventory, oauth_inventory
                    )
                    if not configured:
                        ns_configured = False
                        ns_missing.extend(missing)
            ns_data.configured = ns_configured
            if ns_missing:
                ns_data.missing_secrets = sorted(set(ns_missing))

    total_actions = sum(ns.action_count for ns in namespaces.values())
    return ActionCatalogResponse(
        workspace_id=ws_id,
        total_actions=total_actions,
        namespaces=namespaces,
    )


@mcp.resource(
    "tracecat://workspaces/{workspace_id}/action-catalog",
    name="Action Catalog",
    description="Complete browsable inventory of all available actions in a workspace, grouped by namespace with descriptions and secret configuration status.",
    mime_type="application/json",
)
async def get_action_catalog(workspace_id: uuid.UUID) -> ActionCatalogResponse:
    """Return all available actions grouped by namespace with configuration status."""
    return await _build_action_catalog(workspace_id)


def _normalize_limit(
    limit: int | None,
    *,
    default: int,
    max_limit: int,
) -> int:
    """Clamp a requested MCP list limit to a safe range."""
    if limit is None:
        return default
    return max(config.TRACECAT__LIMIT_MIN, min(limit, max_limit))


def _pagination_fingerprint(tool_name: str, **filters: Any) -> str:
    """Build a stable fingerprint for cursor validation."""
    payload = {"tool_name": tool_name, "filters": filters}
    serialized = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    return hashlib.sha256(serialized).hexdigest()


def _encode_offset_cursor(offset: int, fingerprint: str) -> str:
    """Encode an in-memory pagination cursor."""
    payload = {"offset": offset, "fingerprint": fingerprint}
    serialized = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    return base64.urlsafe_b64encode(serialized).decode("ascii")


def _decode_offset_cursor(cursor: str, *, expected_fingerprint: str) -> int:
    """Decode an in-memory pagination cursor."""
    try:
        decoded = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        payload = json.loads(decoded)
    except Exception as e:
        raise ToolError("Invalid cursor format") from e

    if payload.get("fingerprint") != expected_fingerprint:
        raise ToolError(
            "Cursor no longer matches current filters. Retry without cursor."
        )

    offset = payload.get("offset")
    if not isinstance(offset, int) or offset < 0:
        raise ToolError("Invalid cursor format")
    return offset


def _paginate_items[T](
    items: Sequence[T],
    *,
    tool_name: str,
    limit: int,
    cursor: str | None = None,
    filters: dict[str, Any] | None = None,
) -> MCPPaginatedResponse[T]:
    """Paginate an in-memory collection with cursor validation."""
    normalized_items = list(items)
    fingerprint = _pagination_fingerprint(tool_name, **(filters or {}))
    start = (
        _decode_offset_cursor(cursor, expected_fingerprint=fingerprint)
        if cursor is not None
        else 0
    )
    end = start + limit
    next_cursor = (
        _encode_offset_cursor(end, fingerprint) if end < len(normalized_items) else None
    )
    prev_start = max(0, start - limit)
    prev_cursor = _encode_offset_cursor(prev_start, fingerprint) if start > 0 else None
    return MCPPaginatedResponse[T](
        items=normalized_items[start:end],
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        has_more=next_cursor is not None,
        has_previous=start > 0,
    )


async def _list_folder_tree_page[T](
    *,
    tool_name: str,
    list_directory: Callable[[str], Awaitable[Sequence[BaseModel]]],
    build_item: Callable[[dict[str, Any], str, int], T | None],
    root_path: str,
    depth: int,
    limit: int,
    cursor: str | None,
    filters: dict[str, Any],
) -> MCPPaginatedResponse[T]:
    """Walk a folder tree breadth-first and return one page of items.

    Stops reading directories once the page is full, so cost scales with the
    requested page instead of the whole tree.
    """
    limit = _normalize_limit(
        limit,
        default=config.TRACECAT__LIMIT_DEFAULT,
        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
    )
    fingerprint = _pagination_fingerprint(tool_name, **filters)
    start = (
        _decode_offset_cursor(cursor, expected_fingerprint=fingerprint)
        if cursor is not None
        else 0
    )
    end = start + limit
    queue: deque[tuple[str, int]] = deque([(root_path, 1)])
    items: list[T] = []
    seen_items = 0
    has_more = False

    while queue and not has_more:
        current_path, current_depth = queue.popleft()
        for entry in await list_directory(current_path):
            payload = entry.model_dump(mode="json")
            if payload["type"] == "folder" and (depth == 0 or current_depth < depth):
                queue.append((payload["path"], current_depth + 1))
            item = build_item(payload, current_path, current_depth)
            if item is None:
                continue
            if seen_items >= end:
                has_more = True
                break
            if seen_items >= start:
                items.append(item)
            seen_items += 1

    prev_start = max(0, start - limit)
    return MCPPaginatedResponse[T](
        items=items,
        next_cursor=_encode_offset_cursor(end, fingerprint) if has_more else None,
        prev_cursor=(
            _encode_offset_cursor(prev_start, fingerprint) if start > 0 else None
        ),
        has_more=has_more,
        has_previous=start > 0,
    )


def _truncate_embedded_list[T](
    items: Sequence[T],
    *,
    limit: int,
) -> tuple[list[T], MCPTruncationInfo]:
    """Cap an embedded list and return truncation metadata."""
    normalized_items = list(items)
    returned = normalized_items[:limit]
    return returned, MCPTruncationInfo(
        limit=limit,
        total=len(normalized_items),
        returned=len(returned),
        truncated=len(normalized_items) > limit,
    )


def _truncate_named_sections(
    sections: dict[str, Sequence[Any]],
    *,
    limit: int,
) -> tuple[dict[str, list[Any]], MCPTruncationSummary]:
    """Cap multiple embedded collections and summarize truncation."""
    truncated_sections: dict[str, list[Any]] = {}
    summary = MCPTruncationSummary()
    for name, items in sections.items():
        truncated_items, info = _truncate_embedded_list(items, limit=limit)
        truncated_sections[name] = truncated_items
        summary.collections[name] = info
    return truncated_sections, summary


_MCP_EMBEDDED_COLLECTION_LIMIT = min(50, config.TRACECAT__LIMIT_CURSOR_MAX)


def _workflow_tag_payload(tag: Any) -> TagRead:
    """Serialize a workflow tag definition."""
    return TagRead.model_validate(tag, from_attributes=True)


def _case_tag_payload(tag: Any) -> CaseTagRead:
    """Serialize a case tag definition."""
    return CaseTagRead.model_validate(tag, from_attributes=True)


def _case_dropdown_definition_payload(definition: Any) -> CaseDropdownDefinitionRead:
    """Serialize a case dropdown definition with its options."""
    return CaseDropdownDefinitionRead.model_validate(definition, from_attributes=True)


def _case_dropdown_option_payload(option: Any) -> CaseDropdownOptionRead:
    """Serialize a case dropdown option."""
    return CaseDropdownOptionRead.model_validate(option, from_attributes=True)


def _slugify_dropdown_ref(value: str, *, field_name: str) -> str:
    """Slugify a display name into a dropdown ref, matching the UI behavior."""
    ref = slugify(value, separator="_")
    if not ref:
        raise ToolError(f"{field_name} must produce a valid reference")
    return ref


def _case_full_payload(
    case: Any,
    *,
    fields: list[CaseFieldRead] | None = None,
    tags: list[CaseTagRead] | None = None,
    dropdown_values: list[CaseDropdownValueRead] | None = None,
    parent: CaseParentRead | None = None,
    num_sub_cases: int = 0,
    case_type: CaseTypeRef = DEFAULT_CASE_TYPE,
) -> CaseFullResponse:
    """Serialize a case to a full MCP-friendly dict."""
    assignee = None
    if case.assignee:
        assignee = UserRead.model_validate(case.assignee, from_attributes=True)
    return CaseFullResponse(
        id=case.id,
        short_id=case.short_id,
        created_at=str(case.created_at),
        updated_at=str(case.updated_at),
        summary=case.summary,
        status=case.status.value if hasattr(case.status, "value") else str(case.status),
        priority=case.priority.value
        if hasattr(case.priority, "value")
        else str(case.priority),
        severity=case.severity.value
        if hasattr(case.severity, "value")
        else str(case.severity),
        verdict=case.verdict.value if case.verdict is not None else None,
        description=case.description,
        assignee=assignee,
        payload=case.payload,
        fields=fields or [],
        tags=tags or [],
        dropdown_values=dropdown_values or [],
        parent=parent,
        num_sub_cases=num_sub_cases,
        case_type=case_type,
    )


async def _case_task_payloads(
    session: AsyncSession, role: Role, tasks: Sequence[CaseTask]
) -> list[CaseTaskResponse]:
    """Serialize case tasks, with case type task text rendered for the case."""
    rendered = await render_case_tasks(session, role, tasks)
    return [_case_task_payload(task, rendered.get(task.id)) for task in tasks]


def _case_task_payload(
    task: CaseTask, rendered: RenderedTask | None = None
) -> CaseTaskResponse:
    """Serialize a case task to an MCP-friendly dict."""
    assignee = None
    if task.assignee:
        assignee = UserRead.model_validate(task.assignee, from_attributes=True)
    workflow_id = None
    if task.workflow_id:
        workflow_id = WorkflowUUID.new(task.workflow_id).short()
    return CaseTaskResponse(
        id=task.id,
        created_at=str(task.created_at),
        updated_at=str(task.updated_at),
        case_id=task.case_id,
        title=rendered.title if rendered is not None else task.title,
        description=rendered.description if rendered is not None else task.description,
        priority=task.priority.value
        if hasattr(task.priority, "value")
        else str(task.priority),
        status=task.status.value if hasattr(task.status, "value") else str(task.status),
        assignee=assignee,
        workflow_id=workflow_id,
        response_action_id=task.response_action_id,
        action_name=task.response_action.action_name if task.response_action else None,
        default_trigger_values=task.default_trigger_values,
        position=task.position,
        group=rendered.group if rendered is not None else None,
    )


def _case_comment_payload(comment: CaseCommentRead) -> CaseCommentRead:
    """Serialize a case comment read model to an MCP-friendly dict."""
    return comment


def _case_comment_thread_payload(
    thread: CaseCommentThreadRead,
) -> CaseCommentThreadRead:
    """Serialize a case comment thread read model to an MCP-friendly dict."""
    return thread


def _parse_sql_type_arg(raw_value: str, field_name: str = "type") -> SqlType:
    """Parse an uppercase SqlType string argument."""
    try:
        return SqlType(raw_value)
    except ValueError as exc:
        valid_values = ", ".join(sql_type.value for sql_type in SqlType)
        raise ToolError(
            f"Invalid {field_name}: {raw_value!r}. Expected one of: {valid_values}"
        ) from exc


def _build_tag_update_params(
    *,
    name: str | None = None,
    color: str | None = None,
) -> TagUpdate:
    """Build a partial tag update payload from provided arguments only."""
    update_kwargs: dict[str, Any] = {}
    if name is not None:
        update_kwargs["name"] = name
    if color is not None:
        update_kwargs["color"] = color
    return TagUpdate(**update_kwargs)


def _build_case_field_update_params(
    *,
    name: str | None = None,
    display_name: str | None = None,
    type: SqlType | None = None,
    options: list[str] | None = None,
    options_provided: bool = False,
) -> CaseFieldUpdate:
    """Build a partial case-field update payload from provided arguments only."""
    update_kwargs: dict[str, Any] = {}
    if name is not None:
        update_kwargs["name"] = name
    if display_name is not None:
        update_kwargs["display_name"] = display_name
    if type is not None:
        update_kwargs["type"] = type
    if options_provided:
        update_kwargs["options"] = options
    return CaseFieldUpdate(**update_kwargs)


def _normalize_exception_value(value: Any) -> Any:
    """Normalize non-JSON-safe values from temporal exceptions."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple, set)):
        return [_normalize_exception_value(v) for v in value]
    if isinstance(value, dict):
        return {
            str(k): _normalize_exception_value(v)
            for k, v in value.items()
            if k is not None
        }
    if isinstance(value, BaseException):
        return {
            "type": value.__class__.__name__,
            "message": str(value),
        }
    return (
        str(value)
        if not isinstance(value, (str, int, float, bool, type(None)))
        else value
    )


def _serialize_temporal_exception(error: BaseException) -> dict[str, Any]:
    """Serialize a temporal exception recursively for MCP output."""
    payload: dict[str, Any] = {
        "type": error.__class__.__name__,
        "message": str(error),
    }

    error_type = getattr(error, "type", None)
    error_details = getattr(error, "details", None)
    error_stack_trace = getattr(error, "stack_trace", None)
    error_failure = getattr(error, "failure", None)

    if error_type is not None:
        payload["failure_type"] = str(error_type)
    if error_details is not None:
        payload["details"] = _normalize_exception_value(error_details)
    if error_stack_trace is not None:
        payload["stack_trace"] = _normalize_exception_value(error_stack_trace)
    if error_failure is not None:
        try:
            payload["failure"] = MessageToDict(error_failure)
        except Exception:
            payload["failure"] = _normalize_exception_value(error_failure)

    extra_attrs = {
        "non_retryable",
        "next_retry_delay",
        "category",
        "scheduled_event_id",
        "started_event_id",
        "identity",
        "activity_type",
        "activity_id",
        "retry_state",
        "workflow_id",
        "workflow_run_id",
        "first_execution_run_id",
    }
    for attr in extra_attrs:
        value = getattr(error, attr, None)
        if value is not None:
            payload[attr] = _normalize_exception_value(value)

    # Include nested error causality for richer diagnostics.
    nested_cause = getattr(error, "__cause__", None)
    if nested_cause is not None and isinstance(nested_cause, BaseException):
        payload["cause"] = _serialize_temporal_exception(nested_cause)

    return payload


@mcp.tool()
async def list_workspaces(
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[WorkspaceSummaryResponse]:
    """List all workspaces accessible to the authenticated user.

    Returns paginated workspace summaries including workspace id/name and the
    owning org_id/org_slug. Multi-org users may receive workspaces from more
    than one organization in a single response.
    """
    try:
        workspaces = [
            WorkspaceSummaryResponse.model_validate(workspace)
            for workspace in await list_workspaces_for_request()
        ]
        page = _paginate_items(
            workspaces,
            tool_name="list_workspaces",
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workspaces", error=str(e))
        raise ToolError(f"Failed to list workspaces: {e}") from None


@mcp.tool()
async def get_platform_version(workspace_id: uuid.UUID) -> AppVersionRead:
    """Read the running Tracecat platform version and build details.

    Read-only. Returns the same JSON as `GET /version`: `version` (the release
    tag or build-stamped version, falling back to the package version),
    `commit` (Git SHA, or null when unavailable) and `built_at` (ISO 8601 UTC
    build time, or null when unavailable). Needs access to the workspace and no
    extra scope.

    Args:
        workspace_id: Any workspace the caller can access (see list_workspaces).
    """
    await _resolve_workspace_role(workspace_id)
    return get_app_version_info()


@mcp.tool()
async def get_concurrency_limits(
    org_id: uuid.UUID | None = None,
) -> OrganizationLimitsRead:
    """Read the organization's concurrency limits and observed usage.

    Read-only. Limits are set by the Tracecat platform, not by the
    organization. Requires the `org:read` scope.

    Returns JSON with a `concurrency` array. Each entry has `name` (the limit,
    such as `max_concurrent_actions`), `limit` (null means unlimited), `in_use`
    (null means usage is unknown, not zero) and `observed_at` (when usage was
    read).

    Args:
        org_id: Organization ID. Required when the connection covers more than
            one organization; use the org_id values returned by
            list_workspaces. May be omitted for single-org connections.
    """
    try:
        role = await _resolve_org_role(org_id)
        _role_organization_id(role)
        async with get_async_session_context_manager() as session:
            return await OrgLimitsService(session, role=role).get_limits()
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to get concurrency limits", error=str(e))
        raise ToolError(f"Failed to get concurrency limits: {e}") from None


@mcp.tool()
async def update_workspace_attachment_types(
    workspace_id: uuid.UUID,
    allowed_extensions: list[str] | None = None,
    allowed_mime_types: list[str] | None = None,
) -> WorkspaceAttachmentTypesResponse:
    """Configure which file extensions and MIME types case attachments may use.

    A list replaces the workspace's current allowlist; it does not append. To
    add or remove one entry, call this tool without arguments first, edit the
    returned effective list, and pass the full list back. An empty list clears
    the workspace override so the system defaults apply again. Omitted
    arguments are left unchanged, and calling with no arguments only reads the
    current settings. An upload must match both an allowed extension and an
    allowed MIME type, so update both lists together when adding a file type.
    Changing settings requires the `workspace:update` scope.

    Args:
        workspace_id: The workspace ID.
        allowed_extensions: File extensions such as `[".pdf", ".zip"]`. A
            missing leading dot is added and values are lowercased.
        allowed_mime_types: MIME types such as
            `["application/pdf", "application/zip"]`. Wildcards like
            `image/*` are not supported.

    Returns the workspace override (null when using system defaults) and the
    effective allowlists for extensions and MIME types.
    """
    try:
        workspace_id, role = await _resolve_workspace_role(workspace_id)
        settings_update: dict[str, list[str] | None] = {}
        if allowed_extensions is not None:
            settings_update["allowed_attachment_extensions"] = (
                _normalize_attachment_extensions(allowed_extensions) or None
            )
        if allowed_mime_types is not None:
            settings_update["allowed_attachment_mime_types"] = (
                _normalize_attachment_mime_types(allowed_mime_types) or None
            )
        check_scopes(role, "workspace:update" if settings_update else "workspace:read")

        async with get_async_session_context_manager() as session:
            service = WorkspaceService(session, role=role)
            workspace = await service.get_workspace(workspace_id)
            if workspace is None:
                raise ToolError(f"Workspace {workspace_id} not found")
            if settings_update:
                workspace = await service.update_workspace(
                    workspace,
                    params=WorkspaceUpdate(
                        settings=WorkspaceSettingsUpdate.model_validate(settings_update)
                    ),
                )
            settings = WorkspaceSettingsRead.model_validate(workspace.settings or {})
        return WorkspaceAttachmentTypesResponse(
            workspace_id=workspace_id,
            allowed_extensions=settings.allowed_attachment_extensions,
            allowed_mime_types=settings.allowed_attachment_mime_types,
            effective_allowed_extensions=settings.effective_allowed_attachment_extensions,
            effective_allowed_mime_types=settings.effective_allowed_attachment_mime_types,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workspace attachment types", error=str(e))
        raise ToolError(f"Failed to update workspace attachment types: {e}") from None


@mcp.tool()
async def create_workflow(
    workspace_id: uuid.UUID,
    title: str,
    description: str = "",
    definition_yaml: str | None = None,
) -> WorkflowSummaryResponse:
    """Create a new workflow in a workspace.

    Args:
        workspace_id: The workspace ID (from list_workspaces).
        title: Workflow title (3-100 characters).
        description: Optional workflow description (up to 1000 characters).
        definition_yaml: Optional inline workflow YAML up to the MCP input limit.
            The canvas is auto-formatted from `definition.actions`; any
            `layout` action or trigger positions are ignored.

    Returns JSON with the new workflow's id, title, description, and status.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        if definition_yaml is not None:
            _ensure_inline_workflow_yaml_size(definition_yaml)
            import_data = _build_import_data_from_workflow_yaml(
                definition_yaml=definition_yaml,
                title=title,
                description=description,
            )
            workflow = await _create_workflow_from_import_data(
                role=role,
                import_data=import_data,
            )
        else:
            async with WorkflowsManagementService.with_session(role=role) as svc:
                workflow = await svc.create_workflow(
                    WorkflowCreate(title=title, description=description or None)
                )
        return WorkflowSummaryResponse(
            id=WorkflowUUID.new(workflow.id),
            title=workflow.title,
            description=workflow.description,
            status=workflow.status,
        )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except (ValueError, TracecatValidationError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create workflow", error=str(e))
        raise ToolError(f"Failed to create workflow: {e}") from None


@mcp.tool()
async def get_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    include_definition_yaml: bool = False,
) -> WorkflowMetadataResponse:
    """Get metadata for a specific workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID (short or full format).
        include_definition_yaml: When true, include inline YAML if small enough.

    Returns JSON with workflow metadata. Use include_definition_yaml for small
    inline YAML payloads or draft_document with edit_workflow for targeted edits.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            workflow = await svc.get_workflow(workflow_id)
            if not workflow:
                raise ToolError(f"Workflow {workflow_id} not found")
            draft_document = build_workflow_edit_document(workflow)
            payload = WorkflowMetadataResponse(
                id=WorkflowUUID.new(workflow.id),
                title=workflow.title,
                description=workflow.description,
                status=workflow.status,
                version=workflow.version,
                alias=workflow.alias,
                entrypoint=workflow.entrypoint,
                draft_revision=compute_workflow_edit_revision(draft_document),
                draft_document=draft_document,
            )
            if include_definition_yaml:
                inline = await _build_inline_workflow_response(
                    role=role,
                    service=svc,
                    workflow=workflow,
                    workflow_id=workflow_id,
                    draft=True,
                )
                payload = payload.model_copy(
                    update=inline.model_dump(exclude_none=True)
                )
            return payload
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get workflow", error=str(e))
        raise ToolError(f"Failed to get workflow: {e}") from None


def _action_index_entries(
    document: WorkflowEditDocument,
) -> list[WorkflowActionIndexEntry]:
    """Map each action in ``definition.actions`` to its array index."""
    return [
        WorkflowActionIndexEntry(index=index, ref=action.ref)
        for index, action in enumerate(document.definition.actions)
    ]


async def _load_workflow_edit_document(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> tuple[WorkflowUUID, WorkflowEditDocument]:
    """Load the same draft document ``get_workflow`` returns, without metadata."""
    wf_id = WorkflowUUID.new(workflow_id)
    _, role = await _resolve_workspace_role(workspace_id)
    async with WorkflowsManagementService.with_session(role=role) as svc:
        workflow = await svc.get_workflow(wf_id)
        if not workflow:
            raise ToolError(f"Workflow {wf_id} not found")
        return wf_id, build_workflow_edit_document(workflow)


@mcp.tool()
async def list_workflow_actions(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowActionListResponse:
    """List the actions in a draft workflow as a compact index-and-ref table.

    Use this instead of `get_workflow` when you only need to know which actions
    exist, their order, their `depends_on` wiring, or the current array index
    of a ref for `edit_workflow`. It returns one small row per action and no
    `args`, so it stays cheap on large workflows. Follow up with
    `get_workflow_action` to read one action in full, or `get_workflow` when
    you need the whole `draft_document`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID (short or full format).

    Returns JSON with `draft_revision` (usable as `base_revision` for
    `edit_workflow`), the definition `entrypoint`, and `actions`, each with
    `index`, `ref`, `action`, `depends_on`, `has_run_if`, `has_for_each`,
    `environment`, and `locked_execution_id`, in the order they appear in `draft_document.definition.actions`.
    """

    try:
        wf_id, document = await _load_workflow_edit_document(workspace_id, workflow_id)
        locks = {
            ref: action.locked_execution_id
            for ref, action in (
                await _draft_actions_by_ref(workspace_id, wf_id)
            ).items()
            if action.locked_execution_id
        }
        return WorkflowActionListResponse(
            workflow_id=str(wf_id),
            draft_revision=compute_workflow_edit_revision(document),
            entrypoint=document.definition.entrypoint,
            actions=[
                WorkflowActionSummary(
                    index=index,
                    ref=action.ref,
                    action=action.action,
                    depends_on=list(action.depends_on),
                    has_run_if=action.run_if is not None,
                    has_for_each=action.for_each is not None,
                    environment=action.environment,
                    locked_execution_id=locks.get(action.ref),
                )
                for index, action in enumerate(document.definition.actions)
            ],
        )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow actions", error=str(e))
        raise ToolError(f"Failed to list workflow actions: {e}") from None


@mcp.tool()
async def get_workflow_graph(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowGraphResponse:
    """Get a draft workflow's control flow as a compact Mermaid flowchart.

    Call this before adding or editing any `run_if`, `depends_on`, or
    `join_strategy`. Each node shows the action ref, action type, `for_each`,
    `join: any`, and its `run_if`; error-path edges are dotted. No `args` are
    returned.

    Use `gated_by` to see which upstream conditions already guard an action:
    a skipped ancestor skips everything below it on the success path, so do
    not restate those conditions in a downstream `run_if`. `join: any` means
    any: it runs once one parent succeeds, even if another parent was skipped,
    so its `gated_by` keeps only conditions on every path into it.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID (short or full format).

    Returns JSON with `draft_revision`, `mermaid` (a `flowchart TD` diagram),
    and `actions`, each with `ref`, `depends_on`, `run_if`, `join_strategy`,
    and `gated_by`.
    """

    try:
        wf_id, document = await _load_workflow_edit_document(workspace_id, workflow_id)
        mermaid, graph_actions = build_workflow_graph(document.definition.actions)
        return WorkflowGraphResponse(
            workflow_id=str(wf_id),
            draft_revision=compute_workflow_edit_revision(document),
            mermaid=mermaid,
            actions=graph_actions,
        )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get workflow graph", error=str(e))
        raise ToolError(f"Failed to get workflow graph: {e}") from None


@mcp.tool()
async def get_workflow_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: str,
) -> WorkflowActionDetailResponse:
    """Get one action from a draft workflow by its `ref`.

    Use this instead of `get_workflow` when you need the full definition of a
    single action (its `args`, `run_if`, `for_each`, retry policy, and so on)
    without loading the whole `draft_document`. Pair it with
    `list_workflow_actions` to discover refs. Edit the action afterwards with
    `edit_workflow` using `/definition/actions/@<ref>/...` paths.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID (short or full format).
        ref: The action `ref` (for example `build_alert`).

    Returns JSON with `draft_revision`, the action's current `index` in
    `draft_document.definition.actions`, the full `action` object, and its
    `layout` entry (or null when the action has no layout position).
    """

    try:
        wf_id, document = await _load_workflow_edit_document(workspace_id, workflow_id)
        valid_refs = [action.ref for action in document.definition.actions]
        if ref not in valid_refs:
            raise ToolError(
                f"Action ref {ref!r} not found in workflow {wf_id}. "
                f"Valid refs: {valid_refs}"
            )
        index = valid_refs.index(ref)
        action = document.definition.actions[index]
        layout = next(
            (entry for entry in document.layout.actions if entry.ref == ref),
            None,
        )
        return WorkflowActionDetailResponse(
            workflow_id=str(wf_id),
            draft_revision=compute_workflow_edit_revision(document),
            index=index,
            action=action,
            layout=layout,
        )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get workflow action", error=str(e))
        raise ToolError(f"Failed to get workflow action: {e}") from None


@mcp.tool()
async def edit_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    base_revision: str,
    patch_ops: list[JsonPatchOperation],
    validate_only: bool = False,
) -> WorkflowEditResponse:
    """Edit a draft workflow using RFC 6902 JSON Patch.

    Prefer this tool over `update_workflow` for focused edits to an existing
    workflow. If the latest `draft_document` and `draft_revision` are already in
    the context window, reuse them and build the smallest patch that changes the
    intended fields. Call `get_workflow` only when the latest draft is missing,
    stale, or a revision conflict says the draft changed.

    Patch paths are rooted at `draft_document`, so action edits use
    `/definition/actions/...`, not `/actions/...`.

    Address actions by ref, not index: `/definition/actions/@<ref>` (with any
    suffix, e.g. `/definition/actions/@build_alert/args/url`) and
    `/layout/actions/@<ref>` resolve to the action's current index when each
    op runs, so you never need to `test` an index first or track how earlier
    ops shifted the array. `add` to `/definition/actions/@<ref>` appends a new
    action when the ref does not exist yet (the value's `ref` must match);
    `remove` on `/definition/actions/@<ref>` deletes that action. An unknown
    ref fails the whole patch and names the known refs. Numeric paths
    (`/definition/actions/N/...`) still work with RFC 6902 array rules (`/-`
    appends, indexes shift after array edits), but the server re-sorts
    actions by ref on save, so prefer `@<ref>`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        base_revision: `draft_revision` the patch is built against. Every
            successful write returns a new `draft_revision`; use it as the next
            `base_revision`, or refetch with `get_workflow`.
        patch_ops: RFC 6902 operations applied sequentially.
        validate_only: For nontrivial patches, call once with `true`, then
            repeat the same patch with `false` and the same `base_revision`.

    Use `update_workflow` without `definition_yaml` for metadata-only updates.
    Use inline YAML on `create_workflow`/`update_workflow` only for creation or
    intentional bulk replacement.

    Example request:

    ```json
    {
      "base_revision": "<draft_revision from get_workflow>",
      "validate_only": true,
      "patch_ops": [
        {
          "op": "replace",
          "path": "/definition/actions/@run_script/args/script",
          "value": "def main(): return {'ok': True}"
        },
        {
          "op": "add",
          "path": "/definition/actions/@notify_owner",
          "value": {
            "ref": "notify_owner",
            "action": "core.http_request",
            "description": "Notify the event owner",
            "depends_on": ["parse_event"],
            "args": {
              "method": "POST",
              "url": "https://api.example.com/notify",
              "payload": {"owner": "${{ ACTIONS.parse_event.result.owner }}"}
            }
          }
        }
      ]
    }
    ```

    The server re-runs auto-layout whenever a patch adds actions or changes
    any `depends_on`, so do not patch `/layout` alongside graph edits. A
    patch that only touches `/layout` is applied as given.

    Returns JSON with the workflow id, the new `draft_revision`, and `actions`
    (`[{index, ref}]`) as stored after the patch and the server's re-sort, so
    numeric paths in a follow-up patch can be built without refetching.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        # The same scope as `PATCH /workflows/{id}/draft`. The edit document is
        # written directly, not through a scoped service method, and it holds
        # the definition, schedules and case trigger.
        check_scopes(role, "workflow:update")
        wf_id = WorkflowUUID.new(workflow_id)
        request = parse_workflow_edit_request(
            base_revision=base_revision,
            patch_ops=patch_ops,
            validate_only=validate_only,
        )

        async with WorkflowsManagementService.with_session(role=role) as svc:
            await _ensure_workflow_unmanaged(svc.session, workspace_id, wf_id)
            workflow = await svc.get_workflow(wf_id, for_update=True)
            if workflow is None:
                raise ToolError(f"Workflow {workflow_id} not found")

            draft_document = build_workflow_edit_document(workflow)
            current_revision = compute_workflow_edit_revision(draft_document)
            if request.base_revision != current_revision:
                raise ToolError(
                    {
                        "type": "conflict",
                        "status": "conflict",
                        "message": "Draft revision mismatch",
                        "current_revision": current_revision,
                    }
                )

            patched_payload = apply_json_patch_operations(
                document=workflow_edit_document_payload(draft_document),
                patch_ops=request.patch_ops,
            )
            updated_document = _relayout_edit_document_if_graph_changed(
                draft_document,
                validate_workflow_patch_payload(patched_payload),
            )
            changed_sections = workflow_edit_document_changed_sections(
                draft_document,
                updated_document,
            )
            await validate_workflow_edit_document(
                updated_document,
                workflow_id=wf_id,
                existing_layout_action_refs={
                    action_layout.ref for action_layout in draft_document.layout.actions
                },
                validate_definition="definition" in changed_sections,
                changed_sections=changed_sections,
                session=svc.session,
                role=role,
            )

            if request.validate_only:
                return WorkflowEditResponse(
                    message=f"Workflow {workflow_id} patch is valid",
                    workflow_id=str(workflow.id),
                    valid=True,
                    validate_only=True,
                    draft_revision=compute_workflow_edit_revision(
                        normalize_workflow_edit_document_for_persisted_revision(
                            updated_document
                        )
                    ),
                    # Persisting re-sorts actions by ref; report that order.
                    actions=_action_index_entries(
                        canonicalize_workflow_edit_document(updated_document)
                    ),
                )

            await persist_workflow_edit_document(
                role=role,
                service=svc,
                workflow=workflow,
                original_document=draft_document,
                updated_document=updated_document,
                changed_sections=changed_sections,
            )
            await svc.session.refresh(
                workflow,
                ["actions", "schedules", "case_trigger"],
            )
            refreshed_document = build_workflow_edit_document(workflow)
            return WorkflowEditResponse(
                message=f"Workflow {workflow_id} updated successfully",
                workflow_id=str(workflow.id),
                draft_revision=compute_workflow_edit_revision(refreshed_document),
                actions=_action_index_entries(refreshed_document),
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to edit workflow", error=str(e))
        raise ToolError(f"Failed to edit workflow: {e}") from None


@mcp.tool()
async def update_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    title: str | None = None,
    description: str | None = None,
    status: str | None = None,
    alias: str | None = None,
    error_handler: str | None = None,
    definition_yaml: str | None = None,
    update_mode: Literal["replace", "patch"] = "patch",
) -> WorkflowUpdateResponse:
    """Update workflow metadata and optional inline YAML.

    This tool does not accept `patch_ops`. Use `edit_workflow` for RFC 6902
    draft patches with a `base_revision`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        title: New title (3-100 characters, optional).
        description: New description (optional).
        status: New status - "online" or "offline" (optional).
        alias: New alias for the workflow (optional).
        error_handler: Error handler workflow alias (optional).
        definition_yaml: Optional inline workflow YAML up to the MCP input limit.
        update_mode: "patch" to update provided YAML sections, or "replace" to
            replace provided YAML state sections.

    When `definition` adds actions or changes any `depends_on`, the canvas is
    auto-formatted and any supplied `layout` positions are ignored. Otherwise a
    supplied `layout` is applied, and without one current positions are kept.

    Returns a confirmation message.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        update_kwargs: dict[str, Any] = {}
        if title is not None:
            update_kwargs["title"] = title
        if description is not None:
            update_kwargs["description"] = description
        if status is not None:
            update_kwargs["status"] = status
        if alias is not None:
            update_kwargs["alias"] = alias
        if error_handler is not None:
            update_kwargs["error_handler"] = error_handler
        if update_mode not in {"replace", "patch"}:
            raise ToolError("update_mode must be 'replace' or 'patch'")
        if definition_yaml is not None:
            _ensure_inline_workflow_yaml_size(definition_yaml)
        update_params = WorkflowUpdate(**update_kwargs)
        yaml_payload = (
            _parse_workflow_yaml_payload(definition_yaml)
            if definition_yaml is not None
            else None
        )
        async with WorkflowsManagementService.with_session(role=role) as svc:
            await _ensure_workflow_unmanaged(svc.session, workspace_id, workflow_id)
            workflow = await svc.get_workflow(workflow_id, for_update=True)
            if workflow is None:
                raise ToolError(f"Workflow {workflow_id} not found")
            await _apply_workflow_yaml_update(
                role=role,
                service=svc,
                workflow=workflow,
                workflow_id=workflow_id,
                update_params=update_params,
                yaml_payload=yaml_payload,
                definition_yaml=definition_yaml,
                update_mode=update_mode,
            )
            mode = update_mode if definition_yaml is not None else "metadata"

            return WorkflowUpdateResponse(
                message=f"Workflow {workflow_id} updated successfully",
                mode=mode,
            )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except (ValueError, TracecatValidationError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workflow", error=str(e))
        raise ToolError(f"Failed to update workflow: {e}") from None


@mcp.tool()
async def list_workflows(
    workspace_id: uuid.UUID,
    status: str | None = None,
    limit: int = 50,
    search: str | None = None,
    cursor: str | None = None,
) -> MCPPaginatedResponse[WorkflowSummaryResponse]:
    """List workflows in a workspace."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=50, max_limit=200)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            page = await svc.list_workflows(
                CursorPaginationParams(limit=limit, cursor=cursor),
                status=status,
                search=search,
            )
            return MCPPaginatedResponse[WorkflowSummaryResponse](
                items=[
                    WorkflowSummaryResponse(
                        id=WorkflowUUID.new(workflow.id),
                        title=workflow.title,
                        description=workflow.description,
                        status=workflow.status,
                        version=workflow.version,
                        alias=workflow.alias,
                        latest_definition_version=(
                            latest_defn.version if latest_defn else None
                        ),
                    )
                    for workflow, latest_defn, _trigger_summary in page.items
                ],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflows", error=str(e))
        raise ToolError(f"Failed to list workflows: {e}") from None


@mcp.tool()
async def list_workflow_tree(
    workspace_id: uuid.UUID,
    path: str = "/",
    depth: int = 1,
    include_workflows: bool = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> WorkflowTreeResponse:
    """List workflow folders and workflows under a path.

    Args:
        workspace_id: The workspace ID.
        path: Folder path to list from. Use "/" for the workspace root.
        depth: Number of folder levels to traverse. Use 1 for direct children
            only. Use 0 for unlimited depth.
        include_workflows: Whether to include workflows alongside folders.

    Returns JSON with the normalized root path and a flat list of items.
    """

    try:
        if depth < 0:
            raise ToolError("depth must be >= 0")

        _, role = await _resolve_workspace_role(workspace_id)
        root_path = _normalize_folder_path_arg(path)

        def build_item(
            payload: dict[str, Any], folder_path: str, item_depth: int
        ) -> WorkflowTreeItem | None:
            if payload["type"] == "folder":
                return WorkflowTreeFolderItem(
                    type="folder",
                    path=payload["path"],
                    name=payload["name"],
                    depth=item_depth,
                )
            if not include_workflows:
                return None
            return WorkflowTreeWorkflowItem(
                type="workflow",
                workflow_id=WorkflowUUID.new(payload["id"]).short(),
                title=payload["title"],
                alias=payload["alias"],
                status=payload["status"],
                tags=payload.get("tags") or [],
                folder_path=folder_path,
                depth=item_depth,
            )

        async with WorkflowFolderService.with_session(role=role) as svc:
            page = await _list_folder_tree_page(
                tool_name="list_workflow_tree",
                list_directory=lambda p: svc.get_directory_items(p, order_by="desc"),
                build_item=build_item,
                root_path=root_path,
                depth=depth,
                limit=limit,
                cursor=cursor,
                filters={
                    "path": root_path,
                    "depth": depth,
                    "include_workflows": include_workflows,
                },
            )
        return WorkflowTreeResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            root_path=root_path,
            depth="unlimited" if depth == 0 else depth,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow tree", error=str(e))
        raise ToolError(f"Failed to list workflow tree: {e}") from None


@mcp.tool()
async def create_workflow_folder(
    workspace_id: uuid.UUID,
    path: str,
    parents: bool = False,
) -> WorkflowFolderCreatedResponse:
    """Create a workflow folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path to create, e.g. "/security/detections/".
        parents: When true, create missing parent folders as needed.

    Returns JSON describing the resulting folder and any created paths.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        parts = [part for part in normalized_path.strip("/").split("/") if part]

        async with WorkflowFolderService.with_session(role=role) as svc:
            if not parents:
                parent_parts = parts[:-1]
                parent_path = f"/{'/'.join(parent_parts)}/" if parent_parts else "/"
                if existing := await svc.get_folder_by_path(normalized_path):
                    folder = existing
                    created_paths = []
                else:
                    folder = await svc.create_folder(
                        name=parts[-1], parent_path=parent_path
                    )
                    created_paths = [normalized_path]
            else:
                current_path = "/"
                created_paths: list[str] = []
                folder = None
                for part in parts:
                    next_path = (
                        f"{current_path}{part}/" if current_path != "/" else f"/{part}/"
                    )
                    if existing := await svc.get_folder_by_path(next_path):
                        folder = existing
                    else:
                        folder = await svc.create_folder(
                            name=part,
                            parent_path=current_path,
                        )
                        created_paths.append(next_path)
                    current_path = next_path

                if folder is None:
                    raise ToolError(f"Failed to create folder {normalized_path}")

            return WorkflowFolderCreatedResponse(
                path=normalized_path,
                folder_id=folder.id,
                created_paths=created_paths,
                already_existed=not created_paths,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create workflow folder", error=str(e))
        raise ToolError(f"Failed to create workflow folder: {e}") from None


@mcp.tool()
async def rename_workflow_folder(
    workspace_id: uuid.UUID,
    path: str,
    new_name: str,
) -> FolderOperationResponse:
    """Rename a workflow folder by absolute path.

    The folder keeps its position; its path and every descendant path change.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        new_name: New folder name. Must not contain "/".

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            renamed = await svc.rename_folder(folder.id, new_name)
            return FolderOperationResponse(
                folder_id=renamed.id,
                path=renamed.path,
                message=f"Workflow folder {normalized_path} renamed to {renamed.path}",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rename workflow folder", error=str(e))
        raise ToolError(f"Failed to rename workflow folder: {e}") from None


@mcp.tool()
async def move_workflow_folder(
    workspace_id: uuid.UUID,
    path: str,
    destination_parent_path: str = "/",
) -> FolderOperationResponse:
    """Move a workflow folder under a new parent path.

    The folder's subfolders and workflows move with it.

    Args:
        workspace_id: The workspace ID.
        path: Absolute path of the folder to move, e.g. "/security/triage/".
        destination_parent_path: Absolute path of the new parent folder, or "/"
            for the workspace root.

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        normalized_parent_path = _normalize_folder_path_arg(destination_parent_path)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")

            new_parent_id = None
            if normalized_parent_path != "/":
                parent_folder = await svc.get_folder_by_path(normalized_parent_path)
                if parent_folder is None:
                    raise ToolError(f"Folder {normalized_parent_path} not found")
                new_parent_id = parent_folder.id

            moved = await svc.move_folder(folder.id, new_parent_id)
            return FolderOperationResponse(
                folder_id=moved.id,
                path=moved.path,
                message=(
                    f"Workflow folder {normalized_path} moved under "
                    f"{normalized_parent_path}"
                ),
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move workflow folder", error=str(e))
        raise ToolError(f"Failed to move workflow folder: {e}") from None


@mcp.tool()
async def delete_workflow_folder(
    workspace_id: uuid.UUID,
    path: str,
    recursive: bool = False,
) -> FolderDeleteResponse:
    """Delete a workflow folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        recursive: When false, the folder must be empty. When true, subfolders
            are deleted and their workflows move to the workspace root.
            Workflows are never deleted.

    Returns JSON with the deleted folder's ID and path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            folder_id = folder.id
            await svc.delete_folder(folder_id, recursive=recursive)
            return FolderDeleteResponse(
                folder_id=folder_id,
                path=normalized_path,
                recursive=recursive,
                message=f"Workflow folder {normalized_path} deleted",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete workflow folder", error=str(e))
        raise ToolError(f"Failed to delete workflow folder: {e}") from None


@mcp.tool()
async def move_workflows(
    workspace_id: uuid.UUID,
    workflow_ids: list[str],
    destination_path: str = "/",
    dry_run: bool = False,
) -> WorkflowMoveResponse:
    """Move workflows into or out of a folder.

    This tool is best-effort and non-atomic. If one workflow fails to move,
    the remaining workflow moves still proceed.

    Args:
        workspace_id: The workspace ID.
        workflow_ids: Workflow IDs in short or full format.
        destination_path: Destination folder path, or "/" for root.
        dry_run: When true, validate and report the move without mutating state.

    Returns JSON with moved workflows and per-workflow errors.
    """

    try:
        if not workflow_ids:
            raise ToolError("workflow_ids must not be empty")

        _, role = await _resolve_workspace_role(workspace_id)
        normalized_destination = _normalize_folder_path_arg(destination_path)

        async with WorkflowFolderService.with_session(role=role) as folder_svc:
            folder = None
            if normalized_destination != "/":
                folder = await folder_svc.get_folder_by_path(normalized_destination)
                if folder is None:
                    raise ToolError(f"Folder {normalized_destination} not found")

            errors: list[WorkflowMoveError] = []
            requested_uuids: list[tuple[str, WorkflowUUID]] = []
            for raw_workflow_id in workflow_ids:
                try:
                    requested_uuids.append(
                        (raw_workflow_id, WorkflowUUID.new(raw_workflow_id))
                    )
                except ValueError as e:
                    errors.append(
                        WorkflowMoveError(workflow_id=raw_workflow_id, error=str(e))
                    )

            workflow_titles = await folder_svc.get_workflow_titles(
                {workflow_uuid for _, workflow_uuid in requested_uuids}
            )
            managed_ids = await folder_svc.get_managed_workflow_ids(
                workflow_titles.keys()
            )
            validated: list[WorkflowMoveItem] = []
            for raw_workflow_id, workflow_uuid in requested_uuids:
                if (title := workflow_titles.get(workflow_uuid)) is None:
                    error = f"Workflow {raw_workflow_id} not found"
                elif workflow_uuid in managed_ids:
                    error = LOCKED_MESSAGE
                else:
                    validated.append(
                        WorkflowMoveItem(workflow_id=workflow_uuid, title=title)
                    )
                    continue
                errors.append(
                    WorkflowMoveError(workflow_id=raw_workflow_id, error=error)
                )

            if dry_run:
                return WorkflowMoveResponse(
                    destination_path=normalized_destination,
                    requested_count=len(workflow_ids),
                    movable_count=len(validated),
                    movable_workflows=validated,
                    errors=errors,
                )

            moved: list[WorkflowMoveItem] = []
            for workflow_info in validated:
                try:
                    workflow_uuid = WorkflowUUID.new(workflow_info.workflow_id)
                    await folder_svc.move_workflow(workflow_uuid, folder)
                    moved.append(workflow_info)
                except Exception as e:
                    await folder_svc.session.rollback()
                    if folder is not None:
                        # Rollback expires the destination; reload it for later moves.
                        folder = await folder_svc.get_folder_by_path(
                            normalized_destination
                        )
                        if folder is None:
                            raise ToolError(
                                f"Folder {normalized_destination} not found"
                            ) from None
                    errors.append(
                        WorkflowMoveError(
                            workflow_id=workflow_info.workflow_id,
                            error=str(e),
                        )
                    )

            return WorkflowMoveResponse(
                destination_path=normalized_destination,
                requested_count=len(workflow_ids),
                moved_count=len(moved),
                moved_workflows=moved,
                errors=errors,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move workflows", error=str(e))
        raise ToolError(f"Failed to move workflows: {e}") from None


@mcp.tool()
async def list_actions(
    workspace_id: uuid.UUID,
    query: str | None = None,
    namespace: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> MCPPaginatedResponse[ActionDiscoveryResponse]:
    """Search or browse available actions and return compact context metadata.

    Supports three usage modes:
    - **Search**: provide a literal substring `query` to search by name/description
      across all `namespaces`; this is not a multi-word keyword search.
      Example: list_actions(workspace_id, query="message")
    - **Browse by `namespace`**: provide `namespace` without `query` to list all actions
      in a `namespace`. Example: list_actions(workspace_id, namespace="core")
    - **Browse all**: omit both to list all available actions.

    Common `namespaces`: `core`, `tools`, `ai`.
    Exact namespace/name matches appear before prefix and description matches.
    A missing first-page match does not mean the action is absent: continue with
    `next_cursor` while `has_more` is true.

    Args:
        workspace_id: The workspace ID (from list_workspaces).
        query: Optional search string to match against action names and descriptions.
        namespace: Optional namespace prefix filter (e.g. "core").
        limit: Maximum number of results (1-200, default 50).
        cursor: Pass `next_cursor` to continue when `has_more` is true. Keep
            the same query, namespace, and limit across pages.

    Returns a paginated `items` array of objects with fields:
    - action_name: Fully qualified name (e.g. "core.http_request")
    - description: One-line description of the action
    - configured: Whether required secrets are present in the workspace
    - missing_requirements: List of missing secret names/keys (if any)
    - optional_secrets: Credentials you *may* supply (e.g. mtls/ca_cert for
      mTLS targets) but are not required to run the action. Their absence never
      makes an action unconfigured.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=50, max_limit=200)
        workspace_inventory = await load_secret_inventory(role)
        oauth_inventory = await load_oauth_inventory(role)
        async with RegistryActionsService.with_session(role=role) as svc:
            page = await list_action_entry_page(
                svc, query=query, namespace=namespace, limit=limit, cursor=cursor
            )
            items: list[ActionDiscoveryResponse] = []
            for entry, _ in page.entries:
                action_name = f"{entry.namespace}.{entry.name}"
                indexed = await svc.get_action_from_index(action_name)
                if indexed is None:
                    continue
                secrets = svc.aggregate_secrets_from_manifest(
                    indexed.manifest, action_name
                )
                requirements = secrets_to_requirements(secrets)
                configured, missing = evaluate_configuration(
                    requirements, workspace_inventory, oauth_inventory
                )
                items.append(
                    ActionDiscoveryResponse(
                        action_name=action_name,
                        description=entry.description,
                        configured=configured,
                        missing_requirements=missing,
                        optional_secrets=optional_secret_names(requirements),
                    )
                )
            return MCPPaginatedResponse(
                items=items,
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list actions", error=str(e))
        raise ToolError(f"Failed to list actions: {e}") from None


@mcp.tool()
async def sync_custom_registry(
    org_id: uuid.UUID | None = None,
    target_commit_sha: str | None = None,
) -> CustomRegistrySyncResponse:
    """Sync the organization's custom action registry from its remote git repository.

    Pulls the latest code from the custom registry repo registered in the
    caller's organization, builds a versioned tarball, and makes the synced
    actions available to agents and workflows. Use this after pushing changes
    to the custom integrations repo, or to roll forward/back to a specific
    commit. Existing published workflows must be republished to
    pick up newly synced action versions.

    Args:
        org_id: Organization ID to sync. Required when the connection covers
            more than one organization; use the org_id values returned by
            list_workspaces. May be omitted for single-org connections.
        target_commit_sha: 40-character commit SHA to sync to. Defaults to
            the remote's HEAD when omitted.

    Returns JSON with `success`, `synced_at`, and a `results` array containing
    the per-repository `repository_id`, `origin`, `version`, `commit_sha`,
    `actions_count`, `forced`, and `error` (if the sync failed).
    """
    try:
        role = await _resolve_org_role(org_id)
        _role_organization_id(role)
        synced_at = datetime.now(UTC)

        async with get_async_session_context_manager() as session:
            repos_service = RegistryReposService(session, role)
            # Tracecat's data model allows at most one custom registry per
            # org today: either a remote git repo (`git+ssh://...`) or, in
            # local-dev deployments, a `local` repo. The MCP tool targets the
            # remote one. Both built-in origins (platform default, local) are
            # excluded so a deployment running both still resolves to a
            # single custom repo. Revisit if multiple custom repos per org
            # are ever supported.
            repositories = [
                repo
                for repo in await repos_service.list_repositories()
                if repo.origin
                not in (DEFAULT_REGISTRY_ORIGIN, DEFAULT_LOCAL_REGISTRY_ORIGIN)
            ]
            if not repositories:
                raise ToolError("No custom registry repository found")
            if len(repositories) > 1:
                raise ToolError("Expected exactly one custom registry repository")

            repo = repositories[0]
            try:
                response = await repos_service.sync_repository(
                    repo,
                    RegistryRepositorySync(
                        target_commit_sha=target_commit_sha,
                    ),
                )
            except ScopeDeniedError:
                raise
            except (
                RegistryActionValidationError,
                RegistryError,
                TracecatCredentialsNotFoundError,
                TracecatValidationError,
                ValueError,
            ) as exc:
                return CustomRegistrySyncResponse(
                    success=False,
                    synced_at=synced_at,
                    results=[
                        CustomRegistrySyncResult(
                            success=False,
                            synced_at=synced_at,
                            repository_id=repo.id,
                            origin=repo.origin,
                            forced=False,
                            error=str(exc),
                        )
                    ],
                )

            return CustomRegistrySyncResponse(
                success=response.success,
                synced_at=synced_at,
                results=[
                    CustomRegistrySyncResult(
                        success=response.success,
                        synced_at=synced_at,
                        repository_id=response.repository_id,
                        origin=response.origin,
                        version=response.version,
                        commit_sha=response.commit_sha,
                        actions_count=response.actions_count,
                        forced=response.forced,
                    )
                ],
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to sync custom registry", error=str(e))
        raise ToolError(f"Failed to sync custom registry: {e}") from None


@mcp.tool()
async def get_action_context(
    workspace_id: uuid.UUID, action_name: str
) -> ActionContextResponse:
    """Get full schema and configuration context for a single action.

    Use this after discovering an action via `list_actions` to get the complete
    parameter schema needed to write the `args:` block in a workflow definition.

    Example action names: "core.http_request", "core.script.run_python",
    "core.transform.reshape".

    For grouped counts and metrics in workflows, use
    `core.cases.aggregate_cases` for cases or `core.table.aggregate_rows` for
    table rows. Pass either action name to this tool to get its input schema.

    Args:
        workspace_id: The workspace ID (from list_workspaces).
        action_name: Fully qualified action name (e.g. "core.http_request").

    Returns JSON with fields:
    - action_name: The action name
    - description: What the action does
    - parameters_json_schema: JSON Schema for the action's args (map these to the
      YAML `args:` block in a workflow action definition)
    - required_secrets: List of requirements the action needs. Workspace secrets
      are {type: "secret", name, required_keys, optional_keys}; OAuth-backed
      integrations are {type: "oauth", name, provider_id, grant_type}.
    - configured: Whether all required secrets and OAuth integrations are present
    - missing_requirements: List of missing secrets/keys or OAuth integrations
    - optional_secrets: Credentials you *may* supply (e.g. mtls/ca_cert for mTLS
      targets) but are not required to run the action; their absence never makes
      an action unconfigured.
    - examples: Example args payload based on the schema
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        workspace_inventory = await load_secret_inventory(role)
        oauth_inventory = await load_oauth_inventory(role)
        async with RegistryActionsService.with_session(role=role) as svc:
            indexed = await svc.get_action_from_index(action_name)
            if indexed is None:
                raise ToolError(f"Action {action_name} not found")
            tool = await create_tool_from_registry(action_name, indexed)
            secrets = svc.aggregate_secrets_from_manifest(indexed.manifest, action_name)
            requirements = secrets_to_requirements(secrets)
            configured, missing = evaluate_configuration(
                requirements, workspace_inventory, oauth_inventory
            )
            schema = tool.parameters_json_schema
            return ActionContextResponse(
                action_name=action_name,
                description=tool.description,
                parameters_json_schema=schema,
                required_secrets=requirements,
                configured=configured,
                missing_requirements=missing,
                optional_secrets=optional_secret_names(requirements),
                examples=[build_example_from_schema(schema)],
            )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get action context", error=str(e))
        raise ToolError(f"Failed to get action context: {e}") from None


@mcp.tool()
async def get_workflow_authoring_context(
    workspace_id: uuid.UUID,
    actions: ActionNamesPayload | None = None,
    query: str | None = None,
) -> WorkflowAuthoringContextResponse:
    """Get compact workflow authoring context for selected actions.

    Returns everything needed to write a workflow definition: action schemas,
    available secrets, and workspace variables. Use this before calling
    `create_workflow` or `update_workflow`.

    Two input modes (provide one or neither):
    - **By name**: pass `actions` with an `action_names` list.
    - **By search**: pass `query` to search for actions by name/description

    Args:
        workspace_id: The workspace ID (from list_workspaces).
        actions: Object containing fully qualified action names.
        query: Search string to find actions by name or description.

    Returns JSON with sections:
    - actions: Array of action contexts (schema, secrets, examples for each action)
    - variable_hints: Available workspace variables ({name, keys, environment})
    - secret_hints: Available workspace secrets ({name, keys, environment})
    - notes: Additional context about the response
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        action_names = list(actions.action_names) if actions is not None else []

        workspace_inventory = await load_secret_inventory(role)
        oauth_inventory = await load_oauth_inventory(role)
        action_contexts: list[ActionContextResponse] = []
        async with RegistryActionsService.with_session(role=role) as registry_svc:
            if not action_names and query:
                entries = await registry_svc.search_actions_from_index(query, limit=20)
                action_names = [
                    f"{entry.namespace}.{entry.name}" for entry, _ in entries
                ]
            for action_name in action_names:
                indexed = await registry_svc.get_action_from_index(action_name)
                if indexed is None:
                    continue
                tool = await create_tool_from_registry(action_name, indexed)
                requirements = secrets_to_requirements(
                    registry_svc.aggregate_secrets_from_manifest(
                        indexed.manifest, action_name
                    )
                )
                configured, missing = evaluate_configuration(
                    requirements, workspace_inventory, oauth_inventory
                )
                action_contexts.append(
                    ActionContextResponse(
                        action_name=action_name,
                        description=tool.description,
                        parameters_json_schema=tool.parameters_json_schema,
                        required_secrets=requirements,
                        configured=configured,
                        missing_requirements=missing,
                        optional_secrets=optional_secret_names(requirements),
                        examples=[
                            build_example_from_schema(tool.parameters_json_schema)
                        ],
                    )
                )

        variable_hints = await build_variable_hints(role=role)
        secret_hints = await build_secret_hints(role=role)
        enabled_models = await build_enabled_models(role=role)

        truncated_sections, truncation = _truncate_named_sections(
            {
                "actions": action_contexts,
                "variable_hints": variable_hints,
                "secret_hints": secret_hints,
                "enabled_models": enabled_models,
            },
            limit=_MCP_EMBEDDED_COLLECTION_LIMIT,
        )

        return WorkflowAuthoringContextResponse(
            actions=truncated_sections["actions"],
            variable_hints=truncated_sections["variable_hints"],
            secret_hints=truncated_sections["secret_hints"],
            enabled_models=truncated_sections["enabled_models"],
            notes=[
                "configured means required secret names and keys exist in the "
                "default environment, and any required OAuth integrations are "
                "configured for the workspace",
                "enabled_models lists the models available in this workspace; "
                "when configuring an AI action (ai.action, ai.agent) or agent "
                "preset, select a catalog_id from this list instead of guessing "
                "a model name",
            ],
            truncation=truncation,
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to build workflow authoring context", error=str(e))
        raise ToolError(f"Failed to build workflow authoring context: {e}") from None


@mcp.tool()
async def validate_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> ValidationResponse:
    """Validate a workflow's draft state.

    Checks that the workflow DSL is structurally sound and that arguments are valid.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.

    Returns JSON with valid (bool) and any errors.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            workflow = await svc.get_workflow(workflow_id)
            if not workflow:
                raise ToolError(f"Workflow {workflow_id} not found")

            # Tier 1: Build DSL
            errors: list[dict[str, Any]] = []
            dsl: DSLInput | None = None
            try:
                dsl = await svc.build_dsl_from_workflow(workflow)
            except TracecatValidationError as e:
                errors.append({"type": "dsl", "message": str(e)})
            except ValidationError as e:
                errors.append({"type": "dsl", "message": str(e)})

            if errors or dsl is None:
                return ValidationResponse(valid=False, errors=errors)

            # Tier 2: Semantic validation
            val_results = await validate_dsl(session=svc.session, dsl=dsl, role=role)
            if val_results:
                for vr in val_results:
                    errors.append(dict(_validation_result_payload(vr)))
                return ValidationResponse(valid=False, errors=errors)

            return ValidationResponse(valid=True, errors=[])
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to validate workflow", error=msg)
        return ValidationResponse(
            valid=False,
            errors=[
                {
                    "type": "internal",
                    "message": "An internal error occurred during validation. Check server logs for details.",
                }
            ],
        )


@mcp.tool()
async def prepare_template_file_upload(
    workspace_id: uuid.UUID,
    relative_path: str,
    ctx: Context | None = None,
) -> TemplateUploadPreparedResponse:
    """Prepare a staged template YAML upload for remote `/mcp` clients."""

    try:
        _require_remote_mcp_context(ctx, tool_name="prepare_template_file_upload")
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_relative_path = _normalize_workflow_file_relative_path(relative_path)
        artifact_id = uuid.uuid4()
        expires_at = _workflow_file_artifact_expires_at()
        artifact = TemplateFileArtifact(
            artifact_id=artifact_id,
            organization_id=_role_organization_id(role),
            workspace_id=_role_workspace_id(role),
            user_id=_role_user_id(role),
            client_id=_current_mcp_client_id(),
            session_id=_get_context_session_id(ctx),
            relative_path=normalized_relative_path,
            blob_key=(
                f"{_role_workspace_id(role)}/mcp/template-files/"
                f"{_get_context_session_id(ctx)}/{artifact_id}/"
                f"{PurePosixPath(normalized_relative_path).name}"
            ),
            expires_at=expires_at,
        )
        await _store_template_file_artifact(artifact)
        upload_url = await blob.generate_presigned_upload_url(
            key=artifact.blob_key,
            bucket=_template_file_bucket(),
            expiry=_mcp_file_transfer_ttl_seconds(),
            content_type="application/yaml",
        )
        return TemplateUploadPreparedResponse(
            artifact_id=artifact.artifact_id,
            upload_url=upload_url,
            expires_at=artifact.expires_at.isoformat(),
            relative_path=artifact.relative_path,
        )
    except ToolError:
        raise
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        logger.error("Failed to prepare template file upload", error=str(exc))
        raise ToolError(f"Failed to prepare template file upload: {exc}") from None


@mcp.tool()
async def validate_template_action(
    workspace_id: uuid.UUID,
    artifact_id: uuid.UUID,
    check_db: bool = False,
    ctx: Context | None = None,
) -> TemplateValidationResponse:
    """Validate a template action YAML file.

    Validates YAML parsing, template schema correctness, step action references,
    argument schemas, and expression references.

    Args:
        workspace_id: The workspace ID.
        artifact_id: Uploaded template artifact id for remote `/mcp` clients.
        check_db: When True, also resolve missing actions from registry DB.
            Defaults to False for local-only validation.

    Returns JSON with valid (bool), action_name (if available), and any errors.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="validate_template_action")
        _, role = await _resolve_workspace_role(workspace_id)
        artifact = await _require_template_file_artifact(
            artifact_id=artifact_id,
            role=role,
            ctx=ctx,
        )
        if not await blob.file_exists(artifact.blob_key, _template_file_bucket()):
            raise ToolError("Uploaded template file was not found in staged storage")
        content = await blob.download_file(artifact.blob_key, _template_file_bucket())
        template_text, sha256 = _parse_uploaded_text_file(
            content,
            label="template file",
        )
        result = await _validate_template_action_text(
            role=role,
            template_text=template_text,
            check_db=check_db,
        )
        await _consume_template_file_artifact(artifact=artifact, sha256=sha256)
        return result
    except ToolError:
        raise
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except BaseException as exc:
        msg = str(exc)
        if isinstance(exc, BaseExceptionGroup):
            msgs = [str(err) for err in exc.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to validate template action", error=msg)
        return TemplateValidationResponse(
            valid=False,
            action_name=None,
            errors=[
                {
                    "type": "internal",
                    "message": "An internal error occurred during validation. Check server logs for details.",
                }
            ],
        )


@mcp.tool()
async def publish_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowPublishResponse:
    """Publish (commit) a workflow, creating a new versioned definition.

    This validates the workflow, freezes registry dependencies, and creates a
    new workflow definition version.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.

    Returns JSON with workflow_id, status, message, version, and any errors.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            try:
                result = await svc.publish_workflow(workflow_id)
            except TracecatNotFoundError as e:
                raise ToolError(str(e)) from e

        if not result.ok:
            return WorkflowPublishResponse(
                workflow_id=workflow_id,
                status="failure",
                message=f"{len(result.errors)} validation error(s)",
                errors=[_validation_result_payload(vr) for vr in result.errors],
            )
        return WorkflowPublishResponse(
            workflow_id=workflow_id,
            status="success",
            message="Workflow published successfully",
            version=result.version,
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to publish workflow", error=msg)
        raise ToolError(f"Failed to publish workflow: {msg}") from None


@mcp.tool()
async def run_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    inputs: dict[str, Any] | None = None,
    use_draft: bool = True,
    version: int | None = None,
) -> WorkflowRunStartedResponse:
    """Run a workflow from its draft state or a published definition.

    By default runs the current draft (unpublished edits) so changes can be
    tested before publishing. Draft runs reuse the result of every locked
    action (see `lock_workflow_action`) instead of running it. Set
    ``use_draft=False`` to run a published version instead; published runs
    ignore locks.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        inputs: Optional trigger inputs object.
        use_draft: When true (default), run the current draft graph without
            publishing. When false, run a published definition (see ``version``).
        version: Published definition version to run. Only applies when
            ``use_draft`` is false; null runs the current published version.
            Ignored when ``use_draft`` is true.

    Returns JSON with workflow_id, execution_id, and a message.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            response = await svc.run_workflow(
                workflow_id,
                inputs=inputs,
                use_draft=use_draft,
                version=version,
            )
        response_workflow_id = WorkflowUUID.new(response["wf_id"])
        return WorkflowRunStartedResponse(
            workflow_id=response_workflow_id,
            execution_id=response["wf_exec_id"],
            message=response["message"],
        )
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(
            json.dumps(
                {
                    "type": "validation_error",
                    "message": str(e),
                    "status": "error",
                    "detail": e.detail,
                },
                default=str,
            )
        ) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to run workflow", error=msg)
        raise ToolError(f"Failed to run workflow: {msg}") from None


async def _draft_actions_by_ref(
    workspace_id: uuid.UUID, wf_id: WorkflowUUID
) -> dict[str, Action]:
    from tracecat.workflow.actions.service import WorkflowActionService

    _, role = await _resolve_workspace_role(workspace_id)
    async with WorkflowActionService.with_session(role=role) as svc:
        return {action.ref: action for action in await svc.list_actions(wf_id)}


def _event_status(event: Any) -> str:
    status = event.status
    return str(getattr(status, "value", status))


@mcp.tool()
async def list_workflow_action_runs(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: str,
    limit: int = 10,
) -> WorkflowActionRunsResponse:
    """List an action's recent runs, to pick one for `lock_workflow_action`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        ref: The action `ref`.
        limit: Number of recent workflow runs to inspect (1-25, default 10).

    Returns JSON with the action's current `locked_execution_id`,
    `locked_run_available` (false once the locked run has been deleted by
    history retention, in which case draft runs run the action fresh), and `runs`,
    newest first, each with `execution_id`, `execution_type`, `start_time`,
    `run_status`, `action_status` (null when the action didn't run),
    `lockable` (the action completed in that run), and `locked`.
    """

    try:
        wf_id = WorkflowUUID.new(workflow_id)
        actions = await _draft_actions_by_ref(workspace_id, wf_id)
        if ref not in actions:
            raise ToolError(
                f"Action ref {ref!r} not found in workflow {wf_id}. "
                f"Valid refs: {sorted(actions)}"
            )
        locked_id = actions[ref].locked_execution_id
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=10, max_limit=25)
        exec_service = await WorkflowExecutionsService.connect(role=role)
        executions = await exec_service.list_executions_paginated(
            pagination=CursorPaginationParams(limit=limit, cursor=None),
            workflow_id=wf_id,
        )
        locked_run_available: bool | None = None
        if locked_id:
            try:
                locked_run_available = (
                    await exec_service.get_execution(locked_id) is not None
                )
            except Exception:
                locked_run_available = None
        runs: list[WorkflowActionRunEntry] = []
        for execution in executions.items:
            summary: Any = build_execution_summary(execution)
            events = await exec_service.list_workflow_execution_events_compact(
                summary.id
            )
            event = next((e for e in reversed(events) if e.action_ref == ref), None)
            action_status = _event_status(event) if event else None
            runs.append(
                WorkflowActionRunEntry(
                    execution_id=summary.id,
                    execution_type=getattr(summary, "execution_type", None),
                    start_time=summary.start_time,
                    run_status=str(getattr(summary.status, "value", summary.status)),
                    action_status=action_status,
                    lockable=action_status == "COMPLETED",
                    locked=summary.id == locked_id,
                )
            )
        return WorkflowActionRunsResponse(
            workflow_id=str(wf_id),
            ref=ref,
            locked_execution_id=locked_id,
            locked_run_available=locked_run_available,
            runs=runs,
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow action runs", error=str(e))
        raise ToolError(f"Failed to list workflow action runs: {e}") from None


@mcp.tool()
async def lock_workflow_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: str,
    execution_id: str | None,
) -> WorkflowActionLockResponse:
    """Lock a draft action to a past run's result, or unlock it.

    While locked, every draft run (`run_workflow` with `use_draft=True`)
    reuses the action's result from that run instead of executing it, which
    lets you debug downstream actions against a fixed input. Published runs
    ignore locks. Find a lockable run with `list_workflow_action_runs`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        ref: The action `ref`.
        execution_id: A run of this workflow in which the action completed.
            Pass null to unlock.

    Returns JSON with `workflow_id`, `ref`, and the new `locked_execution_id`.
    """

    from tracecat.workflow.actions.schemas import ActionUpdate
    from tracecat.workflow.actions.service import WorkflowActionService

    try:
        wf_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowActionService.with_session(role=role) as svc:
            actions = {a.ref: a for a in await svc.list_actions(wf_id)}
            if ref not in actions:
                raise ToolError(
                    f"Action ref {ref!r} not found in workflow {wf_id}. "
                    f"Valid refs: {sorted(actions)}"
                )
            if execution_id is not None:
                _, events = await _load_execution_with_events(
                    workspace_id, execution_id
                )
                event = next((e for e in reversed(events) if e.action_ref == ref), None)
                if event is None or _event_status(event) != "COMPLETED":
                    raise ToolError(
                        f"Action {ref!r} did not complete in {execution_id}, "
                        "so its result can't be locked."
                    )
            action = await svc.update_action(
                actions[ref], ActionUpdate(locked_execution_id=execution_id)
            )
            return WorkflowActionLockResponse(
                workflow_id=str(wf_id),
                ref=ref,
                locked_execution_id=action.locked_execution_id,
            )
    except ToolError:
        raise
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to lock workflow action", error=str(e))
        raise ToolError(f"Failed to lock workflow action: {e}") from None


@mcp.tool()
async def list_workflow_executions(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: int = 20,
    cursor: str | None = None,
) -> MCPPaginatedResponse[WorkflowExecutionSummaryResponse]:
    """List recent executions for a workflow.

    Use this to see run history, check which runs succeeded or failed, and
    find execution IDs for deeper inspection with `get_workflow_execution`.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        limit: Maximum number of executions to return (1-100, default 20).

    Returns JSON array of execution objects with id, run_id, status,
    start_time, close_time, trigger_type, and execution_type.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=20, max_limit=100)

        exec_service = await WorkflowExecutionsService.connect(role=role)
        executions = await exec_service.list_executions_paginated(
            pagination=CursorPaginationParams(limit=limit, cursor=cursor),
            workflow_id=workflow_id,
        )
        items = [build_execution_summary(execution) for execution in executions.items]
        return MCPPaginatedResponse[WorkflowExecutionSummaryResponse](
            items=items,
            next_cursor=executions.next_cursor,
            prev_cursor=executions.prev_cursor,
            has_more=executions.has_more,
            has_previous=executions.has_previous,
        )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow executions", error=str(e))
        raise ToolError(f"Failed to list workflow executions: {e}") from None


@mcp.tool()
async def list_workflow_activity(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> WorkflowActivityPage:
    """List who did what to a workflow in the last 7 days, newest first.

    Covers who created, updated, published or deleted the workflow (updates
    keep old and new settings, schedules and case trigger, and the refs of
    changed actions), who started each run (with its trigger type and status),
    and who viewed a run in the UI. Works for a deleted workflow too.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID (short or full format).
        limit: Maximum number of activity items to return.
        cursor: `next_cursor` from a previous page.

    Returns JSON with `items` (each has `type`, `actor` (who did it and how:
    `actor_type` user, agent, service_account or system, `actor_id`,
    `actor_name`, `on_behalf_of_user_id`, `via` workflow or mcp), `created_at`,
    and type-specific fields), `users` (the people the actors name), `since`,
    and the cursor fields.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        page = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with WorkflowActivityService.with_session(role=role) as svc:
            return await svc.list_activity(workflow_id, page)
    except ToolError:
        raise
    except (ValueError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow activity", error=str(e))
        raise ToolError(f"Failed to list workflow activity: {e}") from None


@mcp.tool()
async def rerun_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: WorkflowExecutionID,
    use_draft: bool = True,
    version: int | None = None,
    fixed_action_refs: list[str] | None = None,
    rerun_from_ref: str | None = None,
    dry_run: bool = False,
) -> WorkflowRerunToolResponse:
    """Rerun a past execution against the draft or a published version.

    The new run reuses the past run's trigger inputs. Each action that
    succeeded in the past run and exists in the target with the same ref and
    action type reuses its stored result instead of running. Everything else
    runs. Actions inside scatter or loop scopes, and control flow actions,
    always run.

    Call with ``dry_run=true`` first to see the match plan. Each entry in
    ``plan.actions`` has a status: ``fixed`` (result reused), ``excluded``
    (reusable but not in ``fixed_action_refs``), ``runs`` (no reusable
    result), ``not_in_target`` (the target has no action with this ref), or
    ``action_changed`` (the target action uses a different action type).
    ``plan.unmatched_refs`` lists source results the target cannot use, and
    ``plan.inputs_error`` is set when the past inputs fail the target's input
    schema.

    Args:
        workspace_id: The workspace ID.
        execution_id: The past workflow execution ID to rerun.
        use_draft: When true (default), rerun against the current draft.
            When false, rerun against a published version.
        version: Published version when ``use_draft`` is false; null uses the
            current published version.
        fixed_action_refs: Refs whose results to reuse. Null reuses every
            match; an empty list reruns everything. Refs that cannot be
            reused are rejected.
        rerun_from_ref: Rerun from this action. It and every action
            downstream of it run fresh; other matches are still reused.
        dry_run: Return the match plan without starting a run.

    Returns JSON with ``started``, the new ``execution_id`` (when started),
    a message, and the match ``plan``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            result = await svc.rerun_workflow_execution(
                execution_id,
                use_draft=use_draft,
                version=version,
                fixed_action_refs=fixed_action_refs,
                rerun_from_ref=rerun_from_ref,
                dry_run=dry_run,
            )
        if isinstance(result, WorkflowRerunPlan):
            return WorkflowRerunToolResponse(
                started=False,
                message="Dry run. No execution started.",
                plan=result,
            )
        return WorkflowRerunToolResponse(
            started=True,
            execution_id=result.wf_exec_id,
            message=result.message,
            plan=result.plan,
        )
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(
            json.dumps(
                {
                    "type": "validation_error",
                    "message": str(e),
                    "status": "error",
                    "detail": e.detail,
                },
                default=str,
            )
        ) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to rerun workflow execution", error=msg)
        raise ToolError(f"Failed to rerun workflow execution: {msg}") from None


async def _load_execution_with_events(
    workspace_id: uuid.UUID,
    execution_id: WorkflowExecutionID,
    *,
    run_id: uuid.UUID | None = None,
) -> tuple[Any, list[WorkflowExecutionEventCompact[Any, Any, Any]]]:
    """Resolve an execution in the workspace and its compact event history.

    ``run_id`` selects one run of an execution that was reset; the latest run
    is read when it is omitted.
    """
    selected_run_id = str(run_id) if run_id is not None else None
    _, role = await _resolve_workspace_role(workspace_id)

    # Verify the execution's workflow belongs to this workspace
    try:
        wf_id, _ = exec_id_to_parts(execution_id)
    except ValueError as e:
        raise ToolError(f"Invalid execution ID: {e}") from e
    async with WorkflowsManagementService.with_session(role=role) as mgmt_svc:
        workflow = await mgmt_svc.get_workflow(wf_id)
    if workflow is None:
        raise ToolError(
            f"Execution {execution_id} not found in workspace {workspace_id}"
        )

    exec_service = await WorkflowExecutionsService.connect(role=role)
    execution = await exec_service.get_execution(execution_id, run_id=selected_run_id)
    if execution is None:
        raise ToolError(f"Execution {execution_id} not found")

    compact_events = await exec_service.list_workflow_execution_events_compact(
        execution_id, run_id=selected_run_id
    )
    return execution, compact_events


@mcp.tool()
async def get_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: WorkflowExecutionID,
    action_refs: list[str] | None = None,
    include_results: bool = True,
    run_id: uuid.UUID | None = None,
) -> WorkflowExecutionDetailResponse:
    """Get status and details of a specific workflow execution.

    Returns execution metadata (status, timing) and a compact event timeline
    showing each action's status, timing, and any errors. Use this to debug
    failed runs or check the progress of running workflows.

    Each event's `result` is inlined only when its JSON is short; longer
    results appear as a cut-off `result_truncated` preview. To read one
    action's complete result at any size, call `get_execution_action_result`.

    Args:
        workspace_id: The workspace ID.
        execution_id: The workflow execution ID (returned by run_* tools or
            list_workflow_executions).
        action_refs: When set, only events for these action refs are returned.
            The synthetic `__workflow_trigger__`, `__workflow_completed__`, and
            `__workflow_failure__` events are always kept.
        include_results: Set to false to omit `result` and `result_truncated`
            from every event, which keeps the response small when you only
            need status and timing.
        run_id: The Temporal run ID of one attempt. A reset keeps the
            execution ID and starts a new run, so pass the `run_id` of an
            earlier attempt to read it. Omit to read the latest run.

    Returns JSON with execution metadata (id, run_id, status, start_time,
    close_time) and an events array with per-action status, timing, results,
    and errors.
    """

    try:
        execution, compact_events = await _load_execution_with_events(
            workspace_id, execution_id, run_id=run_id
        )
        events = build_execution_events(
            select_execution_events(compact_events, action_refs=action_refs)
        )
        if not include_results:
            events = strip_event_results(events)

        summary = build_execution_summary(execution)
        return WorkflowExecutionDetailResponse(
            **summary.model_dump(),
            history_length=execution.history_length,
            events=events,
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get workflow execution", error=str(e))
        raise ToolError(f"Failed to get workflow execution: {e}") from None


@mcp.tool()
async def cancel_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: WorkflowExecutionID,
) -> WorkflowExecutionCancelResponse:
    """Request graceful cancellation of a workflow execution.

    Sends a cancellation request so the run can clean up before it closes
    with status CANCELED. It may take a moment to stop. Cancelling a run that
    has already finished does nothing. Call `get_workflow_execution` afterwards
    to confirm the final status.

    Args:
        workspace_id: The workspace ID.
        execution_id: The workflow execution ID (returned by run_* tools or
            list_workflow_executions).

    Returns JSON with execution_id and a message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:terminate")

        try:
            wf_id, _ = exec_id_to_parts(execution_id)
        except ValueError as e:
            raise ToolError(f"Invalid execution ID: {e}") from e
        async with WorkflowsManagementService.with_session(role=role) as mgmt_svc:
            workflow = await mgmt_svc.get_workflow(wf_id)
        if workflow is None:
            raise ToolError(
                f"Execution {execution_id} not found in workspace {workspace_id}"
            )

        exec_service = await WorkflowExecutionsService.connect(role=role)
        await exec_service.cancel_workflow_execution(execution_id)
        return WorkflowExecutionCancelResponse(
            execution_id=execution_id,
            message=(
                f"Cancellation requested for execution {execution_id}. "
                "Use get_workflow_execution to confirm the final status."
            ),
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to cancel workflow execution", error=str(e))
        raise ToolError(f"Failed to cancel workflow execution: {e}") from None


async def _materialize_action_result(value: Any) -> Any:
    """Dereference externalized results through the engine's storage backend.

    Compact events carry `ExternalObject`/`CollectionObject` handles for
    results the engine offloaded to blob storage. Looped child workflows carry
    a list of per-iteration results, each of which may be a handle.
    """
    match value:
        case ExternalObject() | CollectionObject():
            return await retrieve_stored_object(value)
        case list():
            return [await _materialize_action_result(item) for item in value]
        case _:
            return value


@mcp.tool()
async def get_execution_action_result(
    workspace_id: uuid.UUID,
    execution_id: WorkflowExecutionID,
    action_ref: str,
    stream_id: str | None = None,
    max_bytes: int = DEFAULT_ACTION_RESULT_WINDOW_BYTES,
    offset: int = 0,
    run_id: uuid.UUID | None = None,
) -> WorkflowExecutionActionResultResponse:
    """Get the full stored result of one action in a workflow execution.

    Use this when `get_workflow_execution` shows `result_truncated` for an
    action, or when the result was offloaded to blob storage, and you need the
    whole value (a findings list, a classification summary, an API payload).
    The result is returned as JSON text in byte windows: read `total_bytes`,
    and if `truncated` is true call again with `offset=next_offset` until
    `next_offset` is null. Concatenate the `result` strings in order to rebuild
    the JSON.

    Args:
        workspace_id: The workspace ID.
        execution_id: The workflow execution ID.
        action_ref: The action `ref` whose result to read. The most recent
            attempt for that ref is used.
        stream_id: Required only when the ref ran in several execution streams
            (for example scatter items); the error lists the available ids.
        max_bytes: Window size in bytes (default 65536, max 1048576).
        offset: Byte offset to start from; pass the previous `next_offset`.
        run_id: The Temporal run ID of one attempt of an execution that was
            reset. Omit to read the latest run.

    Returns JSON with `result` (JSON text slice), `total_bytes`, `offset`,
    `truncated`, and `next_offset`, plus the event's `status` and `stream_id`.
    """

    try:
        _, compact_events = await _load_execution_with_events(
            workspace_id, execution_id, run_id=run_id
        )
        matching = [event for event in compact_events if event.action_ref == action_ref]
        if not matching:
            available = sorted({event.action_ref for event in compact_events})
            raise ToolError(
                f"No event for action ref {action_ref!r} in execution "
                f"{execution_id}. Available refs: {available}"
            )
        if stream_id is not None:
            matching = [
                event for event in matching if str(event.stream_id) == stream_id
            ]
            if not matching:
                raise ToolError(
                    f"No event for action ref {action_ref!r} in stream {stream_id!r}"
                )
        if len(matching) > 1:
            stream_ids = sorted({str(event.stream_id) for event in matching})
            raise ToolError(
                f"Action ref {action_ref!r} has results in {len(matching)} "
                f"streams; pass stream_id to pick one. Available stream ids: "
                f"{stream_ids}"
            )
        event = matching[0]

        if event.should_mask_output:
            # Masked results are already redacted in the compact event; never
            # dereference the stored object behind them.
            result = event.action_result
        else:
            result = await _materialize_action_result(event.action_result)
        text = json.dumps(result, default=str)
        window = window_result_text(
            text,
            offset=max(offset, 0),
            max_bytes=_normalize_limit(
                max_bytes,
                default=DEFAULT_ACTION_RESULT_WINDOW_BYTES,
                max_limit=MAX_ACTION_RESULT_WINDOW_BYTES,
            ),
        )
        return WorkflowExecutionActionResultResponse(
            execution_id=execution_id,
            action_ref=action_ref,
            stream_id=str(event.stream_id),
            status=str(event.status),
            result=window.result,
            total_bytes=window.total_bytes,
            offset=window.offset,
            truncated=window.truncated,
            next_offset=window.next_offset,
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get execution action result", error=str(e))
        raise ToolError(f"Failed to get execution action result: {e}") from None


@mcp.tool()
async def get_webhook(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WebhookRead:
    """Get webhook configuration for a workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.

    Returns JSON with the webhook configuration (id, secret, status, methods,
    url, entrypoint_ref, allowlisted_cidrs, filters, api_key).
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with get_async_session_context_manager() as session:
            webhook = await webhook_service.get_webhook(
                session=session,
                workspace_id=role.workspace_id,
                workflow_id=workflow_id,
            )
            if webhook is None:
                raise ToolError(f"Webhook not found for workflow {workflow_id}")
            return WebhookRead.model_validate(webhook, from_attributes=True)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get webhook", error=str(e))
        raise ToolError(f"Failed to get webhook: {e}") from None


@mcp.tool()
async def update_webhook(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: str | None = None,
    methods: list[WebhookMethod] | None = None,
    entrypoint_ref: str | None = None,
    allowlisted_cidrs: list[str] | None = None,
) -> MCPMessageResponse:
    """Update webhook configuration for a workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.
        status: Enum string: `"online"` or `"offline"`.
        methods: List of uppercase HTTP methods, e.g. `["GET","POST"]`.
        entrypoint_ref: Entrypoint action ref.
        allowlisted_cidrs: List of IPv4 or IPv6 IP/CIDR strings, e.g.
            `["10.0.0.0/8","2001:db8::/32"]`.

    Returns a confirmation message.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        update_kwargs: dict[str, Any] = {}
        if status is not None:
            update_kwargs["status"] = status
        if methods is not None:
            update_kwargs["methods"] = methods
        if entrypoint_ref is not None:
            update_kwargs["entrypoint_ref"] = entrypoint_ref
        if allowlisted_cidrs is not None:
            update_kwargs["allowlisted_cidrs"] = allowlisted_cidrs

        update_params = WebhookUpdate(**update_kwargs)

        async with get_async_session_context_manager() as session:
            try:
                await webhook_service.update_webhook(
                    role=role,
                    session=session,
                    workflow_id=workflow_id,
                    params=update_params,
                )
            except TracecatNotFoundError as e:
                raise ToolError(f"Webhook not found for workflow {workflow_id}") from e
        return MCPMessageResponse(
            message=f"Webhook for workflow {workflow_id} updated successfully"
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update webhook", error=str(e))
        raise ToolError(f"Failed to update webhook: {e}") from None


@mcp.tool()
async def get_case_trigger(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> CaseTriggerRead:
    """Get case trigger configuration for a workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow ID.

    Returns JSON with the case trigger (id, workflow_id, status, event_types,
    tag_filters).
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        # The same scope as `GET /workflows/{id}/case-trigger`.
        check_scopes(role, "workflow:read")
        async with CaseTriggersService.with_session(role=role) as svc:
            case_trigger = await svc.get_case_trigger(workflow_id)
            return CaseTriggerRead.model_validate(case_trigger, from_attributes=True)
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get case trigger", error=str(e))
        raise ToolError(f"Failed to get case trigger: {e}") from None


class _CaseTriggerUpdateArgs(TypedDict):
    """The `update_case_trigger` arguments the caller passed.

    A key is present only when its argument was given: the service reads the
    update with `exclude_unset`, so a key set to `None` would clear it.
    """

    status: NotRequired[Literal["online", "offline"]]
    event_types: NotRequired[list[CaseEventType]]
    tag_filters: NotRequired[list[str]]


# Plain literal so `scripts/generate_mcp_docs.py` can resolve it statically. The
# live `CaseEventType` values are appended at decoration time, below, rather
# than interpolated here - that keeps this the single source of the prose.
_UPDATE_CASE_TRIGGER_DESCRIPTION = """Update an existing case trigger for a workflow.

Only the arguments you pass change; the rest keep their saved values. A
status-only call keeps the saved `event_types` and `tag_filters`: `"offline"`
always works, and `"online"` works when the saved event types are non-empty
and the workflow is published. Pass an empty list to clear `event_types` or
`tag_filters`.

Valid `event_types` values: {_CASE_EVENT_TYPE_VALUES_CSV}.

Args:
    workspace_id: The workspace ID.
    workflow_id: The workflow ID.
    status: Enum string: `"online"` or `"offline"`. `"online"` is rejected
        unless the trigger's event types (saved or passed) are non-empty and
        the workflow has a runnable published definition, so publish before
        enabling. Omit to leave unchanged.
    event_types: List of case event type strings using underscores. The
        valid values are listed above. Omit to leave unchanged.
    tag_filters: List of case tag *refs* (slugs), e.g. `["malware","phishing"]`,
        not tag names or UUIDs. Refs are OR-matched: the trigger fires when the
        case carries any listed tag, or for `tag_added`/`tag_removed` when the
        added or removed tag is listed. An empty list means no tag filtering.
        Refs that do not exist yet are created automatically. Omit to leave
        unchanged.

Returns a confirmation message.
"""


@mcp.tool(description=_render_prompt_text(_UPDATE_CASE_TRIGGER_DESCRIPTION))
async def update_case_trigger(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: str | None = None,
    event_types: list[CaseEventType] | None = None,
    tag_filters: list[str] | None = None,
) -> MCPMessageResponse:
    """Update an existing case trigger for a workflow.

    Client-facing text lives in `_UPDATE_CASE_TRIGGER_DESCRIPTION`, which both
    the MCP decorator and the docs generator read, so there is one copy to keep
    correct.
    """
    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        # The same scope as `PATCH /workflows/{id}/case-trigger`.
        check_scopes(role, "workflow:update")
        if status is not None and status not in {"online", "offline"}:
            raise ToolError("status must be 'online' or 'offline'")

        update_args: _CaseTriggerUpdateArgs = {}
        if status is not None:
            update_args["status"] = status
        if event_types is not None:
            update_args["event_types"] = event_types
        if tag_filters is not None:
            update_args["tag_filters"] = tag_filters
        update_params = CaseTriggerUpdate(**update_args)

        async with CaseTriggersService.with_session(role=role) as svc:
            await svc.update_case_trigger(
                workflow_id, update_params, create_missing_tags=True
            )
        return MCPMessageResponse(
            message=f"Case trigger for workflow {workflow_id} updated successfully"
        )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ToolError:
        raise
    except (ValueError, TracecatValidationError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case trigger", error=str(e))
        raise ToolError(f"Failed to update case trigger: {e}") from None


@asynccontextmanager
async def _forms_service(
    workspace_id: uuid.UUID, action: str, *scopes: str
) -> AsyncIterator[FormsService]:
    """Open the forms service for one form tool call and map its errors.

    Checks, in order: the caller's workspace role, the ``forms`` entitlement,
    and the scopes. Any error raised inside the block, the tool's own
    included, reaches the client as a ``ToolError``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with FormsService.with_session(role=role) as svc:
            if not await svc.has_entitlement(Entitlement.FORMS):
                raise EntitlementRequired(Entitlement.FORMS.value)
            check_scopes(role, *scopes)
            yield svc
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except FormError as e:
        issues = "; ".join(
            f"{'.'.join(str(part) for part in issue.loc) or 'config'}: {issue.message}"
            for issue in e.issues or []
        )
        raise ToolError(f"{e}: {issues}" if issues else str(e)) from e
    except (EntitlementRequired, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(f"Failed to {action}", error=str(e))
        raise ToolError(f"Failed to {action}: {e}") from None


@mcp.tool()
async def list_forms(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[FormReadMinimal]:
    """List the forms of a workspace, newest first.

    A form turns a workflow's input schema into a page people fill in.
    Submitting it runs the workflow. Callers who cannot edit forms only see
    online forms.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum number of forms to return.
        cursor: `next_cursor` from a previous page.

    Returns JSON with `items` (id, workflow_id, workflow_title, status, title,
    description, submission_count, last_submitted_at) and the cursor fields.
    `workflow_id` and `workflow_title` are null unless the caller holds
    `form:update` or `form:submission:read`.
    """
    async with _forms_service(workspace_id, "list forms", "form:read") as svc:
        limit = _normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        )
        forms = await svc.list_forms(PageParams(limit=limit, cursor=cursor))
    return MCPPaginatedResponse(
        items=forms.items,
        next_cursor=forms.next_cursor,
        prev_cursor=forms.prev_cursor,
        has_more=forms.has_more,
        has_previous=forms.has_previous,
    )


@mcp.tool()
async def get_form(
    workspace_id: uuid.UUID,
    form_id: uuid.UUID,
) -> FormRead:
    """Get a form: its status, its config and the issues the config has.

    `issues` lists what does not resolve against the workflow's published
    input schema (its draft inputs before the first publish), each with a
    `loc` path into the config. A form with an error-severity issue cannot be
    filled in until it is fixed. Find form IDs with `list_forms`.

    Args:
        workspace_id: The workspace ID.
        form_id: The form ID.

    Returns JSON with id, workflow_id, workflow_title, workflow_version,
    status, config, issues, url and counts.
    """
    async with _forms_service(workspace_id, "get form", "form:read") as svc:
        form_id = _coerce_uuid_arg(form_id, "form_id")
        # The raw config is for people who build forms or read submissions.
        # Anyone else gets the same answer as for no form.
        form = await svc.get_form(form_id) if can_read_form_config(svc.role) else None
        if form is None:
            raise ToolError(f"Form {form_id} not found")
        return await svc.read_form(form)


@mcp.tool()
async def update_form(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: Literal["online", "offline"] | None = None,
    config: FormConfig | None = None,
) -> FormRead:
    """Update the form of a workflow, creating it if the workflow has none.

    The workflow's input schema (`entrypoint.expects`) supplies each field's
    name, type, default and whether it is required. `config` only controls
    presentation. Inputs left out of `layout` are appended in schema order
    with their default widget. A required input with no default widget,
    such as `dict` or `list[dict]`, needs a `user` or `file` widget or an
    autofill. Read the "Form Trigger" section of
    `tracecat://platform/dsl-reference` for the layout entries, widgets and
    rules.

    Args:
        workspace_id: The workspace ID.
        workflow_id: The workflow the form belongs to.
        status: `"online"` lets people submit the form and needs a published
            workflow. `"offline"` stops submissions. Omit to leave unchanged.
        config: The whole config (`title`, `description`, `success_message`,
            `layout`). It replaces the stored config, so call `get_form` first
            and send back what you mean to keep. Omit to leave unchanged.

    Returns the saved form as JSON, in the same shape as `get_form`. A config
    with errors is rejected with the list of issues and nothing is saved.
    """
    scopes = ("form:read", "form:update")
    async with _forms_service(workspace_id, "update form", *scopes) as svc:
        workflow_id = WorkflowUUID.new(workflow_id)
        if await svc.get_form_by_workflow_id(workflow_id) is None:
            check_scopes(svc.role, "form:create")
        params = FormUpdate(
            status=FormStatus(status) if status else None, config=config
        )
        form = await svc.upsert_form(workflow_id, params)
        return await svc.read_form(form)


@asynccontextmanager
async def _triggers_service(
    workspace_id: uuid.UUID,
    action: str,
    *scopes: str,
    event_sources: bool = False,
) -> AsyncIterator[TriggersService]:
    """Open the triggers service for one trigger tool call and map its errors.

    Checks, in order: the caller's workspace role, the event sources
    entitlement (``event_sources`` tools only, as on their routes), and the
    scopes. Trigger tools are open to every plan: the service checks each
    trigger kind's entitlement, and lists leave out the kinds the plan lacks. Any error raised inside the block,
    the tool's own included, reaches the client as a ``ToolError``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TriggersService.with_session(role=role) as svc:
            if event_sources and not await svc.has_entitlement(TRIGGERS_ENTITLEMENT):
                raise EntitlementRequired(TRIGGERS_ENTITLEMENT.value)
            check_scopes(role, *scopes)
            yield svc
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TriggerError, EntitlementRequired, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(f"Failed to {action}", error=str(e))
        # Keep internal details in the log, not in the agent-facing message.
        raise ToolError(f"Failed to {action}") from None


def _trigger_page_limit(limit: int) -> int:
    return _normalize_limit(
        limit,
        default=config.TRACECAT__LIMIT_DEFAULT,
        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
    )


@mcp.tool()
async def list_event_sources(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[EventSourceRead]:
    """List the event sources of a workspace, newest first.

    An event source is a configured inbound feed of events. Kind `aws_sns` is a
    customer-owned SNS topic, pinned by its ARN, that S3 publishes to. Kind
    `aws_sns_managed` is an SNS topic Tracecat creates and owns for one S3
    bucket; `config.topic_arn` is its ARN once `provisioning_status` is
    `ready`. Triggers read a source; one source can feed many triggers.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum number of sources to return.
        cursor: `next_cursor` from a previous page.

    Returns JSON with `items` (id, kind, name, config, status,
    provisioning_status, provisioning_error, subscription_status,
    subscription_ref, endpoint_url) and the cursor fields.
    """
    async with _triggers_service(
        workspace_id, "list event sources", "trigger:read", event_sources=True
    ) as svc:
        page = await svc.list_event_sources(
            PageParams(limit=_trigger_page_limit(limit), cursor=cursor)
        )
    return MCPPaginatedResponse(
        items=page.items,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool()
async def get_event_source(
    workspace_id: uuid.UUID,
    source_id: uuid.UUID,
) -> EventSourceRead:
    """Get an event source with its endpoint URL and subscription state.

    Args:
        workspace_id: The workspace ID.
        source_id: The source ID, from `list_event_sources`.

    Returns the source as JSON. `endpoint_url` (null without `trigger:update`)
    is the HTTPS URL the feed must
    deliver to (for `aws_sns`, the SNS subscription endpoint). It never changes.
    `subscription_ref` is also null without `trigger:update`. For
    `aws_sns_managed`, `endpoint_url` is always null (Tracecat subscribes its
    own ingest endpoint to the topic), `provisioning_status` is `pending`,
    `ready` or `failed`, and `config.topic_arn` is the topic the bucket's S3
    event notification must point at once it is `ready`. A deleted source is
    not found while Tracecat tears its topic down.
    """
    async with _triggers_service(
        workspace_id, "get event source", "trigger:read", event_sources=True
    ) as svc:
        source = await svc.get_event_source(_coerce_uuid_arg(source_id, "source_id"))
        return read_event_source(source, svc.role)


@mcp.tool()
async def get_managed_sns_settings(workspace_id: uuid.UUID) -> ManagedSnsSettingsRead:
    """Whether managed SNS event sources can be created here, and in which regions.

    Args:
        workspace_id: The workspace ID.

    Returns JSON with `enabled` and `allowed_regions`. `create_event_source`
    refuses `aws_sns_managed` when `enabled` is false or the bucket's region is
    not in `allowed_regions`.
    """
    async with _triggers_service(
        workspace_id, "get managed SNS settings", "trigger:read", event_sources=True
    ):
        return managed_sns_settings()


@mcp.tool()
async def create_event_source(
    workspace_id: uuid.UUID,
    name: str,
    config: EventSourceConfig,
    status: Literal["online", "offline"] = "offline",
) -> EventSourceRead:
    """Create an event source and get the endpoint URL to subscribe.

    For `{"kind": "aws_sns", "topic_arn": "arn:aws:sns:..."}`, subscribe the
    topic to the returned `endpoint_url` (null unless the caller also holds
    `trigger:update`) over HTTPS with raw message delivery
    off. The source accepts messages from that topic only. A workspace has at
    most one source per topic. Add `"bucket": "<name or bucket ARN>"` to accept
    events for that S3 bucket only; a message with an `ObjectCreated:*` record
    for any other bucket is refused. The pin checks only the bucket name
    written in each message and is not an ownership check: the topic policy's
    `aws:SourceArn` and `aws:SourceAccount` conditions remain the ownership
    controls.

    For `{"kind": "aws_sns_managed", "bucket": "<name or bucket ARN>",
    "aws_account_id": "<12 digits>", "region": "<bucket's region>"}`, Tracecat
    creates an SNS topic in that region that only that bucket in that account
    can publish to, and subscribes it itself. The source starts with
    `provisioning_status` `pending`; poll `get_event_source` until it is
    `ready` or `failed`. On `failed`, callers with `trigger:update` can read
    `provisioning_error` and send the same config to `update_event_source` to
    retry. Once `ready`, the bucket's
    owner points the bucket's S3 event notification (`s3:ObjectCreated:*`) at
    `config.topic_arn`. Check
    `get_managed_sns_settings` first: the kind must be enabled and the region
    allowed. A workspace holds a capped number of managed sources.

    Args:
        workspace_id: The workspace ID.
        name: A display name.
        config: The source kind and its settings.
        status: `"online"` accepts events; `"offline"` (default) does not.

    Returns the new source as JSON, in the same shape as `get_event_source`.
    """
    async with _triggers_service(
        workspace_id, "create event source", "trigger:create", event_sources=True
    ) as svc:
        params = EventSourceCreate(
            name=name, config=config, status=TriggerStatus(status)
        )
        return read_event_source(await svc.create_event_source(params), svc.role)


@mcp.tool()
async def update_event_source(
    workspace_id: uuid.UUID,
    source_id: uuid.UUID,
    name: str | None = None,
    config: EventSourceConfig | None = None,
    status: Literal["online", "offline"] | None = None,
) -> EventSourceRead:
    """Rename an event source, change its feed, or take it online or offline.

    Event sources cannot be deleted over MCP: take a source offline here, or
    delete it through the UI or API once no triggers reference it. Changing
    where events come from (for `aws_sns`, the topic ARN) resets the
    subscription to pending; setting or clearing the `bucket` pin does not.
    Turning a source online, or changing the config of a source that stays or
    becomes online, also needs `workflow:execute` or `agent:execute` for the
    targets its online triggers run.
    The kind cannot change. The endpoint URL never changes. For
    `aws_sns_managed`, send the whole config with the same `region` (it cannot
    change); a new `bucket` or `aws_account_id` sets `provisioning_status` back
    to `pending` while Tracecat updates the topic policy, and the topic ARN
    stays. Sending the same config to a `failed` source retries provisioning.

    Args:
        workspace_id: The workspace ID.
        source_id: The source ID.
        name: A new display name. Omit to leave unchanged.
        config: The whole new config. Omit to leave unchanged. Leave `bucket`
            out (or null) to clear the pin.
        status: `"online"` or `"offline"`. Omit to leave unchanged.

    Returns the saved source as JSON.
    """
    async with _triggers_service(
        workspace_id, "update event source", "trigger:update", event_sources=True
    ) as svc:
        coerced_source_id = _coerce_uuid_arg(source_id, "source_id")
        params = EventSourceUpdate(
            name=name,
            config=config,
            status=TriggerStatus(status) if status else None,
        )
        source = await svc.update_event_source(coerced_source_id, params)
        return read_event_source(source, svc.role)


@mcp.tool()
async def list_triggers(
    workspace_id: uuid.UUID,
    kind: Literal["object_storage", "schedule", "webhook", "case_trigger", "table"]
    | None = None,
    source_id: uuid.UUID | None = None,
    workflow_id: MCPWorkflowUUID | None = None,
    agent_preset_id: uuid.UUID | None = None,
    status: Literal["online", "offline"] | None = None,
    search: Annotated[str, Field(max_length=TRIGGER_SEARCH_MAX_LENGTH)] | None = None,
    order_by: TriggerOrderBy = "created_at",
    sort: TriggerSortDirection | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPTriggerListResponse:
    """List triggers with their config and bindings, newest first by default.

    A trigger is a rule over events; its bindings start a Workflow or an Agent
    for each matching event. Kind `object_storage` fires once per object
    created in its source whose key starts with `config.key_prefix`. Kind
    `schedule` is a workflow schedule (the same one a workflow's `schedules`
    holds): it runs its own workflow on `config.cron` or `config.every`, and,
    with the `trigger_targets` plan feature, its other online bindings too.
    Kind `webhook` is a workflow's webhook (the one `get_webhook` shows),
    listed once it has been turned on: it runs its one bound workflow for each
    request to `config.url`. Kind `case_trigger` is a workflow's case trigger
    (the one `get_case_trigger` shows), listed once it has been turned on or
    made a trigger with `create_trigger`, or a case trigger with no workflow
    of its own (`config.workflow_id` null): it starts its online bindings for
    each case event in `config.event_types`. Kind `table` fires once for each
    row of `config.table_id` that is inserted or updated (`config.operations`)
    and matches `config.filter`. Forms are not listed here, though
    an online form starts its workflow on each submission: `list_forms` lists
    them, and they are managed with the form tools only. Each binding carries
    `health` (`ok` or `cannot_start`) and a plain-language `health_reason`
    when its target cannot start (for example, an unpublished or invalid
    workflow definition, or a deleted workflow or agent preset).

    Args:
        workspace_id: The workspace ID.
        kind: Only triggers of this kind.
        source_id: Only triggers reading this event source.
        workflow_id: Only triggers bound to this workflow.
        agent_preset_id: Only triggers bound to this agent preset.
        status: Only `"online"` or only `"offline"` triggers.
        search: Only triggers whose name contains this text, ignoring case.
        order_by: Sort by `"created_at"` (default), `"name"` (ignoring case),
            `"kind"` or `"status"`. Ties keep newest first.
        sort: `"asc"` or `"desc"`. Default: `"desc"` for `created_at`,
            `"asc"` otherwise.
        limit: Maximum number of triggers to return.
        cursor: `next_cursor` from a previous page, with the same filters and
            sort; a cursor from another sort is refused.

    Returns JSON with `items` (id, kind, name, status, config, bindings with
    target_type, target_id, target_name, health `ok` or `cannot_start`, and
    health_reason when the target cannot start — e.g. unpublished or invalid
    workflow definition, or deleted workflow/preset) and the cursor fields. An
    `object_storage` config holds source_id, source_name and key_prefix. A
    `schedule` config holds schedule_id, workflow_id, cron or every, offset,
    start_at, end_at, timeout and inputs. A `webhook` config holds webhook_id,
    workflow_id, methods, allowlisted_cidrs, include_headers, url (it contains
    the webhook's secret) and api_key (preview only). A `case_trigger` config
    holds case_trigger_id, workflow_id (null if it has no workflow of its
    own), event_types and tag_filters. A `table`
    config holds table_id, table_name, operations, filter and filter_error
    (set when the filter no longer fits the table, e.g. after a column it uses
    was deleted; the trigger then matches no rows). Schedules need
    `schedule:read`, webhooks and case triggers `workflow:read`, and table
    triggers `table:read`, to be listed. Triggers of a kind the plan lacks
    (such as `object_storage` without `object_triggers`, `case_trigger`
    without `case_addons`, or `table` without `table_triggers`) are
    not listed but counted in `locked` (kind, entitlement, count). `counts`
    holds the workspace's listable triggers per kind (kind, count), ignoring
    every filter.
    """
    async with _triggers_service(workspace_id, "list triggers", "trigger:read") as svc:
        page = await svc.list_triggers(
            PageParams(limit=_trigger_page_limit(limit), cursor=cursor),
            kind=TriggerKind(kind) if kind else None,
            source_id=source_id,
            workflow_id=WorkflowUUID.new(workflow_id) if workflow_id else None,
            agent_preset_id=agent_preset_id,
            status=TriggerStatus(status) if status else None,
            search=search,
            order_by=order_by,
            sort=sort,
        )
    return MCPTriggerListResponse(
        items=page.items,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
        locked=page.locked,
        counts=page.counts,
    )


@mcp.tool()
async def get_trigger(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
) -> TriggerRead:
    """Get a trigger with its config and bindings.

    Each binding carries `health` (`ok` or `cannot_start`) and a
    plain-language `health_reason` when its target cannot start.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID, from `list_triggers`.

    Returns the trigger as JSON, in the same shape as a `list_triggers` item.
    """
    async with _triggers_service(workspace_id, "get trigger", "trigger:read") as svc:
        return await svc.get_trigger(_coerce_uuid_arg(trigger_id, "trigger_id"))


@mcp.tool()
async def list_trigger_runs(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    status: list[WorkflowExecutionStatusLiteral] | None = None,
    workflow_id: MCPWorkflowUUID | None = None,
    target_type: Literal["workflow", "agent"] | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TriggerRunRead]:
    """List the root runs a trigger started, open runs first, then by close time.

    Child runs of a workflow run carry the link too but are left out.

    Covers runs started since the `TracecatTriggerId` link shipped, by object
    storage triggers and by webhooks and case triggers listed in the Triggers
    tab. A schedule trigger lists every run its schedule started, older ones
    included: runs its schedule action started directly carry Temporal's
    built-in `TemporalScheduledById`; once it has other targets, every target
    run (its own workflow's included) is started by a starter workflow and
    linked by `TracecatTriggerId`. Needs
    `trigger:read` and the trigger kind's read scope (`schedule:read` for
    schedules, `workflow:read` for webhooks and case triggers); workflow runs
    also need `workflow:read` and agent runs `agent:read`; with only one, only
    that kind is listed. A schedule needs `workflow:read`; its agent runs
    (from agent targets) are listed too with `agent:read`.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID, from `list_triggers`.
        status: Only runs in any of these states, such as `["RUNNING",
            "FAILED"]`.
        workflow_id: Only this workflow's runs (so no agent runs).
        target_type: Only `"workflow"` runs or only `"agent"` runs.
        limit: Maximum number of runs to return.
        cursor: `next_cursor` from a previous page.

    Returns JSON with `items` (target_type `workflow` or `agent`,
    target_name, wf_exec_id, workflow_id for a workflow run, session_id for an
    agent run, status, start_time, close_time) and the cursor fields. Open a
    workflow run with `get_workflow_execution`; an agent run is a turn of the
    session `session_id`.
    """
    async with _triggers_service(
        workspace_id, "list trigger runs", "trigger:read"
    ) as svc:
        page = await TriggerRunsService(svc.session, svc.role).list_runs(
            _coerce_uuid_arg(trigger_id, "trigger_id"),
            CursorPaginationParams(limit=_trigger_page_limit(limit), cursor=cursor),
            statuses=set(status) if status else None,
            workflow_id=WorkflowUUID.new(workflow_id) if workflow_id else None,
            target_type=TriggerTargetType(target_type) if target_type else None,
        )
    return MCPPaginatedResponse(
        items=page.items,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool()
async def list_trigger_stopped_events(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TriggerStoppedEventRead]:
    """List events a trigger matched that stopped retrying, newest first.

    An `object_storage` trigger's event, or a request to a `webhook` trigger
    with wait mode off, is retried with backoff when a target fails to
    start, and stops after 8 attempts. Other kinds list none. The
    event itself is not returned. An event is shared by every trigger on the
    same source whose key prefix matches it, so an error can name another
    such trigger's targets. Needs `trigger:read`, `workflow:read` and
    `agent:read`.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID, from `list_triggers`.
        limit: Maximum number of events to return.
        cursor: `next_cursor` from a previous page.

    Returns JSON with `items` (attempts, error with credentials redacted,
    created_at) and the cursor fields.
    """
    async with _triggers_service(
        workspace_id, "list trigger stopped events", "trigger:read"
    ) as svc:
        page = await TriggerRunsService(svc.session, svc.role).list_stopped_events(
            _coerce_uuid_arg(trigger_id, "trigger_id"),
            CursorPaginationParams(limit=_trigger_page_limit(limit), cursor=cursor),
        )
    return MCPPaginatedResponse(
        items=page.items,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


@mcp.tool()
async def get_trigger_run_origin(
    workspace_id: uuid.UUID,
    wf_exec_id: str | None = None,
    session_id: uuid.UUID | None = None,
) -> TriggerRunOrigin | None:
    """Get the trigger that started a workflow run or an agent session.

    Needs `trigger:read`, and the trigger kind's read scope to name it
    (`schedule:read` for schedules, `workflow:read` for webhooks and case
    triggers). Give exactly one of `wf_exec_id` (also needs `workflow:read`)
    and `session_id` (also needs `agent:read`). A child run answers with its root run's trigger.
    A run a schedule started answers with the schedule's trigger while the
    schedule exists, and needs `schedule:read` (null without it).

    Args:
        workspace_id: The workspace ID.
        wf_exec_id: A workflow execution ID.
        session_id: An agent session ID.

    Returns JSON with trigger_id, name, kind (both null if the trigger was
    deleted or its kind is not installed), and deleted (true only when the
    trigger no longer exists in the workspace), or null when no trigger
    started it.
    """
    async with _triggers_service(
        workspace_id, "get trigger run origin", "trigger:read"
    ) as svc:
        return await TriggerRunsService(svc.session, svc.role).run_origin(
            wf_exec_id=wf_exec_id,
            session_id=_coerce_uuid_arg(session_id, "session_id")
            if session_id is not None
            else None,
        )


@mcp.tool()
async def create_trigger(
    workspace_id: uuid.UUID,
    name: str,
    config: TriggerConfig,
    status: Literal["online", "offline"] | None = None,
) -> TriggerRead:
    """Create a trigger. Add targets with `create_trigger_binding`.

    For `{"kind": "object_storage", "source_id": ..., "key_prefix": "..."}`,
    the source must be an event source of this workspace that delivers object
    events (kind `aws_sns` or `aws_sns_managed`). An empty `key_prefix`
    matches every key. A
    workflow that writes under the prefix it watches triggers itself. Needs
    the `object_triggers` plan feature.

    For `{"kind": "schedule", "workflow_id": ..., "cron": "0 9 * * *"}` (or
    `"every": "PT1H"` instead of `cron`, plus optional `offset`, `start_at`,
    `end_at`, `timeout` seconds and `inputs`), this creates the workflow's
    schedule, bound to that workflow; the workflow must have been saved. It
    needs `schedule:create`, `schedule:read` and `workflow:execute`. A
    schedule always starts its workflow. With the `trigger_targets` plan
    feature, `create_trigger_binding` adds other workflows and agents; each
    online one starts once per fire. Without it, it refuses one.

    For `{"kind": "webhook", "workflow_id": ...}` (plus optional `methods`,
    `allowlisted_cidrs`, `include_headers` and `awaitable`), this makes the
    workflow's existing webhook a trigger, bound to that workflow. Settings
    you leave out keep the webhook's saved values, and so does its status
    unless you pass `status`. The webhook URL does not change. It needs
    `workflow:update` and `workflow:execute`, and fails if the webhook already
    is a trigger. `awaitable` is wait mode, on by default: the webhook starts
    its own workflow only and its `/wait` and `/draft` URLs work. With it off
    (needs the `trigger_targets` plan feature; a managed workflow's webhook
    keeps it on), each request starts every
    online target, and `/wait` and `/draft` answer 409; add targets with
    `create_trigger_binding`. Manage its API key with the workflow's webhook.

    For `{"kind": "case_trigger", "workflow_id": ...}` (plus optional
    `event_types` and `tag_filters`), this makes the workflow's existing case
    trigger a trigger, bound to that workflow, the same way: settings you
    leave out keep their saved values, and its status stays unless you pass
    `status`. Online needs at least one event type and a published workflow.
    Tag filters must name existing case tags. It needs `workflow:update`,
    `workflow:execute` and the `case_addons` plan feature, and fails if the
    case trigger already is a trigger or the workflow is managed. The
    workflow stays one of its targets; with the `trigger_targets` plan
    feature, `create_trigger_binding` adds others. Leave out `workflow_id`
    to create a case trigger with no workflow of its own, which starts only
    the targets you bind to it; that needs `workflow:read`, `case_addons` and
    `trigger_targets`.

    For `{"kind": "table", "table_id": ..., "operations": ["insert", "update"],
    "filter": ...}`, each inserted or updated row of the table that matches
    `filter` starts every bound target once, with `{"operation": "insert" |
    "update", "row": {...}, "previous": {...} | null}` as its input (`previous`
    holds the pre-write row on updates, and `null` on inserts and on an upsert
    that updates a row another write inserted at the same moment; an upsert
    reports the operation it performed). `filter` uses the filter language of table
    queries over the table's column names (and `created_at`, `updated_at`), for
    example
    `{"and": [{"field": "severity", "op": "eq", "value": "high"}]}`; omit it to
    match every row. The filter is checked against the table's columns; a
    column it uses keeps working when renamed, and a deleted one makes the
    trigger match nothing until the filter is replaced. It needs `table:read`
    and the `table_triggers` plan feature. Add targets with
    `create_trigger_binding`.

    Args:
        workspace_id: The workspace ID.
        name: A display name.
        config: The trigger kind and its settings.
        status: `"online"` fires; `"offline"` does not. Omit it for the
            default: offline, except a webhook or case trigger keeps its
            current status.

    Returns the new trigger as JSON, in the same shape as `get_trigger`.
    """
    async with _triggers_service(
        workspace_id, "create trigger", "trigger:create"
    ) as svc:
        # Omitted stays out of the request, so a live webhook or case trigger
        # is not turned off by the default.
        params = (
            TriggerCreate(name=name, config=config, status=TriggerStatus(status))
            if status is not None
            else TriggerCreate(name=name, config=config)
        )
        trigger = await svc.create_trigger(params)
        return await svc.get_trigger(trigger.id)


@mcp.tool()
async def update_trigger(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    name: str | None = None,
    config: TriggerConfig | None = None,
    status: Literal["online", "offline"] | None = None,
) -> TriggerRead:
    """Rename a trigger, replace its config, or take it online or offline.

    There is no delete tool: take a trigger offline instead. Turning a trigger
    online or changing an online trigger's config also needs `workflow:execute`
    or `agent:execute` for the targets of its online bindings. A `schedule`
    trigger's name, config and status are written through its schedule, so
    any change to one also needs `schedule:update` (which grants
    `schedule:read`); a config replaces every schedule setting, and its
    `workflow_id` must stay the same. A `webhook` trigger's name, config and
    status are written through its webhook (as `update_webhook` does), so
    any change needs `workflow:update` on top of `trigger:update`; a config
    sets the methods, allowlisted_cidrs, include_headers and awaitable it
    names (the rest keep their values), and its `workflow_id` must stay the
    same. Turning `awaitable` (wait mode) off needs the `trigger_targets` plan
    feature and is refused for a managed workflow's webhook; turning it back
    on needs the webhook's own workflow to be its only target, so remove the
    others first. A
    `case_trigger` trigger is written through its case trigger (as
    `update_case_trigger` does) the same way, with `event_types` and
    `tag_filters`; any change needs `workflow:update` on top of
    `trigger:update`, and the `case_addons` plan feature. A case trigger with
    no workflow of its own needs `trigger:update`, `workflow:read` and
    `case_addons`; putting it online also needs `trigger_targets` and at
    least one event type (no published workflow). A `table` trigger's
    config replaces its operations and filter; its `table_id` must stay the
    same. It needs `table:read` and the `table_triggers` plan feature.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID.
        name: A new display name. Omit to leave unchanged.
        config: The whole new config; the kind cannot change. Omit to leave
            unchanged.
        status: `"online"` or `"offline"`. Omit to leave unchanged.

    Returns the saved trigger as JSON.
    """
    async with _triggers_service(
        workspace_id, "update trigger", "trigger:update"
    ) as svc:
        trigger_id = _coerce_uuid_arg(trigger_id, "trigger_id")
        params = TriggerUpdate(
            name=name,
            config=config,
            status=TriggerStatus(status) if status else None,
        )
        await svc.update_trigger(trigger_id, params)
        return await svc.get_trigger(trigger_id)


@mcp.tool()
async def create_trigger_binding(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    target: BindingTarget,
    status: Literal["online", "offline"] = "online",
) -> TriggerBindingRead:
    """Bind a trigger to a Workflow or an Agent, so each event starts it.

    `{"type": "workflow", "workflow_id": ...}` runs the workflow's published
    definition with the event as its trigger input. Needs `workflow:execute`.
    `{"type": "agent", "agent_preset_id": ..., "instruction": "..."}` starts a
    new session of the preset's current version with the instruction; the
    event is added to the first message as data. Needs `agent:execute`.
    A trigger can be bound to the same target only once. A `schedule`
    trigger always starts its own workflow, and with the `trigger_targets`
    plan feature also every other online target, once per fire (an agent
    gets the scheduled time and the schedule's inputs as data); without the
    feature it takes no other target. A `webhook` trigger always keeps its
    own workflow; other targets need the `trigger_targets` plan feature and
    wait mode off (`awaitable` false, set with `update_trigger`). A webhook
    target gets the request as today's webhook run does; an agent gets the
    request body only, as data. A `case_trigger` trigger takes other targets
    with the `trigger_targets` plan feature, and each case event starts every
    online one once; its own workflow's binding cannot be changed or removed.
    Its binding also needs `case:read`, since each case event reaches the
    target. A `table` trigger's binding also needs `table:read`, since each
    row reaches the target. Binding an unpublished workflow still succeeds
    and returns `health: "cannot_start"` with a plain-language
    `health_reason` warning.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID.
        target: The workflow or agent to start.
        status: `"online"` (default) or `"offline"`.

    Returns the new binding as JSON (id, trigger_id, target_type, target_id,
    target_name, instruction, status, health, health_reason). Binding an
    unpublished workflow still succeeds and returns `health: "cannot_start"`
    with a plain-language `health_reason` warning.
    """
    async with _triggers_service(
        workspace_id, "create trigger binding", "trigger:update"
    ) as svc:
        params = TriggerBindingCreate(target=target, status=TriggerStatus(status))
        binding = await svc.create_binding(
            _coerce_uuid_arg(trigger_id, "trigger_id"), params
        )
        return await svc.read_binding(binding)


@mcp.tool()
async def update_trigger_binding(
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    binding_id: uuid.UUID,
    status: Literal["online", "offline"] | None = None,
    instruction: str | None = None,
) -> TriggerBindingRead:
    """Take a binding online or offline, or change an agent binding's instruction.

    There is no delete tool: take a binding offline instead. Turning a binding
    online or changing its instruction needs `workflow:execute` or
    `agent:execute` for its target, as creating it does, and `table:read` for
    a `table` trigger, and `case:read` for a `case_trigger` trigger. The
    target cannot change; add a new binding for another target. A `schedule`,
    `webhook` or `case_trigger` trigger's own workflow binding cannot change:
    take the trigger offline instead. Their other bindings need the
    `trigger_targets` plan feature to go online or get a new instruction;
    taking one offline does not.

    Args:
        workspace_id: The workspace ID.
        trigger_id: The trigger ID.
        binding_id: The binding ID, from `get_trigger`.
        status: `"online"` or `"offline"`. Omit to leave unchanged.
        instruction: New instruction (agent bindings only). Omit to leave
            unchanged.

    Returns the saved binding as JSON (including `health` and `health_reason`
    when the target cannot start).
    """
    async with _triggers_service(
        workspace_id, "update trigger binding", "trigger:update"
    ) as svc:
        params = TriggerBindingUpdate(
            status=TriggerStatus(status) if status else None,
            instruction=instruction,
        )
        binding = await svc.update_binding(
            _coerce_uuid_arg(trigger_id, "trigger_id"),
            _coerce_uuid_arg(binding_id, "binding_id"),
            params,
        )
        return await svc.read_binding(binding)


@mcp.tool()
async def list_workflow_tags(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TagRead]:
    """List workflow tag definitions in a workspace.

    Returns a JSON array of tag objects with `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tags = await svc.list_tags()
            page = _paginate_items(
                [_workflow_tag_payload(tag) for tag in tags],
                tool_name="list_workflow_tags",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow tags", error=str(e))
        raise ToolError(f"Failed to list workflow tags: {e}") from None


@mcp.tool()
async def create_workflow_tag(
    workspace_id: uuid.UUID,
    name: str,
    color: str | None = None,
) -> TagRead:
    """Create a workflow tag definition.

    Args:
        workspace_id: The workspace ID.
        name: Tag display name.
        color: Optional hex color string such as `"#ff0000"`.

    Returns JSON with the created tag's `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tag = await svc.create_tag(TagCreate(name=name, color=color))
            return _workflow_tag_payload(tag)
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create workflow tag", error=str(e))
        raise ToolError(f"Failed to create workflow tag: {e}") from None


@mcp.tool()
async def update_workflow_tag(
    workspace_id: uuid.UUID,
    tag_id: str,
    name: str | None = None,
    color: str | None = None,
) -> TagRead:
    """Update a workflow tag definition.

    Args:
        workspace_id: The workspace ID.
        tag_id: Tag UUID from `list_workflow_tags`. Tag refs are also accepted.
        name: Optional new tag name.
        color: Optional new hex color string such as `"#ff0000"`.

    Returns JSON with the updated tag's `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            updated = await svc.update_tag(
                tag,
                _build_tag_update_params(name=name, color=color),
            )
            return _workflow_tag_payload(updated)
    except NoResultFound:
        raise ToolError(f"Workflow tag {tag_id!r} not found") from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workflow tag", error=str(e))
        raise ToolError(f"Failed to update workflow tag: {e}") from None


@mcp.tool()
async def delete_workflow_tag(
    workspace_id: uuid.UUID, tag_id: str
) -> MCPMessageResponse:
    """Delete a workflow tag definition.

    Args:
        workspace_id: The workspace ID.
        tag_id: Tag UUID from `list_workflow_tags`. Tag refs are also accepted.

    Returns a confirmation message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            await svc.delete_tag(tag)
            return MCPMessageResponse(
                message=f"Workflow tag {tag_id} deleted successfully"
            )
    except NoResultFound:
        raise ToolError(f"Workflow tag {tag_id!r} not found") from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete workflow tag", error=str(e))
        raise ToolError(f"Failed to delete workflow tag: {e}") from None


@mcp.tool()
async def list_tags_for_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TagRead]:
    """List tags attached to a workflow.

    Returns a JSON array of tag objects with `id`, `name`, `ref`, and `color`.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowTagsService.with_session(role=role) as svc:
            tags = await svc.list_tags_for_workflow(workflow_id)
            page = _paginate_items(
                [_workflow_tag_payload(tag) for tag in tags],
                tool_name="list_tags_for_workflow",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                filters={"workflow_id": workflow_id},
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow tags for workflow", error=str(e))
        raise ToolError(f"Failed to list workflow tags for workflow: {e}") from None


@mcp.tool()
async def add_workflow_tag(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    tag_id: uuid.UUID,
) -> MCPMessageResponse:
    """Attach an existing workflow tag definition to a workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: Workflow ID.
        tag_id: Workflow tag UUID from `list_workflow_tags`.

    Returns a confirmation message.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        tag_id = _coerce_uuid_arg(tag_id, "tag_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowTagsService.with_session(role=role) as svc:
            await svc.add_workflow_tag(workflow_id, tag_id)
            return MCPMessageResponse(
                message=f"Workflow tag {tag_id} added to workflow {workflow_id}"
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to add workflow tag", error=str(e))
        raise ToolError(f"Failed to add workflow tag: {e}") from None


@mcp.tool()
async def remove_workflow_tag(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    tag_id: uuid.UUID,
) -> MCPMessageResponse:
    """Remove a workflow tag association from a workflow.

    Args:
        workspace_id: The workspace ID.
        workflow_id: Workflow ID.
        tag_id: Workflow tag UUID from `list_workflow_tags`.

    Returns a confirmation message.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        tag_id = _coerce_uuid_arg(tag_id, "tag_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowTagsService.with_session(role=role) as svc:
            wf_tag = await svc.get_workflow_tag(workflow_id, tag_id)
            await svc.remove_workflow_tag(wf_tag)
            return MCPMessageResponse(
                message=f"Workflow tag {tag_id} removed from workflow {workflow_id}"
            )
    except NoResultFound:
        raise ToolError(
            f"Workflow tag {tag_id!r} is not attached to workflow {workflow_id}"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to remove workflow tag", error=str(e))
        raise ToolError(f"Failed to remove workflow tag: {e}") from None


# ---------------------------------------------------------------------------
# Case CRUD
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_cases(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    order_by: str | None = None,
    sort: str | None = None,
) -> CursorPaginatedResponse[CaseReadMinimal]:
    """List cases in a workspace with default sorting.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum items per page.
        cursor: Cursor for pagination.
        order_by: Column to order by. One of: created_at, updated_at,
            priority, severity, status, tasks, assignee, tags. Assignee uses
            lowercase email; tags uses the first normalized tag alphabetically.
            Missing assignees and tags sort last in either direction.
        sort: Sort direction. One of: asc, desc.

    Returns a paginated JSON array of case objects.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            result = await svc.list_cases(
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                order_by=cast(Any, order_by),
                sort=cast(Any, sort),
            )
            return result
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list cases", error=str(e))
        raise ToolError(f"Failed to list cases: {e}") from None


@mcp.tool()
async def search_cases(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    view_id: str | None = None,
    search_term: str | None = None,
    search_mode: Literal["full_text", "literal"] | None = None,
    search_columns: list[Literal["summary", "description"]] | None = None,
    short_id: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    severity: str | None = None,
    order_by: str | None = None,
    sort: Literal["asc", "desc"] | None = None,
    case_id: uuid.UUID | None = None,
    filters: dict[str, Any] | None = None,
    hierarchy: Literal["all", "top_level"] = "all",
    parent_id: uuid.UUID | None = None,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    dropdown: list[str] | None = None,
    exclude_dropdown: list[str] | None = None,
    assignee_id: list[str] | None = None,
    exclude_assignee_id: list[str] | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    created_time_of_day: dict[str, Any] | None = None,
    updated_after: datetime | None = None,
    updated_before: datetime | None = None,
    created_by: list[str] | None = None,
    created_within: dict[str, Any] | None = None,
    updated_within: dict[str, Any] | None = None,
    include_rows: bool = False,
    field_ids: list[str] | None = None,
    include_durations: bool = False,
    duration_definition_ids: list[uuid.UUID] | None = None,
    include_payload: bool = False,
    include_count: bool = True,
    cap_broad_matches: bool = False,
) -> CursorPaginatedResponse[CaseReadMinimal]:
    """Search cases with filtering and sorting.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum items per page.
        cursor: Cursor for pagination.
        view_id: Run a saved case view (UUID from list_case_views) or a
            built-in assigned_to_me view.
            The view supplies the matching criteria: ``filters`` is ANDed with
            it, and other matching arguments are rejected. Paging, result
            options, and order_by/sort still apply; order_by overrides the
            view's saved order.
        search_term: Text to search for in case summary, description, short
            ID, or case UUID.
        search_mode: Explicit full_text words/phrases or literal substring; omitted preserves legacy behavior.
        search_columns: Summary/description fields to search; omitted uses both.
        short_id: Search by exact case short ID (e.g. ``42`` or
            ``CASE-0042``).
        status: Comma-separated case statuses to filter by. Values: new,
            in_progress, on_hold, resolved, closed, unknown, other.
        priority: Comma-separated case priorities to filter by. Values:
            unknown, low, medium, high, critical, other.
        severity: Comma-separated case severities to filter by. Values:
            unknown, informational, low, medium, high, critical, fatal, other.
        order_by: Column to order by. One of: created_at, updated_at,
            priority, severity, verdict, status, tasks, assignee, tags.
            Assignee uses lowercase email; tags uses the first normalized tag
            alphabetically. Missing assignees, tags, and verdicts sort last in
            either direction.
        sort: Sort direction. One of: asc, desc.
        case_id: Exact case UUID, ANDed with all matching conditions.
        filters: Shared AND/OR/NOT JSON filter tree. Filter verdict with
            field="verdict" (e.g. op="in", value=["true_positive"], or
            op="is_null" for cases without a verdict). Tag in matches any tag,
            AND of contains requires all, NOT in excludes selected tags, and
            is_null matches untagged cases. Scalar exclusions omit unset values
            unless ORed with is_null. Payload equality uses
            field="payload.metadata.product.vendor_name", op="eq", value="Microsoft".
            Payload paths support only eq/ne/is_null. Use dot-separated literal
            keys or numeric array indices; keys containing dots are unsupported.
            Combine with and/or/not; JSON scalar types are preserved. is_null
            matches missing paths, not explicit JSON null.
        hierarchy: Return all cases or top-level cases.
        parent_id: Return sub-cases of this parent UUID.
        tags: Legacy tag IDs or refs with any-tag semantics.
        exclude_tags: Exclude cases carrying any of these tag IDs or refs.
            Untagged cases still match.
        dropdown: Legacy definition_ref:option_ref selections.
        exclude_dropdown: Exclude cases matching any of these
            definition_ref:option_ref selections. Cases without the dropdown
            still match.
        assignee_id: User UUIDs, "me", or "unassigned".
        exclude_assignee_id: Exclude cases assigned to these user UUIDs, "me",
            or "unassigned". Excluding users keeps unassigned cases unless
            "unassigned" is also excluded.
        start_time: Inclusive creation lower bound.
        end_time: Inclusive creation upper bound.
        created_time_of_day: Daily local wall-clock time-of-day window on
            created_at, e.g. {"start": "09:00", "end": "17:00",
            "timezone": "America/New_York"}. Matches [start, end); when
            start > end, wraps across midnight.
        updated_after: Inclusive update lower bound.
        updated_before: Inclusive update upper bound.
        created_by: User IDs who created the case, or "me" for you.
        created_within: Created in a window ending now, e.g.
            {"amount": 30, "unit": "day"}; units hour, day, week, month.
            Replaces start_time/end_time.
        updated_within: Updated in a window ending now. Replaces
            updated_after/updated_before.
        include_rows: Include linked table rows.
        field_ids: Include these custom field values.
        include_durations: Include durations when entitled.
        duration_definition_ids: With include_durations, compute only these
            duration definitions (a returned duration's definition_id).
            Omit to compute every definition.
        include_payload: Include payload.
        include_count: Include exact total_estimate.
        cap_broad_matches: For a full_text search in relevance order (no
            order_by) that matches more than 10,000 cases, rank only the
            10,000 newest matches. Much faster for broad keywords; older
            matches are left out. Has no effect on literal searches or column
            orders, which return every match. Pass it again with each cursor.
            Combine with include_count=False: the exact count still reads
            every match.

    Returns a paginated JSON array of case objects. Each case includes
    ``parent`` (set on sub-cases) and ``num_sub_cases``.
    """

    try:
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)

        parsed_status: list[CaseStatus] | None = None
        if status:
            parsed_status = [CaseStatus(s.strip()) for s in status.split(",")]
        parsed_priority: list[CasePriority] | None = None
        if priority:
            parsed_priority = [CasePriority(p.strip()) for p in priority.split(",")]
        parsed_severity: list[CaseSeverity] | None = None
        if severity:
            parsed_severity = [CaseSeverity(s.strip()) for s in severity.split(",")]

        check_scopes(role, "case:read")
        request = CaseSearchRequest.model_validate(
            {
                "limit": _normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                "cursor": cursor,
                "view_id": view_id,
                "search_term": search_term,
                "search_mode": search_mode,
                "search_columns": search_columns,
                "short_id": short_id,
                "case_id": case_id,
                "filters": filters,
                "status": parsed_status,
                "priority": parsed_priority,
                "severity": parsed_severity,
                "order_by": order_by,
                "sort": sort,
                "hierarchy": hierarchy,
                "parent_id": parent_id,
                "tags": tags,
                "exclude_tags": exclude_tags,
                "dropdown": dropdown,
                "exclude_dropdown": exclude_dropdown,
                "assignee_id": assignee_id,
                "exclude_assignee_id": exclude_assignee_id,
                "start_time": start_time,
                "end_time": end_time,
                "created_time_of_day": created_time_of_day,
                "updated_after": updated_after,
                "updated_before": updated_before,
                "created_by": created_by,
                "created_within": created_within,
                "updated_within": updated_within,
                "include_rows": include_rows,
                "field_ids": field_ids,
                "include_durations": include_durations,
                "duration_definition_ids": duration_definition_ids,
                "include_payload": include_payload,
                "include_count": include_count,
                "cap_broad_matches": cap_broad_matches,
            }
        )
        async with CasesService.with_session(role=role) as svc:
            return await svc.query_cases(request)
    except ScopeDeniedError as e:
        raise ToolError(
            f"Missing required scope: {', '.join(e.required_scopes)}"
        ) from e
    except (EntitlementRequired, TracecatValidationError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to search cases", error=str(e))
        raise ToolError(f"Failed to search cases: {e}") from None


def _case_view_tool_error(exc: Exception, action: str) -> ToolError:
    """Turn a case view error into the message an agent sees."""
    match exc:
        case ToolError():
            return exc
        case ScopeDeniedError():
            return ToolError(
                f"Missing required scope: {', '.join(exc.required_scopes)}"
            )
        case EntitlementRequired():
            return ToolError(
                "Case views need the case add-ons entitlement on this "
                "organization's plan"
            )
        case (
            TracecatNotFoundError()
            | TracecatAuthorizationError()
            | TracecatValidationError()
            | ValueError()
        ):
            # Pydantic's ValidationError is a ValueError: a bad view or query.
            return ToolError(str(exc))
    logger.error(f"Failed to {action}", error=str(exc))
    # Keep internal details in the log, not in the agent-facing message.
    return ToolError(f"Failed to {action}")


@mcp.tool()
async def list_case_views(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    pinned: bool = False,
    include_builtins: bool = True,
) -> CaseViewListRead:
    """List case views you can see, to run with search_cases(view_id=...).

    Saved views are personal (only you) or shared with the workspace and come
    back one page at a time in ``saved``. The read-only built-in view,
    assigned_to_me, is defined by Tracecat and comes back separately in
    ``builtins``. With ``pinned``, both lists hold only the views you pinned.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum saved views per page.
        cursor: Cursor for the next page of saved views.
        pinned: Only views you pinned to your sidebar, in pin order. Saved
            and built-in pins share one order; compare ``pin_position``.
        include_builtins: Return the built-in views in ``builtins``.

    Returns ``builtins`` and a paginated ``saved`` list. Each view has its
    ``id``, ``name``, ``visibility``, and the ``query`` it runs.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        page_params = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with CaseViewsService.with_session(role=role) as svc:
            saved = await svc.list_views(page_params, pinned_only=pinned)
            builtins = (
                await svc.list_builtins(pinned_only=pinned) if include_builtins else []
            )
            return CaseViewListRead(builtins=builtins, saved=saved)
    except Exception as e:
        raise _case_view_tool_error(e, "list case views") from e


@mcp.tool()
async def create_case_view(
    workspace_id: uuid.UUID,
    name: str,
    query: dict[str, Any] | None = None,
    visibility: CaseViewVisibility = CaseViewVisibility.PERSONAL,
    order_by: CaseSearchOrder | None = None,
    sort: CaseViewSort | None = None,
    columns: list[str] | None = None,
    layout: CaseListLayout | None = None,
) -> CaseViewRead:
    """Save a case search as a named view, to run with search_cases(view_id=...).

    Args:
        workspace_id: The workspace ID.
        name: The view's name.
        query: The matching criteria, with the same fields as search_cases,
            such as {"status": ["new"], "tags": ["phishing"],
            "created_within": {"amount": 30, "unit": "day"}}. Omit to match
            every case.
        visibility: "personal" (only you) or "workspace" (everyone in the
            workspace). Sharing with the workspace requires case:update.
        order_by: The saved sort field, such as "created_at" or "priority".
        sort: The saved sort direction.
        columns: Column IDs the cases page shows for this view.
        layout: "minimal" (rows grouped by status) or "columns" (a flat table
            with column headers). Omit to use each viewer's own layout.

    Returns the saved view, including its ``id``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        params = CaseViewCreate.model_validate(
            {
                "name": name,
                "visibility": visibility,
                "query": query or {},
                "order_by": order_by,
                "sort": sort,
                "columns": columns,
                "layout": layout,
            }
        )
        async with CaseViewsService.with_session(role=role) as svc:
            return await svc.create_view(params)
    except Exception as e:
        raise _case_view_tool_error(e, "create case view") from e


@mcp.tool()
async def update_case_view(
    workspace_id: uuid.UUID,
    view_id: str,
    changes: dict[str, Any],
) -> CaseViewRead:
    """Change, share, or unshare a saved case view you can edit.

    Args:
        workspace_id: The workspace ID.
        view_id: The saved view's ID. Built-in views cannot be changed.
        changes: Only the fields to change: name, visibility ("personal" or
            "workspace"), query, order_by, sort, columns, and layout
            ("minimal" or "columns"). query replaces the whole saved query.
            order_by, sort, columns, and layout accept null to clear them. Sharing with the workspace requires case:update.

    Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        params = CaseViewUpdate.model_validate(changes)
        async with CaseViewsService.with_session(role=role) as svc:
            return await svc.update_view(view_id, params)
    except Exception as e:
        raise _case_view_tool_error(e, "update case view") from e


@mcp.tool()
async def pin_case_view(
    workspace_id: uuid.UUID,
    view_id: str,
    position: int | None = None,
) -> CaseViewRead:
    """Pin a case view to your own sidebar.

    Args:
        workspace_id: The workspace ID.
        view_id: A saved view's ID or a built-in view ID, such as
            assigned_to_me.
        position: Where to place it among your pins, from 0. Omit to add it
            last; a view that is already pinned keeps its current place.

    Returns the view with its pin position.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        pin = CaseViewPinUpdate.model_validate({"position": position})
        async with CaseViewsService.with_session(role=role) as svc:
            return await svc.pin_view(view_id, position=pin.position)
    except Exception as e:
        raise _case_view_tool_error(e, "pin case view") from e


@mcp.tool()
async def unpin_case_view(workspace_id: uuid.UUID, view_id: str) -> MCPMessageResponse:
    """Remove a case view from your own sidebar.

    Args:
        workspace_id: The workspace ID.
        view_id: A saved view's ID or a built-in view ID.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseViewsService.with_session(role=role) as svc:
            await svc.unpin_view(view_id)
        return MCPMessageResponse(message=f"Unpinned case view {view_id}")
    except Exception as e:
        raise _case_view_tool_error(e, "unpin case view") from e


# ---------------------------------------------------------------------------
# Agent sessions, and saved views of sessions and workflow runs
# ---------------------------------------------------------------------------


class AgentSessionViewListRead(BaseModel):
    """Built-in session views, and one page of saved views, kept apart."""

    builtins: list[AgentSessionViewRead]
    saved: CursorPaginatedResponse[AgentSessionViewRead]


def _saved_view_tool_error(exc: Exception, action: str) -> ToolError:
    """Turn a session or run view error into the message an agent sees."""
    match exc:
        case ToolError():
            return exc
        case ScopeDeniedError():
            return ToolError(
                f"Missing required scope: {', '.join(exc.required_scopes)}"
            )
        case EntitlementRequired():
            return ToolError(
                "Saved session and run views need the custom views entitlement "
                "on this organization's plan"
            )
        case (
            TracecatNotFoundError()
            | TracecatAuthorizationError()
            | TracecatValidationError()
            | ValueError()
        ):
            # Pydantic's ValidationError is a ValueError: a bad view or query.
            return ToolError(str(exc))
    logger.error(f"Failed to {action}", error=str(exc))
    # Keep internal details in the log, not in the agent-facing message.
    return ToolError(f"Failed to {action}")


def _view_page_params(limit: int, cursor: str | None) -> PageParams:
    return PageParams(
        limit=_normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        ),
        cursor=cursor,
    )


@mcp.tool()
async def search_agent_sessions(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    search: str | None = None,
    status: list[AgentSessionStatusGroup] | None = None,
    entity_type: AgentSessionEntity | None = None,
    created_by: uuid.UUID | None = None,
    agent_preset_id: uuid.UUID | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    updated_after: datetime | None = None,
    updated_before: datetime | None = None,
    case_id: uuid.UUID | None = None,
    order_by: Literal["created_at", "updated_at"] | None = None,
    sort: Literal["asc", "desc"] | None = None,
) -> CursorPaginatedResponse[AgentSessionSearchItem]:
    """Search the agent sessions shown on the Sessions page.

    Each returned item includes ``status_group`` and, for trigger-started
    ``agent_preset`` sessions when the caller has ``trigger:read``, ``trigger``
    (``id``, ``name``, and ``kind`` are set only when the caller can read the
    trigger in this workspace, and are null otherwise).

    Args:
        workspace_id: The workspace ID.
        limit: Maximum items per page.
        cursor: Cursor for pagination.
        search: Case-insensitive text to find in session titles.
        status: Only sessions in one of these statuses: approval_required
            (waiting on a human approval), running, error, completed.
        entity_type: Only sessions of this type, such as workflow, case,
            copilot (workspace chat), external_channel, or agent_preset.
        created_by: Only sessions created by this user ID.
        agent_preset_id: Only sessions that run this agent preset.
        created_after: Only sessions created at or after this time.
        created_before: Only sessions created at or before this time.
        updated_after: Only sessions updated at or after this time.
        updated_before: Only sessions updated at or before this time.
        case_id: Only sessions of this case.
        order_by: created_at or updated_at. Defaults to created_at.
        sort: asc or desc. Defaults to desc.

    Returns a paginated list of sessions, each with its ``status_group`` and,
    for trigger-started ``agent_preset`` sessions when the caller has
    ``trigger:read``, ``trigger`` (``id``, ``name``, and ``kind`` are set only
    when the caller can read the trigger in this workspace, and are null
    otherwise).
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with get_async_session_context_manager() as session:
            return await AgentSessionSearchService(session, role).list_items(
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                reverse=False,
                order_by=order_by,
                sort=sort,
                search=(search.strip() or None) if search else None,
                case_id=case_id,
                statuses=set(status) if status else None,
                entity_type=entity_type,
                created_by=created_by,
                agent_preset_id=agent_preset_id,
                created_after=created_after,
                updated_after=updated_after,
                created_before=created_before,
                updated_before=updated_before,
            )
    except ScopeDeniedError as e:
        raise ToolError(
            f"Missing required scope: {', '.join(e.required_scopes)}"
        ) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to search agent sessions", error=str(e))
        raise ToolError("Failed to search agent sessions") from None


@mcp.tool()
async def list_agent_session_views(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    pinned: bool = False,
) -> AgentSessionViewListRead:
    """List views of the Sessions page you can see.

    The read-only built-in view, approval_required, is defined by Tracecat,
    needs no entitlement, and comes back in ``builtins``. Saved views are
    personal (only you) or shared with the workspace and come back one page at
    a time in ``saved``; they need the custom views entitlement, and ``saved``
    is empty without it. Pass a view's ``query`` fields to
    search_agent_sessions to run it.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum saved views per page.
        cursor: Cursor for the next page of saved views.
        pinned: Only saved views you pinned to your sidebar, in pin order.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with BuiltinAgentSessionViewsService.with_session(role=role) as svc:
            builtins = await svc.list_builtins()
        if pinned:
            builtins = [view for view in builtins if view.pinned]
        try:
            async with AgentSessionViewsService.with_session(role=role) as svc:
                saved = await svc.list_views(
                    _view_page_params(limit, cursor), pinned_only=pinned
                )
        except EntitlementRequired:
            saved = CursorPaginatedResponse[AgentSessionViewRead](
                items=[], next_cursor=None, prev_cursor=None, has_more=False
            )
        return AgentSessionViewListRead(builtins=builtins, saved=saved)
    except Exception as e:
        raise _saved_view_tool_error(e, "list agent session views") from e


@mcp.tool()
async def create_agent_session_view(
    workspace_id: uuid.UUID,
    name: str,
    query: dict[str, Any] | None = None,
    visibility: ViewVisibility = ViewVisibility.PERSONAL,
    order_by: AgentSessionViewOrder | None = None,
    sort: ViewSort | None = None,
    columns: list[str] | None = None,
) -> AgentSessionViewRead:
    """Save a filtered Sessions list as a named view.

    Needs the custom views entitlement.

    Args:
        workspace_id: The workspace ID.
        name: The view's name.
        query: The filters, such as {"status": ["error"], "entity_type":
            "workflow", "updated": {"preset": "1w"}}. Fields: search, status,
            entity_type, created_by (a user ID or "me"), agent_preset_id, and
            updated / created time windows ({"preset": "1d"|"3d"|"1w"|"1m"} or
            {"start": ..., "end": ...}). Omit to match every session.
        visibility: "personal" (only you) or "workspace" (everyone in the
            workspace). Sharing with the workspace requires agent:update.
        order_by: "updated_at" or "created_at".
        sort: "asc" or "desc".
        columns: Column IDs the Sessions page shows for this view.

    Returns the saved view, including its ``id``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        params = ViewCreate[
            AgentSessionViewQuery, AgentSessionViewOrder
        ].model_validate(
            {
                "name": name,
                "visibility": visibility,
                "query": query or {},
                "order_by": order_by,
                "sort": sort,
                "columns": columns,
            }
        )
        async with AgentSessionViewsService.with_session(role=role) as svc:
            return await svc.create_view(params)
    except Exception as e:
        raise _saved_view_tool_error(e, "create agent session view") from e


@mcp.tool()
async def update_agent_session_view(
    workspace_id: uuid.UUID,
    view_id: uuid.UUID,
    changes: dict[str, Any],
) -> AgentSessionViewRead:
    """Change, share, or unshare a saved session view you can edit.

    Needs the custom views entitlement. Built-in views cannot be changed.

    Args:
        workspace_id: The workspace ID.
        view_id: The saved view's ID.
        changes: Only the fields to change: name, visibility ("personal" or
            "workspace"), query, order_by, sort, and columns. query replaces
            the whole saved query. Sharing with the workspace requires
            agent:update.

    Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        params = ViewUpdate[
            AgentSessionViewQuery, AgentSessionViewOrder
        ].model_validate(changes)
        async with AgentSessionViewsService.with_session(role=role) as svc:
            return await svc.update_view(view_id, params)
    except Exception as e:
        raise _saved_view_tool_error(e, "update agent session view") from e


def _peer_group_tool_error(e: Exception, action: str) -> ToolError:
    """Map a peer group service error to a tool error the caller can act on."""
    match e:
        case ToolError():
            return e
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            TracecatNotFoundError()
            | TracecatAuthorizationError()
            | TracecatConflictError()
            | TracecatValidationError()
            | PaginationError()
            | ValidationError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(
                f"Failed to {action}", error_type=type(e).__name__, error=str(e)
            )
            # Keep internal details in the log, not in the agent-facing message.
            return ToolError(f"Failed to {action}")


@mcp.tool()
async def list_agent_peer_groups(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> Page[AgentPeerGroupRead]:
    """List the workspace's agent peer groups, newest first.

    A peer group lets its root agent sessions find each other and send each
    other messages. Each group has loop budgets within a rolling hour:
    ``max_turns`` caps how many peer messages the group delivers, and
    ``max_hops`` refuses a reply chain once its hop count reaches it. Hops count
    replies to peer messages, so an agent that keeps sending without receiving
    is bounded by ``max_turns`` alone.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum groups per page.
        cursor: Cursor for the next page.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            page = await svc.list_groups(
                PageParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                )
            )
            return Page(
                items=[AgentPeerGroupRead.model_validate(g) for g in page.items],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
            )
    except Exception as e:
        raise _peer_group_tool_error(e, "list agent peer groups") from None


@mcp.tool()
async def create_agent_peer_group(
    workspace_id: uuid.UUID,
    name: str,
    description: str | None = None,
    max_hops: int = DEFAULT_PEER_MAX_HOPS,
    max_turns: int = DEFAULT_PEER_MAX_TURNS,
) -> AgentPeerGroupRead:
    """Create an empty agent peer group. Needs ``agent:create``.

    Add sessions with add_agent_peer_group_member; agents in the group then get
    tools to list their peers and send them messages.

    Args:
        workspace_id: The workspace ID.
        name: The group's name, unique in the workspace.
        description: What the group is for.
        max_hops: Hop limit for one agent-to-agent message chain within an
            hour: a message whose hop count reaches it is refused (2-50).
        max_turns: Most peer messages the group may deliver within an hour
            (1-1000).

    Returns the group, including its ``id``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:create")
        params = AgentPeerGroupCreate(
            name=name,
            description=description,
            max_hops=max_hops,
            max_turns=max_turns,
        )
        async with AgentPeerGroupService.with_session(role=role) as svc:
            group = await svc.create_group(params)
            return AgentPeerGroupRead.model_validate(group)
    except Exception as e:
        raise _peer_group_tool_error(e, "create agent peer group") from None


@mcp.tool()
async def list_agent_peer_group_members(
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> Page[AgentPeerGroupMemberRead]:
    """List the agent sessions in a peer group, oldest member first.

    Args:
        workspace_id: The workspace ID.
        group_id: The peer group's ID.
        limit: Maximum members per page.
        cursor: Cursor for the next page.

    Returns a page of members with ``session_id``, ``title`` and ``created_at``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            return await svc.list_members(
                group_id,
                PageParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                ),
            )
    except Exception as e:
        raise _peer_group_tool_error(e, "list agent peer group members") from None


@mcp.tool()
async def add_agent_peer_group_member(
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    session_id: uuid.UUID,
) -> AgentPeerGroupMemberRead:
    """Add a root agent session you can act on to a peer group you own.

    Needs ``agent:execute``. Only the group's owner can add sessions to it. A session is in at most one group, and subagent
    sessions cannot join. Adding a session to its own group again is a no-op.
    The session's next turn gets the peer messaging tools.

    Args:
        workspace_id: The workspace ID.
        group_id: The peer group's ID.
        session_id: The agent session's ID.

    Returns the membership.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:execute")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            return await svc.add_member(group_id, session_id)
    except Exception as e:
        raise _peer_group_tool_error(e, "add agent peer group member") from None


@mcp.tool()
async def remove_agent_peer_group_member(
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    session_id: uuid.UUID,
) -> MCPMessageResponse:
    """Remove an agent session from a peer group.

    Needs ``agent:execute``. The group's owner can remove any member, and a
    session's owner can take their own session out. The session stays; it can no longer message the
    group, and the group can no longer message it. Add it back with
    add_agent_peer_group_member.

    Args:
        workspace_id: The workspace ID.
        group_id: The peer group's ID.
        session_id: The agent session's ID.

    Returns a confirmation message.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:execute")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            await svc.remove_member(group_id, session_id)
        return MCPMessageResponse(
            message=f"Session {session_id} removed from peer group {group_id}"
        )
    except Exception as e:
        raise _peer_group_tool_error(e, "remove agent peer group member") from None


@mcp.tool()
async def list_workflow_run_views(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
    pinned: bool = False,
) -> CursorPaginatedResponse[WorkflowRunViewRead]:
    """List saved views of the Runs page you can see.

    Saved views are personal (only you) or shared with the workspace. Needs
    the custom views entitlement. There are no built-in run views.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum views per page.
        cursor: Cursor for the next page.
        pinned: Only views you pinned to your sidebar, in pin order.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        async with WorkflowRunViewsService.with_session(role=role) as svc:
            return await svc.list_views(
                _view_page_params(limit, cursor), pinned_only=pinned
            )
    except Exception as e:
        raise _saved_view_tool_error(e, "list workflow run views") from e


@mcp.tool()
async def create_workflow_run_view(
    workspace_id: uuid.UUID,
    name: str,
    query: dict[str, Any] | None = None,
    visibility: ViewVisibility = ViewVisibility.PERSONAL,
    order_by: WorkflowRunViewOrder | None = None,
    sort: ViewSort | None = None,
    columns: list[str] | None = None,
) -> WorkflowRunViewRead:
    """Save a filtered Runs list as a named view.

    Needs the custom views entitlement.

    Args:
        workspace_id: The workspace ID.
        name: The view's name.
        query: The filters, such as {"status": ["FAILED", "TIMED_OUT"],
            "trigger": ["webhook"]}. Fields: search, relation ("all", "root",
            "child"), status, status_mode ("include" or "exclude"), trigger,
            user_id (a user ID or "me"), start_time / close_time windows
            ({"start": ..., "end": ...}), duration_gte_seconds, and
            duration_lte_seconds. Omit to match every run.
        visibility: "personal" (only you) or "workspace" (everyone in the
            workspace). Sharing with the workspace requires workflow:update.
        order_by: "start_time" or "close_time".
        sort: "asc" or "desc".
        columns: Column IDs the Runs page shows for this view.

    Returns the saved view, including its ``id``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        params = ViewCreate[WorkflowRunViewQuery, WorkflowRunViewOrder].model_validate(
            {
                "name": name,
                "visibility": visibility,
                "query": query or {},
                "order_by": order_by,
                "sort": sort,
                "columns": columns,
            }
        )
        async with WorkflowRunViewsService.with_session(role=role) as svc:
            return await svc.create_view(params)
    except Exception as e:
        raise _saved_view_tool_error(e, "create workflow run view") from e


@mcp.tool()
async def update_workflow_run_view(
    workspace_id: uuid.UUID,
    view_id: uuid.UUID,
    changes: dict[str, Any],
) -> WorkflowRunViewRead:
    """Change, share, or unshare a saved run view you can edit.

    Needs the custom views entitlement.

    Args:
        workspace_id: The workspace ID.
        view_id: The saved view's ID.
        changes: Only the fields to change: name, visibility ("personal" or
            "workspace"), query, order_by, sort, and columns. query replaces
            the whole saved query. Sharing with the workspace requires
            workflow:update.

    Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        params = ViewUpdate[WorkflowRunViewQuery, WorkflowRunViewOrder].model_validate(
            changes
        )
        async with WorkflowRunViewsService.with_session(role=role) as svc:
            return await svc.update_view(view_id, params)
    except Exception as e:
        raise _saved_view_tool_error(e, "update workflow run view") from e


@mcp.tool()
async def get_case(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> CaseFullResponse:
    """Get a specific case with full details including fields, tags, and
    description.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.

    Returns JSON with full case details, including ``parent`` (set on
    sub-cases), ``num_sub_cases`` and ``case_type`` (ref, name and the
    version the case was created with). A case with a case type only has the
    type's fields.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")

            # Get custom field values and definitions
            final_fields = await svc.fields.read_fields(case)

            # Tags
            tag_reads = [
                CaseTagRead.model_validate(tag, from_attributes=True)
                for tag in case.tags
            ]

            # Dropdown values (if entitlement active)
            dropdown_reads: list[CaseDropdownValueRead] = []
            dropdown_service = CaseDropdownValuesService(session=svc.session, role=role)
            if await dropdown_service.has_entitlement(Entitlement.CASE_ADDONS):
                dropdown_values = await dropdown_service.list_values_for_case(case_id)
                dropdown_reads = dropdown_values

            hierarchy = (await svc.hierarchy.get_hierarchy([case])).get(case.id)
            return _case_full_payload(
                case,
                fields=final_fields,
                tags=tag_reads,
                dropdown_values=dropdown_reads,
                parent=hierarchy.parent if hierarchy else None,
                num_sub_cases=hierarchy.num_sub_cases if hierarchy else 0,
                case_type=await read_case_type_ref(svc.session, case),
            )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get case", error=str(e))
        raise ToolError(f"Failed to get case: {e}") from None


@mcp.tool()
async def create_case(
    workspace_id: uuid.UUID,
    summary: str,
    description: str,
    status: str,
    priority: str,
    severity: str,
    verdict: str | None = None,
    assignee_id: uuid.UUID | None = None,
    fields: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    create_missing_tags: bool = False,
    dropdown_values: list[CaseDropdownValueInput] | None = None,
    parent_id: uuid.UUID | None = None,
    case_type: str | None = None,
) -> CaseCreatedResponse:
    """Create a new case.

    Args:
        workspace_id: The workspace ID.
        summary: Case title / summary.
        description: Case description text.
        status: Case status. Values: new, in_progress, on_hold, resolved,
            closed, unknown, other.
        priority: Case priority. Values: unknown, low, medium, high,
            critical, other.
        severity: Case severity. Values: unknown, informational, low,
            medium, high, critical, fatal, other.
        verdict: Optional case verdict. Values: unknown, false_positive,
            true_positive, disregard, suspicious, benign, test. Omit to leave
            the case without a verdict.
        assignee_id: Optional user UUID to assign the case to.
        fields: Optional custom field values object. Field names must match
            existing case field definitions from ``list_case_fields``.
        payload: Optional arbitrary case payload object.
        tags: Optional tag identifiers (IDs or refs) to add to the case.
        create_missing_tags: If true, automatically create any tags that do
            not already exist. Defaults to false.
        dropdown_values: Optional dropdown selections. Each item provides
            exactly one of `definition_id`/`definition_ref` and at most one
            of `option_id`/`option_ref` (omit both to clear). Requires the
            case add-ons entitlement.
        parent_id: Optional UUID of a top-level case to create this case
            under as a sub-case.
        case_type: Optional case type ref from ``list_case_types``. The case
            gets the type's latest version and keeps it: only the type's
            fields can be set, and its tasks come from the type. Omit for the
            default type.

    Returns JSON with a confirmation message and the created case ID.
    """

    try:
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)

        params = CaseCreate(
            summary=summary,
            description=description,
            status=CaseStatus(status),
            priority=CasePriority(priority),
            severity=CaseSeverity(severity),
            verdict=CaseVerdict(verdict) if verdict is not None else None,
            assignee_id=assignee_id,
            fields=fields,
            payload=payload,
            dropdown_values=dropdown_values,
            parent_id=parent_id,
            case_type=case_type,
        )

        async with CasesService.with_session(role=role) as svc:
            case = await svc.create_case(
                params, tags=tags or (), create_missing_tags=create_missing_tags
            )

            return CaseCreatedResponse(
                message="Case created successfully",
                id=case.id,
                short_id=case.short_id,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case", error=str(e))
        raise ToolError(f"Failed to create case: {e}") from None


@mcp.tool()
async def update_case(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    summary: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    severity: str | None = None,
    verdict: str | None = None,
    assignee_id: uuid.UUID | None = None,
    fields: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    create_missing_tags: bool = False,
    dropdown_values: list[CaseDropdownValueInput] | None = None,
) -> MCPMessageResponse:
    """Update a case. Only provided fields are changed.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        summary: New case summary.
        description: New case description.
        status: New case status. Values: new, in_progress, on_hold,
            resolved, closed, unknown, other.
        priority: New case priority. Values: unknown, low, medium, high,
            critical, other.
        severity: New case severity. Values: unknown, informational, low,
            medium, high, critical, fatal, other.
        verdict: New case verdict. Values: unknown, false_positive,
            true_positive, disregard, suspicious, benign, test, or none to
            clear the verdict.
        assignee_id: User UUID to assign the case to.
        fields: Custom field values object to update.
        payload: Arbitrary payload object.
        tags: Optional tag identifiers (IDs or refs) to set on the case.
            Replaces all existing tags.
        create_missing_tags: If true, automatically create any tags that do
            not already exist. Defaults to false.
        dropdown_values: Optional dropdown selections to apply. Each item
            provides exactly one of `definition_id`/`definition_ref` and at
            most one of `option_id`/`option_ref` (omit both to clear).
            Requires the case add-ons entitlement.

    Returns a confirmation message.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        _, role = await _resolve_workspace_role(workspace_id)

        update_kwargs: dict[str, Any] = {}
        if summary is not None:
            update_kwargs["summary"] = summary
        if description is not None:
            update_kwargs["description"] = description
        if status is not None:
            update_kwargs["status"] = CaseStatus(status)
        if priority is not None:
            update_kwargs["priority"] = CasePriority(priority)
        if severity is not None:
            update_kwargs["severity"] = CaseSeverity(severity)
        if verdict is not None:
            update_kwargs["verdict"] = (
                None if verdict == "none" else CaseVerdict(verdict)
            )
        if assignee_id is not None:
            update_kwargs["assignee_id"] = assignee_id
        if fields is not None:
            update_kwargs["fields"] = fields
        if payload is not None:
            update_kwargs["payload"] = payload
        if dropdown_values is not None:
            update_kwargs["dropdown_values"] = dropdown_values

        params = CaseUpdate(**update_kwargs)

        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id, for_update=True)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            await svc.update_case(case, params)

            if tags is not None:
                existing_tags = await svc.tags.list_tags_for_case(case_id)
                for existing_tag in existing_tags:
                    await svc.tags.remove_case_tag(case_id, existing_tag.ref)
                for tag in tags:
                    await svc.tags.add_case_tag(
                        case_id, tag, create_if_missing=create_missing_tags
                    )

            return MCPMessageResponse(message=f"Case {case_id} updated successfully")
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case", error=str(e))
        raise ToolError(f"Failed to update case: {e}") from None


@mcp.tool()
async def set_case_parent(
    workspace_id: uuid.UUID,
    case_ids: list[uuid.UUID],
    parent_id: uuid.UUID,
) -> CaseBatchResponse:
    """Group cases as sub-cases of a top-level parent case.

    Sub-cases are one level deep: the parent must be a top-level case, and a
    case that has its own sub-cases cannot be grouped. Cases already under
    another parent are moved.

    Args:
        workspace_id: The workspace ID.
        case_ids: UUIDs of the cases to group (1-1000).
        parent_id: UUID of the top-level parent case.

    Returns per-case results with ``success`` and ``error``, plus aggregate
    counts.
    """

    try:
        parsed_ids = [_coerce_uuid_arg(case_id, "case_ids") for case_id in case_ids]
        parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _validate_case_batch_ids(parsed_ids)
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            return await svc.batch_set_parent(parsed_ids, parent_id)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        EntitlementRequired,
        TracecatNotFoundError,
        TracecatValidationError,
        ValueError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to set case parent", error=str(e))
        raise ToolError(f"Failed to set case parent: {e}") from None


@mcp.tool()
async def clear_case_parent(
    workspace_id: uuid.UUID,
    case_ids: list[uuid.UUID],
) -> CaseBatchResponse:
    """Remove sub-cases from their parent case, returning them to the top
    level. Cases without a parent are left unchanged.

    Args:
        workspace_id: The workspace ID.
        case_ids: UUIDs of the sub-cases to ungroup (1-1000).

    Returns per-case results with ``success`` and ``error``, plus aggregate
    counts.
    """

    try:
        parsed_ids = [_coerce_uuid_arg(case_id, "case_ids") for case_id in case_ids]
        _validate_case_batch_ids(parsed_ids)
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            return await svc.batch_clear_parent(parsed_ids)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        EntitlementRequired,
        TracecatNotFoundError,
        TracecatValidationError,
        ValueError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to clear case parent", error=str(e))
        raise ToolError(f"Failed to clear case parent: {e}") from None


def _validate_case_batch_ids(case_ids: list[uuid.UUID]) -> None:
    if not 1 <= len(case_ids) <= 1000:
        raise ToolError("case_ids must contain between 1 and 1000 case IDs")


# ---------------------------------------------------------------------------
# Case Comments
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_case_comments(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> list[CaseCommentRead]:
    """List all comments for a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.

    Returns a JSON array of comment objects with ``id``, ``content``,
    ``user``, ``parent_id``, ``created_at``, ``updated_at``, and optional
    ``workflow`` info.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comments = await comments_svc.list_comments(case)
            return [_case_comment_payload(c) for c in comments]
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case comments", error=str(e))
        raise ToolError(f"Failed to list case comments: {e}") from None


@mcp.tool()
async def list_case_comment_threads(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> list[CaseCommentThreadRead]:
    """List comment threads for a case. Each thread contains the root comment
    and its replies.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.

    Returns a JSON array of thread objects, each with ``comment``,
    ``replies``, ``reply_count``, and ``last_activity_at``.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            threads = await comments_svc.list_comment_threads(case)
            return [_case_comment_thread_payload(t) for t in threads]
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case comment threads", error=str(e))
        raise ToolError(f"Failed to list case comment threads: {e}") from None


@mcp.tool()
async def create_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    content: str,
    parent_id: uuid.UUID | None = None,
    response_action_id: uuid.UUID | str | None = None,
) -> MCPMessageResponse:
    """Create a new comment on a case. Provide `parent_id` to reply to an
    existing comment, or `response_action_id` to run a response action from the
    comment the way a `/` command does.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        content: Comment text (up to 25 000 characters). May be empty when
            `response_action_id` is set.
        parent_id: Optional parent comment UUID for creating a reply.
        response_action_id: Optional ref or ID of a response action from
            `list_response_actions` to run with this comment as its trigger. Needs `workflow:execute`
            and the `case_addons` plan feature.

    Returns a confirmation message.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            await comments_svc.create_comment(
                case,
                CaseCommentCreate(
                    content=content,
                    parent_id=parent_id,
                    response_action_id=response_action_id,
                ),
            )
            return MCPMessageResponse(message="Comment created successfully")
    except ToolError:
        raise
    except (TracecatValidationError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case comment", error=str(e))
        raise ToolError(f"Failed to create case comment: {e}") from None


@mcp.tool()
async def update_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    comment_id: uuid.UUID,
    content: str,
) -> MCPMessageResponse:
    """Update an existing comment on a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        comment_id: Comment UUID.
        content: New comment text (1–25 000 characters).

    Returns a confirmation message.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        comment_id = _coerce_uuid_arg(comment_id, "comment_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comment = await comments_svc.get_comment_in_case(case.id, comment_id)
            if comment is None:
                raise ToolError(f"Comment {comment_id!r} not found")
            await comments_svc.update_comment(
                comment, CaseCommentUpdate(content=content)
            )
            return MCPMessageResponse(
                message=f"Comment {comment_id} updated successfully"
            )
    except ToolError:
        raise
    except (TracecatValidationError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case comment", error=str(e))
        raise ToolError(f"Failed to update case comment: {e}") from None


@mcp.tool()
async def delete_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    comment_id: uuid.UUID,
) -> MCPMessageResponse:
    """Delete a comment from a case.

    Workspace admins (``case:delete``) can delete any comment, including
    other users' comments. Deletion is a soft delete: the comment is hidden
    from the thread but kept in the database and recorded as a case event.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        comment_id: Comment UUID.

    Returns a confirmation message.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        comment_id = _coerce_uuid_arg(comment_id, "comment_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise ToolError(f"Case {case_id!r} not found")
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comment = await comments_svc.get_comment_in_case(case.id, comment_id)
            if comment is None:
                raise ToolError(f"Comment {comment_id!r} not found")
            await comments_svc.delete_comment(comment)
            return MCPMessageResponse(
                message=f"Comment {comment_id} deleted successfully"
            )
    except ToolError:
        raise
    except (
        TracecatAuthorizationError,
        TracecatValidationError,
        TracecatNotFoundError,
    ) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete case comment", error=str(e))
        raise ToolError(f"Failed to delete case comment: {e}") from None


# ---------------------------------------------------------------------------
# Case Tasks
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_case_tasks(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> list[CaseTaskResponse]:
    """List all tasks for a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.

    Returns a JSON array of task objects with ``id``, ``title``,
    ``description``, ``priority``, ``status``, ``assignee``,
    ``workflow_id``, and ``default_trigger_values``. Tasks of a case with a
    case type also carry ``position`` and ``group``, and their title and
    description are rendered from the case's current field and table values.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTasksService.with_session(role=role) as svc:
            tasks = await svc.list_tasks(case_id)
            return await _case_task_payloads(svc.session, role, tasks)
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case tasks", error=str(e))
        raise ToolError(f"Failed to list case tasks: {e}") from None


@mcp.tool()
async def get_case_task(
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
) -> CaseTaskResponse:
    """Get a specific case task by ID.

    Args:
        workspace_id: The workspace ID.
        task_id: Task UUID.

    Returns JSON with the task details.
    """

    try:
        task_id = _coerce_uuid_arg(task_id, "task_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTasksService.with_session(role=role) as svc:
            task = await svc.get_task(task_id)
            return (await _case_task_payloads(svc.session, role, [task]))[0]
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get case task", error=str(e))
        raise ToolError(f"Failed to get case task: {e}") from None


@mcp.tool()
async def create_case_task(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    title: str,
    description: str | None = None,
    priority: str = "unknown",
    status: str = "todo",
    assignee_id: uuid.UUID | None = None,
    workflow_id: MCPWorkflowUUID | None = None,
    default_trigger_values: dict[str, Any] | None = None,
    response_action_id: uuid.UUID | str | None = None,
) -> CaseTaskResponse:
    """Create a new task on a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        title: Task title (1–255 characters).
        description: Optional task description (max 1000 characters).
        priority: Task priority. Values: unknown, low, medium, high,
            critical, other. Default: unknown.
        status: Task status. Values: todo, in_progress, completed, blocked.
            Default: todo.
        assignee_id: Optional user UUID to assign the task to.
        workflow_id: Optional workflow ID to associate with the task. Can be
            a full UUID or short ID. The workflow must be a response action; see
            ``list_response_actions`` and ``create_response_action``.
        default_trigger_values: Optional default inputs for the associated
            workflow or action. Only valid when ``workflow_id`` or
            ``response_action_id`` is set.
        response_action_id: Optional ref or ID of a response action from
            ``list_response_actions``. Use this to attach a registry action. Takes precedence over
            ``workflow_id``.

    Returns JSON with the created task details.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        if workflow_id is not None:
            workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)

        params = CaseTaskCreate(
            title=title,
            description=description,
            priority=CasePriority(priority),
            status=CaseTaskStatus(status),
            assignee_id=assignee_id,
            workflow_id=workflow_id,
            response_action_id=response_action_id,
            default_trigger_values=default_trigger_values,
        )

        async with CaseTasksService.with_session(role=role) as svc:
            task = await svc.create_task(case_id, params)
            return (await _case_task_payloads(svc.session, role, [task]))[0]
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case task", error=str(e))
        raise ToolError(f"Failed to create case task: {e}") from None


@mcp.tool()
async def update_case_task(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    task_id: uuid.UUID,
    title: str | None = None,
    description: str | None = None,
    priority: str | None = None,
    status: str | None = None,
    assignee_id: uuid.UUID | None = None,
    workflow_id: MCPWorkflowUUID | None = None,
    default_trigger_values: dict[str, Any] | None = None,
    response_action_id: uuid.UUID | str | None = None,
) -> CaseTaskResponse:
    """Update a case task. Only provided fields are changed.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID (must match the task's parent case).
        task_id: Task UUID.
        title: New task title (1–255 characters).
        description: New task description (max 1000 characters).
        priority: New task priority. Values: unknown, low, medium, high,
            critical, other.
        status: New task status. Values: todo, in_progress, completed,
            blocked.
        assignee_id: User UUID to assign the task to.
        workflow_id: Workflow ID to associate with the task. The workflow
            must be a response action; see ``list_response_actions``.
        default_trigger_values: Default inputs for the workflow or action.
        response_action_id: Ref or ID of a response action from
            ``list_response_actions`` to associate with the task. Takes precedence over ``workflow_id``.

    Returns JSON with the updated task details.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        task_id = _coerce_uuid_arg(task_id, "task_id")
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        if workflow_id is not None:
            workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)

        update_kwargs: dict[str, Any] = {}
        if title is not None:
            update_kwargs["title"] = title
        if description is not None:
            update_kwargs["description"] = description
        if priority is not None:
            update_kwargs["priority"] = CasePriority(priority)
        if status is not None:
            update_kwargs["status"] = CaseTaskStatus(status)
        if assignee_id is not None:
            update_kwargs["assignee_id"] = assignee_id
        if workflow_id is not None:
            update_kwargs["workflow_id"] = workflow_id
        if response_action_id is not None:
            update_kwargs["response_action_id"] = response_action_id
        if default_trigger_values is not None:
            update_kwargs["default_trigger_values"] = default_trigger_values

        params = CaseTaskUpdate(**update_kwargs)

        async with CaseTasksService.with_session(role=role) as svc:
            existing = await svc.get_task(task_id)
            if existing.case_id != case_id:
                raise ToolError("Task not found in the specified case")
            task = await svc.update_task(task_id, params)
            return (await _case_task_payloads(svc.session, role, [task]))[0]
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case task", error=str(e))
        raise ToolError(f"Failed to update case task: {e}") from None


@mcp.tool()
async def run_case_task(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    task_id: uuid.UUID,
    inputs: dict[str, Any] | None = None,
) -> CaseTaskRunStartedResponse:
    """Run the workflow associated with a case task.

    Fetches the task's `workflow_id` and `default_trigger_values`,
    merges them with `case_id` and `task_id` context (plus any
    caller-supplied overrides), then executes the latest published version
    of the workflow.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID (must match the task's parent case).
        task_id: Task UUID. The task must have an associated
            `workflow_id`.
        inputs: Optional additional trigger inputs object that overrides the
            task's `default_trigger_values`.

    Returns JSON with `workflow_id`, `execution_id`, and a message. A task
    that runs an agent also returns `agent_session_id`.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        task_id = _coerce_uuid_arg(task_id, "task_id")
        ws_id, role = await _resolve_workspace_role(workspace_id)
        # Fetch the task and validate it belongs to the case
        async with CaseTasksService.with_session(role=role) as svc:
            task = await svc.get_task(task_id)
            if task.case_id != case_id:
                raise ToolError("Task not found in the specified case")
            if (
                response_action := task.response_action
            ) and response_action.workflow_id is None:
                # A registry action or an agent runs as a one-step workflow
                check_scopes(role, "workflow:execute")
                response = await start_run(
                    ResponseActionsService(svc.session, role=role),
                    await WorkflowExecutionsService.connect(role=role),
                    response_action,
                    case_task_run_inputs(response_action, task, inputs),
                    task=task,
                    wait_for_start=True,
                )
                return CaseTaskRunStartedResponse(
                    workflow_id=WorkflowUUID.new(response["wf_id"]),
                    execution_id=response["wf_exec_id"],
                    message=response["message"],
                    task_id=task_id,
                    agent_session_id=response.get("agent_session_id"),
                )
            if not task.workflow_id:
                raise ToolError(
                    "Task has no associated workflow or action. Set a "
                    "response_action_id on the task first using update_case_task."
                )
            wf_id = WorkflowUUID.new(task.workflow_id)

        # Build merged inputs: default_trigger_values + caller overrides + context
        merged: dict[str, Any] = {}
        if task.response_action and task.response_action.args:
            merged.update(task.response_action.args)
        if task.default_trigger_values:
            merged.update(task.default_trigger_values)
        if inputs:
            merged.update(inputs)
        # Always inject case/task context
        merged["case_id"] = str(case_id)
        merged["task_id"] = str(task_id)

        # Fetch the latest published workflow definition
        async with get_async_session_context_manager() as session:
            result = await session.execute(
                select(WorkflowDefinition)
                .where(
                    WorkflowDefinition.workflow_id == wf_id,
                    WorkflowDefinition.workspace_id == ws_id,
                )
                .order_by(WorkflowDefinition.version.desc())
            )
            defn = result.scalars().first()
            if not defn:
                raise ToolError(
                    f"No published definition found for workflow {wf_id.short()}. "
                    "Publish the workflow first using publish_workflow."
                )

            dsl_input = DSLInput(**defn.content)
            registry_lock = (
                RegistryLock.model_validate(defn.registry_lock)
                if defn.registry_lock
                else None
            )

        # Validate inputs against the workflow's expects schema
        payload = _validate_trigger_inputs_payload(
            dsl_input, merged if merged else None
        )

        async with get_async_session_context_manager() as session:
            run_text = await render_case_task_run_text(session, role, task)
            execution_id = (
                await prepare_case_response_run(
                    session, role, wf_id, case_id, response_action.id
                )
                if response_action is not None
                else None
            )
        exec_service = await WorkflowExecutionsService.connect(role=role)
        response = await exec_service.create_workflow_execution_wait_for_start(
            dsl=dsl_input,
            wf_id=wf_id,
            wf_exec_id=execution_id,
            payload=payload,
            registry_lock=registry_lock,
            correlation_id=build_case_task_correlation_id(task_id),
        )
        async with get_async_session_context_manager() as session:
            await record_case_task_run(session, task, response["wf_exec_id"], run_text)
        response_workflow_id = WorkflowUUID.new(response["wf_id"])
        return CaseTaskRunStartedResponse(
            workflow_id=response_workflow_id,
            execution_id=response["wf_exec_id"],
            message=response["message"],
            task_id=task_id,
        )
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to run case task", error=msg)
        raise ToolError(f"Failed to run case task: {msg}") from None


# ---------------------------------------------------------------------------
# Case Events (read-only)
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_case_events(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> CaseEventsWithUsers:
    """List activity events for a case. Events are system-generated audit
    entries that track every change to a case — status changes, priority
    changes, assignee changes, comments, tasks, tags, field changes, etc.

    Case response runs, pre- and post-response checks, and revert attempts
    record both a dispatch and its outcome. These events name the response
    action and execution; post-checks and reverts also name the source run.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.

    Each event has an ``actor`` saying who made it (``user``, ``agent``,
    ``service_account`` or ``system``; older events read as ``user`` when they
    recorded a user, otherwise ``unknown``) and how
    (``via``: ``workflow``, ``mcp`` or null for directly). Its ``actor_id`` is
    the user, the service account, or for a Tracecat agent its session; it is
    omitted for ``system`` and for MCP clients, which have no session. See the
    ``actor`` field descriptions. Needs ``case:read``.

    Events carry both sides of a change: ``case_created`` has a ``snapshot``
    of the new case, ``case_updated`` (summary) has ``old`` and ``new``,
    ``description_changed`` and ``case_updated`` have the ``version_id`` they
    wrote (plus ``restored_from_version_id`` for a restore; read the version
    for the description text), ``payload_changed`` has a
    JSON Patch (RFC 6902) ``patch``, ``task_updated`` lists task title,
    description and action input ``changes``, and ``duration_changed`` has
    the ``old`` and ``new`` duration record. Comment text is not in events.
    Deleting a tag, dropdown or custom field definition records the removed
    value on each case that had it. Events recorded before these fields
    existed may lack ``snapshot``, ``version_id`` or ``patch``, and a large
    ``snapshot`` payload or ``patch`` reads as a truncation stub
    (``{"truncated": true, "sha256": ..., "bytes": ...}``).

    A deleted case's events stay readable by its ID; they end with a
    ``case_deleted`` event holding the case's last ``snapshot``.

    An event an agent made, or one made via a workflow, has ``overridden_by``:
    the first person whose direct change replaced one of its values (the next
    change to that value). That person's event has ``is_override`` true.
    Deleting a case, or changing the status an agent created it with, is not
    an override. See ``list_overrides``.

    Returns JSON with ``events`` (array of event objects) and ``users``
    (array of user objects referenced by events, including user actors and
    the people agents acted for).
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseEventsService.with_session(role=role) as svc:
            return await svc.list_events_with_users(case_id)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError as e:
        raise ToolError(f"Case {case_id!r} not found") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case events", error=str(e))
        raise ToolError(f"Failed to list case events: {e}") from None


@mcp.tool()
async def get_case_state_at(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    at: datetime | None = None,
) -> CaseStateRead:
    """Rebuild a case as it was at a moment from its recorded changes.

    Starts from the snapshot taken when the case was created and applies each
    later recorded change up to ``at``, in order: status, priority, severity,
    verdict, assignee, summary, description, payload, parent, custom
    ``fields``, ``tags`` (each ``id`` and ``ref``) and ``dropdowns`` (by
    definition ID, each ``ref`` and ``option_id``). Tags and dropdowns are
    matched by ID, so renames don't split them. Custom fields are matched by
    name and field renames are not recorded, so a field renamed since keeps
    its old name in the result. Comments, tasks and attachments are not
    part of the state. Works for deleted cases
    by ID; a case deleted by ``at`` has ``deleted`` true and its last state.
    ``applied_change_ids`` lists the change lines used. Needs ``case:read``.

    Fails when the case was created after ``at``, or when its history can't
    be rebuilt: cases created before change lines were recorded, or whose
    snapshot was too large to store.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        at: The moment (ISO 8601). Defaults to now; a time without a zone is UTC.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseStateService.with_session(role=role) as svc:
            return await svc.state_at(case_id, at)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatNotFoundError, TracecatConflictError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rebuild case state", error=str(e))
        raise ToolError(f"Failed to rebuild case state: {e}") from None


# ---------------------------------------------------------------------------
# Case types
# ---------------------------------------------------------------------------


def _case_type_tool_error(e: Exception, action: str) -> ToolError:
    match e:
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            EntitlementRequired()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | TracecatConflictError()
            | PaginationError()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error_type=type(e).__name__)
            return ToolError(f"Failed to {action}: {e}")


@mcp.tool()
async def list_case_types(
    workspace_id: uuid.UUID,
    search: str | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> Page[CaseTypeReadMinimal]:
    """List the workspace's case types by ref.

    A case type sets which custom fields a case has, the tables it always
    shows, and the tasks it is created with. The built-in ``default`` type
    (every field, no tasks) is not listed.

    Args:
        workspace_id: The workspace ID.
        search: Optional text matched against the type ref and name.
        limit: Page size.
        cursor: Cursor from a previous page.

    Returns a page of case types with ``ref``, ``name``, latest ``version``
    and ``case_count``.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTypesService.with_session(role=role) as svc:
            return await svc.list_case_types(
                page=PageParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                ),
                search=search,
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_type_tool_error(e, "list case types") from e


@mcp.tool()
async def get_case_type(
    workspace_id: uuid.UUID,
    ref: str,
    version: int | None = None,
) -> CaseTypeRead:
    """Get a case type version with the custom fields its cases can set.

    Args:
        workspace_id: The workspace ID.
        ref: Case type ref from ``list_case_types``, or ``default`` for the
            built-in type that allows every field.
        version: Optional version. Defaults to the latest.

    Returns the type's ``definition`` (``fields``, ``tables``, ``task_groups``,
    ``tasks``), its ``version`` and ``latest_version``, and ``eligible_fields``:
    the definitions (id, type, options) of the fields a case of this type
    accepts in ``create_case`` and ``update_case``.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTypesService.with_session(role=role) as svc:
            return await svc.get_case_type(ref, version)
    except ToolError:
        raise
    except Exception as e:
        raise _case_type_tool_error(e, "get case type") from e


@mcp.tool()
async def create_case_type(
    workspace_id: uuid.UUID,
    ref: str,
    name: str,
    definition: CaseTypeDefinition,
    description: str | None = None,
    icon: str | None = None,
    icon_color: str | None = None,
) -> CaseTypeRead:
    """Create a case type at version 1.

    Titles and descriptions of tasks and task groups may hold
    ``${{ case.fields.<field> }}``; task descriptions may also hold
    ``${{ case.tables.<table> }}``, rendered as a Markdown table of the case's
    linked rows. Nothing else is allowed inside ``${{ }}``. Expressions are
    rendered from the case's current values on every read. Check a definition
    with ``preview_case_type`` before saving it.

    Args:
        workspace_id: The workspace ID.
        ref: Immutable slug, such as ``phishing``. Lowercase letters, digits
            and underscores.
        name: Display name, at most 64 characters.
        definition: ``fields`` (custom field IDs from ``list_case_fields``),
            ``tables`` (table names always shown on the case), ``task_groups``
            (each with ``title`` and ``tasks``) and ungrouped ``tasks``. A task
            has ``title``, optional ``description``, ``priority``,
            ``response_action`` (ref from ``list_response_actions``; an ID also works) and static
            ``args`` for it.
        description: Optional description of the type.
        icon: Optional Lucide icon as ``lucide:<icon name>``, such as
            ``lucide:shield-check``.
        icon_color: Optional hex color of the icon, such as ``#ef4444``.

    Returns the created case type, as ``get_case_type`` does.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = CaseTypeCreate(
            ref=ref,
            name=name,
            description=description,
            icon=icon,
            icon_color=icon_color,
            definition=definition,
        )
        async with CaseTypesService.with_session(role=role) as svc:
            return await svc.create_case_type(params)
    except ToolError:
        raise
    except Exception as e:
        raise _case_type_tool_error(e, "create case type") from e


@mcp.tool()
async def update_case_type(
    workspace_id: uuid.UUID,
    ref: str,
    name: str | None = None,
    description: str | None = None,
    definition: CaseTypeDefinition | None = None,
    icon: str | None = None,
    icon_color: str | None = None,
) -> CaseTypeRead:
    """Update a case type.

    A ``definition`` that differs from the latest version creates a new
    version, used by cases created from then on. Existing cases keep the
    version they were created with. ``definition`` replaces the whole
    definition; read it with ``get_case_type`` first.

    Args:
        workspace_id: The workspace ID.
        ref: Case type ref.
        name: Optional new display name.
        description: Optional new description.
        definition: Optional new definition, in the shape ``create_case_type``
            takes.
        icon: Optional new Lucide icon as ``lucide:<icon name>``.
        icon_color: Optional new hex color of the icon.

    Returns the case type at its latest version.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        update_kwargs: dict[str, Any] = {}
        if name is not None:
            update_kwargs["name"] = name
        if description is not None:
            update_kwargs["description"] = description
        if definition is not None:
            update_kwargs["definition"] = definition
        if icon is not None:
            update_kwargs["icon"] = icon
        if icon_color is not None:
            update_kwargs["icon_color"] = icon_color
        async with CaseTypesService.with_session(role=role) as svc:
            return await svc.update_case_type(ref, CaseTypeUpdate(**update_kwargs))
    except ToolError:
        raise
    except Exception as e:
        raise _case_type_tool_error(e, "update case type") from e


@mcp.tool()
async def preview_case_type(
    workspace_id: uuid.UUID,
    ref: str | None = None,
    version: int | None = None,
    definition: CaseTypeDefinition | None = None,
    case_id: uuid.UUID | None = None,
) -> CaseTypePreviewRead:
    """Render a case type's task groups and tasks without saving anything.

    Give exactly one of ``ref`` (a saved type) or ``definition`` (an unsaved
    one). Use it to test a definition before ``create_case_type`` or
    ``update_case_type``.

    Args:
        workspace_id: The workspace ID.
        ref: A saved case type to render.
        version: Optional version of the saved type. Defaults to the latest.
        definition: An unsaved definition to render.
        case_id: Optional case whose field and linked table values fill the
            expressions. Without it each expression renders as a ``{name}``
            placeholder.

    Returns every title and description as ``raw`` and ``rendered`` text with
    its ``expressions`` (and whether each resolved), plus ``problems``: the
    fields, tables and response actions the definition names that do not
    exist, each with a ``message`` and its ``path`` in the definition. An empty ``problems`` means the definition can be saved.
    """

    try:
        if case_id is not None:
            case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        params = CaseTypePreviewCreate(
            ref=ref, version=version, definition=definition, case_id=case_id
        )
        async with CaseTypesService.with_session(role=role) as svc:
            return await svc.preview(params)
    except ToolError:
        raise
    except Exception as e:
        raise _case_type_tool_error(e, "preview case type") from e


# ---------------------------------------------------------------------------
# Response actions
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_response_actions(
    workspace_id: uuid.UUID,
    search: str | None = None,
    kind: Literal["workflow", "action", "agent"] | None = None,
    defend_technique: str | None = None,
    defend_tactic: DefendTactic | None = None,
    revertible: bool | None = None,
    sort_by: Literal["name", "created_at", "updated_at"] = "name",
    descending: bool = False,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> Page[ResponseActionRead]:
    """List response actions: the workflows, registry actions and agents that
    case tasks and comment slash commands may run.

    Args:
        workspace_id: The workspace ID.
        search: Optional text matched against ref, title, workflow alias and
            action name.
        kind: Optional filter: ``workflow``, ``action`` or ``agent``.
        defend_technique: Optional MITRE D3FEND technique ID such as
            ``D3-NI``. Also matches the techniques below it in the D3FEND tree.
        defend_tactic: Optional D3FEND tactic such as ``Isolate`` or ``Evict``.
        revertible: Optional filter. True lists the response actions that have
            a revert, false the ones that have none.
        sort_by: Sort field. Default: name.
        descending: Sort descending. Default: false.
        limit: Page size.
        cursor: Cursor from a previous page.

    Returns a page of response actions with ``id``, ``ref``, ``kind``, ``title``,
    ``workflow_id``, ``action_name`` or ``agent`` (an agent preset's slug, with
    its ``prompt``), default ``args``, ``classification`` (``defend``
    techniques, each with ``id``, ``name``, ``tactic`` and ``url``), ``revert``
    and ``check`` (each the ``workflow_id`` or ``action_name`` it calls with
    its ``args``, or the ``agent`` it runs with its ``prompt``, or null),
    ``revertible`` and ``task_count``.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with ResponseActionsService.with_session(role=role) as svc:
            return await svc.list_response_actions(
                page=PageParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                ),
                search=search,
                kind=ResponseActionKind(kind) if kind else None,
                defend_technique=defend_technique.strip().upper()
                if defend_technique
                else None,
                defend_tactic=defend_tactic,
                revertible=revertible,
                sort_by=ResponseActionSortBy(sort_by),
                descending=descending,
            )
    except ToolError:
        raise
    except (ValueError, PaginationError, TracecatValidationError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list response actions", error_type=type(e).__name__)
        raise ToolError(f"Failed to list response actions: {e}") from None


@mcp.tool()
async def create_response_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID | None = None,
    action_name: str | None = None,
    args: dict[str, Any] | None = None,
    icon: str | None = None,
    icon_color: str | None = None,
    title: str | None = None,
    description: str | None = None,
    classification: ResponseActionClassification | None = None,
    ref: str | None = None,
    revert: ResponseActionCall | None = None,
    check: ResponseActionCall | None = None,
    agent: str | None = None,
    prompt: str | None = None,
) -> ResponseActionRead:
    """Add a workflow, registry action or agent to the workspace's response actions.

    Only response actions can be attached to case tasks or run from comment
    slash commands. Provide exactly one of ``workflow_id``, ``action_name``
    or ``agent``.

    An agent is an agent preset, which holds its instructions, skills, tools
    and the tools that need approval. A run of it starts a session of the
    agent with the ``prompt``, listed in the case's Agent sessions when a case
    task started it. The run returns what ``ai.preset_agent`` returns in a
    workflow: the agent's answer is in ``output``, next to ``session_id``,
    ``duration`` and ``usage``. A tool call that needs approval pauses the run
    until it is approved or denied in the session.

    Args:
        workspace_id: The workspace ID.
        workflow_id: Workflow ID (short or full format) to add.
        action_name: Registry action name to add, such as
            ``tools.slack.post_message``. UDFs and templates both work.
        args: Optional inputs the response action runs with. For an action
            they are its arguments, and values may use
            ``${{ TRIGGER.<field> }}`` to read the inputs given at run time.
            For a workflow they are the base of its trigger payload.
        icon: Optional custom icon for a workflow: ``lucide:<icon name>`` such
            as ``lucide:shield-check``, or ``logo:<icon key>`` such as
            ``logo:tools.slack``. Actions always use their registry icon,
            and agents the agent icon.
        icon_color: Optional hex color such as ``#ef4444`` for a ``lucide:`` icon.
        title: Optional display title. Defaults to the title of the workflow or
            registry action.
        description: Optional description. Defaults to the description of the
            workflow or registry action.
        classification: Optional security framework IDs the response action
            maps to, one list per framework, such as ``{"defend": ["D3-NI"]}``
            for MITRE D3FEND techniques. Find IDs with
            ``list_defend_techniques``.
        ref: Optional slug that case types, case tasks and other tools name
            the response action by, such as ``isolate_host``. Lowercase
            letters, digits and underscores, starting with a letter. Defaults
            to one built from the workflow's alias or the title.
        revert: Optional workflow, registry action or agent that undoes a
            run of this one: exactly one of ``workflow_id`` or
            ``action_name`` plus ``args``, or ``agent`` plus ``prompt``. The
            args or the prompt may read the run being reverted:
            ``${{ TRIGGER.<field> }}`` is what it was started with and
            ``${{ RUN.result.<field> }}`` what it returned. For an action
            they are its arguments; for a workflow its trigger inputs, which
            default to the reverted run's inputs. A run of an agent returns
            its answer in ``${{ RUN.result.output }}``.
        check: Optional workflow, registry action or agent that checks a run
            of this one, before it starts or after it finished, such as one
            that looks the target up: exactly one of ``workflow_id`` or
            ``action_name`` plus ``args``, or ``agent`` plus ``prompt``. The
            args or the prompt may read the inputs of the run from
            ``${{ TRIGGER.<field> }}`` and what a finished run returned from
            ``${{ RUN.result.<field> }}``. ``RUN.result`` is empty in a check
            before the run, so fall back to the inputs:
            ``${{ RUN.result.snapshot_id || TRIGGER.snapshot_id }}``.
        agent: Slug of the agent preset to add, from ``list_agent_presets``.
            Requires ``prompt`` and takes no ``args``.
        prompt: What the agent is asked to do. It may read the inputs given
            at run time, such as ``${{ TRIGGER.host }}``.

    Returns JSON with the created response action.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = ResponseActionCreate(
            workflow_id=WorkflowUUID.new(workflow_id) if workflow_id else None,
            action_name=action_name,
            agent=agent,
            prompt=prompt,
            args=args,
            icon=icon,
            icon_color=icon_color,
            title=title,
            description=description,
            classification=classification,
            ref=ref,
            revert=revert,
            check=check,
        )
        async with ResponseActionsService.with_session(role=role) as svc:
            response_action = await svc.create_response_action(params)
            return (await svc.to_read([response_action]))[0]
    except ToolError:
        raise
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatConflictError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create response action", error_type=type(e).__name__)
        raise ToolError(f"Failed to create response action: {e}") from None


@mcp.tool()
async def update_response_action(
    workspace_id: uuid.UUID,
    response_action_id: uuid.UUID | str,
    args: dict[str, Any] | None = None,
    icon: str | None = None,
    icon_color: str | None = None,
    title: str | None = None,
    description: str | None = None,
    classification: ResponseActionClassification | None = None,
    ref: str | None = None,
    revert: ResponseActionCall | None = None,
    check: ResponseActionCall | None = None,
    remove_revert: bool = False,
    remove_check: bool = False,
    agent: str | None = None,
    prompt: str | None = None,
) -> ResponseActionRead:
    """Update a response action's ref, title, description, default arguments,
    agent, prompt, icon, security framework classification, revert or check.

    Fields left out keep their current value. Changing the ref fails while a
    case type or case task uses the response action.

    Args:
        workspace_id: The workspace ID.
        response_action_id: Ref or ID of the response action, from
            ``list_response_actions``.
        args: New inputs: an action's arguments, or the base of a workflow's
            trigger payload. Pass an empty
            object to clear them. Omit to keep the current arguments.
        icon: Custom icon for a workflow: ``lucide:<icon name>`` or
            ``logo:<icon key>``. Pass an empty string to remove it. Omit to
            keep the current icon.
        icon_color: Hex color such as ``#ef4444`` for a ``lucide:`` icon. Pass
            an empty string to remove it. Omit to keep the current color.
        title: Display title. Pass an empty string to restore the title of the
            workflow or registry action. Omit to keep the current title.
        description: Description. Pass an empty string to restore the default.
            Omit to keep the current description.
        classification: Security framework IDs, one list per framework, such
            as ``{"defend": ["D3-NI"]}`` for MITRE D3FEND techniques. Each
            framework that is set replaces its current list; pass an empty
            list to clear it. Omit to keep the current classification.
        ref: New slug that case types, case tasks and other tools name the
            response action by. Omit to keep the current ref.
        revert: Workflow, registry action or agent that undoes a run of this
            one: exactly one of ``workflow_id`` or ``action_name`` plus
            ``args``, or ``agent`` plus ``prompt``, that may read
            ``${{ TRIGGER.<field> }}`` and ``${{ RUN.result.<field> }}``.
            Replaces the current one as a whole. Omit to keep the current one.
        check: Workflow, registry action or agent that checks a run of this
            one, before it starts or after it finished: exactly one of
            ``workflow_id`` or ``action_name`` plus ``args``, or ``agent``
            plus ``prompt``, that may read ``${{ TRIGGER.<field> }}`` and
            ``${{ RUN.result.<field> }}``, which is empty in a check before
            the run. Replaces the current one as a whole. Omit to keep the
            current one.
        remove_revert: True removes the revert. Not allowed with ``revert``.
        remove_check: True removes the check. Not allowed with
            ``check``.
        agent: Slug of another agent preset to run, for a response action
            that runs an agent. Omit to keep the current agent.
        prompt: New prompt, for a response action that runs an agent. Omit to
            keep the current prompt.

    Returns JSON with the updated response action.
    """

    try:
        if (remove_revert and revert is not None) or (
            remove_check and check is not None
        ):
            raise ToolError("Set a revert or check, or remove it, not both")
        _, role = await _resolve_workspace_role(workspace_id)
        async with ResponseActionsService.with_session(role=role) as svc:
            update: dict[str, Any] = {}
            if args is not None:
                update["args"] = args or None
            if title is not None:
                update["title"] = title.strip() or None
            if description is not None:
                update["description"] = description.strip() or None
            if icon is not None:
                update["icon"] = icon or None
            if icon_color is not None:
                update["icon_color"] = icon_color or None
            if classification is not None:
                update["classification"] = classification
            if ref is not None:
                update["ref"] = ref
            if revert is not None or remove_revert:
                update["revert"] = revert
            if check is not None or remove_check:
                update["check"] = check
            if agent is not None:
                update["agent"] = agent
            if prompt is not None:
                update["prompt"] = prompt
            response_action = await svc.update_response_action(
                response_action_id, ResponseActionUpdate(**update)
            )
            return (await svc.to_read([response_action]))[0]
    except ToolError:
        raise
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatConflictError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update response action", error_type=type(e).__name__)
        raise ToolError(f"Failed to update response action: {e}") from None


@mcp.tool()
async def check_response_action_run(
    workspace_id: uuid.UUID,
    response_action_id: uuid.UUID | str,
    inputs: dict[str, Any] | None = None,
    case_task_id: uuid.UUID | None = None,
    execution_id: str | None = None,
) -> WorkflowRunStartedResponse:
    """Check a run of a response action by running its check.

    The check is the workflow, action or agent the response action names as
    its ``check``, such as a check that the target exists. Its ``args`` or
    ``prompt`` read the inputs of the run from ``TRIGGER`` and what a finished
    run returned from ``RUN.result``. Read what the check found from its
    execution. A check is advisory: a later run is not bound to what it saw.

    Without ``execution_id`` the check runs before a run: ``TRIGGER`` is the
    inputs the run would start with, ``RUN.result`` is empty, and the run
    itself is not started. With ``execution_id`` the check runs after that
    completed run: ``TRIGGER`` is the inputs it started with and
    ``RUN.result`` is what it returned.

    Args:
        workspace_id: The workspace ID.
        response_action_id: Ref or ID of the response action, from
            ``list_response_actions``. It must have a ``check``.
        inputs: Inputs the run would start with. Not allowed with
            ``execution_id``.
        case_task_id: Optional case task the run would be for. Its saved
            inputs apply and the check is listed under it. Not allowed with
            ``execution_id``.
        execution_id: Optional completed run of this response action to
            check. A revert or a check cannot be checked. The check is listed
            under the case task the run was started from.

    Returns JSON with the workflow ID and execution ID of the check run, and
    ``agent_session_id`` when the check is an agent.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:execute")
        async with ResponseActionsService.with_session(role=role) as svc:
            executions = await WorkflowExecutionsService.connect(role=role)
            response = await start_check_run(
                svc,
                executions,
                response_action_id,
                ResponseActionCheckRunCreate(
                    inputs=inputs,
                    case_task_id=case_task_id,
                    wf_exec_id=execution_id,
                ),
            )
            return WorkflowRunStartedResponse(
                workflow_id=WorkflowUUID.new(response["wf_id"]),
                execution_id=response["wf_exec_id"],
                message=response["message"],
                agent_session_id=response.get("agent_session_id"),
            )
    except ToolError:
        raise
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatConflictError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to check response action run", error_type=type(e).__name__)
        raise ToolError(f"Failed to check response action run: {e}") from None


@mcp.tool()
async def revert_response_action_run(
    workspace_id: uuid.UUID,
    execution_id: str,
) -> WorkflowRunStartedResponse:
    """Revert a completed run of a response action by running its revert.

    The revert is the workflow, action or agent the response action names as
    its ``revert``. Its ``args`` or ``prompt`` read the run: ``TRIGGER`` is what the run was
    started with and ``RUN.result`` is what it returned. A revert workflow
    without args starts with the run's inputs. A run started from a case task is reverted on that
    task. A run can be reverted once; a revert that failed can be retried.

    Args:
        workspace_id: The workspace ID.
        execution_id: Execution ID of the run to revert, from
            ``list_workflow_executions`` or ``run_case_task``. Its response
            action must have a revert (``revertible`` in
            ``list_response_actions``), and the run must not itself be a
            revert or a check.

    Returns JSON with the workflow ID and execution ID of the revert run, and
    ``agent_session_id`` when the revert is an agent.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:execute")
        async with ResponseActionsService.with_session(role=role) as svc:
            executions = await WorkflowExecutionsService.connect(role=role)
            response = await start_revert_run(svc, executions, execution_id)
            return WorkflowRunStartedResponse(
                workflow_id=WorkflowUUID.new(response["wf_id"]),
                execution_id=response["wf_exec_id"],
                message=response["message"],
                agent_session_id=response.get("agent_session_id"),
            )
    except ToolError:
        raise
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatConflictError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(
            "Failed to revert response action run", error_type=type(e).__name__
        )
        raise ToolError(f"Failed to revert response action run: {e}") from None


@mcp.tool()
async def list_response_action_runs(
    workspace_id: uuid.UUID,
    status: list[WorkflowExecutionStatusLiteral] | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> MCPPaginatedResponse[WorkflowExecutionSummaryResponse]:
    """List runs started from case tasks, newest first.

    These are the runs of response actions across the workspace, with their
    reverts and checks. Inspect one with ``get_workflow_execution``, revert a
    completed one with ``revert_response_action_run``.

    Args:
        workspace_id: The workspace ID.
        status: Optional run statuses to keep, such as ``RUNNING``,
            ``COMPLETED`` or ``FAILED``.
        limit: Maximum number of runs to return (1-100, default 20).
        cursor: Cursor from a previous page.

    Returns a page of runs with id, run_id, status, start_time, close_time,
    trigger_type, and execution_type.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        limit = _normalize_limit(limit, default=20, max_limit=100)
        exec_service = await WorkflowExecutionsService.connect(role=role)
        executions = await exec_service.list_executions_paginated(
            pagination=CursorPaginationParams(limit=limit, cursor=cursor),
            statuses=set(status) if status else None,
            execution_types={ExecutionType.PUBLISHED},
            exclude_workflow_types=set(WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES),
            correlation_kind=CASE_TASK_CORRELATION_KIND,
        )
        return MCPPaginatedResponse[WorkflowExecutionSummaryResponse](
            items=[build_execution_summary(e) for e in executions.items],
            next_cursor=executions.next_cursor,
            prev_cursor=executions.prev_cursor,
            has_more=executions.has_more,
            has_previous=executions.has_previous,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list response action runs", error_type=type(e).__name__)
        raise ToolError(f"Failed to list response action runs: {e}") from None


@mcp.tool()
async def list_defend_techniques(
    workspace_id: uuid.UUID,
    tactic: DefendTactic | None = None,
    search: str | None = None,
) -> DefendCatalogRead:
    """List MITRE D3FEND techniques for tagging response actions.

    Reads the D3FEND catalog bundled with Tracecat, so no network access is
    needed. Use the IDs with ``create_response_action``,
    ``update_response_action`` and the ``list_response_actions`` filters.

    Args:
        workspace_id: The workspace ID.
        tactic: Optional D3FEND tactic: ``Model``, ``Harden``, ``Detect``,
            ``Isolate``, ``Deceive``, ``Evict`` or ``Restore``.
        search: Optional text matched against technique ID and name.

    Returns JSON with the catalog ``version`` and ``techniques`` in D3FEND
    matrix order, each with ``id``, ``name``, ``tactic``, ``parent_id`` and
    ``url``.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        if not has_scope(role.scopes or frozenset(), "case:read"):
            raise ToolError("Missing required scope: case:read")
        return list_defend(tactic=tactic, search=search)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list D3FEND techniques", error_type=type(e).__name__)
        raise ToolError(f"Failed to list D3FEND techniques: {e}") from None


# ---------------------------------------------------------------------------
# Case Tags & Fields (existing tools follow)
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_case_tags(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseTagRead]:
    """List case tag definitions in a workspace.

    Returns a JSON array of tag objects with `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tags = await svc.list_workspace_tags()
            page = _paginate_items(
                [_case_tag_payload(tag) for tag in tags],
                tool_name="list_case_tags",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case tags", error=str(e))
        raise ToolError(f"Failed to list case tags: {e}") from None


@mcp.tool()
async def create_case_tag(
    workspace_id: uuid.UUID,
    name: str,
    color: str | None = None,
) -> CaseTagRead:
    """Create a case tag definition.

    Args:
        workspace_id: The workspace ID.
        name: Tag display name.
        color: Optional hex color string such as `"#ff0000"`.

    Returns JSON with the created tag's `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.create_tag(TagCreate(name=name, color=color))
            return _case_tag_payload(tag)
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case tag", error=str(e))
        raise ToolError(f"Failed to create case tag: {e}") from None


@mcp.tool()
async def update_case_tag(
    workspace_id: uuid.UUID,
    tag_id: str,
    name: str | None = None,
    color: str | None = None,
) -> CaseTagRead:
    """Update a case tag definition.

    Args:
        workspace_id: The workspace ID.
        tag_id: Case tag UUID or ref from `list_case_tags`.
        name: Optional new tag name.
        color: Optional new hex color string such as `"#ff0000"`.

    Returns JSON with the updated tag's `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            updated = await svc.update_tag(
                tag,
                _build_tag_update_params(name=name, color=color),
            )
            return _case_tag_payload(updated)
    except NoResultFound:
        raise ToolError(f"Case tag {tag_id!r} not found") from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case tag", error=str(e))
        raise ToolError(f"Failed to update case tag: {e}") from None


@mcp.tool()
async def delete_case_tag(workspace_id: uuid.UUID, tag_id: str) -> MCPMessageResponse:
    """Delete a case tag definition.

    Args:
        workspace_id: The workspace ID.
        tag_id: Case tag UUID or ref from `list_case_tags`.

    Returns a confirmation message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            await svc.delete_tag(tag)
            return MCPMessageResponse(message=f"Case tag {tag_id} deleted successfully")
    except NoResultFound:
        raise ToolError(f"Case tag {tag_id!r} not found") from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete case tag", error=str(e))
        raise ToolError(f"Failed to delete case tag: {e}") from None


@mcp.tool()
async def list_tags_for_case(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseTagRead]:
    """List tags attached to a case.

    Returns a JSON array of tag objects with `id`, `name`, `ref`, and `color`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tags = await svc.list_tags_for_case(case_id)
            page = _paginate_items(
                [_case_tag_payload(tag) for tag in tags],
                tool_name="list_tags_for_case",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                filters={"case_id": case_id},
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case tags for case", error=str(e))
        raise ToolError(f"Failed to list case tags for case: {e}") from None


@mcp.tool()
async def add_case_tag(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    tag_identifier: str,
) -> CaseTagRead:
    """Attach a case tag to a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        tag_identifier: Case tag UUID, ref, or free-form name that resolves to an
            existing tag definition. Resolution order is UUID, then exact ref, then
            slugified free-form name. Create the tag first with `create_case_tag`
            if needed.

    Returns JSON for the added tag with `id`, `name`, `ref`, and `color`.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.add_case_tag(case_id, tag_identifier)
            return _case_tag_payload(tag)
    except NoResultFound as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to add case tag", error=str(e))
        raise ToolError(f"Failed to add case tag: {e}") from None


@mcp.tool()
async def remove_case_tag(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    tag_identifier: str,
) -> MCPMessageResponse:
    """Remove a case tag association from a case.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        tag_identifier: Case tag UUID, ref, or free-form name. Resolution order is
            UUID, then exact ref, then slugified free-form name.

    Returns a confirmation message.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseTagsService.with_session(role=role) as svc:
            await svc.remove_case_tag(case_id, tag_identifier)
            return MCPMessageResponse(
                message=f"Case tag {tag_identifier} removed from case {case_id}"
            )
    except (NoResultFound, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to remove case tag", error=str(e))
        raise ToolError(f"Failed to remove case tag: {e}") from None


def _notification_tool_error(action: str, exc: Exception) -> ToolError:
    """Map a notification or subscription service error to a ToolError.

    Unexpected errors are logged; only a generic message reaches the client.
    """
    match exc:
        case ToolError():
            return exc
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(exc.missing_scopes)}")
        case (
            TracecatNotFoundError()
            | TracecatAuthorizationError()
            | TracecatValidationError()
            | MessageRateLimitError()
            | ValidationError()
        ):
            return ToolError(str(exc))
        case _:
            logger.error(
                f"Failed to {action}", error_type=type(exc).__name__, error=str(exc)
            )
            return ToolError(f"Failed to {action}")


@mcp.tool()
async def get_subscription(
    workspace_id: uuid.UUID,
    resource_type: NotificationResourceType,
    resource_id: uuid.UUID,
) -> MySubscriptionRead:
    """Get your subscription to a case, workflow or agent preset.

    `state` is `subscribed`, `muted`, or null when you have neither followed
    nor muted the resource. Needs the resource type's read scope.

    Args:
        workspace_id: The workspace ID.
        resource_type: `case`, `workflow` or `agent_preset`.
        resource_id: The resource's ID.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        resource = ResourceRef(
            resource_type=resource_type,
            resource_id=_coerce_uuid_arg(resource_id, "resource_id"),
        )
        async with NotificationSubscriptionService.with_session(role=role) as svc:
            return await svc.get_mine(resource)
    except Exception as e:
        raise _notification_tool_error("get subscription", e) from None


@mcp.tool()
async def set_subscription(
    workspace_id: uuid.UUID,
    resource_type: NotificationResourceType,
    resource_id: uuid.UUID,
    state: SubscriptionState,
) -> MySubscriptionRead:
    """Subscribe to, or mute, a case, workflow or agent preset as yourself.

    `subscribed` follows the resource. `muted` stops notifications sent to its
    subscribers and keeps automatic subscriptions from turning back on. Either
    can be changed again later. Needs the resource type's read scope.

    Args:
        workspace_id: The workspace ID.
        resource_type: `case`, `workflow` or `agent_preset`.
        resource_id: The resource's ID.
        state: `subscribed` or `muted`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        resource = ResourceRef(
            resource_type=resource_type,
            resource_id=_coerce_uuid_arg(resource_id, "resource_id"),
        )
        async with NotificationSubscriptionService.with_session(role=role) as svc:
            return await svc.set_mine(resource, state)
    except Exception as e:
        raise _notification_tool_error("set subscription", e) from None


@mcp.tool()
async def list_subscribers(
    workspace_id: uuid.UUID,
    resource_type: NotificationResourceType,
    resource_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[SubscriberRead]:
    """List the users subscribed to a case, workflow or agent preset.

    Returns `user_id`, `reason` and `created_at` per subscriber, oldest first.
    Muted users are not listed. Needs the resource type's read scope.

    Args:
        workspace_id: The workspace ID.
        resource_type: `case`, `workflow` or `agent_preset`.
        resource_id: The resource's ID.
        limit: Maximum subscribers per page.
        cursor: Continuation cursor from a previous page.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        resource = ResourceRef(
            resource_type=resource_type,
            resource_id=_coerce_uuid_arg(resource_id, "resource_id"),
        )
        async with NotificationSubscriptionService.with_session(role=role) as svc:
            page = await svc.list_subscribers(
                resource, _view_page_params(limit, cursor)
            )
        return MCPPaginatedResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _notification_tool_error("list subscribers", e) from None


@mcp.tool()
async def list_notifications(
    org_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    unread_only: bool = False,
    archived: bool = False,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[NotificationRead]:
    """List your notifications across the organization's workspaces, newest first.

    Args:
        org_id: The organization. Needed only if you belong to several.
        workspace_id: Only notifications from this workspace.
        unread_only: Only notifications you have not read.
        archived: List archived notifications instead of the inbox.
        limit: Maximum notifications per page.
        cursor: Continuation cursor from a previous page.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationInboxService.with_session(role=role) as svc:
            page = await svc.list_notifications(
                _view_page_params(limit, cursor),
                workspace_id=workspace_id,
                unread_only=unread_only,
                archived=archived,
            )
        return MCPPaginatedResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _notification_tool_error("list notifications", e) from None


@mcp.tool()
async def get_unread_notification_count(
    org_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> UnreadCount:
    """Count your unread notifications.

    Args:
        org_id: The organization. Needed only if you belong to several.
        workspace_id: Only count notifications from this workspace.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationInboxService.with_session(role=role) as svc:
            return UnreadCount(count=await svc.unread_count(workspace_id=workspace_id))
    except Exception as e:
        raise _notification_tool_error("count notifications", e) from None


@mcp.tool()
async def update_notifications(
    notification_ids: list[uuid.UUID],
    read: bool | None = None,
    archived: bool | None = None,
    org_id: uuid.UUID | None = None,
) -> MCPMessageResponse:
    """Mark notifications read or unread, or archive or restore them.

    Every listed notification gets the given `read` and `archived` values,
    all or none. Archiving can be undone with `archived=false`.

    Args:
        notification_ids: The notifications to change.
        read: Mark read (true) or unread (false).
        archived: Archive (true) or restore (false).
        org_id: The organization. Needed only if you belong to several.
    """
    try:
        role = await _resolve_org_role(org_id)
        params = NotificationUpdate(read=read, archived=archived)
        ids = [
            _coerce_uuid_arg(notification_id, "notification_ids")
            for notification_id in notification_ids
        ]
        if not ids:
            raise ToolError("notification_ids is empty")
        async with NotificationInboxService.with_session(role=role) as svc:
            updated = await svc.update_notifications(ids, params)
        return MCPMessageResponse(message=f"Updated {len(updated)} notifications")
    except Exception as e:
        raise _notification_tool_error("update notifications", e) from None


@mcp.tool()
async def mark_all_notifications_read(
    workspace_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
) -> MCPMessageResponse:
    """Mark every unread notification in your inbox read.

    Args:
        workspace_id: Only notifications from this workspace.
        org_id: The organization. Needed only if you belong to several.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationInboxService.with_session(role=role) as svc:
            count = await svc.mark_all_read(workspace_id=workspace_id)
        return MCPMessageResponse(message=f"Marked {count} notifications read")
    except Exception as e:
        raise _notification_tool_error("mark notifications read", e) from None


@mcp.tool()
async def get_notification_preferences(
    org_id: uuid.UUID | None = None,
) -> list[NotificationPreferenceRead]:
    """List every notification type and whether you receive it.

    Args:
        org_id: The organization. Needed only if you belong to several.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationPreferencesService.with_session(role=role) as svc:
            return await svc.list_preferences()
    except Exception as e:
        raise _notification_tool_error("get notification preferences", e) from None


@mcp.tool()
async def set_notification_preference(
    type_key: str,
    enabled: bool,
    org_id: uuid.UUID | None = None,
) -> NotificationPreferenceRead:
    """Turn one notification type on or off for yourself.

    Args:
        type_key: The notification type, such as `message`. See
            `get_notification_preferences`.
        enabled: Whether to receive it.
        org_id: The organization. Needed only if you belong to several.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationPreferencesService.with_session(role=role) as svc:
            return await svc.set_preference(type_key, enabled)
    except Exception as e:
        raise _notification_tool_error("set notification preference", e) from None


@mcp.tool()
async def send_notification(
    workspace_id: uuid.UUID,
    title: str,
    body: str | None = None,
    link: str | None = None,
    user_ids: list[uuid.UUID] | None = None,
    to_workspace: bool = False,
) -> MCPMessageResponse:
    """Send an in-app notification to workspace members.

    Set either `user_ids` or `to_workspace`. Sending to every member needs the
    `notification:broadcast` scope; any message needs `workspace:read`. Each
    sender may send 30 messages per minute in a workspace.

    Args:
        workspace_id: The workspace ID.
        title: Short title shown in the inbox, up to 255 characters.
        body: Optional longer text, up to 2,000 characters.
        link: Optional Tracecat page path under `/workspaces/` or
            `/organization/`, such as
            `/workspaces/{workspace_id}/cases/{case_id}`. Links to other sites
            are rejected.
        user_ids: IDs of the workspace members to notify.
        to_workspace: Notify every member of the workspace instead.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = MessageCreate(
            title=title,
            body=body,
            link=link,
            user_ids=user_ids or [],
            to_workspace=to_workspace,
        )
        async with NotificationSendService.with_session(role=role) as svc:
            await svc.send_message(params)
        return MCPMessageResponse(message="Notification queued")
    except Exception as e:
        raise _notification_tool_error("send notification", e) from None


@mcp.tool()
async def list_case_fields(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseFieldReadMinimal]:
    """List case field definitions in a workspace.

    Returns a JSON array of field objects with `name` (the field name used by
    `update_case_field` and case `fields`), `id` (alias of `name`),
    `display_name`, `type`, `description`, `nullable`, `default`, `reserved`,
    `options`, and optional `kind`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseFieldsService.with_session(role=role) as svc:
            page = _paginate_items(
                await svc.list_field_definitions(),
                tool_name="list_case_fields",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case fields", error=str(e))
        raise ToolError(f"Failed to list case fields: {e}") from None


@mcp.tool()
async def create_case_field(
    workspace_id: uuid.UUID,
    name: str,
    type: str,
    display_name: str | None = None,
    kind: str | None = None,
    options: list[str] | None = None,
) -> MCPMessageResponse:
    """Create a case field definition.

    Supports optional create-only `kind`: `LONG_TEXT` requires `type="TEXT"`
    and `URL` requires `type="JSONB"`.

    Args:
        workspace_id: The workspace ID.
        name: Field name / column id. Schema: string matching
            `^[a-zA-Z_][a-zA-Z0-9_]*$`.
        display_name: Optional human-readable field name. Defaults to `name`.
        type: Uppercase SqlType value: TEXT, INTEGER, NUMERIC, DATE, BOOLEAN,
            TIMESTAMPTZ, JSONB, SELECT, or MULTI_SELECT.
        kind: Optional semantic kind. Valid values: LONG_TEXT and URL.
            LONG_TEXT requires type TEXT. URL requires type JSONB.
        options: Optional list of strings. Required for SELECT and
            MULTI_SELECT, and invalid for all other field types.

    Returns a confirmation message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        parsed_type = _parse_sql_type_arg(type)
        parsed_kind = CaseFieldKind(kind) if kind is not None else None
        async with CaseFieldsService.with_session(role=role) as svc:
            await svc.create_field(
                CaseFieldCreate(
                    name=name,
                    display_name=display_name,
                    type=parsed_type,
                    kind=parsed_kind,
                    options=options,
                )
            )
            return MCPMessageResponse(message=f"Case field {name} created successfully")
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case field", error=str(e))
        raise ToolError(f"Failed to create case field: {e}") from None


@mcp.tool()
async def update_case_field(
    workspace_id: uuid.UUID,
    field_id: str,
    name: str | None = None,
    display_name: str | None = None,
    type: str | None = None,
    options: list[str] | None = None,
) -> MCPMessageResponse:
    """Update a case field definition.

    Args:
        workspace_id: The workspace ID.
        field_id: Existing field `name` from `list_case_fields` (not a UUID).
        name: Optional new field name. Schema: string matching
            `^[a-zA-Z_][a-zA-Z0-9_]*$`.
        display_name: Optional new human-readable field name.
        type: Optional uppercase SqlType value: TEXT, INTEGER, NUMERIC, DATE,
            BOOLEAN, TIMESTAMPTZ, JSONB, SELECT, or MULTI_SELECT.
        options: Optional list of strings. For SELECT and MULTI_SELECT fields,
            sets the available values (e.g. `["low","medium","high"]`); use
            `[]` to clear them. Invalid for all other field types.

    Returns a confirmation message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        options_provided = options is not None
        parsed_type = _parse_sql_type_arg(type) if type is not None else None
        async with CaseFieldsService.with_session(role=role) as svc:
            await svc.update_field(
                field_id,
                _build_case_field_update_params(
                    name=name,
                    display_name=display_name,
                    type=parsed_type,
                    options=options,
                    options_provided=options_provided,
                ),
            )
            return MCPMessageResponse(
                message=f"Case field {field_id} updated successfully"
            )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case field", error=str(e))
        raise ToolError(f"Failed to update case field: {e}") from None


# ---------------------------------------------------------------------------
# Case Durations
# ---------------------------------------------------------------------------


def _case_duration_tool_error(e: Exception, action: str) -> ToolError:
    match e:
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            EntitlementRequired()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error=str(e))
            return ToolError(f"Failed to {action}: {e}")


@mcp.tool()
async def list_case_duration_definitions(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseDurationDefinitionRead]:
    """List case duration definitions in a workspace, oldest first. Needs
    `case:read` and the case add-ons entitlement.

    Returns a paginated JSON array of definitions with `id`, `name`,
    `description`, `start_anchor` and `end_anchor`. Durations themselves are
    computed per case: use `search_cases` with `include_durations`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            definitions = await svc.list_definitions()
            return _paginate_items(
                definitions,
                tool_name="list_case_duration_definitions",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_duration_tool_error(e, "list case duration definitions") from e


@mcp.tool()
async def get_case_duration_definition(
    workspace_id: uuid.UUID,
    definition_id: uuid.UUID,
) -> CaseDurationDefinitionRead:
    """Get one case duration definition. Needs `case:read` and the case
    add-ons entitlement.

    Returns JSON with `id`, `name`, `description`, `start_anchor` and
    `end_anchor`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return await svc.get_definition(definition_id)
    except ToolError:
        raise
    except Exception as e:
        raise _case_duration_tool_error(e, "get case duration definition") from e


@mcp.tool()
async def get_case_duration_capabilities(
    workspace_id: uuid.UUID,
) -> CaseDurationCapabilities:
    """What case duration definitions this deployment can store. Requires the
    case add-ons entitlement.

    Returns JSON with `change_anchors`: whether definitions can use change
    anchors (`kind: change`). It is false until the upgrade finishes moving
    existing durations, about a day after upgrading; until then, use event
    anchors.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return await svc.get_capabilities()
    except ToolError:
        raise
    except Exception as e:
        raise _case_duration_tool_error(e, "get case duration capabilities") from e


@mcp.tool()
async def create_case_duration_definition(
    workspace_id: uuid.UUID,
    name: str,
    start_anchor: CaseDurationAnchor,
    end_anchor: CaseDurationAnchor,
    description: str | None = None,
) -> CaseDurationDefinitionRead:
    """Create a case duration definition: the time from a start anchor to an
    end anchor on each case. Needs `case:create` and the case add-ons
    entitlement.

    Args:
        workspace_id: The workspace ID.
        name: Unique display name, for example "Time to first human action".
        start_anchor: The event or field change that starts the duration.
        end_anchor: The event or field change that ends the duration.
        description: Optional description.

    Each anchor is an event anchor or a change anchor. An event anchor
    matches case events by type, for occurrences that change no field
    (case_created, case_viewed, comment and reply events):
    {"kind": "event", "event_type": "case_created", "selection": "first"}.
    Optional `filters` narrow older event types (new_values, tag_refs,
    field_ids, dropdown_definition_id, dropdown_option_ids).

    A change anchor matches a change to one case field:
    {"kind": "change", "field": "status", "from_values": ["new"],
    "to_values": ["in_progress"], "actor": {"types": ["user"]},
    "selection": "first"}. `field` is status, priority, severity, verdict,
    assignee, summary, description, payload or parent; field:<ref>;
    tag:<tag_id> (true when added, false when removed);
    dropdown:<definition_id> (the option ID); task:*:<attribute>; or
    attachment:*, row:* or sub_case:*. from_values match the value a change
    replaced, as recorded with the change. Omit from_values or to_values to
    match any value; null in the list means no value. `actor` filters by
    `types` (user, agent, service_account, system), `via` (direct, workflow,
    mcp) and `overrides_only`. `ignore_creation` skips the values a case or
    task was created with. `selection` picks the first or last match; the end only
    counts matches at or after the start. Change anchors are accepted once
    the upgrade finishes moving existing durations, about a day after
    upgrading; until then a change anchor is rejected, so use an event
    anchor. After that move, an event anchor on a value change (such as
    status_changed) is computed from change lines, but still reads back as
    the event anchor it was written as.

    Returns JSON with the created definition.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = CaseDurationDefinitionCreate(
            name=name,
            description=description,
            start_anchor=start_anchor,
            end_anchor=end_anchor,
        )
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return await svc.create_definition(params)
    except ToolError:
        raise
    except Exception as e:
        raise _case_duration_tool_error(e, "create case duration definition") from e


@mcp.tool()
async def update_case_duration_definition(
    workspace_id: uuid.UUID,
    definition_id: uuid.UUID,
    name: str | None = None,
    description: str | None = None,
    start_anchor: CaseDurationAnchor | None = None,
    end_anchor: CaseDurationAnchor | None = None,
) -> CaseDurationDefinitionRead:
    """Update a case duration definition. Omitted arguments are unchanged.
    Needs `case:update` and the case add-ons entitlement. The next read of
    any case's durations uses the new definition, over the case's whole
    history.

    Args:
        workspace_id: The workspace ID.
        definition_id: The definition to update.
        name: New unique display name.
        description: New description. Pass an empty string to clear it.
        start_anchor: New start anchor.
        end_anchor: New end anchor.

    Anchors take the same shape as in `create_case_duration_definition`.
    Change anchors are accepted once the upgrade finishes moving existing
    durations, about a day after upgrading; until then a change anchor is
    rejected. An anchor sent back as it reads keeps how it is stored.

    Returns JSON with the updated definition.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        updates: dict[str, Any] = {
            key: value
            for key, value in {
                "name": name,
                "start_anchor": start_anchor,
                "end_anchor": end_anchor,
            }.items()
            if value is not None
        }
        if description is not None:
            # An empty string clears the description.
            updates["description"] = description or None
        params = CaseDurationDefinitionUpdate.model_validate(updates)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return await svc.update_definition(definition_id, params)
    except ToolError:
        raise
    except Exception as e:
        raise _case_duration_tool_error(e, "update case duration definition") from e


# ---------------------------------------------------------------------------
# Case Dropdowns
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_case_dropdowns(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseDropdownDefinitionRead]:
    """List case dropdown definitions in a workspace. Requires the case
    add-ons entitlement.

    Returns a paginated JSON array of dropdown objects with `id`, `name`,
    `ref`, `icon_name`, `is_ordered`, `required_on_closure`, `position`, and
    embedded `options`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definitions = await svc.list_definitions()
            page = _paginate_items(
                [_case_dropdown_definition_payload(d) for d in definitions],
                tool_name="list_case_dropdowns",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
            return page
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list case dropdowns", error=str(e))
        raise ToolError(f"Failed to list case dropdowns: {e}") from None


@mcp.tool()
async def create_case_dropdown(
    workspace_id: uuid.UUID,
    name: str,
    ref: str | None = None,
    icon_name: str | None = None,
    is_ordered: bool = False,
    required_on_closure: bool = False,
    position: int = 0,
    options: list[CaseDropdownOptionInput] | None = None,
) -> CaseDropdownDefinitionRead:
    """Create a case dropdown definition with optional initial options.
    Requires the case add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        name: Display name for the dropdown.
        ref: Optional slug identifier. Defaults to the slugified name
            (e.g. "Threat Level" -> "threat_level").
        icon_name: Optional icon name.
        is_ordered: Whether option order is semantically meaningful.
        required_on_closure: Whether a value is required to close a case.
        position: Sort position among the workspace dropdowns.
        options: Optional initial options. Each option's `ref` defaults to
            its slugified label and `position` defaults to its list order.

    Returns JSON with the created dropdown definition and its options.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        resolved_ref = ref or _slugify_dropdown_ref(name, field_name="name")
        option_params = [
            CaseDropdownOptionCreate(
                label=opt.label,
                ref=opt.ref or _slugify_dropdown_ref(opt.label, field_name="label"),
                icon_name=opt.icon_name,
                color=opt.color,
                position=opt.position if opt.position is not None else idx,
            )
            for idx, opt in enumerate(options or [])
        ]
        params = CaseDropdownDefinitionCreate(
            name=name,
            ref=resolved_ref,
            icon_name=icon_name,
            is_ordered=is_ordered,
            required_on_closure=required_on_closure,
            position=position,
            options=option_params,
        )
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definition = await svc.create_definition(params)
            return _case_dropdown_definition_payload(definition)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create case dropdown", error=str(e))
        raise ToolError(f"Failed to create case dropdown: {e}") from None


@mcp.tool()
async def update_case_dropdown(
    workspace_id: uuid.UUID,
    dropdown_id: uuid.UUID,
    name: str | None = None,
    ref: str | None = None,
    icon_name: str | None = None,
    is_ordered: bool | None = None,
    required_on_closure: bool | None = None,
    position: int | None = None,
) -> CaseDropdownDefinitionRead:
    """Update a case dropdown definition. Only provided fields are changed.
    Requires the case add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        dropdown_id: Dropdown definition UUID from `list_case_dropdowns`.
        name: New display name. Renaming without an explicit `ref`
            regenerates the ref from the new name.
        ref: New slug identifier.
        icon_name: New icon name.
        is_ordered: Whether option order is semantically meaningful.
        required_on_closure: Whether a value is required to close a case.
        position: New sort position.

    Returns JSON with the updated dropdown definition and its options.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        _, role = await _resolve_workspace_role(workspace_id)
        update_kwargs: dict[str, Any] = {}
        if name is not None:
            update_kwargs["name"] = name
        if ref is not None:
            update_kwargs["ref"] = ref
        if icon_name is not None:
            update_kwargs["icon_name"] = icon_name
        if is_ordered is not None:
            update_kwargs["is_ordered"] = is_ordered
        if required_on_closure is not None:
            update_kwargs["required_on_closure"] = required_on_closure
        if position is not None:
            update_kwargs["position"] = position
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definition = await svc.get_definition(dropdown_id)
            updated = await svc.update_definition(
                definition, CaseDropdownDefinitionUpdate(**update_kwargs)
            )
            return _case_dropdown_definition_payload(updated)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case dropdown", error=str(e))
        raise ToolError(f"Failed to update case dropdown: {e}") from None


@mcp.tool()
async def delete_case_dropdown(
    workspace_id: uuid.UUID,
    dropdown_id: uuid.UUID,
) -> MCPMessageResponse:
    """Delete a case dropdown definition along with all its options and
    per-case values. Requires the case add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        dropdown_id: Dropdown definition UUID from `list_case_dropdowns`.

    Returns a confirmation message.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definition = await svc.get_definition(dropdown_id)
            await svc.delete_definition(definition)
            return MCPMessageResponse(
                message=f"Case dropdown {dropdown_id} deleted successfully"
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete case dropdown", error=str(e))
        raise ToolError(f"Failed to delete case dropdown: {e}") from None


@mcp.tool()
async def add_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: uuid.UUID,
    label: str,
    ref: str | None = None,
    icon_name: str | None = None,
    color: str | None = None,
    position: int | None = None,
) -> CaseDropdownOptionRead:
    """Add an option to a case dropdown definition. Requires the case
    add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        dropdown_id: Dropdown definition UUID from `list_case_dropdowns`.
        label: Display label for the option.
        ref: Optional slug identifier. Defaults to the slugified label.
        icon_name: Optional icon name.
        color: Optional display color.
        position: Sort position. Defaults to the end of the option list.

    Returns JSON with the created option.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definition = await svc.get_definition(dropdown_id)
            if position is None:
                # Append after the highest position; deletions leave gaps, so
                # the option count can collide with an existing position.
                position = (
                    max((opt.position for opt in definition.options), default=-1) + 1
                )
            params = CaseDropdownOptionCreate(
                label=label,
                ref=ref or _slugify_dropdown_ref(label, field_name="label"),
                icon_name=icon_name,
                color=color,
                position=position,
            )
            option = await svc.add_option(dropdown_id, params)
            return _case_dropdown_option_payload(option)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to add case dropdown option", error=str(e))
        raise ToolError(f"Failed to add case dropdown option: {e}") from None


@mcp.tool()
async def update_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: uuid.UUID,
    option_id: uuid.UUID,
    label: str | None = None,
    ref: str | None = None,
    icon_name: str | None = None,
    color: str | None = None,
    position: int | None = None,
) -> CaseDropdownOptionRead:
    """Update an option within a case dropdown definition. Only provided
    fields are changed. Requires the case add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        dropdown_id: Dropdown definition UUID from `list_case_dropdowns`.
        option_id: Option UUID within the dropdown definition.
        label: New display label.
        ref: New slug identifier.
        icon_name: New icon name.
        color: New display color.
        position: New sort position.

    Returns JSON with the updated option.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        option_id = _coerce_uuid_arg(option_id, "option_id")
        _, role = await _resolve_workspace_role(workspace_id)
        update_kwargs: dict[str, Any] = {}
        if label is not None:
            update_kwargs["label"] = label
        if ref is not None:
            update_kwargs["ref"] = ref
        if icon_name is not None:
            update_kwargs["icon_name"] = icon_name
        if color is not None:
            update_kwargs["color"] = color
        if position is not None:
            update_kwargs["position"] = position
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            await svc.get_definition(dropdown_id)
            option = await svc.update_option(
                dropdown_id, option_id, CaseDropdownOptionUpdate(**update_kwargs)
            )
            return _case_dropdown_option_payload(option)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update case dropdown option", error=str(e))
        raise ToolError(f"Failed to update case dropdown option: {e}") from None


@mcp.tool()
async def delete_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: uuid.UUID,
    option_id: uuid.UUID,
) -> MCPMessageResponse:
    """Delete an option from a case dropdown definition. Requires the case
    add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        dropdown_id: Dropdown definition UUID from `list_case_dropdowns`.
        option_id: Option UUID within the dropdown definition.

    Returns a confirmation message.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        option_id = _coerce_uuid_arg(option_id, "option_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            await svc.get_definition(dropdown_id)
            await svc.delete_option(dropdown_id, option_id)
            return MCPMessageResponse(
                message=f"Case dropdown option {option_id} deleted successfully"
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete case dropdown option", error=str(e))
        raise ToolError(f"Failed to delete case dropdown option: {e}") from None


@mcp.tool()
async def set_case_dropdown_value(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    definition_id: uuid.UUID | None = None,
    definition_ref: str | None = None,
    option_id: uuid.UUID | None = None,
    option_ref: str | None = None,
) -> CaseDropdownValueRead:
    """Set or clear a dropdown value on a case. Provide exactly one of
    `definition_id` or `definition_ref`, and at most one of `option_id` or
    `option_ref`; omit both option arguments to clear the value. Requires
    the case add-ons entitlement.

    Args:
        workspace_id: The workspace ID.
        case_id: Case UUID.
        definition_id: Dropdown definition UUID.
        definition_ref: Dropdown definition slug ref.
        option_id: Option UUID to select.
        option_ref: Option slug ref to select.

    Returns JSON with the resulting value including definition and option
    info.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if definition_id is not None:
            definition_id = _coerce_uuid_arg(definition_id, "definition_id")
        if option_id is not None:
            option_id = _coerce_uuid_arg(option_id, "option_id")
        _, role = await _resolve_workspace_role(workspace_id)
        value_input = CaseDropdownValueInput(
            definition_id=definition_id,
            definition_ref=definition_ref,
            option_id=option_id,
            option_ref=option_ref,
        )
        async with CaseDropdownValuesService.with_session(role=role) as svc:
            return await svc.set_value_from_input(case_id, value_input)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to set case dropdown value", error=str(e))
        raise ToolError(f"Failed to set case dropdown value: {e}") from None


@mcp.tool()
async def list_tables(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TableSummaryResponse]:
    """List workspace tables."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        async with TablesService.with_session(role=role) as svc:
            tables = await svc.list_tables()
            page = _paginate_items(
                [
                    TableSummaryResponse(
                        id=table.id, name=table.name, audit_enabled=table.audit_enabled
                    )
                    for table in tables
                ],
                tool_name="list_tables",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
            )
            return page
    except ValueError as e:
        raise ToolError(str(e)) from e
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to list tables", error=str(e))
        raise ToolError(f"Failed to list tables: {e}") from None


@mcp.tool()
async def create_table(
    workspace_id: uuid.UUID,
    name: str,
    columns: list[TableColumnCreate] | None = None,
) -> TableSummaryResponse:
    """Create a table with optional columns.

    Args:
        workspace_id: The workspace ID.
        name: Table name.
        columns: Optional array of column definitions. Each column object schema is:
            `{"name": str, "type": SqlType, "nullable": bool?, "default": any?,`
            ` "options": list[str]?}`.
            Column type must be UPPERCASE — one of: TEXT, INTEGER, NUMERIC,
            DATE, BOOLEAN, TIMESTAMPTZ, JSONB, SELECT, MULTI_SELECT.
            `options` are only valid for SELECT or MULTI_SELECT.

    This tool does not create unique indexes. To index a column, call
    `get_table`, then `create_column_index` with the table UUID and column UUID.

    Returns JSON with the new table's id and name.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = TableCreate(name=name, columns=columns or [])
        async with TablesService.with_session(role=role) as svc:
            table = await svc.create_table(params)
            return TableSummaryResponse(
                id=table.id, name=table.name, audit_enabled=table.audit_enabled
            )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create table", error=str(e))
        raise ToolError(f"Failed to create table: {e}") from None


@mcp.tool()
async def get_table(workspace_id: uuid.UUID, table_id: uuid.UUID) -> TableResponse:
    """Get table definition and index metadata."""

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            index_columns = await svc.get_index(table)
            return TableResponse(
                id=table.id,
                name=table.name,
                audit_enabled=table.audit_enabled,
                columns=[
                    TableColumnResponse(
                        id=column.id,
                        name=column.name,
                        type=SqlType(column.type).value,
                        nullable=column.nullable,
                        default=column.default,
                        is_index=column.name in index_columns,
                        options=column.options,
                    )
                    for column in table.columns
                ],
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to get table", error=str(e))
        raise ToolError(f"Failed to get table: {e}") from None


@mcp.tool()
async def update_table(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    name: str | None = None,
    audit_enabled: bool | None = None,
) -> TableSummaryResponse:
    """Update table metadata.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        name: New table name. Omit to keep it.
        audit_enabled: The table's row history setting: record every row
            insert, update and delete (see `list_table_row_history`). Turning
            it off stops new history lines; existing ones are kept. History is
            also off for every table while the operator's
            TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is off. Omit to keep it.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            updated = await svc.update_table(
                table, TableUpdate(name=name, audit_enabled=audit_enabled)
            )
            return TableSummaryResponse(
                id=updated.id, name=updated.name, audit_enabled=updated.audit_enabled
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update table", error=str(e))
        raise ToolError(f"Failed to update table: {e}") from None


@mcp.tool()
async def list_table_row_history(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> TableRowHistoryRead:
    """List a table row's recorded changes, newest first. Needs `table:read`.

    Each change has `operation` (insert, update or delete), `old`, `new`,
    `created_at` and `actor`:

    - an insert has `old` null and `new` the whole row;
    - a delete has `old` the whole row and `new` null;
    - an update has the changed columns in both, except that `old` is null
      when another write changed the row at the same moment and its previous
      values couldn't be read;
    - a value over 64 KB, or nested too deeply to serialize, reads as
      `{"truncated": true, "sha256": ..., "bytes": ...}`.

    `actor` says who made the change (user, agent, service account or system)
    and how (`via`: workflow, MCP, or null for directly). It is null when the
    change has no recorded change set, and `actor_type` is `unknown` when the
    change set no longer says who. `users` holds the people the actors name. Works for deleted rows, and for rows of deleted tables, while
    retention keeps their history; a dropped column's values stay in earlier
    changes until retention removes them. Changes are recorded only while both
    the table's `audit_enabled` setting and the operator's
    TRACECAT__TABLE_ROW_AUDIT_ENABLED switch are on.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        row_id: The row ID.
        limit: Maximum changes per page.
        cursor: Pass ``next_cursor`` from the previous page while ``has_more``
            is true.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_id = _coerce_uuid_arg(row_id, "row_id")
        _, role = await _resolve_workspace_role(workspace_id)
        page = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with TableRowHistoryService.with_session(role=role) as svc:
            return await svc.list_row_history(table_id, row_id, page)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatValidationError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list table row history", error=str(e))
        raise ToolError(f"Failed to list table row history: {e}") from None


@mcp.tool()
async def get_table_row_state_at(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_id: uuid.UUID,
    at: datetime | None = None,
) -> TableRowStateRead:
    """Rebuild a table row as it was at a moment from its history. Needs `table:read`.

    Starts from the row's latest insert up to `at` and applies each later
    update's new values in order. A row deleted by `at` has `deleted` true and
    its last values. `row` holds the visible columns; `updated_at` is the time
    of the last history line applied. `applied_change_ids` lists the history
    lines used. Works for deleted rows and rows of deleted tables while
    retention keeps their history.

    Fails when the row was inserted after `at`, when its insert isn't in its
    history (the row predates history, history was off for the table, or
    retention removed it), or when a column was added, dropped, renamed or
    retyped, the table's history setting changed, or the table was deleted
    between its insert and `at`.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        row_id: The row ID.
        at: The moment (ISO 8601). Defaults to now; a time without a zone is UTC.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_id = _coerce_uuid_arg(row_id, "row_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TableRowHistoryService.with_session(role=role) as svc:
            return await svc.row_state_at(table_id, row_id, at)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatNotFoundError, TracecatConflictError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rebuild table row state", error=str(e))
        raise ToolError(f"Failed to rebuild table row state: {e}") from None


async def _overrides_request(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID | None,
    table_id: uuid.UUID | None,
    row_id: uuid.UUID | None,
    agent_preset_version_id: uuid.UUID | None,
    since: datetime | None,
    until: datetime | None,
    limit: int,
) -> tuple[Role, OverrideFilters, int]:
    """The role, filters and page size of a ``list_overrides`` or ``export_overrides`` call."""
    filters = OverrideFilters(
        case_id=_coerce_uuid_arg(case_id, "case_id") if case_id else None,
        table_id=_coerce_uuid_arg(table_id, "table_id") if table_id else None,
        row_id=_coerce_uuid_arg(row_id, "row_id") if row_id else None,
        agent_preset_version_id=(
            _coerce_uuid_arg(agent_preset_version_id, "agent_preset_version_id")
            if agent_preset_version_id
            else None
        ),
        since=coerce_optional_to_utc_datetime(since),
        until=coerce_optional_to_utc_datetime(until),
    )
    _, role = await _resolve_workspace_role(workspace_id)
    page_size = _normalize_limit(
        limit,
        default=config.TRACECAT__LIMIT_DEFAULT,
        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
    )
    return role, filters, page_size


@mcp.tool()
async def list_overrides(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID | None = None,
    table_id: uuid.UUID | None = None,
    row_id: uuid.UUID | None = None,
    agent_preset_version_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> OverrideListRead:
    """List overrides, newest first.

    An override is a person's direct change (not through a workflow or an MCP
    client) to a case field or a table row value that an agent (including an
    MCP client) or a workflow set. Each item has `kind` (`case` or
    `table_row`), `case_id` and `field_key`, or `table_id`, `row_id` and
    `columns`; the person's change (`old`, `new`, `created_at`, `actor`); and
    `overridden`: the replaced change (`old`, `value`, `created_at`,
    `actor`). `users` holds the people the actors name. Case overrides need
    `case:read` and table row overrides `table:read`. Without one, that kind
    is left out of an unfiltered list, and filtering by `case_id` or
    `table_id` without its scope fails.

    Args:
        workspace_id: The workspace ID.
        case_id: Only this case's overrides.
        table_id: Only this table's row overrides. Not with case_id.
        row_id: Only this row's overrides; needs table_id.
        agent_preset_version_id: Only overrides of changes an agent made with
            this preset version.
        since: Only overrides made at or after this time (ISO 8601; UTC
            if it has no zone).
        until: Only overrides made before this time (ISO 8601; UTC if it
            has no zone).
        limit: Maximum overrides per page.
        cursor: Pass ``next_cursor`` from the previous page while ``has_more``
            is true.
    """

    try:
        role, filters, page_size = await _overrides_request(
            workspace_id,
            case_id,
            table_id,
            row_id,
            agent_preset_version_id,
            since,
            until,
            limit,
        )
        async with OverridesService.with_session(role=role) as svc:
            return await svc.list_overrides(
                filters, PageParams(limit=page_size, cursor=cursor)
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatValidationError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list overrides", error=str(e))
        raise ToolError(f"Failed to list overrides: {e}") from None


@mcp.tool()
async def export_overrides(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID | None = None,
    table_id: uuid.UUID | None = None,
    row_id: uuid.UUID | None = None,
    agent_preset_version_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> CursorPaginatedResponse[OverrideRecord]:
    """Export overrides as flat dataset records, newest first, one page at a time.

    The same overrides, filters and scopes as `list_overrides`, as records for
    feedback and evaluation datasets (`GET /overrides/export` streams the
    same records as NDJSON). Each record has `kind`, `override_id`,
    `overridden_id`, `case_id` and `field_key` or `table_id`, `row_id` and
    `columns`; `before_value` (before the agent's change), `agent_value` and
    `human_value` (for a table row, only the overridden columns);
    `agent_changed_at` and `human_changed_at`; the overridden change's
    `agent_actor_type`, `agent_via`, `agent_preset_id`,
    `agent_preset_version_id`, `agent_session_id`, `tool_call_id` and
    `wf_exec_id`; `transcript_url`, an app-relative link to the agent
    session (null without one, as for MCP clients and workflows); and
    `human_user_id`. For a change made via a workflow, `agent_actor_type` is
    whoever the workflow ran as and `agent_via` is `workflow`.

    Args:
        workspace_id: The workspace ID.
        case_id: Only this case's overrides.
        table_id: Only this table's row overrides. Not with case_id.
        row_id: Only this row's overrides; needs table_id.
        agent_preset_version_id: Only overrides of changes an agent made with
            this preset version.
        since: Only overrides made at or after this time (ISO 8601; UTC
            if it has no zone).
        until: Only overrides made before this time (ISO 8601; UTC if it
            has no zone).
        limit: Maximum records per page.
        cursor: Pass ``next_cursor`` from the previous page while ``has_more``
            is true.
    """

    try:
        role, filters, page_size = await _overrides_request(
            workspace_id,
            case_id,
            table_id,
            row_id,
            agent_preset_version_id,
            since,
            until,
            limit,
        )
        records: list[OverrideRecord] = []
        next_cursor: str | None = None
        async for item in export_override_records(
            role, filters, cursor, max_records=page_size
        ):
            match item:
                case OverrideRecord():
                    records.append(item)
                case OverrideExportCutOff():
                    next_cursor = item.next_cursor
        return CursorPaginatedResponse[OverrideRecord](
            items=records, next_cursor=next_cursor, has_more=next_cursor is not None
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatValidationError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to export overrides", error=str(e))
        raise ToolError(f"Failed to export overrides: {e}") from None


@mcp.tool()
async def list_table_schema_events(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> TableSchemaEventsRead:
    """List a table's schema changes, newest first. Needs ``table:read``.

    Each event has a ``type``: ``table_created``, ``table_updated``,
    ``table_deleted``, ``column_created``, ``column_updated`` or
    ``column_deleted``. ``data`` holds the table or column definition, or the
    ``old`` and ``new`` values of the settings that changed: a table's
    ``name`` and ``audit_enabled``, and a column's ``name``, ``type``,
    ``nullable``, ``default``, ``options`` and ``is_index`` (a unique index
    created or dropped). A ``column_updated`` event's ``data`` also has
    ``column_id`` and ``column_name`` (the name after the change). Row values
    are never recorded here:
    dropping a column deletes its current values, and values already in row
    history (see ``list_table_row_history``) stay there until retention
    removes them. A deleted table's history stays readable by its ID.
    ``actor`` has the same shape as on case events (see ``list_case_events``),
    and ``users`` holds the people the actors name.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID, including that of a deleted table.
        limit: Maximum events per page.
        cursor: Pass ``next_cursor`` from the previous page while ``has_more``
            is true.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        page = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with TableSchemaEventsService.with_session(role=role) as svc:
            return await svc.list_events(table_id, page)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatValidationError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list table schema events", error=str(e))
        raise ToolError(f"Failed to list table schema events: {e}") from None


@mcp.tool()
async def list_table_tree(
    workspace_id: uuid.UUID,
    path: str = "/",
    depth: int = 1,
    include_tables: bool = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> TableTreeResponse:
    """List table folders and tables under a path.

    Args:
        workspace_id: The workspace ID.
        path: Folder path to list from. Use "/" for the workspace root.
        depth: Number of folder levels to traverse. Use 1 for direct children
            only. Use 0 for unlimited depth.
        include_tables: Whether to include tables alongside folders.

    Returns JSON with the normalized root path and a flat list of items.
    """

    try:
        if depth < 0:
            raise ToolError("depth must be >= 0")

        _, role = await _resolve_workspace_role(workspace_id)
        root_path = _normalize_folder_path_arg(path)

        def build_item(
            payload: dict[str, Any], folder_path: str, item_depth: int
        ) -> TableTreeItem | None:
            if payload["type"] == "folder":
                return TableTreeFolderItem(
                    type="folder",
                    path=payload["path"],
                    name=payload["name"],
                    depth=item_depth,
                )
            if not include_tables:
                return None
            return TableTreeTableItem(
                type="table",
                table_id=payload["id"],
                name=payload["name"],
                folder_path=folder_path,
                depth=item_depth,
            )

        async with TableFolderService.with_session(role=role) as svc:
            page = await _list_folder_tree_page(
                tool_name="list_table_tree",
                list_directory=lambda p: svc.get_directory_items(p, order_by="desc"),
                build_item=build_item,
                root_path=root_path,
                depth=depth,
                limit=limit,
                cursor=cursor,
                filters={
                    "path": root_path,
                    "depth": depth,
                    "include_tables": include_tables,
                },
            )
        return TableTreeResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            root_path=root_path,
            depth="unlimited" if depth == 0 else depth,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list table tree", error=str(e))
        raise ToolError(f"Failed to list table tree: {e}") from None


@mcp.tool()
async def create_table_folder(
    workspace_id: uuid.UUID,
    path: str,
    parents: bool = False,
) -> TableFolderCreatedResponse:
    """Create a table folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path to create, e.g. "/security/iocs/".
        parents: When true, create missing parent folders as needed.

    Returns JSON describing the resulting folder and any created paths.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        parts = [part for part in normalized_path.strip("/").split("/") if part]

        async with TableFolderService.with_session(role=role) as svc:
            if not parents:
                parent_parts = parts[:-1]
                parent_path = f"/{'/'.join(parent_parts)}/" if parent_parts else "/"
                if existing := await svc.get_folder_by_path(normalized_path):
                    folder = existing
                    created_paths = []
                else:
                    folder = await svc.create_folder(
                        name=parts[-1], parent_path=parent_path
                    )
                    created_paths = [normalized_path]
            else:
                current_path = "/"
                created_paths: list[str] = []
                folder = None
                for part in parts:
                    next_path = (
                        f"{current_path}{part}/" if current_path != "/" else f"/{part}/"
                    )
                    if existing := await svc.get_folder_by_path(next_path):
                        folder = existing
                    else:
                        folder = await svc.create_folder(
                            name=part,
                            parent_path=current_path,
                        )
                        created_paths.append(next_path)
                    current_path = next_path

                if folder is None:
                    raise ToolError(f"Failed to create folder {normalized_path}")

            return TableFolderCreatedResponse(
                path=normalized_path,
                folder_id=folder.id,
                created_paths=created_paths,
                already_existed=not created_paths,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create table folder", error=str(e))
        raise ToolError(f"Failed to create table folder: {e}") from None


@mcp.tool()
async def rename_table_folder(
    workspace_id: uuid.UUID,
    path: str,
    new_name: str,
) -> FolderOperationResponse:
    """Rename a table folder by absolute path.

    The folder keeps its position; its path and every descendant path change.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        new_name: New folder name. Must not contain "/".

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with TableFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            renamed = await svc.rename_folder(folder.id, new_name)
            return FolderOperationResponse(
                folder_id=renamed.id,
                path=renamed.path,
                message=f"Table folder {normalized_path} renamed to {renamed.path}",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rename table folder", error=str(e))
        raise ToolError(f"Failed to rename table folder: {e}") from None


@mcp.tool()
async def move_table_folder(
    workspace_id: uuid.UUID,
    path: str,
    destination_parent_path: str = "/",
) -> FolderOperationResponse:
    """Move a table folder under a new parent path.

    The folder's subfolders and tables move with it.

    Args:
        workspace_id: The workspace ID.
        path: Absolute path of the folder to move, e.g. "/security/triage/".
        destination_parent_path: Absolute path of the new parent folder, or "/"
            for the workspace root.

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        normalized_parent_path = _normalize_folder_path_arg(destination_parent_path)

        async with TableFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")

            new_parent_id = None
            if normalized_parent_path != "/":
                parent_folder = await svc.get_folder_by_path(normalized_parent_path)
                if parent_folder is None:
                    raise ToolError(f"Folder {normalized_parent_path} not found")
                new_parent_id = parent_folder.id

            moved = await svc.move_folder(folder.id, new_parent_id)
            return FolderOperationResponse(
                folder_id=moved.id,
                path=moved.path,
                message=(
                    f"Table folder {normalized_path} moved under "
                    f"{normalized_parent_path}"
                ),
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move table folder", error=str(e))
        raise ToolError(f"Failed to move table folder: {e}") from None


@mcp.tool()
async def delete_table_folder(
    workspace_id: uuid.UUID,
    path: str,
    recursive: bool = False,
) -> FolderDeleteResponse:
    """Delete a table folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        recursive: When false, the folder must be empty. When true, subfolders
            are deleted and their tables move to the workspace root.
            Tables are never deleted.

    Returns JSON with the deleted folder's ID and path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with TableFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            folder_id = folder.id
            await svc.delete_folder(folder_id, recursive=recursive)
            return FolderDeleteResponse(
                folder_id=folder_id,
                path=normalized_path,
                recursive=recursive,
                message=f"Table folder {normalized_path} deleted",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete table folder", error=str(e))
        raise ToolError(f"Failed to delete table folder: {e}") from None


@mcp.tool()
async def move_tables(
    workspace_id: uuid.UUID,
    table_ids: list[str],
    destination_path: str = "/",
    dry_run: bool = False,
) -> TableMoveResponse:
    """Move tables into or out of a folder.

    This tool is best-effort and non-atomic. If one table fails to move,
    the remaining table moves still proceed.

    Args:
        workspace_id: The workspace ID.
        table_ids: Table UUIDs.
        destination_path: Destination folder path, or "/" for root.
        dry_run: When true, validate and report the move without mutating state.

    Returns JSON with moved tables and per-table errors.
    """

    try:
        if not table_ids:
            raise ToolError("table_ids must not be empty")

        _, role = await _resolve_workspace_role(workspace_id)
        normalized_destination = _normalize_folder_path_arg(destination_path)

        async with TableFolderService.with_session(role=role) as folder_svc:
            folder = None
            if normalized_destination != "/":
                folder = await folder_svc.get_folder_by_path(normalized_destination)
                if folder is None:
                    raise ToolError(f"Folder {normalized_destination} not found")

            errors: list[TableMoveError] = []
            requested_uuids: list[tuple[str, uuid.UUID]] = []
            for raw_table_id in table_ids:
                try:
                    requested_uuids.append((raw_table_id, uuid.UUID(raw_table_id)))
                except ValueError:
                    errors.append(
                        TableMoveError(
                            table_id=raw_table_id,
                            error=f"Invalid table ID {raw_table_id!r}",
                        )
                    )

            table_names = await folder_svc.get_table_names(
                {table_uuid for _, table_uuid in requested_uuids}
            )

            managed_ids = await folder_svc.get_managed_table_ids(table_names.keys())
            validated: list[TableMoveItem] = []
            for raw_table_id, table_uuid in requested_uuids:
                if (name := table_names.get(table_uuid)) is None:
                    error = f"Table {raw_table_id} not found"
                elif table_uuid in managed_ids:
                    error = LOCKED_MESSAGE
                else:
                    validated.append(TableMoveItem(table_id=table_uuid, name=name))
                    continue
                errors.append(TableMoveError(table_id=raw_table_id, error=error))

            if dry_run:
                return TableMoveResponse(
                    destination_path=normalized_destination,
                    requested_count=len(table_ids),
                    movable_count=len(validated),
                    movable_tables=validated,
                    errors=errors,
                )

            moved: list[TableMoveItem] = []
            for table_info in validated:
                try:
                    await folder_svc.move_table(table_info.table_id, folder)
                    moved.append(table_info)
                except Exception as e:
                    await folder_svc.session.rollback()
                    if folder is not None:
                        # Rollback expires the destination; reload it for later moves.
                        folder = await folder_svc.get_folder_by_path(
                            normalized_destination
                        )
                        if folder is None:
                            raise ToolError(
                                f"Folder {normalized_destination} not found"
                            ) from None
                    errors.append(
                        TableMoveError(
                            table_id=str(table_info.table_id),
                            error=str(e),
                        )
                    )

            return TableMoveResponse(
                destination_path=normalized_destination,
                requested_count=len(table_ids),
                moved_count=len(moved),
                moved_tables=moved,
                errors=errors,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move tables", error=str(e))
        raise ToolError(f"Failed to move tables: {e}") from None


@mcp.tool()
async def create_column(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column: TableColumnCreate,
) -> TableColumnResponse:
    """Add a column to an existing table. Migrating a table is never needed to
    add a field. This alters the schema every workflow and view reads, so tell
    the user which table and column you are about to change and get their
    confirmation before calling this tool.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        column: Column definition with schema
            `{"name": str, "type": SqlType, "nullable": bool?, "default": any?,`
            ` "options": list[str]?}`.
            Column type must be UPPERCASE — one of: TEXT, INTEGER, NUMERIC,
            DATE, BOOLEAN, TIMESTAMPTZ, JSONB, SELECT, MULTI_SELECT.
            `options` are only valid for SELECT or MULTI_SELECT.
            On a table that already has rows, keep `nullable` true or set a
            `default`; a non-nullable column without a default fails.

    Returns JSON with the new column's id, name, type, nullability, default,
    and options.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            created = await svc.create_column(table, column)
            return TableColumnResponse(
                id=created.id,
                name=created.name,
                type=SqlType(created.type).value,
                nullable=created.nullable,
                default=created.default,
                is_index=False,
                options=created.options,
            )
    except ToolError:
        raise
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create table column", error=str(e))
        raise ToolError(f"Failed to create table column: {e}") from None


@mcp.tool()
async def insert_table_row(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row: TableRowPayload,
    upsert: bool = False,
) -> TableRowResponse:
    """Insert a table row."""

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_data = row.model_dump()
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            inserted_row = await svc.insert_row(
                table, TableRowInsert(data=row_data, upsert=upsert)
            )
            return TableRowResponse.model_validate(inserted_row)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to insert table row", error=str(e))
        raise ToolError(f"Failed to insert table row: {e}") from None


@mcp.tool()
async def insert_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    rows: list[TableRowPayload],
    upsert: bool = False,
) -> TableRowsInsertResponse:
    """Insert multiple table rows.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        rows: Array of row objects to insert.
        upsert: If true, update existing rows on conflict using the table's
            unique index.

    Returns the number of rows inserted or upserted.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        rows_data = [_table_row_payload_to_dict(row) for row in rows]
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            count = await svc.batch_insert_rows(table, rows_data, upsert=upsert)
            return TableRowsInsertResponse(rows_inserted=count)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to insert table rows", error=str(e))
        raise ToolError(f"Failed to insert table rows: {e}") from None


@mcp.tool()
async def update_table_row(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_id: uuid.UUID,
    row: TableRowPayload,
) -> TableRowResponse:
    """Update a table row."""

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_id = _coerce_uuid_arg(row_id, "row_id")
        row_data = _table_row_payload_to_dict(row)
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            updated_row = await svc.update_row(table, row_id, row_data)
            return TableRowResponse.model_validate(updated_row)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update table row", error=str(e))
        raise ToolError(f"Failed to update table row: {e}") from None


@mcp.tool()
async def update_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_ids: list[uuid.UUID],
    row: TableRowPayload,
) -> TableRowsUpdateResponse:
    """Update multiple table rows with the same values.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        row_ids: Array of row IDs to update. Maximum 1000 IDs.
        row: Row fields and values to set on each matching row.

    Returns the number of rows updated.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        parsed_row_ids = [_coerce_uuid_arg(row_id, "row_id") for row_id in row_ids]
        if not parsed_row_ids:
            raise ToolError("row_ids must contain at least one row ID")
        if len(parsed_row_ids) > 1000:
            raise ToolError("row_ids cannot contain more than 1000 row IDs")
        row_data = _table_row_payload_to_dict(row)
        if not row_data:
            raise ToolError("row must contain at least one field to update")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            count = await svc.batch_update_rows(table, parsed_row_ids, row_data)
            return TableRowsUpdateResponse(rows_updated=count)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update table rows", error=str(e))
        raise ToolError(f"Failed to update table rows: {e}") from None


@mcp.tool()
async def search_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    search_term: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> CursorPaginatedResponse[TableRowResponse]:
    """Search rows in a table with cursor-based pagination.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        search_term: Optional text to match across text and JSON columns.
        limit: Maximum rows per page (1-200, default 100).
        cursor: Pass ``next_cursor`` from the previous page while ``has_more`` is true.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        limit = _normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        )
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            page = await svc.search_rows(
                table,
                search_term=search_term,
                limit=limit,
                cursor=cursor,
            )
            return CursorPaginatedResponse[TableRowResponse](
                items=[TableRowResponse.model_validate(row) for row in page.items],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to search table rows", error=str(e))
        raise ToolError(f"Failed to search table rows: {e}") from None


@mcp.tool()
async def lookup_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column: str,
    value: Any,
    limit: int = 100,
    cursor: str | None = None,
) -> CursorPaginatedResponse[TableRowResponse]:
    """Lookup rows in a table matching an exact column value with cursor-based pagination.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        column: Column name to match exactly.
        value: Exact value to match against ``column``.
        limit: Maximum rows per page (1-200, default 100).
        cursor: Pass ``next_cursor`` from the previous page while ``has_more`` is true.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        limit = _normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        )
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            page = await svc.lookup_rows_page(
                table.name,
                columns=[column],
                values=[value],
                limit=limit,
                cursor=cursor,
            )
            return CursorPaginatedResponse[TableRowResponse](
                items=[TableRowResponse.model_validate(row) for row in page.items],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to lookup table rows", error=str(e))
        raise ToolError(f"Failed to lookup table rows: {e}") from None


@mcp.tool()
async def export_csv(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    include_header: bool = True,
    ctx: Context | None = None,
) -> CSVExportResponse:
    """Export table data as a staged download URL.

    Args:
        workspace_id: The workspace ID.
        table_id: The table ID.
        include_header: Whether to include a header row (default True).

    Returns file metadata and a staged download URL.
    """

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _require_remote_mcp_context(ctx, tool_name="export_csv")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            relative_path = _build_table_csv_file_name(table.name, table.id)
            csv_text = "".join(
                [
                    chunk
                    async for chunk in svc.iter_rows_csv(
                        table, include_header=include_header
                    )
                ]
            )
            result_payload = _build_csv_export_payload(
                table=table,
                relative_path=relative_path,
            )

        artifact_id = uuid.uuid4()
        expires_at = _workflow_file_artifact_expires_at()
        blob_key = (
            f"{role.workspace_id}/mcp/table-csv/{_get_context_session_id(ctx)}/"
            f"{artifact_id}/{PurePosixPath(relative_path).name}"
        )
        await blob.upload_file(
            csv_text.encode("utf-8"),
            key=blob_key,
            bucket=_workflow_file_bucket(),
            content_type="text/csv",
        )
        download_url = await blob.generate_presigned_download_url(
            key=blob_key,
            bucket=_workflow_file_bucket(),
            expiry=_mcp_file_transfer_ttl_seconds(),
            override_content_type="text/csv",
        )
        result_payload = result_payload.model_copy(
            update={
                "download_url": download_url,
                "expires_at": expires_at.isoformat(),
                "transport": _get_context_transport(ctx),
            }
        )
        return result_payload
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to export CSV", error=str(e))
        raise ToolError(f"Failed to export CSV: {e}") from None


@mcp.tool()
async def create_column_index(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column_id: uuid.UUID,
) -> dict[str, str]:
    """Create a unique index on a table column. Only one unique index per table is allowed."""

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        column_id = _coerce_uuid_arg(column_id, "column_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            column = await svc.get_column(table_id, column_id)
            await svc.update_column(column, TableColumnUpdate(is_index=True))
            return {"status": "ok", "column": column.name}
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create column index", error=str(e))
        raise ToolError(f"Failed to create column index: {e}") from None


@mcp.tool()
async def drop_column_index(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column_id: uuid.UUID,
) -> dict[str, str]:
    """Drop the unique index on a table column."""

    try:
        table_id = _coerce_uuid_arg(table_id, "table_id")
        column_id = _coerce_uuid_arg(column_id, "column_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            column = await svc.get_column(table_id, column_id)
            await svc.update_column(column, TableColumnUpdate(is_index=False))
            return {"status": "ok", "column": column.name}
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to drop column index", error=str(e))
        raise ToolError(f"Failed to drop column index: {e}") from None


@mcp.tool()
async def list_variables(
    workspace_id: uuid.UUID,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[VariableSummaryResponse]:
    """List workspace variables."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "variable:read")
        async with VariablesService.with_session(role=role) as svc:
            variables = await svc.list_variables(environment=environment)
            page = _paginate_items(
                [
                    VariableSummaryResponse(
                        id=variable.id,
                        name=variable.name,
                        description=variable.description,
                        environment=variable.environment,
                        keys=sorted(variable.values.keys()),
                    )
                    for variable in variables
                ],
                tool_name="list_variables",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                filters={"environment": environment},
            )
            return page
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list variables", error=str(e))
        raise ToolError(f"Failed to list variables: {e}") from None


@mcp.tool()
async def get_content_pack_status(workspace_id: uuid.UUID) -> ContentPackRead:
    """Get the built-in SOC content pack's status for a workspace.

    Returns every connection (with separate configured status and advisory
    `last_test` result), skill, agent, workflow (with schedule state and
    readiness), and table in the content pack, whether the default model is
    usable, and install status including deployed version and managed-rollout
    ownership. Refused unless the built-in content pack is enabled
    (single-tenant with the `builtin-content-pack` feature flag).
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with ContentPackService.with_session(role=role) as svc:
            return await svc.get_status()
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ContentPackDisabledError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get content pack status", error=str(e))
        raise ToolError(f"Failed to get content pack status: {e}") from None


@mcp.tool()
async def install_content_pack(workspace_id: uuid.UUID) -> ContentPackRead:
    """Install or upgrade the built-in SOC content pack as Tracecat-managed resources.

    Single-tenant (OSS) deployments with the `builtin-content-pack` feature
    flag only; refuses workspaces owned by managed rollouts. Installs built-in skills, agents, workflows (with paused default
    schedules), and tables atomically as managed resources, upgrades pack-owned
    rows when a newer pack version ships (while preserving customer-added skill
    bindings and user-enabled schedules), and blocks with zero writes on name
    collisions with non-pack resources. Those deployments also apply the pack
    on API startup. Built-in agents inherit the workspace/organization
    default model at run time. Needs ``agent:create``, ``agent:update``,
    ``table:create``, ``table:update``, ``workflow:create``, ``workflow:update``,
    ``schedule:create``, and ``schedule:update``.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(
            role,
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
            "workflow:create",
            "workflow:update",
            "schedule:create",
            "schedule:update",
        )
        async with ContentPackService.with_session(role=role) as svc:
            return await svc.install()
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ContentPackDisabledError,
        TracecatConflictError,
        TracecatNotFoundError,
        TracecatValidationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to install content pack", error=str(e))
        raise ToolError(f"Failed to install content pack: {e}") from None


@mcp.tool()
async def test_content_pack_connection(
    workspace_id: uuid.UUID,
    connection_id: str,
    auth_id: str | None = None,
    persist: bool = True,
) -> ConnectionTestRead:
    """Run one advisory read-only connection test for a built-in vendor.

    Executes one cheap read-only (or OAuth2 token-exchange) probe against the
    vendor using the workspace's saved default-environment credentials and
    settings. Tests are strictly advisory and never change whether a connection
    is configured or whether built-in skills, agents, or workflows are ready.
    When `persist` is true (default), records the result as `last_test` on
    the workspace; set `persist=False` for a non-persisted check. Credential
    values are never returned. Refused unless the built-in content pack is
    enabled (single-tenant with the `builtin-content-pack` feature flag).
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "secret:update", "variable:update")
        request = ConnectionTestRequest(auth_id=auth_id, persist=persist)
        async with ContentPackService.with_session(role=role) as svc:
            return await svc.test_connection(connection_id, request)
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ContentPackDisabledError,
        TracecatNotFoundError,
        TracecatValidationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(
            "Failed to test content pack connection",
            connection_id=connection_id,
            error=str(e),
        )
        raise ToolError(f"Failed to test content pack connection: {e}") from None


def _variable_response(
    variable: WorkspaceVariable, *, include_values: bool = True
) -> VariableResponse:
    return VariableResponse(
        id=variable.id,
        name=variable.name,
        description=variable.description,
        environment=variable.environment,
        keys=sorted(variable.values.keys()),
        values=variable.values if include_values else {},
    )


@mcp.tool()
async def get_variable(
    workspace_id: uuid.UUID,
    variable_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> VariableResponse:
    """Get a workspace variable."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "variable:read")
        async with VariablesService.with_session(role=role) as svc:
            variable = await svc.read_variable_by_name(
                variable_name, environment=environment
            )
            return _variable_response(variable)
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get variable", error=str(e))
        raise ToolError(f"Failed to get variable: {e}") from None


@mcp.tool()
async def create_variable(
    workspace_id: uuid.UUID,
    name: str,
    values: dict[str, Any],
    description: str | None = None,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    tags: dict[str, str] | None = None,
) -> VariableResponse:
    """Create a workspace variable.

    Variable values are not encrypted. Do not put credentials or other
    sensitive values in variables; use workspace secrets instead.

    Args:
        workspace_id: The workspace ID.
        name: Variable name, referenced in workflows as `${{ VARS.<name>.<key> }}`.
        values: Key/value pairs for the variable. Must contain at least one key.
        description: Optional description.
        environment: Variable environment.
        tags: Optional string tags.

    Returns the created variable. `values` is empty unless the caller has
    `variable:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "variable:create")
        params = VariableCreate(
            name=name,
            description=description,
            values=values,
            tags=tags,
            environment=environment,
        )
        async with VariablesService.with_session(role=role) as svc:
            variable = await svc.create_variable(params)
            return _variable_response(
                variable,
                include_values=has_scope(role.scopes or frozenset(), "variable:read"),
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except IntegrityError:
        raise ToolError(
            f"Variable {name!r} already exists in environment {environment!r}"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create variable", error=str(e))
        raise ToolError(f"Failed to create variable: {e}") from None


@mcp.tool()
async def update_variable(
    workspace_id: uuid.UUID,
    variable_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    new_name: str | None = None,
    description: str | None = None,
    values: dict[str, Any] | None = None,
    tags: dict[str, str] | None = None,
    new_environment: str | None = None,
) -> VariableResponse:
    """Update a workspace variable.

    Omitted fields are left unchanged. `values` replaces the full key set, so
    call `get_variable` first and send every key you want to keep.

    Args:
        workspace_id: The workspace ID.
        variable_name: Current variable name.
        environment: Current variable environment.
        new_name: Optional new name.
        description: Optional new description.
        values: Optional replacement key/value pairs. Must contain at least one key.
        tags: Optional replacement string tags.
        new_environment: Optional new environment.

    Returns the updated variable, including its values.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "variable:update")
        updates: dict[str, Any] = {
            "name": new_name,
            "description": description,
            "values": values,
            "tags": tags,
            "environment": new_environment,
        }
        params = VariableUpdate(
            **{key: value for key, value in updates.items() if value is not None}
        )
        if not params.model_fields_set:
            raise ToolError("No fields to update")
        async with VariablesService.with_session(role=role) as svc:
            variable = await svc.get_variable_by_name(
                variable_name, environment=environment
            )
            updated = await svc.update_variable(variable, params)
            # `variable:update` implies `variable:read` (`tracecat.authz.controls`).
            return _variable_response(updated)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError:
        raise ToolError(
            f"Variable {variable_name!r} not found in environment {environment!r}"
        ) from None
    except IntegrityError:
        raise ToolError(
            "A variable with that name already exists in the target environment"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update variable", error=str(e))
        raise ToolError(f"Failed to update variable: {e}") from None


@mcp.tool()
async def delete_variable(
    workspace_id: uuid.UUID,
    variable_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> MCPMessageResponse:
    """Delete a workspace variable.

    Workflows that still reference `${{ VARS.<name>... }}` will fail to
    resolve it after deletion.

    Args:
        workspace_id: The workspace ID.
        variable_name: Variable name.
        environment: Variable environment.

    Returns a confirmation message.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "variable:delete")
        async with VariablesService.with_session(role=role) as svc:
            variable = await svc.get_variable_by_name(
                variable_name, environment=environment
            )
            await svc.delete_variable(variable)
            return MCPMessageResponse(
                message=f"Variable {variable_name!r} deleted successfully"
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError:
        raise ToolError(
            f"Variable {variable_name!r} not found in environment {environment!r}"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete variable", error=str(e))
        raise ToolError(f"Failed to delete variable: {e}") from None


@mcp.tool()
async def list_secrets_metadata(
    workspace_id: uuid.UUID,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[SecretMetadataResponse]:
    """List secret metadata without secret values."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "secret:read")
        result: list[SecretMetadataResponse] = []
        async with SecretsService.with_session(role=role) as svc:
            workspace_secrets = await svc.list_secrets()
            for secret in workspace_secrets:
                if secret.environment != environment:
                    continue
                keys = secret_key_names(svc, secret)
                result.append(
                    SecretMetadataResponse(
                        id=secret.id,
                        name=secret.name,
                        type=secret.type,
                        environment=secret.environment,
                        keys=keys,
                        tags=secret.tags,
                    )
                )
            page = _paginate_items(
                result,
                tool_name="list_secrets_metadata",
                limit=_normalize_limit(
                    limit,
                    default=config.TRACECAT__LIMIT_DEFAULT,
                    max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                ),
                cursor=cursor,
                filters={"environment": environment},
            )
            return page
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list secrets metadata", error=str(e))
        raise ToolError(f"Failed to list secrets metadata: {e}") from None


@mcp.tool()
async def get_secret_metadata(
    workspace_id: uuid.UUID,
    secret_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> SecretMetadataResponse:
    """Get secret metadata by name without secret values."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SecretsService.with_session(role=role) as svc:
            try:
                secret = await svc.read_secret_by_name(
                    secret_name, environment=environment
                )
            except TracecatNotFoundError:
                raise ToolError(f"Secret {secret_name!r} not found") from None
            return SecretMetadataResponse(
                id=secret.id,
                name=secret.name,
                type=secret.type,
                environment=secret.environment,
                keys=secret_key_names(svc, secret),
                tags=secret.tags,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get secret metadata", error=str(e))
        raise ToolError(f"Failed to get secret metadata: {e}") from None


async def _build_agent_preset_authoring_context(
    role: Role,
) -> AgentPresetAuthoringContextResponse:
    """Build authoring context for MCP preset creation."""
    async with AgentManagementService.with_session(role=role) as svc:
        models = await svc.list_models()
        default_model = await svc.get_default_model()
        provider_status_org = await svc.get_providers_status()
        provider_status_workspace = await svc.get_workspace_providers_status()

    scopes = role.scopes or frozenset()
    # Gate the secret/variable inventory reads the same way build_secret_hints/
    # build_variable_hints do: do not enumerate workspace secret or variable
    # names/keys to a preset author who lacks secret:read/variable:read.
    can_read_variables = has_scope(scopes, "variable:read")

    if can_read_variables:
        async with VariablesService.with_session(role=role) as svc:
            variables = await svc.list_variables(
                environment=DEFAULT_SECRETS_ENVIRONMENT
            )
    else:
        variables = []

    workspace_inventory = await load_secret_inventory(role)
    enabled_models = await build_enabled_models(role=role)
    models_by_provider: dict[str, list[str]] = defaultdict(list)
    for model_name, model in sorted(models.items(), key=lambda item: item[0]):
        models_by_provider[model.provider].append(model_name)
    agent_credentials = {
        "providers": [
            {
                "provider": provider,
                "configured_org": provider_status_org.get(provider, False),
                "configured_workspace": provider_status_workspace.get(provider, False),
                "ready_for_agent_presets": provider_status_workspace.get(
                    provider, False
                ),
                "models": model_names,
            }
            for provider, model_names in sorted(models_by_provider.items())
        ],
        "default_model_workspace_ready": (
            provider_status_workspace.get(
                models[default_model].provider,
                False,
            )
            if default_model in models
            else None
        ),
        "notes": [
            "Agent preset sessions require workspace-scoped credentials for the selected provider.",
            "configured_org may still be useful for other agent flows, but it is not sufficient for run_agent_preset.",
        ],
    }

    integrations = await _build_integrations_inventory(role)

    truncated_sections, truncation = _truncate_named_sections(
        {
            "models": [
                model.model_dump(mode="json")
                for _, model in sorted(models.items(), key=lambda item: item[0])
            ],
            "enabled_models": enabled_models,
            "agent_credentials.providers": agent_credentials["providers"],
            "workspace_variables": [
                {
                    "name": variable.name,
                    "keys": sorted(variable.values.keys()),
                    "environment": variable.environment,
                }
                for variable in variables
            ],
            "workspace_secret_hints": [
                {
                    "name": secret_name,
                    "keys": sorted(keys),
                    "environment": DEFAULT_SECRETS_ENVIRONMENT,
                }
                for secret_name, keys in sorted(workspace_inventory.items())
            ],
            "integrations.mcp_integrations": integrations.mcp_integrations,
            "integrations.oauth_providers": integrations.oauth_providers,
        },
        limit=_MCP_EMBEDDED_COLLECTION_LIMIT,
    )

    integrations = integrations.model_copy(
        update={
            "mcp_integrations": truncated_sections["integrations.mcp_integrations"],
            "oauth_providers": truncated_sections["integrations.oauth_providers"],
        }
    )

    return AgentPresetAuthoringContextResponse(
        default_model=default_model,
        models=truncated_sections["models"],
        enabled_models=truncated_sections["enabled_models"],
        provider_status_org=provider_status_org,
        provider_status_workspace=provider_status_workspace,
        agent_credentials={
            **agent_credentials,
            "providers": truncated_sections["agent_credentials.providers"],
        },
        workspace_variables=truncated_sections["workspace_variables"],
        workspace_secret_hints=truncated_sections["workspace_secret_hints"],
        integrations=integrations,
        output_type_context=_build_output_type_context(),
        notes=[
            "provider_status_org describes organization-scoped model credentials.",
            "provider_status_workspace describes workspace-scoped model credentials used by some agent flows.",
        ],
        truncation=truncation,
    )


@mcp.tool()
async def list_integrations(workspace_id: uuid.UUID) -> IntegrationsInventoryResponse:
    """List workspace integrations useful for workflow and preset authoring."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        inventory = await _build_integrations_inventory(role)
        truncated_sections, truncation = _truncate_named_sections(
            {
                "mcp_integrations": inventory.mcp_integrations,
                "oauth_providers": inventory.oauth_providers,
            },
            limit=_MCP_EMBEDDED_COLLECTION_LIMIT,
        )
        return inventory.model_copy(
            update={
                "mcp_integrations": truncated_sections["mcp_integrations"],
                "oauth_providers": truncated_sections["oauth_providers"],
                "truncation": truncation,
            }
        )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list integrations", error=str(e))
        raise ToolError(f"Failed to list integrations: {e}") from None


@mcp.tool()
async def get_agent_preset_authoring_context(
    workspace_id: uuid.UUID,
) -> AgentPresetAuthoringContextResponse:
    """Get models, integrations, `output_type` guidance, and other preset authoring context."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        return await _build_agent_preset_authoring_context(role)
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to build agent preset authoring context", error=str(e))
        raise ToolError(
            f"Failed to build agent preset authoring context: {e}"
        ) from None


@mcp.tool()
async def create_agent_preset(
    workspace_id: uuid.UUID,
    name: str,
    slug: str | None = None,
    description: str | None = None,
    use_in_chat: Annotated[
        bool | None, Field(description=_PRESET_USE_IN_CHAT_DESCRIPTION)
    ] = None,
    instructions: str | None = None,
    inherit_default_model: Annotated[
        bool | None,
        Field(
            description=(
                "When true, the preset has no model of its own and resolves the "
                "workspace/organization default model at run time. Cannot be "
                "combined with model_name, model_provider, or base_url. Needs "
                "the builtin-content-pack feature flag."
            )
        ),
    ] = None,
    model_name: str | None = None,
    model_provider: str | None = None,
    base_url: str | None = None,
    output_type: OutputType | None = None,
    actions: list[str] | None = None,
    namespaces: list[str] | None = None,
    tool_approvals: dict[str, bool] | None = None,
    tool_tunnels: Annotated[
        dict[str, str] | None, Field(description=_PRESET_TOOL_TUNNELS_DESCRIPTION)
    ] = None,
    mcp_integration_ids: list[str] | None = None,
    retries: int | None = None,
    reasoning_effort: Annotated[
        ReasoningLevel | None,
        Field(description=_PRESET_REASONING_EFFORT_DESCRIPTION),
    ] = None,
    enable_thinking: Annotated[
        bool | None,
        Field(description=_PRESET_ENABLE_THINKING_DESCRIPTION),
    ] = None,
    enable_internet_access: bool | None = None,
    skills: list[AgentPresetSkillBindingBase] | None = None,
    subagents: list[AttachedSubagentRef] | None = None,
    resource_bindings: Annotated[
        list[ResourceBinding] | None,
        Field(description=_PRESET_RESOURCE_BINDINGS_DESCRIPTION),
    ] = None,
) -> AgentPresetRead:
    """Create an agent preset in the selected workspace.

    Use `skills` to attach published skills. Each binding contains `skill_id`
    only; the preset always runs each skill's latest published version, so
    there is no version to pin.

    Attach tools via `actions`, `mcp_integration_ids`, or a skill's
    `metadata.tools`.

    Use `subagents` to attach other presets as subagents. Each ref contains
    `preset` (the child preset slug) and optional `name` (runtime alias),
    `description`, and `max_turns`. Always omit `preset_version` so the
    subagent follows the child preset's latest version; set it only when the
    user explicitly asks to pin a specific version. A child preset cannot have
    its own subagents, and its tools can require manual approval only when an
    enabled agent backend supports subagent approvals.

    Use `resource_bindings` to let the agent use specific tables and cases
    through tools pinned to each one.

    Presets are not available in chat by default. Set `use_in_chat=true` only
    when the user explicitly asks to enable the preset in chat.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        create_data: dict[str, Any]
        if inherit_default_model is True:
            if (
                model_name is not None
                or model_provider is not None
                or base_url is not None
            ):
                raise ToolError(
                    "Cannot pass model_name, model_provider, or base_url when "
                    "inherit_default_model is true"
                )
            create_data = {
                "name": name,
                "inherit_default_model": True,
            }
        else:
            (
                resolved_model_name,
                resolved_model_provider,
                resolved_catalog_id,
            ) = await _resolve_agent_preset_model(
                role,
                model_name=model_name,
                model_provider=model_provider,
            )
            create_data = {
                "name": name,
                "inherit_default_model": False,
                "model_name": resolved_model_name,
                "model_provider": resolved_model_provider,
                "catalog_id": resolved_catalog_id,
            }
        optional_fields = {
            "slug": slug,
            "description": description,
            "use_in_chat": use_in_chat,
            "instructions": instructions,
            "base_url": base_url,
            "output_type": output_type,
            "actions": actions,
            "namespaces": namespaces,
            "tool_approvals": tool_approvals,
            "tool_tunnels": tool_tunnels,
            "mcp_integrations": mcp_integration_ids,
            "retries": retries,
            "reasoning_effort": reasoning_effort,
            "enable_thinking": enable_thinking,
            "enable_internet_access": enable_internet_access,
            "skills": skills,
            "resource_bindings": resource_bindings,
            "agents": (
                AgentSubagentsConfig(subagents=list(subagents))
                if subagents is not None
                else None
            ),
        }
        create_data.update(
            {
                field: value
                for field, value in optional_fields.items()
                if value is not None
            }
        )
        params = AgentPresetCreate.model_validate(create_data)
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.create_preset(params)
            preset_read = await svc.build_preset_read(preset)
        return preset_read
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to create agent preset", error=str(e))
        raise ToolError(f"Failed to create agent preset: {e}") from None


@mcp.tool()
async def update_agent_preset(
    workspace_id: uuid.UUID,
    preset_slug: str,
    name: str | None = None,
    slug: str | None = None,
    description: str | None = None,
    use_in_chat: Annotated[
        bool | None, Field(description=_PRESET_USE_IN_CHAT_DESCRIPTION)
    ] = None,
    instructions: str | None = None,
    inherit_default_model: Annotated[
        bool | None,
        Field(
            description=(
                "Set true to clear the preset's explicit model and resolve the "
                "workspace/organization default at run time, or false with "
                "model_name and model_provider to pin a specific model. Omit to "
                "leave unchanged. Switching to true needs the "
                "builtin-content-pack feature flag."
            )
        ),
    ] = None,
    model_name: str | None = None,
    model_provider: str | None = None,
    base_url: str | None = None,
    output_type: OutputType | None = None,
    clear_output_type: bool = False,
    actions: list[str] | None = None,
    namespaces: list[str] | None = None,
    tool_approvals: dict[str, bool] | None = None,
    tool_tunnels: Annotated[
        dict[str, str] | None, Field(description=_PRESET_TOOL_TUNNELS_DESCRIPTION)
    ] = None,
    mcp_integration_ids: list[str] | None = None,
    retries: int | None = None,
    reasoning_effort: Annotated[
        ReasoningLevel | None,
        Field(description=_PRESET_REASONING_EFFORT_DESCRIPTION),
    ] = None,
    clear_reasoning_effort: bool = False,
    enable_thinking: Annotated[
        bool | None,
        Field(description=_PRESET_UPDATE_ENABLE_THINKING_DESCRIPTION),
    ] = None,
    enable_internet_access: bool | None = None,
    skills: list[AgentPresetSkillBindingBase] | None = None,
    subagents: list[AttachedSubagentRef] | None = None,
    resource_bindings: Annotated[
        list[ResourceBinding] | None,
        Field(description=_PRESET_RESOURCE_BINDINGS_DESCRIPTION),
    ] = None,
) -> AgentPresetRead:
    """Update an existing agent preset in the selected workspace.

    Use `skills` to replace attached published skills. Each binding contains
    `skill_id`. Omit `skills` to leave bindings unchanged, or pass an empty list
    to detach all skills. Attached skills always run at their latest published
    version, so do not call this after `publish_skill` just to refresh a
    skill version; only pass `skills` when adding or removing a skill.

    Attach tools via `actions`, `mcp_integration_ids`, or a skill's
    `metadata.tools`.

    Use `subagents` to replace attached preset-backed subagents. Each ref
    contains `preset` (the child preset slug) and optional `name` (runtime
    alias), `description`, and `max_turns`. Always omit `preset_version` so
    the subagent follows the child preset's latest version; set it only when
    the user explicitly asks to pin a specific version. When re-sending
    existing subagents, drop any `preset_version` the user did not ask for.
    Omit `subagents` to leave them unchanged, or pass an empty list to detach
    all subagents.
    A child preset cannot have its own subagents, and its tools can require
    manual approval only when an enabled agent backend supports subagent
    approvals.

    Use `resource_bindings` to replace the tables and cases the agent can use.
    Omit it to leave them unchanged, or pass an empty list to unbind all.
    Approvals for generated resource tools go in `tool_approvals`, keyed by the
    exact `name` from `get_agent_preset`'s `resource_bindings[].tools[]` or, for
    tools from skill-declared resources, `skill_resource_bindings[].tools[]`.

    Set `clear_output_type=true` to remove an existing `output_type` (agent
    returns plain text). Omitting `output_type` leaves it unchanged.

    Set `clear_reasoning_effort=true` to reset to the default (medium, rounded
    to the nearest supported level; off for non-reasoning models). Omitting
    `reasoning_effort` leaves it unchanged.

    Set `use_in_chat` only when the user explicitly asks to enable or disable
    the preset in chat. Omit it to leave chat availability unchanged.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        update_data: dict[str, Any] = {}
        optional_fields = {
            "name": name,
            "slug": slug,
            "description": description,
            "use_in_chat": use_in_chat,
            "instructions": instructions,
            "base_url": base_url,
            "output_type": output_type,
            "actions": actions,
            "namespaces": namespaces,
            "tool_approvals": tool_approvals,
            "tool_tunnels": tool_tunnels,
            "mcp_integrations": mcp_integration_ids,
            "retries": retries,
            "reasoning_effort": reasoning_effort,
            "enable_thinking": enable_thinking,
            "enable_internet_access": enable_internet_access,
            "skills": skills,
            "resource_bindings": resource_bindings,
            "agents": (
                AgentSubagentsConfig(subagents=list(subagents))
                if subagents is not None
                else None
            ),
        }
        update_data.update(
            {
                field: value
                for field, value in optional_fields.items()
                if value is not None
            }
        )
        if clear_output_type and output_type is not None:
            raise ToolError("Pass either output_type or clear_output_type, not both")
        if clear_output_type:
            update_data["output_type"] = None
        if clear_reasoning_effort and reasoning_effort is not None:
            raise ToolError(
                "Pass either reasoning_effort or clear_reasoning_effort, not both"
            )
        if clear_reasoning_effort and enable_thinking is not None:
            raise ToolError(
                "Pass either enable_thinking or clear_reasoning_effort, not both"
            )
        if clear_reasoning_effort:
            update_data["reasoning_effort"] = None
        if inherit_default_model is True:
            if (
                model_name is not None
                or model_provider is not None
                or base_url is not None
            ):
                raise ToolError(
                    "Cannot pass model_name, model_provider, or base_url when "
                    "inherit_default_model is true"
                )
            update_data["inherit_default_model"] = True
        elif model_name is not None or model_provider is not None:
            (
                resolved_model_name,
                resolved_model_provider,
                resolved_catalog_id,
            ) = await _resolve_agent_preset_model(
                role,
                model_name=model_name,
                model_provider=model_provider,
            )
            update_data["inherit_default_model"] = False
            update_data["model_name"] = resolved_model_name
            update_data["model_provider"] = resolved_model_provider
            update_data["catalog_id"] = resolved_catalog_id
        elif inherit_default_model is False:
            update_data["inherit_default_model"] = False
        params = AgentPresetUpdate.model_validate(update_data)
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            updated_preset = await svc.update_preset(preset, params)
            updated_preset_read = await svc.build_preset_read(updated_preset)
        return updated_preset_read
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error(
            "Failed to update agent preset", error=str(e), preset_slug=preset_slug
        )
        raise ToolError(f"Failed to update agent preset: {e}") from None


@mcp.tool()
async def list_agent_tree(
    workspace_id: uuid.UUID,
    path: str = "/",
    depth: int = 1,
    include_presets: bool = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> AgentTreeResponse:
    """List agent folders and presets under a path.

    Args:
        workspace_id: The workspace ID.
        path: Folder path to list from. Use "/" for the workspace root.
        depth: Number of folder levels to traverse. Use 1 for direct children
            only. Use 0 for unlimited depth.
        include_presets: Whether to include presets alongside folders.

    Returns JSON with the normalized root path and a flat list of items.
    """

    try:
        if depth < 0:
            raise ToolError("depth must be >= 0")

        _, role = await _resolve_workspace_role(workspace_id)
        root_path = _normalize_folder_path_arg(path)

        def build_item(
            payload: dict[str, Any], folder_path: str, item_depth: int
        ) -> AgentTreeItem | None:
            if payload["type"] == "folder":
                return AgentTreeFolderItem(
                    type="folder",
                    path=payload["path"],
                    name=payload["name"],
                    depth=item_depth,
                )
            if not include_presets:
                return None
            return AgentTreePresetItem(
                type="preset",
                preset_slug=payload["slug"],
                name=payload["name"],
                model_provider=payload.get("model_provider"),
                model_name=payload.get("model_name"),
                tags=payload.get("tags") or [],
                folder_path=folder_path,
                depth=item_depth,
            )

        async with AgentFolderService.with_session(role=role) as svc:
            page = await _list_folder_tree_page(
                tool_name="list_agent_tree",
                list_directory=lambda p: svc.get_directory_items(p, order_by="desc"),
                build_item=build_item,
                root_path=root_path,
                depth=depth,
                limit=limit,
                cursor=cursor,
                filters={
                    "path": root_path,
                    "depth": depth,
                    "include_presets": include_presets,
                },
            )
        return AgentTreeResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            root_path=root_path,
            depth="unlimited" if depth == 0 else depth,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list agent tree", error=str(e))
        raise ToolError(f"Failed to list agent tree: {e}") from None


@mcp.tool()
async def create_agent_folder(
    workspace_id: uuid.UUID,
    path: str,
    parents: bool = False,
) -> AgentFolderCreatedResponse:
    """Create an agent folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path to create, e.g. "/security/triage/".
        parents: When true, create missing parent folders as needed.

    Returns JSON describing the resulting folder and any created paths.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        parts = [part for part in normalized_path.strip("/").split("/") if part]

        async with AgentFolderService.with_session(role=role) as svc:
            if not parents:
                parent_parts = parts[:-1]
                parent_path = f"/{'/'.join(parent_parts)}/" if parent_parts else "/"
                if existing := await svc.get_folder_by_path(normalized_path):
                    folder = existing
                    created_paths = []
                else:
                    folder = await svc.create_folder(
                        name=parts[-1], parent_path=parent_path
                    )
                    created_paths = [normalized_path]
            else:
                current_path = "/"
                created_paths: list[str] = []
                folder = None
                for part in parts:
                    next_path = (
                        f"{current_path}{part}/" if current_path != "/" else f"/{part}/"
                    )
                    if existing := await svc.get_folder_by_path(next_path):
                        folder = existing
                    else:
                        folder = await svc.create_folder(
                            name=part,
                            parent_path=current_path,
                        )
                        created_paths.append(next_path)
                    current_path = next_path

                if folder is None:
                    raise ToolError(f"Failed to create folder {normalized_path}")

            return AgentFolderCreatedResponse(
                path=normalized_path,
                folder_id=folder.id,
                created_paths=created_paths,
                already_existed=not created_paths,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create agent folder", error=str(e))
        raise ToolError(f"Failed to create agent folder: {e}") from None


@mcp.tool()
async def rename_agent_folder(
    workspace_id: uuid.UUID,
    path: str,
    new_name: str,
) -> FolderOperationResponse:
    """Rename an agent folder by absolute path.

    The folder keeps its position; its path and every descendant path change.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        new_name: New folder name. Must not contain "/".

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with AgentFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            renamed = await svc.rename_folder(folder.id, new_name)
            return FolderOperationResponse(
                folder_id=renamed.id,
                path=renamed.path,
                message=f"Agent folder {normalized_path} renamed to {renamed.path}",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rename agent folder", error=str(e))
        raise ToolError(f"Failed to rename agent folder: {e}") from None


@mcp.tool()
async def move_agent_folder(
    workspace_id: uuid.UUID,
    path: str,
    destination_parent_path: str = "/",
) -> FolderOperationResponse:
    """Move an agent folder under a new parent path.

    The folder's subfolders and presets move with it.

    Args:
        workspace_id: The workspace ID.
        path: Absolute path of the folder to move, e.g. "/security/triage/".
        destination_parent_path: Absolute path of the new parent folder, or "/"
            for the workspace root.

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        normalized_parent_path = _normalize_folder_path_arg(destination_parent_path)

        async with AgentFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")

            new_parent_id = None
            if normalized_parent_path != "/":
                parent_folder = await svc.get_folder_by_path(normalized_parent_path)
                if parent_folder is None:
                    raise ToolError(f"Folder {normalized_parent_path} not found")
                new_parent_id = parent_folder.id

            moved = await svc.move_folder(folder.id, new_parent_id)
            return FolderOperationResponse(
                folder_id=moved.id,
                path=moved.path,
                message=(
                    f"Agent folder {normalized_path} moved under "
                    f"{normalized_parent_path}"
                ),
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move agent folder", error=str(e))
        raise ToolError(f"Failed to move agent folder: {e}") from None


@mcp.tool()
async def delete_agent_folder(
    workspace_id: uuid.UUID,
    path: str,
    recursive: bool = False,
) -> FolderDeleteResponse:
    """Delete an agent folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        recursive: When false, the folder must be empty. When true, subfolders
            are deleted and their presets move to the workspace root.
            Presets are never deleted.

    Returns JSON with the deleted folder's ID and path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with AgentFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            folder_id = folder.id
            await svc.delete_folder(folder_id, recursive=recursive)
            return FolderDeleteResponse(
                folder_id=folder_id,
                path=normalized_path,
                recursive=recursive,
                message=f"Agent folder {normalized_path} deleted",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete agent folder", error=str(e))
        raise ToolError(f"Failed to delete agent folder: {e}") from None


@mcp.tool()
async def move_agent_presets(
    workspace_id: uuid.UUID,
    preset_slugs: list[str],
    destination_path: str = "/",
    dry_run: bool = False,
) -> AgentPresetMoveResponse:
    """Move agent presets into or out of a folder by preset slug.

    This tool is best-effort and non-atomic. If one preset fails to move,
    the remaining preset moves still proceed.

    Args:
        workspace_id: The workspace ID.
        preset_slugs: Agent preset slugs.
        destination_path: Destination folder path, or "/" for root.
        dry_run: When true, validate and report the move without mutating state.

    Returns JSON with moved presets and per-preset errors.
    """

    try:
        if not preset_slugs:
            raise ToolError("preset_slugs must not be empty")

        _, role = await _resolve_workspace_role(workspace_id)
        normalized_destination = _normalize_folder_path_arg(destination_path)

        async with AgentFolderService.with_session(role=role) as folder_svc:
            folder = None
            if normalized_destination != "/":
                folder = await folder_svc.get_folder_by_path(normalized_destination)
                if folder is None:
                    raise ToolError(f"Folder {normalized_destination} not found")

            validated: list[tuple[uuid.UUID, AgentPresetMoveItem]] = []
            errors: list[AgentPresetMoveError] = []
            async with AgentPresetService.with_session(role=role) as preset_svc:
                for preset_slug in preset_slugs:
                    if not preset_slug.strip():
                        errors.append(
                            AgentPresetMoveError(
                                preset_slug=preset_slug,
                                error="Preset slug cannot be empty",
                            )
                        )
                        continue
                    preset = await preset_svc.get_preset_by_slug(preset_slug)
                    if preset is None:
                        errors.append(
                            AgentPresetMoveError(
                                preset_slug=preset_slug,
                                error=f"Agent preset '{preset_slug}' not found",
                            )
                        )
                        continue
                    validated.append(
                        (
                            preset.id,
                            AgentPresetMoveItem(
                                preset_slug=preset.slug,
                                name=preset.name,
                            ),
                        )
                    )

            managed_ids = await folder_svc.get_managed_preset_ids(
                {preset_id for preset_id, _ in validated}
            )
            if managed_ids:
                errors.extend(
                    AgentPresetMoveError(
                        preset_slug=item.preset_slug, error=LOCKED_MESSAGE
                    )
                    for preset_id, item in validated
                    if preset_id in managed_ids
                )
                validated = [
                    entry for entry in validated if entry[0] not in managed_ids
                ]

            if dry_run:
                return AgentPresetMoveResponse(
                    destination_path=normalized_destination,
                    requested_count=len(preset_slugs),
                    movable_count=len(validated),
                    movable_presets=[item for _, item in validated],
                    errors=errors,
                )

            moved: list[AgentPresetMoveItem] = []
            for preset_id, preset_info in validated:
                try:
                    await folder_svc.move_preset(preset_id, folder)
                    moved.append(preset_info)
                except Exception as e:
                    await folder_svc.session.rollback()
                    if folder is not None:
                        # Rollback expires the destination; reload it for later moves.
                        folder = await folder_svc.get_folder_by_path(
                            normalized_destination
                        )
                        if folder is None:
                            raise ToolError(
                                f"Folder {normalized_destination} not found"
                            ) from None
                    errors.append(
                        AgentPresetMoveError(
                            preset_slug=preset_info.preset_slug,
                            error=str(e),
                        )
                    )

            return AgentPresetMoveResponse(
                destination_path=normalized_destination,
                requested_count=len(preset_slugs),
                moved_count=len(moved),
                moved_presets=moved,
                errors=errors,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move agent presets", error=str(e))
        raise ToolError(f"Failed to move agent presets: {e}") from None


@mcp.tool()
async def list_skill_tree(
    workspace_id: uuid.UUID,
    path: str = "/",
    depth: int = 1,
    include_skills: bool = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> SkillTreeResponse:
    """List skill folders and skills under a path.

    Args:
        workspace_id: The workspace ID.
        path: Folder path to list from. Use "/" for the workspace root.
        depth: Number of folder levels to traverse. Use 1 for direct children
            only. Use 0 for unlimited depth.
        include_skills: Whether to include skills alongside folders.

    Returns JSON with the normalized root path and a flat list of items.
    """

    try:
        if depth < 0:
            raise ToolError("depth must be >= 0")

        _, role = await _resolve_workspace_role(workspace_id)
        root_path = _normalize_folder_path_arg(path)

        def build_item(
            payload: dict[str, Any], folder_path: str, item_depth: int
        ) -> SkillTreeItem | None:
            if payload["type"] == "folder":
                return SkillTreeFolderItem(
                    type="folder",
                    path=payload["path"],
                    name=payload["name"],
                    depth=item_depth,
                )
            if not include_skills:
                return None
            return SkillTreeSkillItem(
                type="skill",
                skill_slug=payload["slug"],
                name=payload["name"],
                description=payload.get("description"),
                current_version_id=payload.get("current_version_id"),
                tags=payload.get("tags") or [],
                created_at=payload["created_at"],
                updated_at=payload["updated_at"],
                folder_path=folder_path,
                depth=item_depth,
            )

        async with SkillFolderService.with_session(role=role) as svc:
            page = await _list_folder_tree_page(
                tool_name="list_skill_tree",
                list_directory=lambda p: svc.get_directory_items(p, order_by="desc"),
                build_item=build_item,
                root_path=root_path,
                depth=depth,
                limit=limit,
                cursor=cursor,
                filters={
                    "path": root_path,
                    "depth": depth,
                    "include_skills": include_skills,
                },
            )
        return SkillTreeResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            root_path=root_path,
            depth="unlimited" if depth == 0 else depth,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list skill tree", error=str(e))
        raise ToolError(f"Failed to list skill tree: {e}") from None


@mcp.tool()
async def create_skill_folder(
    workspace_id: uuid.UUID,
    path: str,
    parents: bool = False,
) -> SkillFolderCreatedResponse:
    """Create a skill folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path to create, e.g. "/security/triage/".
        parents: When true, create missing parent folders as needed.

    Returns JSON describing the resulting folder and any created paths.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        parts = [part for part in normalized_path.strip("/").split("/") if part]

        async with SkillFolderService.with_session(role=role) as svc:
            if not parents:
                parent_parts = parts[:-1]
                parent_path = f"/{'/'.join(parent_parts)}/" if parent_parts else "/"
                if existing := await svc.get_folder_by_path(normalized_path):
                    folder = existing
                    created_paths = []
                else:
                    folder = await svc.create_folder(
                        name=parts[-1], parent_path=parent_path
                    )
                    created_paths = [normalized_path]
            else:
                current_path = "/"
                created_paths: list[str] = []
                folder = None
                for part in parts:
                    next_path = (
                        f"{current_path}{part}/" if current_path != "/" else f"/{part}/"
                    )
                    if existing := await svc.get_folder_by_path(next_path):
                        folder = existing
                    else:
                        folder = await svc.create_folder(
                            name=part,
                            parent_path=current_path,
                        )
                        created_paths.append(next_path)
                    current_path = next_path

                if folder is None:
                    raise ToolError(f"Failed to create folder {normalized_path}")

            return SkillFolderCreatedResponse(
                path=normalized_path,
                folder_id=folder.id,
                created_paths=created_paths,
                already_existed=not created_paths,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create skill folder", error=str(e))
        raise ToolError(f"Failed to create skill folder: {e}") from None


@mcp.tool()
async def rename_skill_folder(
    workspace_id: uuid.UUID,
    path: str,
    new_name: str,
) -> FolderOperationResponse:
    """Rename a skill folder by absolute path.

    The folder keeps its position; its path and every descendant path change.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        new_name: New folder name. Must not contain "/".

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with SkillFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            renamed = await svc.rename_folder(folder.id, new_name)
            return FolderOperationResponse(
                folder_id=renamed.id,
                path=renamed.path,
                message=f"Skill folder {normalized_path} renamed to {renamed.path}",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to rename skill folder", error=str(e))
        raise ToolError(f"Failed to rename skill folder: {e}") from None


@mcp.tool()
async def move_skill_folder(
    workspace_id: uuid.UUID,
    path: str,
    destination_parent_path: str = "/",
) -> FolderOperationResponse:
    """Move a skill folder under a new parent path.

    The folder's subfolders and skills move with it.

    Args:
        workspace_id: The workspace ID.
        path: Absolute path of the folder to move, e.g. "/security/triage/".
        destination_parent_path: Absolute path of the new parent folder, or "/"
            for the workspace root.

    Returns JSON with the folder ID and its new path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        normalized_parent_path = _normalize_folder_path_arg(destination_parent_path)

        async with SkillFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")

            new_parent_id = None
            if normalized_parent_path != "/":
                parent_folder = await svc.get_folder_by_path(normalized_parent_path)
                if parent_folder is None:
                    raise ToolError(f"Folder {normalized_parent_path} not found")
                new_parent_id = parent_folder.id

            moved = await svc.move_folder(folder.id, new_parent_id)
            return FolderOperationResponse(
                folder_id=moved.id,
                path=moved.path,
                message=(
                    f"Skill folder {normalized_path} moved under "
                    f"{normalized_parent_path}"
                ),
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move skill folder", error=str(e))
        raise ToolError(f"Failed to move skill folder: {e}") from None


@mcp.tool()
async def delete_skill_folder(
    workspace_id: uuid.UUID,
    path: str,
    recursive: bool = False,
) -> FolderDeleteResponse:
    """Delete a skill folder by absolute path.

    Args:
        workspace_id: The workspace ID.
        path: Absolute folder path, e.g. "/security/triage/".
        recursive: When false, the folder must be empty. When true, subfolders
            are deleted and their skills move to the workspace root.
            Skills are never deleted.

    Returns JSON with the deleted folder's ID and path.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with SkillFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(f"Folder {normalized_path} not found")
            folder_id = folder.id
            await svc.delete_folder(folder_id, recursive=recursive)
            return FolderDeleteResponse(
                folder_id=folder_id,
                path=normalized_path,
                recursive=recursive,
                message=f"Skill folder {normalized_path} deleted",
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete skill folder", error=str(e))
        raise ToolError(f"Failed to delete skill folder: {e}") from None


@mcp.tool()
async def move_skills(
    workspace_id: uuid.UUID,
    skill_slugs: list[str],
    destination_path: str = "/",
    dry_run: bool = False,
) -> SkillMoveResponse:
    """Move skills into or out of a folder by skill slug.

    This tool is best-effort and non-atomic. If one skill fails to move,
    the remaining skill moves still proceed.

    Args:
        workspace_id: The workspace ID.
        skill_slugs: Skill slugs.
        destination_path: Destination folder path, or "/" for root.
        dry_run: When true, validate and report the move without mutating state.

    Returns JSON with moved skills and per-skill errors.
    """

    try:
        if not skill_slugs:
            raise ToolError("skill_slugs must not be empty")

        _, role = await _resolve_workspace_role(workspace_id)
        normalized_destination = _normalize_folder_path_arg(destination_path)
        async with SkillFolderService.with_session(role=role) as folder_svc:
            folder = None
            if normalized_destination != "/":
                folder = await folder_svc.get_folder_by_path(normalized_destination)
                if folder is None:
                    raise ToolError(f"Folder {normalized_destination} not found")
            async with SkillService.with_session(role=role) as skill_svc:
                validated: list[tuple[uuid.UUID, SkillMoveItem]] = []
                errors: list[SkillMoveError] = []
                for slug in skill_slugs:
                    if not slug.strip():
                        errors.append(
                            SkillMoveError(
                                skill_slug=slug,
                                error="Skill slug cannot be empty",
                            )
                        )
                        continue
                    try:
                        skill = await skill_svc.get_skill_by_identifier(slug)
                    except Exception as exc:
                        errors.append(SkillMoveError(skill_slug=slug, error=str(exc)))
                        continue
                    if skill is None:
                        errors.append(
                            SkillMoveError(
                                skill_slug=slug,
                                error=f"Skill '{slug}' not found",
                            )
                        )
                        continue
                    validated.append(
                        (
                            skill.id,
                            SkillMoveItem(
                                skill_slug=skill.slug or slug, name=skill.name
                            ),
                        )
                    )
                managed_ids = await folder_svc.get_managed_skill_ids(
                    {skill_id for skill_id, _ in validated}
                )
                if managed_ids:
                    errors.extend(
                        SkillMoveError(skill_slug=item.skill_slug, error=LOCKED_MESSAGE)
                        for skill_id, item in validated
                        if skill_id in managed_ids
                    )
                    validated = [
                        entry for entry in validated if entry[0] not in managed_ids
                    ]
                if dry_run:
                    return SkillMoveResponse(
                        destination_path=normalized_destination,
                        requested_count=len(skill_slugs),
                        movable_count=len(validated),
                        movable_skills=[item for _, item in validated],
                        errors=errors,
                    )

                moved: list[SkillMoveItem] = []
                for skill_id, skill_info in validated:
                    try:
                        await folder_svc.move_skill(skill_id, folder)
                        moved.append(skill_info)
                    except Exception as e:
                        await folder_svc.session.rollback()
                        if folder is not None:
                            # Rollback expires the destination; reload it for later moves.
                            folder = await folder_svc.get_folder_by_path(
                                normalized_destination
                            )
                            if folder is None:
                                raise ToolError(
                                    f"Folder {normalized_destination} not found"
                                ) from None
                        errors.append(
                            SkillMoveError(
                                skill_slug=skill_info.skill_slug,
                                error=str(e),
                            )
                        )
                return SkillMoveResponse(
                    destination_path=normalized_destination,
                    requested_count=len(skill_slugs),
                    moved_count=len(moved),
                    moved_skills=moved,
                    errors=errors,
                )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatNotFoundError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to move skills", error=str(e))
        raise ToolError(f"Failed to move skills: {e}") from None


@mcp.tool()
async def list_skills(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> CursorPaginatedResponse[SkillReadMinimal]:
    """List workspace skills with IDs, names, and current published versions.

    Use this before updating, publishing, or attaching skills to agent presets.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillService.with_session(role=role) as svc:
            return await svc.list_skills(
                CursorPaginationParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                )
            )
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list skills", error_type=type(e).__name__)
        raise ToolError(f"Failed to list skills: {e}") from None


@mcp.tool()
async def get_skill(
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    path: str | None = None,
    ctx: Context | None = None,
) -> SkillDraftRead | SkillDraftFileRead:
    """Get skill details and the mutable draft manifest, or read one draft file.

    Without `path`, return the draft manifest: paths, SHA-256 digests, sizes,
    `draft_revision`, declared `resources`, `is_publishable`, and
    `validation_errors`; it never returns file contents. Call this before updating an existing skill to
    reconcile after a `draft_revision_conflict` and to see what a complete-tree
    replacement would delete.

    With `path`, read that one file from the draft. Small UTF-8 text files are
    returned inline. Other files return a short-lived download URL whose bytes
    must be fetched to disk with a plain HTTP GET; never inline downloaded bytes
    into context.
    """

    if path is None:
        try:
            _, role = await _resolve_workspace_role(workspace_id)
            check_scopes(role, "agent:read")
            async with SkillService.with_session(role=role) as svc:
                draft = await svc.get_draft(skill_id)
                if draft is None:
                    raise ToolError(f"Skill '{skill_id}' not found")
                return draft
        except ScopeDeniedError as e:
            required = ", ".join(e.required_scopes)
            raise ToolError(f"Missing required scope: {required}") from e
        except ToolError:
            raise
        except ValidationError as e:
            raise ToolError(str(e)) from e
        except TracecatValidationError as e:
            raise ToolError(str(e)) from e
        except TracecatNotFoundError as e:
            raise ToolError(str(e)) from e
        except Exception as e:
            logger.error("Failed to get skill draft", error_type=type(e).__name__)
            raise ToolError(f"Failed to get skill draft: {e}") from None

    try:
        _require_remote_mcp_context(ctx, tool_name="get_skill")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with SkillService.with_session(role=role) as svc:
            draft_file = await svc.get_draft_file(
                skill_id=skill_id,
                path=path,
                url_expiry_seconds=_mcp_file_transfer_ttl_seconds(),
            )
            if draft_file is None:
                raise ToolError(f"Draft file '{path}' not found for skill '{skill_id}'")
            return draft_file
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise _skill_validation_tool_error(e) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get skill draft file", error_type=type(e).__name__)
        raise ToolError(f"Failed to get skill draft file: {e}") from None


@mcp.tool()
async def prepare_skill_download(
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    ctx: Context | None = None,
) -> SkillDownloadPreparedResponse:
    """Prepare direct HTTP downloads of the complete mutable skill draft.

    Pass the response to the local helper, which streams each file's bytes to
    disk and verifies its SHA-256 digest. Never fetch these URLs into model
    context. Use `get_skill` without `path` when only file digests are needed,
    and use `get_skill` with `path` to read one small text file inline.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="prepare_skill_download")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with SkillService.with_session(role=role) as svc:
            prepared = await svc.prepare_draft_download(
                skill_id=skill_id,
                url_expiry_seconds=_mcp_file_transfer_ttl_seconds(),
            )
            if prepared is None:
                raise ToolError(f"Skill '{skill_id}' not found")
            return prepared
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise _skill_validation_tool_error(e) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to prepare skill download", error_type=type(e).__name__)
        raise ToolError(f"Failed to prepare skill download: {e}") from None


@mcp.tool()
async def prepare_skill_upload(
    workspace_id: uuid.UUID,
    files: list[SkillUploadFileMetadata],
    skill_id: uuid.UUID | None = None,
    name: str | None = None,
    description: str | None = None,
    ctx: Context | None = None,
) -> SkillUploadPreparedResponse:
    """Prepare direct HTTP uploads for a complete local skill directory.

    This is the preferred local-directory upload path. Pass file paths, SHA-256
    digests, sizes, and content types only; never inline file contents or
    base64. Omit `skill_id` and provide `name` to create a skill, or provide
    `skill_id` and omit `name`/`description` to replace an existing draft.

    Upload every file to its short-lived URL with the returned method and
    headers, then call `complete_skill_upload` with the returned `skill_id`,
    `base_revision`, paths, and upload IDs.

    Declare the skill's tools in its SKILL.md frontmatter `metadata.tools`.

    Declare tables and cases in `metadata.resources` as
    `{tables: [{name, access}], cases: [{id, access}]}`: tables by name
    (matched in the workspace that runs the skill), cases by UUID (this
    workspace only), `access` `read` (default) or `write`, and at most 16 of
    each. No other keys are accepted.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="prepare_skill_upload")
        normalized_paths = _validate_staged_skill_files(files)
        creating = skill_id is None
        if creating and name is None:
            raise ToolError("name is required when creating a skill")
        if not creating and (name is not None or description is not None):
            raise ToolError(
                "name and description must be omitted when updating an existing skill"
            )

        _, role = await _resolve_workspace_role(workspace_id)
        if creating:
            check_scopes(role, "agent:create")
        check_scopes(role, "agent:update")
        upload_params = [
            SkillUploadSessionCreate(
                sha256=file.sha256,
                size_bytes=file.size_bytes,
                content_type=file.content_type,
            )
            for file in files
        ]
        async with SkillService.with_session(role=role) as svc:
            if skill_id is None:
                if name is None:
                    raise ToolError("name is required when creating a skill")
                prepared = await svc.prepare_new_skill_draft_uploads(
                    skill_params=SkillCreate(
                        name=name,
                        description=description or None,
                    ),
                    params=upload_params,
                    url_expiry_seconds=_mcp_file_transfer_ttl_seconds(),
                )
            else:
                prepared = await svc.prepare_draft_uploads(
                    skill_id=skill_id,
                    params=upload_params,
                    url_expiry_seconds=_mcp_file_transfer_ttl_seconds(),
                )

        prepared_files = [
            SkillUploadPreparedFile(
                path=normalized_path,
                sha256=upload_param.sha256,
                size_bytes=upload_param.size_bytes,
                content_type=upload.headers.get(
                    "Content-Type", upload_param.content_type
                ),
                upload_id=upload.upload_id,
                upload_url=upload.upload_url,
                method=upload.method,
                headers=upload.headers,
                expires_at=upload.expires_at,
            )
            for normalized_path, upload_param, upload in zip(
                normalized_paths,
                upload_params,
                prepared.uploads,
                strict=True,
            )
        ]

        return SkillUploadPreparedResponse(
            workspace_id=workspace_id,
            skill_id=prepared.skill_id,
            base_revision=prepared.draft_revision,
            created=prepared.created,
            files=prepared_files,
        )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise _skill_validation_tool_error(e) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to prepare skill upload", error_type=type(e).__name__)
        raise ToolError(f"Failed to prepare skill upload: {e}") from None


@mcp.tool()
async def complete_skill_upload(
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    base_revision: int,
    files: list[SkillUploadedFile],
    ctx: Context | None = None,
) -> SkillDraftRead:
    """Attach staged uploads and replace a skill draft with the local file set.

    Call this only after every URL returned by `prepare_skill_upload` has
    received its raw file bytes. Files absent from this complete set are
    removed. `base_revision` prevents overwriting a concurrent draft edit.
    This does not publish the draft.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="complete_skill_upload")
        normalized_paths = _validate_staged_skill_paths([file.path for file in files])
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with SkillService.with_session(role=role) as svc:
            draft = await svc.get_draft(skill_id)
            if draft is None:
                raise ToolError(f"Skill '{skill_id}' not found")
            if draft.draft_revision != base_revision:
                raise TracecatValidationError(
                    "Draft revision conflict",
                    detail={
                        "code": "draft_revision_conflict",
                        "current_revision": draft.draft_revision,
                    },
                )

            incoming_paths = set(normalized_paths)
            operations: list[SkillDraftOperation] = [
                SkillDraftDeleteFileOp(path=path)
                for path in sorted(
                    file.path for file in draft.files if file.path not in incoming_paths
                )
            ]
            operations.extend(
                SkillDraftAttachUploadedBlobOp(
                    path=normalized_path,
                    upload_id=file.upload_id,
                )
                for file, normalized_path in zip(files, normalized_paths, strict=True)
            )
            return await svc.patch_draft(
                skill_id=skill_id,
                params=SkillDraftPatch(
                    base_revision=base_revision,
                    operations=operations,
                ),
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise _skill_validation_tool_error(e) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to complete skill upload", error_type=type(e).__name__)
        raise ToolError(f"Failed to complete skill upload: {e}") from None


@mcp.tool()
async def publish_skill(
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
) -> SkillVersionRead:
    """Publish a skill draft into an immutable skill version.

    Only published skills can be attached to agent presets. Presets that
    already have this skill attached pick up the new version automatically on
    their next run; no `update_agent_preset` call is needed afterwards.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillService.with_session(role=role) as svc:
            return await svc.publish_skill(skill_id)
    except ToolError:
        raise
    except ValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except TracecatNotFoundError as e:
        raise ToolError(str(e)) from e
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to publish skill", error_type=type(e).__name__)
        raise ToolError(f"Failed to publish skill: {e}") from None


# ── Agent Presets ────────────────────────────────────────────────────────────


async def _collect_agent_response(
    session_id: uuid.UUID,
    workspace_id: uuid.UUID,
    timeout: float,
    last_id: str,
    stream_id: uuid.UUID | None = None,
) -> str | AgentAwaitingApprovalResponse:
    """Poll Redis agent stream and return text output or pending approval state."""
    stream = await AgentStream.new(
        session_id=session_id, workspace_id=workspace_id, stream_id=stream_id
    )
    text_parts: list[str] = []
    approval_items: dict[str, AgentApprovalItemResponse] = {}

    async def _not_disconnected() -> bool:
        return False

    try:
        async with asyncio.timeout(timeout):
            async for event in stream._stream_events(
                _not_disconnected, last_id=last_id
            ):
                match event:
                    case StreamEnd():
                        break
                    case StreamError(error=err):
                        raise ToolError(f"Agent error: {err}")
                    case StreamDelta(event=delta) if isinstance(
                        delta, UnifiedStreamEvent
                    ):
                        if delta.type == StreamEventType.TEXT_DELTA and delta.text:
                            text_parts.append(delta.text)
                        elif delta.type == StreamEventType.APPROVAL_REQUEST:
                            for item in delta.approval_items or []:
                                approval_items[item.id] = AgentApprovalItemResponse(
                                    tool_call_id=item.id,
                                    tool_name=item.name,
                                    args=item.input,
                                )
    except TimeoutError:
        raise ToolError(f"Agent response timed out after {timeout}s") from None

    if approval_items:
        return AgentAwaitingApprovalResponse(
            status="awaiting_approval",
            session_id=session_id,
            items=list(approval_items.values()),
            partial_output="".join(text_parts) or None,
        )

    return "".join(text_parts) or "(no output)"


@mcp.tool()
async def list_agent_presets(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetListItem]:
    """List saved agent preset slugs and names.

    Use `get_agent_preset` for the full preset definition.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with AgentPresetService.with_session(role=role) as svc:
            presets = await svc.list_presets()
        page = _paginate_items(
            [
                AgentPresetListItem(
                    slug=preset.slug,
                    name=preset.name,
                )
                for preset in presets
            ],
            tool_name="list_agent_presets",
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        return page
    except ToolError:
        raise
    except Exception as e:
        logger.error("Failed to list agent presets", error=str(e))
        raise ToolError(f"Failed to list agent presets: {e}") from None


@mcp.tool()
async def get_agent_preset(
    workspace_id: uuid.UUID, preset_slug: str
) -> AgentPresetWithChannelToolsRead:
    """Get the full configuration for a saved agent preset by slug.

    `channel_tools` lists tools the agent's channel connections grant.
    `resource_bindings[].tools` lists each bound table's or case's tools, and
    `skill_resource_bindings[].tools` lists the tools for resources that attached
    skills declare. Set approvals for any of them in `update_agent_preset`'s
    `tool_approvals`, keyed by the exact `tools[].name`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            preset_read = await svc.build_preset_read(preset)
            channel_tools = await svc.list_channel_tools(preset.id)
        return AgentPresetWithChannelToolsRead(
            **preset_read.model_dump(),
            channel_tools=channel_tools.groups,
            channel_tools_failed_plugins=channel_tools.failed_plugins,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error(
            "Failed to get agent preset", error=str(e), preset_slug=preset_slug
        )
        raise ToolError(f"Failed to get agent preset: {e}") from None


@mcp.tool()
async def list_agent_preset_approver_options(
    workspace_id: uuid.UUID,
    search: str | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetApproverRead]:
    """List the members, groups, and roles of this workspace that can approve.

    Pass picked entries' `kind` and `id` to `add_agent_preset_approvers`.

    Args:
        workspace_id: The workspace ID.
        search: Match names, and emails for people.
        limit: Maximum number of entries to return.
        cursor: `next_cursor` from a previous page.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update", "workspace:member:read")
        page = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with AgentPresetApproverService.with_session(role=role) as svc:
            options = await svc.list_options(page, search=search)
        return MCPPaginatedResponse(
            items=options.items,
            next_cursor=options.next_cursor,
            prev_cursor=options.prev_cursor,
            has_more=options.has_more,
            has_previous=options.has_previous,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(
            "Agent approvers need the RBAC add-ons entitlement on this "
            "organization's plan"
        ) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list agent preset approver options", error=str(e))
        raise ToolError(f"Failed to list agent preset approver options: {e}") from None


@mcp.tool()
async def list_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetApproverRead]:
    """List who may approve an agent preset's tool calls.

    No approvers means the default rule: anyone who may run the agent decides.

    Args:
        workspace_id: The workspace ID.
        preset_slug: The agent preset slug.
        limit: Maximum number of approvers to return.
        cursor: `next_cursor` from a previous page.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        page = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            approvers_service = AgentPresetApproverService(svc.session, role=role)
            approvers = await approvers_service.list_approvers(preset.id, page)
        return MCPPaginatedResponse(
            items=approvers.items,
            next_cursor=approvers.next_cursor,
            prev_cursor=approvers.prev_cursor,
            has_more=approvers.has_more,
            has_previous=approvers.has_previous,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(
            "Agent approvers need the RBAC add-ons entitlement on this "
            "organization's plan"
        ) from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(
            "Failed to list agent preset approvers",
            error=str(e),
            preset_slug=preset_slug,
        )
        raise ToolError(f"Failed to list agent preset approvers: {e}") from None


@mcp.tool()
async def add_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    approvers: list[AgentPresetApproverRef],
) -> list[AgentPresetApproverRead]:
    """Add who may approve an agent preset's tool calls; applies at once.

    Each approver is `{kind, id}` from `list_agent_preset_approver_options`,
    with `kind` one of `user`, `group`, or `role`. Already-listed approvers
    and repeats are ignored. Once any approver is listed, only listed
    approvers and workspace admins can decide the agent's tool calls.
    """
    try:
        params = AgentPresetApproversUpdate(approvers=approvers)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            approvers_service = AgentPresetApproverService(svc.session, role=role)
            return await approvers_service.add_approvers(preset.id, params.approvers)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(
            "Agent approvers need the RBAC add-ons entitlement on this "
            "organization's plan"
        ) from e
    except (ValidationError, TracecatValidationError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(
            "Failed to add agent preset approvers",
            error=str(e),
            preset_slug=preset_slug,
        )
        raise ToolError(f"Failed to add agent preset approvers: {e}") from None


@mcp.tool()
async def remove_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    approvers: list[AgentPresetApproverRef],
) -> str:
    """Remove approvers from an agent preset; applies at once.

    Each approver is `{kind, id}`. Approvers not listed are ignored. Removing
    the last approver restores the default rule: anyone who may run the agent
    decides.
    """
    try:
        params = AgentPresetApproversUpdate(approvers=approvers)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            approvers_service = AgentPresetApproverService(svc.session, role=role)
            await approvers_service.remove_approvers(preset.id, params.approvers)
        return f"Approvers no longer listed on '{preset_slug}'"
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except EntitlementRequired as e:
        raise ToolError(
            "Agent approvers need the RBAC add-ons entitlement on this "
            "organization's plan"
        ) from e
    except (ValidationError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(
            "Failed to remove agent preset approvers",
            error=str(e),
            preset_slug=preset_slug,
        )
        raise ToolError(f"Failed to remove agent preset approvers: {e}") from None


@mcp.tool()
async def run_agent_preset(
    workspace_id: uuid.UUID,
    preset_slug: str,
    prompt: str,
    timeout_seconds: int = 120,
) -> str | AgentAwaitingApprovalResponse:
    """Run an agent preset with a prompt and return text or approval status.

    Creates an ephemeral session, triggers the agent workflow, and waits
    for the response. The agent has access to all tools configured on the preset
    and its skills.

    Args:
        workspace_id: The workspace ID (from list_workspaces).
        preset_slug: Slug of the agent preset to run (from list_agent_presets).
        prompt: The user prompt to send to the agent.
        timeout_seconds: Max seconds to wait for response (default 120, max 300).

    Returns:
        Plain text agent response, or a JSON object with
        ``status="awaiting_approval"`` when a tool call is pending review.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        timeout = min(max(timeout_seconds, 10), 300)

        # Resolve preset
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(f"Agent preset '{preset_slug}' not found")
            version = await svc.resolve_agent_preset_version(slug=preset_slug)

        # Create ephemeral session and run turn
        async with AgentSessionService.with_session(role=role) as svc:
            session = await svc.create_session(
                AgentSessionCreate(
                    title=f"MCP: {prompt[:50]}",
                    entity_type=AgentSessionEntity.AGENT_PRESET,
                    entity_id=preset.id,
                    agent_preset_id=preset.id,
                    agent_preset_version_id=version.id,
                )
            )
            # Mint the stream id in the caller so the producer (run_turn pins
            # this id) and the consumer (below) share the same suffixed key.
            stream_id = uuid.uuid4()
            await svc.run_turn(
                session.id,
                BasicChatRequest(message=prompt),
                active_stream_id=stream_id,
            )

        # Collect text from Redis stream
        if role.workspace_id is None:
            raise ToolError("Workspace ID is required")
        # The fresh per-turn key is empty before this run, so read from 0-0.
        return await _collect_agent_response(
            session.id,
            role.workspace_id,
            timeout,
            "0-0",
            stream_id,
        )
    except ToolError:
        raise
    except Exception as e:
        logger.error("Failed to run agent preset", error=str(e))
        raise ToolError(f"Failed to run agent preset: {e}") from None


# ---------------------------------------------------------------------------
# Agent catalog model matching
# ---------------------------------------------------------------------------


def _catalog_match_tool_error(exc: Exception, action: str) -> ToolError:
    """Map an agent catalog model-match failure to a clear MCP tool error."""
    match exc:
        case ToolError():
            return exc
        case ScopeDeniedError():
            return ToolError(
                f"Missing required scope: {', '.join(exc.required_scopes)}"
            )
        case TracecatNotFoundError() | TracecatValidationError() | ValueError():
            return ToolError(str(exc))
    logger.error(f"Failed to {action}", error=str(exc))
    return ToolError(f"Failed to {action}")


@mcp.tool()
async def get_agent_catalog_model_match(
    catalog_id: uuid.UUID,
    org_id: uuid.UUID | None = None,
    query: str | None = None,
    limit: int = 20,
) -> CatalogModelMatchRead:
    """Inspect an org catalog row's active match (override or auto) and override options.

    Custom-provider and cloud catalog rows are auto-matched on a best-effort
    basis (exact cloud entry -> origin lab -> reference host); this tool returns
    the active match, its ``match_state`` (``auto``, ``user``, ``cleared``,
    ``unavailable``, or ``unmatched``), and ranked bundled candidates with
    estimated per-token rates so an admin can override the choice via
    ``set_agent_catalog_model_match``. Requires ``agent:read``.

    Args:
        catalog_id: Catalog entry ID.
        org_id: Organization ID. Required when the connection covers more than
            one organization; may be omitted for single-org connections.
        query: Optional search string to filter across bundled provider models
            of the same modality (matches provider name, model name, and base model ID).
        limit: Maximum number of ranked candidates to return (1-100, default 20).
    """
    try:
        if not 1 <= limit <= 100:
            raise ToolError("limit must be between 1 and 100")
        role = await _resolve_org_role(org_id)
        resolved_org_id = _role_organization_id(role)
        check_scopes(role, "agent:read")
        resolved_catalog_id = _coerce_uuid_arg(catalog_id, "catalog_id")
        token = ctx_role.set(role)
        try:
            async with get_async_session_context_manager() as session:
                service = AgentCatalogMatchService(session=session)
                return await service.get_catalog_model_match(
                    org_id=resolved_org_id,
                    catalog_id=resolved_catalog_id,
                    query=query,
                    limit=limit,
                )
        finally:
            ctx_role.reset(token)
    except Exception as e:
        raise _catalog_match_tool_error(e, "get agent catalog model match") from e


@mcp.tool()
async def set_agent_catalog_model_match(
    catalog_id: uuid.UUID,
    match_id: str,
    org_id: uuid.UUID | None = None,
) -> AgentCatalogRead:
    """Set a persistent bundled model match override on an org catalog row (custom or cloud).

    Overrides the row's automatic match with the chosen bundled entry's
    estimated per-token and long-context tier rates, reasoning levels,
    capability flags, and fallback context/output limits (server-reported limits
    still win on custom rows). Stored as a stable key that persists across
    catalog refreshes and snapshot updates. Requires ``agent:update``.

    Args:
        catalog_id: Catalog entry ID.
        match_id: Bundled match ID returned by ``get_agent_catalog_model_match``,
            either a provider-specific entry (e.g. ``anthropic:claude-sonnet-4-6``
            or ``openrouter:meta-llama/llama-3.3-70b-instruct``) or a canonical
            ``lab/model`` base model ID when no priced provider entry exists.
        org_id: Organization ID. Required when the connection covers more than
            one organization; may be omitted for single-org connections.
    """
    try:
        role = await _resolve_org_role(org_id)
        resolved_org_id = _role_organization_id(role)
        check_scopes(role, "agent:update")
        resolved_catalog_id = _coerce_uuid_arg(catalog_id, "catalog_id")
        token = ctx_role.set(role)
        try:
            async with get_async_session_context_manager() as session:
                service = AgentCatalogMatchService(session=session)
                updated = await service.set_catalog_model_match(
                    org_id=resolved_org_id,
                    catalog_id=resolved_catalog_id,
                    match_id=match_id,
                )
                await session.commit()
                return AgentCatalogRead.model_validate(updated)
        finally:
            ctx_role.reset(token)
    except Exception as e:
        raise _catalog_match_tool_error(e, "set agent catalog model match") from e


@mcp.tool()
async def clear_agent_catalog_model_match(
    catalog_id: uuid.UUID,
    org_id: uuid.UUID | None = None,
) -> AgentCatalogRead:
    """Override an org catalog row (custom or cloud) to unmatched / no price.

    Clears any active auto-match or user override so future usage records no
    estimated cost (past ledger rows are unchanged) and inherited fallback facts
    are not applied. Persists across refreshes; reversible via
    ``set_agent_catalog_model_match``. Requires ``agent:update``.

    Args:
        catalog_id: Catalog entry ID.
        org_id: Organization ID. Required when the connection covers more than
            one organization; may be omitted for single-org connections.
    """
    try:
        role = await _resolve_org_role(org_id)
        resolved_org_id = _role_organization_id(role)
        check_scopes(role, "agent:update")
        resolved_catalog_id = _coerce_uuid_arg(catalog_id, "catalog_id")
        token = ctx_role.set(role)
        try:
            async with get_async_session_context_manager() as session:
                service = AgentCatalogMatchService(session=session)
                updated = await service.clear_catalog_model_match(
                    org_id=resolved_org_id,
                    catalog_id=resolved_catalog_id,
                )
                await session.commit()
                return AgentCatalogRead.model_validate(updated)
        finally:
            ctx_role.reset(token)
    except Exception as e:
        raise _catalog_match_tool_error(e, "clear agent catalog model match") from e


# ---------------------------------------------------------------------------
# Tunnels
# ---------------------------------------------------------------------------


def _tunnel_tool_error(exc: Exception, action: str) -> ToolError:
    """Map a tunnel tool failure to the message the REST routes would give."""
    match exc:
        case ToolError():
            return exc
        case ScopeDeniedError():
            return ToolError(
                f"Missing required scope: {', '.join(exc.required_scopes)}"
            )
        case EntitlementRequired():
            return ToolError(
                "Tunnels need the tunnels entitlement on this organization's plan"
            )
        case IntegrityError():
            return ToolError("A tunnel with this name already exists in the workspace")
        case PaginationError():
            return ToolError(str(exc.detail))
        case PangolinError():
            return ToolError("Failed to read the tunnel status from Pangolin")
        case (
            TunnelGatewayUnavailableError()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | ValueError()
        ):
            return ToolError(str(exc))
    logger.error(f"Failed to {action}", error=str(exc))
    return ToolError(f"Failed to {action}")


@mcp.tool()
async def list_tunnels(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[TunnelRead]:
    """List the workspace's network tunnels, oldest first.

    A tunnel lets actions and agents reach hosts in a private network. Each
    has a ``provider`` (``native`` or ``pangolin``), its ``allowed_targets``,
    and whether it is ``enabled``. Requires the tunnels entitlement, like
    every tunnel tool.

    Args:
        workspace_id: The workspace ID.
        limit: Maximum tunnels per page.
        cursor: Cursor for the next page.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:read")
        page_params = PageParams(
            limit=_normalize_limit(
                limit,
                default=config.TRACECAT__LIMIT_DEFAULT,
                max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
            ),
            cursor=cursor,
        )
        async with TunnelsService.with_session(role=role) as svc:
            page = await svc.list_tunnels(page_params)
        return MCPPaginatedResponse[TunnelRead](
            items=[TunnelRead.from_database(tunnel) for tunnel in page.items],
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _tunnel_tool_error(e, "list tunnels") from e


@mcp.tool()
async def get_tunnel_status(
    workspace_id: uuid.UUID, tunnel_id: uuid.UUID
) -> TunnelStatusRead:
    """Get whether a tunnel's site is connected.

    ``site_online`` is true while the site agent or connector is connected,
    and null for a Pangolin tunnel whose site Tracecat does not manage.
    Requires the tunnels entitlement.

    Args:
        workspace_id: The workspace ID.
        tunnel_id: The tunnel ID.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:read")
        async with TunnelsService.with_session(role=role) as svc:
            tunnel = await svc.get_tunnel(_coerce_uuid_arg(tunnel_id, "tunnel_id"))
            return await svc.get_tunnel_status(tunnel)
    except Exception as e:
        raise _tunnel_tool_error(e, "get tunnel status") from e


@mcp.tool()
async def create_native_tunnel(
    workspace_id: uuid.UUID,
    name: str,
    allowed_targets: list[TunnelTarget],
    description: str | None = None,
) -> NativeTunnelCreated:
    """Create a native tunnel, served by Tracecat's tunnel server.

    Needs the tunnels entitlement and the tunnel server enabled on this
    deployment. Returns the tunnel and a one-time enrollment: a code and the
    Docker, Kubernetes and Linux commands that install the site agent with it.
    The Docker and Kubernetes commands are null without a configured agent
    image, and the Linux command is null until the tunnel server reports its
    install script. The code is shown only here; call issue_tunnel_enroll_code
    for a new one.

    Args:
        workspace_id: The workspace ID.
        name: Workspace-unique name, lowercase letters, digits, ``-`` and ``_``.
        allowed_targets: Hosts the tunnel may reach, each an exact hostname
            or IP address with its TCP ports, e.g.
            ``[{"host": "splunk.internal", "ports": [8089]}]``.
        description: Optional description.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:create")
        params = NativeTunnelCreate(
            name=name, description=description, allowed_targets=allowed_targets
        )
        async with TunnelsService.with_session(role=role) as svc:
            return await svc.create_native_tunnel(params)
    except Exception as e:
        raise _tunnel_tool_error(e, "create native tunnel") from e


@mcp.tool()
async def issue_tunnel_enroll_code(
    workspace_id: uuid.UUID, tunnel_id: uuid.UUID
) -> NativeTunnelEnrollment:
    """Issue a new enrollment code for a native tunnel's site agent.

    Use it to install the agent again or move it to another host. Replaces
    any unused code. The running agent keeps working until a site enrolls
    with the new code, which revokes the earlier agent's certificate. The
    code and install commands are shown only here. Requires the tunnels
    entitlement.

    Args:
        workspace_id: The workspace ID.
        tunnel_id: The native tunnel's ID.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:update")
        async with TunnelsService.with_session(role=role) as svc:
            tunnel = await svc.get_tunnel(_coerce_uuid_arg(tunnel_id, "tunnel_id"))
            return await svc.issue_enroll_code(tunnel)
    except Exception as e:
        raise _tunnel_tool_error(e, "issue tunnel enrollment code") from e


# Load optional installed MCP extensions after all built-in tools are registered
# so extension tools inherit auth/middleware and cannot shadow built-ins.
load_mcp_extensions(mcp)
