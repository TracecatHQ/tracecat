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
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import PurePosixPath
from typing import (
    Annotated,
    Any,
    Literal,
    NamedTuple,
    NotRequired,
    TypedDict,
    cast,
)

import orjson
import yaml
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from google.protobuf.json_format import MessageToDict
from mcp.types import ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
    model_serializer,
)
from redis.asyncio import Redis as AsyncRedis
from slugify import slugify
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.session_views.service import AgentSessionViewsService
from tracecat_ee.cases.views.schemas import (
    CaseViewCreate,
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
    NativeTunnelEnrollment,
    TunnelProvider,
    TunnelRead,
    TunnelTarget,
)
from tracecat_ee.tunnels.service import TunnelsService
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate
from tracecat_ee.workflow_run_views.service import WorkflowRunViewsService

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.authoring_context import (
    ActionDiscoveryResponse,
    build_example_from_schema,
    evaluate_configuration,
    load_oauth_inventory,
    load_secret_inventory,
    optional_secret_names,
    secrets_to_requirements,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.channels.bots.udf_auth import (
    SlackChannelBotUdfAuthRead,
    get_slack_udf_bot_auth,
    set_slack_udf_bot_auth,
)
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
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetUpdate,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyBindingRead,
    AgentProviderKeyCreate,
    AgentProviderKeyRead,
    AgentProviderKeyUpdate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.builtin_views import BuiltinAgentSessionViewsService
from tracecat.agent.session.schemas import AgentSessionCreate
from tracecat.agent.session.search import AgentSessionSearchService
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
    SkillDownloadPreparedFile,
    SkillDraftAttachUploadedBlobOp,
    SkillDraftDeleteFileOp,
    SkillDraftFileRead,
    SkillDraftOperation,
    SkillDraftPatch,
    SkillDraftRead,
    SkillPath,
    SkillUploadSessionCreate,
    SkillValidationErrorDetail,
)
from tracecat.agent.skill.service import SkillService
from tracecat.agent.skill.tags.service import SkillTagsService
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.events import StreamDelta, StreamEnd, StreamError
from tracecat.agent.subagents import AgentSubagentsConfig, AttachedSubagentRef
from tracecat.agent.tools import create_tool_from_registry
from tracecat.audit.logger import AuditEventDetails, audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.authz.service import MembershipService
from tracecat.build_info import AppVersionRead, get_app_version_info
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
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
)
from tracecat.cases.durations.service import CaseDurationDefinitionService
from tracecat.cases.enums import (
    CaseClosureProperty,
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
from tracecat.cases.event_schemas import (
    CaseEventRead,
    CaseEventsWithUsers,
    CaseStateRead,
)
from tracecat.cases.events import CaseEventsService
from tracecat.cases.replay import CaseStateService
from tracecat.cases.schemas import (
    CaseAggregateRequest,
    CaseBatchResponse,
    CaseCommentCreate,
    CaseCommentRead,
    CaseCommentThreadRead,
    CaseCommentUpdate,
    CaseCreate,
    CaseFieldCreate,
    CaseFieldRead,
    CaseFieldUpdate,
    CaseTaskCreate,
    CaseTaskUpdate,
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
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.change_sets.overrides import (
    OverridesService,
    export_override_records,
)
from tracecat.change_sets.schemas import OverrideRecord
from tracecat.change_sets.types import OverrideExportCutOff, OverrideFilters
from tracecat.chat.schemas import BasicChatRequest
from tracecat.content_pack.schemas import (
    CategoryRead,
    ConnectionTestOutcome,
    ConnectionTestRequest,
    ContentPackRead,
    InstallStatusRead,
    ModelStatusRead,
)
from tracecat.content_pack.service import (
    ContentPackDisabledError,
    ContentPackService,
)
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import (
    Action,
    CaseTask,
    SkillTag,
    TableColumn,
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
    TracecatExpressionError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.expressions import patterns as expr_patterns
from tracecat.expressions.functions import FUNCTION_MAPPING
from tracecat.expressions.parser.core import parser as expr_parser
from tracecat.forms.access import can_read_form_config
from tracecat.forms.enums import FormStatus
from tracecat.forms.exceptions import FormError
from tracecat.forms.schemas import FormConfig, FormUpdate
from tracecat.forms.service import FormsService
from tracecat.identifiers.workflow import (
    WorkflowExecutionID,
    WorkflowIDShort,
    WorkflowUUID,
    exec_id_to_parts,
)
from tracecat.integrations.enums import (
    IntegrationStatus,
    MCPAuthType,
    OAuthGrantType,
)
from tracecat.integrations.mcp_headers import stored_header_names
from tracecat.integrations.providers import all_providers
from tracecat.integrations.service import IntegrationService
from tracecat.knowledge.enums import (
    KnowledgeKind,
    KnowledgeLevel,
    KnowledgeSignal,
    KnowledgeSource,
    KnowledgeStatus,
)
from tracecat.knowledge.schemas import (
    AttackTechniqueID,
    KnowledgeEntryCasePage,
    KnowledgeEntryCreate,
    KnowledgeEntryPage,
    KnowledgeEntryRead,
    KnowledgeEntryUpdate,
)
from tracecat.knowledge.service import KnowledgeService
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
    MCPEntitlementListMiddleware,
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
    ValidationResponse,
    WorkflowActionDetailResponse,
    WorkflowActionIndexEntry,
    WorkflowActionListResponse,
    WorkflowActionLockResponse,
    WorkflowActionRunEntry,
    WorkflowActionRunsResponse,
    WorkflowActionSummary,
    WorkflowEditDocument,
    WorkflowGraphResponse,
    WorkflowLayout,
    WorkflowYamlPayload,
)
from tracecat.mcp.workflow_graph import build_workflow_graph
from tracecat.notifications.enums import (
    NotificationResourceType,
    NotificationStatus,
    SubscriptionState,
)
from tracecat.notifications.schemas import (
    MessageCreate,
    NotificationPreferenceRead,
    NotificationRead,
    NotificationUpdate,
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
from tracecat.query.aggregations import AggSpec, GroupBySpec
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
    ResponseActionCall,
    ResponseActionCheckRunCreate,
    ResponseActionClassification,
    ResponseActionCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.enums import SecretType
from tracecat.secrets.service import SecretsService, secret_key_names
from tracecat.storage import blob
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    retrieve_stored_object,
)
from tracecat.tables.common import coerce_optional_to_utc_datetime
from tracecat.tables.enums import RowChangeOperation, SqlType, TableSchemaEventType
from tracecat.tables.folders.service import TableFolderService
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import (
    TableAggregateRequest,
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableUpdate,
)
from tracecat.tables.service import TablesService
from tracecat.tags.schemas import TagCreate, TagRead, TagUpdate
from tracecat.tags.service import TagsService
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.service import OrgLimitsService
from tracecat.triage.enums import (
    HypothesisKind,
    MitreTactic,
)
from tracecat.triage.metrics import TriageMetricsService
from tracecat.triage.schemas import (
    CaseTriageRead,
    CaseTriageSettingsRead,
    CaseTriageSettingsUpdate,
    HypothesisCreate,
    ToolCallDetailRead,
    TriageEvalMetricsRead,
)
from tracecat.triage.service import CaseTriageService, CaseTriageSettingsService
from tracecat.triggers.dependencies import TRIGGERS_ENTITLEMENT
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
    TriggerBindingHealth,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.runs.service import TriggerRunsService
from tracecat.triggers.schemas import (
    TRIGGER_SEARCH_MAX_LENGTH,
    BindingTarget,
    EventSourceConfig,
    EventSourceCreate,
    EventSourceUpdate,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerConfig,
    TriggerCreate,
    TriggerOrderBy,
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
from tracecat.workflow.executions.correlation import (
    CASE_TASK_CORRELATION_KIND,
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.enums import (
    WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES,
    ExecutionType,
    TriggerType,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.executions.rerun import WorkflowRerunPlan
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionEventCompact,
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


async def _list_mcp_integrations(role: Role) -> list[IntegrationMCPItem]:
    """List workspace MCP integrations attachable to agent presets."""
    async with IntegrationService.with_session(role=role) as svc:
        mcp_integrations = await svc.list_mcp_integrations()
    return [
        IntegrationMCPItem(
            id=integration.id,
            name=integration.name,
            slug=integration.slug,
            description=integration.description,
            server_type=integration.server_type,
            auth_type=integration.auth_type,
            oauth_integration_id=integration.oauth_integration_id,
            tunnel_id=integration.tunnel_id,
            timeout=integration.timeout,
            custom_header_names=(
                stored_header_names(integration.encrypted_headers)
                if integration.server_type == "http"
                else []
            ),
        )
        for integration in mcp_integrations
    ]


async def _list_oauth_providers(role: Role) -> list[OAuthProviderInventoryItem]:
    """List workspace OAuth providers with deterministic workspace-level status."""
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

        oauth_providers: list[OAuthProviderInventoryItem] = []
        for provider_impl in all_providers():
            metadata = provider_impl.metadata
            integration = existing.get((provider_impl.id, provider_impl.grant_type))
            oauth_providers.append(
                OAuthProviderInventoryItem(
                    provider_id=provider_impl.id,
                    name=metadata.name,
                    description=metadata.description,
                    grant_type=provider_impl.grant_type,
                    enabled=metadata.enabled,
                    requires_config=metadata.requires_config,
                    integration_status=(
                        integration.status
                        if integration
                        else IntegrationStatus.NOT_CONFIGURED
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
                    grant_type=custom_provider.grant_type,
                    enabled=True,
                    requires_config=True,
                    integration_status=(
                        integration.status
                        if integration
                        else IntegrationStatus.NOT_CONFIGURED
                    ),
                )
            )

        return oauth_providers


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
    # Workspace visible to the MCP caller.
    id: uuid.UUID
    name: str
    org_id: uuid.UUID
    org_slug: str


class WorkspaceAttachmentTypesResponse(BaseModel):
    # Attachment file types allowed in a workspace.
    # ``allowed_*`` is the workspace override, null when system defaults apply.
    allowed_extensions: list[str] | None
    allowed_mime_types: list[str] | None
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
    # Workflow summary returned by ``create_workflow`` and ``list_workflows``.
    id: WorkflowUUID
    title: str
    description: str
    status: str
    version: int | None = None
    alias: str | None = None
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


class WorkflowMetadataResponse(BaseModel):
    # Workflow metadata and draft, optionally with inline definition YAML.
    id: WorkflowUUID
    title: str
    description: str
    status: str
    version: int | None
    alias: str | None
    entrypoint: str | None
    draft_revision: str
    # Typed in Python; declared as a free-form object so the tool's output
    # schema does not inline the whole workflow DSL.
    draft_document: Annotated[WorkflowEditDocument, WithJsonSchema({"type": "object"})]
    definition_transport: Literal["inline", "too_large"] | None = None
    definition_size_bytes: int | None = None
    inline_limit_bytes: int | None = None
    definition_yaml: str | None = None

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(*args, **kwargs)


class WorkflowUpdateResponse(BaseModel):
    # Workflow update confirmation.
    id: WorkflowUUID
    mode: Literal["metadata", "patch", "replace"]


class WorkflowFolderCreatedResponse(BaseModel):
    # Created workflow folder response.
    folder_id: uuid.UUID
    path: str
    created_paths: list[str]
    already_existed: bool


class WorkflowTreeFolderItem(BaseModel):
    # Folder item in the workflow tree response.
    type: Literal["folder"]
    path: str
    name: str
    depth: int


class WorkflowTreeWorkflowItem(BaseModel):
    # Workflow item in the workflow tree response.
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
    # Paginated workflow tree response.
    pass


class WorkflowMoveItem(BaseModel):
    # Workflow move candidate/result item.
    workflow_id: WorkflowUUID
    title: str


class WorkflowMoveError(BaseModel):
    # Per-workflow move error.
    workflow_id: str
    error: str


class WorkflowMoveResponse(BaseModel):
    # Bulk workflow move response.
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
    skill_id: uuid.UUID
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
    workflow_id: WorkflowUUID
    status: Literal["success", "failure"]
    message: str
    version: int | None = None
    errors: list[MCPValidationErrorPayload] = Field(default_factory=list)


class TemplateValidationResponse(BaseModel):
    valid: bool
    action_name: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class CustomRegistrySyncResult(BaseModel):
    repository_id: uuid.UUID
    origin: str
    version: str | None = None
    commit_sha: str | None = None
    actions_count: int | None = None
    forced: bool = False
    error: str | None = None


class CustomRegistrySyncResponse(BaseModel):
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


class WorkflowExecutionCancelResponse(BaseModel):
    execution_id: str
    message: str


class CaseTaskRunStartedResponse(WorkflowRunStartedResponse):
    """Case-task workflow execution start response."""

    task_id: uuid.UUID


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
    tags: dict[str, str] | None = Field(default=None)


class SecretMetadataResponse(BaseModel):
    """Secret metadata response without secret values."""

    id: uuid.UUID
    name: str
    type: SecretType
    environment: str
    keys: list[str]
    tags: dict[str, str] | None = None


class CaseCreatedResponse(BaseModel):
    """Case creation response."""

    message: str
    id: uuid.UUID
    short_id: str
    assignee_id: uuid.UUID | None = Field(default=None)


class AgentPresetListItem(BaseModel):
    """Compact agent preset listing item."""

    slug: str
    name: str


class MCPAgentModelRef(BaseModel):
    """Model identity, as `create_agent_preset` and `update_agent_preset` take it."""

    model_provider: str
    model_name: str


class MCPAgentModelItem(MCPAgentModelRef):
    """Compact workspace-enabled LLM model entry for MCP callers."""

    is_default: bool
    reasoning_levels: list[str] | None = Field(
        default=None, description="Supported reasoning efforts; null if unknown."
    )
    default_reasoning_level: str
    # Loose objects keep the tool schema small; the catalog models they are
    # dumped from stay the contract (`ModelContextWindowWarning`,
    # `ModelLifecycleRead`).
    context_window_warning: dict[str, Any] | None = Field(
        default=None,
        description="Set when the context window is below the recommended minimum.",
    )
    lifecycle: dict[str, Any] | None = Field(
        default=None,
        description="Provider deprecation: status, retires_on, replacement.",
    )


class MCPAgentModelListResponse(BaseModel):
    """Enabled LLM models for a workspace."""

    items: list[MCPAgentModelItem]
    default_model: MCPAgentModelRef | None = Field(default=None)
    has_org_default: bool
    workspace_subset_disabled: bool


class IntegrationMCPItem(BaseModel):
    """Workspace MCP integration attachable to agent presets via `mcp_integration_ids`."""

    id: uuid.UUID
    name: str
    slug: str
    description: str | None = Field(default=None)
    server_type: str
    auth_type: MCPAuthType
    oauth_integration_id: uuid.UUID | None = Field(default=None)
    tunnel_id: uuid.UUID | None = Field(default=None)
    timeout: float | None = Field(default=None)
    custom_header_names: list[str] = Field(
        default_factory=list,
        description="Names of the stored custom HTTP headers; values are never returned.",
    )


class OAuthProviderInventoryItem(BaseModel):
    """Workspace OAuth provider and its connection status."""

    provider_id: str
    name: str
    description: str | None = Field(default=None)
    grant_type: OAuthGrantType
    enabled: bool
    requires_config: bool
    integration_status: IntegrationStatus


class TemplateUploadPreparedResponse(BaseModel):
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
    " For whole-directory hydration, prefer `prepare_skill_download` and "
    "fetch each presigned URL over HTTP instead of per-file reads."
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
Tracecat security automation server: workflows, cases, tables, and agents.

Call `list_workspaces` first; almost every tool takes its `workspace_id`. Tool
schemas and descriptions are the source of truth for tool arguments. List tools
page with `limit` and `cursor`. Resources (read on demand):
- `tracecat://platform/dsl-reference`: workflow YAML, expressions, `FN.*`
  functions, trigger payloads, form config.
- `tracecat://platform/authoring-guide`: graph shape, `run_if`, joins, loops,
  batching, agent presets.
- `tracecat://platform/domain-reference`: enum values.
- `tracecat://workspaces/{workspace_id}/action-catalog`: every action (large;
  prefer `list_actions`).

## Build and run automations
A workflow is a YAML graph of actions. Action names (`core.*`, `ai.*`,
`tools.<integration>.<action>`) go in `definition.actions[].action`; they are
not MCP tools.
1. Discover: `list_actions` (`search` is one literal substring such as a product
   name; follow `next_cursor` while `has_more`), then `get_action` for exact
   args and required secrets. Prefer a `tools.*` integration action, then
   `core.http_request` / `core.http_paginate` and `core.transform.*`;
   `core.script.run_python` only for logic no action covers, never for API
   calls an action can make. Never invent action names. `list_variables`,
   `list_secrets_metadata`, `list_oauth_providers`, and `list_agent_models`
   show what a workflow can reference.
2. Author: `create_workflow` with `definition_yaml`. For an existing workflow,
   read with `list_workflow_actions`, `get_workflow_action`, or `get_workflow`,
   then `edit_workflow`: RFC 6902 ops against `base_revision` (the latest
   `draft_revision`), paths rooted at `/definition`, actions addressed as
   `/definition/actions/@<ref>`. Call `get_workflow_graph` before changing
   `run_if`, `depends_on`, or `join_strategy`, and do not repeat a condition
   its `gated_by` already lists. `update_workflow` sets metadata or whole YAML
   sections.
3. Test: `validate_workflow`, then `run_workflow` (runs the draft by default),
   then `get_workflow_execution`. Use `get_execution_action_result` when a
   result is truncated. To iterate on later steps, use
   `rerun_workflow_execution` (`dry_run=true` first) or `lock_workflow_action`.
   `validate_expression` checks one expression's syntax without a run.
4. Ship: `publish_workflow`, then turn on a trigger. Triggers start the
   published version. Per workflow: `update_webhook`, `update_case_trigger`,
   `update_form`, or a `schedules` section in the YAML. Shared or event-driven
   (schedule, table row, object storage, case event; workflow or agent
   targets): `create_trigger`, then `create_trigger_binding`.
5. Operate: `search_workflow_executions` finds runs across all workflows by
   status and time. `list_workflow_versions` shows what was published.

Expression rules that fail validation when broken:
- Values are `${{ ... }}` over `TRIGGER`, `ACTIONS.<ref>.result`,
  `SECRETS.<name>.<KEY>`, `VARS.<name>.<key>`, `ENV`, `FN.<fn>(...)`, and
  `var.<name>` inside `for_each`.
- Literals are `None`, `True`, `False`; `null`, `true`, `false` do not parse.
- Ternary is `a if cond else b`. A trailing `-> int|float|str|bool` is a cast.
- No inline comprehensions; use `core.transform.map` / `core.transform.filter`.
- OAuth tokens are `SECRETS.<provider_id>_oauth.<PROVIDER_ID_UPPER>_USER_TOKEN` or
  `..._SERVICE_TOKEN`, with `provider_id` from `list_oauth_providers`.

## Work cases
- Find and read: `search_cases` (filters, or a saved `view_id` from
  `list_case_views`), then `get_case`. To count or summarize, call
  `aggregate_cases` instead of paging through results.
- Write: `create_case` and `update_case` set status, priority, severity,
  verdict, assignee, tags, dropdowns, and custom `fields` (names from
  `list_case_fields`). `update_cases` applies one change to many cases;
  `assignee_id` is a `user_id` from `list_workspace_assignees`. `update_case`
  `tags` replaces every tag; use `add_case_tag` / `remove_case_tag` for one.
- Comments, tasks, attachments, linked table rows, sub-cases, and events have
  their own tools.
- Response actions (`list_response_actions`, `create_response_action`) are the
  workflows, registry actions, and agents runnable from a case: attach one to a
  task (`create_case_task`, then `run_case_task`) or run one from a comment
  (`create_case_comment` with `response_action_id`).
- To automate cases, build a workflow of `core.cases.*` actions and start it
  from a case trigger.

## Configure a workspace
- Variables: `create_variable`, `update_variable` (`values` replaces the whole
  key set). Not encrypted; never store credentials in them.
- Secrets: `list_secrets_metadata` and `get_secret_metadata` return names and
  keys only. No tool creates secrets or sets values; ask the user to add them
  in Tracecat.
- Integrations: `list_oauth_providers` and `list_mcp_integrations` are
  read-only. Tunnels to private hosts: `list_tunnels`, `create_native_tunnel`.
- Agents: `list_agent_models`, then `create_agent_preset` or
  `update_agent_preset` (tools from `actions`, `mcp_integration_ids`, and
  skills), then `run_agent_preset`. Never set `subagents[].preset_version`
  unless the user asks to pin. Skills always run their latest published
  version, so do not call `update_agent_preset` after `publish_skill`.
  History is read-only: `list_agent_preset_versions`, `list_skill_versions`.
- Skills: {_SKILL_FILE_WARNING}
- Tables: `create_table`, `create_column`, `insert_table_rows` (`upsert` needs
  the unique index from `create_column_index`), `update_table_rows`,
  `lookup_table_rows` (exact match), `search_table_rows` (text),
  `aggregate_table_rows` (counts and sums by group), `export_csv`
  (returns a download URL). Column types are uppercase. Keep table, column,
  and case field names under 63 characters.
- Template actions: `prepare_template_file_upload`, then
  `validate_template_action`; local file paths are not accepted.
"""

_MCP_INSTRUCTIONS_RENDERED = _render_prompt_text(_MCP_INSTRUCTIONS)

mcp = FastMCP(
    "tracecat-workflows",
    auth=auth,
    instructions=_MCP_INSTRUCTIONS_RENDERED,
    on_duplicate="error",
)

# ---------------------------------------------------------------------------
# Tool annotation presets — every `@mcp.tool()` passes exactly one of these
# ---------------------------------------------------------------------------

# Reads only; never changes Tracecat or external state.
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# Creates or appends; calling twice creates two things.
_ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
# Sets state to the given values; repeating the call changes nothing more.
_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
# Deletes, overwrites or revokes something that cannot be trivially restored.
_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)
# Runs workflows, agents or actions that can reach external systems.
_EXECUTES = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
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
mcp.add_middleware(MCPEntitlementListMiddleware())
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

Workflow YAML syntax, as passed in `definition_yaml` to `create_workflow` and
`update_workflow`. For MCP tool arguments, use each tool's schema.

## Workflow YAML Structure

Top-level sections, all optional: `definition`, `schedules`, `case_trigger`.
Canvas layout is automatic; omit `layout`.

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
        default: "medium"   # no default means required
    ref: first_action   # optional, defaults to the first action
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

schedules:             # run the published workflow on a timer
  - cron: "0 9 * * 1-5"
    status: online
  - every: PT1H        # ISO 8601 duration
    status: offline

case_trigger:          # run the published workflow on case events
  status: offline
  event_types: ["case_created", "case_updated"]
  tag_filters: ["malware", "phishing"]
```

`expects` types: `str`, `int`, `float`, `bool`, `datetime`, `duration`, `any`,
`list[T]`, `dict[K, V]`, `T | None`, `enum["a", "b"]`. A payload field
not declared in `expects` is rejected; an empty `expects` skips validation.

## Action Statement Fields

| Field | Type | Description |
|-------|------|-------------|
| `ref` | str (required) | Unique slug: lowercase letters, digits, underscores |
| `action` | str (required) | Action name from `list_actions`, e.g. `core.http_request` |
| `description` | str | What this action does |
| `args` | mapping | Action arguments; see `get_action` for the schema |
| `depends_on` | list[str] | Refs to wait for. `<ref>` follows success, `<ref>.error` runs on failure |
| `run_if` | expression | Skip this action when falsy |
| `for_each` | expression or list | Run once per item; avoid by default (see authoring guide) |
| `retry_policy` | object | `{max_attempts: int (1 = no retry, 0 = unlimited), timeout: seconds, retry_until: expression}` |
| `join_strategy` | str | `all` (default) or `any`, for an action with several parents |
| `start_delay` | float | Seconds to wait before starting |
| `wait_until` | str | Date and time to wait for; overrides `start_delay` |
| `environment` | str | Secrets environment override for this action |
| `tunnel` | str | Workspace tunnel that carries this action's HTTP(S) traffic |
| `mask_output` | bool | Redact this action's result in execution responses |

## Expression Syntax

Expressions are wrapped in `${{ }}`.

### Contexts
- `TRIGGER.<field>`: trigger input. Manual, webhook, schedule, and form runs
  get the inputs declared in `entrypoint.expects`; case and table triggers
  deliver the payloads below.
- `ACTIONS.<ref>.result`: result of any upstream action, not only a direct
  parent.
- `SECRETS.<secret_name>.<KEY>`: secret value. Names and keys come from
  `list_secrets_metadata`.
- `VARS.<variable_name>.<key>`: workspace variable.
- `ENV.<field>`: run metadata: `ENV.workflow.execution_id`,
  `ENV.workflow.trigger_type`, `ENV.workflow.start_time`, `ENV.workflow.url`,
  `ENV.workflow.execution_url`, `ENV.environment`, `ENV.workspace_id`,
  `ENV.app_url`, `ENV.workspace_url`.
- `var.<name>`: current `for_each` item, bound by
  `${{ for var.<name> in <list> }}`. There is no `LOCAL` context.

### Operators
- Logical: `||`, `&&`. Comparison: `==`, `!=`, `<`, `>`, `<=`, `>=`, `in`,
  `not in`. Arithmetic: `+`, `-`, `*`, `/`.
- Ternary is Python-style: `${{ a if condition else b }}`.
- Typecast: a trailing `->` casts to `int`, `float`, `str`, or `bool`:
  `${{ TRIGGER.count -> int }}`. It is not a ternary, and `datetime` and
  `duration` are `expects` types only, not casts.
- Literals: `None`, `True`, `False`. `null`, `true`, and `false` do not parse,
  so write `${{ TRIGGER.x || False }}`, not `|| false`.
- Access: `obj.field`, `obj["field"]`, `list[0]`, `list[-1]`.
- No inline comprehensions. Use `core.transform.map` or
  `core.transform.filter`.

### OAuth tokens
An integration's token is a secret named `<provider_id>_oauth` with key
`<PROVIDER_ID_UPPER>_USER_TOKEN` (`authorization_code` grant) or
`<PROVIDER_ID_UPPER>_SERVICE_TOKEN` (`client_credentials`). Any other key is
rejected. Take `provider_id` and the configured grant from
`list_oauth_providers`; never derive the ID from a display name. Custom
providers have a `custom_` prefix. Validation checks both sides of `||`, so a
two-key fallback passes only when both grants are configured:

```yaml
headers:
  Authorization: "Bearer ${{ SECRETS.azure_log_analytics_oauth.AZURE_LOG_ANALYTICS_USER_TOKEN || SECRETS.azure_log_analytics_oauth.AZURE_LOG_ANALYTICS_SERVICE_TOKEN }}"
```

### Built-in Functions (FN.)

**String**: capitalize, concat, endswith, format, join, lowercase, prefix, replace,
slice, slugify, split, startswith, strip, suffix, titleize, uppercase, url_encode,
url_decode

**Comparison**: greater_than, greater_than_or_equal, is_equal, is_null,
less_than, less_than_or_equal, is_not_equal, is_not_null, not_equal, not_null

**Regex**: regex_extract, regex_match, regex_not_match

**Array/Collection**: at, compact, contains, does_not_contain, contains_any_of,
contains_none_of, difference, drop_nulls, flatten, intersection, is_empty, is_in,
length, not_empty, is_not_empty, not_in, is_not_in, symmetric_difference, union,
unique, zip_map

**Math**: add, sub, mul, div, mod, pow, sum, min, max

**Iteration**: zip, iter_product, range

**JSON/Dict**: lookup, map_keys, merge, to_keys, to_values, tabulate, flatten_dict,
is_json, deserialize_json, deserialize_ndjson, deserialize_yaml, prettify_json,
serialize, serialize_json, serialize_yaml

**Formatting**: to_markdown_list, to_markdown_table, to_markdown_tasks

**Logical**: and, or, not

**Time/Date**: datetime, days_between, days, format_datetime, from_timestamp,
get_day_of_week, get_day, get_hour, get_minute, get_month, get_second, get_year,
hours_between, hours, is_working_hours, minutes_between, minutes, now,
parse_datetime, parse_time, seconds_between, seconds, set_timezone, to_datetime,
to_isoformat, to_time, to_timestamp, today, unset_timezone, utcnow, wall_clock,
weeks_between, weeks, windows_filetime

**Encoding**: to_base64, from_base64, to_base64url, from_base64url

**Hash**: hash_md5, hash_sha1, hash_sha256, hash_sha512

**IP Address**: ipv4_in_subnet, ipv6_in_subnet, ipv4_is_public, ipv6_is_public,
check_ip_version

**IOC Extraction**: extract_asns, extract_cves, extract_domains, extract_emails,
extract_md5, extract_sha1, extract_sha256, extract_sha512, extract_ip,
extract_ipv4, extract_ipv6, extract_mac, extract_urls, normalize_email

**Other**: uuid4, parse_csv, get_interaction

## Actions

Action names are not listed here because they change with the registry. Get
exact names from `list_actions` (`namespace` is a prefix filter) and argument
schemas from `get_action`. Never invent a name.

| Namespace | Covers |
|-----------|--------|
| `tools.<integration>` | Third-party integrations; prefer these over raw HTTP |
| `core` | `core.http_request`, `core.http_paginate`, `core.http_poll`, `core.send_email_smtp`, `core.require` |
| `core.transform` | reshape, filter, is_in, not_in, map, apply, deduplicate, is_duplicate, drop_nulls, flatten_json, eval_jsonpaths, scatter, gather |
| `core.loop` | `core.loop.start` / `core.loop.end` while-style loops |
| `core.script` | `core.script.run_python` |
| `core.cases` | Cases, comments, tasks, tags, attachments, linked rows, sub-cases |
| `core.table` | Table and row reads and writes |
| `core.workflow` | `core.workflow.execute` runs a child workflow |
| `core.forms` | Form submissions and uploaded files |
| `core.sql`, `core.duckdb`, `core.ssh`, `core.grpc` | Direct protocol clients |
| `ai` | `ai.action` (one LLM call), `ai.agent` (tool calling), `ai.preset_agent` (saved preset) |
| `ai.agent`, `ai.skill` | Manage presets and skills from a workflow |

`core.transform.deduplicate` remembers keys across runs by default
(`persist: true`, `expire_seconds: 3600`); set `persist: false` for one call
only. `core.transform.is_duplicate` records the key when it checks.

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
The result is `{status_code, headers, data}`; read the body from
`ACTIONS.<ref>.result.data`.

### HTTP Pagination
`core.http_paginate` returns the list of items matched by `items_jsonpath`:
use `ACTIONS.<ref>.result` as the list, not `.items` or `.data`.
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
```

### Scatter/Gather
Inside a scatter, `ACTIONS.<scatter_ref>.result` is the current item. Add
gather only when a later step needs the combined results.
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

### For-each
Avoid by default; see the authoring guide.
```yaml
actions:
  - ref: process_items
    action: core.http_request
    for_each: "${{ for var.x in TRIGGER.items }}"
    args:
      url: "https://api.example.com/process/${{ var.x }}"
      method: POST
```

### Python Script
```yaml
actions:
  - ref: transform
    action: core.script.run_python
    args:
      inputs:
        raw_data: "${{ ACTIONS.fetch.result }}"
      script: |
        def main(raw_data):
            return [item for item in raw_data if item["status"] == "active"]
```

### AI Actions
Pick `model` from `list_agent_models`. Leave `output_type` unset unless the
user asks for structured output. Top-level `model_name` / `model_provider`
args are deprecated; use the `model` object.
```yaml
actions:
  - ref: analyze
    action: ai.action          # one LLM call, no tools
    args:
      user_prompt: "Analyze this data: ${{ ACTIONS.fetch.result }}"
      instructions: "You are a security analyst. Be concise."
      model:
        model_name: claude-sonnet-4-6
        model_provider: anthropic
  - ref: investigate
    action: ai.agent           # calls the listed actions as tools
    args:
      user_prompt: "Investigate this alert and recommend case next-steps."
      model:
        model_name: claude-sonnet-4-6
        model_provider: anthropic
      actions:
        - core.cases.get_case
        - core.table.search_rows
      max_tool_calls: 10
  - ref: triage
    action: ai.preset_agent    # tools come from the preset and its skills
    args:
      preset: security-analyst
      user_prompt: "Triage ${{ TRIGGER.alert }}"
```
The agent's answer is `ACTIONS.<ref>.result.output`.

## Triggers

### Case trigger payload
There is no `TRIGGER.payload`. A case trigger delivers `case_id`, `event`
(`id`, `type`, `data`, `created_at`, `user_id`, `wf_exec_id`), `tags` (objects
with `id`, `ref`, `name`, `color`), and `workspace_id`; read the case with
`core.cases.get_case`. `status: online` requires a non-empty `event_types`.
`tag_filters` are tag refs matched with OR
semantics; an empty list means no tag filtering. `tag_added`/`tag_removed`
events match the added or removed tag; other events match the case's current
tags.
```yaml
case_trigger:
  status: online
  event_types: ["case_created", "case_updated"]
  tag_filters: ["high-priority", "triage"]

actions:
  - ref: get_case
    action: core.cases.get_case
    run_if: ${{ TRIGGER.event.type == "case_created" }}
    args:
      case_id: ${{ TRIGGER.case_id }}
```

### Table trigger payload
A `table` trigger (`create_trigger`) delivers `operation` (`insert` or
`update`), `row`, and `previous` (the row before an update, else null).

### Form
A form turns `entrypoint.expects` into a page people fill in. Submitting it
runs the published workflow with trigger type `form`; answers arrive as
`TRIGGER.<input>`. It is not part of the workflow YAML: use `list_forms`,
`get_form`, `update_form`. `update_form` `config` replaces the stored config.
An empty config renders every input in schema order with its default widget,
and an input with no default is required. A required `dict` or `list[dict]`
input has no default widget: give it one or an autofill.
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
    description="Workflow YAML syntax: structure, action fields, expressions, FN functions, action namespaces, common patterns, trigger payloads, and form config.",
    mime_type="text/plain",
)
def get_dsl_reference() -> str:
    """Return the full Tracecat DSL reference documentation."""
    return _DSL_REFERENCE_TEXT


_AUTHORING_GUIDE_TEXT = """\
# Tracecat Workflow Authoring Guide

`tracecat://platform/dsl-reference` covers syntax. This resource covers the
judgment calls: which action to use, how to shape the graph, when to loop, how
to debug a run, and how to author triggers and agent presets.

## Choosing actions

1. Prefer a `tools.<integration>.*` action. Search `list_actions` with one
   short literal substring (`search="crowdstrike"`), follow `next_cursor` until
   a fit appears or `has_more` is false, then read `get_action` for the schema
   and required secrets. If several integrations fit, show the user the
   candidates.
2. Otherwise call the API with `core.http_request` or `core.http_paginate`.
3. Shape data with the cheapest thing that works: an inline expression in
   `args` (`${{ FN.lowercase(TRIGGER.email) }}`, a `||` default), then
   `run_if` on the action, then a `core.transform.*` action
   (`core.transform.reshape` to build a payload; `filter`, `map`,
   `deduplicate`, `drop_nulls` for lists; `eval_jsonpaths` for nested fields).
4. Use `core.script.run_python` only for data-heavy work: joins, grouping,
   sorting, chunked writes. Never call an API from Python when an action can.

## Agents and deterministic steps

- Agents do judgment: triage, routing, writing and sending a message.
  `core.script.run_python` does data plumbing.
- Default shape: trigger, reshape or redact, upsert the event into a table,
  then the agent, which holds the tool that delivers its answer.
- Risky agent tool: preset `tool_approvals`. Irreversible workflow step:
  `run_if`. No `core.http_request` for agents unless the user asks.
- Agents have a shell with Python, `curl`, `jq`, and DuckDB.

## Graph shape

`depends_on` is execution order, not data wiring. An action can read
`ACTIONS.<ref>.result` from any upstream ancestor, so add an edge only when
the action must wait for that parent.

- Default to one linear chain, ordered the way the process reads, even when
  two steps could run in parallel. Branch only for independent work; rejoin
  only when a later step needs both sides. Several parents mean a deliberate
  join.
- A skipped parent skips its dependents, and a failed parent prunes its
  success edges. Do not repeat an upstream condition in a downstream `run_if`.
- Joins are the exception. The default `join_strategy: all` needs every
  parent visited, so one skipped branch makes the join unreachable and fails
  the workflow. Either set `join_strategy: any`, or repeat the branch's
  condition in the join's own `run_if` so it skips itself.
- `join_strategy: any` runs as soon as one parent succeeds, even when another
  was skipped, so an upstream condition guards it only when it sits on every
  path in. State any other condition in the join's own `run_if`.

### Before writing a `run_if`

Call `get_workflow_graph`. It returns a Mermaid diagram of refs and
conditions plus a `gated_by` list per action. A condition in `gated_by` is
already enforced: state only the new condition, as one readable comparison.
Compute a compound check once in the step that fetched the data, not inline.

Too long, and it repeats the upstream gate `ACTIONS.hit.result`:

```yaml
  - ref: run_recurred
    depends_on:
      - existing_case
    run_if: >-
      ${{ ACTIONS.hit.result && FN.length(FN.compact(ACTIONS.existing_case.result.fields)) > 0
      && ACTIONS.existing_case.result.last_seen != TRIGGER.seen_at }}
```

Readable:

```yaml
  - ref: run_recurred
    depends_on:
      - existing_case
    run_if: ${{ ACTIONS.existing_case.result.is_recurrence }}
```

### Worked example

One edge per action and one guard. `notify_owner` reads `fetch_alert` without
depending on it, and is skipped when `enrich_host` is skipped. Do not add
`fetch_alert` to its `depends_on` or repeat the `run_if` on it.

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

Repeating a one-line `run_if` on sibling branches that need the same guard is
fine. Do not add a `core.script.run_python` router action just to evaluate it
once.

## Loops and batching

- Default to `core.transform.scatter` for per-item work: create a case per
  alert, run `ai.agent` or `ai.preset_agent` per item, or call
  `core.workflow.execute`. Add `core.transform.gather` only when a later step
  needs the combined results.
- More than 10 concurrent table or case branches can exhaust Postgres
  connection slots ("remaining connection slots are reserved for roles with
  the SUPERUSER attribute"). Scatter's `interval` staggers streams but does
  not throttle the database, and retries do not fix it.
- For bulk table writes, use one `core.table.insert_rows` action (up to 1000
  rows), never a scatter of single inserts. When rows need shaping or
  chunking, batch inside `core.script.run_python`.
- Avoid action-level `for_each`. Use it only for a known, bounded list when
  the user needs a separate action run per item; large loops hurt the
  scheduler.
- Use `core.loop.start` / `core.loop.end` for while-style loops where the next
  iteration depends on a prior result.
- `core.workflow.execute` defaults: `loop_strategy: batch`, `batch_size: 32`,
  `fail_strategy: isolated`, `wait_strategy: detach` (no result returned).

Batching table writes from `core.script.run_python`; set the action's
`allow_network: true` because the helper calls Tracecat:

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

## Editing, running, and debugging

- Edit with `edit_workflow`. `base_revision` is the `draft_revision` from
  `get_workflow` or the previous edit. For a larger patch, call once with
  `validate_only=true`, then repeat it with `false`.
- `run_workflow` runs the draft unless `use_draft=false`. Pass trigger
  `inputs` matching `entrypoint.expects`.
- `get_workflow_execution` returns each action's status and error. Narrow it
  with `action_refs`, or drop results with `include_results=false`. A long
  result is cut to a preview; read it in full with
  `get_execution_action_result`.
- After fixing a failed step, `rerun_workflow_execution` reuses the earlier
  inputs and every result that still matches. Call it with `dry_run=true`
  first; `rerun_from_ref` reruns one action and everything after it.
- `lock_workflow_action` pins an action to a past run's result (pick the run
  with `list_workflow_action_runs`) so draft runs skip it. Published runs
  ignore locks; pass `execution_id` null to unlock.

## Triggers

Publish first: triggers start the published version, and a case trigger
cannot go online without one.

| To start a workflow from | Use |
|--------------------------|-----|
| An HTTP request | `update_webhook` with `status="online"`; `get_webhook` returns the URL |
| A timer | `schedules` in the workflow YAML, or `create_trigger` kind `schedule` |
| Case events | `update_case_trigger` with `event_types`, or `case_trigger` in the YAML |
| A submitted form | `update_form`; read `get_form` first because `config` replaces the stored one |
| A table row insert or update | `create_trigger` kind `table` |
| An object written to storage | `create_event_source`, then `create_trigger` kind `object_storage` |

- `create_trigger` only defines the rule. Attach each workflow or agent
  preset with `create_trigger_binding`. There is no delete: take a binding
  offline with `update_trigger_binding`.
- `list_triggers` shows each binding's `health`; `cannot_start` usually means
  the workflow is unpublished. `list_trigger_runs` and
  `get_trigger_run_origin` trace runs back to a trigger.
- For a managed SNS event source, check `get_managed_sns_settings` first and
  poll `get_event_source` after creating it.

## Agent presets

1. `list_agent_models`: pass an item's `model_name` and `model_provider`.
2. `list_actions` / `get_action` for registry tools, `list_mcp_integrations`
   for MCP servers, `list_skills` for published skills.
3. `create_agent_preset` or `update_agent_preset`.
4. `run_agent_preset` to test; `get_agent_preset` to inspect.

- Tools come from the preset's `actions` and `mcp_integration_ids`, and from
  each attached skill's `metadata.tools` (registry actions or `mcp.<slug>`),
  which suits a tool group several agents share.
- The `actions` input of an `ai.preset_agent` workflow action swaps the
  preset's registry actions for that run; MCP tools stay and an empty list is
  ignored.
- Set `output_type` only when the user asks for structured output.
- Never set `preset_version` on a `subagents` ref, including when copying refs
  from `get_agent_preset` into an update, unless the user asks to pin. If they
  do, confirm the version, pin only that ref, and tell them it will stop
  receiving updates.
- Skills cannot be pinned: bindings carry only `skill_id` and always run the
  latest published version, so no preset update is needed after
  `publish_skill`.
- `use_in_chat` stays unset unless the user asks for the preset in chat.
"""


@mcp.resource(
    "tracecat://platform/authoring-guide",
    name="Workflow Authoring Guide",
    description="How to author well: choosing actions, graph shape and run_if, loops and batching, running and debugging, triggers, and agent presets.",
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
    position: int | None = None,
    position_provided: bool = False,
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
    if position_provided:
        update_kwargs["position"] = position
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


@mcp.tool(annotations=_READ_ONLY)
async def list_workspaces(
    limit: Annotated[int, Field(description="Page size, at most 200.")] = (
        config.TRACECAT__LIMIT_DEFAULT
    ),
    cursor: Annotated[
        str | None, Field(description="`next_cursor` from a previous call.")
    ] = None,
) -> MCPPaginatedResponse[WorkspaceSummaryResponse]:
    """List the workspaces the caller can access, each with its organization.

    Call this first: most tools take a `workspace_id` from this list. Results
    can span several organizations.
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


@mcp.tool(annotations=_READ_ONLY)
async def get_platform_version(
    workspace_id: Annotated[
        uuid.UUID, Field(description="Any workspace the caller can access.")
    ],
) -> AppVersionRead:
    """Get the running Tracecat version, Git commit, and build time.

    `commit` and `built_at` are null when the build did not record them.
    """
    await _resolve_workspace_role(workspace_id)
    return get_app_version_info()


class ConcurrencyLimitItem(BaseModel):
    # One concurrency limit, e.g. ``max_concurrent_actions``.
    name: str
    limit: int | None
    in_use: int | None
    observed_at: datetime | None


class ConcurrencyLimitsResponse(BaseModel):
    concurrency: list[ConcurrencyLimitItem]


@mcp.tool(annotations=_READ_ONLY)
async def get_concurrency_limits(
    org_id: Annotated[
        uuid.UUID | None,
        Field(
            description=(
                "Required when the connection spans several organizations; "
                "use an `org_id` from list_workspaces."
            )
        ),
    ] = None,
) -> ConcurrencyLimitsResponse:
    """Get the organization's concurrency limits and their current usage.

    Limits are set by the Tracecat platform and cannot be changed through MCP.
    `limit` null means unlimited; `in_use` null means usage is unknown, not
    zero. Requires the `org:read` scope.
    """
    try:
        role = await _resolve_org_role(org_id)
        _role_organization_id(role)
        async with get_async_session_context_manager() as session:
            limits = await OrgLimitsService(session, role=role).get_limits()
        return ConcurrencyLimitsResponse(
            concurrency=[
                ConcurrencyLimitItem(
                    name=item.name,
                    limit=item.limit,
                    in_use=item.in_use,
                    observed_at=item.observed_at,
                )
                for item in limits.concurrency
            ]
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to get concurrency limits", error=str(e))
        raise ToolError(f"Failed to get concurrency limits: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def update_workspace_attachment_types(
    workspace_id: uuid.UUID,
    allowed_extensions: Annotated[
        list[str] | None,
        Field(
            description=(
                'E.g. `[".pdf", ".zip"]`. Values are lowercased and a missing '
                "leading dot is added."
            )
        ),
    ] = None,
    allowed_mime_types: Annotated[
        list[str] | None,
        Field(
            description=(
                'E.g. `["application/pdf"]`. Wildcards such as `image/*` are '
                "not supported."
            )
        ),
    ] = None,
) -> WorkspaceAttachmentTypesResponse:
    """Read or replace the file types allowed for case attachments in a workspace.

    With no lists it only reads the settings (`workspace:read`). A list
    replaces that allowlist rather than appending (`workspace:update`): to add
    or remove one entry, read first, then pass the full edited list. An empty
    list clears the workspace override so system defaults apply; an omitted
    list is left unchanged. An upload must match both an allowed extension and
    an allowed MIME type, so update both lists together.

    `allowed_*` is the workspace override (null when using system defaults);
    `effective_*` is what uploads are checked against.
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
                raise ToolError(
                    f"Workspace {workspace_id} not found. Use list_workspaces "
                    "to find accessible workspace IDs."
                )
            if settings_update:
                workspace = await service.update_workspace(
                    workspace,
                    params=WorkspaceUpdate(
                        settings=WorkspaceSettingsUpdate.model_validate(settings_update)
                    ),
                )
            settings = WorkspaceSettingsRead.model_validate(workspace.settings or {})
        return WorkspaceAttachmentTypesResponse(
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


class WorkspaceDefaultViewsResponse(BaseModel):
    default_case_view_id: str | None = Field(
        default=None,
        description="Default case view ID, or null for All cases.",
    )
    default_run_view_id: str | None = Field(
        default=None,
        description="Default workflow run view ID, or null for All runs.",
    )
    default_session_view_id: str | None = Field(
        default=None,
        description="Default agent session view ID, or null for All sessions.",
    )


@mcp.tool(annotations=_IDEMPOTENT)
async def update_workspace_default_views(
    workspace_id: uuid.UUID,
    default_case_view_id: Annotated[
        str | None,
        Field(
            description=(
                'Built-in (`"assigned_to_me"`) or workspace-shared case view ID. '
                'Pass `""` to reset to All cases; omit to leave unchanged.'
            )
        ),
    ] = None,
    default_run_view_id: Annotated[
        str | None,
        Field(
            description=(
                "Workspace-shared workflow run view ID. "
                'Pass `""` to reset to All runs; omit to leave unchanged.'
            )
        ),
    ] = None,
    default_session_view_id: Annotated[
        str | None,
        Field(
            description=(
                'Built-in (`"approval_required"`) or workspace-shared session view ID. '
                'Pass `""` to reset to All sessions; omit to leave unchanged.'
            )
        ),
    ] = None,
) -> WorkspaceDefaultViewsResponse:
    """Read or update the default Cases, Runs, and Sessions views for a workspace.

    With no view IDs passed, reads the current defaults (`workspace:read`).
    Passing any view ID updates those defaults (`workspace:update`). Only
    built-in or workspace-shared views can be set as defaults; personal views
    are rejected. Pass an empty string (`""`) to clear a default back to
    All cases / All runs / All sessions.
    """
    try:
        workspace_id, role = await _resolve_workspace_role(workspace_id)
        settings_update: dict[str, str | None] = {}
        if default_case_view_id is not None:
            settings_update["default_case_view_id"] = (
                default_case_view_id.strip() or None
            )
        if default_run_view_id is not None:
            settings_update["default_run_view_id"] = default_run_view_id.strip() or None
        if default_session_view_id is not None:
            settings_update["default_session_view_id"] = (
                default_session_view_id.strip() or None
            )
        check_scopes(role, "workspace:update" if settings_update else "workspace:read")

        async with get_async_session_context_manager() as session:
            service = WorkspaceService(session, role=role)
            workspace = await service.get_workspace(workspace_id)
            if workspace is None:
                raise ToolError(
                    f"Workspace {workspace_id} not found. Use list_workspaces "
                    "to find accessible workspace IDs."
                )
            if settings_update:
                workspace = await service.update_workspace(
                    workspace,
                    params=WorkspaceUpdate(
                        settings=WorkspaceSettingsUpdate.model_validate(settings_update)
                    ),
                )
            settings = WorkspaceSettingsRead.model_validate(workspace.settings or {})
        return WorkspaceDefaultViewsResponse(
            default_case_view_id=settings.default_case_view_id,
            default_run_view_id=settings.default_run_view_id,
            default_session_view_id=settings.default_session_view_id,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (TracecatValidationError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workspace default views", error=str(e))
        raise ToolError(f"Failed to update workspace default views: {e}") from None


class MCPCaseClosureRequirements(BaseModel):
    properties: list[CaseClosureProperty] = Field(
        description="Required built-in case properties."
    )
    fields: list[str] = Field(
        description="Required custom fields, by `name` from `list_case_fields`."
    )
    dropdowns: list[str] = Field(
        description="Required dropdowns, by `ref` from `list_case_dropdowns`."
    )


def _unknown_closure_refs(kind: str, given: list[str], known: set[str]) -> None:
    if unknown := sorted(set(given) - known):
        raise ToolError(
            f"Unknown case {kind}: {', '.join(unknown)}. "
            f"Use list_case_{kind} to find valid values."
        )


async def _case_closure_requirements(
    workspace_id: uuid.UUID,
    role: Role,
    *,
    properties: list[CaseClosureProperty] | None = None,
    fields: list[str] | None = None,
    dropdowns: list[str] | None = None,
) -> MCPCaseClosureRequirements:
    """Read the closure requirements, first replacing each list that is given."""
    scopes = ["workspace:read", "case:read"]
    if properties is not None:
        scopes.append("workspace:update")
    if fields is not None or dropdowns is not None:
        scopes.append("case:update")
    check_scopes(role, *scopes)
    # One session, so the three writes below commit or roll back together.
    async with WorkspaceService.with_session(role=role) as workspaces:
        session = workspaces.session
        field_svc = CaseFieldsService(session, role=role)
        dropdown_svc = CaseDropdownDefinitionsService(session, role=role)
        await dropdown_svc.require_entitlement(Entitlement.CASE_ADDONS)
        workspace = await workspaces.get_workspace(workspace_id)
        if workspace is None:
            raise ToolError(
                f"Workspace {workspace_id} not found. Use list_workspaces "
                "to find accessible workspace IDs."
            )
        schema = await field_svc.get_field_schema()
        custom_fields = {
            field.name
            for field in await field_svc.list_field_definitions()
            if not field.reserved
        }
        required_fields = {
            name
            for name in custom_fields
            if schema.get(name, {}).get("required_on_closure")
        }
        definitions = {d.ref: d for d in await dropdown_svc.list_definitions()}
        required_dropdowns = {
            ref for ref, d in definitions.items() if d.required_on_closure
        }
        # Reject every unknown name before the first write.
        if fields is not None:
            _unknown_closure_refs("fields", fields, custom_fields)
        if dropdowns is not None:
            _unknown_closure_refs("dropdowns", dropdowns, set(definitions))

        if fields is not None:
            for name in sorted(required_fields ^ set(fields)):
                await field_svc.update_field(
                    name,
                    CaseFieldUpdate(required_on_closure=name in fields),
                    commit=False,
                )
            required_fields = set(fields)
        if dropdowns is not None:
            for ref in sorted(required_dropdowns ^ set(dropdowns)):
                await dropdown_svc.update_definition(
                    definitions[ref],
                    CaseDropdownDefinitionUpdate(required_on_closure=ref in dropdowns),
                    commit=False,
                )
            required_dropdowns = set(dropdowns)
        if properties is not None:
            workspace = await workspaces.update_workspace(
                workspace,
                params=WorkspaceUpdate(
                    settings=WorkspaceSettingsUpdate(
                        case_closure_required_properties=properties
                    )
                ),
            )
        await session.commit()
        return MCPCaseClosureRequirements(
            properties=(workspace.settings or {}).get(
                "case_closure_required_properties"
            )
            or [],
            fields=sorted(required_fields),
            dropdowns=sorted(required_dropdowns),
        )


@mcp.tool(annotations=_READ_ONLY)
async def get_case_closure_requirements(
    workspace_id: uuid.UUID,
) -> MCPCaseClosureRequirements:
    """Read what a case needs before it can be closed or resolved: built-in
    properties, custom fields and dropdowns.

    Requires `workspace:read`, `case:read` and the case add-ons entitlement.
    """
    try:
        workspace_id, role = await _resolve_workspace_role(workspace_id)
        return await _case_closure_requirements(workspace_id, role)
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "read case closure requirements") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_closure_requirements(
    workspace_id: uuid.UUID,
    properties: Annotated[
        list[CaseClosureProperty] | None,
        Field(description='Built-in properties, such as ["verdict"].'),
    ] = None,
    fields: Annotated[
        list[str] | None,
        Field(description="Custom field `name`s from `list_case_fields`."),
    ] = None,
    dropdowns: Annotated[
        list[str] | None,
        Field(description="Dropdown `ref`s from `list_case_dropdowns`."),
    ] = None,
) -> MCPCaseClosureRequirements:
    """Set what a case needs before it can be closed or resolved.

    Each list you pass replaces that category; `[]` clears it and an omitted
    list is unchanged. The update is all-or-nothing: on an error nothing is
    saved. Returns the resulting requirements. Requires the case
    add-ons entitlement, `workspace:read` and `case:read`, plus
    `workspace:update` for `properties` and `case:update` for `fields` or
    `dropdowns`.
    """
    try:
        workspace_id, role = await _resolve_workspace_role(workspace_id)
        if properties is None and fields is None and dropdowns is None:
            raise ToolError("Pass at least one of properties, fields or dropdowns.")
        return await _case_closure_requirements(
            workspace_id,
            role,
            properties=properties,
            fields=fields,
            dropdowns=dropdowns,
        )
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "update case closure requirements") from e


_ProviderKeyOrgId = Annotated[
    uuid.UUID | None,
    Field(
        description=(
            "Required when the connection spans several organizations; "
            "use an `org_id` from list_workspaces."
        )
    ),
]
_ProviderKeyId = Annotated[
    uuid.UUID, Field(description="A key `id` from list_agent_provider_keys.")
]
_ProviderKeyPageLimit = Annotated[
    int, Field(description="Items per page; default 20, clamped to 1-200.")
]
_ProviderKeyCursor = Annotated[
    str | None, Field(description="`next_cursor` or `prev_cursor` of a prior page.")
]
_ProviderKeySettings = Annotated[
    dict[str, str],
    Field(
        description=(
            "Federation settings keyed by the provider's credential field keys,"
            " such as `OPENAI_IDENTITY_PROVIDER_ID` and"
            " `OPENAI_SERVICE_ACCOUNT_ID`, plus a base URL field where needed."
        )
    ),
]


async def _call_provider_key_service[T](
    org_id: uuid.UUID | None,
    action: str,
    call: Callable[[AgentProviderKeyService], Awaitable[T]],
) -> T:
    """Run a provider key service call for the caller's organization."""
    try:
        role = await _resolve_org_role(org_id)
        _role_organization_id(role)
        async with get_async_session_context_manager() as session:
            result = await call(AgentProviderKeyService(session, role=role))
            await session.commit()
            return result
    except Exception as e:
        raise _service_tool_error(e, action) from e


def _provider_key_page[T](page: Page[T]) -> MCPPaginatedResponse[T]:
    return MCPPaginatedResponse[T](
        items=page.items,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_provider_keys(
    org_id: _ProviderKeyOrgId = None,
    provider: Annotated[
        str | None, Field(description="Only this provider, such as `openai`.")
    ] = None,
    limit: _ProviderKeyPageLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ProviderKeyCursor = None,
) -> MCPPaginatedResponse[AgentProviderKeyRead]:
    """List the organization's named LLM provider keys, newest first.

    Key values are never returned; `credential_keys` lists the stored field
    names. Requires `agent:read`.
    """
    page = await _call_provider_key_service(
        org_id,
        "list provider keys",
        lambda service: service.list_keys(
            _view_page_params(limit, cursor), provider=provider
        ),
    )
    return _provider_key_page(page)


@mcp.tool(annotations=_IDEMPOTENT)
async def rename_agent_provider_key(
    key_id: _ProviderKeyId,
    name: Annotated[
        str, Field(description="New name, unique per provider in the organization.")
    ],
    org_id: _ProviderKeyOrgId = None,
) -> AgentProviderKeyRead:
    """Rename an LLM provider key; its values and bindings are unchanged.

    Key values cannot be set through MCP. Requires organization-level
    `agent:update`.
    """
    return await _call_provider_key_service(
        org_id,
        "rename provider key",
        lambda service: service.update_key(key_id, AgentProviderKeyUpdate(name=name)),
    )


@mcp.tool(annotations=_ADDITIVE)
async def create_workload_identity_agent_provider_key(
    provider: Annotated[
        str,
        Field(
            description="`openai`, `anthropic`, `azure_openai`, `azure_ai` or `openrouter`."
        ),
    ],
    name: Annotated[
        str, Field(description="Key name, unique per provider in the organization.")
    ],
    settings: _ProviderKeySettings,
    org_id: _ProviderKeyOrgId = None,
) -> AgentProviderKeyRead:
    """Create a workload identity LLM provider key, which stores no secret.

    Its LLM calls exchange a Tracecat-issued assertion for a short-lived
    token; configure the provider to trust the returned `workload_identity`
    issuer, subject and audience. API keys cannot be set through MCP. Requires
    organization-level `agent:update`.
    """
    return await _call_provider_key_service(
        org_id,
        "create workload identity provider key",
        # Validate inside the call so bad settings surface as a ToolError.
        lambda service: service.create_key(
            AgentProviderKeyCreate.model_validate(
                {
                    "provider": provider,
                    "name": name,
                    "auth_method": ProviderKeyAuthMethod.WORKLOAD_IDENTITY,
                    "credentials": settings,
                }
            )
        ),
    )


@mcp.tool(annotations=_IDEMPOTENT)
async def update_workload_identity_agent_provider_key(
    key_id: _ProviderKeyId,
    settings: Annotated[
        dict[str, str],
        Field(
            description=(
                "The full set of federation settings to store, keyed as in"
                " create_workload_identity_agent_provider_key. A blank value"
                " keeps the stored value; an omitted field is removed."
            )
        ),
    ],
    org_id: _ProviderKeyOrgId = None,
) -> AgentProviderKeyRead:
    """Replace a workload identity LLM provider key's settings in place.

    The key keeps its ID and bindings. Rejects API keys, whose values cannot
    be set through MCP. Requires organization-level `agent:update`.
    """
    return await _call_provider_key_service(
        org_id,
        "update workload identity provider key",
        # Validate inside the call so bad settings surface as a ToolError.
        lambda service: service.update_key(
            key_id,
            AgentProviderKeyUpdate.model_validate({"credentials": settings}),
            expected_auth_method=ProviderKeyAuthMethod.WORKLOAD_IDENTITY,
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_provider_key_bindings(
    org_id: _ProviderKeyOrgId = None,
    key_id: Annotated[
        uuid.UUID | None, Field(description="Only this key's bindings.")
    ] = None,
    preset_id: Annotated[
        uuid.UUID | None, Field(description="Only this agent preset's bindings.")
    ] = None,
    workspace_id: Annotated[
        uuid.UUID | None,
        Field(description="Only bindings in this workspace, its presets' included."),
    ] = None,
    limit: _ProviderKeyPageLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ProviderKeyCursor = None,
) -> MCPPaginatedResponse[AgentProviderKeyBindingRead]:
    """List provider key bindings, newest first.

    Each binding ties one key to a workspace, or to one agent preset in it. A
    binding with a null `key_id` blocks the organization's default
    credentials for its provider there. Requires `agent:read`.
    """
    page = await _call_provider_key_service(
        org_id,
        "list provider key bindings",
        lambda service: service.list_bindings(
            _view_page_params(limit, cursor),
            key_id=key_id,
            preset_id=preset_id,
            workspace_id=workspace_id,
        ),
    )
    return _provider_key_page(page)


@mcp.tool(annotations=_ADDITIVE)
async def create_agent_provider_key_binding(
    workspace_id: Annotated[
        uuid.UUID, Field(description="The workspace, or the preset's workspace.")
    ],
    key_id: Annotated[
        uuid.UUID | None,
        Field(description="The key to bind. Omit to block the default credentials."),
    ] = None,
    provider: Annotated[
        str | None,
        Field(
            description=(
                "Provider to block the default credentials for. Required"
                " without `key_id`; with it, must be the key's provider."
            )
        ),
    ] = None,
    preset_id: Annotated[
        uuid.UUID | None,
        Field(description="Bind this agent preset instead of the whole workspace."),
    ] = None,
    org_id: _ProviderKeyOrgId = None,
) -> AgentProviderKeyBindingRead:
    """Bind a provider key to a workspace, or to one agent preset in it.

    Without `key_id`, the binding blocks the organization's default
    credentials for `provider` there; agents running catalog models then
    need a bound key. A target
    holds one binding per provider; delete it to undo either. Requires
    organization-level `agent:update`.
    """
    return await _call_provider_key_service(
        org_id,
        "create provider key binding",
        lambda service: service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key_id,
                provider=provider,
                workspace_id=workspace_id,
                preset_id=preset_id,
            )
        ),
    )


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_agent_provider_key_binding(
    binding_id: Annotated[
        uuid.UUID,
        Field(description="A binding `id` from list_agent_provider_key_bindings."),
    ],
    org_id: _ProviderKeyOrgId = None,
) -> MCPMessageResponse:
    """Delete a provider key binding.

    The key itself is kept and can be bound again; deleting a binding without
    a key allows the default credentials again. Requires organization-level
    `agent:update`.
    """
    await _call_provider_key_service(
        org_id,
        "delete provider key binding",
        lambda service: service.delete_binding(binding_id),
    )
    return MCPMessageResponse(message=f"Provider key binding {binding_id} deleted")


@mcp.tool(annotations=_ADDITIVE)
async def create_workflow(
    workspace_id: uuid.UUID,
    title: Annotated[str, Field(description="3-100 characters.")],
    description: Annotated[str, Field(description="Up to 1000 characters.")] = "",
    definition_yaml: Annotated[
        str | None,
        Field(
            description=(
                "Workflow YAML with top-level `definition` and optional "
                "`layout`, `schedules`, and `case_trigger`. Must fit the MCP "
                "input size limit."
            )
        ),
    ] = None,
) -> WorkflowSummaryResponse:
    """Create a workflow, empty or from inline YAML.

    Pass `definition_yaml` to create the actions in the same call; without it
    the workflow is empty and you add actions with `edit_workflow`, using the
    `draft_revision` from `get_workflow`. The canvas is laid out
    automatically, so `layout` positions in the YAML are ignored. The workflow
    starts offline and unpublished. Requires the `workflow:create` scope.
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
            version=workflow.version,
            alias=workflow.alias,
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


def _workflow_not_found_message(workflow_id: WorkflowUUID) -> str:
    return f"Workflow {workflow_id} not found. Use list_workflows to find workflow IDs."


@mcp.tool(annotations=_READ_ONLY)
async def get_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    include_definition_yaml: Annotated[
        bool,
        Field(
            description=(
                "Also return the draft as YAML in `definition_yaml` when it "
                "fits the inline limit; otherwise `definition_transport` is "
                "`too_large`."
            )
        ),
    ] = False,
) -> WorkflowMetadataResponse:
    """Get a workflow's metadata and its full draft for editing.

    `draft_document` holds `metadata`, `definition` (entrypoint, actions,
    config, returns), `layout`, `schedules`, and `case_trigger`; these are the
    roots of `edit_workflow` patch paths, and `draft_revision` is its
    `base_revision`. On large workflows prefer `list_workflow_actions` and
    `get_workflow_action`, which return the same revision without every
    action's `args`. `version` is the latest published version, null if never
    published.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            workflow = await svc.get_workflow(workflow_id)
            if not workflow:
                raise ToolError(_workflow_not_found_message(workflow_id))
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


class MCPWorkflowVersionSummary(BaseModel):
    version: int
    created_at: datetime
    is_current: bool = Field(description="The version that triggers run.")


class MCPWorkflowVersion(MCPWorkflowVersionSummary):
    definition: dict[str, Any] | None = Field(
        default=None,
        description="Published definition: title, entrypoint, actions, config, returns.",
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_versions(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> list[MCPWorkflowVersionSummary]:
    """List a workflow's published versions, newest first, all in one response.

    Each publish adds a version. Read one with `get_workflow_version`;
    `get_workflow` returns the unpublished draft. Requires `workflow:read`.
    """

    try:
        wf_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        async with WorkflowsManagementService.with_session(role=role) as svc:
            workflow = await svc.get_workflow(wf_id)
            if not workflow:
                raise ToolError(_workflow_not_found_message(wf_id))
            defn_service = WorkflowDefinitionsService(svc.session, role=role)
            definitions = await defn_service.list_workflow_defitinions(
                workflow_id=wf_id
            )
            return [
                MCPWorkflowVersionSummary(
                    version=definition.version,
                    created_at=definition.created_at,
                    is_current=definition.version == workflow.version,
                )
                for definition in sorted(
                    definitions, key=lambda defn: defn.version, reverse=True
                )
            ]
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow versions", error=str(e))
        raise ToolError(f"Failed to list workflow versions: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def get_workflow_version(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    version: Annotated[
        int, Field(ge=1, description="`version` from `list_workflow_versions`.")
    ],
) -> MCPWorkflowVersion:
    """Read one published version of a workflow, to see what ran or compare
    it with the draft from `get_workflow`. Read-only: it cannot be edited or
    restored here. Requires `workflow:read`.
    """

    try:
        wf_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        async with WorkflowsManagementService.with_session(role=role) as svc:
            workflow = await svc.get_workflow(wf_id)
            if not workflow:
                raise ToolError(_workflow_not_found_message(wf_id))
            defn_service = WorkflowDefinitionsService(svc.session, role=role)
            definition = await defn_service.get_definition_by_workflow_id(
                wf_id, version=version, load_relationships=False
            )
            if definition is None:
                raise ToolError(
                    f"Workflow {wf_id} has no version {version}. Use "
                    "list_workflow_versions to find versions."
                )
            return MCPWorkflowVersion(
                version=definition.version,
                created_at=definition.created_at,
                is_current=definition.version == workflow.version,
                definition=definition.content,
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get workflow version", error=str(e))
        raise ToolError(f"Failed to get workflow version: {e}") from None


class MCPExpressionError(BaseModel):
    expression: str
    message: str


class MCPExpressionValidation(BaseModel):
    is_valid: bool
    errors: list[MCPExpressionError] = Field(default_factory=list)


@mcp.tool(annotations=_READ_ONLY)
async def validate_expression(
    workspace_id: uuid.UUID,
    expression: Annotated[
        str,
        Field(
            description="A bare expression such as `ACTIONS.a.result.x`, or text "
            "containing one or more `${{ ... }}` templates."
        ),
    ],
) -> MCPExpressionValidation:
    """Check the syntax of Tracecat expressions before putting them in a
    workflow, and catch `FN.` calls to functions that do not exist.

    Syntax only: it does not check that the referenced actions, secrets or
    variables exist; `validate_workflow` does that for a whole draft.
    Requires `workflow:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e

    templates = [
        match.group("expr")
        for match in expr_patterns.TEMPLATE_STRING.finditer(expression)
    ] or [expression.strip()]
    errors: list[MCPExpressionError] = []
    for template in templates:
        if not template:
            continue
        try:
            tree = expr_parser.parse(template)
        except TracecatExpressionError as e:
            # Lark appends every token it would have accepted; drop that list.
            message = str(e).split("Expected one of", 1)[0].strip()
            errors.append(MCPExpressionError(expression=template, message=message))
            continue
        if tree is None:
            continue
        for function in tree.find_data("function"):
            fn_name = str(function.children[0]).removesuffix(".map")
            if fn_name not in FUNCTION_MAPPING:
                errors.append(
                    MCPExpressionError(
                        expression=template,
                        message=f"Unknown function FN.{fn_name}",
                    )
                )
    return MCPExpressionValidation(is_valid=not errors, errors=errors)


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
            raise ToolError(_workflow_not_found_message(wf_id))
        return wf_id, build_workflow_edit_document(workflow)


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_actions(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowActionListResponse:
    """List a draft workflow's actions as compact rows without `args`.

    Use this instead of `get_workflow` to see which actions exist, their
    `depends_on` wiring, and each ref's array `index`; it stays small on large
    workflows. Also returns the `draft_revision` for `edit_workflow` and the
    definition `entrypoint` (`ref`, `expects`). Read one action in full with
    `get_workflow_action`. `locked_execution_id` is set when the action is
    pinned to a past run's result (see `lock_workflow_action`).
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


@mcp.tool(annotations=_READ_ONLY)
async def get_workflow_graph(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowGraphResponse:
    """Get a draft workflow's control flow as a Mermaid flowchart with gating.

    Call this before adding or editing any `run_if`, `depends_on`, or
    `join_strategy`. Each node shows the action ref, action type, `for_each`,
    `join: any`, and `run_if`; error-path edges are dotted. No `args` are
    returned.

    `gated_by` lists the upstream refs whose `run_if` already guards an
    action: a skipped ancestor skips everything below it on the success path,
    so do not restate those conditions in a downstream `run_if`. A `join: any`
    action runs once one parent succeeds, even if another was skipped, so its
    `gated_by` keeps only conditions on every path into it.
    """

    try:
        wf_id, document = await _load_workflow_edit_document(workspace_id, workflow_id)
        mermaid, graph_actions = build_workflow_graph(document.definition.actions)
        return WorkflowGraphResponse(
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


@mcp.tool(annotations=_READ_ONLY)
async def get_workflow_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: Annotated[
        str, Field(description="Action ref, as listed by list_workflow_actions.")
    ],
) -> WorkflowActionDetailResponse:
    """Get one action of a draft workflow in full, by its `ref`.

    Use this instead of `get_workflow` to read a single action's `args`,
    `run_if`, `for_each`, retry policy, and other settings. Edit it afterwards
    with `edit_workflow` paths under `/definition/actions/@<ref>`, passing the
    returned `draft_revision`. `index` is the action's position in
    `definition.actions`; `layout` is its canvas position, or null.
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


# Hand-written schema: the generated one inlines recursive JSON value `$defs`.
_WorkflowPatchOp = Annotated[
    JsonPatchOperation,
    WithJsonSchema(
        {
            "type": "object",
            "properties": {
                "op": {"enum": ["add", "remove", "replace", "move", "copy", "test"]},
                "path": {"type": "string"},
                "from": {"type": "string", "description": "For move and copy."},
                "value": {"description": "For add, replace and test."},
            },
            "required": ["op", "path"],
            "additionalProperties": False,
        }
    ),
]


class WorkflowEditToolResponse(BaseModel):
    # Result of ``edit_workflow``.
    draft_revision: str
    applied: bool
    actions: list[WorkflowActionIndexEntry]


@mcp.tool(annotations=_DESTRUCTIVE)
async def edit_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    base_revision: Annotated[
        str,
        Field(
            description=(
                "`draft_revision` from get_workflow, list_workflow_actions, "
                "get_workflow_action, or the previous applied edit_workflow."
            )
        ),
    ],
    patch_ops: Annotated[
        list[_WorkflowPatchOp],
        Field(description="Applied in order; the patch succeeds or fails as a whole."),
    ],
    validate_only: Annotated[
        bool,
        Field(
            description=(
                "Validate without saving. For nontrivial patches call with "
                "true first, then repeat the same patch and `base_revision` "
                "with false."
            )
        ),
    ] = False,
) -> WorkflowEditToolResponse:
    """Edit a draft workflow with RFC 6902 JSON Patch operations.

    The tool for targeted changes to an existing workflow: actions, wiring,
    metadata, schedules, case trigger. Use `update_workflow` only to replace
    whole sections from YAML. Reuse a `draft_document` and `draft_revision`
    already in context and send the smallest patch. Apply edits to one
    workflow one at a time, passing each returned `draft_revision` as the next
    `base_revision`; parallel edits conflict.

    Paths are rooted at the `draft_document` from `get_workflow`, so actions
    live under `/definition/actions`, not `/actions`. Address actions by ref,
    not index: `/definition/actions/@<ref>` (with any suffix) and
    `/layout/actions/@<ref>` resolve to the current index as each op runs.
    `add` to `/definition/actions/@<ref>` appends a new action (the value's
    `ref` must match) and `remove` deletes it. An unknown ref fails the patch
    and names the known refs. Numeric indexes and `/-` follow RFC 6902, but
    actions are re-sorted by ref on save.

    Example:

    ```json
    {"patch_ops": [
      {"op": "replace", "path": "/definition/actions/@run_script/args/script",
       "value": "def main(): return {'ok': True}"},
      {"op": "add", "path": "/definition/actions/@notify_owner",
       "value": {"ref": "notify_owner", "action": "core.http_request",
                 "depends_on": ["parse_event"],
                 "args": {"method": "POST", "url": "https://api.example.com/notify"}}}
    ]}
    ```

    The canvas is laid out again whenever a patch adds actions or changes any
    `depends_on`, so do not patch `/layout` alongside graph edits. A stale
    `base_revision` fails with a conflict carrying `current_revision`; refetch
    and rebuild the patch. Returns the resulting `draft_revision`, `applied`
    (false for `validate_only`, when nothing was saved), and `actions` in
    stored order. Requires the `workflow:update` scope.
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
                raise ToolError(_workflow_not_found_message(wf_id))

            draft_document = build_workflow_edit_document(workflow)
            current_revision = compute_workflow_edit_revision(draft_document)
            if request.base_revision != current_revision:
                raise ToolError(
                    {
                        "type": "conflict",
                        "status": "conflict",
                        "message": (
                            "Draft revision mismatch: the draft changed since "
                            "base_revision. Refetch it with get_workflow and "
                            "rebuild the patch."
                        ),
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
                return WorkflowEditToolResponse(
                    applied=False,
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
            return WorkflowEditToolResponse(
                applied=True,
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


@mcp.tool(annotations=_DESTRUCTIVE)
async def update_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    title: Annotated[str | None, Field(description="3-100 characters.")] = None,
    description: Annotated[
        str | None, Field(description="Up to 1000 characters.")
    ] = None,
    status: Literal["online", "offline"] | None = None,
    alias: Annotated[
        str | None,
        Field(description='Unique name other workflows call it by; "" clears it.'),
    ] = None,
    error_handler: Annotated[
        str | None,
        Field(
            description=(
                'Alias or ID of the workflow to run when this one fails; "" clears it.'
            )
        ),
    ] = None,
    definition_yaml: Annotated[
        str | None,
        Field(
            description=(
                "Workflow YAML with any of the top-level sections "
                "`definition`, `layout`, `schedules`, `case_trigger`. Must fit "
                "the MCP input size limit."
            )
        ),
    ] = None,
    update_mode: Annotated[
        Literal["replace", "patch"],
        Field(
            description=(
                "How a `case_trigger` section is applied: `patch` merges the "
                "given fields, `replace` overwrites the whole trigger config."
            )
        ),
    ] = "patch",
) -> WorkflowUpdateResponse:
    """Update workflow metadata, or overwrite draft sections from inline YAML.

    Omitted arguments are unchanged. Each `definition`, `layout`, or
    `schedules` section present in `definition_yaml` replaces that whole
    section of the draft, so prefer `edit_workflow` for targeted changes; it
    is revision-checked and this tool is not. When `definition` adds actions
    or changes any `depends_on`, the canvas is laid out again and a supplied
    `layout` is ignored; otherwise a supplied `layout` is applied.

    Returns `mode`: `metadata` when no YAML was given, else the `update_mode`.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:update")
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
                raise ToolError(_workflow_not_found_message(workflow_id))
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
            return WorkflowUpdateResponse(
                id=workflow_id,
                mode=update_mode if definition_yaml is not None else "metadata",
            )
    except WorkflowEditError as e:
        raise _workflow_edit_error_to_tool_error(e) from e
    except ToolError:
        raise
    except ScopeDeniedError as e:
        raise ToolError(
            f"Missing required scope: {', '.join(e.required_scopes)}"
        ) from None
    except (ValueError, TracecatValidationError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workflow", error=str(e))
        raise ToolError(f"Failed to update workflow: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_workflows(
    workspace_id: uuid.UUID,
    status: Literal["online", "offline"] | None = None,
    limit: Annotated[int, Field(description="Page size, at most 200.")] = 50,
    search: Annotated[
        str | None, Field(description="Substring of the title or description.")
    ] = None,
    tags: Annotated[
        list[str] | None,
        Field(description="Tag names from `list_workflow_tags`; matches any."),
    ] = None,
    cursor: Annotated[
        str | None, Field(description="`next_cursor` from a previous call.")
    ] = None,
) -> MCPPaginatedResponse[WorkflowSummaryResponse]:
    """List or search the workflows in a workspace, as summaries.

    Use `list_workflow_tree` to browse by folder and `get_workflow` for one
    workflow's draft. `version` is the latest published version and null when
    the workflow was never published.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=50, max_limit=200)
        async with WorkflowsManagementService.with_session(role=role) as svc:
            page = await svc.list_workflows(
                CursorPaginationParams(limit=limit, cursor=cursor),
                tags=tags,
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


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_tree(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path to list from, e.g. "/security/".')
    ] = "/",
    depth: Annotated[
        int,
        Field(description="Folder levels to descend: 1 is direct children, 0 is all."),
    ] = 1,
    include_workflows: Annotated[
        bool, Field(description="False returns folders only.")
    ] = True,
    limit: Annotated[int, Field(description="Page size, at most 200.")] = (
        config.TRACECAT__LIMIT_DEFAULT
    ),
    cursor: Annotated[
        str | None, Field(description="`next_cursor` from a previous call.")
    ] = None,
) -> WorkflowTreeResponse:
    """List workflow folders and the workflows in them, as a flat list.

    Use this to browse by folder or find folder paths for the folder tools;
    use `list_workflows` to search across the workspace. Items are in
    breadth-first order; each has a `type` of `folder` (with its `path`) or
    `workflow` (with the `folder_path` that contains it) and a `depth`
    counted from `path`.
    """

    try:
        if depth < 0:
            raise ToolError("depth must be >= 0 (0 lists every level)")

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


@mcp.tool(annotations=_IDEMPOTENT)
async def create_workflow_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    parents: Annotated[
        bool, Field(description="Also create missing parent folders.")
    ] = False,
) -> WorkflowFolderCreatedResponse:
    """Create a workflow folder at an absolute path.

    Safe to repeat: an existing folder is returned with `already_existed` true.
    Without `parents` the parent folder must already exist. Put workflows in
    the folder with `move_workflows`. Requires the `workflow:create` scope.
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
                folder_id=folder.id,
                path=normalized_path,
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


def _workflow_folder_not_found_message(path: str) -> str:
    return f"Folder {path} not found. Use list_workflow_tree to find folder paths."


class WorkflowFolderResponse(BaseModel):
    # A workflow folder after a rename, move or delete.
    folder_id: uuid.UUID
    path: str


@mcp.tool(annotations=_IDEMPOTENT)
async def rename_workflow_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    new_name: Annotated[str, Field(description='Must not contain "/".')],
) -> WorkflowFolderResponse:
    """Rename a workflow folder in place.

    The paths of the folder and of everything inside it change; the new `path`
    is returned. Use `move_workflow_folder` to change its parent. Requires the
    `workflow:update` scope.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(_workflow_folder_not_found_message(normalized_path))
            renamed = await svc.rename_folder(folder.id, new_name)
            return WorkflowFolderResponse(folder_id=renamed.id, path=renamed.path)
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_workflow_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    destination_parent_path: Annotated[
        str, Field(description='Existing folder to move it under; "/" is the root.')
    ] = "/",
) -> WorkflowFolderResponse:
    """Move a workflow folder, with its subfolders and workflows, under a new parent.

    Returns the folder's new `path`. Use `rename_workflow_folder` to change
    its name. Requires the `workflow:update` scope.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)
        normalized_parent_path = _normalize_folder_path_arg(destination_parent_path)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(_workflow_folder_not_found_message(normalized_path))

            new_parent_id = None
            if normalized_parent_path != "/":
                parent_folder = await svc.get_folder_by_path(normalized_parent_path)
                if parent_folder is None:
                    raise ToolError(
                        _workflow_folder_not_found_message(normalized_parent_path)
                    )
                new_parent_id = parent_folder.id

            moved = await svc.move_folder(folder.id, new_parent_id)
            return WorkflowFolderResponse(folder_id=moved.id, path=moved.path)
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


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_workflow_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    recursive: Annotated[
        bool,
        Field(
            description=(
                "Also delete subfolders, moving their workflows to the "
                "workspace root. When false the folder must be empty."
            )
        ),
    ] = False,
) -> WorkflowFolderResponse:
    """Delete a workflow folder. Workflows are never deleted.

    Returns the deleted folder's ID and path. Requires the `workflow:delete`
    scope.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        normalized_path = _normalize_folder_path_arg(path, allow_root=False)

        async with WorkflowFolderService.with_session(role=role) as svc:
            folder = await svc.get_folder_by_path(normalized_path)
            if folder is None:
                raise ToolError(_workflow_folder_not_found_message(normalized_path))
            folder_id = folder.id
            await svc.delete_folder(folder_id, recursive=recursive)
            return WorkflowFolderResponse(folder_id=folder_id, path=normalized_path)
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_workflows(
    workspace_id: uuid.UUID,
    workflow_ids: Annotated[
        list[str], Field(description="Workflow UUIDs or short workflow IDs.")
    ],
    destination_path: Annotated[
        str, Field(description='Existing folder path; "/" is the workspace root.')
    ] = "/",
    dry_run: Annotated[
        bool, Field(description="Report what would move without moving anything.")
    ] = False,
) -> WorkflowMoveResponse:
    """Move workflows into a folder, or to the workspace root.

    Best-effort, not atomic: a workflow that cannot move is reported in
    `errors` and the rest still move. `moved_workflows` lists what moved; with
    `dry_run` nothing moves and `movable_workflows` lists what would. Create
    the folder first with `create_workflow_folder`. Requires the
    `workflow:update` scope.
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
                    raise ToolError(
                        _workflow_folder_not_found_message(normalized_destination)
                    )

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
                return WorkflowMoveResponse(movable_workflows=validated, errors=errors)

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
                            workflow_id=str(workflow_info.workflow_id),
                            error=str(e),
                        )
                    )

            return WorkflowMoveResponse(moved_workflows=moved, errors=errors)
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


@mcp.tool(annotations=_READ_ONLY)
async def list_actions(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(
            description=(
                "Literal substring of an action name or description; "
                "not a multi-word keyword search."
            )
        ),
    ] = None,
    namespace: Annotated[
        str | None,
        Field(description="Namespace prefix such as `core`, `tools` or `ai`."),
    ] = None,
    limit: Annotated[int, Field(description="1-200.")] = 50,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "`next_cursor` of the previous page; keep the other arguments "
                "unchanged."
            )
        ),
    ] = None,
) -> MCPPaginatedResponse[ActionDiscoveryResponse]:
    """Find workflow actions by `search` and/or `namespace`, or list them all.

    Call `get_action` with an `action_name` for its argument schema. Exact name
    matches come first, then prefix and description matches; a miss on the
    first page does not mean the action is absent, so page while `has_more`.
    `configured` is false when a required secret or OAuth integration is
    missing (see `missing_requirements`); `optional_secrets` never affect it.
    `replaces_builtin` marks an organization's own action that is used instead
    of the built-in one with the same name.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        limit = _normalize_limit(limit, default=50, max_limit=200)
        workspace_inventory = await load_secret_inventory(role)
        oauth_inventory = await load_oauth_inventory(role)
        async with RegistryActionsService.with_session(role=role) as svc:
            page = await list_action_entry_page(
                svc, query=search, namespace=namespace, limit=limit, cursor=cursor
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
                        replaces_builtin=entry.replaces_builtin,
                    )
                )
            return MCPPaginatedResponse(
                items=items,
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list actions", error=str(e))
        raise ToolError(f"Failed to list actions: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def sync_custom_registry(
    org_id: Annotated[
        uuid.UUID | None,
        Field(
            description=(
                "Required when the connection covers several organizations; "
                "use an `org_id` from `list_workspaces`."
            )
        ),
    ] = None,
    target_commit_sha: Annotated[
        str | None,
        Field(description="40-character commit SHA. Defaults to the remote HEAD."),
    ] = None,
) -> CustomRegistrySyncResponse:
    """Sync the organization's custom action registry from its git repository.

    Use after pushing to the custom integrations repo, or to roll forward or
    back to `target_commit_sha`. Builds a new registry version and makes its
    actions available to workflows and agents; republish published workflows
    to pick the new version up. Requires `org:registry:update`. A failed sync
    returns `success: false` with the reason in `results[].error`.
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
                raise ToolError(
                    "No custom registry repository is configured for this "
                    "organization; add its git URL in the organization "
                    "registry settings first."
                )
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


class MCPActionRequirement(BaseModel):
    type: Literal["secret", "oauth"]
    name: str
    optional: bool
    required_keys: list[str] | None = Field(default=None)
    optional_keys: list[str] | None = Field(default=None)
    provider_id: str | None = Field(default=None)
    grant_type: str | None = Field(default=None)


class MCPActionDetail(BaseModel):
    action_name: str
    description: str | None = Field(default=None)
    configured: bool
    missing_requirements: list[str] = Field(default_factory=list)
    optional_secrets: list[str] = Field(default_factory=list)
    replaces_builtin: bool = Field(
        default=False,
        description="Custom action used instead of the built-in one with this name.",
    )
    parameters_json_schema: dict[str, Any]
    required_secrets: list[MCPActionRequirement] = Field(default_factory=list)
    examples: list[dict[str, Any]] = Field(default_factory=list)


@mcp.tool(annotations=_READ_ONLY)
async def get_action(
    workspace_id: uuid.UUID,
    action_name: Annotated[
        str,
        Field(description="Fully qualified name, e.g. `core.http_request`."),
    ],
) -> MCPActionDetail:
    """Get one action's argument schema, example args and credential status.

    Call before writing the action's `args:` in a workflow definition; find
    names with `list_actions`. `required_secrets` entries have `type` `secret`
    (workspace secret `name` with `required_keys`/`optional_keys`) or `oauth`
    (integration `provider_id` and `grant_type`); `configured` is false when a
    non-optional one is missing. For grouped counts use
    `core.cases.aggregate_cases` or `core.table.aggregate_rows`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        workspace_inventory = await load_secret_inventory(role)
        oauth_inventory = await load_oauth_inventory(role)
        async with RegistryActionsService.with_session(role=role) as svc:
            indexed = await svc.get_action_from_index(action_name)
            if indexed is None:
                raise ToolError(
                    f"Action {action_name!r} not found. Search for the exact "
                    "name with list_actions."
                )
            tool = await create_tool_from_registry(action_name, indexed)
            secrets = svc.aggregate_secrets_from_manifest(indexed.manifest, action_name)
            requirements = secrets_to_requirements(secrets)
            configured, missing = evaluate_configuration(
                requirements, workspace_inventory, oauth_inventory
            )
            schema = tool.parameters_json_schema
            return MCPActionDetail(
                action_name=action_name,
                description=tool.description,
                parameters_json_schema=schema,
                required_secrets=[
                    MCPActionRequirement.model_validate(requirement)
                    for requirement in requirements
                ],
                configured=configured,
                missing_requirements=missing,
                optional_secrets=optional_secret_names(requirements),
                replaces_builtin=indexed.index_entry.replaces_builtin,
                examples=[build_example_from_schema(schema)],
            )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get action", error=str(e))
        raise ToolError(f"Failed to get action: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def validate_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> ValidationResponse:
    """Validate a workflow's draft without publishing or running it.

    Checks the definition's structure, then action arguments, expressions and
    secret references. Returns `valid` and `errors` (each has `type` and
    `message`; argument errors add `details`). Run after editing a draft and
    before `publish_workflow`, which repeats these checks.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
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


@mcp.tool(annotations=_ADDITIVE)
async def prepare_template_file_upload(
    workspace_id: uuid.UUID,
    relative_path: Annotated[
        str,
        Field(
            description=(
                "Relative path of the template file; must end in `.yaml` or `.yml`."
            )
        ),
    ],
    ctx: Context | None = None,
) -> TemplateUploadPreparedResponse:
    """Stage a template action YAML file for `validate_template_action`.

    Remote (streamable HTTP) clients only. PUT the file to `upload_url` with
    `Content-Type: application/yaml` before `expires_at`, then pass
    `artifact_id` to `validate_template_action`.
    """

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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        logger.error("Failed to prepare template file upload", error=str(exc))
        raise ToolError(f"Failed to prepare template file upload: {exc}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def validate_template_action(
    workspace_id: uuid.UUID,
    artifact_id: Annotated[
        uuid.UUID,
        Field(description="From `prepare_template_file_upload`, after the upload."),
    ],
    check_db: Annotated[
        bool,
        Field(
            description=(
                "Also resolve step actions that are not built in against the "
                "synced registry in the database."
            )
        ),
    ] = False,
    ctx: Context | None = None,
) -> TemplateValidationResponse:
    """Validate an uploaded template action YAML file without registering it.

    Checks YAML syntax, the template schema, step action references, argument
    schemas and expressions. Returns `valid`, `action_name` and `errors`. The
    upload is single-use: after a result, stage the fixed file again with
    `prepare_template_file_upload`. Remote (streamable HTTP) clients only.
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
            raise ToolError(
                "Uploaded template file was not found in staged storage. PUT the "
                "file to the upload_url from prepare_template_file_upload first."
            )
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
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


@mcp.tool(annotations=_ADDITIVE)
async def publish_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> WorkflowPublishResponse:
    """Publish a workflow's draft as a new numbered version.

    Validates the draft and pins the registry action versions it uses. On
    `status: failure` nothing is published and `errors` lists what to fix.
    Published runs (`run_workflow` with `use_draft=false`) use the new
    `version`.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except BaseException as e:
        msg = str(e)
        if isinstance(e, BaseExceptionGroup):
            msgs = [str(exc) for exc in e.exceptions]
            msg = "; ".join(msgs)
        logger.error("Failed to publish workflow", error=msg)
        raise ToolError(f"Failed to publish workflow: {msg}") from None


class MCPWorkflowRunStarted(BaseModel):
    workflow_id: WorkflowUUID
    execution_id: str
    message: str


@mcp.tool(annotations=_EXECUTES)
async def run_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    inputs: Annotated[
        dict[str, Any] | None,
        Field(description="Trigger inputs, read as `TRIGGER` in expressions."),
    ] = None,
    use_draft: Annotated[
        bool,
        Field(
            description=(
                "True runs the current draft without publishing; false runs a "
                "published version."
            )
        ),
    ] = True,
    version: Annotated[
        int | None,
        Field(
            description=(
                "Published version to run when `use_draft` is false; null runs "
                "the latest. Ignored for draft runs."
            )
        ),
    ] = None,
) -> MCPWorkflowRunStarted:
    """Start a workflow run and return its `execution_id` without waiting.

    Follow the run with `get_workflow_execution`. Draft runs reuse the stored
    result of every locked action (see `lock_workflow_action`) instead of
    running it; published runs ignore locks. Requires `workflow:execute`.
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
        return MCPWorkflowRunStarted(
            workflow_id=response_workflow_id,
            execution_id=response["wf_exec_id"],
            message=response["message"],
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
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


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_action_runs(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: Annotated[str, Field(description="The action's `ref` in the draft.")],
    limit: Annotated[
        int, Field(description="Recent workflow runs to inspect, 1-25.")
    ] = 10,
) -> WorkflowActionRunsResponse:
    """List how one action fared in a workflow's recent runs, newest first.

    Use to pick an `execution_id` for `lock_workflow_action`: a run is
    `lockable` when the action completed in it. `action_status` is null when
    the action did not run. `locked_run_available` is false once the locked
    run was removed by history retention; draft runs then run the action
    fresh.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow action runs", error=str(e))
        raise ToolError(f"Failed to list workflow action runs: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def lock_workflow_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    ref: Annotated[str, Field(description="The action's `ref` in the draft.")],
    execution_id: Annotated[
        str | None,
        Field(
            description=(
                "A `lockable` run from `list_workflow_action_runs`. Null unlocks "
                "the action."
            )
        ),
    ],
) -> WorkflowActionLockResponse:
    """Lock a draft action to its result from a past run, or unlock it.

    While locked, draft runs (`run_workflow` with `use_draft=true`) reuse that
    result instead of executing the action, so downstream actions can be
    debugged against a fixed input. Published runs ignore locks. Requires
    `workflow:update`.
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
                        "so its result can't be locked. Pick a lockable run "
                        "with list_workflow_action_runs."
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatValidationError as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to lock workflow action", error=str(e))
        raise ToolError(f"Failed to lock workflow action: {e}") from None


class MCPExecutionSummary(BaseModel):
    id: str
    run_id: str
    status: str | None = Field(default=None)
    start_time: str
    close_time: str | None = Field(default=None)
    trigger_type: str | None = Field(default=None)
    execution_type: str | None = Field(default=None)


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_executions(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: Annotated[int, Field(description="1-100.")] = 20,
    cursor: Annotated[
        str | None, Field(description="`next_cursor` of the previous page.")
    ] = None,
) -> MCPPaginatedResponse[MCPExecutionSummary]:
    """List a workflow's runs, newest first, with status and timing.

    Pass an item's `id` as `execution_id` to `get_workflow_execution` for the
    action timeline, or to the rerun and cancel tools.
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
        items = [
            MCPExecutionSummary.model_validate(
                build_execution_summary(execution).model_dump(mode="json")
            )
            for execution in executions.items
        ]
        return MCPPaginatedResponse[MCPExecutionSummary](
            items=items,
            next_cursor=executions.next_cursor,
            prev_cursor=executions.prev_cursor,
            has_more=executions.has_more,
            has_previous=executions.has_previous,
        )
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow executions", error=str(e))
        raise ToolError(f"Failed to list workflow executions: {e}") from None


class MCPWorkflowRunSummary(MCPExecutionSummary):
    workflow_id: str | None = Field(
        default=None, description="Short workflow ID, for `get_workflow`."
    )


@mcp.tool(annotations=_READ_ONLY)
async def search_workflow_executions(
    workspace_id: uuid.UUID,
    workflow_id: Annotated[
        MCPWorkflowUUID | None, Field(description="Only this workflow's runs.")
    ] = None,
    statuses: Annotated[
        list[WorkflowExecutionStatusLiteral] | None,
        Field(description="Only runs in any of these states."),
    ] = None,
    trigger_types: Annotated[
        list[TriggerType] | None, Field(description="Only runs started this way.")
    ] = None,
    start_time_from: Annotated[
        datetime | None, Field(description="ISO 8601; started at or after.")
    ] = None,
    start_time_to: Annotated[
        datetime | None, Field(description="ISO 8601; started at or before.")
    ] = None,
    close_time_from: datetime | None = None,
    close_time_to: datetime | None = None,
    duration_gte_seconds: Annotated[int | None, Field(ge=0)] = None,
    duration_lte_seconds: Annotated[int | None, Field(ge=0)] = None,
    include_drafts: Annotated[
        bool, Field(description="Also return draft (test) runs.")
    ] = False,
    limit: Annotated[int, Field(description="1-100.")] = 20,
    cursor: Annotated[
        str | None, Field(description="`next_cursor` of the previous page.")
    ] = None,
) -> MCPPaginatedResponse[MCPWorkflowRunSummary]:
    """Search runs across every workflow in the workspace, newest first, e.g.
    what failed in the last hour. Requires `workflow:read`.

    Use `list_workflow_executions` for one workflow's full history. Pass an
    item's `id` as `execution_id` to `get_workflow_execution` for the action
    timeline and errors.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        if start_time_from and start_time_to and start_time_from > start_time_to:
            raise ToolError("start_time_from must be before start_time_to")
        if close_time_from and close_time_to and close_time_from > close_time_to:
            raise ToolError("close_time_from must be before close_time_to")
        if (
            duration_gte_seconds is not None
            and duration_lte_seconds is not None
            and duration_gte_seconds > duration_lte_seconds
        ):
            raise ToolError("duration_gte_seconds must be <= duration_lte_seconds")
        limit = _normalize_limit(limit, default=20, max_limit=100)

        exec_service = await WorkflowExecutionsService.connect(role=role)
        executions = await exec_service.list_executions_paginated(
            pagination=CursorPaginationParams(limit=limit, cursor=cursor),
            workflow_id=(
                WorkflowUUID.new(workflow_id) if workflow_id is not None else None
            ),
            trigger_types=(
                {TriggerType(trigger) for trigger in trigger_types}
                if trigger_types
                else None
            ),
            statuses=set(statuses) if statuses else None,
            execution_types=None if include_drafts else {ExecutionType.PUBLISHED},
            exclude_workflow_types=set(WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES),
            start_time_from=start_time_from,
            start_time_to=start_time_to,
            close_time_from=close_time_from,
            close_time_to=close_time_to,
            duration_gte_seconds=duration_gte_seconds,
            duration_lte_seconds=duration_lte_seconds,
        )
        items: list[MCPWorkflowRunSummary] = []
        for execution in executions.items:
            try:
                run_workflow_id = exec_id_to_parts(execution.id)[0].short()
            except ValueError:
                run_workflow_id = None
            items.append(
                MCPWorkflowRunSummary.model_validate(
                    {
                        **build_execution_summary(execution).model_dump(mode="json"),
                        "workflow_id": run_workflow_id,
                    }
                )
            )
        return MCPPaginatedResponse[MCPWorkflowRunSummary](
            items=items,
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
        logger.error("Failed to search workflow executions", error=str(e))
        raise ToolError(f"Failed to search workflow executions: {e}") from None


class MCPWorkflowActivityItem(BaseModel):
    # Type-specific fields pass through untyped: declaring the six-way union
    # costs MCP clients ~20k characters of output schema.
    model_config = ConfigDict(extra="allow")

    type: Literal[
        "workflow_created",
        "workflow_updated",
        "workflow_published",
        "workflow_deleted",
        "run_viewed",
        "run_started",
    ]
    created_at: datetime
    # Kept free-form for the same reason; the tool description lists its keys.
    actor: dict[str, Any] | None = Field(default=None)


class MCPWorkflowActivityUser(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    first_name: str | None = Field(default=None)
    last_name: str | None = Field(default=None)
    is_active: bool = Field(default=True)
    is_superuser: bool = Field(default=False)
    is_verified: bool = Field(default=False)


class MCPWorkflowActivityPage(MCPPaginatedResponse[MCPWorkflowActivityItem]):
    users: list[MCPWorkflowActivityUser]
    since: datetime


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_activity(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: Annotated[
        int, Field(description=f"1-{config.TRACECAT__LIMIT_CURSOR_MAX}.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[
        str | None, Field(description="`next_cursor` of the previous page.")
    ] = None,
) -> MCPWorkflowActivityPage:
    """List who did what to a workflow in the last 7 days, newest first.

    An audit trail, also for deleted workflows; use `list_workflow_executions`
    for run history alone. Requires `workflow:read`. Each item has `type`,
    `created_at`, `actor` (`actor_type` user, agent, service_account or system,
    `actor_id`, `actor_name`, `on_behalf_of_user_id`, `via` workflow or mcp)
    and type-specific fields: `workflow_updated` has `metadata` and
    `case_trigger` (`old`/`new` settings), `definition` (refs of actions
    added, removed and edited) and `schedules`; `workflow_published` has
    `version`; `workflow_deleted` has `title`; `run_started` has `wf_exec_id`,
    `status`, `trigger_type` and `close_time`; `run_viewed` has `wf_exec_id`.
    `users` describes the people the actors name.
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
            activity = await svc.list_activity(workflow_id, page)
        return MCPWorkflowActivityPage(
            items=[
                MCPWorkflowActivityItem.model_validate(
                    item.model_dump(mode="json", exclude_none=True)
                )
                for item in activity.items
            ],
            next_cursor=activity.next_cursor,
            prev_cursor=activity.prev_cursor,
            has_more=activity.has_more,
            has_previous=activity.has_previous,
            users=[
                MCPWorkflowActivityUser.model_validate(user, from_attributes=True)
                for user in activity.users
            ],
            since=activity.since,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except (ValueError, TracecatNotFoundError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow activity", error=str(e))
        raise ToolError(f"Failed to list workflow activity: {e}") from None


type MCPRunExecutionID = Annotated[
    str,
    Field(
        description=(
            "`execution_id` from `run_workflow`, or an `id` from "
            "`list_workflow_executions`."
        )
    ),
]


def _require_run_execution_id(execution_id: str) -> None:
    """Reject a malformed execution ID before any service call."""
    try:
        exec_id_to_parts(execution_id)
    except ValueError:
        raise ToolError(
            f"Invalid execution ID {execution_id!r}. Use the execution_id "
            "returned by run_workflow or an id from list_workflow_executions."
        ) from None


class MCPRerunActionMatch(BaseModel):
    ref: str
    status: Literal["fixed", "excluded", "runs", "not_in_target", "action_changed"]
    source_action: str | None = Field(default=None)
    target_action: str | None = Field(default=None)
    reason: str | None = Field(default=None)


class MCPRerunPlan(BaseModel):
    workflow_id: str
    version: int | None = Field(default=None)
    actions: list[MCPRerunActionMatch]
    fixed_action_refs: list[str]
    unmatched_refs: list[str]
    inputs_error: str | None = Field(default=None)


class MCPWorkflowRerunResult(BaseModel):
    started: bool
    execution_id: str | None = Field(default=None)
    message: str
    plan: MCPRerunPlan


@mcp.tool(annotations=_EXECUTES)
async def rerun_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: MCPRunExecutionID,
    use_draft: Annotated[
        bool,
        Field(
            description=(
                "True reruns against the current draft; false against a "
                "published version."
            )
        ),
    ] = True,
    version: Annotated[
        int | None,
        Field(
            description=(
                "Published version when `use_draft` is false; null uses the latest."
            )
        ),
    ] = None,
    fixed_action_refs: Annotated[
        list[str] | None,
        Field(
            description=(
                "Refs whose results to reuse. Null reuses every match; an empty "
                "list reruns everything. A ref that cannot be reused is "
                "rejected."
            )
        ),
    ] = None,
    rerun_from_ref: Annotated[
        str | None,
        Field(
            description=(
                "Run this action and everything downstream of it fresh; other "
                "matches are still reused."
            )
        ),
    ] = None,
    dry_run: Annotated[
        bool, Field(description="Return the plan without starting a run.")
    ] = False,
) -> MCPWorkflowRerunResult:
    """Rerun a past execution with its trigger inputs, reusing action results.

    Use instead of `run_workflow` to retry a run or to test a changed draft
    against real inputs. An action that succeeded in the past run and has the
    same ref and action type in the target reuses its stored result; all else
    runs, as do control flow actions and actions in scatter or loop scopes.
    Call with `dry_run=true` first. `plan.actions[].status` is `fixed` (result
    reused), `excluded` (reusable but not in `fixed_action_refs`), `runs` (no
    reusable result), `not_in_target` (no action with this ref) or
    `action_changed` (different action type). `plan.unmatched_refs` are past
    results the target cannot use; `plan.inputs_error` is set when the past
    inputs fail the target's input schema.
    """
    try:
        _require_run_execution_id(execution_id)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:execute")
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
            return MCPWorkflowRerunResult(
                started=False,
                message="Dry run. No execution started.",
                plan=MCPRerunPlan.model_validate(result, from_attributes=True),
            )
        return MCPWorkflowRerunResult(
            started=True,
            execution_id=result.wf_exec_id,
            message=result.message,
            plan=MCPRerunPlan.model_validate(result.plan, from_attributes=True),
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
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
    _require_run_execution_id(execution_id)
    wf_id, _ = exec_id_to_parts(execution_id)
    async with WorkflowsManagementService.with_session(role=role) as mgmt_svc:
        workflow = await mgmt_svc.get_workflow(wf_id)
    if workflow is None:
        raise ToolError(
            f"Execution {execution_id} not found in workspace {workspace_id}"
        )

    exec_service = await WorkflowExecutionsService.connect(role=role)
    execution = await exec_service.get_execution(execution_id, run_id=selected_run_id)
    if execution is None:
        raise ToolError(
            f"Execution {execution_id} not found. It may have been removed by "
            "history retention; list current runs with list_workflow_executions."
        )

    compact_events = await exec_service.list_workflow_execution_events_compact(
        execution_id, run_id=selected_run_id
    )
    return execution, compact_events


class MCPExecutionEventError(BaseModel):
    message: str
    cause: Any | None = Field(default=None)


class MCPExecutionEvent(BaseModel):
    action_ref: str | None = Field(default=None)
    action_name: str | None = Field(default=None)
    status: str
    schedule_time: str
    start_time: str | None = Field(default=None)
    close_time: str | None = Field(default=None)
    error: MCPExecutionEventError | None = Field(default=None)
    result: Any | None = Field(default=None)
    result_truncated: str | None = Field(default=None)


class MCPExecutionDetail(MCPExecutionSummary):
    history_length: int
    events: list[MCPExecutionEvent] = Field(default_factory=list)


@mcp.tool(annotations=_READ_ONLY)
async def get_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: MCPRunExecutionID,
    action_refs: Annotated[
        list[str] | None,
        Field(
            description=(
                "Only return events for these action refs. The synthetic "
                "`__workflow_trigger__`, `__workflow_completed__` and "
                "`__workflow_failure__` events are always kept."
            )
        ),
    ] = None,
    include_results: Annotated[
        bool,
        Field(
            description=(
                "False omits every event's `result` and `result_truncated`, "
                "for status and timing only."
            )
        ),
    ] = True,
    run_id: Annotated[
        uuid.UUID | None,
        Field(
            description=(
                "Temporal run ID of an earlier attempt: a reset keeps the "
                "execution ID and starts a new run. Omit for the latest run."
            )
        ),
    ] = None,
) -> MCPExecutionDetail:
    """Get a run's status and its per-action event timeline.

    Use to follow a running workflow or debug a failed one: each event has the
    action's status, timing and error. A `result` is inlined only when its
    JSON is short; longer ones appear as a cut-off `result_truncated` preview,
    so read the whole value with `get_execution_action_result`.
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
        return MCPExecutionDetail(
            **summary.model_dump(mode="json"),
            history_length=execution.history_length,
            events=[
                MCPExecutionEvent.model_validate(event, from_attributes=True)
                for event in events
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
        logger.error("Failed to get workflow execution", error=str(e))
        raise ToolError(f"Failed to get workflow execution: {e}") from None


@mcp.tool(annotations=_DESTRUCTIVE)
async def cancel_workflow_execution(
    workspace_id: uuid.UUID,
    execution_id: MCPRunExecutionID,
) -> WorkflowExecutionCancelResponse:
    """Request graceful cancellation of a running workflow execution.

    The run cleans up and then closes as `CANCELED`, which can take a moment;
    confirm with `get_workflow_execution`. Does nothing to a run that already
    finished. Requires `workflow:terminate`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:terminate")

        _require_run_execution_id(execution_id)
        wf_id, _ = exec_id_to_parts(execution_id)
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


class MCPActionResultWindow(BaseModel):
    stream_id: str
    status: str
    result: str
    total_bytes: int
    offset: int
    truncated: bool
    next_offset: int | None = Field(default=None)


@mcp.tool(annotations=_READ_ONLY)
async def get_execution_action_result(
    workspace_id: uuid.UUID,
    execution_id: MCPRunExecutionID,
    action_ref: Annotated[
        str,
        Field(description="The action's `ref`; its most recent attempt is read."),
    ],
    stream_id: Annotated[
        str | None,
        Field(
            description=(
                "Needed only when the ref ran in several streams (e.g. scatter "
                "items); the error lists the available IDs."
            )
        ),
    ] = None,
    max_bytes: Annotated[
        int,
        Field(
            description=f"Window size in bytes, up to {MAX_ACTION_RESULT_WINDOW_BYTES}."
        ),
    ] = DEFAULT_ACTION_RESULT_WINDOW_BYTES,
    offset: Annotated[
        int, Field(description="Byte offset; pass the previous `next_offset`.")
    ] = 0,
    run_id: Annotated[
        uuid.UUID | None,
        Field(
            description=(
                "Temporal run ID of an earlier attempt of a reset execution. "
                "Omit for the latest run."
            )
        ),
    ] = None,
) -> MCPActionResultWindow:
    """Read one action's complete stored result from a workflow execution.

    Use when `get_workflow_execution` shows `result_truncated`. `result` is a
    byte window of the value's JSON text: while `truncated` is true, call
    again with `offset=next_offset` and concatenate the `result` strings in
    order to rebuild the JSON.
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
        return MCPActionResultWindow(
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get execution action result", error=str(e))
        raise ToolError(f"Failed to get execution action result: {e}") from None


# ---------------------------------------------------------------------------
# Triggers, forms and workflow tags: result models and parameter types
# ---------------------------------------------------------------------------


# JSON Schema is an open-ended document, so the hook edits it as a plain dict.
def _lean_triggers_schema(schema: dict[str, Any]) -> None:
    """Drop the model docstring and the null branch of optional fields."""
    schema.pop("description", None)
    for prop in schema.get("properties", {}).values():
        if "default" in prop and prop["default"] is None:
            del prop["default"]
        match prop.get("anyOf"):
            case [branch, {"type": "null"}]:
                del prop["anyOf"]
                prop.update(branch)


class _TriggersResult(BaseModel):
    """Result of a trigger, form or workflow tag tool. Null fields are left out."""

    model_config = ConfigDict(json_schema_extra=_lean_triggers_schema)

    @model_serializer(mode="wrap")
    def _omit_null_fields(self, handler: SerializerFunctionWrapHandler):  # noqa: ANN202
        # A return annotation would replace the fields in the output schema.
        return {key: value for key, value in handler(self).items() if value is not None}


def _triggers_result[T: _TriggersResult](model: type[T], value: BaseModel) -> T:
    """Narrow a backend read model to a tool's result model."""
    return model.model_validate(value.model_dump(mode="json", exclude_none=True))


def _triggers_enum_schema(enum: type[StrEnum]) -> WithJsonSchema:
    """Declare an enum inline as its values, without its docstring."""
    return WithJsonSchema({"enum": [member.value for member in enum], "type": "string"})


_OnlineStatus = Literal["online", "offline"]
# A kind's settings differ per kind, so the declared schema stays an open object.
_TriggersConfig = Annotated[dict[str, Any], WithJsonSchema({"type": "object"})]
_TriggersLimit = Annotated[
    int, Field(description=f"Page size, 1-{config.TRACECAT__LIMIT_CURSOR_MAX}.")
]
_TriggersCursor = Annotated[
    str | None, Field(description="`next_cursor` of the previous page.")
]
_TriggerIdArg = Annotated[uuid.UUID, Field(description="From `list_triggers`.")]
_EventSourceIdArg = Annotated[
    uuid.UUID, Field(description="From `list_event_sources`.")
]
_WorkflowTagIdArg = Annotated[
    uuid.UUID, Field(description="Tag UUID from `list_workflow_tags`.")
]
_WorkflowTagRefArg = Annotated[
    str, Field(description="Tag UUID or ref from `list_workflow_tags`.")
]


class _WebhookApiKeyResult(_TriggersResult):
    preview: str
    created_at: datetime
    last_used_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)
    is_active: bool


class _WebhookResult(_TriggersResult):
    id: uuid.UUID
    workflow_id: str
    status: _OnlineStatus
    url: str
    secret: str
    methods: list[str]
    entrypoint_ref: str | None = Field(default=None)
    allowlisted_cidrs: list[str]
    filters: _TriggersConfig
    include_headers: bool
    awaitable: bool
    api_key: _WebhookApiKeyResult | None = Field(default=None)


class _CaseTriggerResult(_TriggersResult):
    id: uuid.UUID
    workflow_id: str
    status: _OnlineStatus
    event_types: list[str]
    tag_filters: list[str]


class _FormSummary(_TriggersResult):
    id: uuid.UUID
    workflow_id: str | None = Field(default=None)
    workflow_title: str | None = Field(default=None)
    status: _OnlineStatus
    title: str
    description: str | None = Field(default=None)
    submission_count: int | None = Field(default=None)
    last_submitted_at: datetime | None = Field(default=None)


class _FormIssueResult(_TriggersResult):
    severity: str
    code: str
    message: str
    loc: list[str | int]


class _FormCountsResult(_TriggersResult):
    views: int
    submissions: int


class _FormResult(_TriggersResult):
    id: uuid.UUID
    workflow_id: str
    workflow_title: str
    workflow_version: int | None = Field(default=None)
    status: _OnlineStatus
    url: str
    config: _TriggersConfig
    config_version: str
    issues: list[_FormIssueResult]
    counts: _FormCountsResult | None = Field(default=None)
    created_at: datetime
    updated_at: datetime


class _EventSourceSummary(_TriggersResult):
    id: uuid.UUID
    kind: Annotated[str, _triggers_enum_schema(EventSourceKind)]
    name: str
    status: _OnlineStatus
    config: _TriggersConfig
    provisioning_status: Annotated[str, _triggers_enum_schema(ProvisioningStatus)]
    subscription_status: Annotated[str, _triggers_enum_schema(SubscriptionStatus)]


class _EventSourceResult(_EventSourceSummary):
    provisioning_error: str | None = Field(default=None)
    subscription_ref: str | None = Field(default=None)
    endpoint_url: str | None = Field(default=None)
    created_at: datetime
    updated_at: datetime


class _ManagedSnsSettingsResult(_TriggersResult):
    enabled: bool
    allowed_regions: list[str]


class _TriggerBindingSummary(_TriggersResult):
    id: uuid.UUID
    target_type: Literal["workflow", "agent"]
    target_id: uuid.UUID
    target_name: str
    status: _OnlineStatus
    health: Annotated[str, _triggers_enum_schema(TriggerBindingHealth)]
    health_reason: str | None = Field(default=None)


class _TriggerBindingResult(_TriggerBindingSummary):
    trigger_id: uuid.UUID
    instruction: str | None = Field(default=None)
    created_at: datetime
    updated_at: datetime


class _TriggerSummary(_TriggersResult):
    id: uuid.UUID
    kind: Annotated[str, _triggers_enum_schema(TriggerKind)]
    name: str
    status: _OnlineStatus
    config: _TriggersConfig
    bindings: list[_TriggerBindingSummary]


class _TriggerResult(_TriggersResult):
    id: uuid.UUID
    kind: Annotated[str, _triggers_enum_schema(TriggerKind)]
    name: str
    status: _OnlineStatus
    config: _TriggersConfig
    bindings: list[_TriggerBindingResult]
    created_at: datetime
    updated_at: datetime


class _TriggerKindCountResult(_TriggersResult):
    kind: str
    count: int


class _LockedTriggersResult(_TriggerKindCountResult):
    entitlement: str


class _TriggerPage(MCPPaginatedResponse[_TriggerSummary]):
    locked: list[_LockedTriggersResult] = Field(default_factory=list)
    counts: list[_TriggerKindCountResult] = Field(default_factory=list)


class _TriggerRunResult(_TriggersResult):
    target_type: Literal["workflow", "agent"]
    target_name: str | None = Field(default=None)
    wf_exec_id: str
    workflow_id: str | None = Field(default=None)
    session_id: uuid.UUID | None = Field(default=None)
    agent_preset_id: uuid.UUID | None = Field(default=None)
    status: WorkflowExecutionStatusLiteral
    start_time: datetime
    close_time: datetime | None = Field(default=None)


class _TriggerStoppedEventResult(_TriggersResult):
    attempts: int
    error: str | None = Field(default=None)
    created_at: datetime


class _TriggerRunOriginResult(_TriggersResult):
    trigger_id: uuid.UUID
    name: str | None = Field(default=None)
    kind: str | None = Field(default=None)
    deleted: bool


class _WorkflowTagResult(_TriggersResult):
    id: uuid.UUID
    name: str
    ref: str
    color: str | None = Field(default=None)


# The declared schemas below name each kind's keys and leave out the backend
# models' prose and nested definitions; arguments are still validated against
# the backend models.
_EVENT_SOURCE_CONFIG_SCHEMA = {
    "type": "object",
    "oneOf": [
        {
            "properties": {
                "kind": {"const": "aws_sns"},
                "topic_arn": {
                    "type": "string",
                    "description": "ARN of your SNS topic; no other is accepted.",
                },
                "bucket": {
                    "type": "string",
                    "description": "S3 bucket name or ARN. Accept only its events;"
                    " omit to accept every bucket publishing to the topic.",
                },
            },
            "required": ["kind", "topic_arn"],
        },
        {
            "properties": {
                "kind": {"const": "aws_sns_managed"},
                "bucket": {
                    "type": "string",
                    "description": "S3 bucket name or ARN allowed to publish.",
                },
                "aws_account_id": {
                    "type": "string",
                    "description": "12-digit account that owns the bucket.",
                },
                "region": {"type": "string", "description": "The bucket's region."},
            },
            "required": ["kind", "bucket", "aws_account_id", "region"],
        },
    ],
}
_WORKFLOW_ID_SCHEMA = {"type": "string", "description": "Fixed after create."}
_TRIGGER_CONFIG_SCHEMA = {
    "type": "object",
    "oneOf": [
        {
            "properties": {
                "kind": {"const": "object_storage"},
                "source_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "From `list_event_sources`.",
                },
                "key_prefix": {
                    "type": "string",
                    "description": "Only keys starting with this fire. Default"
                    ' "" matches every key.',
                },
            },
            "required": ["kind", "source_id"],
        },
        {
            "properties": {
                "kind": {"const": "schedule"},
                "workflow_id": _WORKFLOW_ID_SCHEMA,
                "cron": {"type": "string", "description": "Set this or `every`."},
                "every": {
                    "type": "string",
                    "description": 'ISO 8601 interval, e.g. "PT1H".',
                },
                "offset": {
                    "type": "string",
                    "description": "ISO 8601 delay before the first interval run.",
                },
                "start_at": {"type": "string", "format": "date-time"},
                "end_at": {"type": "string", "format": "date-time"},
                "timeout": {
                    "type": "number",
                    "description": "Seconds a run may take. Default 0: no limit.",
                },
                "inputs": {
                    "type": "object",
                    "description": "Trigger inputs for each run.",
                },
            },
            "required": ["kind", "workflow_id"],
        },
        {
            "properties": {
                "kind": {"const": "webhook"},
                "workflow_id": _WORKFLOW_ID_SCHEMA,
                "methods": {
                    "type": "array",
                    "items": {"enum": ["GET", "POST"]},
                    "minItems": 1,
                },
                "allowlisted_cidrs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "IPv4/IPv6 addresses or CIDRs allowed to"
                    " call. Empty allows all.",
                },
                "include_headers": {
                    "type": "boolean",
                    "description": "Pass request headers to the workflow too.",
                },
                "awaitable": {
                    "type": "boolean",
                    "description": "Wait mode, on unless set to false.",
                },
            },
            "required": ["kind", "workflow_id"],
        },
        {
            "properties": {
                "kind": {"const": "case_trigger"},
                "workflow_id": {
                    "type": "string",
                    "description": "Fixed after create. Omit for a case trigger"
                    " with no workflow of its own.",
                },
                "event_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Values listed on `update_case_trigger`.",
                },
                "tag_filters": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Existing case tag refs; fire only for cases"
                    " with one of them. Empty matches every case.",
                },
            },
            "required": ["kind"],
        },
        {
            "properties": {
                "kind": {"const": "table"},
                "table_id": {"type": "string", "format": "uuid"},
                "operations": {
                    "type": "array",
                    "items": {"enum": ["insert", "update"]},
                    "minItems": 1,
                },
                "filter": {
                    "type": "object",
                    "description": "Table-query filter tree over column names,"
                    " `created_at` and `updated_at`, e.g. "
                    '{"and": [{"field": "severity", "op": "eq", "value":'
                    ' "high"}]}. Omit to match every row.',
                },
            },
            "required": ["kind", "table_id", "operations"],
        },
    ],
}


@mcp.tool(annotations=_READ_ONLY)
async def get_webhook(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> _WebhookResult:
    """Get a workflow's webhook: URL, secret, status, methods, allowlist and API key preview.

    Every workflow has one webhook. Change it with `update_webhook`; once it is
    a trigger, `list_triggers` shows it too. Null fields are omitted.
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
            return _triggers_result(
                _WebhookResult,
                WebhookRead.model_validate(webhook, from_attributes=True),
            )
    except ToolError:
        raise
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get webhook", error=str(e))
        raise ToolError(f"Failed to get webhook: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def update_webhook(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: _OnlineStatus | None = None,
    methods: list[WebhookMethod] | None = None,
    entrypoint_ref: Annotated[
        str | None, Field(description="Ref of the action the webhook starts at.")
    ] = None,
    allowlisted_cidrs: Annotated[
        list[str] | None,
        Field(
            description="IPv4/IPv6 addresses or CIDRs allowed to call, e.g."
            ' `["10.0.0.0/8"]`. Empty allows all.'
        ),
    ] = None,
    include_headers: Annotated[
        bool | None,
        Field(description="Pass request headers to the workflow too."),
    ] = None,
) -> MCPMessageResponse:
    """Change a workflow's webhook status, methods, entrypoint, IP allowlist or header passing.

    Only the arguments you pass change. Read the result with `get_webhook`.
    Wait mode is set with `update_trigger` once the webhook is a trigger.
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
        if include_headers is not None:
            update_kwargs["include_headers"] = include_headers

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


@mcp.tool(annotations=_READ_ONLY)
async def get_case_trigger(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
) -> _CaseTriggerResult:
    """Get a workflow's case trigger: status, case event types and tag filters.

    Requires `workflow:read`. Change it with `update_case_trigger`.
    """

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        # The same scope as `GET /workflows/{id}/case-trigger`.
        check_scopes(role, "workflow:read")
        async with CaseTriggersService.with_session(role=role) as svc:
            case_trigger = await svc.get_case_trigger(workflow_id)
            return _triggers_result(
                _CaseTriggerResult,
                CaseTriggerRead.model_validate(case_trigger, from_attributes=True),
            )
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
_UPDATE_CASE_TRIGGER_DESCRIPTION = """Change a workflow's case trigger: status, event types or tag filters.

Requires `workflow:update`. Only the arguments you pass change; an empty list
clears `event_types` or `tag_filters`. `"online"` is refused unless the event
types (saved or passed) are non-empty and the workflow is published, so publish
first. Read the result with `get_case_trigger`.

Valid `event_types` values: {_CASE_EVENT_TYPE_VALUES_CSV}.
"""


@mcp.tool(
    description=_render_prompt_text(_UPDATE_CASE_TRIGGER_DESCRIPTION),
    annotations=_IDEMPOTENT,
)
async def update_case_trigger(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: _OnlineStatus | None = None,
    # The description lists the values once; the schema does not repeat them.
    event_types: Annotated[
        list[CaseEventType] | None,
        WithJsonSchema({"type": "array", "items": {"type": "string"}}),
    ] = None,
    tag_filters: Annotated[
        list[str] | None,
        Field(
            description="Case tag refs (slugs), not names or IDs; missing refs"
            " are created. Fires when the case carries any of them, or for"
            " `tag_added`/`tag_removed` when that tag is listed."
        ),
    ] = None,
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


@mcp.tool(annotations=_READ_ONLY)
async def list_forms(
    workspace_id: uuid.UUID,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_FormSummary]:
    """List a workspace's forms, newest first; use `get_form` for a form's config and issues.

    A form turns a workflow's input schema into a page people fill in;
    submitting it runs the workflow. Requires `form:read` and the `forms` plan
    feature. Callers who cannot edit forms see online forms only.
    `workflow_id` and `workflow_title` need `form:update` or
    `form:submission:read`, and `submission_count` needs
    `form:submission:read`; null fields are omitted.
    """
    async with _forms_service(workspace_id, "list forms", "form:read") as svc:
        limit = _normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        )
        forms = await svc.list_forms(PageParams(limit=limit, cursor=cursor))
    return MCPPaginatedResponse(
        items=[_triggers_result(_FormSummary, form) for form in forms.items],
        next_cursor=forms.next_cursor,
        prev_cursor=forms.prev_cursor,
        has_more=forms.has_more,
        has_previous=forms.has_previous,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_form(
    workspace_id: uuid.UUID,
    form_id: Annotated[uuid.UUID, Field(description="From `list_forms`.")],
) -> _FormResult:
    """Get one form: status, URL, full config and the issues its config has.

    Requires `form:read` plus `form:update` or `form:submission:read` (else
    not found). `issues` lists what does not resolve against the workflow's
    published input schema (draft inputs before the first publish), each with
    a `loc` path into the config; an error-severity issue blocks the form
    until fixed. `counts` needs `form:submission:read`. Null fields are
    omitted.
    """
    async with _forms_service(workspace_id, "get form", "form:read") as svc:
        form_id = _coerce_uuid_arg(form_id, "form_id")
        # The raw config is for people who build forms or read submissions.
        # Anyone else gets the same answer as for no form.
        form = await svc.get_form(form_id) if can_read_form_config(svc.role) else None
        if form is None:
            raise ToolError(f"Form {form_id} not found")
        return _triggers_result(_FormResult, await svc.read_form(form))


@mcp.tool(annotations=_IDEMPOTENT)
async def update_form(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    status: Annotated[
        _OnlineStatus | None,
        Field(
            description='`"online"` accepts submissions; needs a published workflow.'
        ),
    ] = None,
    config: Annotated[
        FormConfig | None,
        WithJsonSchema(
            {
                "type": "object",
                "description": "The whole config (`title`, `description`,"
                " `success_message`, `layout`). It replaces the saved one, so"
                " send back what `get_form` returned with your changes.",
            }
        ),
    ] = None,
) -> _FormResult:
    """Set a workflow's form status or config, creating the form if the workflow has none.

    Requires `form:read` and `form:update`, plus `form:create` when the
    workflow has no form yet. Omitted arguments keep their saved values. The
    workflow's input schema (`entrypoint.expects`) supplies each field's name,
    type, default and whether it is required; `config` only controls
    presentation, and inputs left out of `layout` are appended with their
    default widget. A required `dict` or `list[dict]` input needs a `user` or
    `file` widget or an autofill. Layout entries, widgets and rules: the "Form
    Trigger" section of `tracecat://platform/dsl-reference`. A config with
    errors is refused with its issues and nothing is saved. Returns the form
    as `get_form` does.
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
        return _triggers_result(_FormResult, await svc.read_form(form))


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


@mcp.tool(annotations=_READ_ONLY)
async def list_event_sources(
    workspace_id: uuid.UUID,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_EventSourceSummary]:
    """List a workspace's event sources, newest first; use `get_event_source` for the endpoint URL and errors.

    An event source is an inbound feed of S3 object events that
    `object_storage` triggers read; one source can feed many triggers. Kind
    `aws_sns` is your own SNS topic; `aws_sns_managed` is a topic Tracecat
    creates for one bucket, with `config.topic_arn` set once
    `provisioning_status` is `ready`. Requires `trigger:read` and the
    `object_triggers` plan feature.
    """
    async with _triggers_service(
        workspace_id, "list event sources", "trigger:read", event_sources=True
    ) as svc:
        page = await svc.list_event_sources(
            PageParams(limit=_trigger_page_limit(limit), cursor=cursor)
        )
    return MCPPaginatedResponse(
        items=[_triggers_result(_EventSourceSummary, item) for item in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_event_source(
    workspace_id: uuid.UUID,
    source_id: _EventSourceIdArg,
) -> _EventSourceResult:
    """Get one event source with its config, endpoint URL and provisioning and subscription state.

    Requires `trigger:read` and the `object_triggers` plan feature;
    `endpoint_url`, `subscription_ref` and `provisioning_error` also need
    `trigger:update`. `endpoint_url` is the HTTPS URL an `aws_sns` topic must
    be subscribed to; it never changes and is absent for `aws_sns_managed`,
    where Tracecat subscribes itself. For `aws_sns_managed`,
    `provisioning_status` is `pending`, `ready` or `failed`, and once `ready`
    the bucket's S3 event notification must point at `config.topic_arn`. Null
    fields are omitted.
    """
    async with _triggers_service(
        workspace_id, "get event source", "trigger:read", event_sources=True
    ) as svc:
        source = await svc.get_event_source(_coerce_uuid_arg(source_id, "source_id"))
        return _triggers_result(_EventSourceResult, read_event_source(source, svc.role))


@mcp.tool(annotations=_READ_ONLY)
async def get_managed_sns_settings(
    workspace_id: uuid.UUID,
) -> _ManagedSnsSettingsResult:
    """Check whether `aws_sns_managed` event sources can be created here, and in which regions.

    Call before `create_event_source` with that kind: it is refused when
    `enabled` is false or the bucket's region is not in `allowed_regions`.
    Requires `trigger:read` and the `object_triggers` plan feature.
    """
    async with _triggers_service(
        workspace_id, "get managed SNS settings", "trigger:read", event_sources=True
    ):
        return _triggers_result(_ManagedSnsSettingsResult, managed_sns_settings())


@mcp.tool(annotations=_ADDITIVE)
async def create_event_source(
    workspace_id: uuid.UUID,
    name: str,
    config: Annotated[EventSourceConfig, WithJsonSchema(_EVENT_SOURCE_CONFIG_SCHEMA)],
    status: Annotated[
        _OnlineStatus, Field(description='`"online"` accepts events.')
    ] = "offline",
) -> _EventSourceResult:
    """Create an event source: the feed of S3 object events that `object_storage` triggers read.

    Requires `trigger:create` and the `object_triggers` plan feature. Returns
    the source as `get_event_source` does.

    `aws_sns`: subscribe your topic to the returned `endpoint_url` (needs
    `trigger:update` to see) over HTTPS with raw message delivery off. One
    source per topic per workspace. `bucket` refuses messages with an
    `ObjectCreated:*` record for another bucket; it checks the name in the
    message only, so the topic policy's `aws:SourceArn` and
    `aws:SourceAccount` conditions remain the ownership controls.

    `aws_sns_managed`: Tracecat creates a topic in `region` that only that
    bucket in that account can publish to, and subscribes itself. Check
    `get_managed_sns_settings` first. The source starts `pending`: poll
    `get_event_source` until `provisioning_status` is `ready`, then point the
    bucket's S3 event notification (`s3:ObjectCreated:*`) at
    `config.topic_arn`. On `failed`, read `provisioning_error` and send the
    same config to `update_event_source` to retry. Managed sources per
    workspace are capped.
    """
    async with _triggers_service(
        workspace_id, "create event source", "trigger:create", event_sources=True
    ) as svc:
        params = EventSourceCreate(
            name=name, config=config, status=TriggerStatus(status)
        )
        source = await svc.create_event_source(params)
        return _triggers_result(_EventSourceResult, read_event_source(source, svc.role))


@mcp.tool(annotations=_IDEMPOTENT)
async def update_event_source(
    workspace_id: uuid.UUID,
    source_id: _EventSourceIdArg,
    name: str | None = None,
    config: Annotated[
        EventSourceConfig | None,
        WithJsonSchema(
            {
                "type": "object",
                "description": "The whole new config, shaped as in"
                " `create_event_source`; the kind cannot change. Leave"
                " `bucket` out of an `aws_sns` config to clear the pin.",
            }
        ),
    ] = None,
    status: _OnlineStatus | None = None,
) -> _EventSourceResult:
    """Rename an event source, replace its config, or take it online or offline.

    Requires `trigger:update` and the `object_triggers` plan feature. Omitted
    arguments keep their saved values. There is no delete tool: take a source
    offline instead. Changing an `aws_sns` topic ARN resets the subscription
    to pending; changing `bucket` does not. For `aws_sns_managed`, `region`
    cannot change; a new `bucket` or `aws_account_id` sets
    `provisioning_status` back to `pending`, and sending the same config to a
    `failed` source retries provisioning. Returns the source as
    `get_event_source` does.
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
        return _triggers_result(_EventSourceResult, read_event_source(source, svc.role))


@mcp.tool(annotations=_READ_ONLY)
async def list_triggers(
    workspace_id: uuid.UUID,
    kind: Literal["object_storage", "schedule", "webhook", "case_trigger", "table"]
    | None = None,
    source_id: Annotated[
        uuid.UUID | None, Field(description="Only triggers reading this event source.")
    ] = None,
    workflow_id: Annotated[
        MCPWorkflowUUID | None,
        Field(description="Only triggers bound to this workflow."),
    ] = None,
    agent_preset_id: Annotated[
        uuid.UUID | None,
        Field(description="Only triggers bound to this agent preset."),
    ] = None,
    status: _OnlineStatus | None = None,
    search: Annotated[
        str | None,
        Field(
            max_length=TRIGGER_SEARCH_MAX_LENGTH,
            description="Case-insensitive substring of the name.",
        ),
    ] = None,
    order_by: Annotated[
        TriggerOrderBy, Field(description="Ties keep newest first.")
    ] = "created_at",
    sort: Annotated[
        TriggerSortDirection | None,
        Field(description='Default: `"desc"` for `created_at`, else `"asc"`.'),
    ] = None,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[
        str | None,
        Field(
            description="`next_cursor` of the previous page, with the same"
            " filters and sort."
        ),
    ] = None,
) -> _TriggerPage:
    """List triggers (rules that start workflows or agents on events) with config and bindings; use `get_trigger` for binding instructions and timestamps.

    Requires `trigger:read`; listing schedules also needs `schedule:read`,
    webhooks and case triggers `workflow:read`, and table triggers
    `table:read`. Kinds: `object_storage` (objects created in an event
    source), `schedule`, `webhook` and `case_trigger` (a workflow's own, once
    turned on or made a trigger with `create_trigger`) and `table` (row
    inserts and updates). Forms are not listed here: use `list_forms`.

    `config` holds the kind's settings as in `create_trigger`, plus
    `source_name`, `schedule_id`, `webhook_id`, `url` (contains the webhook's
    secret), `api_key` (preview only), `case_trigger_id`, `table_name` and
    `filter_error` (set when a table filter no longer fits the table; the
    trigger then matches no rows). A binding's `health` is `cannot_start`,
    with a `health_reason`, when its workflow is unpublished or invalid or
    its target was deleted. `locked` counts matching triggers hidden because
    the plan lacks their kind's feature; `counts` is the workspace's listable
    triggers per kind, ignoring filters. Null fields are omitted.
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
    return _TriggerPage(
        items=[_triggers_result(_TriggerSummary, item) for item in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
        locked=[_triggers_result(_LockedTriggersResult, item) for item in page.locked],
        counts=[
            _triggers_result(_TriggerKindCountResult, item) for item in page.counts
        ],
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_trigger(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
) -> _TriggerResult:
    """Get one trigger with its config and full bindings (IDs, agent instructions, health, timestamps).

    Requires `trigger:read` and the kind's read scope, as `list_triggers`
    does. `config` is described there. A binding's `health` is `ok` or
    `cannot_start`, the latter with a `health_reason`. Null fields are omitted.
    """
    async with _triggers_service(workspace_id, "get trigger", "trigger:read") as svc:
        trigger = await svc.get_trigger(_coerce_uuid_arg(trigger_id, "trigger_id"))
        return _triggers_result(_TriggerResult, trigger)


@mcp.tool(annotations=_READ_ONLY)
async def list_trigger_runs(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
    status: Annotated[
        list[WorkflowExecutionStatusLiteral] | None,
        Field(description="Only runs in any of these states."),
    ] = None,
    workflow_id: Annotated[
        MCPWorkflowUUID | None,
        Field(description="Only this workflow's runs (so no agent runs)."),
    ] = None,
    target_type: Literal["workflow", "agent"] | None = None,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_TriggerRunResult]:
    """List the workflow runs and agent sessions a trigger started, open runs first, then by close time.

    Requires `trigger:read` and the kind's read scope (`schedule:read` for
    schedules, `workflow:read` for webhooks and case triggers). Workflow runs
    also need `workflow:read` and agent runs `agent:read`; with only one,
    only that type is listed. Root runs only: child runs are left out. A
    schedule lists every run its schedule started; other kinds list runs
    started since trigger run tracking began. Open a workflow run with
    `get_workflow_execution` and `wf_exec_id`; an agent run is a turn of
    session `session_id`. Null fields are omitted.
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
        items=[_triggers_result(_TriggerRunResult, item) for item in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_trigger_stopped_events(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_TriggerStoppedEventResult]:
    """List events a trigger matched whose targets never started, newest first, to diagnose missing runs.

    Requires `trigger:read`, `workflow:read` and `agent:read`. An
    `object_storage` event, or a request to a `webhook` trigger with wait
    mode off, is retried with backoff when a target fails to start and stops
    after 8 attempts; other kinds list none. Each item has the attempt
    count, the last error (credentials redacted) and when the event arrived,
    not the event itself. An event is shared by every trigger on the same
    source whose key prefix matches, so an error can name another trigger's
    targets.
    """
    async with _triggers_service(
        workspace_id, "list trigger stopped events", "trigger:read"
    ) as svc:
        page = await TriggerRunsService(svc.session, svc.role).list_stopped_events(
            _coerce_uuid_arg(trigger_id, "trigger_id"),
            CursorPaginationParams(limit=_trigger_page_limit(limit), cursor=cursor),
        )
    return MCPPaginatedResponse(
        items=[
            _triggers_result(_TriggerStoppedEventResult, item) for item in page.items
        ],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_trigger_run_origin(
    workspace_id: uuid.UUID,
    wf_exec_id: Annotated[
        str | None,
        Field(description="A workflow execution ID. Also needs `workflow:read`."),
    ] = None,
    session_id: Annotated[
        uuid.UUID | None,
        Field(description="An agent session ID. Also needs `agent:read`."),
    ] = None,
) -> _TriggerRunOriginResult | None:
    """Find which trigger started a workflow run or an agent session; null when none did.

    Pass exactly one of `wf_exec_id` and `session_id`. Requires
    `trigger:read`, and the trigger kind's read scope to name it
    (`schedule:read` for schedules, without which the answer is null;
    `workflow:read` for webhooks and case triggers). A child run answers with
    its root run's trigger. `name` and `kind` are absent when the trigger was
    deleted or its kind is not installed; `deleted` is true only when the
    trigger no longer exists.
    """
    async with _triggers_service(
        workspace_id, "get trigger run origin", "trigger:read"
    ) as svc:
        origin = await TriggerRunsService(svc.session, svc.role).run_origin(
            wf_exec_id=wf_exec_id,
            session_id=_coerce_uuid_arg(session_id, "session_id")
            if session_id is not None
            else None,
        )
        if origin is None:
            return None
        return _triggers_result(_TriggerRunOriginResult, origin)


@mcp.tool(annotations=_ADDITIVE)
async def create_trigger(
    workspace_id: uuid.UUID,
    name: str,
    config: Annotated[TriggerConfig, WithJsonSchema(_TRIGGER_CONFIG_SCHEMA)],
    status: Annotated[
        _OnlineStatus | None,
        Field(
            description="Omit for the default: offline, except a webhook or"
            " case trigger keeps its current status."
        ),
    ] = None,
) -> _TriggerResult:
    """Create a trigger, a rule over events of one kind; then add the workflows or agents it starts with `create_trigger_binding`.

    Requires `trigger:create`. Returns the trigger as `get_trigger` does.
    - `object_storage`: fires per object created in the event source (kind
      `aws_sns` or `aws_sns_managed`) under `key_prefix`. A workflow that
      writes under the prefix it watches triggers itself. Needs the
      `object_triggers` plan feature.
    - `schedule`: creates the saved workflow's schedule, which always starts
      that workflow. Also needs `schedule:create`, `schedule:read` and
      `workflow:execute`.
    - `webhook`, `case_trigger`: makes the workflow's existing webhook or
      case trigger a trigger bound to that workflow; fails if it already is
      one. Settings and status you leave out keep their saved values, and
      the webhook URL does not change. Also needs `workflow:update` and
      `workflow:execute`. With `awaitable` on, a webhook starts its own
      workflow only and its `/wait` and `/draft` URLs work; off (not for a
      managed workflow), each request starts every online target and those
      URLs answer 409. A `case_trigger` needs the `case_addons` plan feature
      and an unmanaged workflow, and to be online an event type and a
      published workflow. Without `workflow_id` it starts only the targets
      you bind and needs `workflow:read` instead.
    - `table`: each inserted or updated row matching `filter` starts every
      target with input `{"operation": "insert" | "update", "row": {...},
      "previous": {...} | null}` (`previous` is the pre-write row on
      updates). A filter on a deleted column matches nothing until replaced.
      Also needs `table:read` and the `table_triggers` plan feature.
    Targets beyond a schedule's, webhook's or case trigger's own workflow,
    turning `awaitable` off, and a `case_trigger` without `workflow_id` need
    the `trigger_targets` plan feature.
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
        return _triggers_result(_TriggerResult, await svc.get_trigger(trigger.id))


@mcp.tool(annotations=_IDEMPOTENT)
async def update_trigger(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
    name: str | None = None,
    config: Annotated[
        TriggerConfig | None,
        WithJsonSchema(
            {
                "type": "object",
                "description": "The new config, shaped as in `create_trigger`."
                " `kind`, `workflow_id` and `table_id` cannot change.",
            }
        ),
    ] = None,
    status: _OnlineStatus | None = None,
) -> _TriggerResult:
    """Rename a trigger, replace its config, or take it online or offline.

    Requires `trigger:update`; omitted arguments keep their saved values.
    There is no delete tool: take a trigger offline instead. Returns the
    trigger as `get_trigger` does. Per kind:
    - `schedule`: written through its schedule, so any change also needs
      `schedule:update`. A config replaces every schedule setting.
    - `webhook`, `case_trigger`: written through the workflow's webhook or
      case trigger, so any change also needs `workflow:update`
      (`case_trigger` also the `case_addons` plan feature). A config sets
      only the settings it names. Turning `awaitable` off needs the
      `trigger_targets` plan feature and is refused for a managed workflow;
      turning it on needs the webhook's own workflow to be its only target.
      A case trigger with no workflow of its own needs `workflow:read`
      instead, and to go online `trigger_targets` and an event type.
    - `table`: a config replaces its operations and filter. Also needs
      `table:read` and the `table_triggers` plan feature.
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
        return _triggers_result(_TriggerResult, await svc.get_trigger(trigger_id))


@mcp.tool(annotations=_ADDITIVE)
async def create_trigger_binding(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
    target: Annotated[
        BindingTarget,
        WithJsonSchema(
            {
                "type": "object",
                "oneOf": [
                    {
                        "properties": {
                            "type": {"const": "workflow"},
                            "workflow_id": {"type": "string"},
                        },
                        "required": ["type", "workflow_id"],
                    },
                    {
                        "properties": {
                            "type": {"const": "agent"},
                            "agent_preset_id": {"type": "string", "format": "uuid"},
                            "instruction": {
                                "type": "string",
                                "maxLength": 20000,
                                "description": "What the agent should do with"
                                " each event.",
                            },
                        },
                        "required": ["type", "agent_preset_id", "instruction"],
                    },
                ],
            }
        ),
    ],
    status: _OnlineStatus = "online",
) -> _TriggerBindingResult:
    """Bind a trigger to a workflow or an agent preset, so each matching event starts it.

    Requires `trigger:update`, plus `workflow:execute` for a workflow target
    or `agent:execute` for an agent target, `case:read` on a `case_trigger`
    trigger and `table:read` on a `table` trigger. A workflow target runs its
    published definition with the event as trigger input; binding an
    unpublished workflow succeeds but returns `health: "cannot_start"` with a
    `health_reason`. An agent target starts a new session of the preset's
    current version, with the event added to the first message as data (a
    schedule gives the scheduled time and inputs, a webhook the request
    body). A trigger takes each target once. A `schedule`, `webhook` or
    `case_trigger` trigger always keeps its own workflow; other targets need
    the `trigger_targets` plan feature, and for a webhook wait mode off
    (`awaitable` false, set with `update_trigger`).
    """
    async with _triggers_service(
        workspace_id, "create trigger binding", "trigger:update"
    ) as svc:
        params = TriggerBindingCreate(target=target, status=TriggerStatus(status))
        binding = await svc.create_binding(
            _coerce_uuid_arg(trigger_id, "trigger_id"), params
        )
        return _triggers_result(_TriggerBindingResult, await svc.read_binding(binding))


@mcp.tool(annotations=_IDEMPOTENT)
async def update_trigger_binding(
    workspace_id: uuid.UUID,
    trigger_id: _TriggerIdArg,
    binding_id: Annotated[uuid.UUID, Field(description="From `get_trigger`.")],
    status: _OnlineStatus | None = None,
    instruction: Annotated[
        str | None, Field(description="New instruction; agent bindings only.")
    ] = None,
) -> _TriggerBindingResult:
    """Take a trigger binding online or offline, or change an agent binding's instruction.

    Requires `trigger:update`; omitted arguments keep their saved values.
    Turning a binding online or changing its instruction also needs
    `workflow:execute` or `agent:execute` for its target, `table:read` on a
    `table` trigger and `case:read` on a `case_trigger` trigger. There is no
    delete tool: take a binding offline instead. The target cannot change;
    add a new binding. A `schedule`, `webhook` or `case_trigger` trigger's
    own workflow binding cannot change: take the trigger offline instead.
    Their other bindings need the `trigger_targets` plan feature to go
    online or get a new instruction, but not to go offline.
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
        return _triggers_result(_TriggerBindingResult, await svc.read_binding(binding))


def _workflow_tag_result(tag: object) -> _WorkflowTagResult:
    return _WorkflowTagResult.model_validate(tag, from_attributes=True)


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_tags(
    workspace_id: uuid.UUID,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_WorkflowTagResult]:
    """List the workspace's workflow tag definitions; use `list_tags_for_workflow` for one workflow's tags."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tags = await svc.list_tags()
            page = _paginate_items(
                [_workflow_tag_result(tag) for tag in tags],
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


@mcp.tool(annotations=_ADDITIVE)
async def create_workflow_tag(
    workspace_id: uuid.UUID,
    name: str,
    color: Annotated[
        str | None, Field(description='Hex color such as `"#ff0000"`.')
    ] = None,
) -> _WorkflowTagResult:
    """Create a workflow tag definition; attach it to workflows with `add_workflow_tag`.

    Requires `tag:create`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tag = await svc.create_tag(TagCreate(name=name, color=color))
            return _workflow_tag_result(tag)
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create workflow tag", error=str(e))
        raise ToolError(f"Failed to create workflow tag: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def update_workflow_tag(
    workspace_id: uuid.UUID,
    tag_id: _WorkflowTagRefArg,
    name: str | None = None,
    color: Annotated[
        str | None, Field(description='Hex color such as `"#ff0000"`.')
    ] = None,
) -> _WorkflowTagResult:
    """Rename or recolor a workflow tag definition.

    Requires `tag:update`. Omitted arguments keep their saved values.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with TagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            updated = await svc.update_tag(
                tag,
                _build_tag_update_params(name=name, color=color),
            )
            return _workflow_tag_result(updated)
    except NoResultFound:
        raise ToolError(
            f"Workflow tag {tag_id!r} not found. Find tags with `list_workflow_tags`."
        ) from None
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update workflow tag", error=str(e))
        raise ToolError(f"Failed to update workflow tag: {e}") from None


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_workflow_tag(
    workspace_id: uuid.UUID, tag_id: _WorkflowTagRefArg
) -> MCPMessageResponse:
    """Delete a workflow tag definition, detaching it from every workflow.

    Requires `tag:delete`. Use `remove_workflow_tag` to detach it from one
    workflow only.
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
        raise ToolError(
            f"Workflow tag {tag_id!r} not found. Find tags with `list_workflow_tags`."
        ) from None
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete workflow tag", error=str(e))
        raise ToolError(f"Failed to delete workflow tag: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_tags_for_workflow(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    limit: _TriggersLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TriggersCursor = None,
) -> MCPPaginatedResponse[_WorkflowTagResult]:
    """List the tags attached to one workflow; use `list_workflow_tags` for every tag definition."""

    try:
        workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)
        async with WorkflowTagsService.with_session(role=role) as svc:
            tags = await svc.list_tags_for_workflow(workflow_id)
            page = _paginate_items(
                [_workflow_tag_result(tag) for tag in tags],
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


@mcp.tool(annotations=_IDEMPOTENT)
async def add_workflow_tag(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    tag_id: _WorkflowTagIdArg,
) -> MCPMessageResponse:
    """Attach an existing workflow tag to a workflow; create the tag first with `create_workflow_tag`.

    Requires `workflow:update`.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to add workflow tag", error=str(e))
        raise ToolError(f"Failed to add workflow tag: {e}") from None


@mcp.tool(annotations=_DESTRUCTIVE)
async def remove_workflow_tag(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID,
    tag_id: _WorkflowTagIdArg,
) -> MCPMessageResponse:
    """Detach a workflow tag from one workflow; the tag definition stays.

    Requires `workflow:update`. Re-attach with `add_workflow_tag`.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to remove workflow tag", error=str(e))
        raise ToolError(f"Failed to remove workflow tag: {e}") from None


# ---------------------------------------------------------------------------
# Case CRUD
# ---------------------------------------------------------------------------


class MCPCaseSearchItem(BaseModel):
    # Nested objects are free-form so they keep every backend field.

    id: uuid.UUID
    short_id: str
    summary: str
    status: str
    priority: str
    severity: str
    verdict: str | None = Field(default=None)
    created_at: datetime
    updated_at: datetime
    assignee: dict[str, Any] | None = Field(default=None)
    tags: list[dict[str, Any]] = Field(default_factory=list)
    dropdown_values: list[dict[str, Any]] = Field(default_factory=list)
    parent: dict[str, Any] | None = Field(default=None)
    num_sub_cases: int = Field(default=0)
    num_tasks_completed: int = Field(default=0)
    num_tasks_total: int = Field(default=0)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    durations: list[dict[str, Any]] | None = Field(default=None)
    field_values: dict[str, Any] | None = Field(default=None)
    payload: dict[str, Any] | None = Field(
        default=None, description="Arbitrary JSON stored on the case."
    )
    search_match: dict[str, Any] | None = Field(
        default=None,
        description="Keyword search only: `score`, `matched_columns`, `excerpts`.",
    )
    is_exact_match: bool = Field(default=False)
    is_outside_filters: bool = Field(default=False)


class MCPCaseSearchPage(MCPPaginatedResponse[MCPCaseSearchItem]):
    total_estimate: int | None = Field(default=None)


class MCPSavedView(BaseModel):
    # `query` holds only the criteria that are set.

    id: str
    kind: str
    name: str
    visibility: str
    owner_id: uuid.UUID | None = Field(default=None)
    query: dict[str, Any]
    order_by: str | None = Field(default=None)
    sort: str | None = Field(default=None)
    columns: list[str] | None = Field(default=None)
    can_edit: bool
    pinned: bool = Field(default=False)
    pin_position: int | None = Field(default=None)
    created_at: datetime | None = Field(default=None)
    updated_at: datetime | None = Field(default=None)


class MCPCaseView(MCPSavedView):
    layout: str | None = Field(default=None)


class MCPCaseViewList(BaseModel):
    builtins: list[MCPCaseView]
    saved: MCPPaginatedResponse[MCPCaseView]


class MCPSavedViewList(BaseModel):
    builtins: list[MCPSavedView]
    saved: MCPPaginatedResponse[MCPSavedView]


class MCPAgentSessionItem(BaseModel):
    # Nested objects are free-form so they keep every backend field.

    id: uuid.UUID
    type: str
    title: str
    preview: str
    status: str
    status_group: str
    unread: bool
    created_at: datetime
    updated_at: datetime
    source_id: uuid.UUID
    source_type: str
    workflow: dict[str, Any] | None = Field(default=None)
    trigger: dict[str, Any] | None = Field(default=None)
    created_by: dict[str, Any] | None = Field(default=None)
    metadata: dict[str, Any] | None = Field(default=None)
    channel_thread: dict[str, Any] | None = Field(default=None)


def _mcp_view_payload(
    view: CaseViewRead | AgentSessionViewRead | WorkflowRunViewRead,
) -> dict[str, Any]:
    # The typed query is dumped without nulls: an unset criterion carries nothing.
    payload = view.model_dump(mode="json", exclude={"query"})
    payload["query"] = view.query.model_dump(mode="json", exclude_none=True)
    return payload


def _mcp_case_view(view: CaseViewRead) -> MCPCaseView:
    return MCPCaseView.model_validate(_mcp_view_payload(view))


def _mcp_saved_view(view: AgentSessionViewRead | WorkflowRunViewRead) -> MCPSavedView:
    return MCPSavedView.model_validate(_mcp_view_payload(view))


def _search_views_page[S, T](
    page: CursorPaginatedResponse[S] | Page[S], convert: Callable[[S], T]
) -> MCPPaginatedResponse[T]:
    """Give every search and view listing the same page shape."""
    return MCPPaginatedResponse[T](
        items=[convert(item) for item in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


def _search_views_limit(limit: int) -> int:
    return _normalize_limit(
        limit,
        default=config.TRACECAT__LIMIT_DEFAULT,
        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
    )


def _parse_case_enum_csv[E: (CaseStatus, CasePriority, CaseSeverity)](
    value: str | None, enum_cls: type[E], param: str
) -> list[E] | None:
    """Parse a comma-separated enum filter, naming the valid values on failure."""
    if not value:
        return None
    parsed: list[E] = []
    for raw in value.split(","):
        try:
            parsed.append(enum_cls(raw.strip()))
        except ValueError:
            valid = ", ".join(member.value for member in enum_cls)
            raise ToolError(
                f"Invalid {param} {raw.strip()!r}. Pass comma-separated values "
                f"from: {valid}"
            ) from None
    return parsed


def _lean_enum(members: Collection[str]) -> WithJsonSchema:
    """Declare a StrEnum parameter by its values, without the class docstring."""
    return WithJsonSchema(
        {"enum": [str(member) for member in members], "type": "string"}
    )


_ViewLimit = Annotated[
    int,
    Field(description="Saved views per page; default 20, clamped to 1-200."),
]
_ViewCursor = Annotated[
    str | None, Field(description="`next_cursor` or `prev_cursor` of a prior page.")
]
_ViewColumns = Annotated[
    list[str] | None, Field(description="UI column IDs shown for this view.")
]


@mcp.tool(annotations=_READ_ONLY)
async def search_cases(
    workspace_id: uuid.UUID,
    limit: Annotated[
        int, Field(description="Cases per page; default 20, clamped to 1-200.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[
        str | None,
        Field(description="`next_cursor` or `prev_cursor` of a prior page."),
    ] = None,
    view_id: Annotated[
        str | None,
        Field(
            description="Run a view from `list_case_views` (UUID or built-in ID "
            "such as assigned_to_me). The view supplies the criteria: `filters` "
            "is ANDed with it and other matching arguments are rejected. "
            "`order_by`/`sort` override the view's saved order."
        ),
    ] = None,
    search_term: Annotated[
        str | None,
        Field(description="Text in summary, description, short ID, or case UUID."),
    ] = None,
    search_mode: Annotated[
        Literal["full_text", "literal"] | None,
        Field(description="full_text words/phrases or literal substring."),
    ] = None,
    search_columns: Annotated[
        list[Literal["summary", "description"]] | None,
        Field(description="Columns `search_term` reads; default both."),
    ] = None,
    short_id: Annotated[
        str | None, Field(description="Exact short ID, e.g. 42 or CASE-0042.")
    ] = None,
    status: Annotated[
        str | None,
        Field(
            description="Comma-separated: new, in_progress, on_hold, resolved, "
            "closed, unknown, other."
        ),
    ] = None,
    priority: Annotated[
        str | None,
        Field(
            description="Comma-separated: unknown, low, medium, high, critical, other."
        ),
    ] = None,
    severity: Annotated[
        str | None,
        Field(
            description="Comma-separated: unknown, informational, low, medium, "
            "high, critical, fatal, other."
        ),
    ] = None,
    order_by: Annotated[
        CaseSearchOrder | None,
        Field(
            description="relevance needs a full_text search. assignee sorts by "
            "lowercase email, tags by the first tag alphabetically; missing "
            "assignees, tags, and verdicts sort last."
        ),
    ] = None,
    sort: Literal["asc", "desc"] | None = None,
    case_id: Annotated[
        uuid.UUID | None, Field(description="Exact case, ANDed with the rest.")
    ] = None,
    filters: Annotated[
        dict[str, Any] | None,
        Field(
            description='AND/OR/NOT tree: {"field", "op", "value"} leaves under '
            '{"and": [...]}, {"or": [...]}, or {"not": {...}}. Verdict: '
            'field="verdict" with op="in" or "is_null". Tags: "in" matches any, '
            'AND of "contains" requires all, "is_null" matches untagged. '
            "Exclusions omit unset values unless ORed with is_null. Payload: "
            'field="payload.a.b.0" (dot-separated keys or array indices; keys '
            "containing dots unsupported), ops eq/ne/is_null only; JSON types "
            "are preserved and is_null matches a missing path, not JSON null."
        ),
    ] = None,
    hierarchy: Literal["all", "top_level"] = "all",
    parent_id: Annotated[
        uuid.UUID | None, Field(description="Only sub-cases of this case.")
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="Tag IDs or refs; matches any.")
    ] = None,
    exclude_tags: Annotated[
        list[str] | None,
        Field(description="Tag IDs or refs to exclude; untagged cases still match."),
    ] = None,
    dropdown: Annotated[
        list[str] | None,
        Field(description="`definition_ref:option_ref` selections; matches any."),
    ] = None,
    exclude_dropdown: Annotated[
        list[str] | None,
        Field(
            description="`definition_ref:option_ref` selections to exclude; cases "
            "without the dropdown still match."
        ),
    ] = None,
    assignee_id: Annotated[
        list[str] | None,
        Field(description='User UUIDs, "me", or "unassigned".'),
    ] = None,
    exclude_assignee_id: Annotated[
        list[str] | None,
        Field(
            description='User UUIDs, "me", or "unassigned". Unassigned cases '
            'still match unless "unassigned" is listed.'
        ),
    ] = None,
    start_time: Annotated[
        datetime | None, Field(description="Created at or after.")
    ] = None,
    end_time: Annotated[
        datetime | None, Field(description="Created at or before.")
    ] = None,
    created_time_of_day: Annotated[
        dict[str, Any] | None,
        Field(
            description='Daily local creation window [start, end), e.g. {"start": '
            '"09:00", "end": "17:00", "timezone": "America/New_York"}; start > '
            "end wraps past midnight."
        ),
    ] = None,
    updated_after: Annotated[
        datetime | None, Field(description="Updated at or after.")
    ] = None,
    updated_before: Annotated[
        datetime | None, Field(description="Updated at or before.")
    ] = None,
    created_by: Annotated[
        list[str] | None, Field(description='Creator user IDs, or "me".')
    ] = None,
    created_within: Annotated[
        dict[str, Any] | None,
        Field(
            description='Created in a window ending now, e.g. {"amount": 30, '
            '"unit": "day"}; units hour, day, week, month. Replaces '
            "start_time/end_time."
        ),
    ] = None,
    updated_within: Annotated[
        dict[str, Any] | None,
        Field(
            description="Like `created_within`, on update time. Replaces "
            "updated_after/updated_before."
        ),
    ] = None,
    include_rows: Annotated[
        bool, Field(description="Fill `rows` with linked table rows.")
    ] = False,
    field_ids: Annotated[
        list[str] | None,
        Field(description="Custom field IDs to return in `field_values`."),
    ] = None,
    include_durations: Annotated[
        bool,
        Field(description="Fill `durations`; needs the case add-ons entitlement."),
    ] = False,
    duration_definition_ids: Annotated[
        list[uuid.UUID] | None,
        Field(
            description="Compute only these duration definitions (turns "
            "`include_durations` on); omit for all."
        ),
    ] = None,
    include_payload: Annotated[
        bool, Field(description="Fill `payload` with the case's raw payload.")
    ] = False,
    include_count: Annotated[
        bool, Field(description="Return the exact match count in `total_estimate`.")
    ] = True,
    cap_broad_matches: Annotated[
        bool,
        Field(
            description="For a full_text search without `order_by` matching over "
            "10,000 cases, rank only the 10,000 newest: much faster, older "
            "matches are left out. Pass it again with each cursor and set "
            "include_count=False, since the count still reads every match."
        ),
    ] = False,
) -> MCPCaseSearchPage:
    """Search, filter, and sort a workspace's cases; use `get_case` for one
    case's description, comments, and full fields. Needs `case:read`.

    Each case has `assignee` (full user record), `tags`, `dropdown_values`,
    `parent` (set on sub-cases), and task counts. `rows`, `durations`,
    `field_values`, and `payload` are filled only when requested.
    """

    try:
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)

        parsed_status = _parse_case_enum_csv(status, CaseStatus, "status")
        parsed_priority = _parse_case_enum_csv(priority, CasePriority, "priority")
        parsed_severity = _parse_case_enum_csv(severity, CaseSeverity, "severity")

        check_scopes(role, "case:read")
        request = CaseSearchRequest.model_validate(
            {
                "limit": _search_views_limit(limit),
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
            result = await svc.query_cases(request)
        page = _search_views_page(
            result,
            lambda case: MCPCaseSearchItem.model_validate(case.model_dump(mode="json")),
        )
        return MCPCaseSearchPage(
            **page.model_dump(), total_estimate=result.total_estimate
        )
    except ToolError:
        raise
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


@mcp.tool(annotations=_READ_ONLY)
async def list_case_views(
    workspace_id: uuid.UUID,
    limit: _ViewLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
    pinned: Annotated[
        bool,
        Field(
            description="Only views you pinned, in pin order; saved and built-in "
            "pins share one order (`pin_position`)."
        ),
    ] = False,
    include_builtins: bool = True,
) -> MCPCaseViewList:
    """List the case views you can see, to run with `search_cases(view_id=...)`
    or to find a view ID to update or pin. Needs `case:read` and the case
    add-ons entitlement.

    `saved` is one page of personal and workspace-shared views; `builtins`
    holds the read-only Tracecat-defined views (assigned_to_me), unpaginated.
    A view's `query` uses the `search_cases` matching arguments.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        page_params = PageParams(limit=_search_views_limit(limit), cursor=cursor)
        async with CaseViewsService.with_session(role=role) as svc:
            saved = await svc.list_views(page_params, pinned_only=pinned)
            builtins = (
                await svc.list_builtins(pinned_only=pinned) if include_builtins else []
            )
        return MCPCaseViewList(
            builtins=[_mcp_case_view(view) for view in builtins],
            saved=_search_views_page(saved, _mcp_case_view),
        )
    except Exception as e:
        raise _case_view_tool_error(e, "list case views") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_view(
    workspace_id: uuid.UUID,
    name: str,
    query: Annotated[
        dict[str, Any] | None,
        Field(
            description="Criteria using the `search_cases` matching arguments, "
            'e.g. {"status": ["new"], "tags": ["phishing"], "created_within": '
            '{"amount": 30, "unit": "day"}}. Omit to match every case.'
        ),
    ] = None,
    visibility: Annotated[
        Annotated[CaseViewVisibility, _lean_enum(CaseViewVisibility)],
        Field(description="workspace shares it with everyone; needs `case:update`."),
    ] = CaseViewVisibility.PERSONAL,
    order_by: CaseSearchOrder | None = None,
    sort: CaseViewSort | None = None,
    columns: _ViewColumns = None,
    layout: Annotated[
        Annotated[CaseListLayout, _lean_enum(CaseListLayout)] | None,
        Field(
            description="minimal groups rows by status, columns is a flat table; "
            "omit to use each viewer's own layout."
        ),
    ] = None,
) -> MCPCaseView:
    """Save a case search as a named view, to run later with
    `search_cases(view_id=...)`. Needs `case:read` and the case add-ons
    entitlement. Returns the view with its `id`.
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
            return _mcp_case_view(await svc.create_view(params))
    except Exception as e:
        raise _case_view_tool_error(e, "create case view") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_view(
    workspace_id: uuid.UUID,
    view_id: Annotated[
        str, Field(description="Saved view UUID from `list_case_views`.")
    ],
    changes: Annotated[
        dict[str, Any],
        Field(
            description="Only the fields to change: name, visibility (personal "
            "or workspace), query (replaces the whole saved query), order_by, "
            "sort, columns, layout (minimal or columns). The last four accept "
            "null to clear them."
        ),
    ],
) -> MCPCaseView:
    """Rename, re-query, share, or unshare a saved case view you can edit
    (`can_edit`); built-in views cannot be changed. Needs `case:read`, plus
    `case:update` to share with the workspace. Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        params = CaseViewUpdate.model_validate(changes)
        async with CaseViewsService.with_session(role=role) as svc:
            return _mcp_case_view(await svc.update_view(view_id, params))
    except Exception as e:
        raise _case_view_tool_error(e, "update case view") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def pin_case_view(
    workspace_id: uuid.UUID,
    view_id: Annotated[
        str,
        Field(description="Saved view UUID or built-in ID from `list_case_views`."),
    ],
    position: Annotated[
        int | None,
        Field(
            description="Place among your pins, from 0. Omit to add it last; an "
            "already pinned view keeps its place."
        ),
    ] = None,
) -> MCPCaseView:
    """Pin a saved or built-in case view to your own sidebar, or move an
    existing pin. Needs `case:read`. Returns the view with its `pin_position`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        pin = CaseViewPinUpdate.model_validate({"position": position})
        async with CaseViewsService.with_session(role=role) as svc:
            return _mcp_case_view(await svc.pin_view(view_id, position=pin.position))
    except Exception as e:
        raise _case_view_tool_error(e, "pin case view") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def unpin_case_view(
    workspace_id: uuid.UUID,
    view_id: Annotated[
        str,
        Field(description="Saved view UUID or built-in ID from `list_case_views`."),
    ],
) -> MCPMessageResponse:
    """Remove a case view from your own sidebar; the view itself is kept and
    can be pinned again with `pin_case_view`. Needs `case:read`.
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
    return PageParams(limit=_search_views_limit(limit), cursor=cursor)


@mcp.tool(annotations=_READ_ONLY)
async def search_agent_sessions(
    workspace_id: uuid.UUID,
    limit: Annotated[
        int, Field(description="Sessions per page; default 20, clamped to 1-200.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
    search: Annotated[
        str | None, Field(description="Case-insensitive text in session titles.")
    ] = None,
    status: Annotated[
        list[Annotated[AgentSessionStatusGroup, _lean_enum(AgentSessionStatusGroup)]]
        | None,
        Field(description="Matches items' `status_group`."),
    ] = None,
    entity_type: Annotated[
        Annotated[AgentSessionEntity, _lean_enum(AgentSessionEntity)] | None,
        Field(
            description="What the session is attached to; copilot is workspace chat."
        ),
    ] = None,
    created_by: Annotated[
        uuid.UUID | None, Field(description="Creator's user ID.")
    ] = None,
    participating: Annotated[
        bool,
        Field(
            description="Only your chats: workspace chats you created, and workspace chats or channel sessions you sent a message in."
        ),
    ] = False,
    agent_preset_id: uuid.UUID | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    updated_after: datetime | None = None,
    updated_before: datetime | None = None,
    case_id: Annotated[
        uuid.UUID | None, Field(description="Only sessions attached to this case.")
    ] = None,
    order_by: Annotated[
        Literal["created_at", "updated_at"] | None,
        Field(description="Default created_at."),
    ] = None,
    sort: Annotated[
        Literal["asc", "desc"] | None, Field(description="Default desc.")
    ] = None,
) -> MCPPaginatedResponse[MCPAgentSessionItem]:
    """Search the workspace's agent sessions as the Sessions page lists them,
    to find a session ID or sessions waiting on approval. Needs `agent:read`.
    Time bounds are inclusive.

    `metadata` holds `entity_type`, `entity_id`, `pending_count`, `approvals`
    (`id`, `tool_name`, `status`), `temporal_status`, and `last_error`.
    `workflow` is the run behind a workflow session. `trigger` is set on
    trigger-started agent_preset sessions when you have `trigger:read`; its
    `id`, `name`, and `kind` are null if you cannot read that trigger.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with get_async_session_context_manager() as session:
            result = await AgentSessionSearchService(session, role).list_items(
                limit=_search_views_limit(limit),
                cursor=cursor,
                reverse=False,
                order_by=order_by,
                sort=sort,
                search=(search.strip() or None) if search else None,
                case_id=case_id,
                statuses=set(status) if status else None,
                entity_type=entity_type,
                created_by=created_by,
                participating=participating,
                agent_preset_id=agent_preset_id,
                created_after=created_after,
                updated_after=updated_after,
                created_before=created_before,
                updated_before=updated_before,
            )
        return _search_views_page(
            result,
            lambda item: MCPAgentSessionItem.model_validate(
                item.model_dump(mode="json")
            ),
        )
    except ScopeDeniedError as e:
        raise ToolError(
            f"Missing required scope: {', '.join(e.required_scopes)}"
        ) from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to search agent sessions", error=str(e))
        raise ToolError(
            "Failed to search agent sessions; retry, or narrow the filters"
        ) from None


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_session_views(
    workspace_id: uuid.UUID,
    limit: _ViewLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
    pinned: Annotated[
        bool, Field(description="Only views you pinned, in pin order.")
    ] = False,
) -> MCPSavedViewList:
    """List the Sessions page views you can see, to find a view ID or the
    filters a view stands for. Needs `agent:read`.

    `builtins` holds the read-only approval_required view and needs no
    entitlement. `saved` is one page of personal and workspace-shared views;
    it is empty without the custom views entitlement. To run a view, pass its
    `query` fields to `search_agent_sessions`.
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
        return MCPSavedViewList(
            builtins=[_mcp_saved_view(view) for view in builtins],
            saved=_search_views_page(saved, _mcp_saved_view),
        )
    except Exception as e:
        raise _saved_view_tool_error(e, "list agent session views") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_agent_session_view(
    workspace_id: uuid.UUID,
    name: str,
    query: Annotated[
        dict[str, Any] | None,
        Field(
            description="Filters: search, status (list), entity_type, created_by "
            '(user ID or "me"), agent_preset_id, and `updated`/`created` windows '
            '({"preset": "1d"|"3d"|"1w"|"1m"} or {"start": ..., "end": ...}), '
            'e.g. {"status": ["error"], "updated": {"preset": "1w"}}. Omit to '
            "match every session."
        ),
    ] = None,
    visibility: Annotated[
        Annotated[ViewVisibility, _lean_enum(ViewVisibility)],
        Field(description="workspace shares it with everyone; needs `agent:update`."),
    ] = ViewVisibility.PERSONAL,
    order_by: AgentSessionViewOrder | None = None,
    sort: ViewSort | None = None,
    columns: _ViewColumns = None,
) -> MCPSavedView:
    """Save a filtered Sessions list as a named view. Needs `agent:read` and
    the custom views entitlement. Returns the view with its `id`.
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
            return _mcp_saved_view(await svc.create_view(params))
    except Exception as e:
        raise _saved_view_tool_error(e, "create agent session view") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_agent_session_view(
    workspace_id: uuid.UUID,
    view_id: Annotated[
        uuid.UUID, Field(description="Saved view from `list_agent_session_views`.")
    ],
    changes: Annotated[
        dict[str, Any],
        Field(
            description="Only the fields to change: name, visibility (personal "
            "or workspace), query (replaces the whole saved query), order_by, "
            "sort, columns. The last three accept null to clear them."
        ),
    ],
) -> MCPSavedView:
    """Rename, re-query, share, or unshare a saved session view you can edit
    (`can_edit`); built-in views cannot be changed. Needs `agent:read` and the
    custom views entitlement, plus `agent:update` to share with the workspace.
    Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        params = ViewUpdate[
            AgentSessionViewQuery, AgentSessionViewOrder
        ].model_validate(changes)
        async with AgentSessionViewsService.with_session(role=role) as svc:
            return _mcp_saved_view(await svc.update_view(view_id, params))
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


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_peer_groups(
    workspace_id: uuid.UUID,
    limit: Annotated[
        int, Field(description="Groups per page; default 20, clamped to 1-200.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
) -> MCPPaginatedResponse[AgentPeerGroupRead]:
    """List the workspace's agent peer groups, newest first, to find a group
    ID. Needs `agent:read`.

    A peer group lets its root agent sessions find and message each other.
    Within a rolling hour, `max_turns` caps the peer messages the group
    delivers and `max_hops` refuses a reply chain once its hop count reaches
    it.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            page = await svc.list_groups(
                PageParams(limit=_search_views_limit(limit), cursor=cursor)
            )
            return _search_views_page(page, AgentPeerGroupRead.model_validate)
    except Exception as e:
        raise _peer_group_tool_error(e, "list agent peer groups") from None


@mcp.tool(annotations=_ADDITIVE)
async def create_agent_peer_group(
    workspace_id: uuid.UUID,
    name: Annotated[str, Field(description="Unique in the workspace.")],
    description: str | None = None,
    max_hops: Annotated[
        int,
        Field(
            description="2-50. A message whose reply-chain hop count reaches "
            "this within an hour is refused."
        ),
    ] = DEFAULT_PEER_MAX_HOPS,
    max_turns: Annotated[
        int,
        Field(description="1-1000. Most peer messages delivered within an hour."),
    ] = DEFAULT_PEER_MAX_TURNS,
) -> AgentPeerGroupRead:
    """Create an empty agent peer group; then add sessions with
    `add_agent_peer_group_member` so they can list and message each other.
    Needs `agent:create`. Returns the group with its `id`.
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


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_peer_group_members(
    workspace_id: uuid.UUID,
    group_id: Annotated[uuid.UUID, Field(description="From `list_agent_peer_groups`.")],
    limit: Annotated[
        int, Field(description="Members per page; default 20, clamped to 1-200.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
) -> MCPPaginatedResponse[AgentPeerGroupMemberRead]:
    """List the agent sessions in a peer group, oldest member first. Needs
    `agent:read`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            page = await svc.list_members(
                group_id,
                PageParams(limit=_search_views_limit(limit), cursor=cursor),
            )
        return _search_views_page(page, lambda member: member)
    except Exception as e:
        raise _peer_group_tool_error(e, "list agent peer group members") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def add_agent_peer_group_member(
    workspace_id: uuid.UUID,
    group_id: Annotated[uuid.UUID, Field(description="From `list_agent_peer_groups`.")],
    session_id: Annotated[
        uuid.UUID, Field(description="From `search_agent_sessions`.")
    ],
) -> AgentPeerGroupMemberRead:
    """Add a root agent session you can act on to a peer group you own; its
    next turn gets the peer messaging tools. Needs `agent:execute`.

    A session is in at most one group and subagent sessions cannot join.
    Adding a session to its own group again is a no-op.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:execute")
        async with AgentPeerGroupService.with_session(role=role) as svc:
            return await svc.add_member(group_id, session_id)
    except Exception as e:
        raise _peer_group_tool_error(e, "add agent peer group member") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def remove_agent_peer_group_member(
    workspace_id: uuid.UUID,
    group_id: Annotated[uuid.UUID, Field(description="From `list_agent_peer_groups`.")],
    session_id: Annotated[
        uuid.UUID, Field(description="From `list_agent_peer_group_members`.")
    ],
) -> MCPMessageResponse:
    """Remove an agent session from a peer group; the session is kept but can
    no longer exchange messages with the group. Needs `agent:execute`.

    The group's owner can remove any member and a session's owner can take
    their own session out. Undo with `add_agent_peer_group_member`.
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


@mcp.tool(annotations=_READ_ONLY)
async def list_workflow_run_views(
    workspace_id: uuid.UUID,
    limit: _ViewLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _ViewCursor = None,
    pinned: Annotated[
        bool, Field(description="Only views you pinned, in pin order.")
    ] = False,
) -> MCPPaginatedResponse[MCPSavedView]:
    """List the saved Runs page views you can see (personal and
    workspace-shared), to find a view ID or the filters a view stands for.
    Needs `workflow:read` and the custom views entitlement. There are no
    built-in run views.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        async with WorkflowRunViewsService.with_session(role=role) as svc:
            page = await svc.list_views(
                _view_page_params(limit, cursor), pinned_only=pinned
            )
        return _search_views_page(page, _mcp_saved_view)
    except Exception as e:
        raise _saved_view_tool_error(e, "list workflow run views") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_workflow_run_view(
    workspace_id: uuid.UUID,
    name: str,
    query: Annotated[
        dict[str, Any] | None,
        Field(
            description="Filters: search, relation (all, root, child), status "
            "(list), status_mode (include or exclude), trigger (list), user_id "
            '(user ID or "me"), `start_time`/`close_time` windows ({"start": '
            '..., "end": ...}), duration_gte_seconds, duration_lte_seconds, '
            'e.g. {"status": ["FAILED", "TIMED_OUT"], "trigger": ["webhook"]}. '
            "Omit to match every run."
        ),
    ] = None,
    visibility: Annotated[
        Annotated[ViewVisibility, _lean_enum(ViewVisibility)],
        Field(
            description="workspace shares it with everyone; needs `workflow:update`."
        ),
    ] = ViewVisibility.PERSONAL,
    order_by: WorkflowRunViewOrder | None = None,
    sort: ViewSort | None = None,
    columns: _ViewColumns = None,
) -> MCPSavedView:
    """Save a filtered Runs list as a named view. Needs `workflow:read` and
    the custom views entitlement. Returns the view with its `id`.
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
            return _mcp_saved_view(await svc.create_view(params))
    except Exception as e:
        raise _saved_view_tool_error(e, "create workflow run view") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_workflow_run_view(
    workspace_id: uuid.UUID,
    view_id: Annotated[
        uuid.UUID, Field(description="Saved view from `list_workflow_run_views`.")
    ],
    changes: Annotated[
        dict[str, Any],
        Field(
            description="Only the fields to change: name, visibility (personal "
            "or workspace), query (replaces the whole saved query), order_by, "
            "sort, columns. The last three accept null to clear them."
        ),
    ],
) -> MCPSavedView:
    """Rename, re-query, share, or unshare a saved run view you can edit
    (`can_edit`). Needs `workflow:read` and the custom views entitlement, plus
    `workflow:update` to share with the workspace. Returns the updated view.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workflow:read")
        params = ViewUpdate[WorkflowRunViewQuery, WorkflowRunViewOrder].model_validate(
            changes
        )
        async with WorkflowRunViewsService.with_session(role=role) as svc:
            return _mcp_saved_view(await svc.update_view(view_id, params))
    except Exception as e:
        raise _saved_view_tool_error(e, "update workflow run view") from e


# Lean response models for the case, comment, task and event tools below.
# They carry no docstrings: a model docstring is repeated as a schema
# description in the `tools/list` payload of every tool that returns it.

_CaseStatusArg = Literal[
    "unknown", "new", "in_progress", "on_hold", "resolved", "closed", "other"
]
_CasePriorityArg = Literal["unknown", "low", "medium", "high", "critical", "other"]
_CaseSeverityArg = Literal[
    "unknown", "informational", "low", "medium", "high", "critical", "fatal", "other"
]
_CaseVerdictArg = Literal[
    "unknown",
    "false_positive",
    "true_positive",
    "disregard",
    "suspicious",
    "benign",
    "test",
]
_CaseTaskStatusArg = Literal["todo", "in_progress", "completed", "blocked"]
_CASE_ASSIGNEE_DESCRIPTION = (
    "User UUID, e.g. an `assignee.id` or a `users[].id` from list_case_events."
)
_CASE_RESPONSE_ACTION_DESCRIPTION = "Ref or ID from list_response_actions."


class MCPCaseUser(BaseModel):
    id: uuid.UUID
    email: str
    first_name: str | None = Field(default=None)
    last_name: str | None = Field(default=None)
    role: str
    is_active: bool = Field(default=True)


class MCPCaseRef(BaseModel):
    id: uuid.UUID
    short_id: str
    summary: str


class MCPCaseHypothesisCreated(BaseModel):
    id: uuid.UUID
    triage_queued: bool


class MCPCaseField(BaseModel):
    name: str
    type: str
    value: Any = Field(default=None)


class MCPCaseTag(BaseModel):
    id: uuid.UUID
    ref: str
    name: str


class MCPCaseDropdownValue(BaseModel):
    definition_id: uuid.UUID
    definition_ref: str
    definition_name: str
    option_id: uuid.UUID | None = Field(default=None)
    option_ref: str | None = Field(default=None)
    option_label: str | None = Field(default=None)


class MCPCaseDetail(BaseModel):
    id: uuid.UUID
    short_id: str
    created_at: datetime
    updated_at: datetime
    summary: str
    description: str | None = Field(default=None)
    status: str
    priority: str
    severity: str
    verdict: str | None = Field(default=None)
    assignee: MCPCaseUser | None = Field(default=None)
    payload: dict[str, Any] | None = Field(
        default=None, description="Arbitrary JSON stored on the case."
    )
    fields: list[MCPCaseField] = Field(default_factory=list)
    tags: list[MCPCaseTag] = Field(default_factory=list)
    dropdown_values: list[MCPCaseDropdownValue] = Field(default_factory=list)
    parent: MCPCaseRef | None = Field(default=None)
    num_sub_cases: int = Field(default=0)


class MCPCaseDropdownSelection(BaseModel):
    definition_id: uuid.UUID | None = Field(default=None)
    definition_ref: str | None = Field(default=None)
    option_id: uuid.UUID | None = Field(default=None)
    option_ref: str | None = Field(default=None)


class MCPCaseBatchItem(BaseModel):
    case_id: uuid.UUID
    success: bool
    error: str | None = Field(default=None)


class MCPCaseBatchResult(BaseModel):
    results: list[MCPCaseBatchItem]
    succeeded: int
    failed: int


class MCPCaseCommentRun(BaseModel):
    workflow_id: uuid.UUID | None = Field(default=None)
    title: str
    alias: str | None = Field(default=None)
    action_name: str | None = Field(default=None)
    wf_exec_id: str | None = Field(default=None)
    status: Literal["running", "succeeded", "failed"]


class MCPCaseCommentAgent(BaseModel):
    invocation_id: uuid.UUID
    preset_name: str
    preset_slug: str
    session_id: uuid.UUID | None = Field(default=None)


class MCPCaseCommentReply(BaseModel):
    id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    content: str
    parent_id: uuid.UUID | None = Field(default=None)
    user: MCPCaseUser | None = Field(default=None)
    workflow: MCPCaseCommentRun | None = Field(default=None)
    agent: MCPCaseCommentAgent | None = Field(default=None)
    last_edited_at: datetime | None = Field(default=None)
    deleted_at: datetime | None = Field(default=None)
    is_deleted: bool = Field(default=False)
    # Free-form on purpose: a mention nests an agent invocation, and typing it
    # here would repeat that schema for every comment and reply.
    mentions: list[dict[str, Any]] = Field(default_factory=list)


class MCPCaseComment(MCPCaseCommentReply):
    replies: Annotated[
        list[MCPCaseCommentReply] | None,
        WithJsonSchema(
            {
                "type": ["array", "null"],
                "items": {"type": "object"},
                "description": "Threaded only: replies, each shaped like a comment.",
            }
        ),
    ] = Field(default=None)
    reply_count: int | None = Field(default=None)
    last_activity_at: datetime | None = Field(default=None)


class MCPCaseCommentCreated(BaseModel):
    message: str
    id: uuid.UUID
    execution_id: str | None = Field(default=None)


class MCPCaseTask(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    title: str
    description: str | None = Field(default=None)
    priority: str
    status: str
    assignee: MCPCaseUser | None = Field(default=None)
    workflow_id: WorkflowIDShort | None = Field(default=None)
    response_action_id: uuid.UUID | None = Field(default=None)
    action_name: str | None = Field(default=None)
    default_trigger_values: dict[str, Any] | None = Field(default=None)


class MCPCaseEvent(BaseModel):
    # The 42 event variants declare ~75,000 characters of schema, so only the
    # envelope is typed; each event keeps its type-specific fields as extras.
    model_config = ConfigDict(extra="allow")

    type: CaseEventType
    created_at: datetime
    actor: dict[str, Any]


class MCPCaseEvents(BaseModel):
    events: list[MCPCaseEvent]
    users: list[MCPCaseUser]


class MCPCaseState(BaseModel):
    case_id: uuid.UUID
    as_of: datetime
    deleted: bool
    created_at: datetime | None = Field(default=None)
    deleted_at: datetime | None = Field(default=None)
    # Free-form on purpose: the backend model's enums and truncation stubs
    # declare ~4,000 characters of schema. The tool description lists the keys.
    case: dict[str, Any]
    applied_change_ids: list[uuid.UUID]


def _case_tool_error(e: Exception, action: str) -> ToolError:
    """Turn a case service failure into an error the caller can act on."""
    match e:
        case ToolError():
            return e
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            EntitlementRequired()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | TracecatConflictError()
            | TracecatAuthorizationError()
            | PaginationError()
            | NoResultFound()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error=str(e))
            return ToolError(f"Failed to {action}: {e}")


def _service_tool_error(e: Exception, action: str) -> ToolError:
    """Turn any service failure into an error the caller can act on."""
    return _case_tool_error(e, action)


def _case_not_found(case_id: uuid.UUID) -> ToolError:
    return ToolError(f"Case {case_id} not found. Pass a case `id` from search_cases.")


def _case_comment_not_found(case_id: uuid.UUID, comment_id: uuid.UUID) -> ToolError:
    return ToolError(
        f"Comment {comment_id} not found on case {case_id}. Get comment IDs "
        "from list_case_comments."
    )


def _enum_text(value: Any) -> str:
    """Read a status-like value as its string, whether an enum or plain text."""
    return value.value if hasattr(value, "value") else str(value)


def _case_user_payload(user: Any) -> MCPCaseUser | None:
    return MCPCaseUser.model_validate(user, from_attributes=True) if user else None


def _case_task_payload(task: CaseTask) -> MCPCaseTask:
    return MCPCaseTask(
        id=task.id,
        case_id=task.case_id,
        created_at=task.created_at,
        updated_at=task.updated_at,
        title=task.title,
        description=task.description,
        priority=_enum_text(task.priority),
        status=_enum_text(task.status),
        assignee=_case_user_payload(task.assignee),
        workflow_id=WorkflowUUID.new(task.workflow_id).short()
        if task.workflow_id
        else None,
        response_action_id=task.response_action_id,
        action_name=task.response_action.action_name if task.response_action else None,
        default_trigger_values=task.default_trigger_values,
    )


def _case_comment_reply_payload(comment: CaseCommentRead) -> MCPCaseCommentReply:
    return MCPCaseCommentReply.model_validate(comment.model_dump(mode="json"))


def _case_comment_payload(
    comment: CaseCommentRead, thread: CaseCommentThreadRead | None = None
) -> MCPCaseComment:
    payload = MCPCaseComment.model_validate(comment.model_dump(mode="json"))
    if thread is not None:
        payload.replies = [_case_comment_reply_payload(r) for r in thread.replies]
        payload.reply_count = thread.reply_count
        payload.last_activity_at = thread.last_activity_at
    return payload


def _case_event_payload(event: CaseEventRead) -> MCPCaseEvent:
    """Serialize an event, leaving unset keys out of its actor blocks."""
    data = event.model_dump(mode="json")
    for key in ("actor", "overridden_by"):
        if isinstance(block := data.get(key), dict):
            data[key] = {k: v for k, v in block.items() if v is not None}
    return MCPCaseEvent.model_validate(data)


def _case_batch_payload(result: CaseBatchResponse) -> MCPCaseBatchResult:
    return MCPCaseBatchResult.model_validate(result, from_attributes=True)


def _case_update_params(
    *,
    summary: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    severity: str | None = None,
    verdict: str | None = None,
    assignee_id: uuid.UUID | None = None,
    fields: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    dropdown_values: list[MCPCaseDropdownSelection] | None = None,
) -> CaseUpdate:
    """Build a case update from the arguments a tool call passed."""
    # Untyped on purpose: only the arguments passed are forwarded, so
    # CaseUpdate's unset fields stay unset.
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
        update_kwargs["verdict"] = None if verdict == "none" else CaseVerdict(verdict)
    if assignee_id is not None:
        update_kwargs["assignee_id"] = assignee_id
    if fields is not None:
        update_kwargs["fields"] = fields
    if payload is not None:
        update_kwargs["payload"] = payload
    if dropdown_values is not None:
        update_kwargs["dropdown_values"] = _case_dropdown_inputs(dropdown_values)
    return CaseUpdate(**update_kwargs)


def _validate_case_batch_ids(case_ids: list[uuid.UUID]) -> None:
    if not 1 <= len(case_ids) <= 1000:
        raise ToolError("case_ids must contain between 1 and 1000 case IDs")


@mcp.tool(annotations=_READ_ONLY)
async def get_case(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID,
        Field(description="Case UUID (`id` from search_cases), not the short ID."),
    ],
) -> MCPCaseDetail:
    """Get one case in full: description, payload, custom field values, tags,
    dropdown values and parent. Use search_cases to find cases.

    Needs `case:read`. `fields` holds each custom field's `name`, `type` and
    `value`; list_case_fields has the definitions. `dropdown_values` is empty without the case
    add-ons entitlement. Comments, tasks, tags and history have their own
    tools (list_case_comments, list_case_tasks, list_case_events).
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise _case_not_found(case_id)
            fields: list[CaseFieldRead] = await svc.fields.read_fields(case)
            dropdown_values: list[CaseDropdownValueRead] = []
            dropdown_service = CaseDropdownValuesService(session=svc.session, role=role)
            if await dropdown_service.has_entitlement(Entitlement.CASE_ADDONS):
                dropdown_values = await dropdown_service.list_values_for_case(case_id)
            hierarchy = (await svc.hierarchy.get_hierarchy([case])).get(case.id)
            parent = hierarchy.parent if hierarchy else None
            return MCPCaseDetail(
                id=case.id,
                short_id=case.short_id,
                created_at=case.created_at,
                updated_at=case.updated_at,
                summary=case.summary,
                description=case.description,
                status=_enum_text(case.status),
                priority=_enum_text(case.priority),
                severity=_enum_text(case.severity),
                verdict=_enum_text(case.verdict) if case.verdict is not None else None,
                assignee=_case_user_payload(case.assignee),
                payload=case.payload,
                fields=[
                    MCPCaseField(name=f.name, type=_enum_text(f.type), value=f.value)
                    for f in fields
                ],
                tags=[
                    MCPCaseTag.model_validate(tag, from_attributes=True)
                    for tag in case.tags
                ],
                dropdown_values=[
                    MCPCaseDropdownValue.model_validate(value, from_attributes=True)
                    for value in dropdown_values
                ],
                parent=MCPCaseRef.model_validate(parent, from_attributes=True)
                if parent
                else None,
                num_sub_cases=hierarchy.num_sub_cases if hierarchy else 0,
            )
    except Exception as e:
        raise _case_tool_error(e, "get case") from e


# No output schema: a full triage read is over the per-tool size budget.
@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def get_case_triage(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID,
        Field(description="Case UUID (`id` from search_cases), not the short ID."),
    ],
) -> CaseTriageRead | None:
    """Get a case's triage: status, verdict, `needs_review`, probability,
    summary, hypotheses and the run's tool calls. Requires `case:read`.

    Null when the case was never queued. Each hypothesis cites the calls
    that support or refute it, with the stored query or input. `tool_calls`
    lists every call in order; get_case_triage_tool_call returns one call's
    raw arguments and result.

    `needs_review` records what the run decided and stays true after a
    review; `human_decided_by` and `human_decided_at` say who first decided
    the case and when, and are null until a person has.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTriageService.with_session(role=role) as svc:
            return await svc.get_triage(case_id)
    except Exception as e:
        raise _case_tool_error(e, "get case triage") from e


# No output schema: it keeps the tools list within its size budget.
@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def get_case_triage_tool_call(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID,
        Field(description="Case UUID (`id` from search_cases), not the short ID."),
    ],
    tool_call_id: Annotated[
        uuid.UUID, Field(description="Tool call `id` from get_case_triage.")
    ],
) -> ToolCallDetailRead:
    """Get one tool call of a case's triage with its stored arguments and
    result, both capped. Requires `case:read`."""
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTriageService.with_session(role=role) as svc:
            return await svc.get_tool_call(case_id, tool_call_id)
    except Exception as e:
        raise _case_tool_error(e, "get case triage tool call") from e


@mcp.tool(annotations=_ADDITIVE)
async def add_case_hypothesis(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID,
        Field(description="Case UUID (`id` from search_cases), not the short ID."),
    ],
    title: Annotated[str, Field(min_length=1, max_length=255)],
    kind: Annotated[HypothesisKind, Field(description="`malicious` or `benign`.")],
    statement: Annotated[
        str, Field(max_length=5000, description="The hypothesis in your own words.")
    ] = "",
    mitre_tactic: MitreTactic | None = None,
    mitre_technique: Annotated[
        str | None, Field(description="Parent technique ID such as `T1059`.")
    ] = None,
) -> MCPCaseHypothesisCreated:
    """Add an analyst hypothesis to a case and queue a triage run that must
    answer it. Requires `case:update`.

    The run's final answer marks it supported, refuted or inconclusive; read
    it back with get_case_triage. `triage_queued` is false when the workspace
    has no triage agent or you lack `agent:execute`; the hypothesis is saved
    either way and answered by the case's next run.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        params = HypothesisCreate.model_validate(
            {
                "title": title,
                "statement": statement,
                "kind": kind,
                "mitre_tactic": mitre_tactic,
                "mitre_technique": mitre_technique,
            }
        )
        async with CaseTriageService.with_session(role=role) as svc:
            created = await svc.create_hypothesis(
                case_id, params, created_by=role.user_id
            )
        return MCPCaseHypothesisCreated(
            id=created.id, triage_queued=created.triage_queued
        )
    except Exception as e:
        raise _case_tool_error(e, "add case hypothesis") from e


@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def get_case_triage_settings(
    workspace_id: uuid.UUID,
) -> CaseTriageSettingsRead:
    """Get the workspace's case triage settings: the triage agent preset,
    whether a case needs a payload, whether a payload change re-runs triage,
    the auto-close rules, the prompt template (null means the default), the
    verdict cut-offs and the needs-review verdicts. Requires `workspace:read`."""
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workspace:read")
        async with CaseTriageSettingsService.with_session(role=role) as svc:
            return await svc.get_settings()
    except Exception as e:
        raise _case_tool_error(e, "get case triage settings") from e


@mcp.tool(annotations=_IDEMPOTENT, output_schema=None)
async def update_case_triage_settings(
    workspace_id: uuid.UUID,
    settings: Annotated[
        CaseTriageSettingsUpdate,
        Field(description="The settings to change; omitted fields keep their value."),
    ],
) -> CaseTriageSettingsRead:
    """Update the workspace's case triage settings. Requires
    `workspace:update`.

    Auto-close rules close a case when the triage verdict and probability
    match; `auto_close_rules` replaces the whole list.

    `prompt_template` opens a triage run and may use only the `${{ name }}`
    expressions in `prompt_expressions`; null resets it to the default.

    The agent picks malicious or benign; the cut-offs
    `malicious_min_confidence_bps` and `benign_min_confidence_bps`
    (5000-10000, default 9000) decide the saved verdict: malicious is
    `true_positive` at or above its cut-off, else `suspicious`; benign is
    `benign` at or above its cut-off, else `unknown`; no evidence is
    `unknown`. `needs_review_verdicts` (default `suspicious`, `unknown`)
    must include `unknown`, hold only those four verdicts, and none an
    auto-close rule targets. Saved verdicts are not rewritten.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workspace:update")
        async with CaseTriageSettingsService.with_session(role=role) as svc:
            return await svc.update_settings(settings)
    except Exception as e:
        raise _case_tool_error(e, "update case triage settings") from e


# No output schema: the totals repeat for the previous range and each day,
# and the tools list has a size budget.
@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def get_case_triage_eval_metrics(
    workspace_id: uuid.UUID,
    start: Annotated[
        datetime | None,
        Field(description="Only cases created at or after this time."),
    ] = None,
    end: Annotated[
        datetime | None, Field(description="Only cases created before this time.")
    ] = None,
) -> TriageEvalMetricsRead:
    """Compare the triage agent's malicious-or-benign picks with the
    analysts' final verdicts: accuracy, precision, recall, escalation,
    override and auto-close rates, Brier score, and median agent and analyst
    time to verdict. Also counts saved verdicts: confirmed, needs review and
    closed benign. Requires `case:read`.

    Ratios are basis points and null when undefined.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with TriageMetricsService.with_session(role=role) as svc:
            return await svc.get_eval_metrics(start=start, end=end)
    except Exception as e:
        raise _case_tool_error(e, "get case triage eval metrics") from e


def _knowledge_entry_identifier(knowledge_entry_id: str) -> uuid.UUID | str:
    try:
        return uuid.UUID(knowledge_entry_id)
    except ValueError:
        return knowledge_entry_id


@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def list_knowledge_entries(
    workspace_id: uuid.UUID,
    search: str | None = None,
    technique: str | None = None,
    tactic: str | None = None,
    kind: str | None = None,
    signal: str | None = None,
    level: str | None = None,
    source: str | None = None,
    status: str | None = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> KnowledgeEntryPage:
    """List the workspace's knowledge entries by slug: facts and patterns agents read as leads.

    `search` finds words in the title, body or alternatives, or an exact entity
    value. `technique` is an ATT&CK ID in `classification.attack`; a parent ID
    (`T1059`) also matches its sub-techniques. `kind`: fact|pattern, `signal`:
    expected|concerning, `source`: builtin|custom, `status`: active|archived.
    Each entry has `tactics` (derived), `expired`, `usage_count`, `last_used_at`
    and `warnings`. Requires `knowledge:read`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:read")
        async with KnowledgeService.with_session(role=role) as svc:
            return await svc.list_entries(
                page=_case_config_page_params(limit, cursor),
                search=search,
                technique=(_knowledge_technique(technique) if technique else None),
                tactic=MitreTactic(tactic) if tactic else None,
                kind=KnowledgeKind(kind) if kind else None,
                signal=KnowledgeSignal(signal) if signal else None,
                level=KnowledgeLevel(level) if level else None,
                source=KnowledgeSource(source) if source else None,
                status=KnowledgeStatus(status) if status else None,
            )
    except Exception as e:
        raise _case_tool_error(e, "list knowledge entries") from e


def _knowledge_technique(technique: str) -> str:
    return TypeAdapter(AttackTechniqueID).validate_python(technique.strip().upper())


@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def get_knowledge_entry(
    workspace_id: uuid.UUID,
    knowledge_entry_id: str,
) -> KnowledgeEntryRead:
    """Get a knowledge entry by slug or UUID. Requires `knowledge:read`."""
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:read")
        async with KnowledgeService.with_session(role=role) as svc:
            entry = await svc.get_entry(_knowledge_entry_identifier(knowledge_entry_id))
            return await svc.read_entry(entry)
    except Exception as e:
        raise _case_tool_error(e, "get knowledge entry") from e


@mcp.tool(annotations=_READ_ONLY, output_schema=None)
async def list_knowledge_entry_cases(
    workspace_id: uuid.UUID,
    knowledge_entry_id: str,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> KnowledgeEntryCasePage:
    """List the cases whose triage followed a knowledge entry, newest case first.

    Takes the entry's slug or UUID. Each case has `id`, `short_id`, `summary`
    and `created_at`. Requires `knowledge:read` and `case:read`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:read", "case:read")
        async with KnowledgeService.with_session(role=role) as svc:
            return await svc.list_entry_cases(
                _knowledge_entry_identifier(knowledge_entry_id),
                page=_case_config_page_params(limit, cursor),
            )
    except Exception as e:
        raise _case_tool_error(e, "list knowledge entry cases") from e


@mcp.tool(annotations=_ADDITIVE, output_schema=None)
async def create_knowledge_entry(
    workspace_id: uuid.UUID,
    # Validated immediately by KnowledgeEntryCreate.model_validate; kept as a
    # mapping in the MCP signature so tools/list stays within the size budget.
    entry: dict[str, Any],
) -> KnowledgeEntryRead:
    """Create a custom knowledge entry. Requires `knowledge:create`.

    `entry` keys: `slug` (`tc_` prefix reserved), `title`, `body` (Markdown),
    `kind` (fact|pattern), `signal` (expected|concerning), `entities`
    ([{type, value}]; type, after OCSF observables: hostname|ip_address|subnet|
    mac_address|user_name|email_address|url_string|file_name|hash|process_name|
    command_line|resource_uid|account_uid|group_name|http_user_agent|
    registry_key_path|fingerprint|message_uid|domain|other; matched exactly in
    canonical form, an ip_address also inside a subnet, a hostname or domain
    also under a `*.` wildcard, a resource_uid (ARN, Azure resource ID, GCP
    resource name; case-sensitive) also under a trailing-`*` prefix that names
    the account; over-broad values are rejected), `alternatives` ([str]),
    `classification` ({attack: [T1059.001], d3fend: [D3-NI], cve: [CVE-...]}),
    `log_source`, `level` (informational|low|medium|high|critical),
    `valid_until` (compared with the case's time, not now), `reference`,
    `icon` (`lucide:` or `logo:`), `icon_color` (Lucide only). The result's
    `warnings` lists prompt-injection patterns found in the text; it is saved
    either way.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:create")
        params = KnowledgeEntryCreate.model_validate(entry)
        async with KnowledgeService.with_session(role=role) as svc:
            created = await svc.create_entry(params)
            return await svc.read_entry(created)
    except Exception as e:
        raise _case_tool_error(e, "create knowledge entry") from e


@mcp.tool(annotations=_IDEMPOTENT, output_schema=None)
async def update_knowledge_entry(
    workspace_id: uuid.UUID,
    knowledge_entry_id: str,
    # Validated immediately by KnowledgeEntryUpdate.model_validate; kept as a
    # mapping in the MCP signature so tools/list stays within the size budget.
    updates: dict[str, Any],
) -> KnowledgeEntryRead:
    """Update a custom knowledge entry by slug or UUID; built-in entries are read-only. Requires `knowledge:update`.

    `updates` takes the `create_knowledge_entry` keys except `slug`, plus
    `status` (active|archived; an archived entry is never shown to an agent).
    The result's `warnings` lists prompt-injection patterns found in the text.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:update")
        parsed = KnowledgeEntryUpdate.model_validate(updates)
        async with KnowledgeService.with_session(role=role) as svc:
            updated = await svc.update_entry(
                _knowledge_entry_identifier(knowledge_entry_id), parsed
            )
            return await svc.read_entry(updated)
    except Exception as e:
        raise _case_tool_error(e, "update knowledge entry") from e


@mcp.tool(annotations=_DESTRUCTIVE, output_schema=None)
async def delete_knowledge_entry(
    workspace_id: uuid.UUID,
    knowledge_entry_id: str,
) -> MCPMessageResponse:
    """Delete a custom knowledge entry by slug or UUID; built-in entries are read-only. Requires `knowledge:delete`."""
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "knowledge:delete")
        async with KnowledgeService.with_session(role=role) as svc:
            await svc.delete_entry(_knowledge_entry_identifier(knowledge_entry_id))
            return MCPMessageResponse(
                message=f"Knowledge entry {knowledge_entry_id} deleted successfully"
            )
    except Exception as e:
        raise _case_tool_error(e, "delete knowledge entry") from e


def _case_dropdown_inputs(
    selections: list[MCPCaseDropdownSelection] | None,
) -> list[CaseDropdownValueInput] | None:
    if selections is None:
        return None
    return [
        CaseDropdownValueInput.model_validate(selection.model_dump())
        for selection in selections
    ]


_CASE_DROPDOWN_VALUES_DESCRIPTION = (
    "Dropdown selections (case add-ons entitlement). Each item names a "
    "dropdown by `definition_id` or `definition_ref` and an option by "
    "`option_id` or `option_ref`; omit both option keys to clear it. See "
    "list_case_dropdowns."
)
_CASE_FIELDS_DESCRIPTION = (
    "Custom field values by field name; names come from list_case_fields."
)


@mcp.tool(annotations=_ADDITIVE)
async def create_case(
    workspace_id: uuid.UUID,
    summary: Annotated[str, Field(description="Case title.")],
    description: str,
    status: _CaseStatusArg,
    priority: _CasePriorityArg,
    severity: _CaseSeverityArg,
    verdict: _CaseVerdictArg | None = None,
    assignee_id: Annotated[
        uuid.UUID | None, Field(description=_CASE_ASSIGNEE_DESCRIPTION)
    ] = None,
    fields: Annotated[
        dict[str, Any] | None, Field(description=_CASE_FIELDS_DESCRIPTION)
    ] = None,
    payload: Annotated[
        dict[str, Any] | None,
        Field(description="Arbitrary JSON kept with the case, such as the alert."),
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="Tag IDs or refs from list_case_tags.")
    ] = None,
    create_missing_tags: Annotated[
        bool, Field(description="Create tags in `tags` that do not exist yet.")
    ] = False,
    dropdown_values: Annotated[
        list[MCPCaseDropdownSelection] | None,
        Field(description=_CASE_DROPDOWN_VALUES_DESCRIPTION),
    ] = None,
    parent_id: Annotated[
        uuid.UUID | None,
        Field(description="Top-level case to create this one under as a sub-case."),
    ] = None,
) -> CaseCreatedResponse:
    """Create a case. Returns its `id` (used by every other case tool),
    `short_id`, and `assignee_id`.

    If `assignee_id` cannot be assigned in this workspace, the case is still
    created unassigned (`assignee_id` is null). Needs `case:create`.
    """

    try:
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:create")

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
            dropdown_values=_case_dropdown_inputs(dropdown_values),
            parent_id=parent_id,
        )

        async with CasesService.with_session(role=role) as svc:
            case = await svc.create_case(
                params, tags=tags or (), create_missing_tags=create_missing_tags
            )

            message = (
                "Case created, but couldn't be assigned"
                if assignee_id is not None and case.assignee_id is None
                else "Case created successfully"
            )
            return CaseCreatedResponse(
                message=message,
                id=case.id,
                short_id=case.short_id,
                assignee_id=case.assignee_id,
            )
    except Exception as e:
        raise _case_tool_error(e, "create case") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    summary: str | None = None,
    description: str | None = None,
    status: _CaseStatusArg | None = None,
    priority: _CasePriorityArg | None = None,
    severity: _CaseSeverityArg | None = None,
    verdict: Annotated[
        _CaseVerdictArg | Literal["none"] | None,
        Field(description='"none" clears the verdict.'),
    ] = None,
    assignee_id: Annotated[
        uuid.UUID | None, Field(description=_CASE_ASSIGNEE_DESCRIPTION)
    ] = None,
    fields: Annotated[
        dict[str, Any] | None, Field(description=_CASE_FIELDS_DESCRIPTION)
    ] = None,
    payload: Annotated[
        dict[str, Any] | None,
        Field(description="Replaces the case's whole payload object."),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description=(
                "Tag IDs or refs. Replaces every tag on the case; use "
                "add_case_tag or remove_case_tag to change one."
            )
        ),
    ] = None,
    create_missing_tags: Annotated[
        bool, Field(description="Create tags in `tags` that do not exist yet.")
    ] = False,
    dropdown_values: Annotated[
        list[MCPCaseDropdownSelection] | None,
        Field(description=_CASE_DROPDOWN_VALUES_DESCRIPTION),
    ] = None,
) -> MCPMessageResponse:
    """Update a case. Only the arguments passed change; omitted ones keep
    their value.

    Needs `case:update`. Closing or resolving a parent case also closes or
    resolves its open sub-cases unless the workspace turned that off.
    Use set_case_parent to move a case under a parent.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        _, role = await _resolve_workspace_role(workspace_id)

        params = _case_update_params(
            summary=summary,
            description=description,
            status=status,
            priority=priority,
            severity=severity,
            verdict=verdict,
            assignee_id=assignee_id,
            fields=fields,
            payload=payload,
            dropdown_values=dropdown_values,
        )

        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id, for_update=True)
            if case is None:
                raise _case_not_found(case_id)
            if tags is not None and not create_missing_tags:
                # Before any change: an unknown tag would otherwise fail after
                # the case was updated and its existing tags were removed.
                for tag in tags:
                    try:
                        await svc.tags.get_tag_by_ref_or_id(tag)
                    except NoResultFound:
                        raise ToolError(
                            f"Case tag {tag!r} not found; nothing was changed. "
                            "Use a tag from list_case_tags, or pass "
                            "create_missing_tags=true."
                        ) from None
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
    except Exception as e:
        raise _case_tool_error(e, "update case") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def set_case_parent(
    workspace_id: uuid.UUID,
    case_ids: Annotated[list[uuid.UUID], Field(description="Cases to group (1-1000).")],
    parent_id: Annotated[uuid.UUID, Field(description="Top-level parent case.")],
) -> MCPCaseBatchResult:
    """Group cases as sub-cases of a top-level parent case.

    Needs `case:update`. Sub-cases are one level deep: the parent must be a
    top-level case, and a case that has its own sub-cases cannot be grouped.
    Cases already under another parent are moved. Each case succeeds or
    fails on its own; check `results[].error`. Undo with clear_case_parent.
    """

    try:
        parsed_ids = [_coerce_uuid_arg(case_id, "case_ids") for case_id in case_ids]
        parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _validate_case_batch_ids(parsed_ids)
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            return _case_batch_payload(
                await svc.batch_set_parent(parsed_ids, parent_id)
            )
    except Exception as e:
        raise _case_tool_error(e, "set case parent") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def clear_case_parent(
    workspace_id: uuid.UUID,
    case_ids: Annotated[
        list[uuid.UUID], Field(description="Sub-cases to ungroup (1-1000).")
    ],
) -> MCPCaseBatchResult:
    """Return sub-cases to the top level by removing them from their parent.

    Needs `case:update`. Cases without a parent are left unchanged. Each
    case succeeds or fails on its own; check `results[].error`.
    """

    try:
        parsed_ids = [_coerce_uuid_arg(case_id, "case_ids") for case_id in case_ids]
        _validate_case_batch_ids(parsed_ids)
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            return _case_batch_payload(await svc.batch_clear_parent(parsed_ids))
    except Exception as e:
        raise _case_tool_error(e, "clear case parent") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_cases(
    workspace_id: uuid.UUID,
    case_ids: Annotated[
        list[uuid.UUID], Field(description="Cases to update (1-1000).")
    ],
    status: _CaseStatusArg | None = None,
    priority: _CasePriorityArg | None = None,
    severity: _CaseSeverityArg | None = None,
    verdict: Annotated[
        _CaseVerdictArg | Literal["none"] | None,
        Field(description='"none" clears the verdict.'),
    ] = None,
    assignee_id: Annotated[
        uuid.UUID | None, Field(description=_CASE_ASSIGNEE_DESCRIPTION)
    ] = None,
    fields: Annotated[
        dict[str, Any] | None, Field(description=_CASE_FIELDS_DESCRIPTION)
    ] = None,
    dropdown_values: Annotated[
        list[MCPCaseDropdownSelection] | None,
        Field(description=_CASE_DROPDOWN_VALUES_DESCRIPTION),
    ] = None,
) -> MCPCaseBatchResult:
    """Apply the same change to many cases at once, e.g. close or reassign
    every case a search returned. Use update_case for one case, its summary,
    description, payload or tags.

    Needs `case:update`. Only the arguments passed change. Each case succeeds
    or fails on its own; check `results[].error`. Closing or resolving a
    parent also closes its open sub-cases unless the workspace turned that
    off.
    """

    try:
        parsed_ids = [_coerce_uuid_arg(case_id, "case_ids") for case_id in case_ids]
        _validate_case_batch_ids(parsed_ids)
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        params = _case_update_params(
            status=status,
            priority=priority,
            severity=severity,
            verdict=verdict,
            assignee_id=assignee_id,
            fields=fields,
            dropdown_values=dropdown_values,
        )
        if not params.model_fields_set:
            raise ToolError("Pass at least one field to change")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            return _case_batch_payload(await svc.batch_update_cases(parsed_ids, params))
    except Exception as e:
        raise _case_tool_error(e, "update cases") from e


class MCPAggregateResult(BaseModel):
    # Free-form: the keys are whatever the caller grouped and aggregated by.
    groups: list[dict[str, Any]] = Field(
        description="One object per group, keyed by each group field or alias "
        "and each metric alias (default metric: `count`)."
    )
    truncated: bool = Field(description="More groups exist than `limit` returned.")


_AGG_GROUP_BY_DESCRIPTION = (
    "Up to 3 fields to split by; [] gives one total. `bucket` (hour, day, "
    "week, month) is required for date/time fields, with an optional IANA "
    "`timezone`. `alias` renames the output key."
)
_AGG_AGGS_DESCRIPTION = (
    "Up to 8 metrics; default is a row count. `field` is required except for "
    "`count`. Output key is `alias`, else `<function>_<field>` or `count`."
)
_AGG_FILTERS_DESCRIPTION = (
    'Rows to include: {"field", "op", "value"} leaves under {"and": [...]}, '
    '{"or": [...]} or {"not": {...}}. Ops: eq, ne, in, not_in, gt, gte, lt, '
    "lte, contains, starts_with, is_null (no value)."
)
_AGG_ORDER_BY_DESCRIPTION = "Output key (a group or metric alias) to sort groups by."
_AGG_MIN_COUNT_DESCRIPTION = "Drop groups with fewer rows than this."
_AGG_LIMIT_DESCRIPTION = f"Groups to return, 1-{config.TRACECAT__LIMIT_AGG_GROUPS_MAX}."


def _aggregate_request_payload(
    *,
    group_by: list[GroupBySpec],
    aggs: list[AggSpec] | None,
    filters: dict[str, Any] | None,
    min_count: int | None,
    order_by: str | None,
    sort: Literal["asc", "desc"] | None,
    limit: int,
) -> dict[str, Any]:
    """Build the body shared by the case and table aggregate requests."""
    # Untyped on purpose: unset keys are left out so the request models apply
    # their own defaults and validation.
    payload: dict[str, Any] = {
        "group_by": [group.model_dump(exclude_none=True) for group in group_by],
        "filters": filters,
        "min_count": min_count,
        "order_by": order_by,
        "sort": sort,
        "limit": limit,
    }
    if aggs:
        payload["aggs"] = [agg.model_dump(exclude_none=True) for agg in aggs]
    return payload


@mcp.tool(annotations=_READ_ONLY)
async def aggregate_cases(
    workspace_id: uuid.UUID,
    group_by: Annotated[
        list[GroupBySpec], Field(description=_AGG_GROUP_BY_DESCRIPTION)
    ],
    aggs: Annotated[
        list[AggSpec] | None, Field(description=_AGG_AGGS_DESCRIPTION)
    ] = None,
    filters: Annotated[
        dict[str, Any] | None, Field(description=_AGG_FILTERS_DESCRIPTION)
    ] = None,
    min_count: Annotated[
        int | None, Field(description=_AGG_MIN_COUNT_DESCRIPTION)
    ] = None,
    order_by: Annotated[
        str | None, Field(description=_AGG_ORDER_BY_DESCRIPTION)
    ] = None,
    sort: Literal["asc", "desc"] | None = None,
    limit: Annotated[
        int, Field(description=_AGG_LIMIT_DESCRIPTION)
    ] = config.TRACECAT__LIMIT_AGG_GROUPS_DEFAULT,
) -> MCPAggregateResult:
    """Count and summarize cases by group in one query, e.g. open cases per
    severity or cases created per day. Use search_cases to read the cases.

    Needs `case:read`. Group and filter fields: `status`, `priority`,
    `severity`, `verdict`, `assignee_id`, `created_at`, `updated_at`, `tags`
    (a case counts once per tag), custom fields as `fields.<name>` and
    dropdowns as `dropdowns.<ref>` (case add-ons). Filters also take
    `summary`, `description` and `case_number`. Enum values are lowercase.
    Missing values form a null group. Metrics (sum, mean, median, min, max,
    count_distinct) take numeric or date fields; sum, mean and median are
    unavailable when grouping by tags.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        request = CaseAggregateRequest.model_validate(
            _aggregate_request_payload(
                group_by=group_by,
                aggs=aggs,
                filters=filters,
                min_count=min_count,
                order_by=order_by,
                sort=sort,
                limit=limit,
            )
        )
        async with CasesService.with_session(role=role) as svc:
            result = await svc.aggregate_cases(request)
        return MCPAggregateResult.model_validate(result.model_dump(mode="json"))
    except Exception as e:
        raise _case_tool_error(e, "aggregate cases") from e


class MCPWorkspaceAssignee(BaseModel):
    user_id: uuid.UUID
    email: str
    first_name: str | None = Field(default=None)
    last_name: str | None = Field(default=None)


class MCPWorkspaceMember(BaseModel):
    user_id: uuid.UUID
    email: str
    first_name: str | None = Field(default=None)
    last_name: str | None = Field(default=None)
    role_name: str
    via_group: bool = Field(description="Role comes from a group, not a direct grant.")
    mfa_enabled: bool | None = Field(
        default=None,
        description=(
            "Whether the member has a security key enrolled; null unless you can "
            "manage workspace members."
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_workspace_members(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(description="Case-insensitive substring of the name or email."),
    ] = None,
) -> list[MCPWorkspaceMember]:
    """List the people in a workspace with their role, all in one response.

    Use a member's `user_id` to mention them in a case comment, or to filter
    cases and runs by person. For case and task `assignee_id` (which also
    includes org owners and admins without a workspace role), use
    `list_workspace_assignees`. Requires `workspace:member:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workspace:member:read")
        async with get_async_session_context_manager() as session:
            members = await MembershipService(
                session, role=role
            ).list_workspace_members(workspace_id)
        needle = search.strip().lower() if search else ""
        return [
            MCPWorkspaceMember(
                user_id=member.user_id,
                email=member.email,
                first_name=member.first_name,
                last_name=member.last_name,
                role_name=member.role_name,
                via_group=member.via_group,
                mfa_enabled=member.mfa_enabled,
            )
            for member in members
            if not needle
            or needle
            in f"{member.first_name or ''} {member.last_name or ''} {member.email}".lower()
        ]
    except Exception as e:
        raise _case_tool_error(e, "list workspace members") from e


@mcp.tool(annotations=_READ_ONLY)
async def list_workspace_assignees(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(description="Case-insensitive substring of the name or email."),
    ] = None,
    limit: Annotated[
        int,
        Field(description="Assignees per page; default 20, clamped to 1-200."),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[
        str | None,
        Field(description="`next_cursor` or `prev_cursor` of a prior page."),
    ] = None,
) -> MCPPaginatedResponse[MCPWorkspaceAssignee]:
    """Page through active users assignable to cases and tasks in a workspace.

    Includes workspace members plus organization owners and admins of the
    workspace's organization (even without a direct workspace role). Use a
    returned `user_id` as `assignee_id` on cases and tasks or when filtering
    cases by assignee. Requires `workspace:member:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "workspace:member:read")
        page_params = PageParams(limit=_search_views_limit(limit), cursor=cursor)
        async with get_async_session_context_manager() as session:
            page = await MembershipService(session, role=role).list_workspace_assignees(
                workspace_id, page_params, search=search
            )
        return _search_views_page(
            page,
            lambda assignee: MCPWorkspaceAssignee(
                user_id=assignee.user_id,
                email=assignee.email,
                first_name=assignee.first_name,
                last_name=assignee.last_name,
            ),
        )
    except Exception as e:
        raise _case_tool_error(e, "list workspace assignees") from e


# ---------------------------------------------------------------------------
# Case Comments
# ---------------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def list_case_comments(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    threaded: Annotated[
        bool,
        Field(
            description=(
                "Return only root comments, each with its `replies`, "
                "`reply_count` and `last_activity_at`."
            )
        ),
    ] = False,
) -> list[MCPCaseComment]:
    """List every comment on a case, oldest first: a flat list where replies
    carry `parent_id`, or root comments with nested replies when `threaded`.

    Needs `case:read`. `workflow` is the response action a comment ran and
    its `status`; `agent` marks a reply an agent wrote; each of `mentions`
    has `target_type`, `target_id`, `label` and, for an agent mention, the
    `invocation` it started (`status`, `session_id`, `error`).
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise _case_not_found(case_id)
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            if threaded:
                threads = await comments_svc.list_comment_threads(case)
                return [_case_comment_payload(t.comment, t) for t in threads]
            comments = await comments_svc.list_comments(case)
            return [_case_comment_payload(c) for c in comments]
    except Exception as e:
        raise _case_tool_error(e, "list case comments") from e


@mcp.tool(annotations=_EXECUTES)
async def create_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    content: Annotated[
        str,
        Field(
            description=(
                "Comment text, up to 25,000 characters. May be empty when "
                "`response_action_id` is set. Mention a workspace member with "
                "`[@Name](mention://user/<user_id>)`, using a `user_id` from "
                "list_workspace_members."
            )
        ),
    ],
    parent_id: Annotated[
        uuid.UUID | None,
        Field(description="Root comment to reply to, from list_case_comments."),
    ] = None,
    response_action_id: Annotated[
        str | None,
        Field(
            description=(
                "Response action to run with this comment as its trigger. "
                + _CASE_RESPONSE_ACTION_DESCRIPTION
            )
        ),
    ] = None,
) -> MCPCaseCommentCreated:
    """Add a comment or a reply to a case, optionally running a response
    action from it the way a `/` command does.

    Needs `case:update`. Replies are one level deep and need the case
    add-ons entitlement. Running a response action also needs
    `workflow:execute` and case add-ons; the result's `execution_id` is its
    run, readable with get_workflow_execution. Mentioning an agent preset in
    `content` can start that agent. Mentioning workspace members notifies
    them in their inbox and adds one `user_mentioned` case event, which case
    triggers can start on; editing a comment later notifies nobody. Returns
    the new comment's `id`.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        if parent_id is not None:
            parent_id = _coerce_uuid_arg(parent_id, "parent_id")
        _, role = await _resolve_workspace_role(workspace_id)
        params = CaseCommentCreate(
            content=content,
            parent_id=parent_id,
            response_action_id=response_action_id,
        )
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise _case_not_found(case_id)
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comment = await comments_svc.create_comment(case, params)
            return MCPCaseCommentCreated(
                message="Comment created successfully",
                id=comment.id,
                execution_id=comment.workflow_wf_exec_id,
            )
    except Exception as e:
        raise _case_tool_error(e, "create case comment") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    comment_id: Annotated[uuid.UUID, Field(description="From list_case_comments.")],
    content: Annotated[str, Field(description="New text, 1 to 25,000 characters.")],
) -> MCPMessageResponse:
    """Replace the text of a comment you wrote.

    Needs `case:update`. Only the comment's author can edit it; deleted
    comments and comments that ran a response action cannot be edited.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        comment_id = _coerce_uuid_arg(comment_id, "comment_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        params = CaseCommentUpdate(content=content)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise _case_not_found(case_id)
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comment = await comments_svc.get_comment_in_case(case.id, comment_id)
            if comment is None:
                raise _case_comment_not_found(case_id, comment_id)
            await comments_svc.update_comment(comment, params)
            return MCPMessageResponse(
                message=f"Comment {comment_id} updated successfully"
            )
    except Exception as e:
        raise _case_tool_error(e, "update case comment") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_case_comment(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    comment_id: Annotated[uuid.UUID, Field(description="From list_case_comments.")],
) -> MCPMessageResponse:
    """Delete a comment from a case. It cannot be restored through MCP.

    Needs `case:delete`, which lets the caller delete anyone's comment. The
    comment is hidden from the thread, kept in the database, and recorded as
    a case event.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        comment_id = _coerce_uuid_arg(comment_id, "comment_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CasesService.with_session(role=role) as svc:
            case = await svc.get_case(case_id)
            if case is None:
                raise _case_not_found(case_id)
            comments_svc = CaseCommentsService(session=svc.session, role=role)
            comment = await comments_svc.get_comment_in_case(case.id, comment_id)
            if comment is None:
                raise _case_comment_not_found(case_id, comment_id)
            await comments_svc.delete_comment(comment)
            return MCPMessageResponse(
                message=f"Comment {comment_id} deleted successfully"
            )
    except Exception as e:
        raise _case_tool_error(e, "delete case comment") from e


# ---------------------------------------------------------------------------
# Case Tasks
# ---------------------------------------------------------------------------

_CASE_TASK_WORKFLOW_DESCRIPTION = (
    "Must be a response action. `response_action_id` takes precedence."
)
_CASE_TASK_TRIGGER_VALUES_DESCRIPTION = (
    "Default run inputs. Needs `workflow_id` or `response_action_id`."
)
_CASE_TASK_WRONG_CASE = (
    "Task not found in the specified case. Get task IDs from list_case_tasks; "
    "each task carries its `case_id`."
)


@mcp.tool(annotations=_READ_ONLY)
async def list_case_tasks(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
) -> list[MCPCaseTask]:
    """List every task on a case, with full detail.

    Needs `case:read`. `response_action_id` (or `workflow_id`) and
    `action_name` say what run_case_task would run.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTasksService.with_session(role=role) as svc:
            tasks = await svc.list_tasks(case_id)
            return [_case_task_payload(task) for task in tasks]
    except Exception as e:
        raise _case_tool_error(e, "list case tasks") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_case_task(
    workspace_id: uuid.UUID,
    task_id: Annotated[uuid.UUID, Field(description="From list_case_tasks.")],
) -> MCPCaseTask:
    """Get one case task by ID, in the same shape list_case_tasks returns.

    Needs `case:read`. Use it to re-read a task, for example its status
    after run_case_task.
    """

    try:
        task_id = _coerce_uuid_arg(task_id, "task_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseTasksService.with_session(role=role) as svc:
            task = await svc.get_task(task_id)
            return _case_task_payload(task)
    except Exception as e:
        raise _case_tool_error(e, "get case task") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_task(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    title: Annotated[str, Field(description="1-255 characters.")],
    description: Annotated[
        str | None, Field(description="Max 1,000 characters.")
    ] = None,
    priority: _CasePriorityArg = "unknown",
    status: _CaseTaskStatusArg = "todo",
    assignee_id: Annotated[
        uuid.UUID | None, Field(description=_CASE_ASSIGNEE_DESCRIPTION)
    ] = None,
    workflow_id: Annotated[
        MCPWorkflowUUID | None, Field(description=_CASE_TASK_WORKFLOW_DESCRIPTION)
    ] = None,
    default_trigger_values: Annotated[
        dict[str, Any] | None,
        Field(description=_CASE_TASK_TRIGGER_VALUES_DESCRIPTION),
    ] = None,
    response_action_id: Annotated[
        str | None,
        Field(
            description=(
                "Response action (workflow, registry action or agent) the "
                "task runs. " + _CASE_RESPONSE_ACTION_DESCRIPTION
            )
        ),
    ] = None,
) -> MCPCaseTask:
    """Add a task to a case, optionally attached to a response action that
    run_case_task can run. Returns the task, including its `id`.

    Needs `case:create`. Only response actions can be attached; register one
    with create_response_action first.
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
            return _case_task_payload(task)
    except Exception as e:
        raise _case_tool_error(e, "create case task") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_task(
    workspace_id: uuid.UUID,
    case_id: Annotated[uuid.UUID, Field(description="The task's `case_id`.")],
    task_id: Annotated[uuid.UUID, Field(description="From list_case_tasks.")],
    title: Annotated[str | None, Field(description="1-255 characters.")] = None,
    description: Annotated[
        str | None, Field(description="Max 1,000 characters.")
    ] = None,
    priority: _CasePriorityArg | None = None,
    status: _CaseTaskStatusArg | None = None,
    assignee_id: Annotated[
        uuid.UUID | None, Field(description=_CASE_ASSIGNEE_DESCRIPTION)
    ] = None,
    workflow_id: Annotated[
        MCPWorkflowUUID | None, Field(description=_CASE_TASK_WORKFLOW_DESCRIPTION)
    ] = None,
    default_trigger_values: Annotated[
        dict[str, Any] | None,
        Field(description=_CASE_TASK_TRIGGER_VALUES_DESCRIPTION),
    ] = None,
    response_action_id: Annotated[
        str | None,
        Field(
            description=(
                "Response action the task runs. " + _CASE_RESPONSE_ACTION_DESCRIPTION
            )
        ),
    ] = None,
) -> MCPCaseTask:
    """Update a case task, for example to mark it completed. Only the
    arguments passed change. Returns the updated task.

    Needs `case:update`.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        task_id = _coerce_uuid_arg(task_id, "task_id")
        if assignee_id is not None:
            assignee_id = _coerce_uuid_arg(assignee_id, "assignee_id")
        if workflow_id is not None:
            workflow_id = WorkflowUUID.new(workflow_id)
        _, role = await _resolve_workspace_role(workspace_id)

        # Untyped on purpose: only the arguments passed are forwarded, so
        # CaseTaskUpdate's unset fields stay unset.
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
                raise ToolError(_CASE_TASK_WRONG_CASE)
            task = await svc.update_task(task_id, params)
            return _case_task_payload(task)
    except Exception as e:
        raise _case_tool_error(e, "update case task") from e


@mcp.tool(annotations=_EXECUTES)
async def run_case_task(
    workspace_id: uuid.UUID,
    case_id: Annotated[uuid.UUID, Field(description="The task's `case_id`.")],
    task_id: Annotated[uuid.UUID, Field(description="From list_case_tasks.")],
    inputs: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Trigger inputs. They override the task's "
                "`default_trigger_values`, which override the response "
                "action's own arguments."
            )
        ),
    ] = None,
) -> CaseTaskRunStartedResponse:
    """Run the response action or workflow attached to a case task, and
    return once the run has started.

    The task needs a `response_action_id` or `workflow_id` (set one with
    update_case_task). A workflow runs its latest published version with the
    merged inputs plus `case_id` and `task_id`, validated against its trigger
    schema. Both paths need `case:read` and `workflow:execute`. Follow the run
    with get_workflow_execution and the returned `execution_id`.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        task_id = _coerce_uuid_arg(task_id, "task_id")
        ws_id, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read", "workflow:execute")
        # Fetch the task and validate it belongs to the case
        async with CaseTasksService.with_session(role=role) as svc:
            task = await svc.get_task(task_id)
            if task.case_id != case_id:
                raise ToolError(_CASE_TASK_WRONG_CASE)
            if (
                response_action := task.response_action
            ) and response_action.workflow_id is None:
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
        response_workflow_id = WorkflowUUID.new(response["wf_id"])
        return CaseTaskRunStartedResponse(
            workflow_id=response_workflow_id,
            execution_id=response["wf_exec_id"],
            message=response["message"],
            task_id=task_id,
        )
    except BaseException as e:
        if isinstance(e, BaseExceptionGroup):
            msg = "; ".join(str(exc) for exc in e.exceptions)
        elif isinstance(e, Exception):
            raise _case_tool_error(e, "run case task") from e
        else:
            msg = str(e)
        logger.error("Failed to run case task", error=msg)
        raise ToolError(f"Failed to run case task: {msg}") from None


# ---------------------------------------------------------------------------
# Case Events (read-only)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def list_case_events(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID, Field(description="Case UUID. Deleted cases work too.")
    ],
) -> MCPCaseEvents:
    """List a case's full audit trail, newest first: every recorded change
    (status, fields, tags, comments, tasks, response runs) and who made it.
    Use get_case for current values and get_case_state_at for a past state.

    Needs `case:read`. Each event has a `type`, an `actor` and type-specific
    keys holding both sides of the change, usually `old` and `new`:
    `case_created` and `case_deleted` have a `snapshot`, `payload_changed` a
    JSON Patch `patch`, `task_updated` a list of `changes`, and
    `description_changed` a `version_id` instead of the text. Comment text
    is not in events. Response runs, checks and reverts record a dispatch
    and an outcome, naming the response action and execution. An oversized
    value reads as `{"truncated": true, "sha256": ..., "bytes": ...}`.

    `actor` has `actor_type` (user, agent, service_account, system; unknown
    on older events), `via` (workflow or mcp; absent when direct), and when
    known `actor_id`, `actor_name`, `on_behalf_of_user_id`, `wf_id`,
    `wf_title`, `wf_exec_id`, `agent_preset_id`, `agent_preset_version_id`
    and `tool_call_id`. `overridden_by` is the same block for the person
    whose direct change replaced a value an agent or workflow set; that
    person's event has `is_override` true (see list_overrides). `users`
    resolves the user IDs events refer to.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
        async with CaseEventsService.with_session(role=role) as svc:
            result: CaseEventsWithUsers = await svc.list_events_with_users(case_id)
        return MCPCaseEvents(
            events=[_case_event_payload(event) for event in result.events],
            users=[
                MCPCaseUser.model_validate(user, from_attributes=True)
                for user in result.users
            ],
        )
    except TracecatNotFoundError as e:
        raise _case_not_found(case_id) from e
    except Exception as e:
        raise _case_tool_error(e, "list case events") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_case_state_at(
    workspace_id: uuid.UUID,
    case_id: Annotated[
        uuid.UUID, Field(description="Case UUID. Deleted cases work too.")
    ],
    at: Annotated[
        datetime | None,
        Field(
            description=(
                "ISO 8601 moment; a time without a zone is UTC. Defaults to now."
            )
        ),
    ] = None,
) -> MCPCaseState:
    """Rebuild a case as it was at a past moment, from the snapshot taken
    when it was created plus every change recorded up to `at`. Use get_case
    for the current case.

    Needs `case:read`. `case` holds `id`, `case_number`, `summary`,
    `description`, `status`, `priority`, `severity`, `verdict`,
    `assignee_id`, `parent_id`, `case_type_version_id`, `payload`, `fields`
    (by field name), `tags` (each `id` and `ref`) and `dropdowns` (by
    definition ID, each `ref` and `option_id`). Comments, tasks and
    attachments are not part of the state. A field renamed since keeps its
    old name. An oversized summary, description or payload reads as
    `{"truncated": true, "sha256": ..., "bytes": ...}`. A case deleted by
    `at` has `deleted` true and its last state. `applied_change_ids` lists
    the changes used, oldest first.

    Fails when the case was created after `at`, or when its history cannot
    be rebuilt: it predates change recording, or its snapshot was too large
    to store.
    """

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseStateService.with_session(role=role) as svc:
            state: CaseStateRead = await svc.state_at(case_id, at)
        return MCPCaseState(
            case_id=state.case_id,
            as_of=state.as_of,
            deleted=state.deleted,
            created_at=state.created_at,
            deleted_at=state.deleted_at,
            case=state.case.model_dump(mode="json"),
            applied_change_ids=state.applied_change_ids,
        )
    except Exception as e:
        raise _case_tool_error(e, "rebuild case state") from e


# ---------------------------------------------------------------------------
# Case configuration
# ---------------------------------------------------------------------------


def _drop_null_branches(schema: dict[str, Any]) -> None:
    for name, prop in schema.get("properties", {}).items():
        branches = prop.get("anyOf")
        if branches is None or {"type": "null"} not in branches:
            continue
        kept = [branch for branch in branches if branch != {"type": "null"}]
        prop.pop("default", None)
        if len(kept) == 1:
            del prop["anyOf"]
            schema["properties"][name] = prop | kept[0]
        else:
            prop["anyOf"] = kept


def _is_null(value: object) -> bool:
    return value is None


class _CaseConfigModel(BaseModel):
    """Lean MCP model for the case configuration tools.

    Optional fields are declared with ``exclude_if=_is_null``: a null is left
    out of the result, so the schema declares the field without a null branch.
    """

    model_config = ConfigDict(json_schema_extra=_drop_null_branches)


class _CaseFieldDefinition(_CaseConfigModel):
    name: str
    display_name: str
    type: str
    description: str
    nullable: bool
    default: str | None = Field(default=None, exclude_if=_is_null)
    reserved: bool
    options: list[str] | None = Field(default=None, exclude_if=_is_null)
    kind: str | None = Field(default=None, exclude_if=_is_null)
    required_on_closure: bool = Field(default=False)
    position: int | None = Field(default=None, exclude_if=_is_null)


def _case_config_payload[T: BaseModel](model: type[T], source: BaseModel) -> T:
    """Narrow a backend read model to the lean model a tool declares."""
    return model.model_validate(source.model_dump(mode="json"))


def _case_config_page[T: BaseModel](
    model: type[T], page: Page[Any]
) -> MCPPaginatedResponse[T]:
    return MCPPaginatedResponse[T](
        items=[_case_config_payload(model, item) for item in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


def _case_config_page_params(limit: int, cursor: str | None) -> PageParams:
    return PageParams(
        limit=_normalize_limit(
            limit,
            default=config.TRACECAT__LIMIT_DEFAULT,
            max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
        ),
        cursor=cursor,
    )


# ---------------------------------------------------------------------------
# Response actions
# ---------------------------------------------------------------------------


class _DefendTechnique(_CaseConfigModel):
    id: str
    name: str | None = Field(default=None, exclude_if=_is_null)
    tactic: str | None = Field(default=None, exclude_if=_is_null)
    parent_id: str | None = Field(default=None, exclude_if=_is_null)
    url: str | None = Field(default=None, exclude_if=_is_null)


class _ResponseActionClassification(_CaseConfigModel):
    defend: list[_DefendTechnique] = Field(default_factory=list)


class _ResponseActionCall(_CaseConfigModel):
    workflow_id: str | None = Field(default=None, exclude_if=_is_null)
    workflow_alias: str | None = Field(default=None, exclude_if=_is_null)
    workflow_title: str | None = Field(default=None, exclude_if=_is_null)
    action_name: str | None = Field(default=None, exclude_if=_is_null)
    agent: str | None = Field(default=None, exclude_if=_is_null)
    agent_preset_id: uuid.UUID | None = Field(default=None, exclude_if=_is_null)
    agent_name: str | None = Field(default=None, exclude_if=_is_null)
    prompt: str | None = Field(default=None, exclude_if=_is_null)
    args: dict[str, Any] | None = Field(default=None, exclude_if=_is_null)


class _ResponseActionSummary(_CaseConfigModel):
    id: uuid.UUID
    ref: str
    kind: Literal["workflow", "action", "agent"]
    title: str
    description: str | None = Field(default=None, exclude_if=_is_null)
    revertible: bool


class _ResponseAction(_ResponseActionSummary):
    workflow_id: str | None = Field(default=None, exclude_if=_is_null)
    workflow_alias: str | None = Field(default=None, exclude_if=_is_null)
    workflow_published: bool | None = Field(default=None, exclude_if=_is_null)
    action_name: str | None = Field(default=None, exclude_if=_is_null)
    action_type: str | None = Field(default=None, exclude_if=_is_null)
    action_group: str | None = Field(default=None, exclude_if=_is_null)
    available: bool = Field(
        default=True,
        description="False when the action left the registry or the agent was deleted.",
    )
    agent: str | None = Field(default=None, exclude_if=_is_null)
    agent_preset_id: uuid.UUID | None = Field(default=None, exclude_if=_is_null)
    agent_name: str | None = Field(default=None, exclude_if=_is_null)
    prompt: str | None = Field(default=None, exclude_if=_is_null)
    args: dict[str, Any] | None = Field(default=None, exclude_if=_is_null)
    icon: str | None = Field(default=None, exclude_if=_is_null)
    icon_color: str | None = Field(default=None, exclude_if=_is_null)
    classification: _ResponseActionClassification
    revert: _ResponseActionCall | None = Field(default=None, exclude_if=_is_null)
    check: _ResponseActionCall | None = Field(default=None, exclude_if=_is_null)
    task_count: int = Field(description="Case tasks that use it.")
    created_at: datetime
    updated_at: datetime


class _ResponseActionCallInput(_CaseConfigModel):
    """Lean MCP shape of ``ResponseActionCall``, which validates it."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str | None = Field(default=None, exclude_if=_is_null)
    action_name: str | None = Field(default=None, exclude_if=_is_null)
    agent: str | None = Field(default=None, exclude_if=_is_null)
    prompt: str | None = Field(default=None, exclude_if=_is_null)
    args: dict[str, Any] | None = Field(default=None, exclude_if=_is_null)


class _ResponseActionClassificationInput(_CaseConfigModel):
    model_config = ConfigDict(extra="forbid")

    defend: list[str] | None = Field(default=None, exclude_if=_is_null)


def _response_action_call(
    call: _ResponseActionCallInput | None,
) -> ResponseActionCall | None:
    if call is None:
        return None
    return ResponseActionCall.model_validate(call.model_dump(exclude_unset=True))


def _response_action_classification(
    classification: _ResponseActionClassificationInput | None,
) -> ResponseActionClassification | None:
    if classification is None:
        return None
    return ResponseActionClassification.model_validate(
        classification.model_dump(exclude_unset=True)
    )


def _response_action_tool_error(e: Exception, action: str) -> ToolError:
    match e:
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            TracecatNotFoundError()
            | TracecatValidationError()
            | TracecatConflictError()
            | PaginationError()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error_type=type(e).__name__)
            return ToolError(f"Failed to {action}: {e}")


_RESPONSE_ACTION_ID_DESCRIPTION = "Ref or ID from `list_response_actions`."
_RESPONSE_ACTION_ARGS_DESCRIPTION = (
    "An action's arguments, or the base of a workflow's trigger payload."
)
_RESPONSE_ACTION_ICON_DESCRIPTION = (
    "Custom icon, workflows only: `lucide:<icon name>` or `logo:<icon key>` "
    "such as `logo:tools.slack`."
)
_RESPONSE_ACTION_ICON_COLOR_DESCRIPTION = (
    "Hex color such as `#ef4444`, for a `lucide:` icon."
)
_RESPONSE_ACTION_CLASSIFICATION_DESCRIPTION = (
    'Security framework IDs, one list per framework, such as `{"defend": '
    '["D3-NI"]}`. Find D3FEND IDs with `list_defend_techniques`.'
)
_RESPONSE_ACTION_REF_DESCRIPTION = (
    "Slug that case tasks and other tools name it by, such as "
    "`isolate_host`: lowercase letters, digits and underscores, starting "
    "with a letter."
)
_RESPONSE_ACTION_CALL_DESCRIPTION = (
    "Exactly one of `workflow_id` or `action_name`, plus `args`; or `agent` "
    "plus `prompt`."
)
_RESPONSE_ACTION_AGENT_DESCRIPTION = "Agent preset slug from `list_agent_presets`."


@mcp.tool(annotations=_READ_ONLY)
async def list_response_actions(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(
            description="Text matched against ref, title, workflow alias and "
            "action name."
        ),
    ] = None,
    kind: Literal["workflow", "action", "agent"] | None = None,
    defend_technique: Annotated[
        str | None,
        Field(
            description="MITRE D3FEND technique ID such as `D3-NI`; also "
            "matches the techniques below it in the D3FEND tree."
        ),
    ] = None,
    defend_tactic: DefendTactic | None = None,
    revertible: Annotated[
        bool | None,
        Field(description="True: only those with a revert. False: only those without."),
    ] = None,
    sort_by: Literal["name", "created_at", "updated_at"] = "name",
    descending: bool = False,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[_ResponseAction]:
    """List response actions, in full: the workflows, registry actions and
    agents that case tasks and comment slash commands may run.

    Each has exactly one of `workflow_id`, `action_name` or `agent` (an agent
    preset's slug, with its `prompt`), and default `args`. `revert` and
    `check` are what undoes or checks a run, or null. Requires `case:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with ResponseActionsService.with_session(role=role) as svc:
            page = await svc.list_response_actions(
                page=_case_config_page_params(limit, cursor),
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
            return _case_config_page(_ResponseAction, page)
    except ToolError:
        raise
    except Exception as e:
        raise _response_action_tool_error(e, "list response actions") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_response_action(
    workspace_id: uuid.UUID,
    workflow_id: MCPWorkflowUUID | None = None,
    action_name: Annotated[
        str | None,
        Field(
            description="Registry action (UDF or template) such as "
            "`tools.slack.post_message`."
        ),
    ] = None,
    args: Annotated[
        dict[str, Any] | None, Field(description=_RESPONSE_ACTION_ARGS_DESCRIPTION)
    ] = None,
    icon: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_ICON_DESCRIPTION)
    ] = None,
    icon_color: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_ICON_COLOR_DESCRIPTION)
    ] = None,
    title: Annotated[
        str | None,
        Field(description="Defaults to the workflow's or action's title."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="Defaults to the workflow's or action's description."),
    ] = None,
    classification: Annotated[
        _ResponseActionClassificationInput | None,
        Field(description=_RESPONSE_ACTION_CLASSIFICATION_DESCRIPTION),
    ] = None,
    ref: Annotated[
        str | None,
        Field(
            description=_RESPONSE_ACTION_REF_DESCRIPTION
            + " Defaults to one built from the workflow's alias or the title."
        ),
    ] = None,
    revert: Annotated[
        _ResponseActionCallInput | None,
        Field(description="What undoes a run. " + _RESPONSE_ACTION_CALL_DESCRIPTION),
    ] = None,
    check: Annotated[
        _ResponseActionCallInput | None,
        Field(
            description="What checks a run, before it starts or after it "
            "finished. " + _RESPONSE_ACTION_CALL_DESCRIPTION
        ),
    ] = None,
    agent: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_AGENT_DESCRIPTION)
    ] = None,
    prompt: Annotated[
        str | None, Field(description="What the agent is asked to do.")
    ] = None,
) -> _ResponseActionSummary:
    """Add a workflow, registry action or agent to the workspace's response
    actions, the only things case tasks and comment slash commands can run.
    Returns a summary; `list_response_actions` returns it in full.

    Give exactly one of `workflow_id`, `action_name` or `agent`. An agent
    needs a `prompt` and takes no `args`; a run starts a session of the
    preset, returns `output` (its answer), `session_id`, `duration` and
    `usage`, and pauses while a tool call waits for approval in the session.

    `args` values and `prompt` may read the inputs given at run time as
    `${{ TRIGGER.<field> }}`. In `revert` and `check`, `TRIGGER` is what the
    run was started with and `${{ RUN.result.<field> }}` what it returned (an
    agent's answer is `RUN.result.output`). `RUN.result` is empty in a check
    before the run, so fall back:
    `${{ RUN.result.snapshot_id || TRIGGER.snapshot_id }}`. A revert or check
    workflow without `args` starts with the run's inputs. Requires
    `workflow:update`.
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
            classification=_response_action_classification(classification),
            ref=ref,
            revert=_response_action_call(revert),
            check=_response_action_call(check),
        )
        async with ResponseActionsService.with_session(role=role) as svc:
            response_action = await svc.create_response_action(params)
            return _case_config_payload(
                _ResponseActionSummary, (await svc.to_read([response_action]))[0]
            )
    except ToolError:
        raise
    except Exception as e:
        raise _response_action_tool_error(e, "create response action") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_response_action(
    workspace_id: uuid.UUID,
    response_action_id: Annotated[
        str, Field(description=_RESPONSE_ACTION_ID_DESCRIPTION)
    ],
    args: Annotated[
        dict[str, Any] | None,
        Field(description=_RESPONSE_ACTION_ARGS_DESCRIPTION + " `{}` clears them."),
    ] = None,
    icon: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_ICON_DESCRIPTION)
    ] = None,
    icon_color: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_ICON_COLOR_DESCRIPTION)
    ] = None,
    title: str | None = None,
    description: str | None = None,
    classification: Annotated[
        _ResponseActionClassificationInput | None,
        Field(
            description=_RESPONSE_ACTION_CLASSIFICATION_DESCRIPTION
            + " Each framework given replaces its list; `[]` clears it."
        ),
    ] = None,
    ref: Annotated[
        str | None, Field(description=_RESPONSE_ACTION_REF_DESCRIPTION)
    ] = None,
    revert: Annotated[
        _ResponseActionCallInput | None,
        Field(
            description="Replaces what undoes a run. "
            + _RESPONSE_ACTION_CALL_DESCRIPTION
        ),
    ] = None,
    check: Annotated[
        _ResponseActionCallInput | None,
        Field(
            description="Replaces what checks a run. "
            + _RESPONSE_ACTION_CALL_DESCRIPTION
        ),
    ] = None,
    remove_revert: Annotated[
        bool, Field(description="Not allowed with `revert`.")
    ] = False,
    remove_check: Annotated[
        bool, Field(description="Not allowed with `check`.")
    ] = False,
    agent: Annotated[
        str | None,
        Field(
            description=_RESPONSE_ACTION_AGENT_DESCRIPTION
            + " Only for one that runs an agent."
        ),
    ] = None,
    prompt: Annotated[
        str | None, Field(description="Only for one that runs an agent.")
    ] = None,
) -> _ResponseActionSummary:
    """Update a response action; omitted fields keep their value. Returns a
    summary; `list_response_actions` returns it in full.

    An empty string clears `title`, `description`, `icon` or `icon_color`
    (title and description fall back to the workflow's or action's own).
    Changing `ref` fails while a case task uses the response
    action. See `create_response_action` for the `TRIGGER` and `RUN.result`
    expressions `args`, `prompt`, `revert` and `check` may hold. Requires
    `workflow:update`.
    """

    try:
        if (remove_revert and revert is not None) or (
            remove_check and check is not None
        ):
            raise ToolError(
                "Pass either revert or remove_revert=True, and either check or "
                "remove_check=True, not both of a pair"
            )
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
                update["classification"] = _response_action_classification(
                    classification
                )
            if ref is not None:
                update["ref"] = ref
            if revert is not None or remove_revert:
                update["revert"] = _response_action_call(revert)
            if check is not None or remove_check:
                update["check"] = _response_action_call(check)
            if agent is not None:
                update["agent"] = agent
            if prompt is not None:
                update["prompt"] = prompt
            response_action = await svc.update_response_action(
                response_action_id, ResponseActionUpdate(**update)
            )
            return _case_config_payload(
                _ResponseActionSummary, (await svc.to_read([response_action]))[0]
            )
    except ToolError:
        raise
    except Exception as e:
        raise _response_action_tool_error(e, "update response action") from e


@mcp.tool(annotations=_EXECUTES)
async def check_response_action_run(
    workspace_id: uuid.UUID,
    response_action_id: Annotated[
        str,
        Field(description=_RESPONSE_ACTION_ID_DESCRIPTION + " It must have a `check`."),
    ],
    inputs: Annotated[
        dict[str, Any] | None,
        Field(
            description="Inputs the run would start with. Not allowed with "
            "`execution_id`."
        ),
    ] = None,
    case_task_id: Annotated[
        uuid.UUID | None,
        Field(
            description="Case task the run would be for: its saved inputs "
            "apply and the check is listed under it. Not allowed with "
            "`execution_id`."
        ),
    ] = None,
    execution_id: Annotated[
        str | None,
        Field(
            description="Completed run of this response action to check; not "
            "a revert or check run."
        ),
    ] = None,
) -> WorkflowRunStartedResponse:
    """Run a response action's `check` workflow, action or agent, before a
    run or after one finished.

    Without `execution_id` it checks before a run: `TRIGGER` is the inputs
    the run would start with, `RUN.result` is empty, and the run itself is not
    started. With `execution_id` it checks that run: `TRIGGER` is the inputs
    it started with and `RUN.result` what it returned. Read the finding with
    `get_workflow_execution`. A check is advisory: a later run is not bound
    to what it saw. Requires `workflow:execute`.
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
    except Exception as e:
        raise _response_action_tool_error(e, "check response action run") from e


@mcp.tool(annotations=_EXECUTES)
async def revert_response_action_run(
    workspace_id: uuid.UUID,
    execution_id: Annotated[
        str,
        Field(
            description="Run to revert, from `list_workflow_executions` or "
            "`run_case_task`; not itself a revert or check run."
        ),
    ],
) -> WorkflowRunStartedResponse:
    """Undo a completed run of a response action by running its `revert`
    workflow, action or agent.

    The response action must be `revertible` (see `list_response_actions`).
    In the revert, `TRIGGER` is what the run was started with and
    `RUN.result` what it returned; a revert workflow without args starts with
    the run's inputs. A run started from a case task is reverted on that
    task. A run can be reverted once; a failed revert can be retried.
    Requires `workflow:execute`.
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
    except Exception as e:
        raise _response_action_tool_error(e, "revert response action run") from e


@mcp.tool(annotations=_READ_ONLY)
async def list_response_action_runs(
    workspace_id: uuid.UUID,
    status: Annotated[
        list[WorkflowExecutionStatusLiteral] | None,
        Field(description="Run statuses to keep, such as `RUNNING` or `FAILED`."),
    ] = None,
    limit: Annotated[int, Field(description="1-100.")] = 20,
    cursor: Annotated[
        str | None, Field(description="`next_cursor` of the previous page.")
    ] = None,
) -> MCPPaginatedResponse[MCPExecutionSummary]:
    """List runs started from case tasks, newest first.

    These are the runs of response actions across the workspace, with their
    reverts and checks. Pass an item's `id` as `execution_id` to
    `get_workflow_execution`, or revert a completed one with
    `revert_response_action_run`.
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
        return MCPPaginatedResponse[MCPExecutionSummary](
            items=[
                MCPExecutionSummary.model_validate(
                    build_execution_summary(execution).model_dump(mode="json")
                )
                for execution in executions.items
            ],
            next_cursor=executions.next_cursor,
            prev_cursor=executions.prev_cursor,
            has_more=executions.has_more,
            has_previous=executions.has_previous,
        )
    except ToolError:
        raise
    except Exception as e:
        raise _response_action_tool_error(e, "list response action runs") from e


class _DefendCatalog(_CaseConfigModel):
    version: str
    techniques: list[_DefendTechnique]


@mcp.tool(annotations=_READ_ONLY)
async def list_defend_techniques(
    workspace_id: uuid.UUID,
    tactic: DefendTactic | None = None,
    search: Annotated[
        str | None,
        Field(description="Text matched against technique ID and name."),
    ] = None,
) -> _DefendCatalog:
    """List MITRE D3FEND techniques, in matrix order, to classify response
    actions with.

    Reads the catalog bundled with Tracecat (no network access). Use the IDs
    in `create_response_action`, `update_response_action` and the
    `list_response_actions` filters. Requires `case:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        if not has_scope(role.scopes or frozenset(), "case:read"):
            raise ToolError("Missing required scope: case:read")
        return _case_config_payload(
            _DefendCatalog, list_defend(tactic=tactic, search=search)
        )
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


def _case_config_tool_error(e: Exception, action: str) -> ToolError:
    match e:
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case (
            NoResultFound()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | TracecatConflictError()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error_type=type(e).__name__)
            return ToolError(f"Failed to {action}: {e}")


def _case_tag_not_found(tag_id: str) -> ToolError:
    return ToolError(
        f"Case tag {tag_id!r} not found. Pass an `id` or `ref` from `list_case_tags`."
    )


_CASE_TAG_ID_DESCRIPTION = "Tag `id` or `ref` from `list_case_tags`."
_CASE_TAG_IDENTIFIER_DESCRIPTION = (
    "Tag `id`, `ref` or name from `list_case_tags`; a name is matched by its slug."
)
_CASE_TAG_COLOR_DESCRIPTION = "Hex color such as `#ff0000`."


@mcp.tool(annotations=_READ_ONLY)
async def list_case_tags(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseTagRead]:
    """List the workspace's case tag definitions; use `list_tags_for_case`
    for the tags on one case."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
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
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "list case tags") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_tag(
    workspace_id: uuid.UUID,
    name: str,
    color: Annotated[str | None, Field(description=_CASE_TAG_COLOR_DESCRIPTION)] = None,
) -> CaseTagRead:
    """Create a case tag definition, to attach to cases with `add_case_tag`."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:create")
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.create_tag(TagCreate(name=name, color=color))
            return _case_tag_payload(tag)
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "create case tag") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_tag(
    workspace_id: uuid.UUID,
    tag_id: Annotated[str, Field(description=_CASE_TAG_ID_DESCRIPTION)],
    name: str | None = None,
    color: Annotated[str | None, Field(description=_CASE_TAG_COLOR_DESCRIPTION)] = None,
) -> CaseTagRead:
    """Rename or recolor a case tag definition; omitted fields keep their
    value."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            updated = await svc.update_tag(
                tag,
                _build_tag_update_params(name=name, color=color),
            )
            return _case_tag_payload(updated)
    except ToolError:
        raise
    except NoResultFound:
        raise _case_tag_not_found(tag_id) from None
    except Exception as e:
        raise _case_config_tool_error(e, "update case tag") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_case_tag(
    workspace_id: uuid.UUID,
    tag_id: Annotated[str, Field(description=_CASE_TAG_ID_DESCRIPTION)],
) -> MCPMessageResponse:
    """Delete a case tag definition, which also removes it from every case;
    use `remove_case_tag` to take it off one case."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:delete")
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.get_tag_by_ref_or_id(tag_id)
            await svc.delete_tag(tag)
            return MCPMessageResponse(message=f"Case tag {tag_id} deleted successfully")
    except ToolError:
        raise
    except NoResultFound:
        raise _case_tag_not_found(tag_id) from None
    except Exception as e:
        raise _case_config_tool_error(e, "delete case tag") from e


@mcp.tool(annotations=_READ_ONLY)
async def list_tags_for_case(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseTagRead]:
    """List the tags attached to one case."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:read")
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
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "list case tags for case") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def add_case_tag(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    tag_identifier: Annotated[str, Field(description=_CASE_TAG_IDENTIFIER_DESCRIPTION)],
) -> CaseTagRead:
    """Attach an existing case tag to a case; create it first with
    `create_case_tag` if needed. Adding a tag the case already has changes
    nothing."""

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        async with CaseTagsService.with_session(role=role) as svc:
            tag = await svc.add_case_tag(case_id, tag_identifier)
            return _case_tag_payload(tag)
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "add case tag") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def remove_case_tag(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    tag_identifier: Annotated[str, Field(description=_CASE_TAG_IDENTIFIER_DESCRIPTION)],
) -> MCPMessageResponse:
    """Take a tag off a case; the tag definition stays. Fails if the case
    does not have the tag."""

    try:
        case_id = _coerce_uuid_arg(case_id, "case_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        async with CaseTagsService.with_session(role=role) as svc:
            await svc.remove_case_tag(case_id, tag_identifier)
            return MCPMessageResponse(
                message=f"Case tag {tag_identifier} removed from case {case_id}"
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "remove case tag") from e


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


type NotificationOrgId = Annotated[
    uuid.UUID | None,
    Field(description="Needed only if you belong to several organizations."),
]
type SubscribableResourceId = Annotated[
    uuid.UUID, Field(description="ID of the case, workflow or agent preset.")
]


class MCPSubscriptionRead(MySubscriptionRead):
    """Your subscription to a resource, with the users subscribed to it."""

    subscribers: MCPPaginatedResponse[SubscriberRead]


class MCPNotificationListResponse(MCPPaginatedResponse[NotificationRead]):
    unread_count: int = Field(
        description="Unread inbox notifications in `workspace_id`, or all workspaces."
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_subscription(
    workspace_id: uuid.UUID,
    resource_type: NotificationResourceType,
    resource_id: SubscribableResourceId,
    limit: Annotated[int, Field(description="Maximum subscribers per page.")] = (
        config.TRACECAT__LIMIT_DEFAULT
    ),
    cursor: Annotated[
        str | None, Field(description="`subscribers.next_cursor` of the last page.")
    ] = None,
) -> MCPSubscriptionRead:
    """Get your subscription to a case, workflow or agent preset, and who else follows it.

    `state` is `subscribed`, `muted`, or null when you have done neither.
    `subscribers` pages through subscribed users, oldest first; muted users are
    not listed. Needs the resource type's read scope.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        resource = ResourceRef(
            resource_type=resource_type,
            resource_id=_coerce_uuid_arg(resource_id, "resource_id"),
        )
        async with NotificationSubscriptionService.with_session(role=role) as svc:
            mine = await svc.get_mine(resource)
            page = await svc.list_subscribers(
                resource, _view_page_params(limit, cursor)
            )
        return MCPSubscriptionRead(
            resource_type=mine.resource_type,
            resource_id=mine.resource_id,
            state=mine.state,
            reason=mine.reason,
            subscribers=MCPPaginatedResponse(
                items=page.items,
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            ),
        )
    except Exception as e:
        raise _notification_tool_error("get subscription", e) from None


@mcp.tool(annotations=_IDEMPOTENT)
async def set_subscription(
    workspace_id: uuid.UUID,
    resource_type: NotificationResourceType,
    resource_id: SubscribableResourceId,
    state: SubscriptionState,
) -> MySubscriptionRead:
    """Subscribe to, or mute, a case, workflow or agent preset as yourself.

    `subscribed` follows the resource. `muted` stops notifications sent to its
    subscribers and keeps automatic subscriptions from turning back on. Either
    can be changed again later. Needs the resource type's read scope.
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


@mcp.tool(annotations=_READ_ONLY)
async def list_notifications(
    org_id: NotificationOrgId = None,
    workspace_id: Annotated[
        uuid.UUID | None,
        Field(description="Only notifications from this workspace."),
    ] = None,
    status: Annotated[
        NotificationStatus,
        Field(
            description=(
                "`inbox` is read and unread, not archived; `unread` and `read` "
                "exclude archived; `all` adds archived."
            )
        ),
    ] = NotificationStatus.INBOX,
    type: Annotated[
        str | None,
        Field(
            description=(
                "Only this notification `type`, from `get_notification_preferences`."
            )
        ),
    ] = None,
    resource_type: Annotated[
        NotificationResourceType | None,
        Field(description="Only notifications about this kind of resource."),
    ] = None,
    resource_id: Annotated[
        uuid.UUID | None,
        Field(description="Only notifications about this case, workflow or preset."),
    ] = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPNotificationListResponse:
    """List your notifications across the organization's workspaces, newest first.

    Filters combine. Also returns `unread_count`, your unread inbox total for
    `workspace_id`, whatever the other filters.
    """
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationInboxService.with_session(role=role) as svc:
            page = await svc.list_notifications(
                _view_page_params(limit, cursor),
                workspace_id=workspace_id,
                status=status,
                type_key=type,
                resource_type=resource_type,
                resource_id=(
                    _coerce_uuid_arg(resource_id, "resource_id")
                    if resource_id is not None
                    else None
                ),
            )
            unread_count = await svc.unread_count(workspace_id=workspace_id)
        return MCPNotificationListResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            unread_count=unread_count,
        )
    except Exception as e:
        raise _notification_tool_error("list notifications", e) from None


@mcp.tool(annotations=_IDEMPOTENT)
async def update_notifications(
    notification_ids: Annotated[
        list[uuid.UUID] | None,
        Field(description="Notifications to change. Omit with `all_unread`."),
    ] = None,
    read: Annotated[
        bool | None, Field(description="Mark read (true) or unread (false).")
    ] = None,
    archived: Annotated[
        bool | None, Field(description="Archive (true) or restore (false).")
    ] = None,
    all_unread: Annotated[
        bool,
        Field(
            description=(
                "Mark every unread inbox notification read instead of naming "
                "them; optionally limited by `workspace_id`."
            )
        ),
    ] = False,
    workspace_id: Annotated[
        uuid.UUID | None,
        Field(description="With `all_unread`, only this workspace's notifications."),
    ] = None,
    org_id: NotificationOrgId = None,
) -> MCPMessageResponse:
    """Mark notifications read or unread, or archive or restore them.

    Every listed notification gets the given `read` and `archived` values, all
    or none. Archiving is undone with `archived=false`; nothing is deleted.
    """
    try:
        role = await _resolve_org_role(org_id)
        if all_unread:
            if notification_ids or archived is not None or read is False:
                raise ToolError(
                    "all_unread only marks notifications read: omit "
                    "notification_ids and archived, and leave read unset or true"
                )
            async with NotificationInboxService.with_session(role=role) as svc:
                count = await svc.mark_all_read(workspace_id=workspace_id)
            return MCPMessageResponse(message=f"Marked {count} notifications read")
        if workspace_id is not None:
            raise ToolError("workspace_id applies only with all_unread=true")
        params = NotificationUpdate(read=read, archived=archived)
        ids = [
            _coerce_uuid_arg(notification_id, "notification_ids")
            for notification_id in notification_ids or []
        ]
        if not ids:
            raise ToolError(
                "notification_ids is empty: pass IDs from list_notifications, "
                "or set all_unread=true"
            )
        async with NotificationInboxService.with_session(role=role) as svc:
            updated = await svc.update_notifications(ids, params)
        return MCPMessageResponse(message=f"Updated {len(updated)} notifications")
    except Exception as e:
        raise _notification_tool_error("update notifications", e) from None


@mcp.tool(annotations=_READ_ONLY)
async def get_notification_preferences(
    org_id: NotificationOrgId = None,
) -> list[NotificationPreferenceRead]:
    """List every notification type and whether you receive it."""
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationPreferencesService.with_session(role=role) as svc:
            return await svc.list_preferences()
    except Exception as e:
        raise _notification_tool_error("get notification preferences", e) from None


@mcp.tool(annotations=_IDEMPOTENT)
async def set_notification_preference(
    type_key: Annotated[
        str,
        Field(
            description=(
                "Notification `type` from `get_notification_preferences`, "
                "such as `message`."
            )
        ),
    ],
    enabled: bool,
    org_id: NotificationOrgId = None,
) -> NotificationPreferenceRead:
    """Turn one notification type on or off for yourself."""
    try:
        role = await _resolve_org_role(org_id)
        async with NotificationPreferencesService.with_session(role=role) as svc:
            return await svc.set_preference(type_key, enabled)
    except Exception as e:
        raise _notification_tool_error("set notification preference", e) from None


@mcp.tool(annotations=_ADDITIVE)
async def send_notification(
    workspace_id: uuid.UUID,
    title: Annotated[
        str, Field(description="Short inbox title, up to 255 characters.")
    ],
    body: Annotated[
        str | None, Field(description="Longer text, up to 2,000 characters.")
    ] = None,
    link: Annotated[
        str | None,
        Field(
            description=(
                "Tracecat page path under `/workspaces/` or `/organization/`, "
                "such as `/workspaces/{workspace_id}/cases/{case_id}`. Links to "
                "other sites are rejected."
            )
        ),
    ] = None,
    user_ids: Annotated[
        list[uuid.UUID] | None,
        Field(description="Workspace members to notify."),
    ] = None,
    to_workspace: Annotated[
        bool,
        Field(description="Notify every workspace member instead of `user_ids`."),
    ] = False,
) -> MCPMessageResponse:
    """Send an in-app notification to workspace members.

    Set either `user_ids` or `to_workspace`. Needs `workspace:read`; sending to
    every member also needs `notification:broadcast`. Each sender may send 30
    messages per minute in a workspace.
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


_CASE_FIELD_OPTIONS_DESCRIPTION = (
    "Allowed values, for `SELECT` and `MULTI_SELECT` only."
)


@mcp.tool(annotations=_READ_ONLY)
async def list_case_fields(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[_CaseFieldDefinition]:
    """List the workspace's case field definitions, built-in (`reserved`) and
    custom.

    `name` identifies a field in `update_case_field`, in a case's `fields`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseFieldsService.with_session(role=role) as svc:
            fields = await svc.list_field_definitions()
            page = _paginate_items(
                [_case_config_payload(_CaseFieldDefinition, field) for field in fields],
                tool_name="list_case_fields",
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
        raise _case_config_tool_error(e, "list case fields") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_field(
    workspace_id: uuid.UUID,
    name: Annotated[
        str,
        Field(
            description="Column name and field identifier: letters, digits "
            "and underscores, not starting with a digit."
        ),
    ],
    type: SqlType,
    display_name: Annotated[
        str | None, Field(description="Defaults to `name`.")
    ] = None,
    kind: Annotated[
        CaseFieldKind | None,
        Field(
            description="Create-only. `LONG_TEXT` needs type `TEXT`; `URL` "
            "needs type `JSONB`."
        ),
    ] = None,
    options: Annotated[
        list[str] | None,
        Field(description=_CASE_FIELD_OPTIONS_DESCRIPTION + " Required for them."),
    ] = None,
    position: Annotated[
        int | None,
        Field(
            description="Optional display order position (lower values appear first)."
        ),
    ] = None,
) -> MCPMessageResponse:
    """Create a custom case field for every case in the workspace. Requires
    `case:create`."""

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:create")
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
                    position=position,
                )
            )
            return MCPMessageResponse(message=f"Case field {name} created successfully")
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "create case field") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_field(
    workspace_id: uuid.UUID,
    field_id: Annotated[
        str, Field(description="Field `name` from `list_case_fields`.")
    ],
    name: Annotated[
        str | None,
        Field(description="New name."),
    ] = None,
    display_name: str | None = None,
    type: SqlType | None = None,
    options: Annotated[
        list[str] | None,
        Field(
            description=_CASE_FIELD_OPTIONS_DESCRIPTION
            + " Replaces the current list; `[]` clears it."
        ),
    ] = None,
    position: Annotated[
        int | None,
        Field(
            description="Optional display order position (lower values appear first)."
        ),
    ] = None,
    clear_position: Annotated[
        bool,
        Field(
            description="Set to `true` to clear `position` back to default table order."
        ),
    ] = False,
) -> MCPMessageResponse:
    """Rename a custom case field or change its display name, type, options
    or position; omitted fields keep their value.

    Changing `type` converts the column for every case. `kind` cannot
    be changed. Requires `case:update`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        if clear_position and position is not None:
            raise ToolError("Cannot pass both `position` and `clear_position=true`")
        options_provided = options is not None
        position_provided = clear_position or position is not None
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
                    position=None if clear_position else position,
                    position_provided=position_provided,
                ),
            )
            return MCPMessageResponse(
                message=f"Case field {field_id} updated successfully"
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "update case field") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def reorder_case_fields(
    workspace_id: uuid.UUID,
    field_ids: Annotated[
        list[str],
        Field(
            min_length=1,
            description=(
                "Ordered list of custom field `name`s from `list_case_fields`. "
                "Listed fields receive contiguous positions starting at 0; "
                "unlisted custom fields follow in their existing order."
            ),
        ),
    ],
) -> list[_CaseFieldDefinition]:
    """Set the display order of custom case fields in a workspace.

    Requires `case:update`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "case:update")
        async with CaseFieldsService.with_session(role=role) as svc:
            ordered = await svc.reorder_fields(field_ids)
            return [
                _case_config_payload(_CaseFieldDefinition, field)
                for field in ordered
                if not field.reserved
            ]
    except ToolError:
        raise
    except Exception as e:
        raise _case_config_tool_error(e, "reorder case fields") from e


# ---------------------------------------------------------------------------
# Case Durations
# ---------------------------------------------------------------------------


def _case_addon_tool_error(e: Exception, action: str) -> ToolError:
    match e:
        case ScopeDeniedError():
            return ToolError(f"Missing required scope: {', '.join(e.required_scopes)}")
        case ValidationError():
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in e.errors()
            )
            return ToolError(f"Invalid arguments. {problems}")
        case (
            EntitlementRequired()
            | TracecatNotFoundError()
            | TracecatValidationError()
            | ManagedResourceLockedError()
            | ValueError()
        ):
            return ToolError(str(e))
        case _:
            logger.error(f"Failed to {action}", error=str(e))
            return ToolError(f"Failed to {action}: {e}")


class MCPCaseDurationAnchor(BaseModel):
    """Duration boundary; the other keys depend on `kind`."""

    model_config = ConfigDict(extra="allow")

    kind: Literal["event", "change"] = Field(default="event")


class MCPCaseDurationDefinition(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = Field(default=None)
    start_anchor: MCPCaseDurationAnchor
    end_anchor: MCPCaseDurationAnchor


class MCPCaseDurationCapabilities(BaseModel):
    change_anchors: bool


# An untyped dict: the anchor's keys depend on its kind, and the backend's
# anchor union validates them before anything is written.
def _case_duration_anchor_payload(anchor: MCPCaseDurationAnchor) -> dict[str, Any]:
    return anchor.model_dump(mode="json")


def _case_duration_definition_payload(
    definition: CaseDurationDefinitionRead,
) -> MCPCaseDurationDefinition:
    return MCPCaseDurationDefinition.model_validate(definition.model_dump(mode="json"))


@mcp.tool(annotations=_READ_ONLY)
async def list_case_duration_definitions(
    workspace_id: uuid.UUID,
    limit: Annotated[
        int, Field(description=f"Page size, max {config.TRACECAT__LIMIT_CURSOR_MAX}.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[MCPCaseDurationDefinition]:
    """List the workspace's case duration definitions (a named time from a
    start anchor to an end anchor on each case), oldest first, with their
    anchors. Needs `case:read` and the case add-ons entitlement.

    Durations themselves are computed per case: use `search_cases` with
    `include_durations`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            definitions = await svc.list_definitions()
            return _paginate_items(
                [_case_duration_definition_payload(d) for d in definitions],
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
        raise _case_addon_tool_error(e, "list case duration definitions") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_case_duration_definition(
    workspace_id: uuid.UUID,
    definition_id: Annotated[
        uuid.UUID, Field(description="From `list_case_duration_definitions`.")
    ],
) -> MCPCaseDurationDefinition:
    """Get one case duration definition with its anchors. Needs `case:read`
    and the case add-ons entitlement.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return _case_duration_definition_payload(
                await svc.get_definition(definition_id)
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "get case duration definition") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_case_duration_capabilities(
    workspace_id: uuid.UUID,
) -> MCPCaseDurationCapabilities:
    """Check whether duration definitions can use change anchors
    (`kind: change`) before creating or updating one. Needs `case:read` and
    the case add-ons entitlement.

    `change_anchors` is false until the upgrade finishes moving existing
    durations, about a day after upgrading; until then, use event anchors.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            capabilities = await svc.get_capabilities()
            return MCPCaseDurationCapabilities(
                change_anchors=capabilities.change_anchors
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "get case duration capabilities") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_duration_definition(
    workspace_id: uuid.UUID,
    name: Annotated[
        str,
        Field(
            description='Unique in the workspace, e.g. "Time to first human action".'
        ),
    ],
    start_anchor: MCPCaseDurationAnchor,
    end_anchor: MCPCaseDurationAnchor,
    description: str | None = None,
) -> MCPCaseDurationDefinition:
    """Create a case duration definition: the time from a start anchor to an
    end anchor on each case, computed when cases are read. Needs
    `case:create` and the case add-ons entitlement.

    Both anchor kinds take `selection`: "first" (default) or "last" match; the
    end only counts matches at or after the start.

    Change anchor, preferred for a field changing value:
    {"kind": "change", "field": "status", "from_values": ["new"],
    "to_values": ["in_progress"], "actor": {"types": ["user"]}}
    - `field`: status, priority, severity, verdict, assignee, summary,
      description, payload or parent; field:<ref> (custom field);
      tag:<tag_id> (true when added, false when removed);
      dropdown:<definition_id> (the option ID); task:*:<attribute> (status,
      priority, assignee, workflow, title, description, response_action_id,
      default_trigger_values); attachment:*, row:* or sub_case:*.
    - `from_values`, `to_values`: non-empty lists; null in a list means no
      value. Omit to match any.
    - `actor`: `types` (user, agent, service_account, system), `via` (direct,
      workflow, mcp), `overrides_only` (a person replacing an agent's or
      workflow's value). Changes recorded before actors were tracked never
      match.
    - `ignore_creation`: skip values set when the case or task was created.
    Rejected until `get_case_duration_capabilities` reports `change_anchors`,
    and matches only cases with recorded change lines.

    Event anchor: {"kind": "event", "event_type": "case_closed"}
    - `event_type`: case_created, case_updated, case_closed, case_reopened,
      case_viewed, case_deleted, priority_changed, severity_changed,
      status_changed, verdict_changed, fields_changed, assignee_changed,
      description_changed, payload_changed, parent_changed, duration_changed,
      tag_added, tag_removed, dropdown_value_changed, attachment_created,
      attachment_deleted, table_row_linked, table_row_unlinked,
      sub_cases_added, sub_cases_removed, task_created, task_updated,
      task_deleted, task_status_changed, task_priority_changed,
      task_workflow_changed, task_assignee_changed, comment_created,
      comment_updated, comment_deleted, comment_reply_created,
      comment_reply_updated, comment_reply_deleted, user_mentioned,
      response_action_run,
      response_action_pre_check, response_action_post_check,
      response_action_revert.
    - `filters`, required for and limited to: priority_changed,
      severity_changed, status_changed {"new_values": [...]}; tag_added,
      tag_removed {"tag_refs": [...]}; fields_changed {"field_ids": [...]};
      dropdown_value_changed {"dropdown_definition_id": "...",
      "dropdown_option_ids": [...]}.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        params = CaseDurationDefinitionCreate.model_validate(
            {
                "name": name,
                "description": description,
                "start_anchor": _case_duration_anchor_payload(start_anchor),
                "end_anchor": _case_duration_anchor_payload(end_anchor),
            }
        )
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return _case_duration_definition_payload(
                await svc.create_definition(params)
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "create case duration definition") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_duration_definition(
    workspace_id: uuid.UUID,
    definition_id: Annotated[
        uuid.UUID, Field(description="From `list_case_duration_definitions`.")
    ],
    name: str | None = None,
    description: Annotated[
        str | None, Field(description="An empty string clears it.")
    ] = None,
    start_anchor: MCPCaseDurationAnchor | None = None,
    end_anchor: MCPCaseDurationAnchor | None = None,
) -> MCPCaseDurationDefinition:
    """Update a case duration definition; omitted arguments are unchanged.
    Needs `case:update` and the case add-ons entitlement.

    Anchors are written as in `create_case_duration_definition` and replace
    the stored anchor whole; sending one back exactly as it reads keeps how
    it is stored. The next read of a case's durations applies the new
    definition to the case's whole history.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        # An untyped dict: only the given keys may reach the update model,
        # whose `model_fields_set` tells the service what to change.
        updates: dict[str, Any] = {}
        if name is not None:
            updates["name"] = name
        if description is not None:
            # An empty string clears the description.
            updates["description"] = description or None
        if start_anchor is not None:
            updates["start_anchor"] = _case_duration_anchor_payload(start_anchor)
        if end_anchor is not None:
            updates["end_anchor"] = _case_duration_anchor_payload(end_anchor)
        params = CaseDurationDefinitionUpdate.model_validate(updates)
        async with CaseDurationDefinitionService.with_session(role=role) as svc:
            return _case_duration_definition_payload(
                await svc.update_definition(definition_id, params)
            )
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "update case duration definition") from e


# ---------------------------------------------------------------------------
# Case Dropdowns
# ---------------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def list_case_dropdowns(
    workspace_id: uuid.UUID,
    limit: Annotated[
        int, Field(description=f"Page size, max {config.TRACECAT__LIMIT_CURSOR_MAX}.")
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[CaseDropdownDefinitionRead]:
    """List the workspace's case dropdowns (custom single-select case
    properties) with their options, ordered by position. Use it to find the
    dropdown and option IDs or refs the other dropdown tools, `create_case`
    and `update_case` take. Needs `case:read` and the case add-ons
    entitlement.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definitions = await svc.list_definitions()
            return _paginate_items(
                [_case_dropdown_definition_payload(d) for d in definitions],
                tool_name="list_case_dropdowns",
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
        raise _case_addon_tool_error(e, "list case dropdowns") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_case_dropdown(
    workspace_id: uuid.UUID,
    name: str,
    ref: Annotated[
        str | None,
        Field(
            description="Unique slug. Defaults to the slugified name "
            '("Threat Level" -> "threat_level").'
        ),
    ] = None,
    icon_name: str | None = None,
    is_ordered: Annotated[
        bool, Field(description="Whether the option order is meaningful.")
    ] = False,
    required_on_closure: Annotated[
        bool, Field(description="Whether a case needs a value to be closed.")
    ] = False,
    position: Annotated[
        int, Field(description="Sort position among the workspace's dropdowns.")
    ] = 0,
    options: list[CaseDropdownOptionInput] | None = None,
) -> CaseDropdownDefinitionRead:
    """Create a case dropdown, optionally with its initial options. Needs
    `case:create` and the case add-ons entitlement.

    Add options later with `add_case_dropdown_option`; select one on a case
    with `set_case_dropdown_value`.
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
    except Exception as e:
        raise _case_addon_tool_error(e, "create case dropdown") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_dropdown(
    workspace_id: uuid.UUID,
    dropdown_id: Annotated[uuid.UUID, Field(description="From `list_case_dropdowns`.")],
    name: Annotated[
        str | None,
        Field(description="Renaming without `ref` regenerates the ref from it."),
    ] = None,
    ref: str | None = None,
    icon_name: Annotated[
        str | None, Field(description="An empty string clears it.")
    ] = None,
    is_ordered: bool | None = None,
    required_on_closure: bool | None = None,
    position: int | None = None,
) -> CaseDropdownDefinitionRead:
    """Update a case dropdown's own settings; omitted arguments are
    unchanged. Edit its options with the `*_case_dropdown_option` tools.
    Needs `case:update` and the case add-ons entitlement.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        _, role = await _resolve_workspace_role(workspace_id)
        # An untyped dict: only the given keys may reach the update model,
        # which the service applies with `exclude_unset`.
        update_kwargs: dict[str, Any] = {}
        if name is not None:
            update_kwargs["name"] = name
        if ref is not None:
            update_kwargs["ref"] = ref
        if icon_name is not None:
            update_kwargs["icon_name"] = icon_name or None
        if is_ordered is not None:
            update_kwargs["is_ordered"] = is_ordered
        if required_on_closure is not None:
            update_kwargs["required_on_closure"] = required_on_closure
        if position is not None:
            update_kwargs["position"] = position
        params = CaseDropdownDefinitionUpdate(**update_kwargs)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            definition = await svc.get_definition(dropdown_id)
            updated = await svc.update_definition(definition, params)
            return _case_dropdown_definition_payload(updated)
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "update case dropdown") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_case_dropdown(
    workspace_id: uuid.UUID,
    dropdown_id: Annotated[uuid.UUID, Field(description="From `list_case_dropdowns`.")],
) -> MCPMessageResponse:
    """Permanently delete a case dropdown with all its options, clearing its
    value on every case that had one. Needs `case:delete` and the case
    add-ons entitlement.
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
    except Exception as e:
        raise _case_addon_tool_error(e, "delete case dropdown") from e


@mcp.tool(annotations=_ADDITIVE)
async def add_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: Annotated[uuid.UUID, Field(description="From `list_case_dropdowns`.")],
    label: str,
    ref: Annotated[
        str | None,
        Field(
            description="Slug, unique in the dropdown. Defaults to the slugified label."
        ),
    ] = None,
    icon_name: str | None = None,
    color: str | None = None,
    position: Annotated[
        int | None, Field(description="Sort position. Defaults to the end.")
    ] = None,
) -> CaseDropdownOptionRead:
    """Add one option to an existing case dropdown. Needs `case:create` and
    the case add-ons entitlement.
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
    except Exception as e:
        raise _case_addon_tool_error(e, "add case dropdown option") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def update_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: Annotated[uuid.UUID, Field(description="From `list_case_dropdowns`.")],
    option_id: Annotated[
        uuid.UUID,
        Field(description="An option `id` of that dropdown in `list_case_dropdowns`."),
    ],
    label: str | None = None,
    ref: str | None = None,
    icon_name: Annotated[
        str | None, Field(description="An empty string clears it.")
    ] = None,
    color: Annotated[
        str | None, Field(description="An empty string clears it.")
    ] = None,
    position: int | None = None,
) -> CaseDropdownOptionRead:
    """Update one option of a case dropdown; omitted arguments are
    unchanged. Changing `label` leaves `ref` as it is. Needs `case:update`
    and the case add-ons entitlement.
    """

    try:
        dropdown_id = _coerce_uuid_arg(dropdown_id, "dropdown_id")
        option_id = _coerce_uuid_arg(option_id, "option_id")
        _, role = await _resolve_workspace_role(workspace_id)
        # An untyped dict: only the given keys may reach the update model,
        # which the service applies with `exclude_unset`.
        update_kwargs: dict[str, Any] = {}
        if label is not None:
            update_kwargs["label"] = label
        if ref is not None:
            update_kwargs["ref"] = ref
        if icon_name is not None:
            update_kwargs["icon_name"] = icon_name or None
        if color is not None:
            update_kwargs["color"] = color or None
        if position is not None:
            update_kwargs["position"] = position
        params = CaseDropdownOptionUpdate(**update_kwargs)
        async with CaseDropdownDefinitionsService.with_session(role=role) as svc:
            await svc.get_definition(dropdown_id)
            option = await svc.update_option(dropdown_id, option_id, params)
            return _case_dropdown_option_payload(option)
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "update case dropdown option") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_case_dropdown_option(
    workspace_id: uuid.UUID,
    dropdown_id: Annotated[uuid.UUID, Field(description="From `list_case_dropdowns`.")],
    option_id: Annotated[
        uuid.UUID,
        Field(description="An option `id` of that dropdown in `list_case_dropdowns`."),
    ],
) -> MCPMessageResponse:
    """Permanently delete one option of a case dropdown, clearing the value
    on every case that had it selected. Needs `case:delete` and the case
    add-ons entitlement.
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
    except Exception as e:
        raise _case_addon_tool_error(e, "delete case dropdown option") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def set_case_dropdown_value(
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    definition_id: Annotated[
        uuid.UUID | None,
        Field(description="Dropdown `id` from `list_case_dropdowns`."),
    ] = None,
    definition_ref: Annotated[
        str | None, Field(description="Dropdown `ref`, instead of `definition_id`.")
    ] = None,
    option_id: uuid.UUID | None = None,
    option_ref: str | None = None,
) -> MCPCaseDropdownValue:
    """Select an option of one dropdown on a case, or clear the selection.
    To set several dropdowns while editing a case, use `update_case` with
    `dropdown_values` instead. Needs `case:update` and the case add-ons
    entitlement.

    Give exactly one of `definition_id` or `definition_ref`, and at most one
    of `option_id` or `option_ref`; omit both option arguments to clear the
    value.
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
            value = await svc.set_value_from_input(case_id, value_input)
            return MCPCaseDropdownValue.model_validate(value, from_attributes=True)
    except ToolError:
        raise
    except Exception as e:
        raise _case_addon_tool_error(e, "set case dropdown value") from e


# ---------------------------------------------------------------------------
# Tables: result models, parameter types and helpers
# ---------------------------------------------------------------------------


# JSON Schema is an open-ended document, so the hook edits it as a plain dict.
def _lean_tables_schema(schema: dict[str, Any]) -> None:
    """Drop the model docstring and the null branch of optional fields."""
    schema.pop("description", None)
    for prop in schema.get("properties", {}).values():
        if "default" in prop and prop["default"] is None:
            del prop["default"]
        match prop.get("anyOf"):
            case [branch, {"type": "null"}]:
                del prop["anyOf"]
                prop.update(branch)


class _TablesResult(BaseModel):
    """Result of a tables tool. Fields that are null are left out."""

    model_config = ConfigDict(json_schema_extra=_lean_tables_schema)

    @model_serializer(mode="wrap")
    def _omit_null_fields(self, handler: SerializerFunctionWrapHandler):  # noqa: ANN202
        # A return annotation would replace the fields in the output schema.
        return {key: value for key, value in handler(self).items() if value is not None}


def _tables_enum_schema(enum: type[StrEnum]) -> WithJsonSchema:
    """Declare an enum inline as its values, without its docstring."""
    return WithJsonSchema({"enum": [member.value for member in enum], "type": "string"})


# Declared once per result; repeats of the same object stay free-form.
_SAME_AS_ACTOR = WithJsonSchema({"type": "object"})


class TableSummaryResponse(_TablesResult):
    """Compact table response."""

    id: uuid.UUID
    name: str
    audit_enabled: bool


class TableColumnResponse(_TablesResult):
    """Table column metadata response."""

    id: uuid.UUID
    name: str
    type: str
    nullable: bool
    default: Any | None = Field(default=None)
    is_index: bool = Field(default=False)
    options: list[str] | None = Field(default=None)


class TableResponse(TableSummaryResponse):
    """Table metadata response."""

    columns: list[TableColumnResponse] = Field(default_factory=list)


class TableColumnInput(BaseModel):
    """Column definition accepted by `create_table` and `create_column`."""

    model_config = ConfigDict(json_schema_extra=_lean_tables_schema)

    name: str = Field(description="Letters, digits and underscores.")
    type: Annotated[SqlType, _tables_enum_schema(SqlType)]
    nullable: bool = Field(default=True)
    default: Any | None = Field(default=None)
    is_index: bool = Field(default=False, description="Create a unique index.")
    options: list[str] | None = Field(
        default=None, description="Required for SELECT and MULTI_SELECT only."
    )


class TableChangeActor(_TablesResult):
    """Who made a change, and how."""

    actor_type: Annotated[ChangeActorType, _tables_enum_schema(ChangeActorType)]
    actor_id: uuid.UUID | None = Field(default=None)
    actor_name: str | None = Field(default=None)
    on_behalf_of_user_id: uuid.UUID | None = Field(default=None)
    via: Annotated[ChangeVia | None, _tables_enum_schema(ChangeVia)] = Field(
        default=None
    )
    wf_id: uuid.UUID | None = Field(default=None)
    wf_title: str | None = Field(default=None)
    wf_exec_id: str | None = Field(default=None)
    agent_preset_id: uuid.UUID | None = Field(default=None)
    agent_preset_version_id: uuid.UUID | None = Field(default=None)
    tool_call_id: str | None = Field(default=None)


class TableChangeUser(_TablesResult):
    """A person named by a page's actors."""

    id: uuid.UUID
    email: str
    first_name: str | None = Field(default=None)
    last_name: str | None = Field(default=None)
    role: str
    is_active: bool
    is_superuser: bool
    is_verified: bool


class TableRowChange(_TablesResult):
    """One recorded insert, update or delete of a table row."""

    id: uuid.UUID
    operation: Annotated[RowChangeOperation, _tables_enum_schema(RowChangeOperation)]
    old: dict[str, Any] | None = Field(default=None)
    new: dict[str, Any] | None = Field(default=None)
    created_at: datetime
    actor: TableChangeActor | None = Field(default=None)
    overridden_by: Annotated[TableChangeActor | None, _SAME_AS_ACTOR] = Field(
        default=None
    )
    is_override: bool = Field(default=False)


class TableRowHistoryResponse(MCPPaginatedResponse[TableRowChange]):
    users: list[TableChangeUser] = Field(default_factory=list)


class TableRowStateResponse(_TablesResult):
    """A table row as it was at a moment."""

    as_of: datetime
    deleted: bool
    row: dict[str, Any]
    inserted_at: datetime
    deleted_at: datetime | None = Field(default=None)
    applied_change_ids: list[uuid.UUID]


class OverriddenChange(_TablesResult):
    """The agent or workflow change that a person's change replaced."""

    id: uuid.UUID
    old: Any = Field(default=None)
    value: Any = Field(default=None)
    created_at: datetime
    actor: Annotated[TableChangeActor, _SAME_AS_ACTOR]


class OverrideItem(_TablesResult):
    """A person's direct change to a value an agent or a workflow set."""

    id: uuid.UUID
    kind: Annotated[OverrideKind, _tables_enum_schema(OverrideKind)]
    case_id: uuid.UUID | None = Field(default=None)
    field_key: str | None = Field(default=None)
    table_id: uuid.UUID | None = Field(default=None)
    row_id: uuid.UUID | None = Field(default=None)
    columns: list[str] | None = Field(default=None)
    old: Any = Field(default=None)
    new: Any = Field(default=None)
    created_at: datetime
    actor: TableChangeActor
    overridden: OverriddenChange


class OverrideListResponse(MCPPaginatedResponse[OverrideItem]):
    users: list[TableChangeUser] = Field(default_factory=list)


class OverrideExportRecord(_TablesResult):
    """One override as a flat dataset record."""

    kind: Annotated[OverrideKind, _tables_enum_schema(OverrideKind)]
    override_id: uuid.UUID
    overridden_id: uuid.UUID
    case_id: uuid.UUID | None = Field(default=None)
    field_key: str | None = Field(default=None)
    table_id: uuid.UUID | None = Field(default=None)
    row_id: uuid.UUID | None = Field(default=None)
    columns: list[str] | None = Field(default=None)
    before_value: Any = Field(default=None)
    agent_value: Any = Field(default=None)
    human_value: Any = Field(default=None)
    agent_changed_at: datetime
    human_changed_at: datetime
    agent_actor_type: Annotated[ChangeActorType, _tables_enum_schema(ChangeActorType)]
    agent_via: Annotated[ChangeVia | None, _tables_enum_schema(ChangeVia)] = Field(
        default=None
    )
    agent_preset_id: uuid.UUID | None = Field(default=None)
    agent_preset_version_id: uuid.UUID | None = Field(default=None)
    agent_session_id: uuid.UUID | None = Field(default=None)
    tool_call_id: str | None = Field(default=None)
    wf_exec_id: str | None = Field(default=None)
    transcript_url: str | None = Field(default=None)
    human_user_id: uuid.UUID | None = Field(default=None)


class TableSchemaEvent(_TablesResult):
    """One change to a table's schema; the shape of `data` depends on `type`."""

    id: uuid.UUID
    type: Annotated[TableSchemaEventType, _tables_enum_schema(TableSchemaEventType)]
    data: dict[str, Any]
    created_at: datetime
    actor: TableChangeActor | None = Field(default=None)


class TableSchemaEventsResponse(MCPPaginatedResponse[TableSchemaEvent]):
    users: list[TableChangeUser] = Field(default_factory=list)


class TableTreeFolderItem(_TablesResult):
    """Folder item in the table tree response."""

    type: Literal["folder"]
    path: str
    name: str
    depth: int


class TableTreeTableItem(_TablesResult):
    """Table item in the table tree response."""

    type: Literal["table"]
    table_id: uuid.UUID
    name: str
    folder_path: str
    depth: int


TableTreeItem = TableTreeFolderItem | TableTreeTableItem


class TableFolderCreatedResponse(_TablesResult):
    """Created table folder response."""

    path: str
    folder_id: uuid.UUID
    created_paths: list[str]
    already_existed: bool


class TableMoveItem(_TablesResult):
    """Table move candidate/result item."""

    table_id: uuid.UUID
    name: str


class TableMoveError(_TablesResult):
    """Per-table move error."""

    table_id: str
    error: str


class TableMoveResponse(_TablesResult):
    """Bulk table move response."""

    destination_path: str
    requested_count: int
    moved_count: int | None = Field(default=None)
    movable_count: int | None = Field(default=None)
    moved_tables: list[TableMoveItem] = Field(default_factory=list)
    movable_tables: list[TableMoveItem] = Field(default_factory=list)
    errors: list[TableMoveError] = Field(default_factory=list)


class TableRowResponse(BaseModel):
    """Dynamic table row response with optional system columns."""

    model_config = ConfigDict(extra="allow", json_schema_extra=_lean_tables_schema)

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


class TableRowsInsertResponse(_TablesResult):
    """Batch table row insert response."""

    rows_inserted: int


class TableRowsUpdateResponse(_TablesResult):
    """Batch table row update response."""

    rows_updated: int


class CSVExportResponse(_TablesResult):
    """CSV staged download response."""

    table_id: uuid.UUID
    name: str
    suggested_relative_path: str
    download_url: str
    expires_at: str
    transport: str


class TableColumnIndexResponse(_TablesResult):
    """Unique index state of a column after a change."""

    column_id: uuid.UUID
    column: str
    is_index: bool


_TablesLimit = Annotated[int, Field(description="Page size, 1-200.")]
_TablesCursor = Annotated[
    str | None, Field(description="`next_cursor` of the previous page.")
]
_TableFolderPath = Annotated[
    str, Field(description='Absolute folder path, e.g. "/security/iocs/".')
]
# Row values are keyed by the table's own column names, so no model can type them.
_TableRowValues = dict[str, Any]

_TABLE_ID_HINT = "Find table IDs with list_tables or list_table_tree."
_TABLE_ROW_HINT = (
    "Find table IDs with list_tables and row IDs with search_table_rows; a row"
    " has history only if it was written while history was on."
)
_TABLE_COLUMN_HINT = "Find table IDs with list_tables and column IDs with get_table."
_TABLE_ROWS_BATCH_MAX = 1000


@contextmanager
def _tables_tool_errors(
    action: str, *, not_found_hint: str | None = None
) -> Iterator[None]:
    """Turn service errors raised by a tables tool into ``ToolError``."""
    try:
        yield
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except TracecatNotFoundError as e:
        message = str(e)
        if not_found_hint:
            message = f"{message.rstrip('.')}. {not_found_hint}"
        raise ToolError(message) from e
    except (
        ValueError,
        TracecatValidationError,
        TracecatConflictError,
        TracecatAuthorizationError,
    ) as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error(f"Failed to {action}", error=str(e))
        raise ToolError(f"Failed to {action}: {e}") from None


def _table_column_response(
    column: TableColumn, *, is_index: bool
) -> TableColumnResponse:
    return TableColumnResponse(
        id=column.id,
        name=column.name,
        type=SqlType(column.type).value,
        nullable=column.nullable,
        default=column.default,
        is_index=is_index,
        options=column.options,
    )


def _tables_page_limit(limit: int) -> int:
    return _normalize_limit(
        limit,
        default=config.TRACECAT__LIMIT_DEFAULT,
        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_tables(
    workspace_id: uuid.UUID,
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> MCPPaginatedResponse[TableSummaryResponse]:
    """List every table in the workspace: ID, name and row-history setting.

    Use `list_table_tree` to browse by folder and `get_table` for a table's
    columns. Requires `table:read`.
    """

    with _tables_tool_errors("list tables"):
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        async with TablesService.with_session(role=role) as svc:
            tables = await svc.list_tables()
            return _paginate_items(
                [
                    TableSummaryResponse(
                        id=table.id, name=table.name, audit_enabled=table.audit_enabled
                    )
                    for table in tables
                ],
                tool_name="list_tables",
                limit=_tables_page_limit(limit),
                cursor=cursor,
            )


@mcp.tool(annotations=_ADDITIVE)
async def create_table(
    workspace_id: uuid.UUID,
    name: Annotated[str, Field(description="Letters, digits and underscores.")],
    columns: list[TableColumnInput] | None = None,
) -> TableSummaryResponse:
    """Create a table, optionally with its columns. Requires `table:create`.

    Add columns later with `create_column` and rows with `insert_table_rows`.
    Column `type` is uppercase. At most one column can set `is_index`: a
    unique index is what `insert_table_rows` upserts on.
    """

    with _tables_tool_errors("create table"):
        params = TableCreate(
            name=name,
            columns=[
                TableColumnCreate.model_validate(column.model_dump())
                for column in columns or []
            ],
        )
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.create_table(params)
            return TableSummaryResponse(
                id=table.id, name=table.name, audit_enabled=table.audit_enabled
            )


@mcp.tool(annotations=_READ_ONLY)
async def get_table(workspace_id: uuid.UUID, table_id: uuid.UUID) -> TableResponse:
    """Get a table's columns: IDs, names, types, defaults, options and unique index.

    Call it before writing rows or indexing a column. Requires `table:read`.
    """

    with _tables_tool_errors("get table", not_found_hint=_TABLE_ID_HINT):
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
                    _table_column_response(
                        column, is_index=column.name in index_columns
                    )
                    for column in table.columns
                ],
            )


@mcp.tool(annotations=_IDEMPOTENT)
async def update_table(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    name: Annotated[
        str | None, Field(description="New name; workflows look tables up by name.")
    ] = None,
    audit_enabled: Annotated[
        bool | None,
        Field(description="Record every row insert, update and delete."),
    ] = None,
) -> TableSummaryResponse:
    """Rename a table or turn its row history on or off. Requires `table:update`.

    Omitted arguments keep their value. Turning `audit_enabled` off stops new
    history but keeps what `list_table_row_history` already returns. No
    history is recorded while the operator's
    TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is off.
    """

    with _tables_tool_errors("update table", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        if name is None and audit_enabled is None:
            raise ToolError("Nothing to update: pass name, audit_enabled or both.")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            updated = await svc.update_table(
                table, TableUpdate(name=name, audit_enabled=audit_enabled)
            )
            return TableSummaryResponse(
                id=updated.id, name=updated.name, audit_enabled=updated.audit_enabled
            )


@mcp.tool(annotations=_READ_ONLY)
async def list_table_row_history(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_id: Annotated[uuid.UUID, Field(description="Row `id`; may be a deleted row.")],
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> TableRowHistoryResponse:
    """List a table row's recorded changes, newest first. Requires `table:read`.

    Use `get_table_row_state_at` for the whole row at one moment. Null fields
    are omitted. An insert has only `new` (the whole row), a delete only `old`
    (the whole row), and an update the changed columns in both; `old` is
    missing when a concurrent write hid the previous values. A value over
    64 KB reads as `{"truncated": true, "sha256": ..., "bytes": ...}`.

    `actor` is who made the change (`actor_type`, `unknown` when no longer
    recorded) and how (`via`: workflow or mcp; absent means directly); it is
    missing when the change has no recorded actor. `users` holds the people
    that actor IDs name. `overridden_by` is the first person
    whose direct change replaced a value this agent or workflow change set,
    and `is_override` marks such a change by a person.

    Changes are recorded only while the table's `audit_enabled` and the
    operator's TRACECAT__TABLE_ROW_AUDIT_ENABLED switch are both on. History
    of deleted rows, deleted tables and dropped columns stays readable until
    retention removes it.
    """

    with _tables_tool_errors("list table row history"):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_id = _coerce_uuid_arg(row_id, "row_id")
        _, role = await _resolve_workspace_role(workspace_id)
        page = PageParams(limit=_tables_page_limit(limit), cursor=cursor)
        async with TableRowHistoryService.with_session(role=role) as svc:
            history = await svc.list_row_history(table_id, row_id, page)
        return TableRowHistoryResponse.model_validate(history, from_attributes=True)


@mcp.tool(annotations=_READ_ONLY)
async def get_table_row_state_at(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_id: Annotated[uuid.UUID, Field(description="Row `id`; may be a deleted row.")],
    at: Annotated[
        datetime | None,
        Field(description="ISO 8601 moment; UTC if it has no zone. Default: now."),
    ] = None,
) -> TableRowStateResponse:
    """Rebuild a table row as it was at a moment from its history. Requires `table:read`.

    Starts from the row's latest insert up to `at` and applies each later
    update in order. `row` holds the visible columns, with `updated_at` the
    time of the last change applied; `applied_change_ids` are the
    `list_table_row_history` changes used, oldest first. A row deleted by `at`
    has `deleted` true, `deleted_at` and its last values.

    Fails when the row was inserted after `at`, when its insert is not in its
    history (the row predates history, history was off, or retention removed
    it), or when the table's columns or history setting changed, or the table
    was deleted, between the insert and `at`.
    """

    with _tables_tool_errors("rebuild table row state", not_found_hint=_TABLE_ROW_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        row_id = _coerce_uuid_arg(row_id, "row_id")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TableRowHistoryService.with_session(role=role) as svc:
            state = await svc.row_state_at(table_id, row_id, at)
        return TableRowStateResponse.model_validate(state, from_attributes=True)


_OverrideCaseFilter = Annotated[
    uuid.UUID | None, Field(description="Only this case's overrides.")
]
_OverrideTableFilter = Annotated[
    uuid.UUID | None,
    Field(description="Only this table's row overrides. Not with `case_id`."),
]
_OverrideRowFilter = Annotated[
    uuid.UUID | None, Field(description="Only this row's; needs `table_id`.")
]
_OverridePresetVersionFilter = Annotated[
    uuid.UUID | None,
    Field(description="Only overrides of changes an agent made with this version."),
]
_OverrideSince = Annotated[
    datetime | None,
    Field(description="Made at or after this ISO 8601 time; UTC if no zone."),
]
_OverrideUntil = Annotated[
    datetime | None, Field(description="Made before this ISO 8601 time.")
]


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
    return role, filters, _tables_page_limit(limit)


@mcp.tool(annotations=_READ_ONLY)
async def list_overrides(
    workspace_id: uuid.UUID,
    case_id: _OverrideCaseFilter = None,
    table_id: _OverrideTableFilter = None,
    row_id: _OverrideRowFilter = None,
    agent_preset_version_id: _OverridePresetVersionFilter = None,
    since: _OverrideSince = None,
    until: _OverrideUntil = None,
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> OverrideListResponse:
    """List overrides, newest first, to review where people corrected agents or workflows.

    An override is a person's direct change (not through a workflow or an MCP
    client) to a case field or table row value that an agent (including an
    MCP client) or a workflow set. Use `export_overrides` for flat dataset
    records of the same overrides.

    Each item is the person's change (`old`, `new`, `created_at`, `actor`)
    with `overridden`, the change it replaced (`old`, `value`, `created_at`,
    `actor`). `kind` is `case` (with `case_id` and `field_key`, such as
    `status` or `field:<ref>`) or `table_row` (with `table_id`, `row_id` and
    `columns`). Null fields are omitted. `users` holds the people that actor
    IDs name.

    Case overrides require `case:read` and table row overrides `table:read`.
    Without one, that kind is left out, and filtering by `case_id` or
    `table_id` without its scope fails.
    """

    with _tables_tool_errors("list overrides"):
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
            overrides = await svc.list_overrides(
                filters, PageParams(limit=page_size, cursor=cursor)
            )
        return OverrideListResponse.model_validate(overrides, from_attributes=True)


@mcp.tool(annotations=_READ_ONLY)
async def export_overrides(
    workspace_id: uuid.UUID,
    case_id: _OverrideCaseFilter = None,
    table_id: _OverrideTableFilter = None,
    row_id: _OverrideRowFilter = None,
    agent_preset_version_id: _OverridePresetVersionFilter = None,
    since: _OverrideSince = None,
    until: _OverrideUntil = None,
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> MCPPaginatedResponse[OverrideExportRecord]:
    """Export overrides as flat records for feedback and evaluation datasets, newest first.

    Same overrides, filters and scopes as `list_overrides`, one record each:
    `before_value` (before the agent's change), `agent_value` and
    `human_value`; for a table row these hold only the overridden `columns`.
    Null fields are omitted.

    The `agent_*` fields, `tool_call_id` and `wf_exec_id` describe the
    overridden change. For a change made via a workflow, `agent_actor_type`
    is whoever the workflow ran as and `agent_via` is `workflow`; for an MCP
    client it is `agent` with `agent_via` `mcp`. `transcript_url` is an
    app-relative link to the agent session, present only for Tracecat agent
    sessions. Only `next_cursor` pages forward.
    """

    with _tables_tool_errors("export overrides"):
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
        records: list[OverrideExportRecord] = []
        next_cursor: str | None = None
        async for item in export_override_records(
            role, filters, cursor, max_records=page_size
        ):
            match item:
                case OverrideRecord():
                    records.append(
                        OverrideExportRecord.model_validate(item, from_attributes=True)
                    )
                case OverrideExportCutOff():
                    next_cursor = item.next_cursor
        return MCPPaginatedResponse[OverrideExportRecord](
            items=records, next_cursor=next_cursor, has_more=next_cursor is not None
        )


@mcp.tool(annotations=_READ_ONLY)
async def list_table_schema_events(
    workspace_id: uuid.UUID,
    table_id: Annotated[
        uuid.UUID, Field(description="Table ID; may be a deleted table.")
    ],
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> TableSchemaEventsResponse:
    """List a table's schema changes, newest first. Requires `table:read`.

    Use `list_table_row_history` for row values, which are never recorded
    here. `data` depends on `type`:

    - `table_created`, `table_deleted`: `name` and `columns`.
    - `column_created`, `column_deleted`: `column`, the column definition.
    - `table_updated`: `old` and `new` values of the changed settings
      (`name`, `audit_enabled`).
    - `column_updated`: `column_id`, `column_name` (after the change), and
      `old` and `new` values of the changed settings (`name`, `type`,
      `nullable`, `default`, `options`, `is_index`).

    `actor` has the shape described in `list_table_row_history`; `users`
    holds the people that actor IDs name.
    """

    with _tables_tool_errors("list table schema events"):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        page = PageParams(limit=_tables_page_limit(limit), cursor=cursor)
        async with TableSchemaEventsService.with_session(role=role) as svc:
            events = await svc.list_events(table_id, page)
        return TableSchemaEventsResponse(
            items=[
                TableSchemaEvent(
                    id=event.id,
                    type=event.type,
                    data=event.data.model_dump(mode="json"),
                    created_at=event.created_at,
                    actor=(
                        TableChangeActor.model_validate(
                            event.actor, from_attributes=True
                        )
                        if event.actor
                        else None
                    ),
                )
                for event in events.items
            ],
            next_cursor=events.next_cursor,
            prev_cursor=events.prev_cursor,
            has_more=events.has_more,
            has_previous=events.has_previous,
            users=[
                TableChangeUser.model_validate(user, from_attributes=True)
                for user in events.users
            ],
        )


@mcp.tool(annotations=_READ_ONLY)
async def list_table_tree(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Folder to list from; "/" is the workspace root.')
    ] = "/",
    depth: Annotated[
        int, Field(description="Folder levels to traverse; 0 is unlimited.")
    ] = 1,
    include_tables: Annotated[
        bool, Field(description="False lists folders only.")
    ] = True,
    limit: _TablesLimit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: _TablesCursor = None,
) -> MCPPaginatedResponse[TableTreeItem]:
    """List table folders and the tables in them under a path, as a flat list.

    Use it to find a table by folder or a folder path for the folder tools;
    `list_tables` lists every table without folders. A table item's
    `folder_path` is the folder that holds it. Requires `table:read`.
    """

    with _tables_tool_errors("list table tree"):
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
            return await _list_folder_tree_page(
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


@mcp.tool(annotations=_IDEMPOTENT)
async def create_table_folder(
    workspace_id: uuid.UUID,
    path: _TableFolderPath,
    parents: Annotated[
        bool, Field(description="Also create missing parent folders.")
    ] = False,
) -> TableFolderCreatedResponse:
    """Create a table folder at a path; an existing folder is returned unchanged.

    `created_paths` lists the folders this call created. Put tables in it with
    `move_tables`. Requires `table:create`.
    """

    with _tables_tool_errors("create table folder"):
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


@mcp.tool(annotations=_IDEMPOTENT)
async def rename_table_folder(
    workspace_id: uuid.UUID,
    path: _TableFolderPath,
    new_name: Annotated[str, Field(description='Must not contain "/".')],
) -> FolderOperationResponse:
    """Rename a table folder in place. Requires `table:update`.

    Its path and every descendant path change; the new path is returned. Use
    `move_table_folder` to change its parent.
    """

    with _tables_tool_errors("rename table folder"):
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_table_folder(
    workspace_id: uuid.UUID,
    path: _TableFolderPath,
    destination_parent_path: Annotated[
        str, Field(description='New parent folder path; "/" is the workspace root.')
    ] = "/",
) -> FolderOperationResponse:
    """Move a table folder, with its subfolders and tables, under another folder.

    Returns the folder's new path. Use `move_tables` to move tables only.
    Requires `table:update`.
    """

    with _tables_tool_errors("move table folder"):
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


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_table_folder(
    workspace_id: uuid.UUID,
    path: _TableFolderPath,
    recursive: Annotated[
        bool,
        Field(
            description=(
                "False: the folder must be empty. True: also delete its"
                " subfolders and move their tables to the workspace root."
            )
        ),
    ] = False,
) -> FolderDeleteResponse:
    """Delete a table folder. Tables are never deleted. Requires `table:delete`."""

    with _tables_tool_errors("delete table folder"):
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_tables(
    workspace_id: uuid.UUID,
    table_ids: Annotated[list[str], Field(description="Table UUIDs.")],
    destination_path: Annotated[
        str, Field(description='Destination folder path; "/" is the workspace root.')
    ] = "/",
    dry_run: Annotated[
        bool, Field(description="Report what would move without moving anything.")
    ] = False,
) -> TableMoveResponse:
    """Move tables into a folder or back to the workspace root. Requires `table:update`.

    Not atomic: a table that cannot move is reported in `errors` and the rest
    still move. A real run fills `moved_tables` and `moved_count`; a dry run
    fills `movable_tables` and `movable_count`. Create the destination first
    with `create_table_folder`.
    """

    with _tables_tool_errors("move tables"):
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


@mcp.tool(annotations=_ADDITIVE)
async def create_column(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column: TableColumnInput,
) -> TableColumnResponse:
    """Add a column to an existing table; no table migration is needed. Requires `table:create`.

    This alters the schema every workflow and view reads, so tell the user
    which table and column you are about to change and get their
    confirmation first. Column `type` is uppercase. On a table that already
    has rows, keep `nullable` true or set a `default`: a non-nullable column
    without a default fails. A table has one unique index (`is_index`).
    """

    with _tables_tool_errors("create table column", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        params = TableColumnCreate.model_validate(column.model_dump())
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            created = await svc.create_column(table, params)
            return _table_column_response(created, is_index=params.is_index)


@mcp.tool(annotations=_ADDITIVE)
async def insert_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    rows: Annotated[
        list[_TableRowValues],
        Field(description="Up to 1000 objects of column name to value."),
    ],
    upsert: Annotated[
        bool,
        Field(
            description=(
                "Update the row that has the same unique-index value instead"
                " of failing; columns a row omits keep their value."
            )
        ),
    ] = False,
) -> TableRowsInsertResponse:
    """Insert up to 1000 rows into a table, all or nothing. Requires `table:create`.

    Column names and types come from `get_table`. `upsert` needs a unique
    index (`create_column_index`) and its column in every row. Returns the
    number of rows inserted or updated.
    """

    with _tables_tool_errors("insert table rows", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        rows_data = [dict(row) for row in rows]
        if not rows_data:
            raise ToolError("rows must contain at least one row")
        if len(rows_data) > _TABLE_ROWS_BATCH_MAX:
            raise ToolError(
                f"rows cannot contain more than {_TABLE_ROWS_BATCH_MAX} rows;"
                " split them across calls"
            )
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            count = await svc.batch_insert_rows(table, rows_data, upsert=upsert)
            return TableRowsInsertResponse(rows_inserted=count)


@mcp.tool(annotations=_IDEMPOTENT)
async def update_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    row_ids: Annotated[
        list[uuid.UUID],
        Field(description="1-1000 row `id` values from the row search tools."),
    ],
    row: Annotated[_TableRowValues, Field(description="Column name to new value.")],
) -> TableRowsUpdateResponse:
    """Set the same column values on one or more table rows. Requires `table:update`.

    Columns not named in `row` keep their value. Returns the number of rows
    updated; IDs that match no row are skipped.
    """

    with _tables_tool_errors("update table rows", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        parsed_row_ids = [_coerce_uuid_arg(row_id, "row_id") for row_id in row_ids]
        if not parsed_row_ids:
            raise ToolError("row_ids must contain at least one row ID")
        if len(parsed_row_ids) > _TABLE_ROWS_BATCH_MAX:
            raise ToolError("row_ids cannot contain more than 1000 row IDs")
        row_data = dict(row)
        if not row_data:
            raise ToolError("row must contain at least one field to update")
        _, role = await _resolve_workspace_role(workspace_id)
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            count = await svc.batch_update_rows(table, parsed_row_ids, row_data)
            return TableRowsUpdateResponse(rows_updated=count)


_TableRowsLimit = Annotated[int, Field(description="Page size, 1-200.")]


def _table_rows_page(
    page: CursorPaginatedResponse[dict[str, Any]],
) -> MCPPaginatedResponse[TableRowResponse]:
    return MCPPaginatedResponse[TableRowResponse](
        items=[TableRowResponse.model_validate(row) for row in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
    )


@mcp.tool(annotations=_READ_ONLY)
async def search_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(description="Text to find in text and JSON columns; omit for all rows."),
    ] = None,
    limit: _TableRowsLimit = config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT,
    cursor: _TablesCursor = None,
) -> MCPPaginatedResponse[TableRowResponse]:
    """List a table's rows, optionally filtered by a text search. Requires `table:read`.

    Use `lookup_table_rows` for an exact match on one column. Each row has
    `id`, `created_at`, `updated_at` and the table's columns.
    """

    with _tables_tool_errors("search table rows", not_found_hint=_TABLE_ID_HINT):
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
                search_term=search,
                limit=limit,
                cursor=cursor,
            )
            return _table_rows_page(page)


@mcp.tool(annotations=_READ_ONLY)
async def lookup_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column: Annotated[str, Field(description="Column name, from `get_table`.")],
    value: Annotated[Any, Field(description="Value the column must equal.")],
    limit: _TableRowsLimit = config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT,
    cursor: _TablesCursor = None,
) -> MCPPaginatedResponse[TableRowResponse]:
    """Find the rows of a table whose column equals a value exactly. Requires `table:read`.

    Use `search_table_rows` for a text search or to list all rows. Each row
    has `id`, `created_at`, `updated_at` and the table's columns.
    """

    with _tables_tool_errors("lookup table rows", not_found_hint=_TABLE_ID_HINT):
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
            return _table_rows_page(page)


@mcp.tool(annotations=_READ_ONLY)
async def aggregate_table_rows(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    group_by: Annotated[
        list[GroupBySpec], Field(description=_AGG_GROUP_BY_DESCRIPTION)
    ],
    aggs: Annotated[
        list[AggSpec] | None, Field(description=_AGG_AGGS_DESCRIPTION)
    ] = None,
    filters: Annotated[
        dict[str, Any] | None, Field(description=_AGG_FILTERS_DESCRIPTION)
    ] = None,
    min_count: Annotated[
        int | None, Field(description=_AGG_MIN_COUNT_DESCRIPTION)
    ] = None,
    order_by: Annotated[
        str | None, Field(description=_AGG_ORDER_BY_DESCRIPTION)
    ] = None,
    sort: Literal["asc", "desc"] | None = None,
    limit: Annotated[
        int, Field(description=_AGG_LIMIT_DESCRIPTION)
    ] = config.TRACECAT__LIMIT_AGG_GROUPS_DEFAULT,
) -> MCPAggregateResult:
    """Count and summarize a table's rows by group in one query, e.g. rows per
    status or the sum of a numeric column per day. Requires `table:read`.

    Fields are the table's column names from `get_table`, plus `created_at`
    and `updated_at`. Missing values form a null group; text group keys use
    their first 256 characters. sum, mean and median need numeric columns.
    Use `search_table_rows` or `lookup_table_rows` to read the rows.
    """

    with _tables_tool_errors("aggregate table rows", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        request = TableAggregateRequest.model_validate(
            _aggregate_request_payload(
                group_by=group_by,
                aggs=aggs,
                filters=filters,
                min_count=min_count,
                order_by=order_by,
                sort=sort,
                limit=limit,
            )
        )
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            result = await svc.aggregate_rows(table.name, request)
        return MCPAggregateResult.model_validate(result.model_dump(mode="json"))


@mcp.tool(annotations=_READ_ONLY)
async def export_csv(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    include_header: bool = True,
    ctx: Context | None = None,
) -> CSVExportResponse:
    """Export a whole table as a CSV file behind a short-lived `download_url`.

    Use the row search tools to read rows in the conversation instead. Only
    for remote `/mcp` clients, not stdio. System columns (`id`, `created_at`,
    `updated_at`) are omitted, and JSON and multi-select cells are
    JSON-encoded. Requires `table:read`.
    """

    with _tables_tool_errors("export CSV", not_found_hint=_TABLE_ID_HINT):
        table_id = _coerce_uuid_arg(table_id, "table_id")
        _require_remote_mcp_context(ctx, tool_name="export_csv")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "table:read")
        async with TablesService.with_session(role=role) as svc:
            table = await svc.get_table(table_id)
            table_name = table.name
            relative_path = _build_table_csv_file_name(table_name, table.id)
            csv_text = "".join(
                [
                    chunk
                    async for chunk in svc.iter_rows_csv(
                        table, include_header=include_header
                    )
                ]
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
        return CSVExportResponse(
            table_id=table_id,
            name=table_name,
            suggested_relative_path=relative_path,
            download_url=download_url,
            expires_at=expires_at.isoformat(),
            transport=_get_context_transport(ctx),
        )


async def _set_table_column_index(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column_id: uuid.UUID,
    *,
    is_index: bool,
) -> TableColumnIndexResponse:
    table_id = _coerce_uuid_arg(table_id, "table_id")
    column_id = _coerce_uuid_arg(column_id, "column_id")
    _, role = await _resolve_workspace_role(workspace_id)
    check_scopes(role, "table:update")
    async with TablesService.with_session(role=role) as svc:
        column = await svc.get_column(table_id, column_id)
        await svc.update_column(column, TableColumnUpdate(is_index=is_index))
        return TableColumnIndexResponse(
            column_id=column_id, column=column.name, is_index=is_index
        )


_TableColumnId = Annotated[
    uuid.UUID, Field(description="Column `id` from `get_table`.")
]


@mcp.tool(annotations=_IDEMPOTENT)
async def create_column_index(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column_id: _TableColumnId,
) -> TableColumnIndexResponse:
    """Create a unique index on a table column, which `insert_table_rows` upserts on.

    A table can have one unique index, and the column's existing values must
    be unique. Requires `table:update`.
    """

    with _tables_tool_errors("create column index", not_found_hint=_TABLE_COLUMN_HINT):
        return await _set_table_column_index(
            workspace_id, table_id, column_id, is_index=True
        )


@mcp.tool(annotations=_IDEMPOTENT)
async def drop_column_index(
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    column_id: _TableColumnId,
) -> TableColumnIndexResponse:
    """Drop the unique index on a table column; the column and its values stay.

    Upserts with `insert_table_rows` then fail until `create_column_index`
    is called again. Requires `table:update`.
    """

    with _tables_tool_errors("drop column index", not_found_hint=_TABLE_COLUMN_HINT):
        return await _set_table_column_index(
            workspace_id, table_id, column_id, is_index=False
        )


@mcp.tool(annotations=_READ_ONLY)
async def list_variables(
    workspace_id: uuid.UUID,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[VariableSummaryResponse]:
    """List one environment's workspace variables with their key names only.

    Variables hold non-secret configuration that workflows read as
    `${{ VARS.<name>.<key> }}`. Call `get_variable` for the values. Requires
    `variable:read`.
    """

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


# The per-resource lists carry the full `ContentPackRead` entries as free-form
# objects: declaring their nested backend types costs about 6,000 characters of
# output schema, so the fields a caller acts on are named in the field
# descriptions instead. (A comment, not a docstring, to stay out of the schema.)
class MCPContentPackStatus(BaseModel):
    version: str
    categories: list[CategoryRead]
    connections: list[dict[str, Any]] = Field(
        description="`id`/`name`/`category`/`namespace`/`status`; auth "
        "alternatives (`id`, `kind`, `secret`, `keys`, `provider_id`, "
        "`satisfied`, `missing_keys`); `settings_variable`, settings "
        "(`key`, `required`, `is_set`); unlocks (`skills`, `workflows`, "
        "`response_actions`); `last_test`."
    )
    skills: list[dict[str, Any]] = Field(
        description="`slug`, `category`, `connection`, `tools`, `active`."
    )
    agents: list[dict[str, Any]] = Field(
        description="`slug`, `installed`, `ready`, `needs_model`, "
        "`missing_slots`, `slots` (`category`, `required`, `active_skills`, "
        "`connections` that can fill it)."
    )
    workflows: list[dict[str, Any]] = Field(
        description="`alias`, `installed`, `active`, `ready`, `online`, "
        "`requires`, `missing_connections`, `writes_tables`, `schedules` "
        "(`id`, `status`, `cron`, `every_seconds`)."
    )
    response_actions: list[dict[str, Any]] = Field(
        description="`ref`, title/description, workflow/revert aliases, "
        "classification, `installed`/`active`/`ready`, `requires`, "
        "`missing_connections`."
    )
    tables: list[dict[str, Any]] = Field(
        description="`name`, `columns`, `filled_by` (workflows)."
    )
    model: ModelStatusRead
    install: InstallStatusRead


class MCPContentPackInstallResult(BaseModel):
    version: str
    install: InstallStatusRead


def _content_pack_status(status: ContentPackRead) -> MCPContentPackStatus:
    def dump(items: Sequence[BaseModel]) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in items]

    return MCPContentPackStatus(
        version=status.version,
        categories=status.categories,
        connections=dump(status.connections),
        skills=dump(status.skills),
        agents=dump(status.agents),
        workflows=dump(status.workflows),
        response_actions=dump(status.response_actions),
        tables=dump(status.tables),
        model=status.model,
        install=status.install,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_content_pack_status(workspace_id: uuid.UUID) -> MCPContentPackStatus:
    """Get built-in SOC pack status.

    Shows default-environment connection readiness (`status` differs from
    advisory `last_test`), ready agents/workflows/response actions, installed
    IDs (`install.*_ids`, keyed by slug, alias, or name), lowest deployed
    version (`install.installed_version`), and managed-rollout status
    (`has_managed_target`). Available when the built-in content pack ships with
    this deployment. Requires `agent:read`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with ContentPackService.with_session(role=role) as svc:
            return _content_pack_status(await svc.get_status())
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ContentPackDisabledError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get content pack status", error=str(e))
        raise ToolError(f"Failed to get content pack status: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def install_content_pack(
    workspace_id: uuid.UUID,
) -> MCPContentPackInstallResult:
    """Install or upgrade the built-in SOC content pack and return the installed resource IDs.

    Creates the built-in skills, agents, workflows (default schedules start
    paused), response actions, and tables atomically as Tracecat-managed resources. Running it
    again upgrades pack-owned rows to a newer pack version and keeps
    customer-added skill bindings and user-enabled schedules. A name collision
    with a non-pack resource fails with nothing written. Built-in agents use
    the workspace or organization default model at run time. Single-tenant
    deployments apply the pack on API startup to untouched workspaces;
    multi-tenant deployments only upgrade workspaces that already have pack
    resources. Refuses workspaces owned by managed rollouts. Call
    `get_content_pack_status` afterwards for what is ready.
    Requires `agent:create`, `agent:update`, `table:create`,
    `table:update`, `workflow:create`, `workflow:update`, `schedule:create`
    and `schedule:update`.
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
            status = await svc.install()
        return MCPContentPackInstallResult(
            version=status.version, install=status.install
        )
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


class MCPConnectionTestResult(BaseModel):
    outcome: ConnectionTestOutcome
    definitive_auth_failure: bool
    http_status: int | None
    message: str
    tested_at: datetime


@mcp.tool(annotations=_EXECUTES)
async def test_content_pack_connection(
    workspace_id: uuid.UUID,
    connection_id: Annotated[
        str,
        Field(description="A `connections[].id` from `get_content_pack_status`."),
    ],
    auth_id: Annotated[
        str | None,
        Field(
            description="The connection's `auth[].id` to test; omit to let "
            "Tracecat pick a complete one."
        ),
    ] = None,
    persist: Annotated[
        bool,
        Field(description="Record the result as the connection's `last_test`."),
    ] = True,
) -> MCPConnectionTestResult:
    """Check that a content pack connection's saved credentials work against the vendor.

    Sends one cheap read-only request (or an OAuth2 token exchange) to the
    vendor using the credentials and settings saved in the `default`
    environment. The result is advisory: it never changes a connection's
    `status` or whether skills, agents or workflows are ready. `outcome`
    `not_configured` means nothing usable is saved yet;
    `definitive_auth_failure` means the vendor rejected the credentials
    rather than failing for another reason. Requires `secret:update` and
    `variable:update`; refused when the built-in content pack is unavailable on
    this deployment.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "secret:update", "variable:update")
        request = ConnectionTestRequest(auth_id=auth_id, persist=persist)
        async with ContentPackService.with_session(role=role) as svc:
            result = await svc.test_connection(connection_id, request)
        return MCPConnectionTestResult(
            outcome=result.outcome,
            definitive_auth_failure=result.definitive_auth_failure,
            http_status=result.http_status,
            message=result.message,
            tested_at=result.tested_at,
        )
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
        tags=variable.tags,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_variable(
    workspace_id: uuid.UUID,
    variable_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> VariableResponse:
    """Get a workspace variable with its values and tags, by name.

    Requires `variable:read`; the read is audited.
    """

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
    except TracecatNotFoundError:
        raise ToolError(
            f"Variable {variable_name!r} not found in environment {environment!r}; "
            "call list_variables for the names that exist"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get variable", error=str(e))
        raise ToolError(f"Failed to get variable: {e}") from None


@mcp.tool(annotations=_ADDITIVE)
async def create_variable(
    workspace_id: uuid.UUID,
    name: Annotated[
        str,
        Field(
            description="Lowercase letters, digits and underscores; workflows read it as "
            "`${{ VARS.<name>.<key> }}`."
        ),
    ],
    values: Annotated[
        dict[str, Any],
        Field(description="At least one key; values may be any JSON."),
    ],
    description: str | None = None,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    tags: dict[str, str] | None = None,
) -> VariableResponse:
    """Create a workspace variable for non-secret configuration.

    Values are stored unencrypted, so never put credentials in a variable;
    those belong in workspace secrets. Requires `variable:create`. The
    returned `values` is empty unless the caller also has `variable:read`.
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
            f"Variable {name!r} already exists in environment {environment!r}; "
            "use update_variable to change it"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to create variable", error=str(e))
        raise ToolError(f"Failed to create variable: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def update_variable(
    workspace_id: uuid.UUID,
    variable_name: Annotated[str, Field(description="Current name.")],
    environment: Annotated[
        str, Field(description="Environment the variable is in now.")
    ] = DEFAULT_SECRETS_ENVIRONMENT,
    new_name: str | None = None,
    description: str | None = None,
    values: Annotated[
        dict[str, Any] | None,
        Field(description="Replaces every key; needs at least one."),
    ] = None,
    tags: Annotated[
        dict[str, str] | None, Field(description="Replaces all tags.")
    ] = None,
    new_environment: Annotated[
        str | None, Field(description="Moves the variable to this environment.")
    ] = None,
) -> VariableResponse:
    """Update a workspace variable; omitted fields stay unchanged.

    `values` replaces the whole key set, so call `get_variable` first and
    send every key you want to keep. Renaming breaks workflows that still
    reference `${{ VARS.<old name>... }}`. Requires `variable:update`.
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
            raise ToolError(
                "No fields to update; pass at least one of new_name, description, "
                "values, tags or new_environment"
            )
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
            f"Variable {variable_name!r} not found in environment {environment!r}; "
            "call list_variables for the names that exist"
        ) from None
    except IntegrityError:
        raise ToolError(
            "A variable with that name already exists in the target environment; "
            "choose another new_name or new_environment"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to update variable", error=str(e))
        raise ToolError(f"Failed to update variable: {e}") from None


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_variable(
    workspace_id: uuid.UUID,
    variable_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> MCPMessageResponse:
    """Permanently delete a workspace variable from one environment.

    Workflows that still reference `${{ VARS.<name>... }}` fail to resolve it
    afterwards. Requires `variable:delete`.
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
            f"Variable {variable_name!r} not found in environment {environment!r}; "
            "call list_variables for the names that exist"
        ) from None
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to delete variable", error=str(e))
        raise ToolError(f"Failed to delete variable: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_secrets_metadata(
    workspace_id: uuid.UUID,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[SecretMetadataResponse]:
    """List one environment's workspace secrets: names, types, key names and tags, never values.

    Use it to check that the secret an action needs exists with the expected
    keys (workflows read them as `${{ SECRETS.<name>.<KEY> }}`). Secret
    values cannot be read or written through MCP. Requires `secret:read`.
    """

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


@mcp.tool(annotations=_READ_ONLY)
async def get_secret_metadata(
    workspace_id: uuid.UUID,
    secret_name: str,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> SecretMetadataResponse:
    """Get one workspace secret's type, key names and tags by name, never its values.

    Requires `secret:read`; the read is audited.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SecretsService.with_session(role=role) as svc:
            try:
                secret = await svc.read_secret_by_name(
                    secret_name, environment=environment
                )
            except TracecatNotFoundError:
                raise ToolError(
                    f"Secret {secret_name!r} not found in environment "
                    f"{environment!r}; call list_secrets_metadata for the names "
                    "that exist"
                ) from None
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


@mcp.tool(annotations=_READ_ONLY)
async def get_slack_udf_channel_bot_auth(
    workspace_id: uuid.UUID,
) -> SlackChannelBotUdfAuthRead:
    """Get whether default-environment Slack UDFs are backed by a Slack channel bot.

    Returns non-sensitive metadata (selected bot ID, app owner, status, active state,
    and default agent), never token values. Requires `secret:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "secret:read")
        async with get_async_session_context_manager() as session:
            return await get_slack_udf_bot_auth(session, role)
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to get Slack UDF channel bot auth", error=str(e))
        raise ToolError(f"Failed to get Slack UDF channel bot auth: {e}") from None


@mcp.tool(annotations=_IDEMPOTENT)
async def set_slack_udf_channel_bot_auth(
    workspace_id: uuid.UUID,
    bot_id: uuid.UUID | None = None,
) -> SlackChannelBotUdfAuthRead:
    """Select or clear the active Slack channel bot used for default-env Slack UDF auth.

    When set, the bot's OAuth token takes precedence over the workspace `slack` secret
    in the `default` environment. Pass `bot_id=None` to disable and fall back to the
    `slack` secret. Requires `agent:update` and `secret:update`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update", "secret:update")
        async with get_async_session_context_manager() as session:
            await check_entitlement(session, role, Entitlement.AGENT_CHANNELS_PREVIEW)
            result = await set_slack_udf_bot_auth(session, role, bot_id)
            await session.commit()
            return result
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
        logger.error("Failed to update Slack UDF channel bot auth", error=str(e))
        raise ToolError(f"Failed to update Slack UDF channel bot auth: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_mcp_integrations(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(
            description="Case-insensitive substring of `name`, `slug` or `description`."
        ),
    ] = None,
) -> list[IntegrationMCPItem]:
    """List the workspace's external MCP server integrations, all in one response.

    Pass an `id` in `mcp_integration_ids` of `create_agent_preset` or
    `update_agent_preset` to give an agent that server's tools. `timeout` is
    in seconds; `tunnel_id` is the tunnel the server is reached through.
    Requires `integration:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "integration:read")
        items = await _list_mcp_integrations(role)
        if search is not None:
            search_norm = search.strip().lower()
            if search_norm:
                items = [
                    item
                    for item in items
                    if search_norm in item.name.lower()
                    or search_norm in item.slug.lower()
                    or (
                        item.description is not None
                        and search_norm in item.description.lower()
                    )
                ]
        return items
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list MCP integrations", error=str(e))
        raise ToolError(f"Failed to list MCP integrations: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_oauth_providers(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None,
        Field(
            description="Case-insensitive substring of `provider_id`, `name` or "
            "`description`."
        ),
    ] = None,
    configured_only: Annotated[
        bool,
        Field(description="Leave out providers that are `not_configured`."),
    ] = False,
) -> list[OAuthProviderInventoryItem]:
    """List every OAuth provider (built-in and custom) with its workspace connection status, in one response.

    Use it to check that the OAuth integration an action needs is
    `connected` before running it. `integration_status` is workspace-wide:
    the most advanced state any member reached, per provider and grant type.
    `configured` has client credentials but no token yet; `reauth_required`
    needs a user to reconnect in the UI. Requires `integration:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "integration:read")
        items = await _list_oauth_providers(role)
        if configured_only:
            items = [
                item
                for item in items
                if item.integration_status is not IntegrationStatus.NOT_CONFIGURED
            ]
        if search is not None:
            search_norm = search.strip().lower()
            if search_norm:
                items = [
                    item
                    for item in items
                    if search_norm in item.provider_id.lower()
                    or search_norm in item.name.lower()
                    or (
                        item.description is not None
                        and search_norm in item.description.lower()
                    )
                ]
        return items
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list OAuth providers", error=str(e))
        raise ToolError(f"Failed to list OAuth providers: {e}") from None


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_models(
    workspace_id: uuid.UUID,
    provider: Annotated[
        str | None,
        Field(description="Exact provider, case-insensitive, e.g. 'anthropic'."),
    ] = None,
    search: Annotated[
        str | None,
        Field(
            description=(
                "Case-insensitive substring of `model_name` or `model_provider`."
            )
        ),
    ] = None,
) -> MCPAgentModelListResponse:
    """List the LLM models a workspace may use in agent presets and AI actions.

    Pass an item's `model_name` and `model_provider` to `create_agent_preset`
    or `update_agent_preset`. `default_model` is the workspace default and
    ignores the filters. Requires `agent:read`.
    """
    try:
        resolved_workspace_id, role = await _resolve_workspace_role(workspace_id)
        async with AgentModelAccessService.with_session(role=role) as access_svc:
            result = await access_svc.list_workspace_models(resolved_workspace_id)

        default_id = result.default_catalog_id
        all_items = [
            MCPAgentModelItem(
                model_provider=item.model_provider,
                model_name=item.model_name,
                is_default=(default_id is not None and item.id == default_id),
                reasoning_levels=(
                    [level.value for level in item.reasoning_levels]
                    if item.reasoning_levels is not None
                    else None
                ),
                default_reasoning_level=item.default_reasoning_level.value,
                context_window_warning=(
                    item.context_window_warning.model_dump(mode="json")
                    if item.context_window_warning is not None
                    else None
                ),
                lifecycle=(
                    item.lifecycle.model_dump(mode="json")
                    if item.lifecycle is not None
                    else None
                ),
            )
            for item in result.items
        ]
        default_item = next((item for item in all_items if item.is_default), None)
        default_model = (
            MCPAgentModelRef(
                model_provider=default_item.model_provider,
                model_name=default_item.model_name,
            )
            if default_item is not None
            else None
        )

        items = all_items
        if provider is not None:
            provider_norm = provider.strip().lower()
            if provider_norm:
                items = [
                    item
                    for item in items
                    if item.model_provider.lower() == provider_norm
                ]
        if search is not None:
            search_norm = search.strip().lower()
            if search_norm:
                items = [
                    item
                    for item in items
                    if search_norm in item.model_name.lower()
                    or search_norm in item.model_provider.lower()
                ]
        return MCPAgentModelListResponse(
            items=items,
            default_model=default_model,
            has_org_default=result.has_org_default,
            workspace_subset_disabled=result.workspace_subset_disabled,
        )
    except ToolError:
        raise
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except ValueError as e:
        raise ToolError(str(e)) from e
    except Exception as e:
        logger.error("Failed to list agent models", error=str(e))
        raise ToolError(f"Failed to list agent models: {e}") from None


_PRESET_USE_IN_CHAT_DESCRIPTION = (
    "Make the preset selectable in workspace chat. Set only when the user "
    "explicitly asks."
)
_PRESET_OUTPUT_TYPE_DESCRIPTION = (
    "Structured output: 'str', 'int', 'float', 'bool', a 'list[...]' of one, "
    "or a JSON Schema object. Omit unless the user asks for structured output."
)
_PRESET_ACTIONS_DESCRIPTION = (
    "Registry actions the agent may call (see `list_actions`)."
)
_PRESET_NAMESPACES_DESCRIPTION = (
    "Action-name prefixes, e.g. 'tools.slack'. Registry tools outside these "
    "prefixes are blocked, including ones an attached skill grants; blocked "
    "names are returned in `tool_policy.blocked_tools`. MCP tools are unaffected."
)
_PRESET_TOOL_APPROVALS_DESCRIPTION = (
    "Tool name -> whether each call needs human approval."
)
_PRESET_TOOL_TUNNELS_DESCRIPTION = (
    "Action name -> workspace tunnel name (see `list_tunnels`), for actions "
    "that reach private hosts."
)
_PRESET_MCP_INTEGRATION_IDS_DESCRIPTION = "IDs from `list_mcp_integrations`."
_PRESET_REASONING_EFFORT_DESCRIPTION = (
    "Runs as the nearest lower level the model supports. Create default: medium."
)
_PRESET_SKILLS_DESCRIPTION = (
    "Published skills as `{skill_id}` (see `list_skills`). The latest "
    "published version always runs."
)
_PRESET_SUBAGENTS_DESCRIPTION = (
    "Presets to delegate to, as `{preset, name?, description?, max_turns?, "
    "preset_version?}`: `preset` is the child slug, `name` its alias. Omit "
    "`preset_version` (latest runs) unless the user asks to pin one. A child "
    "cannot have subagents of its own."
)
_PRESET_RESOURCE_BINDINGS_DESCRIPTION = (
    "Tables and cases the agent gets pinned tools for, as `{kind: table|case, "
    "resource_id, access: read|write}` (see `list_tables`, `search_cases`). "
    "Needs `table:read`/`case:read`, plus `:update` for write."
)
_PRESET_NOT_FOUND_HINT = "Call list_agent_presets for valid slugs."

# Nested preset values are declared as plain objects because their typed
# schemas inline thousands of characters into each tool schema. Inputs are
# still validated by the service schemas before anything is written, and
# outputs are dumped from the backend read schemas.
type _PresetObject = dict[str, Any]
_ATTACHED_SUBAGENTS_ADAPTER: TypeAdapter[list[AttachedSubagentRef]] = TypeAdapter(
    list[AttachedSubagentRef]
)
# Resolved keys `get_agent_preset` returns that the write schemas reject.
_PRESET_SUBAGENT_READ_ONLY_KEYS = frozenset({"preset_id", "preset_version_id"})
_PRESET_RESOURCE_BINDING_READ_ONLY_KEYS = frozenset({"name", "tools"})


def _preset_writable_entries(
    entries: list[_PresetObject] | None, read_only_keys: frozenset[str]
) -> list[_PresetObject] | None:
    """Drop read-only keys so `get_agent_preset` entries can be sent back."""
    if entries is None:
        return None
    return [
        {key: value for key, value in entry.items() if key not in read_only_keys}
        for entry in entries
    ]


class AgentPresetWriteResponse(BaseModel):
    """Identifiers and resolved model of a created or updated agent preset."""

    id: uuid.UUID
    slug: str
    name: str
    current_version_id: uuid.UUID | None
    inherit_default_model: bool
    model_provider: str | None
    model_name: str | None
    reasoning_effort: str | None
    context_window_warning: str | None


def _agent_preset_write_response(preset: AgentPresetRead) -> AgentPresetWriteResponse:
    warning = preset.context_window_warning
    return AgentPresetWriteResponse(
        id=preset.id,
        slug=preset.slug,
        name=preset.name,
        current_version_id=preset.current_version_id,
        inherit_default_model=preset.inherit_default_model,
        model_provider=preset.model_provider,
        model_name=preset.model_name,
        reasoning_effort=(
            preset.reasoning_effort.value
            if preset.reasoning_effort is not None
            else None
        ),
        context_window_warning=warning.message if warning is not None else None,
    )


@mcp.tool(annotations=_ADDITIVE)
async def create_agent_preset(
    workspace_id: uuid.UUID,
    name: str,
    slug: Annotated[
        str | None, Field(description="Defaults to a slug derived from `name`.")
    ] = None,
    description: str | None = None,
    use_in_chat: Annotated[
        bool | None, Field(description=_PRESET_USE_IN_CHAT_DESCRIPTION)
    ] = None,
    instructions: Annotated[str | None, Field(description="System prompt.")] = None,
    inherit_default_model: Annotated[
        bool | None,
        Field(
            description=(
                "Resolve the workspace/organization default model at run time "
                "instead of storing one. Excludes model_name, model_provider, "
                "and base_url. Requires the built-in content pack to be "
                "available on this deployment."
            )
        ),
    ] = None,
    model_name: Annotated[
        str | None,
        Field(
            description=(
                "From `list_agent_models`, with `model_provider`. Omit both to "
                "store the current default model."
            )
        ),
    ] = None,
    model_provider: str | None = None,
    base_url: str | None = None,
    output_type: Annotated[
        str | _PresetObject | None,
        Field(description=_PRESET_OUTPUT_TYPE_DESCRIPTION),
    ] = None,
    actions: Annotated[
        list[str] | None, Field(description=_PRESET_ACTIONS_DESCRIPTION)
    ] = None,
    namespaces: Annotated[
        list[str] | None, Field(description=_PRESET_NAMESPACES_DESCRIPTION)
    ] = None,
    tool_approvals: Annotated[
        dict[str, bool] | None, Field(description=_PRESET_TOOL_APPROVALS_DESCRIPTION)
    ] = None,
    tool_tunnels: Annotated[
        dict[str, str] | None, Field(description=_PRESET_TOOL_TUNNELS_DESCRIPTION)
    ] = None,
    mcp_integration_ids: Annotated[
        list[str] | None, Field(description=_PRESET_MCP_INTEGRATION_IDS_DESCRIPTION)
    ] = None,
    retries: Annotated[
        int | None, Field(description="Model request retries; create default 3.")
    ] = None,
    reasoning_effort: Annotated[
        ReasoningLevel | None,
        Field(description=_PRESET_REASONING_EFFORT_DESCRIPTION),
    ] = None,
    enable_internet_access: bool | None = None,
    skills: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_SKILLS_DESCRIPTION),
    ] = None,
    subagents: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_SUBAGENTS_DESCRIPTION),
    ] = None,
    resource_bindings: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_RESOURCE_BINDINGS_DESCRIPTION),
    ] = None,
) -> AgentPresetWriteResponse:
    """Create an agent preset: a saved agent with a model, instructions, and tools.

    Tools come from `actions`, `mcp_integration_ids`, `resource_bindings`, and
    attached skills. Returns the new preset's identifiers and resolved model;
    call `get_agent_preset` for the full configuration and `run_agent_preset`
    to try it. Requires `agent:create`.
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
            "enable_internet_access": enable_internet_access,
            "skills": skills,
            "resource_bindings": _preset_writable_entries(
                resource_bindings, _PRESET_RESOURCE_BINDING_READ_ONLY_KEYS
            ),
            "agents": (
                AgentSubagentsConfig(
                    subagents=list(
                        _ATTACHED_SUBAGENTS_ADAPTER.validate_python(
                            _preset_writable_entries(
                                subagents, _PRESET_SUBAGENT_READ_ONLY_KEYS
                            )
                        )
                    )
                )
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
        return _agent_preset_write_response(preset_read)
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


@mcp.tool(annotations=_IDEMPOTENT)
async def update_agent_preset(
    workspace_id: uuid.UUID,
    preset_slug: str,
    name: str | None = None,
    slug: Annotated[str | None, Field(description="New slug.")] = None,
    description: str | None = None,
    use_in_chat: Annotated[
        bool | None, Field(description=_PRESET_USE_IN_CHAT_DESCRIPTION)
    ] = None,
    instructions: Annotated[str | None, Field(description="System prompt.")] = None,
    inherit_default_model: Annotated[
        bool | None,
        Field(
            description=(
                "True drops the stored model and resolves the "
                "workspace/organization default at run time (needs the "
                "built-in content pack to be available on this deployment; "
                "excludes model_name, "
                "model_provider, and base_url). False keeps or sets a stored "
                "model."
            )
        ),
    ] = None,
    model_name: Annotated[
        str | None,
        Field(description="From `list_agent_models`; pass with `model_provider`."),
    ] = None,
    model_provider: str | None = None,
    base_url: str | None = None,
    output_type: Annotated[
        str | _PresetObject | None,
        Field(description=_PRESET_OUTPUT_TYPE_DESCRIPTION),
    ] = None,
    clear_output_type: Annotated[
        bool, Field(description="Remove `output_type` so the agent returns text.")
    ] = False,
    actions: Annotated[
        list[str] | None, Field(description=_PRESET_ACTIONS_DESCRIPTION)
    ] = None,
    namespaces: Annotated[
        list[str] | None, Field(description=_PRESET_NAMESPACES_DESCRIPTION)
    ] = None,
    tool_approvals: Annotated[
        dict[str, bool] | None, Field(description=_PRESET_TOOL_APPROVALS_DESCRIPTION)
    ] = None,
    tool_tunnels: Annotated[
        dict[str, str] | None, Field(description=_PRESET_TOOL_TUNNELS_DESCRIPTION)
    ] = None,
    mcp_integration_ids: Annotated[
        list[str] | None, Field(description=_PRESET_MCP_INTEGRATION_IDS_DESCRIPTION)
    ] = None,
    retries: Annotated[
        int | None, Field(description="Model request retries; create default 3.")
    ] = None,
    reasoning_effort: Annotated[
        ReasoningLevel | None,
        Field(description=_PRESET_REASONING_EFFORT_DESCRIPTION),
    ] = None,
    clear_reasoning_effort: Annotated[
        bool, Field(description="Reset `reasoning_effort` to the create default.")
    ] = False,
    enable_internet_access: bool | None = None,
    skills: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_SKILLS_DESCRIPTION),
    ] = None,
    subagents: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_SUBAGENTS_DESCRIPTION),
    ] = None,
    resource_bindings: Annotated[
        list[_PresetObject] | None,
        Field(description=_PRESET_RESOURCE_BINDINGS_DESCRIPTION),
    ] = None,
) -> AgentPresetWriteResponse:
    """Update an agent preset's configuration, identified by its current slug.

    Omitted fields stay unchanged. List and map fields (`actions`,
    `tool_approvals`, `skills`, `subagents`, `resource_bindings`, ...) replace
    the stored value; pass an empty one to clear it. When re-sending
    `subagents`, drop any `preset_version` the user did not ask to pin. No
    update is needed after `publish_skill`. Approvals for resource and channel
    tools go in `tool_approvals`, keyed by the tool `name` that
    `get_agent_preset` reports. Returns the preset's identifiers and resolved
    model. Requires `agent:update`.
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
            "enable_internet_access": enable_internet_access,
            "skills": skills,
            "resource_bindings": _preset_writable_entries(
                resource_bindings, _PRESET_RESOURCE_BINDING_READ_ONLY_KEYS
            ),
            "agents": (
                AgentSubagentsConfig(
                    subagents=list(
                        _ATTACHED_SUBAGENTS_ADAPTER.validate_python(
                            _preset_writable_entries(
                                subagents, _PRESET_SUBAGENT_READ_ONLY_KEYS
                            )
                        )
                    )
                )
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
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
            updated_preset = await svc.update_preset(preset, params)
            updated_preset_read = await svc.build_preset_read(updated_preset)
        return _agent_preset_write_response(updated_preset_read)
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


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_tree(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Folder to list from; "/" is the workspace root.')
    ] = "/",
    depth: Annotated[
        int,
        Field(description="Folder levels to traverse: 1 is direct children, 0 all."),
    ] = 1,
    include_presets: bool = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> AgentTreeResponse:
    """List agent folders and the presets in them, as a flat list under a path.

    Use this to browse by folder or to see each preset's model and tags; use
    `list_agent_presets` for a plain slug list. Requires `agent:read` and the
    agent add-ons entitlement.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def create_agent_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    parents: Annotated[
        bool, Field(description="Also create missing parent folders.")
    ] = False,
) -> AgentFolderCreatedResponse:
    """Create an agent folder for organizing presets; a no-op if it exists.

    Move presets into it with `move_agent_presets`. Requires `agent:create`
    and the agent add-ons entitlement.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def rename_agent_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    new_name: Annotated[str, Field(description='A single name without "/".')],
) -> FolderOperationResponse:
    """Rename an agent folder in place; use `move_agent_folder` to re-parent it.

    The folder's path and every descendant path change. Requires
    `agent:update` and the agent add-ons entitlement.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_agent_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    destination_parent_path: Annotated[
        str, Field(description='Existing folder to move under; "/" is the root.')
    ] = "/",
) -> FolderOperationResponse:
    """Move an agent folder, with its subfolders and presets, under a new parent.

    Requires `agent:update` and the agent add-ons entitlement.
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


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_agent_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    recursive: Annotated[
        bool,
        Field(
            description=(
                "False requires an empty folder. True also deletes subfolders "
                "and moves their presets to the workspace root."
            )
        ),
    ] = False,
) -> FolderDeleteResponse:
    """Delete an agent folder; presets are never deleted.

    Requires `agent:delete` and the agent add-ons entitlement.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_agent_presets(
    workspace_id: uuid.UUID,
    preset_slugs: list[str],
    destination_path: Annotated[
        str, Field(description='Existing folder path; "/" is the workspace root.')
    ] = "/",
    dry_run: Annotated[
        bool, Field(description="Validate and report without moving anything.")
    ] = False,
) -> AgentPresetMoveResponse:
    """Move agent presets into a folder, or out of one to the workspace root.

    Best-effort, not atomic: presets that fail are reported in `errors` and
    the rest still move. Requires `agent:update` and the agent add-ons
    entitlement.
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


@mcp.tool(annotations=_READ_ONLY)
async def list_skill_tree(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Folder to list from; "/" is the workspace root.')
    ] = "/",
    depth: Annotated[
        int,
        Field(description="Folder levels to traverse: 1 is direct children, 0 all."),
    ] = 1,
    include_skills: Annotated[
        bool, Field(description="False returns folders only.")
    ] = True,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> SkillTreeResponse:
    """Browse skill folders and the skills inside them as one flat list.

    Use this to find a skill by location or to get folder paths for the skill
    folder tools; use `list_skills` for every skill regardless of folder.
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
                skill_id=payload["id"],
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


@mcp.tool(annotations=_IDEMPOTENT)
async def create_skill_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    parents: Annotated[
        bool, Field(description="Also create missing parent folders.")
    ] = False,
) -> SkillFolderCreatedResponse:
    """Create a folder for organizing skills.

    An existing folder is returned with `already_existed` true. Put skills in
    it with `move_skills`.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def rename_skill_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    new_name: Annotated[str, Field(description='A single name without "/".')],
) -> FolderOperationResponse:
    """Rename a skill folder in place.

    Its path and every descendant folder path change; use `move_skill_folder`
    to change the parent instead.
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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_skill_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    destination_parent_path: Annotated[
        str, Field(description='Existing folder to move under; "/" is the root.')
    ] = "/",
) -> FolderOperationResponse:
    """Move a skill folder, with its subfolders and skills, under a new parent."""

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


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_skill_folder(
    workspace_id: uuid.UUID,
    path: Annotated[
        str, Field(description='Absolute folder path, e.g. "/security/triage/".')
    ],
    recursive: Annotated[
        bool,
        Field(
            description="False requires an empty folder. True also deletes "
            "subfolders and moves their skills to the workspace root."
        ),
    ] = False,
) -> FolderDeleteResponse:
    """Delete a skill folder. Skills are never deleted."""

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


@mcp.tool(annotations=_IDEMPOTENT)
async def move_skills(
    workspace_id: uuid.UUID,
    skill_slugs: Annotated[
        list[str],
        Field(description="`slug` from `list_skills` or `skill_slug` from the tree."),
    ],
    destination_path: Annotated[
        str, Field(description='Existing folder path; "/" is the workspace root.')
    ] = "/",
    dry_run: Annotated[
        bool, Field(description="Validate and report without moving anything.")
    ] = False,
) -> SkillMoveResponse:
    """Move skills into a folder, or back to the workspace root.

    Not atomic: each skill moves on its own, and failures are listed in
    `errors` while the others still move. Tracecat-managed skills cannot move.
    """

    try:
        if not skill_slugs:
            raise ToolError("skill_slugs must list at least one skill slug")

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


class SkillTagItem(BaseModel):
    # Tag on a skill.
    id: uuid.UUID
    name: str
    ref: str
    color: str | None = Field(default=None)


class SkillSummary(BaseModel):
    # Skill list item.
    id: uuid.UUID
    name: str
    slug: str
    description: str | None = Field(default=None)
    current_version_id: uuid.UUID | None = Field(default=None)
    folder_id: uuid.UUID | None = Field(default=None)
    tags: list[SkillTagItem] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


@mcp.tool(annotations=_READ_ONLY)
async def list_skills(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[SkillSummary]:
    """List every skill in the workspace, most recently updated first.

    Use this to get the `id` that the other skill tools and agent preset
    `skills` take, and the `slug` that `move_skills` takes. A skill without a
    `current_version_id` is unpublished and cannot be attached to a preset.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillService.with_session(role=role) as svc:
            page = await svc.list_skills(
                CursorPaginationParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                )
            )
            return MCPPaginatedResponse[SkillSummary](
                items=[
                    SkillSummary(
                        id=skill.id,
                        name=skill.name,
                        slug=skill.slug,
                        description=skill.description,
                        current_version_id=skill.current_version_id,
                        folder_id=skill.folder_id,
                        tags=[
                            SkillTagItem(
                                id=tag.id, name=tag.name, ref=tag.ref, color=tag.color
                            )
                            for tag in skill.tags
                        ],
                        created_at=skill.created_at,
                        updated_at=skill.updated_at,
                    )
                    for skill in page.items
                ],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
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


class SkillFileItem(BaseModel):
    # File in a skill draft or published version.
    path: str
    sha256: str
    size_bytes: int
    content_type: str


class SkillDraftResponse(BaseModel):
    # Mutable draft of a skill: its file manifest and publish readiness.
    skill_id: uuid.UUID
    skill_name: str
    draft_revision: int
    name: str | None = Field(default=None, description="From SKILL.md frontmatter.")
    description: str | None = Field(default=None)
    files: list[SkillFileItem] = Field(default_factory=list)
    resources: dict[str, Any] | None = Field(
        default=None, description="SKILL.md `metadata.resources`: tables, cases."
    )
    is_publishable: bool
    validation_errors: list[SkillValidationErrorDetail] = Field(default_factory=list)


def _skill_draft_response(draft: SkillDraftRead) -> SkillDraftResponse:
    return SkillDraftResponse(
        skill_id=draft.skill_id,
        skill_name=draft.skill_name,
        draft_revision=draft.draft_revision,
        name=draft.name,
        description=draft.description,
        files=[
            SkillFileItem(
                path=file.path,
                sha256=file.sha256,
                size_bytes=file.size_bytes,
                content_type=file.content_type,
            )
            for file in draft.files
        ],
        resources=draft.resources.model_dump(mode="json")
        if draft.resources is not None
        else None,
        is_publishable=draft.is_publishable,
        validation_errors=draft.validation_errors,
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_skill(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    path: Annotated[
        str | None,
        Field(
            description="Draft file to read, e.g. `SKILL.md`; omit for the manifest."
        ),
    ] = None,
    ctx: Context | None = None,
) -> SkillDraftResponse | SkillDraftFileRead:
    """Get a skill's draft manifest, or read one draft file. Needs `agent:read`.

    Without `path`: every file's path, SHA-256 and size, plus `draft_revision`,
    declared `resources`, `is_publishable` and `validation_errors`, never file
    contents. Call it before replacing a draft to see what would be removed,
    and after a `draft_revision_conflict`.

    With `path`: small UTF-8 text comes back inline (`kind` `inline`). Anything
    else is a short-lived `download_url`; GET it to disk and never read the
    bytes into context. Reading a file needs the remote (HTTP) MCP transport.
    Use `prepare_skill_download` for the whole draft.
    """

    if path is None:
        try:
            _, role = await _resolve_workspace_role(workspace_id)
            check_scopes(role, "agent:read")
            async with SkillService.with_session(role=role) as svc:
                draft = await svc.get_draft(skill_id)
                if draft is None:
                    raise ToolError(
                        f"Skill '{skill_id}' not found; get IDs from `list_skills`"
                    )
                return _skill_draft_response(draft)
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
                raise ToolError(
                    f"Draft file '{path}' not found for skill '{skill_id}'; call "
                    "`get_skill` without `path` to list the draft's files"
                )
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


class MCPSkillVersionSummary(BaseModel):
    id: uuid.UUID
    version: int
    name: str
    description: str | None = Field(default=None)
    file_count: int
    total_size_bytes: int
    manifest_sha256: str
    created_at: datetime


class MCPSkillVersion(MCPSkillVersionSummary):
    files: list[SkillFileItem] = Field(default_factory=list)


@mcp.tool(annotations=_READ_ONLY)
async def list_skill_versions(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[MCPSkillVersionSummary]:
    """List a skill's published versions, newest first. Needs `agent:read`.

    Each `publish_skill` adds an immutable version; agent presets pin one.
    The skill's `current_version_id` from `list_skills` is the live one. Read
    a version's files with `get_skill_version`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with SkillService.with_session(role=role) as svc:
            if await svc.get_skill(skill_id) is None:
                raise ToolError(
                    f"Skill '{skill_id}' not found; get IDs from `list_skills`"
                )
            page = await svc.list_versions(
                skill_id=skill_id,
                params=CursorPaginationParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                ),
            )
        return MCPPaginatedResponse[MCPSkillVersionSummary](
            items=[
                MCPSkillVersionSummary.model_validate(item, from_attributes=True)
                for item in page.items
            ],
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _service_tool_error(e, "list skill versions") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_skill_version(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    version_id: Annotated[
        uuid.UUID, Field(description="`id` from `list_skill_versions`.")
    ],
    path: Annotated[
        str | None,
        Field(description="File to read, e.g. `SKILL.md`; omit for the manifest."),
    ] = None,
    ctx: Context | None = None,
) -> MCPSkillVersion | SkillDraftFileRead:
    """Get a published skill version's file manifest, or read one of its
    files. Read-only; use `get_skill` for the editable draft. Needs
    `agent:read`.

    With `path`: small UTF-8 text comes back inline (`kind` `inline`);
    anything else is a short-lived `download_url` to GET to disk. Reading a
    file needs the remote (HTTP) MCP transport.
    """

    try:
        if path is not None:
            _require_remote_mcp_context(ctx, tool_name="get_skill_version")
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with SkillService.with_session(role=role) as svc:
            if path is None:
                version = await svc.get_version_read(
                    skill_id=skill_id, version_id=version_id
                )
                return MCPSkillVersion.model_validate(version.model_dump(mode="json"))
            version_file = await svc.get_version_file(
                skill_id=skill_id, version_id=version_id, path=path
            )
            if version_file is None:
                raise ToolError(
                    f"File '{path}' not found in skill version '{version_id}'; "
                    "call `get_skill_version` without `path` to list its files"
                )
            return version_file
    except Exception as e:
        raise _service_tool_error(e, "get skill version") from e


_SKILL_TAG_DESCRIPTION = "Tag `id` or `ref` from `list_skill_tags`."


async def _resolve_skill_tag(svc: SkillTagsService, tag: str) -> SkillTag:
    try:
        tag_id = uuid.UUID(tag)
    except ValueError:
        return await svc.get_tag_by_ref(tag)
    return await svc.get_tag(tag_id)


@mcp.tool(annotations=_READ_ONLY)
async def list_skill_tags(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[SkillTagItem]:
    """List the workspace's skill tag definitions. `list_skills` shows the
    tags on each skill. Needs `agent:read` and the agent add-ons entitlement,
    like every skill tag tool.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillTagsService.with_session(role=role) as svc:
            page = await svc.list_tags_paginated(
                CursorPaginationParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                )
            )
        return MCPPaginatedResponse[SkillTagItem](
            items=[
                SkillTagItem(id=tag.id, name=tag.name, ref=tag.ref, color=tag.color)
                for tag in page.items
            ],
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _service_tool_error(e, "list skill tags") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_skill_tag(
    workspace_id: uuid.UUID,
    name: str,
    color: Annotated[
        str | None, Field(description="Hex color such as `#ff0000`.")
    ] = None,
) -> SkillTagItem:
    """Create a skill tag definition, to attach to skills with
    `add_skill_tag`. Needs `agent:create`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillTagsService.with_session(role=role) as svc:
            tag = await svc.create_tag(TagCreate(name=name, color=color))
            return SkillTagItem(id=tag.id, name=tag.name, ref=tag.ref, color=tag.color)
    except Exception as e:
        raise _service_tool_error(e, "create skill tag") from e


@mcp.tool(annotations=_IDEMPOTENT)
async def add_skill_tag(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    tag: Annotated[str, Field(description=_SKILL_TAG_DESCRIPTION)],
) -> SkillTagItem:
    """Attach an existing skill tag to a skill; create it first with
    `create_skill_tag` if needed. Adding a tag the skill already has changes
    nothing. Needs `agent:update`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        # Resolving a tag by ref is unscoped in the service; check first.
        check_scopes(role, "agent:update")
        async with SkillTagsService.with_session(role=role) as svc:
            db_tag = await _resolve_skill_tag(svc, tag)
            await svc.add_skill_tag(skill_id, db_tag.id)
            return SkillTagItem(
                id=db_tag.id, name=db_tag.name, ref=db_tag.ref, color=db_tag.color
            )
    except Exception as e:
        raise _service_tool_error(e, "add skill tag") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def remove_skill_tag(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    tag: Annotated[str, Field(description=_SKILL_TAG_DESCRIPTION)],
) -> MCPMessageResponse:
    """Take a tag off a skill; the tag definition stays. Fails if the skill
    does not have the tag. Needs `agent:update`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        # Resolving a tag by ref is unscoped in the service; check first.
        check_scopes(role, "agent:update")
        async with SkillTagsService.with_session(role=role) as svc:
            db_tag = await _resolve_skill_tag(svc, tag)
            link = await svc.get_skill_tag(skill_id, db_tag.id)
            await svc.remove_skill_tag(link)
            return MCPMessageResponse(
                message=f"Skill tag {db_tag.ref} removed from skill {skill_id}"
            )
    except Exception as e:
        raise _service_tool_error(e, "remove skill tag") from e


class SkillDownloadResponse(BaseModel):
    # Short-lived download plan for every file in a skill draft.
    skill_id: uuid.UUID
    skill_name: str
    draft_revision: int
    files: list[SkillDownloadPreparedFile]


@mcp.tool(annotations=_READ_ONLY)
async def prepare_skill_download(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
    ctx: Context | None = None,
) -> SkillDownloadResponse:
    """Get short-lived download URLs for every file in a skill's draft.

    Use it to copy a whole skill to disk: GET each `download_url` straight to
    a file and check its SHA-256; never read the bytes into context. Use
    `get_skill` for digests only or to read one small text file. Needs
    `agent:read` and the remote (HTTP) MCP transport.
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
                raise ToolError(
                    f"Skill '{skill_id}' not found; get IDs from `list_skills`"
                )
            return SkillDownloadResponse(
                skill_id=prepared.skill_id,
                skill_name=prepared.skill_name,
                draft_revision=prepared.draft_revision,
                files=prepared.files,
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
        logger.error("Failed to prepare skill download", error_type=type(e).__name__)
        raise ToolError(f"Failed to prepare skill download: {e}") from None


@mcp.tool(annotations=_ADDITIVE)
async def prepare_skill_upload(
    workspace_id: uuid.UUID,
    files: Annotated[
        list[SkillUploadFileMetadata],
        Field(
            description="Every file of the skill directory, with paths relative "
            "to its root; must include a root `SKILL.md`."
        ),
    ],
    skill_id: Annotated[
        uuid.UUID | None,
        Field(description="Skill whose draft to replace; omit to create a skill."),
    ] = None,
    name: Annotated[
        str | None,
        Field(
            description="Required to create: lowercase letters, digits and "
            "single hyphens, at most 64 characters. Omit with `skill_id`."
        ),
    ] = None,
    description: Annotated[
        str | None, Field(description="Create only; omit with `skill_id`.")
    ] = None,
    ctx: Context | None = None,
) -> SkillUploadPreparedResponse:
    """Start creating a skill, or replacing a skill's draft, from local files.

    Step 1 of 3, the only way to upload skill files. Pass file metadata only,
    never contents or base64. Then send each file's raw bytes to its
    `upload_url` with the returned `method` and `headers` before `expires_at`,
    and call `complete_skill_upload` with the returned `skill_id`,
    `base_revision`, and each file's `path` and `upload_id`. Creating twice
    with one `name` makes two skills. Needs `agent:update`, plus `agent:create`
    to create, and the remote (HTTP) MCP transport.

    SKILL.md frontmatter: declare the skill's tools in `metadata.tools`, and
    its tables and cases in `metadata.resources` as
    `{tables: [{name, access}], cases: [{id, access}]}`: tables by name
    (matched in the workspace that runs the skill), cases by UUID (this
    workspace only), `access` `read` (default) or `write`, at most 16 of
    each, no other keys.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="prepare_skill_upload")
        normalized_paths = _validate_staged_skill_files(files)
        creating = skill_id is None
        if creating and name is None:
            raise ToolError(
                "name is required when creating a skill; pass skill_id instead "
                "to replace an existing skill's draft"
            )
        if not creating and (name is not None or description is not None):
            raise ToolError(
                "name and description must be omitted when updating an existing "
                "skill; they are read from the uploaded SKILL.md frontmatter"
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


class SkillUploadCompletedResponse(BaseModel):
    # Draft state after a completed skill upload.
    skill_id: uuid.UUID
    skill_name: str
    draft_revision: int
    file_count: int
    is_publishable: bool
    validation_errors: list[SkillValidationErrorDetail] = Field(default_factory=list)


@mcp.tool(annotations=_DESTRUCTIVE)
async def complete_skill_upload(
    workspace_id: uuid.UUID,
    skill_id: Annotated[
        uuid.UUID, Field(description="`skill_id` from `prepare_skill_upload`.")
    ],
    base_revision: Annotated[
        int, Field(description="`base_revision` from `prepare_skill_upload`.")
    ],
    files: Annotated[
        list[SkillUploadedFile],
        Field(description="Every file's `path` and `upload_id` from the prepare call."),
    ],
    ctx: Context | None = None,
) -> SkillUploadCompletedResponse:
    """Replace a skill's draft with the files uploaded after `prepare_skill_upload`.

    Step 3 of 3: call it once every `upload_url` has received its bytes. The
    draft becomes exactly `files`; draft files not listed are removed. Fails
    with `draft_revision_conflict` if the draft changed since the prepare
    call. Does not publish: when `is_publishable` is true call `publish_skill`,
    otherwise fix `validation_errors` and upload again. `get_skill` returns
    the resulting manifest. Needs `agent:update` and the remote (HTTP) MCP
    transport.
    """

    try:
        _require_remote_mcp_context(ctx, tool_name="complete_skill_upload")
        normalized_paths = _validate_staged_skill_paths([file.path for file in files])
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with SkillService.with_session(role=role) as svc:
            draft = await svc.get_draft(skill_id)
            if draft is None:
                raise ToolError(
                    f"Skill '{skill_id}' not found; get IDs from `list_skills`"
                )
            if draft.draft_revision != base_revision:
                raise TracecatValidationError(
                    "Draft revision conflict: the draft changed since "
                    "`prepare_skill_upload`; review it with `get_skill`, then "
                    "retry with the current revision as `base_revision`",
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
            updated = await svc.patch_draft(
                skill_id=skill_id,
                params=SkillDraftPatch(
                    base_revision=base_revision,
                    operations=operations,
                ),
            )
            return SkillUploadCompletedResponse(
                skill_id=updated.skill_id,
                skill_name=updated.skill_name,
                draft_revision=updated.draft_revision,
                file_count=len(updated.files),
                is_publishable=updated.is_publishable,
                validation_errors=updated.validation_errors,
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


class SkillVersionResponse(BaseModel):
    # Published, immutable skill version.
    id: uuid.UUID
    skill_id: uuid.UUID
    version: int
    manifest_sha256: str
    file_count: int
    total_size_bytes: int
    name: str
    description: str | None = Field(default=None)
    created_at: datetime
    updated_at: datetime
    files: list[SkillFileItem] = Field(default_factory=list)


@mcp.tool(annotations=_ADDITIVE)
async def publish_skill(
    workspace_id: uuid.UUID,
    skill_id: Annotated[uuid.UUID, Field(description="`id` from `list_skills`.")],
) -> SkillVersionResponse:
    """Publish a skill's current draft as a new immutable version.

    The draft must be publishable (`is_publishable` from `get_skill` or
    `complete_skill_upload`). Only published skills can be attached to agent
    presets. Presets that already have this skill attached pick up the new
    version automatically on their next run; no `update_agent_preset` call is
    needed afterwards.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        async with SkillService.with_session(role=role) as svc:
            version = await svc.publish_skill(skill_id)
            return SkillVersionResponse(
                id=version.id,
                skill_id=version.skill_id,
                version=version.version,
                manifest_sha256=version.manifest_sha256,
                file_count=version.file_count,
                total_size_bytes=version.total_size_bytes,
                name=version.name,
                description=version.description,
                created_at=version.created_at,
                updated_at=version.updated_at,
                files=[
                    SkillFileItem(
                        path=file.path,
                        sha256=file.sha256,
                        size_bytes=file.size_bytes,
                        content_type=file.content_type,
                    )
                    for file in version.files
                ],
            )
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


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_presets(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetListItem]:
    """List the slugs and names of a workspace's agent presets.

    Pass a `slug` to `get_agent_preset` for its configuration or to
    `run_agent_preset` to run it; use `list_agent_tree` for folders, models,
    and tags.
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
    except ScopeDeniedError as e:
        required = ", ".join(e.required_scopes)
        raise ToolError(f"Missing required scope: {required}") from e
    except Exception as e:
        logger.error("Failed to list agent presets", error=str(e))
        raise ToolError(f"Failed to list agent presets: {e}") from None


class AgentPresetDetailResponse(BaseModel):
    """Full agent preset configuration for MCP callers."""

    id: uuid.UUID
    slug: str
    name: str
    description: str | None
    use_in_chat: bool
    folder_id: uuid.UUID | None
    current_version_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    instructions: str | None
    inherit_default_model: bool
    model_provider: str | None
    model_name: str | None
    catalog_id: uuid.UUID | None
    base_url: str | None
    output_type: str | _PresetObject | None
    actions: list[str] | None
    namespaces: list[str] | None
    tool_approvals: dict[str, bool] | None
    tool_tunnels: dict[str, str] | None
    mcp_integration_ids: list[str] | None
    retries: int
    reasoning_effort: str | None
    enable_internet_access: bool
    skills: list[_PresetObject] = Field(
        description="Each: skill_id, skill_version_id, skill_name, skill_version."
    )
    subagents: list[_PresetObject] = Field(
        description=(
            "Each: preset, preset_id, preset_version, preset_version_id (the "
            "version that runs), name, description, max_turns."
        )
    )
    resource_bindings: list[_PresetObject] = Field(
        description=(
            "Each: kind, resource_id, access, name, tools[]. Each tool: name, "
            "operation, access, action, requires_approval, rule_names."
        )
    )
    skill_resource_bindings: list[_PresetObject] = Field(
        description="Resources that attached skills declare; same shape."
    )
    tool_policy: _PresetObject = Field(
        description=(
            "Effective policy: actions, skill_actions, max_tools, "
            "requires_internet_access, has_approvals, blocked_tools, "
            "internet_sources."
        )
    )
    context_window_warning: _PresetObject | None
    channel_tools: list[_PresetObject] = Field(
        description=(
            "Tools granted by channel connections, per provider: provider, "
            "title, label, supersedes, tools[] (name, title, description, "
            "requires_approval as the default)."
        )
    )
    channel_tools_failed_plugins: list[str] = Field(
        description="Plugins whose tools could not be listed; `channel_tools` may miss them."
    )


@mcp.tool(annotations=_READ_ONLY)
async def get_agent_preset(
    workspace_id: uuid.UUID, preset_slug: str
) -> AgentPresetDetailResponse:
    """Get an agent preset's full configuration by slug.

    Field names match the `update_agent_preset` parameters, so values can be
    edited and sent back; it ignores the resolved keys (`preset_id`,
    `preset_version_id`, a binding's `name` and `tools`). `channel_tools` are not selected in `actions`; while
    connected, actions under a group's `supersedes` namespaces are left out at
    run time. To change approvals for channel or resource tools, set
    `tool_approvals` keyed by the tool's `name`. Requires `agent:read`.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
            preset_read = await svc.build_preset_read(preset)
            channel_tools = await svc.list_channel_tools(preset.id)
        data = preset_read.model_dump(mode="json")
        return AgentPresetDetailResponse(
            id=preset_read.id,
            slug=preset_read.slug,
            name=preset_read.name,
            description=preset_read.description,
            use_in_chat=preset_read.use_in_chat,
            folder_id=preset_read.folder_id,
            current_version_id=preset_read.current_version_id,
            created_at=preset_read.created_at,
            updated_at=preset_read.updated_at,
            instructions=preset_read.instructions,
            inherit_default_model=preset_read.inherit_default_model,
            model_provider=preset_read.model_provider,
            model_name=preset_read.model_name,
            catalog_id=preset_read.catalog_id,
            base_url=preset_read.base_url,
            output_type=preset_read.output_type,
            actions=preset_read.actions,
            namespaces=preset_read.namespaces,
            tool_approvals=preset_read.tool_approvals,
            tool_tunnels=preset_read.tool_tunnels,
            mcp_integration_ids=preset_read.mcp_integrations,
            retries=preset_read.retries,
            reasoning_effort=data["reasoning_effort"],
            enable_internet_access=preset_read.enable_internet_access,
            skills=data["skills"],
            subagents=data["agents"]["subagents"],
            resource_bindings=data["resource_bindings"],
            skill_resource_bindings=data["skill_resource_bindings"],
            tool_policy=data["tool_policy"],
            context_window_warning=data["context_window_warning"],
            channel_tools=[
                group.model_dump(mode="json") for group in channel_tools.groups
            ],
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


class MCPAgentPresetVersionSummary(BaseModel):
    id: uuid.UUID
    version: int
    created_at: datetime
    is_current: bool


class MCPAgentPresetVersion(MCPAgentPresetVersionSummary):
    # Free-form: the typed models cost thousands of schema characters.
    config: dict[str, Any] = Field(
        description="The version's settings, keyed like `get_agent_preset`."
    )
    diff: dict[str, Any] | None = Field(
        default=None,
        description="Set with `compare_to`: `scalar_changes`, `list_changes`, "
        "`tool_approval_changes`, `tool_tunnel_changes`, `skill_changes`, "
        "`instructions_changed` and `total_changes`, from `compare_to` to this "
        "version.",
    )


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_preset_versions(
    workspace_id: uuid.UUID,
    preset_slug: str,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[MCPAgentPresetVersionSummary]:
    """List an agent preset's saved versions, newest first.

    Every change to a preset's run settings saves an immutable version. Read
    or compare versions with `get_agent_preset_version`. Requires
    `agent:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
            page = await svc.list_versions(
                preset.id,
                CursorPaginationParams(
                    limit=_normalize_limit(
                        limit,
                        default=config.TRACECAT__LIMIT_DEFAULT,
                        max_limit=config.TRACECAT__LIMIT_CURSOR_MAX,
                    ),
                    cursor=cursor,
                ),
            )
            return MCPPaginatedResponse[MCPAgentPresetVersionSummary](
                items=[
                    MCPAgentPresetVersionSummary(
                        id=item.id,
                        version=item.version,
                        created_at=item.created_at,
                        is_current=item.id == preset.current_version_id,
                    )
                    for item in page.items
                ],
                next_cursor=page.next_cursor,
                prev_cursor=page.prev_cursor,
                has_more=page.has_more,
                has_previous=page.has_previous,
            )
    except Exception as e:
        raise _service_tool_error(e, "list agent preset versions") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_agent_preset_version(
    workspace_id: uuid.UUID,
    preset_slug: str,
    version_id: Annotated[
        uuid.UUID, Field(description="`id` from `list_agent_preset_versions`.")
    ],
    compare_to: Annotated[
        uuid.UUID | None,
        Field(description="Another version `id`; also return what changed."),
    ] = None,
) -> MCPAgentPresetVersion:
    """Read one saved version of an agent preset, optionally with a diff
    against another version. Read-only: `get_agent_preset` and
    `update_agent_preset` work on the current settings. Requires `agent:read`.
    """

    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:read")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
            version = await svc.get_active_version(
                preset_id=preset.id, version_id=version_id
            )
            if version is None:
                raise ToolError(
                    f"Agent preset version '{version_id}' not found. Call "
                    "list_agent_preset_versions for valid IDs."
                )
            diff: dict[str, Any] | None = None
            if compare_to is not None:
                other = await svc.get_active_version(
                    preset_id=preset.id, version_id=compare_to
                )
                if other is None:
                    raise ToolError(
                        f"Agent preset version '{compare_to}' not found. Call "
                        "list_agent_preset_versions for valid IDs."
                    )
                diff = (await svc.compare_versions(other, version)).model_dump(
                    mode="json"
                )
            version_read = await svc.build_version_read(version)
            return MCPAgentPresetVersion(
                id=version_read.id,
                version=version_read.version,
                created_at=version_read.created_at,
                is_current=version_read.id == preset.current_version_id,
                config=version_read.model_dump(
                    mode="json",
                    exclude={
                        "id",
                        "preset_id",
                        "workspace_id",
                        "version",
                        "created_at",
                        "updated_at",
                    },
                ),
                diff=diff,
            )
    except Exception as e:
        raise _service_tool_error(e, "get agent preset version") from e


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_preset_approver_options(
    workspace_id: uuid.UUID,
    search: Annotated[
        str | None, Field(description="Matches names, and emails for users.")
    ] = None,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetApproverRead]:
    """List the workspace users, groups, and roles that can be made approvers.

    Pass chosen entries' `kind` and `id` to `add_agent_preset_approvers`.
    Requires `agent:update`, `workspace:member:read`, and the RBAC add-ons
    entitlement.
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


@mcp.tool(annotations=_READ_ONLY)
async def list_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[AgentPresetApproverRead]:
    """List who may approve an agent preset's tool calls.

    An empty list means the default rule: anyone who may run the agent
    decides. Requires `agent:read` and the RBAC add-ons entitlement.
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
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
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


@mcp.tool(annotations=_IDEMPOTENT)
async def add_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    approvers: Annotated[
        list[AgentPresetApproverRef],
        Field(description="`kind` and `id` from `list_agent_preset_approver_options`."),
    ],
) -> list[AgentPresetApproverRead]:
    """Add approvers for an agent preset's tool calls; takes effect at once.

    Once any approver is listed, only listed approvers and workspace admins
    can decide the agent's tool calls. Already-listed approvers are ignored.
    Returns the approvers now listed. Requires `agent:update` and the RBAC
    add-ons entitlement.
    """
    try:
        params = AgentPresetApproversUpdate(approvers=approvers)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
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


@mcp.tool(annotations=_DESTRUCTIVE)
async def remove_agent_preset_approvers(
    workspace_id: uuid.UUID,
    preset_slug: str,
    approvers: Annotated[
        list[AgentPresetApproverRef],
        Field(description="`kind` and `id` from `list_agent_preset_approvers`."),
    ],
) -> str:
    """Remove approvers from an agent preset; takes effect at once.

    Approvers that are not listed are ignored. Removing the last one restores
    the default rule: anyone who may run the agent decides. Requires
    `agent:update` and the RBAC add-ons entitlement.
    """
    try:
        params = AgentPresetApproversUpdate(approvers=approvers)
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:update")
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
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


@mcp.tool(annotations=_EXECUTES)
async def run_agent_preset(
    workspace_id: uuid.UUID,
    preset_slug: str,
    prompt: str,
    timeout_seconds: Annotated[
        int, Field(description="Seconds to wait for the reply; clamped to 10-300.")
    ] = 120,
) -> str | AgentAwaitingApprovalResponse:
    """Run an agent preset once with a prompt and wait for its reply.

    Starts a new session on the preset's current version; the agent may call
    any tool configured on the preset or its skills, with real side effects.
    Returns the reply text, or `status="awaiting_approval"` with the pending
    tool calls when one needs a human decision in Tracecat.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "agent:execute")
        timeout = min(max(timeout_seconds, 10), 300)

        # Resolve preset
        async with AgentPresetService.with_session(role=role) as svc:
            preset = await svc.get_preset_by_slug(preset_slug)
            if not preset:
                raise ToolError(
                    f"Agent preset '{preset_slug}' not found. {_PRESET_NOT_FOUND_HINT}"
                )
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
    except ScopeDeniedError as e:
        raise ToolError(
            f"Missing required scope: {', '.join(e.required_scopes)}"
        ) from None
    except Exception as e:
        logger.error("Failed to run agent preset", error=str(e))
        raise ToolError(f"Failed to run agent preset: {e}") from None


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


class MCPTunnelTarget(BaseModel):
    host: str
    ports: list[int]


class MCPTunnel(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    provider: TunnelProvider
    endpoint: str | None
    client_id: str | None
    allowed_targets: list[MCPTunnelTarget]
    enabled: bool
    has_gateway_key: bool
    managed: bool
    created_at: datetime
    updated_at: datetime


class MCPTunnelEnrollment(BaseModel):
    enroll_code: str
    enroll_code_expires_at: datetime
    server: str
    ca_sha256: str
    docker_install_command: str | None
    kubernetes_install_command: str | None
    linux_install_command: str | None


class MCPNativeTunnelCreated(BaseModel):
    tunnel: MCPTunnel
    enrollment: MCPTunnelEnrollment


class MCPTunnelStatus(BaseModel):
    managed: bool
    site_online: bool | None
    gateway_ready: bool | None


def _mcp_tunnel(tunnel: TunnelRead) -> MCPTunnel:
    return MCPTunnel(
        id=tunnel.id,
        name=tunnel.name,
        description=tunnel.description,
        provider=tunnel.provider,
        endpoint=tunnel.endpoint,
        client_id=tunnel.client_id,
        allowed_targets=[
            MCPTunnelTarget(host=target.host, ports=target.ports)
            for target in tunnel.allowed_targets
        ],
        enabled=tunnel.enabled,
        has_gateway_key=tunnel.has_gateway_key,
        managed=tunnel.managed,
        created_at=tunnel.created_at,
        updated_at=tunnel.updated_at,
    )


def _mcp_tunnel_enrollment(enrollment: NativeTunnelEnrollment) -> MCPTunnelEnrollment:
    return MCPTunnelEnrollment(
        enroll_code=enrollment.enroll_code,
        enroll_code_expires_at=enrollment.enroll_code_expires_at,
        server=enrollment.server,
        ca_sha256=enrollment.ca_sha256,
        docker_install_command=enrollment.docker_install_command,
        kubernetes_install_command=enrollment.kubernetes_install_command,
        linux_install_command=enrollment.linux_install_command,
    )


_TUNNEL_ID_FIELD = Field(description="A tunnel `id` from `list_tunnels`.")


@mcp.tool(annotations=_READ_ONLY)
async def list_tunnels(
    workspace_id: uuid.UUID,
    limit: int = config.TRACECAT__LIMIT_DEFAULT,
    cursor: str | None = None,
) -> MCPPaginatedResponse[MCPTunnel]:
    """List the workspace's network tunnels with their full configuration, oldest first.

    A tunnel lets actions, agents and MCP integrations reach the hosts in
    `allowed_targets` inside a private network. Reference it by `name` in a
    workflow action's `tunnel` field and in an agent preset's `tool_tunnels`,
    and by `id` as an MCP integration's `tunnel_id`. `provider` is `native` (Tracecat's tunnel server; no
    `endpoint` or `client_id`) or `pangolin`; `managed` means Tracecat set up
    the Pangolin site. Call `get_tunnel_status` to see whether it is
    connected. Requires `tunnel:read` and, like every tunnel tool, the
    tunnels entitlement.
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
        return MCPPaginatedResponse[MCPTunnel](
            items=[
                _mcp_tunnel(TunnelRead.from_database(tunnel)) for tunnel in page.items
            ],
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )
    except Exception as e:
        raise _tunnel_tool_error(e, "list tunnels") from e


@mcp.tool(annotations=_READ_ONLY)
async def get_tunnel_status(
    workspace_id: uuid.UUID,
    tunnel_id: Annotated[uuid.UUID, _TUNNEL_ID_FIELD],
) -> MCPTunnelStatus:
    """Check whether a tunnel is connected, e.g. after installing its site agent.

    `site_online` is true while the site agent or connector is connected,
    and null for a Pangolin tunnel whose site Tracecat does not manage.
    `gateway_ready` says whether the Tracecat-run gateway has a ready pod;
    null for native tunnels, gateways run outside Tracecat, or one not
    created yet. Requires `tunnel:read` and the tunnels entitlement.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:read")
        async with TunnelsService.with_session(role=role) as svc:
            tunnel = await svc.get_tunnel(_coerce_uuid_arg(tunnel_id, "tunnel_id"))
            status = await svc.get_tunnel_status(tunnel)
        return MCPTunnelStatus(
            managed=status.managed,
            site_online=status.site_online,
            gateway_ready=status.gateway_ready,
        )
    except Exception as e:
        raise _tunnel_tool_error(e, "get tunnel status") from e


@mcp.tool(annotations=_ADDITIVE)
async def create_native_tunnel(
    workspace_id: uuid.UUID,
    name: Annotated[
        str,
        Field(
            description="Workspace-unique; lowercase letters, digits, `-` and "
            "`_`, at most 63 characters."
        ),
    ],
    allowed_targets: Annotated[
        list[TunnelTarget],
        Field(
            description="1-100 hosts, no repeats, no loopback or link-local, "
            'e.g. `[{"host": "splunk.internal", "ports": [8089]}]`.'
        ),
    ],
    description: str | None = None,
) -> MCPNativeTunnelCreated:
    """Create a native tunnel (served by Tracecat's tunnel server) and get its one-time site-agent enrollment.

    `enrollment` holds the code, the tunnel server address and CA
    fingerprint, and Docker, Kubernetes and Linux commands that install the
    site agent in the private network. The Docker and Kubernetes commands
    are null without a configured agent image; the Linux command is null
    until the tunnel server reports its install script. The code is shown
    only here: give it to the user now, or call `issue_tunnel_enroll_code`
    for a new one. Then poll `get_tunnel_status`. Requires `tunnel:create`,
    the tunnels entitlement and the tunnel server enabled on this deployment.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:create")
        params = NativeTunnelCreate(
            name=name, description=description, allowed_targets=allowed_targets
        )
        async with TunnelsService.with_session(role=role) as svc:
            created = await svc.create_native_tunnel(params)
        return MCPNativeTunnelCreated(
            tunnel=_mcp_tunnel(created.tunnel),
            enrollment=_mcp_tunnel_enrollment(created.enrollment),
        )
    except Exception as e:
        raise _tunnel_tool_error(e, "create native tunnel") from e


@mcp.tool(annotations=_DESTRUCTIVE)
async def issue_tunnel_enroll_code(
    workspace_id: uuid.UUID,
    tunnel_id: Annotated[uuid.UUID, _TUNNEL_ID_FIELD],
) -> MCPTunnelEnrollment:
    """Issue a new enrollment code for an enabled native tunnel, to reinstall its site agent or move it to another host.

    Every call returns a different code and invalidates any unused earlier
    one, so do not repeat it once a code has been handed out. The running
    agent keeps working until a site enrolls with the new code, which
    revokes the earlier agent's certificate. The code and install commands
    (null under the same conditions as in `create_native_tunnel`) are shown
    only here. Requires `tunnel:update` and the tunnels entitlement.
    """
    try:
        _, role = await _resolve_workspace_role(workspace_id)
        check_scopes(role, "tunnel:update")
        async with TunnelsService.with_session(role=role) as svc:
            tunnel = await svc.get_tunnel(_coerce_uuid_arg(tunnel_id, "tunnel_id"))
            enrollment = await svc.issue_enroll_code(tunnel)
        return _mcp_tunnel_enrollment(enrollment)
    except Exception as e:
        raise _tunnel_tool_error(e, "issue tunnel enrollment code") from e


# Load optional installed MCP extensions after all built-in tools are registered
# so extension tools inherit auth/middleware and cannot shadow built-ins.
load_mcp_extensions(mcp)
