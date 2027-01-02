from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
import yaml
from fastmcp import Client, FastMCP
from fastmcp.exceptions import AuthorizationError, ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.context import Context
from fastmcp.server.middleware.middleware import MiddlewareContext
from fastmcp.server.middleware.rate_limiting import RateLimitError
from fastmcp.tools import ToolResult
from mcp import MCPError
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.types import CallToolRequestParams
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecutionStatus
from tracecat_ee.cases.views.schemas import CaseViewCreate, CaseViewRead, CaseViewUpdate
from tracecat_ee.cases.views.service import CaseViewPermissionError
from tracecat_ee.tunnels.gateways import TunnelGatewayUnavailableError
from tracecat_ee.tunnels.schemas import (
    NativeTunnelCreated,
    NativeTunnelEnrollment,
    TunnelRead,
    TunnelStatusRead,
)
from tracecat_registry._internal.models import RegistryOAuthSecret, RegistrySecret

import tracecat.mcp.auth as mcp_auth
import tracecat.response_actions.check_runs as check_runs
from tests.support.fake_vcs import FakeVcsServer
from tests.support.managed_resources import mark_managed, seed_workspace
from tracecat import __version__ as APP_VERSION
from tracecat import config as tracecat_config
from tracecat.agent import authoring_context
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.schemas import (
    WorkspaceAgentModelListResponse,
    WorkspaceAgentModelRead,
)
from tracecat.agent.common.stream_types import (
    StreamEventType,
    ToolCallContent,
    UnifiedStreamEvent,
)
from tracecat.agent.peers.schemas import AgentPeerGroupMemberRead, AgentPeerGroupRead
from tracecat.agent.preset.schemas import (
    INHERITED_MODEL_SENTINEL,
    AgentPresetApproverRead,
    AgentPresetApproverRef,
    AgentPresetChannelTool,
    AgentPresetChannelToolGroup,
    AgentPresetChannelToolsRead,
    AgentPresetRead,
)
from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.session.search_schemas import (
    AgentSessionSearchItem,
    TriggerSummary,
)
from tracecat.agent.session.types import (
    AgentSessionItemStatus,
    AgentSessionItemType,
    AgentSessionStatusGroup,
)
from tracecat.agent.session.view_schemas import (
    AgentSessionViewQuery,
    AgentSessionViewRead,
)
from tracecat.agent.skill.schemas import (
    SkillDownloadPreparedFile,
    SkillDownloadPreparedResponse,
    SkillDraftAttachUploadedBlobOp,
    SkillDraftDeleteFileOp,
    SkillDraftFileRead,
    SkillDraftRead,
    SkillFileEntry,
    SkillReadMinimal,
    SkillUploadSessionBatchRead,
    SkillUploadSessionRead,
    SkillVersionRead,
)
from tracecat.agent.skill.types import (
    SkillCaseResource,
    SkillResources,
    SkillTableResource,
)
from tracecat.agent.stream.events import StreamDelta, StreamEnd
from tracecat.agent.subagents import AttachedSubagentRef
from tracecat.audit.service import AuditService
from tracecat.auth.schemas import UserRead, UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import VIEWER_SCOPES
from tracecat.cases.durations.conversion import CHANGE_ANCHORS_UNAVAILABLE
from tracecat.cases.durations.schemas import (
    CaseDurationCapabilities,
    CaseDurationChangeAnchor,
    CaseDurationDefinitionRead,
    CaseDurationEventAnchor,
)
from tracecat.cases.durations.service import CaseDurationDefinitionService
from tracecat.cases.enums import (
    CaseClosureProperty,
    CaseFieldReadType,
    CaseListLayout,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVerdict,
    CaseViewVisibility,
    MentionTargetType,
)
from tracecat.cases.event_schemas import (
    CaseEventRead,
    CaseEventsWithUsers,
    CaseSnapshotTag,
    CaseState,
    CaseStateRead,
)
from tracecat.cases.mentions import parse_mentions
from tracecat.cases.replay import CaseStateService
from tracecat.cases.schemas import (
    CaseBatchItemResult,
    CaseBatchResponse,
    CaseFieldRead,
    CaseFieldReadMinimal,
    ClosureRequirementsDetail,
    SubCaseClosureRequirementsDetail,
)
from tracecat.cases.search_schemas import CaseCriteria, CaseQuery, CaseSearchRequest
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.change_sets.overrides import (
    OverridesService,
)
from tracecat.change_sets.schemas import (
    ChangeSetRead,
    OverriddenChangeRead,
    OverrideListRead,
    OverrideRead,
    OverrideRecord,
)
from tracecat.change_sets.types import OverrideExportCutOff, OverrideFilters
from tracecat.db.models import (
    Action,
    CaseDropdownDefinition,
    CaseFields,
    CaseTrigger,
    Schedule,
    Workflow,
    WorkflowDefinition,
    WorkflowEvent,
    WorkspaceTunnel,
)
from tracecat.dsl.enums import JoinStrategy
from tracecat.dsl.schemas import ROOT_STREAM, ActionStatement, StreamID
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    ScopeDeniedError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.expressions.common import ExprType
from tracecat.expressions.functions import _FUNCTION_MAPPING
from tracecat.forms.schemas import FormRead
from tracecat.integrations.enums import (
    IntegrationStatus,
    MCPAuthType,
    OAuthGrantType,
)
from tracecat.integrations.schemas import ProviderKey
from tracecat.managed_resources.guard import (
    LOCKED_MESSAGE,
    ManagedResourceLockedError,
)
from tracecat.mcp.middleware import (
    MCPErrorHandlingMiddleware,
    MCPLoggingMiddleware,
    MCPRateLimitingMiddleware,
)
from tracecat.mcp.personal_access_tokens.constants import MCP_PAT_PREFIX
from tracecat.pagination import CursorPaginatedResponse, Page, PageParams
from tracecat.response_actions.schemas import (
    ResponseActionCallRead,
    ResponseActionRead,
)
from tracecat.secrets.schemas import SecretCreate, SecretKeyValue
from tracecat.storage.object import ExternalObject, ObjectRef
from tracecat.tables.enums import RowChangeOperation, SqlType, TableSchemaEventType
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import (
    TableRowChangeRead,
    TableRowHistoryRead,
    TableRowStateRead,
    TableSchemaChange,
    TableSchemaEventRead,
    TableSchemaEventsRead,
)
from tracecat.tables.service import TablesService
from tracecat.tags.schemas import TagRead
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TriggerBindingHealth,
    TriggerErrorCode,
    TriggerTargetType,
)
from tracecat.triggers.runs.schemas import TriggerRunOrigin, TriggerRunRead
from tracecat.triggers.schemas import (
    AwsSnsManagedSourceConfig,
    LockedTriggerCount,
    ObjectStorageTriggerConfigRead,
    TriggerBindingRead,
    TriggerListResponse,
    TriggerRead,
)
from tracecat.validation.schemas import (
    ValidationDetail,
    ValidationResult,
    ValidationResultType,
)
from tracecat.variables.schemas import VariableCreate
from tracecat.views.schemas import ViewVisibility
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    WorkflowActivityPage,
    WorkflowPublishedActivity,
    WorkflowUpdatedEvent,
)
from tracecat.workflow.executions.constants import WF_COMPLETED_REF, WF_TRIGGER_REF
from tracecat.workflow.executions.enums import (
    TriggerType,
    WorkflowEventType,
    WorkflowExecutionEventStatus,
)
from tracecat.workflow.executions.rerun import (
    WorkflowRerunActionMatch,
    WorkflowRerunActionStatus,
    WorkflowRerunPlan,
    WorkflowRerunResponse,
)
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionEventCompact,
    WorkflowExecutionSummaryResponse,
)
from tracecat.workflow.executions.service import WorkflowExecutionNotFoundError
from tracecat.workflow.executions.shaping import (
    MAX_EVENT_RESULT_CHARS,
    select_execution_events,
    window_result_text,
)
from tracecat.workflow.executions.view_schemas import (
    WorkflowRunViewQuery,
    WorkflowRunViewRead,
)
from tracecat.workflow.management import layout as layout_module
from tracecat.workflow.management.schemas import ExternalWorkflowDefinition
from tracecat.workflow.schedules import bridge as schedules_bridge
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspaces.service import WorkspaceService

_original_create_mcp_auth = mcp_auth.create_mcp_auth
try:
    mcp_auth.create_mcp_auth = lambda: None  # ty: ignore[invalid-assignment]
    from tracecat.mcp import server as mcp_server  # noqa: E402
finally:
    mcp_auth.create_mcp_auth = _original_create_mcp_auth

from tracecat.mcp.workflow_graph import build_workflow_graph  # noqa: E402
from tracecat.workflow.management import draft  # noqa: E402


def _tool(fn: Any) -> Callable[..., Coroutine[Any, Any, Any]]:
    """Cast a FastMCP-decorated tool back to a callable for test invocation.

    ``@mcp.tool()`` is typed as returning ``FunctionTool`` (not callable),
    but at runtime it returns the original async function.
    """
    return cast(Callable[..., Coroutine[Any, Any, Any]], fn)


def _payload(result: Any) -> Any:
    """Normalize tool output into plain Python data for assertions."""
    if isinstance(result, str):
        return json.loads(result)
    if hasattr(result, "model_dump"):
        return result.model_dump(mode="json")
    if isinstance(result, list):
        return [_payload(item) for item in result]
    if isinstance(result, dict):
        return {key: _payload(value) for key, value in result.items()}
    return result


class _AsyncContext:
    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, exc_type, exc, tb):
        return None


async def _empty_oauth_inventory(
    _role: Any, *, session: Any = None
) -> set[ProviderKey]:
    """Default OAuth inventory stub: no workspace integrations configured."""
    return set()


def _build_preset_read(preset: Any) -> AgentPresetRead:
    data = dict(preset) if isinstance(preset, dict) else dict(vars(preset))
    data.setdefault("skills", [])
    return AgentPresetRead.model_validate(data)


class _PresetReadBuilder:
    async def build_preset_read(self, preset: Any) -> AgentPresetRead:
        return _build_preset_read(preset)


class _FakeRedis:
    def __init__(self) -> None:
        self.storage: dict[str, bytes] = {}

    async def set(self, key: str, value: bytes, ex: int | None = None) -> None:
        _ = ex
        self.storage[key] = value

    async def get(self, key: str) -> bytes | None:
        return self.storage.get(key)


def _fake_ctx(
    *,
    session_id: str = "test-session",
    transport: str = "streamable-http",
) -> Any:
    return SimpleNamespace(session_id=session_id, transport=transport)


@pytest.fixture
def resolved_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)


@pytest.fixture
def resolved_workflow_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like ``resolved_workspace``, with `workflow:update` for `edit_workflow`."""
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workflow:update"}),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)


@pytest.fixture(autouse=True)
def no_mcp_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests that call the shared ``mcp`` server off its rate limiter.

    The limiter keeps per-process token buckets, so calls from unrelated tests
    would otherwise drain the same "anonymous" bucket. The limiter has its own
    tests below.
    """
    monkeypatch.setattr(
        mcp_server.mcp,
        "middleware",
        [
            mw
            for mw in mcp_server.mcp.middleware
            if not isinstance(mw, MCPRateLimitingMiddleware)
        ],
    )


@pytest.fixture(autouse=True)
def no_managed_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workflow edit tests use fake service sessions with no database.

    ``test_edit_workflow_refuses_a_managed_workflow`` overrides this to cover
    the managed check itself.
    """
    monkeypatch.setattr(mcp_server, "ensure_unmanaged", AsyncMock(return_value=None))


def _patch_workflow_service(monkeypatch: pytest.MonkeyPatch, workflow: Any) -> None:
    class _WorkflowService:
        def __init__(self) -> None:
            self.session = object()

        async def get_workflow(self, _wf_id, *, for_update: bool = False):
            _ = for_update
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )


def _workflow_stub(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "title": "Example workflow",
        "description": "Example description",
        "status": "offline",
        "version": None,
        "alias": None,
        "entrypoint": None,
        "error_handler": None,
        "expects": {},
        "expects_order": None,
        "returns": None,
        "config": {},
        "actions": [],
        "schedules": [],
        "case_trigger": None,
        "graph_version": 1,
        "trigger_position_x": 0.0,
        "trigger_position_y": 0.0,
        "viewport_x": 0.0,
        "viewport_y": 0.0,
        "viewport_zoom": 1.0,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _schedule_stub(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "workflow_id": uuid.uuid4(),
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        "inputs": {},
        "cron": "0 * * * *",
        "every": None,
        "offset": None,
        "start_at": None,
        "end_at": None,
        "timeout": 0.0,
        "status": "offline",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _case_trigger_stub(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workflow_id": uuid.uuid4(),
        "status": "online",
        "event_types": ["case_created"],
        "tag_filters": [],
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _action_stub(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "ref": "step_a",
        "type": "core.noop",
        "title": "Step A",
        "description": "",
        "status": "offline",
        "inputs": "{}",
        "control_flow": {},
        "is_interactive": False,
        "interaction": None,
        "upstream_edges": [],
        "position_x": 0.0,
        "position_y": 0.0,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _edit_role() -> Role:
    """Minimal auditable Role for persist_workflow_edit_document call sites."""
    return Role(
        type="user",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"*"}),
    )


def _events_stub() -> SimpleNamespace:
    """Stand-in for ``WorkflowsManagementService.events`` on fake services."""
    return SimpleNamespace(
        recording_update=MagicMock(
            side_effect=lambda *args, **kwargs: contextlib.nullcontext()
        )
    )


def test_domain_reference_lists_every_trigger_type():
    expected = ", ".join(member.value for member in TriggerType)

    assert f"### Trigger Type\n{expected}\n" in mcp_server._DOMAIN_REFERENCE_RENDERED


@pytest.mark.anyio
async def test_resolve_workspace_role_rejects_invalid_workspace_id():
    with pytest.raises(ToolError, match="Invalid workspace ID"):
        await mcp_server._resolve_workspace_role(cast(Any, "not-a-uuid"))


@pytest.mark.anyio
async def test_resolve_workspace_role_surfaces_auth_errors(monkeypatch):
    async def _resolve_role_for_request(_workspace_id):
        raise ValueError("Workspace access denied")

    monkeypatch.setattr(
        mcp_server,
        "resolve_role_for_request",
        _resolve_role_for_request,
    )

    with pytest.raises(ToolError, match="Workspace access denied"):
        await mcp_server._resolve_workspace_role(cast(Any, str(uuid.uuid4())))


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_validate_workflow_returns_expression_details(monkeypatch):
    class _WorkflowService:
        def __init__(self) -> None:
            self.session = object()

        async def get_workflow(self, _wf_id):
            return SimpleNamespace()

        async def build_dsl_from_workflow(self, _workflow):
            return SimpleNamespace()

    async def _validate_dsl(*_args, **_kwargs):
        return {
            ValidationResult.new(
                type=ValidationResultType.EXPRESSION,
                status="error",
                msg="Found 1 expression errors",
                ref="step_a",
                expression_type=ExprType.GENERIC,
                detail=[
                    ValidationDetail(
                        type="action.input",
                        msg="bad expr",
                        loc=("step_a", "inputs", "field"),
                    )
                ],
            )
        }

    def _with_session(*_args, **_kwargs):
        return _AsyncContext(_WorkflowService())

    monkeypatch.setattr(
        "tracecat.workflow.management.management.WorkflowsManagementService.with_session",
        _with_session,
    )
    monkeypatch.setattr(mcp_server, "validate_dsl", _validate_dsl)

    result = await _tool(mcp_server.validate_workflow)(
        workspace_id=str(uuid.uuid4()), workflow_id=str(uuid.uuid4())
    )
    payload = _payload(result)
    assert payload["valid"] is False
    assert payload["errors"][0]["type"] == "expression"
    assert payload["errors"][0]["details"][0]["type"] == "action.input"
    assert payload["errors"][0]["details"][0]["msg"] == "bad expr"
    assert payload["errors"][0]["details"][0]["loc"] == ["step_a", "inputs", "field"]


@pytest.mark.anyio
async def test_validate_template_action_requires_artifact_id():
    with pytest.raises(TypeError, match="artifact_id"):
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(uuid.uuid4()),
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_prepare_template_file_upload_stores_artifact(monkeypatch):
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=user_id,
    )
    fake_redis = _FakeRedis()

    async def _resolve(_workspace_id):
        return workspace_id, role

    upload_args: dict[str, Any] = {}

    async def _upload_url(
        *,
        key: str,
        bucket: str,
        expiry: int | None = None,
        content_type: str | None = None,
    ):
        upload_args.update(
            {
                "key": key,
                "bucket": bucket,
                "expiry": expiry,
                "content_type": content_type,
            }
        )
        return f"https://example.test/upload/{key}"

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_get_workflow_artifact_redis", lambda: fake_redis)
    monkeypatch.setattr(mcp_server, "_current_mcp_client_id", lambda: "client-a")
    monkeypatch.setattr(mcp_server.blob, "generate_presigned_upload_url", _upload_url)

    payload = _payload(
        await _tool(mcp_server.prepare_template_file_upload)(
            workspace_id=str(workspace_id),
            relative_path="templates/example.yaml",
            ctx=_fake_ctx(session_id="template-session"),
        )
    )
    stored = await mcp_server._load_template_file_artifact(payload["artifact_id"])
    assert stored is not None
    assert stored.relative_path == "templates/example.yaml"
    assert stored.session_id == "template-session"
    assert stored.client_id == "client-a"
    assert stored.user_id == user_id
    assert (
        upload_args["expiry"]
        == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
    )


@pytest.mark.anyio
async def test_validate_template_action_remote_uses_artifact_across_sessions(
    monkeypatch,
):
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=user_id,
    )
    fake_redis = _FakeRedis()
    artifact = mcp_server.TemplateFileArtifact(
        artifact_id=uuid.uuid4(),
        organization_id=organization_id,
        workspace_id=workspace_id,
        user_id=user_id,
        client_id="client-a",
        session_id="template-session",
        relative_path="templates/example.yaml",
        blob_key="template-key",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    async def _download_file(_key: str, _bucket: str) -> bytes:
        return b"definition:\n  action: tools.test.run\n"

    async def _validate_text(*, role: Any, template_text: str, check_db: bool):
        _ = role, check_db
        assert "tools.test.run" in template_text
        return json.dumps(
            {"valid": True, "action_name": "tools.test.run", "errors": []}
        )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_get_workflow_artifact_redis", lambda: fake_redis)
    monkeypatch.setattr(mcp_server, "_current_mcp_client_id", lambda: "client-a")
    monkeypatch.setattr(
        mcp_server.blob,
        "file_exists",
        lambda *_args, **_kwargs: asyncio.sleep(0, result=True),
    )
    monkeypatch.setattr(mcp_server.blob, "download_file", _download_file)
    monkeypatch.setattr(mcp_server, "_validate_template_action_text", _validate_text)
    await mcp_server._store_template_file_artifact(artifact)

    payload = _payload(
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(workspace_id),
            artifact_id=str(artifact.artifact_id),
            ctx=_fake_ctx(session_id="different-replica-session"),
        )
    )
    assert payload["valid"] is True
    stored = await mcp_server._load_template_file_artifact(artifact.artifact_id)
    assert stored is not None
    assert stored.used is True


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_validate_template_action_rejects_stdio_transport():
    with pytest.raises(
        ToolError, match="only supported for remote streamable-http MCP clients"
    ):
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(uuid.uuid4()),
            artifact_id=str(uuid.uuid4()),
            ctx=_fake_ctx(transport="stdio"),
        )


@pytest.mark.anyio
async def test_validate_template_action_remote_rejects_expired_artifact(monkeypatch):
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=user_id,
    )
    fake_redis = _FakeRedis()
    artifact = mcp_server.TemplateFileArtifact(
        artifact_id=uuid.uuid4(),
        organization_id=organization_id,
        workspace_id=workspace_id,
        user_id=user_id,
        client_id="client-a",
        session_id="template-session",
        relative_path="templates/example.yaml",
        blob_key="template-key",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_get_workflow_artifact_redis", lambda: fake_redis)
    monkeypatch.setattr(mcp_server, "_current_mcp_client_id", lambda: "client-a")
    await mcp_server._store_template_file_artifact(artifact)

    with pytest.raises(ToolError, match="has expired"):
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(workspace_id),
            artifact_id=str(artifact.artifact_id),
            ctx=_fake_ctx(session_id="template-session"),
        )


@pytest.mark.anyio
async def test_validate_template_action_remote_rejects_client_mismatch(monkeypatch):
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=user_id,
    )
    fake_redis = _FakeRedis()
    artifact = mcp_server.TemplateFileArtifact(
        artifact_id=uuid.uuid4(),
        organization_id=organization_id,
        workspace_id=workspace_id,
        user_id=user_id,
        client_id="client-a",
        session_id="template-session",
        relative_path="templates/example.yaml",
        blob_key="template-key",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_get_workflow_artifact_redis", lambda: fake_redis)
    monkeypatch.setattr(mcp_server, "_current_mcp_client_id", lambda: "client-b")
    await mcp_server._store_template_file_artifact(artifact)

    with pytest.raises(ToolError, match="not valid for this MCP client"):
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(workspace_id),
            artifact_id=str(artifact.artifact_id),
            ctx=_fake_ctx(session_id="template-session"),
        )


@pytest.mark.anyio
async def test_validate_template_action_remote_rejects_user_mismatch(monkeypatch):
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=uuid.uuid4(),
    )
    fake_redis = _FakeRedis()
    artifact = mcp_server.TemplateFileArtifact(
        artifact_id=uuid.uuid4(),
        organization_id=organization_id,
        workspace_id=workspace_id,
        user_id=uuid.uuid4(),
        client_id="client-a",
        session_id="template-session",
        relative_path="templates/example.yaml",
        blob_key="template-key",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_get_workflow_artifact_redis", lambda: fake_redis)
    monkeypatch.setattr(mcp_server, "_current_mcp_client_id", lambda: "client-a")
    await mcp_server._store_template_file_artifact(artifact)

    with pytest.raises(ToolError, match="not valid for this user"):
        await _tool(mcp_server.validate_template_action)(
            workspace_id=str(workspace_id),
            artifact_id=str(artifact.artifact_id),
            ctx=_fake_ctx(session_id="different-replica-session"),
        )


def test_auto_generate_layout_handles_cycles():
    actions: list[layout_module.WorkflowActionLayoutInput] = [
        {"ref": "start", "depends_on": []},
        {"ref": "middle", "depends_on": ["start", "end"]},
        {"ref": "end", "depends_on": ["middle"]},
    ]

    layout = layout_module.auto_generate_layout(actions)
    refs = {item["ref"] for item in layout["actions"]}

    assert refs == {"start", "middle", "end"}
    assert len(layout["actions"]) == 3


def _layout_by_ref(
    actions: list[layout_module.WorkflowActionLayoutInput],
) -> dict[str, tuple[float, float]]:
    layout = layout_module.auto_generate_layout(actions)
    return {item["ref"]: (item["x"], item["y"]) for item in layout["actions"]}


def _row_y(row: int) -> float:
    return float(layout_module.FIRST_ROW_Y + row * layout_module.NODE_HEIGHT)


def test_auto_generate_layout_keeps_linear_chain_vertical():
    positions = _layout_by_ref(
        [
            {"ref": "fetch", "depends_on": []},
            {"ref": "enrich", "depends_on": ["fetch"]},
            {"ref": "notify", "depends_on": ["enrich"]},
        ]
    )

    assert {x for x, _ in positions.values()} == {0.0}
    assert [positions[ref][1] for ref in ("fetch", "enrich", "notify")] == [
        _row_y(0),
        _row_y(1),
        _row_y(2),
    ]


def test_auto_generate_layout_centers_fan_out_and_join():
    positions = _layout_by_ref(
        [
            {"ref": "lookup", "depends_on": []},
            {"ref": "found", "depends_on": ["lookup"]},
            {"ref": "missing", "depends_on": ["lookup"]},
            {"ref": "close", "depends_on": ["found", "missing"]},
        ]
    )

    left, right = sorted(positions[ref][0] for ref in ("found", "missing"))
    assert right - left >= layout_module.NODE_WIDTH
    assert positions["lookup"][0] == pytest.approx((left + right) / 2, abs=1)
    assert positions["close"][0] == pytest.approx(positions["lookup"][0], abs=1)
    assert positions["close"][1] > positions["found"][1]


def test_auto_generate_layout_keeps_branches_local_without_crossings():
    positions = _layout_by_ref(
        [
            {"ref": "root", "depends_on": []},
            {"ref": "a", "depends_on": ["root"]},
            {"ref": "z", "depends_on": ["root"]},
            {"ref": "a_next", "depends_on": ["a"]},
            {"ref": "z_next", "depends_on": ["z"]},
        ]
    )

    assert positions["a_next"][0] == positions["a"][0]
    assert positions["z_next"][0] == positions["z"][0]


def test_auto_generate_layout_places_error_path_below_source():
    positions = _layout_by_ref(
        [
            {"ref": "call_api", "depends_on": []},
            {"ref": "on_error", "depends_on": ["call_api.error"]},
        ]
    )

    assert positions["on_error"] == (positions["call_api"][0], _row_y(1))


def test_auto_generate_layout_orders_success_before_error_paths():
    positions = _layout_by_ref(
        [
            {"ref": "normalize", "depends_on": []},
            {"ref": "on_error", "depends_on": ["normalize.error"]},
            {"ref": "cleanup", "depends_on": ["normalize", "normalize.error"]},
            {"ref": "guarded", "depends_on": ["normalize"]},
            {"ref": "other", "depends_on": ["normalize"]},
        ]
    )

    xs = [positions[ref][0] for ref in ("guarded", "other", "cleanup", "on_error")]
    assert xs == sorted(xs)
    assert len(set(xs)) == 4


def test_auto_generate_layout_orders_error_paths_regardless_of_action_order():
    positions = _layout_by_ref(
        [
            {"ref": "on_error", "depends_on": ["call_api.error"]},
            {"ref": "parse", "depends_on": ["call_api"]},
            {"ref": "call_api", "depends_on": []},
        ]
    )

    assert positions["parse"][0] < positions["on_error"][0]


def _assert_left_of(
    positions: dict[str, tuple[float, float]],
    left: Sequence[str],
    right: Sequence[str],
) -> None:
    assert max(positions[ref][0] for ref in left) < min(
        positions[ref][0] for ref in right
    )


@pytest.mark.parametrize(
    "error_first", [False, True], ids=["success-first", "error-first"]
)
def test_auto_generate_layout_keeps_success_subtrees_left_of_error_subtrees(
    error_first: bool,
):
    success: list[layout_module.WorkflowActionLayoutInput] = [
        {"ref": "s1", "depends_on": ["require"]},
        {"ref": "s2", "depends_on": ["require"]},
        {"ref": "s1_next", "depends_on": ["s1"]},
        {"ref": "s2_next", "depends_on": ["s2"]},
    ]
    error: list[layout_module.WorkflowActionLayoutInput] = [
        {"ref": "e1", "depends_on": ["require.error"]},
        {"ref": "e2", "depends_on": ["require.error"]},
        {"ref": "e1_next", "depends_on": ["e1"]},
        {"ref": "e2_next", "depends_on": ["e2"]},
    ]
    branches = [*error, *success] if error_first else [*success, *error]
    positions = _layout_by_ref([{"ref": "require", "depends_on": []}, *branches])

    _assert_left_of(positions, ["s1", "s2"], ["e1", "e2"])
    _assert_left_of(positions, ["s1_next", "s2_next"], ["e1_next", "e2_next"])
    for ref in ("s1", "s2", "e1", "e2"):
        assert positions[f"{ref}_next"][0] == positions[ref][0]


def test_auto_generate_layout_keeps_branch_order_above_shared_join():
    positions = _layout_by_ref(
        [
            {"ref": "require", "depends_on": []},
            {"ref": "on_error", "depends_on": ["require.error"]},
            {"ref": "on_success", "depends_on": ["require"]},
            {"ref": "error_next", "depends_on": ["on_error"]},
            {"ref": "success_next", "depends_on": ["on_success"]},
            {"ref": "join", "depends_on": ["success_next", "error_next"]},
        ]
    )

    _assert_left_of(positions, ["on_success", "success_next"], ["on_error"])
    _assert_left_of(positions, ["success_next"], ["error_next"])
    assert positions["join"][0] == pytest.approx(positions["require"][0], abs=1)
    assert positions["join"][1] == _row_y(3)


@pytest.mark.parametrize(
    ("success_depth", "error_depth"),
    [(3, 1), (1, 3)],
    ids=["deep-success", "deep-error"],
)
def test_auto_generate_layout_keeps_uneven_branches_on_their_side(
    success_depth: int, error_depth: int
):
    actions: list[layout_module.WorkflowActionLayoutInput] = [
        {"ref": "require", "depends_on": []},
        {"ref": "s0", "depends_on": ["require"]},
        {"ref": "e0", "depends_on": ["require.error"]},
    ]
    for i in range(1, success_depth):
        actions.append({"ref": f"s{i}", "depends_on": [f"s{i - 1}"]})
    for i in range(1, error_depth):
        actions.append({"ref": f"e{i}", "depends_on": [f"e{i - 1}"]})
    positions = _layout_by_ref(actions)

    success_refs = [f"s{i}" for i in range(success_depth)]
    error_refs = [f"e{i}" for i in range(error_depth)]
    _assert_left_of(positions, success_refs, error_refs)
    assert {positions[ref][0] for ref in success_refs} == {positions["s0"][0]}
    assert {positions[ref][0] for ref in error_refs} == {positions["e0"][0]}


def test_auto_generate_layout_orders_nested_error_branches():
    positions = _layout_by_ref(
        [
            {"ref": "outer", "depends_on": []},
            {"ref": "outer_error", "depends_on": ["outer.error"]},
            {"ref": "inner", "depends_on": ["outer"]},
            {"ref": "inner_error", "depends_on": ["inner.error"]},
            {"ref": "inner_next", "depends_on": ["inner"]},
        ]
    )

    _assert_left_of(positions, ["inner"], ["outer_error"])
    _assert_left_of(positions, ["inner_next"], ["inner_error"])


def test_auto_generate_layout_orders_branches_per_parent():
    positions = _layout_by_ref(
        [
            {"ref": "root", "depends_on": []},
            {"ref": "left", "depends_on": ["root"]},
            {"ref": "right", "depends_on": ["root"]},
            {"ref": "left_error", "depends_on": ["left.error"]},
            {"ref": "left_success", "depends_on": ["left"]},
            {"ref": "right_error", "depends_on": ["right.error"]},
            {"ref": "right_success", "depends_on": ["right"]},
        ]
    )

    xs = [
        positions[ref][0]
        for ref in ("left_success", "left_error", "right_success", "right_error")
    ]
    assert xs == sorted(xs)
    assert len(set(xs)) == 4


def test_auto_generate_layout_uses_compact_spacing():
    positions = _layout_by_ref(
        [
            {"ref": "require", "depends_on": []},
            {"ref": "on_success", "depends_on": ["require"]},
            {"ref": "on_error", "depends_on": ["require.error"]},
        ]
    )

    row_gap = positions["on_success"][1] - (
        positions["require"][1] + layout_module.ACTION_NODE_HEIGHT
    )
    column_gap = (
        positions["on_error"][0] - positions["on_success"][0] - layout_module.NODE_WIDTH
    )
    assert row_gap == 150
    assert column_gap == pytest.approx(layout_module.NODE_HORIZONTAL_GAP, abs=1)
    assert column_gap == pytest.approx(120, abs=1)


def test_auto_generate_layout_keeps_error_handler_right_of_success_chain():
    positions = _layout_by_ref(
        [
            {"ref": "call_api", "depends_on": []},
            {"ref": "on_error", "depends_on": ["call_api.error"]},
            {"ref": "parse", "depends_on": ["call_api"]},
            {"ref": "notify", "depends_on": ["parse"]},
        ]
    )

    assert positions["parse"][0] < positions["on_error"][0]
    assert positions["notify"][0] == positions["parse"][0]


@pytest.mark.parametrize(
    ("previous", "updated", "expected"),
    [
        pytest.param(
            [{"ref": "a", "depends_on": []}, {"ref": "b", "depends_on": ["a"]}],
            [{"ref": "b", "depends_on": ["a"]}, {"ref": "a", "depends_on": []}],
            False,
            id="reordered",
        ),
        pytest.param(
            [{"ref": "a", "depends_on": []}, {"ref": "b", "depends_on": ["a"]}],
            [{"ref": "a", "depends_on": []}],
            False,
            id="leaf-removed",
        ),
        pytest.param(
            [{"ref": "a", "depends_on": []}],
            [{"ref": "a", "depends_on": []}, {"ref": "b", "depends_on": ["a"]}],
            True,
            id="action-added",
        ),
        pytest.param(
            [
                {"ref": "a", "depends_on": []},
                {"ref": "b", "depends_on": ["a"]},
                {"ref": "c", "depends_on": ["a"]},
            ],
            [
                {"ref": "a", "depends_on": []},
                {"ref": "b", "depends_on": ["a"]},
                {"ref": "c", "depends_on": ["b"]},
            ],
            True,
            id="rewired",
        ),
    ],
)
def test_graph_requires_relayout(
    previous: list[layout_module.WorkflowActionLayoutInput],
    updated: list[layout_module.WorkflowActionLayoutInput],
    expected: bool,
):
    assert layout_module.graph_requires_relayout(previous, updated) is expected


@pytest.mark.parametrize("description", ["", "From argument"])
def test_build_import_data_from_workflow_yaml_defaults_missing_description(
    description: str,
):
    import_data = mcp_server._build_import_data_from_workflow_yaml(
        definition_yaml=yaml.safe_dump(
            {
                "definition": {
                    "entrypoint": {"ref": "fetch"},
                    "actions": [
                        {
                            "ref": "fetch",
                            "action": "core.transform.reshape",
                            "args": {"value": 1},
                        }
                    ],
                }
            }
        ),
        title="Example",
        description=description,
    )

    assert import_data["definition"]["description"] == description
    definition = ExternalWorkflowDefinition.model_validate(import_data).definition
    assert definition.description == description


def test_build_import_data_from_workflow_yaml_keeps_yaml_description():
    import_data = mcp_server._build_import_data_from_workflow_yaml(
        definition_yaml=yaml.safe_dump(
            {
                "definition": {
                    "title": "Example",
                    "description": "From YAML",
                    "entrypoint": {"ref": "fetch"},
                    "actions": [
                        {
                            "ref": "fetch",
                            "action": "core.transform.reshape",
                            "args": {"value": 1},
                        }
                    ],
                }
            }
        ),
        description="From argument",
    )

    assert import_data["definition"]["description"] == "From YAML"


def test_build_import_data_from_workflow_yaml_replaces_supplied_layout():
    import_data = mcp_server._build_import_data_from_workflow_yaml(
        definition_yaml=yaml.safe_dump(
            {
                "definition": {
                    "title": "Example",
                    "description": "Example workflow",
                    "entrypoint": {"ref": "fetch"},
                    "actions": [
                        {
                            "ref": "fetch",
                            "action": "core.transform.reshape",
                            "args": {"value": 1},
                        },
                        {
                            "ref": "notify",
                            "action": "core.transform.reshape",
                            "depends_on": ["fetch"],
                            "args": {"value": 2},
                        },
                    ],
                },
                "layout": {
                    "trigger": {"x": 5, "y": 5},
                    "viewport": {"x": 1, "y": 2, "zoom": 0.5},
                    "actions": [
                        {"ref": "fetch", "x": 10, "y": 10},
                        {"ref": "notify", "x": 12, "y": 12},
                    ],
                },
            }
        )
    )

    assert import_data["layout"] == {
        "trigger": {"x": 0, "y": 0},
        "viewport": {"x": 1, "y": 2, "zoom": 0.5},
        "actions": [
            {"ref": "fetch", "x": 0.0, "y": _row_y(0)},
            {"ref": "notify", "x": 0.0, "y": _row_y(1)},
        ],
    }


def test_relayout_edit_document_only_when_graph_changes():
    workflow = _chained_workflow_stub(uuid.uuid4())
    original = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )

    args_only = original.model_copy(deep=True)
    args_only.definition.actions[0].args = {"value": "changed"}
    assert (
        mcp_server._relayout_edit_document_if_graph_changed(original, args_only)
        is args_only
    )

    added = original.model_copy(deep=True)
    added.definition.actions.append(
        ActionStatement(
            ref="notify_owner",
            action="core.transform.reshape",
            depends_on=["build_alert"],
        )
    )
    relaid = mcp_server._relayout_edit_document_if_graph_changed(original, added)

    positions = {item.ref: (item.x, item.y) for item in relaid.layout.actions}
    assert positions == {
        "fetch_events": (0.0, _row_y(0)),
        "classify": (0.0, _row_y(1)),
        "build_alert": (0.0, _row_y(2)),
        "notify_owner": (0.0, _row_y(3)),
    }
    assert relaid.layout.viewport == original.layout.viewport


@pytest.mark.parametrize(
    ("layout_data", "expected"),
    [
        pytest.param(
            {
                "trigger": {"x": 10, "y": 20},
                "viewport": {"x": 30, "y": 40, "zoom": 1.5},
                "actions": [
                    {"ref": "step1", "x": 100, "y": 200},
                    {"ref": "step2", "x": 300, "y": 400},
                ],
            },
            ((10, 20), (30, 40, 1.5), {"step1": (100, 200), "step2": (300, 400)}),
            id="full",
        ),
        pytest.param(None, (None, None, None), id="none"),
        pytest.param(
            {"trigger": {"x": 5}, "actions": [{"ref": "a", "y": 99}]},
            ((5, 0.0), None, {"a": (0.0, 99)}),
            id="partial",
        ),
        pytest.param(
            {
                "trigger": {"position": {"x": 10, "y": 20}},
                "actions": [{"ref": "a", "position": {"x": 30, "y": 40}}],
            },
            ((10, 20), None, {"a": (30, 40)}),
            id="nested-position-shape",
        ),
    ],
)
def test_extract_layout_positions(
    layout_data: dict[str, Any] | None, expected: tuple[Any, Any, Any]
) -> None:
    assert draft.extract_layout_positions(layout_data) == expected


def test_auto_generate_layout_round_trips_through_extract():
    """Auto-generated layout can be extracted into position tuples."""
    actions: list[layout_module.WorkflowActionLayoutInput] = [
        {"ref": "step1", "depends_on": []},
        {"ref": "step2", "depends_on": ["step1"]},
    ]
    layout_data = layout_module.auto_generate_layout(actions)
    trigger, viewport, action_positions = draft.extract_layout_positions(layout_data)
    assert trigger == (0, 0)
    assert viewport is None
    assert action_positions is not None
    assert "step1" in action_positions
    assert "step2" in action_positions
    assert action_positions["step1"][1] == _row_y(0)
    assert action_positions["step2"][1] == _row_y(1)


@pytest.mark.anyio
async def test_apply_workflow_yaml_update_validates_definition(monkeypatch):
    validation_error = ValidationResult.new(
        type=ValidationResultType.DSL,
        status="error",
        msg="invalid workflow definition",
        detail=[
            ValidationDetail(
                type="action.input",
                msg="bad action args",
                loc=("actions", "start", "args"),
            )
        ],
    )
    replaced = False

    async def _validate_dsl(*_args, **_kwargs):
        return {validation_error}

    async def _replace_workflow_definition_from_dsl(**_kwargs):
        nonlocal replaced
        replaced = True

    monkeypatch.setattr(mcp_server, "validate_dsl", _validate_dsl)
    monkeypatch.setattr(
        mcp_server,
        "replace_workflow_definition_from_dsl",
        _replace_workflow_definition_from_dsl,
    )

    payload = mcp_server.WorkflowYamlPayload(
        definition=mcp_server.DSLInput.model_validate(
            {
                "title": "Example",
                "description": "Example workflow",
                "entrypoint": {"ref": "start"},
                "actions": [
                    {
                        "ref": "start",
                        "action": "core.transform.reshape",
                        "args": {"value": "hello"},
                    }
                ],
                "config": {"scheduler": "static"},
            }
        )
    )

    with pytest.raises(ToolError, match="validation error"):
        await mcp_server._apply_workflow_yaml_update(
            role=cast(Any, SimpleNamespace()),
            service=cast(
                Any,
                SimpleNamespace(
                    session=SimpleNamespace(add=lambda _obj: None),
                ),
            ),
            workflow=cast(Any, SimpleNamespace()),
            workflow_id=mcp_server.WorkflowUUID.new(uuid.uuid4()),
            update_params=mcp_server.WorkflowUpdate(),
            yaml_payload=payload,
            definition_yaml=None,
            update_mode="patch",
        )

    assert replaced is False


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_workflow_returns_metadata_only(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = object()

        async def get_workflow(self, _wf_id):
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    payload = _payload(
        await _tool(mcp_server.get_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
        )
    )
    assert payload["id"] == str(workflow_id)
    assert payload["draft_revision"]
    assert payload["draft_document"]["metadata"]["title"] == "Example workflow"
    assert "definition_yaml" not in payload


_WORKFLOWS_DOMAIN_ANNOTATIONS = {
    "list_workspaces": "_READ_ONLY",
    "get_platform_version": "_READ_ONLY",
    "get_concurrency_limits": "_READ_ONLY",
    "update_workspace_attachment_types": "_IDEMPOTENT",
    "update_workspace_default_views": "_IDEMPOTENT",
    "get_case_closure_requirements": "_READ_ONLY",
    "update_case_closure_requirements": "_IDEMPOTENT",
    "create_workflow": "_ADDITIVE",
    "get_workflow": "_READ_ONLY",
    "list_workflow_actions": "_READ_ONLY",
    "get_workflow_graph": "_READ_ONLY",
    "get_workflow_action": "_READ_ONLY",
    "edit_workflow": "_DESTRUCTIVE",
    "update_workflow": "_DESTRUCTIVE",
    "list_workflows": "_READ_ONLY",
    "list_workflow_tree": "_READ_ONLY",
    "create_workflow_folder": "_IDEMPOTENT",
    "rename_workflow_folder": "_IDEMPOTENT",
    "move_workflow_folder": "_IDEMPOTENT",
    "delete_workflow_folder": "_DESTRUCTIVE",
    "move_workflows": "_IDEMPOTENT",
}


@pytest.mark.anyio
async def test_workflows_domain_tools_are_annotated_and_lean():
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name, preset in _WORKFLOWS_DOMAIN_ANNOTATIONS.items():
        mcp_tool = tools[name].to_mcp_tool()
        assert mcp_tool.annotations == getattr(mcp_server, preset), name
        assert "Args:" not in (mcp_tool.description or ""), name
        assert "$defs" not in mcp_tool.input_schema, name
        output_schema = mcp_tool.output_schema or {}
        assert "$defs" not in output_schema, name
        # Echoes of the request and prose confirmations are not returned.
        assert not {"workspace_id", "message"} & set(output_schema["properties"]), name
        size = (
            len(mcp_tool.description or "")
            + len(json.dumps(mcp_tool.input_schema))
            + len(json.dumps(output_schema))
        )
        assert size < 3600, (name, size)


@pytest.mark.anyio
async def test_workflow_draft_tools_declare_free_form_dsl_payloads():
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    def _output_properties(name: str) -> dict[str, Any]:
        return (tools[name].to_mcp_tool().output_schema or {})["properties"]

    assert _output_properties("get_workflow")["draft_document"] == {"type": "object"}
    assert _output_properties("get_workflow_action")["action"] == {"type": "object"}
    assert _output_properties("list_workflow_actions")["entrypoint"] == {
        "type": "object"
    }
    patch_op = (
        tools["edit_workflow"]
        .to_mcp_tool()
        .input_schema["properties"]["patch_ops"]["items"]
    )
    assert patch_op["properties"]["op"]["enum"] == [
        "add",
        "remove",
        "replace",
        "move",
        "copy",
        "test",
    ]
    assert set(patch_op["properties"]) == {"op", "path", "from", "value"}
    assert patch_op["required"] == ["op", "path"]


@pytest.mark.anyio
async def test_create_workflow_returns_summary(monkeypatch):
    workflow = _workflow_stub()
    created: list[Any] = []

    class _WorkflowService:
        async def create_workflow(self, params):
            created.append(params)
            return workflow

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    payload = _payload(
        await _tool(mcp_server.create_workflow)(
            workspace_id=str(uuid.uuid4()), title="Example workflow"
        )
    )

    assert created[0].title == "Example workflow"
    assert payload == {
        "id": str(workflow.id),
        "title": "Example workflow",
        "description": "Example description",
        "status": "offline",
        "version": None,
        "alias": None,
        "latest_definition_version": None,
    }


@pytest.mark.anyio
async def test_list_workflows_returns_summaries_and_passes_filters(monkeypatch):
    workflow = _workflow_stub(version=3, alias="triage")
    calls: list[dict[str, Any]] = []

    class _WorkflowService:
        async def list_workflows(self, params, *, tags=None, status=None, search=None):
            calls.append(
                {
                    "limit": params.limit,
                    "cursor": params.cursor,
                    "status": status,
                    "search": search,
                }
            )
            return SimpleNamespace(
                items=[(workflow, SimpleNamespace(version=4), None)],
                next_cursor="next",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    payload = _payload(
        await _tool(mcp_server.list_workflows)(
            workspace_id=str(uuid.uuid4()),
            status="online",
            search="triage",
            limit=500,
        )
    )

    assert calls == [
        {"limit": 200, "cursor": None, "status": "online", "search": "triage"}
    ]
    assert payload["items"] == [
        {
            "id": str(workflow.id),
            "title": "Example workflow",
            "description": "Example description",
            "status": "offline",
            "version": 3,
            "alias": "triage",
            "latest_definition_version": 4,
        }
    ]
    assert payload["next_cursor"] == "next"
    assert payload["has_more"] is True


@pytest.mark.anyio
async def test_update_workflow_returns_id_and_mode(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)
    applied: list[dict[str, Any]] = []
    role = SimpleNamespace(scopes=VIEWER_SCOPES | frozenset({"workflow:update"}))

    async def _resolve(_workspace_id):
        return uuid.uuid4(), role

    async def _unmanaged(*_args):
        return None

    async def _apply(**kwargs):
        applied.append(kwargs)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_ensure_workflow_unmanaged", _unmanaged)
    monkeypatch.setattr(mcp_server, "_apply_workflow_yaml_update", _apply)
    _patch_workflow_service(monkeypatch, workflow)

    payload = _payload(
        await _tool(mcp_server.update_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            status="online",
            alias="",
        )
    )

    assert payload == {"id": str(workflow_id), "mode": "metadata"}
    update_params = applied[0]["update_params"]
    assert update_params.model_dump(exclude_unset=True) == {
        "status": "online",
        "alias": None,
    }
    assert applied[0]["yaml_payload"] is None


@pytest.mark.anyio
async def test_update_workflow_matches_route_scope(monkeypatch):
    workspace_id = uuid.uuid4()
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)
    role = SimpleNamespace(scopes=VIEWER_SCOPES)
    get_workflow = AsyncMock(return_value=workflow)
    with_session = MagicMock(
        return_value=_AsyncContext(
            SimpleNamespace(session=object(), get_workflow=get_workflow)
        )
    )
    ensure_unmanaged = AsyncMock()
    apply_update = AsyncMock()

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_ensure_workflow_unmanaged", ensure_unmanaged)
    monkeypatch.setattr(mcp_server, "_apply_workflow_yaml_update", apply_update)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService, "with_session", with_session
    )

    invoke = _tool(mcp_server.update_workflow)
    arguments = {
        "workspace_id": str(workspace_id),
        "workflow_id": str(workflow_id),
        "title": "Renamed workflow",
    }
    with pytest.raises(ToolError, match="Missing required scope: workflow:update"):
        await invoke(**arguments)

    with_session.assert_not_called()
    ensure_unmanaged.assert_not_awaited()
    get_workflow.assert_not_awaited()
    apply_update.assert_not_awaited()

    role.scopes = VIEWER_SCOPES | frozenset({"workflow:update"})
    payload = _payload(await invoke(**arguments))

    assert payload["id"] == str(workflow_id)
    with_session.assert_called_once()
    ensure_unmanaged.assert_awaited_once()
    get_workflow.assert_awaited_once()
    apply_update.assert_awaited_once()


@pytest.mark.anyio
async def test_update_workflow_missing_workflow_points_to_list_workflows(monkeypatch):
    role = SimpleNamespace(scopes=VIEWER_SCOPES | frozenset({"workflow:update"}))

    async def _resolve(_workspace_id):
        return uuid.uuid4(), role

    async def _unmanaged(*_args):
        return None

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_ensure_workflow_unmanaged", _unmanaged)
    _patch_workflow_service(monkeypatch, None)

    with pytest.raises(ToolError, match="not found. Use list_workflows"):
        await _tool(mcp_server.update_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(uuid.uuid4()),
            title="Renamed workflow",
        )


@pytest.mark.anyio
async def test_workflow_folder_tools_return_folder_id_and_path(monkeypatch):
    folder = SimpleNamespace(id=uuid.uuid4(), path="/soc/triage/")
    parent = SimpleNamespace(id=uuid.uuid4(), path="/archive/")
    calls: list[tuple[Any, ...]] = []

    class _FolderService:
        async def get_folder_by_path(self, path: str):
            return {"/soc/triage/": folder, "/archive/": parent}.get(path)

        async def rename_folder(self, folder_id, new_name):
            calls.append(("rename", folder_id, new_name))
            return SimpleNamespace(id=folder_id, path=f"/soc/{new_name}/")

        async def move_folder(self, folder_id, new_parent_id):
            calls.append(("move", folder_id, new_parent_id))
            return SimpleNamespace(id=folder_id, path="/archive/triage/")

        async def delete_folder(self, folder_id, *, recursive):
            calls.append(("delete", folder_id, recursive))

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )
    workspace_id = str(uuid.uuid4())

    renamed = _payload(
        await _tool(mcp_server.rename_workflow_folder)(
            workspace_id=workspace_id, path="/soc/triage", new_name="intake"
        )
    )
    moved = _payload(
        await _tool(mcp_server.move_workflow_folder)(
            workspace_id=workspace_id,
            path="/soc/triage/",
            destination_parent_path="/archive/",
        )
    )
    deleted = _payload(
        await _tool(mcp_server.delete_workflow_folder)(
            workspace_id=workspace_id, path="/soc/triage/", recursive=True
        )
    )

    assert renamed == {"folder_id": str(folder.id), "path": "/soc/intake/"}
    assert moved == {"folder_id": str(folder.id), "path": "/archive/triage/"}
    assert deleted == {"folder_id": str(folder.id), "path": "/soc/triage/"}
    assert calls == [
        ("rename", folder.id, "intake"),
        ("move", folder.id, parent.id),
        ("delete", folder.id, True),
    ]
    with pytest.raises(ToolError, match="not found. Use list_workflow_tree"):
        await _tool(mcp_server.rename_workflow_folder)(
            workspace_id=workspace_id, path="/missing/", new_name="intake"
        )


@pytest.mark.anyio
async def test_update_workspace_attachment_types_reads_without_echoing_workspace(
    monkeypatch,
):
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workspace:read"}),
    )
    workspace = SimpleNamespace(
        settings={"allowed_attachment_extensions": [".pdf"]},
    )

    class _WorkspaceService:
        def __init__(self, _session, role):
            _ = role

        async def get_workspace(self, _workspace_id):
            return workspace

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(object()),
    )
    monkeypatch.setattr(mcp_server, "WorkspaceService", _WorkspaceService)

    payload = _payload(
        await _tool(mcp_server.update_workspace_attachment_types)(
            workspace_id=str(workspace_id)
        )
    )

    assert set(payload) == {
        "allowed_extensions",
        "allowed_mime_types",
        "effective_allowed_extensions",
        "effective_allowed_mime_types",
    }
    assert payload["allowed_extensions"] == [".pdf"]
    assert payload["effective_allowed_extensions"] == [".pdf"]
    assert payload["allowed_mime_types"] is None
    assert payload["effective_allowed_mime_types"]
    with pytest.raises(ToolError, match="Missing required scope: workspace:update"):
        await _tool(mcp_server.update_workspace_attachment_types)(
            workspace_id=str(workspace_id), allowed_extensions=[".zip"]
        )


@pytest.mark.anyio
async def test_update_workspace_default_views_read_write_and_scope(monkeypatch):
    workspace_id = uuid.uuid4()
    viewer_role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workspace:read"}),
    )
    editor_role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workspace:read", "workspace:update"}),
    )
    active_role = viewer_role
    workspace = SimpleNamespace(
        settings={
            "default_case_view_id": "assigned_to_me",
            "default_run_view_id": None,
            "default_session_view_id": "approval_required",
        },
    )
    calls: list[str] = []

    class _WorkspaceService:
        def __init__(self, _session, role):
            _ = role

        async def get_workspace(self, _workspace_id):
            calls.append("get_workspace")
            return workspace

        async def update_workspace(self, ws, params):
            calls.append("update_workspace")
            patch = params.settings.model_dump(exclude_unset=True)
            ws.settings = {**(ws.settings or {}), **patch}
            return ws

    async def _resolve(_workspace_id):
        return workspace_id, active_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(object()),
    )
    monkeypatch.setattr(mcp_server, "WorkspaceService", _WorkspaceService)

    # Read fails before touching WorkspaceService when missing workspace:read
    active_role = viewer_role.model_copy(update={"scopes": frozenset()})
    with pytest.raises(ToolError, match="Missing required scope: workspace:read"):
        await _tool(mcp_server.update_workspace_default_views)(
            workspace_id=str(workspace_id)
        )
    assert calls == []

    # Read works with workspace:read
    active_role = viewer_role
    payload = _payload(
        await _tool(mcp_server.update_workspace_default_views)(
            workspace_id=str(workspace_id)
        )
    )
    assert payload == {
        "default_case_view_id": "assigned_to_me",
        "default_run_view_id": None,
        "default_session_view_id": "approval_required",
    }

    # Write fails before touching WorkspaceService when missing workspace:update
    calls.clear()
    with pytest.raises(ToolError, match="Missing required scope: workspace:update"):
        await _tool(mcp_server.update_workspace_default_views)(
            workspace_id=str(workspace_id),
            default_case_view_id="",
        )
    assert calls == []

    # Write succeeds with workspace:update and empty string clears default to None
    active_role = editor_role
    updated = _payload(
        await _tool(mcp_server.update_workspace_default_views)(
            workspace_id=str(workspace_id),
            default_case_view_id="",
            default_session_view_id="approval_required",
        )
    )
    assert updated == {
        "default_case_view_id": None,
        "default_run_view_id": None,
        "default_session_view_id": "approval_required",
    }
    assert calls == ["get_workspace", "update_workspace"]


def _chained_workflow_stub(workflow_id: uuid.UUID) -> SimpleNamespace:
    """Three trigger-reachable actions; the edit document sorts them by ref."""
    trigger_id = f"trigger-{workflow_id}"
    fetch_events = _action_stub(
        ref="fetch_events",
        type="core.http_request",
        inputs="url: https://example.invalid/events",
        upstream_edges=[{"source_id": trigger_id, "source_type": "trigger"}],
        position_x=10.0,
        position_y=20.0,
    )
    classify = _action_stub(
        ref="classify",
        type="core.transform.reshape",
        inputs="value: ${{ ACTIONS.fetch_events.result }}",
        control_flow={
            "run_if": "${{ FN.length(ACTIONS.fetch_events.result) > 0 }}",
            "environment": "staging",
        },
        upstream_edges=[
            {
                "source_id": str(fetch_events.id),
                "source_type": "udf",
                "source_handle": "success",
            }
        ],
        position_x=30.0,
        position_y=40.0,
    )
    build_alert = _action_stub(
        ref="build_alert",
        type="core.transform.reshape",
        inputs="value: ${{ var.item }}",
        control_flow={"for_each": "${{ for var.item in ACTIONS.classify.result }}"},
        upstream_edges=[
            {
                "source_id": str(classify.id),
                "source_type": "udf",
                "source_handle": "success",
            }
        ],
        position_x=50.0,
        position_y=60.0,
    )
    return _workflow_stub(
        id=workflow_id,
        entrypoint="fetch_events",
        actions=[fetch_events, classify, build_alert],
    )


def _patch_workflow_read(monkeypatch, workflow: SimpleNamespace) -> None:
    async def _resolve(_workspace_id):
        role = Role(
            type="service",
            service_id="tracecat-mcp",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            # `edit_workflow` needs it; it implies `workflow:read`.
            scopes=frozenset({"workflow:update"}),
        )
        return role.workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    _patch_workflow_service(monkeypatch, workflow)


@pytest.mark.anyio
async def test_list_workflow_activity_returns_service_activity(monkeypatch):
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    actor_id = uuid.uuid4()
    now = datetime.now(UTC)
    activity = WorkflowActivityPage(
        items=[
            WorkflowPublishedActivity(
                version=3,
                created_at=now,
                actor=ChangeSetRead(
                    actor_type=ChangeActorType.USER, actor_id=actor_id, via=None
                ),
            ),
            RunStartedActivity(
                wf_exec_id=f"{wf_id.short()}:exec-example",
                status="COMPLETED",
                trigger_type=TriggerType.MANUAL,
                created_at=now,
            ),
        ],
        users=[
            UserRead(
                id=actor_id,
                email="analyst@example.com",
                role=UserRole.BASIC,
                first_name="Example",
                last_name="Analyst",
                settings={"theme": "dark"},
            )
        ],
        since=now,
        next_cursor="next",
        has_more=True,
    )

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    class _ActivityService:
        async def list_activity(self, workflow_id, page):
            assert workflow_id == wf_id
            assert page == mcp_server.PageParams(limit=5, cursor="previous")
            return activity

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowActivityService,
        "with_session",
        lambda role: _AsyncContext(_ActivityService()),
    )

    result = _payload(
        await _tool(mcp_server.list_workflow_activity)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=wf_id.short(),
            limit=5,
            cursor="previous",
        )
    )
    published, run_started = result["items"]
    assert published["type"] == "workflow_published"
    assert published["version"] == 3
    assert published["actor"]["actor_type"] == "user"
    assert published["actor"]["actor_id"] == str(actor_id)
    assert run_started["type"] == "run_started"
    assert run_started["wf_exec_id"] == f"{wf_id.short()}:exec-example"
    assert run_started["status"] == "COMPLETED"
    assert run_started["trigger_type"] == "manual"
    assert result["users"] == [
        {
            "id": str(actor_id),
            "email": "analyst@example.com",
            "role": "basic",
            "first_name": "Example",
            "last_name": "Analyst",
            "is_active": True,
            "is_superuser": False,
            "is_verified": False,
        }
    ]
    assert result["next_cursor"] == "next"
    assert result["has_more"] is True


@pytest.mark.anyio
async def test_list_workflow_actions_returns_index_map(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)
    _patch_workflow_read(monkeypatch, workflow)

    async def _actions(_ws, _wf):
        return {"classify": SimpleNamespace(locked_execution_id="wf_example/exec_1")}

    monkeypatch.setattr(mcp_server, "_draft_actions_by_ref", _actions)
    expected_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )

    payload = _payload(
        await _tool(mcp_server.list_workflow_actions)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
        )
    )

    assert payload["draft_revision"] == expected_revision
    assert payload["entrypoint"]["ref"] == "fetch_events"
    assert payload["actions"] == [
        {
            "index": 0,
            "ref": "build_alert",
            "action": "core.transform.reshape",
            "depends_on": ["classify"],
            "has_run_if": False,
            "has_for_each": True,
            "environment": None,
            "locked_execution_id": None,
        },
        {
            "index": 1,
            "ref": "classify",
            "action": "core.transform.reshape",
            "depends_on": ["fetch_events"],
            "has_run_if": True,
            "has_for_each": False,
            "environment": "staging",
            "locked_execution_id": "wf_example/exec_1",
        },
        {
            "index": 2,
            "ref": "fetch_events",
            "action": "core.http_request",
            "depends_on": [],
            "has_run_if": False,
            "has_for_each": False,
            "environment": None,
            "locked_execution_id": None,
        },
    ]
    assert "args" not in json.dumps(payload)


@pytest.mark.anyio
async def test_get_workflow_action_returns_full_action_and_layout(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)
    _patch_workflow_read(monkeypatch, workflow)

    payload = _payload(
        await _tool(mcp_server.get_workflow_action)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            ref="classify",
        )
    )

    assert payload["index"] == 1
    assert payload["action"]["ref"] == "classify"
    assert payload["action"]["args"] == {"value": "${{ ACTIONS.fetch_events.result }}"}
    assert payload["action"]["run_if"] == (
        "${{ FN.length(ACTIONS.fetch_events.result) > 0 }}"
    )
    assert payload["layout"] == {
        "ref": "classify",
        "x": 30.0,
        "y": 40.0,
        "position": None,
    }
    assert payload["draft_revision"]


@pytest.mark.anyio
async def test_get_workflow_graph_returns_mermaid_and_upstream_gates(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)
    _patch_workflow_read(monkeypatch, workflow)

    payload = _payload(
        await _tool(mcp_server.get_workflow_graph)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
        )
    )

    assert payload["mermaid"].splitlines() == [
        "flowchart TD",
        "  trigger([trigger])",
        '  build_alert["build_alert<br/>core.transform.reshape'
        '<br/>for_each: for var.item in ACTIONS.classify.result"]',
        '  classify["classify<br/>core.transform.reshape'
        '<br/>if: FN.length(ACTIONS.fetch_events.result) #gt; 0"]',
        '  fetch_events["fetch_events<br/>core.http_request"]',
        "  classify --> build_alert",
        "  fetch_events --> classify",
        "  trigger --> fetch_events",
    ]
    gates = {action["ref"]: action["gated_by"] for action in payload["actions"]}
    assert gates == {
        "build_alert": ["classify"],
        "classify": [],
        "fetch_events": [],
    }
    assert "args" not in json.dumps(payload)
    assert payload["draft_revision"]


def test_build_workflow_graph_renders_error_edges_joins_and_reserved_refs():
    mermaid, actions = build_workflow_graph(
        [
            ActionStatement(
                ref="call_api",
                action="core.http_request",
                run_if='${{ TRIGGER.kind == "alert" }}',
            ),
            ActionStatement(
                ref="end",
                action="core.transform.reshape",
                depends_on=["call_api.error"],
            ),
            ActionStatement(
                ref="merge",
                action="core.transform.reshape",
                depends_on=["call_api", "end"],
                join_strategy=JoinStrategy.ANY,
            ),
        ]
    )

    assert (
        '  call_api["call_api<br/>core.http_request'
        '<br/>if: TRIGGER.kind == #quot;alert#quot;"]'
    ) in mermaid
    assert "  call_api -. error .-> end_" in mermaid
    assert (
        '  merge["merge<br/>core.transform.reshape'
        '<br/>join: any (one parent is enough)"]'
    ) in mermaid
    assert "  end_ --> merge" in mermaid
    assert [action.gated_by for action in actions] == [
        [],
        ["call_api"],
        ["call_api"],
    ]


def test_build_workflow_graph_any_join_keeps_only_gates_on_every_path():
    _, actions = build_workflow_graph(
        [
            ActionStatement(
                ref="enrich",
                action="core.http_request",
                run_if="${{ TRIGGER.enrich }}",
            ),
            ActionStatement(ref="lookup", action="core.http_request"),
            ActionStatement(
                ref="any_merge",
                action="core.transform.reshape",
                depends_on=["enrich", "lookup"],
                join_strategy=JoinStrategy.ANY,
            ),
            ActionStatement(
                ref="all_merge",
                action="core.transform.reshape",
                depends_on=["enrich", "lookup"],
            ),
            ActionStatement(
                ref="notify",
                action="core.transform.reshape",
                depends_on=["any_merge"],
            ),
        ]
    )

    gates = {action.ref: action.gated_by for action in actions}
    assert gates == {
        "enrich": [],
        "lookup": [],
        "any_merge": [],
        "all_merge": ["enrich"],
        "notify": [],
    }


@pytest.mark.anyio
async def test_get_workflow_action_unknown_ref_lists_valid_refs(monkeypatch):
    workflow_id = uuid.uuid4()
    _patch_workflow_read(monkeypatch, _chained_workflow_stub(workflow_id))

    with pytest.raises(ToolError, match="not found") as exc_info:
        await _tool(mcp_server.get_workflow_action)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            ref="missing_step",
        )

    message = str(exc_info.value)
    assert "'missing_step'" in message
    assert "'build_alert'" in message
    assert "'classify'" in message
    assert "'fetch_events'" in message


def test_build_workflow_edit_document_normalizes_null_schedule_timeout() -> None:
    workflow = _workflow_stub(schedules=[_schedule_stub(timeout=None)])

    document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )

    assert document.schedules is not None
    assert len(document.schedules) == 1
    assert document.schedules[0].timeout == 0


def test_build_workflow_edit_document_sorts_schedules_by_canonical_content() -> None:
    schedule_a = _schedule_stub(
        id=uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        cron="30 * * * *",
        status="offline",
        timeout=30.0,
    )
    schedule_b = _schedule_stub(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        cron="0 * * * *",
        status="online",
        timeout=0.0,
    )
    workflow_one = _workflow_stub(schedules=[schedule_a, schedule_b])
    workflow_two = _workflow_stub(
        schedules=[
            _schedule_stub(
                id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
                cron="30 * * * *",
                status="offline",
                timeout=30.0,
            ),
            _schedule_stub(
                id=uuid.UUID("ffffffff-ffff-ffff-ffff-fffffffffffe"),
                cron="0 * * * *",
                status="online",
                timeout=0.0,
            ),
        ]
    )

    document_one = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow_one)
    )
    document_two = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow_two)
    )

    assert [schedule.cron for schedule in document_one.schedules] == [
        "0 * * * *",
        "30 * * * *",
    ]
    assert [
        schedule.model_dump(mode="json") for schedule in document_one.schedules
    ] == [schedule.model_dump(mode="json") for schedule in document_two.schedules]


def test_build_workflow_edit_document_omits_invalid_online_case_trigger() -> None:
    workflow = _workflow_stub(
        case_trigger=SimpleNamespace(
            id=uuid.uuid4(),
            workflow_id=uuid.uuid4(),
            status="online",
            event_types=[],
            tag_filters=[],
        )
    )

    document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )

    assert document.case_trigger is None


def test_build_workflow_edit_document_converts_short_legacy_title() -> None:
    """Legacy/imported metadata that violates WorkflowEditMetadata bounds.

    ``DSLInput`` (the import/upload write path) accepts a bare-string title with
    no length bounds, so a 1-2 character title can be persisted. The edit-document
    read path re-validates with ``WorkflowEditMetadata`` (title 3-100 chars).
    Without conversion the raw Pydantic ``ValidationError`` would escape callers
    (which only map ``WorkflowEditError``) as an opaque 500; assert it is a
    structured ``WorkflowEditError`` the agent can read and repair instead.
    """
    workflow = _workflow_stub(title="hi")

    with pytest.raises(draft.WorkflowEditError) as exc_info:
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )

    error = exc_info.value
    assert not error.conflict
    assert error.code == "validation_error"
    assert error.details is not None
    assert error.details["type"] == "validation_error"
    # The offending field is surfaced so the agent knows what to fix.
    error_locs = [tuple(item["loc"]) for item in error.details["errors"]]
    assert ("title",) in error_locs


def test_build_workflow_edit_document_converts_long_legacy_description() -> None:
    """A >1000 char legacy description converts to a WorkflowEditError, not a 500."""
    workflow = _workflow_stub(description="x" * 1001)

    with pytest.raises(draft.WorkflowEditError) as exc_info:
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )

    error = exc_info.value
    assert error.code == "validation_error"
    assert error.details is not None
    error_locs = [tuple(item["loc"]) for item in error.details["errors"]]
    assert ("description",) in error_locs


def test_compute_workflow_edit_revision_normalizes_layout_position_aliases() -> None:
    workflow = _workflow_stub(
        trigger_position_x=10.0,
        trigger_position_y=20.0,
        actions=[_action_stub(position_x=30.0, position_y=40.0)],
    )
    document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    alias_payload = json.loads(
        json.dumps(draft.workflow_edit_document_payload(document))
    )
    alias_payload["layout"]["trigger"] = {"position": {"x": 10.0, "y": 20.0}}
    alias_payload["layout"]["actions"][0] = {
        "ref": "step_a",
        "position": {"x": 30.0, "y": 40.0},
    }
    alias_document = mcp_server.WorkflowEditDocument.model_validate(alias_payload)

    assert alias_document.layout.trigger is not None
    assert alias_document.layout.trigger.x == 10.0
    assert alias_document.layout.trigger.y == 20.0
    assert alias_document.layout.trigger.position is None
    assert alias_document.layout.actions[0].position is None
    assert draft.compute_workflow_edit_revision(
        alias_document
    ) == draft.compute_workflow_edit_revision(document)


def test_workflow_edit_document_rejects_null_layout_actions() -> None:
    workflow = _workflow_stub(actions=[_action_stub()])
    payload = draft.workflow_edit_document_payload(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    payload["layout"]["actions"] = None

    with pytest.raises(ValidationError, match="Input should be a valid list"):
        mcp_server.WorkflowEditDocument.model_validate(payload)


@pytest.mark.anyio
async def test_replace_workflow_definition_from_dsl_uses_existing_workflow() -> None:
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(
        id=workflow_id,
        title="Original workflow",
        description="Original description",
        entrypoint="start",
        expects={},
        expects_order=None,
        config={},
        returns=None,
        actions=[],
    )
    updated_payload = draft.workflow_edit_document_payload(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    updated_payload["metadata"]["title"] = "Updated workflow"
    updated_payload["definition"]["entrypoint"]["ref"] = "trigger"
    updated_payload["definition"]["actions"] = [
        {
            "ref": "step_a",
            "action": "core.noop",
            "args": {},
            "depends_on": [],
            "description": "",
        }
    ]
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)
    dsl = draft.workflow_edit_document_to_dsl(updated_document)

    captured: dict[str, Any] = {}

    class _FakeSession:
        def add(self, obj: Any) -> None:
            _ = obj

        async def execute(self, stmt: Any) -> None:
            _ = stmt

        async def flush(self) -> None:
            return None

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

    async def _create_actions_from_dsl(
        dsl_arg: Any,
        wf_id: Any,
        action_positions: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        captured["dsl"] = dsl_arg
        captured["workflow_id"] = wf_id
        captured["action_positions"] = action_positions

    service = SimpleNamespace(
        session=_FakeSession(),
        workspace_id=uuid.uuid4(),
        create_actions_from_dsl=_create_actions_from_dsl,
    )
    await draft.replace_workflow_definition_from_dsl(
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        dsl=dsl,
        action_positions={"step_a": (10.0, 20.0)},
    )

    assert workflow.title == "Updated workflow"
    assert workflow.entrypoint == "trigger"
    assert captured["workflow_id"] == workflow_id
    assert captured["action_positions"] == {"step_a": (10.0, 20.0)}


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_refreshes_related_state_before_response_revision(
    monkeypatch,
):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    class _FakeSession:
        def __init__(self) -> None:
            self.refresh_calls: list[list[str] | None] = []

        def add(self, obj):
            _ = obj

        async def commit(self):
            return None

        async def refresh(self, obj, attrs=None):
            _ = obj
            self.refresh_calls.append(list(attrs) if attrs is not None else None)

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = _FakeSession()
            self.events = _events_stub()

        async def get_workflow(self, _wf_id, *, for_update: bool = False):
            _ = for_update
            return workflow

    workflow_service = _WorkflowService()

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(workflow_service),
    )

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/metadata/title",
                    "value": "Updated flow",
                }
            ],
        )
    )

    assert payload["applied"] is True
    assert [
        "actions",
        "schedules",
        "case_trigger",
    ] in workflow_service.session.refresh_calls


@pytest.mark.anyio
async def test_edit_workflow_needs_workflow_update(monkeypatch):
    """A viewer can't edit a workflow (or its case trigger) over MCP: the
    tool needs `workflow:update`, as `PUT /workflows/{id}/draft` does."""
    viewer = Role(
        type="user",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=frozenset({"workflow:read"}),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID | None, Role]:
        return viewer.workspace_id, viewer

    opened = MagicMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.WorkflowsManagementService, "with_session", opened)

    with pytest.raises(ToolError, match="Missing required scope: workflow:update"):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(viewer.workspace_id),
            workflow_id=str(uuid.uuid4()),
            base_revision="any",
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/case_trigger",
                    "value": {
                        "status": "online",
                        "event_types": ["case_created"],
                        "tag_filters": [],
                    },
                }
            ],
        )
    opened.assert_not_called()


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_validate_only_does_not_persist(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = SimpleNamespace(
        id=workflow_id,
        title="Example workflow",
        description="Example description",
        status="offline",
        version=None,
        alias=None,
        entrypoint=None,
        error_handler=None,
        expects={},
        expects_order=None,
        returns=None,
        config={},
        actions=[],
        schedules=[],
        case_trigger=None,
        trigger_position_x=0.0,
        trigger_position_y=0.0,
        viewport_x=0.0,
        viewport_y=0.0,
        viewport_zoom=1.0,
    )

    _patch_workflow_service(monkeypatch, workflow)

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/metadata/title",
                    "value": "Validated flow",
                }
            ],
            validate_only=True,
        )
    )

    assert payload["applied"] is False
    assert workflow.title == "Example workflow"


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_validate_only_rejects_invalid_schedule(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    _patch_workflow_service(monkeypatch, workflow)

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )

    with pytest.raises(ToolError, match="Invalid workflow schedule"):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/schedules",
                    "value": [{"cron": "not a cron", "status": "online"}],
                }
            ],
            validate_only=True,
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_validate_only_runs_full_definition_validation(monkeypatch):
    validation_error = ValidationResult.new(
        type=ValidationResultType.DSL,
        status="error",
        msg="invalid workflow definition",
        detail=[
            ValidationDetail(
                type="action.input",
                msg="bad action args",
                loc=("actions", "step_a", "args"),
            )
        ],
    )
    validation_calls: list[Any] = []

    async def _validate_dsl(*_args, **kwargs):
        validation_calls.append(kwargs)
        return {validation_error}

    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    monkeypatch.setattr(draft, "validate_dsl", _validate_dsl)
    _patch_workflow_service(monkeypatch, workflow)

    draft_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    base_revision = draft.compute_workflow_edit_revision(draft_document)

    with pytest.raises(ToolError) as exc_info:
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/definition/actions",
                    "value": [
                        {
                            "ref": "step_a",
                            "action": "core.transform.reshape",
                            "args": {},
                            "depends_on": [],
                        }
                    ],
                }
            ],
            validate_only=True,
        )

    payload = json.loads(cast(str, exc_info.value.args[0]))
    assert payload["type"] == "validation_error"
    assert payload["errors"][0]["message"] == "invalid workflow definition"
    assert validation_calls


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_updates_metadata_with_disconnected_layout_actions(
    monkeypatch,
):
    workflow_id = uuid.uuid4()
    trigger_id = f"trigger-{workflow_id}"
    connected_action = _action_stub(
        ref="step_a",
        upstream_edges=[{"source_id": trigger_id, "source_type": "trigger"}],
        position_x=10.0,
        position_y=20.0,
    )
    disconnected_action = _action_stub(
        ref="step_orphan",
        position_x=30.0,
        position_y=40.0,
    )
    workflow = _workflow_stub(
        id=workflow_id,
        actions=[disconnected_action, connected_action],
    )

    class _FakeSession:
        def add(self, obj):
            _ = obj

        async def commit(self):
            return None

        async def refresh(self, obj, attrs=None):
            _ = obj, attrs

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = _FakeSession()
            self.events = _events_stub()

        async def get_workflow(self, _wf_id, *, for_update: bool = False):
            _ = for_update
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/metadata/title",
                    "value": "Updated disconnected flow",
                }
            ],
        )
    )

    assert payload["applied"] is True
    assert workflow.title == "Updated disconnected flow"


@pytest.mark.anyio
async def test_persist_workflow_edit_document_ignores_stale_layout_refs_after_definition_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_id = uuid.uuid4()
    trigger_id = f"trigger-{workflow_id}"
    connected_action = _action_stub(
        ref="step_a",
        upstream_edges=[{"source_id": trigger_id, "source_type": "trigger"}],
        position_x=10.0,
        position_y=20.0,
    )
    orphan_action = _action_stub(
        ref="step_orphan",
        position_x=30.0,
        position_y=40.0,
    )
    workflow = _workflow_stub(
        id=workflow_id,
        trigger_position_x=1.0,
        trigger_position_y=2.0,
        actions=[orphan_action, connected_action],
    )
    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    updated_payload["definition"]["returns"] = {"status": "ok"}
    updated_payload["layout"]["trigger"]["x"] = 99.0
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    class _FakeSession:
        def add(self, obj: Any) -> None:
            _ = obj

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

        async def commit(self) -> None:
            return None

    async def _replace_definition_from_dsl(**kwargs: Any) -> None:
        kwargs["workflow"].actions = [connected_action]

    monkeypatch.setattr(
        draft,
        "replace_workflow_definition_from_dsl",
        _replace_definition_from_dsl,
    )

    service = SimpleNamespace(
        session=_FakeSession(),
        workspace_id=uuid.uuid4(),
        events=_events_stub(),
    )
    await draft.persist_workflow_edit_document(
        role=_edit_role(),
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        original_document=original_document,
        updated_document=updated_document,
    )

    assert workflow.trigger_position_x == 99.0
    assert workflow.actions == [connected_action]


@pytest.mark.anyio
async def test_persist_workflow_edit_document_skips_reorder_only_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_id = uuid.uuid4()
    trigger_id = f"trigger-{workflow_id}"
    action_a = _action_stub(
        ref="step_a",
        upstream_edges=[{"source_id": trigger_id, "source_type": "trigger"}],
        position_x=10.0,
        position_y=20.0,
    )
    action_b = _action_stub(
        ref="step_b",
        upstream_edges=[
            {
                "source_id": str(action_a.id),
                "source_type": "udf",
                "source_handle": "success",
            }
        ],
        position_x=30.0,
        position_y=40.0,
    )
    workflow = _workflow_stub(
        id=workflow_id,
        actions=[action_b, action_a],
        schedules=[
            _schedule_stub(cron="30 * * * *", timeout=30.0),
            _schedule_stub(cron="0 * * * *", timeout=0.0),
        ],
    )
    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    updated_payload["definition"]["actions"] = list(
        reversed(updated_payload["definition"]["actions"])
    )
    updated_payload["layout"]["actions"] = list(
        reversed(updated_payload["layout"]["actions"])
    )
    updated_payload["schedules"] = list(reversed(updated_payload["schedules"]))
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    class _FakeSession:
        def add(self, obj: Any) -> None:
            raise AssertionError(f"unexpected add({obj!r})")

        async def execute(self, stmt: Any) -> None:
            raise AssertionError(f"unexpected execute({stmt!r})")

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            raise AssertionError(f"unexpected refresh({obj!r}, {attrs!r})")

        async def commit(self) -> None:
            raise AssertionError("unexpected commit()")

    async def _replace_definition_from_dsl(**kwargs: Any) -> None:
        raise AssertionError(f"unexpected definition replacement: {kwargs!r}")

    monkeypatch.setattr(
        draft,
        "replace_workflow_definition_from_dsl",
        _replace_definition_from_dsl,
    )

    service = SimpleNamespace(session=_FakeSession(), workspace_id=uuid.uuid4())
    await draft.persist_workflow_edit_document(
        role=_edit_role(),
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        original_document=original_document,
        updated_document=updated_document,
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_validate_only_canonicalizes_draft_revision(monkeypatch):
    workflow_id = uuid.uuid4()
    trigger_id = f"trigger-{workflow_id}"
    action_a = _action_stub(
        ref="step_a",
        upstream_edges=[{"source_id": trigger_id, "source_type": "trigger"}],
        position_x=10.0,
        position_y=20.0,
    )
    action_b = _action_stub(
        ref="step_b",
        upstream_edges=[
            {
                "source_id": str(action_a.id),
                "source_type": "udf",
                "source_handle": "success",
            }
        ],
        position_x=30.0,
        position_y=40.0,
    )
    workflow = _workflow_stub(
        id=workflow_id,
        actions=[action_b, action_a],
        schedules=[
            _schedule_stub(cron="30 * * * *", timeout=30.0),
            _schedule_stub(cron="0 * * * *", timeout=0.0),
        ],
    )

    _patch_workflow_service(monkeypatch, workflow)

    draft_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    base_revision = draft.compute_workflow_edit_revision(draft_document)
    reversed_definition_actions = list(
        reversed(draft_document.definition.model_dump(mode="json")["actions"])
    )
    reversed_layout_actions = list(
        reversed(draft_document.layout.model_dump(mode="json")["actions"])
    )
    reversed_schedules = list(
        reversed(
            [schedule.model_dump(mode="json") for schedule in draft_document.schedules]
        )
    )

    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/definition/actions",
                    "value": reversed_definition_actions,
                },
                {
                    "op": "replace",
                    "path": "/layout/actions",
                    "value": reversed_layout_actions,
                },
                {
                    "op": "replace",
                    "path": "/schedules",
                    "value": reversed_schedules,
                },
            ],
            validate_only=True,
        )
    )

    assert payload["applied"] is False
    assert payload["draft_revision"] == base_revision


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_validate_only_revision_drops_inert_case_trigger(
    monkeypatch,
):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    _patch_workflow_service(monkeypatch, workflow)

    draft_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    base_revision = draft.compute_workflow_edit_revision(draft_document)

    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "add",
                    "path": "/case_trigger",
                    "value": {
                        "status": "offline",
                        "event_types": [],
                        "tag_filters": [],
                    },
                }
            ],
            validate_only=True,
        )
    )

    assert payload["applied"] is False
    assert payload["draft_revision"] == base_revision


@pytest.mark.anyio
async def test_edit_workflow_validate_only_resolves_ref_paths_and_returns_actions(
    monkeypatch,
):
    async def _validate_dsl(*_args, **_kwargs):
        return set()

    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)
    _patch_workflow_read(monkeypatch, workflow)
    monkeypatch.setattr(draft, "validate_dsl", _validate_dsl)

    draft_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    base_revision = draft.compute_workflow_edit_revision(draft_document)

    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                # Remove the first action so later refs must re-resolve.
                {"op": "remove", "path": "/definition/actions/@build_alert"},
                {"op": "remove", "path": "/layout/actions/@build_alert"},
                {
                    "op": "replace",
                    "path": "/definition/actions/@fetch_events/args/url",
                    "value": "https://example.invalid/v2/events",
                },
                {
                    "op": "add",
                    "path": "/definition/actions/@notify_owner",
                    "value": {
                        "ref": "notify_owner",
                        "action": "core.transform.reshape",
                        "depends_on": ["classify"],
                        "args": {"value": "${{ ACTIONS.classify.result }}"},
                    },
                },
                {
                    "op": "add",
                    "path": "/layout/actions/@notify_owner",
                    "value": {"ref": "notify_owner", "x": 70.0, "y": 80.0},
                },
            ],
            validate_only=True,
        )
    )

    assert payload["applied"] is False
    # Reported in post-save (ref-sorted) order, not patch order.
    assert payload["actions"] == [
        {"index": 0, "ref": "classify"},
        {"index": 1, "ref": "fetch_events"},
        {"index": 2, "ref": "notify_owner"},
    ]


@pytest.mark.anyio
async def test_edit_workflow_unknown_ref_path_names_ref(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)
    _patch_workflow_read(monkeypatch, workflow)
    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )

    with pytest.raises(ToolError, match="Unknown action ref 'ghost'"):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {
                    "op": "replace",
                    "path": "/definition/actions/@ghost/args/url",
                    "value": "https://example.invalid",
                }
            ],
            validate_only=True,
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_apply_returns_post_save_action_map(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _chained_workflow_stub(workflow_id)

    class _FakeSession:
        def add(self, obj):
            _ = obj

        async def commit(self):
            return None

        async def refresh(self, obj, attrs=None):
            _ = obj, attrs

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = _FakeSession()
            self.events = _events_stub()

        async def get_workflow(self, _wf_id, *, for_update: bool = False):
            _ = for_update
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )
    payload = _payload(
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[
                {"op": "replace", "path": "/metadata/title", "value": "Renamed flow"}
            ],
        )
    )

    assert payload["applied"] is True
    assert payload["actions"] == [
        {"index": 0, "ref": "build_alert"},
        {"index": 1, "ref": "classify"},
        {"index": 2, "ref": "fetch_events"},
    ]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_refuses_a_managed_workflow(monkeypatch):
    workflow = _workflow_stub()
    _patch_workflow_service(monkeypatch, workflow)
    monkeypatch.setattr(
        mcp_server,
        "ensure_unmanaged",
        AsyncMock(
            side_effect=ManagedResourceLockedError(
                SyncResourceType.WORKFLOW, workflow.id
            )
        ),
    )

    with pytest.raises(ToolError, match=re.escape(LOCKED_MESSAGE)):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow.id),
            base_revision="any",
            patch_ops=[
                {"op": "replace", "path": "/metadata/title", "value": "Updated flow"}
            ],
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_rejects_stale_revision(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = SimpleNamespace(
        id=workflow_id,
        title="Example workflow",
        description="Example description",
        status="offline",
        version=None,
        alias=None,
        entrypoint=None,
        error_handler=None,
        expects={},
        expects_order=None,
        returns=None,
        config={},
        actions=[],
        schedules=[],
        case_trigger=None,
        trigger_position_x=0.0,
        trigger_position_y=0.0,
        viewport_x=0.0,
        viewport_y=0.0,
        viewport_zoom=1.0,
    )

    _patch_workflow_service(monkeypatch, workflow)

    with pytest.raises(ToolError) as exc_info:
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision="stale-revision",
            patch_ops=[
                {"op": "replace", "path": "/metadata/title", "value": "Updated flow"}
            ],
        )

    payload = cast(dict[str, Any], exc_info.value.args[0])
    assert payload["status"] == "conflict"
    assert payload["current_revision"]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("/version", 2),
        ("/definition/config/scheduler", "static"),
        ("/definition/actions/0/id", "00000000-0000-0000-0000-000000000000"),
    ],
)
def test_parse_workflow_edit_request_rejects_forbidden_paths(path, value):
    with pytest.raises(draft.WorkflowEditError, match="not editable via edit_workflow"):
        draft.parse_workflow_edit_request(
            base_revision="revision",
            patch_ops=[{"op": "add", "path": path, "value": value}],
            validate_only=False,
        )


@pytest.mark.parametrize(
    ("patch_ops", "expected_path"),
    [
        (
            [{"op": "remove", "path": "/schedules/0/status"}],
            "/schedules/0/status",
        ),
        (
            [
                {
                    "op": "move",
                    "from": "/schedules/0/status",
                    "path": "/metadata/title",
                }
            ],
            "/schedules/0/status",
        ),
        (
            [{"op": "remove", "path": "/case_trigger/status"}],
            "/case_trigger/status",
        ),
        (
            [
                {
                    "op": "move",
                    "from": "/case_trigger/status",
                    "path": "/metadata/title",
                }
            ],
            "/case_trigger/status",
        ),
    ],
)
def test_parse_workflow_edit_request_rejects_removing_trigger_status(
    patch_ops,
    expected_path,
):
    with pytest.raises(
        draft.WorkflowEditError,
        match=re.escape(f"Patch path '{expected_path}' cannot be removed"),
    ):
        draft.parse_workflow_edit_request(
            base_revision="revision",
            patch_ops=patch_ops,
            validate_only=False,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("patch_path", "expected_path"),
    [
        ("/schedules/0", "/schedules/0/status"),
        ("/schedules", "/schedules/0/status"),
        ("/case_trigger", "/case_trigger/status"),
    ],
)
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_rejects_trigger_parent_replace_that_omits_status(
    monkeypatch,
    patch_path,
    expected_path,
):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(
        id=workflow_id,
        schedules=[_schedule_stub(workflow_id=workflow_id, status="offline")],
        case_trigger=_case_trigger_stub(workflow_id=workflow_id, status="online"),
    )

    _patch_workflow_service(monkeypatch, workflow)

    draft_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    base_revision = draft.compute_workflow_edit_revision(draft_document)
    document_payload = draft.workflow_edit_document_payload(draft_document)
    if patch_path == "/case_trigger":
        value = document_payload["case_trigger"]
        del value["status"]
    else:
        value = document_payload["schedules"][0]
        del value["status"]
        if patch_path == "/schedules":
            value = [value]

    with pytest.raises(
        ToolError,
        match=re.escape(f"Patch path '{expected_path}' cannot be removed"),
    ):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[{"op": "replace", "path": patch_path, "value": value}],
            validate_only=True,
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_rejects_unknown_nested_fields(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = SimpleNamespace(
        id=workflow_id,
        title="Example workflow",
        description="Example description",
        status="offline",
        version=None,
        alias=None,
        entrypoint=None,
        error_handler=None,
        expects={},
        expects_order=None,
        returns=None,
        config={},
        actions=[],
        schedules=[],
        case_trigger=None,
        trigger_position_x=0.0,
        trigger_position_y=0.0,
        viewport_x=0.0,
        viewport_y=0.0,
        viewport_zoom=1.0,
    )

    _patch_workflow_service(monkeypatch, workflow)

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )

    with pytest.raises(ToolError, match="Extra inputs are not permitted"):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=[{"op": "add", "path": "/definition/config/foo", "value": "bar"}],
            validate_only=True,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("patch_ops", "expected_path"),
    [
        (
            [
                {
                    "op": "replace",
                    "path": "/definition/config",
                    "value": {"scheduler": "static"},
                }
            ],
            "/definition/config/scheduler",
        ),
        (
            [
                {
                    "op": "replace",
                    "path": "/definition/actions",
                    "value": [
                        {
                            "id": "00000000-0000-0000-0000-000000000000",
                            "ref": "step_a",
                            "action": "core.noop",
                            "args": {},
                            "depends_on": [],
                        }
                    ],
                }
            ],
            "/definition/actions/0/id",
        ),
    ],
)
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_edit_workflow_rejects_excluded_nested_fields_in_parent_replace(
    monkeypatch,
    patch_ops,
    expected_path,
):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    _patch_workflow_service(monkeypatch, workflow)

    base_revision = draft.compute_workflow_edit_revision(
        draft.build_workflow_edit_document(
            cast(draft._WorkflowEditDocumentSource, workflow)
        )
    )

    with pytest.raises(
        ToolError,
        match=re.escape(
            f"Patch path '{expected_path}' is not editable via edit_workflow"
        ),
    ):
        await _tool(mcp_server.edit_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            base_revision=base_revision,
            patch_ops=patch_ops,
            validate_only=True,
        )


@pytest.mark.anyio
async def test_persist_workflow_edit_document_applies_metadata_with_definition_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _workflow_stub(status="offline", alias=None)
    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    updated_payload["metadata"]["status"] = "online"
    updated_payload["metadata"]["alias"] = "new-alias"
    updated_payload["definition"]["actions"] = [
        {
            "ref": "step_a",
            "action": "core.noop",
            "args": {},
            "depends_on": [],
            "description": "",
        }
    ]
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    class _FakeSession:
        def add(self, obj: Any) -> None:
            _ = obj

        async def execute(self, stmt: Any) -> None:
            _ = stmt

        async def flush(self) -> None:
            return None

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

        async def commit(self) -> None:
            return None

    captured: dict[str, Any] = {}

    async def _replace_definition_from_dsl(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(
        draft,
        "replace_workflow_definition_from_dsl",
        _replace_definition_from_dsl,
    )

    events = _events_stub()
    service = SimpleNamespace(
        session=_FakeSession(), workspace_id=uuid.uuid4(), events=events
    )
    await draft.persist_workflow_edit_document(
        role=_edit_role(),
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        original_document=original_document,
        updated_document=updated_document,
    )

    assert captured["workflow"] is workflow
    assert workflow.status == "online"
    assert workflow.alias == "new-alias"
    events.recording_update.assert_called_once_with(workflow.id)


@pytest.mark.anyio
async def test_persist_workflow_edit_document_preserves_offline_schedule_status_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _workflow_stub()
    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    updated_payload["schedules"] = [
        {
            "cron": "0 * * * *",
            "status": "offline",
            "inputs": {},
            "timeout": 0,
        }
    ]
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    class _FakeSession:
        def add(self, obj: Any) -> None:
            _ = obj

        def expire(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

        async def commit(self) -> None:
            return None

    updated_schedules: list[tuple[uuid.UUID, Any]] = []
    replace_schedules_called = False

    async def _replace_schedules(**kwargs: Any) -> None:
        nonlocal replace_schedules_called
        _ = kwargs
        replace_schedules_called = True

    class _FakeWorkflowSchedulesService:
        def __init__(self, session: Any, role: Any) -> None:
            _ = session, role

        async def update_schedule(self, schedule_id: uuid.UUID, params: Any) -> None:
            updated_schedules.append((schedule_id, params))

    monkeypatch.setattr(draft, "replace_workflow_schedules", _replace_schedules)
    monkeypatch.setattr(
        draft,
        "WorkflowSchedulesService",
        _FakeWorkflowSchedulesService,
    )

    service = SimpleNamespace(
        session=_FakeSession(),
        workspace_id=uuid.uuid4(),
        events=_events_stub(),
    )
    await draft.persist_workflow_edit_document(
        role=_edit_role(),
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        original_document=original_document,
        updated_document=updated_document,
    )

    assert replace_schedules_called is True
    assert updated_schedules == []


@pytest.mark.anyio
async def test_replace_workflow_schedules_creates_schedules_with_payload_status() -> (
    None
):
    workflow_id = uuid.uuid4()
    replace_calls: list[tuple[Any, list[Any], bool]] = []

    class _FakeWorkflowSchedulesService:
        # The edit-document path delegates to the workflow:update-scoped
        # replace_schedules surface (not the per-schedule create/delete scopes),
        # so the fake mirrors that single entry point.
        async def replace_schedules(
            self,
            workflow_id: uuid.UUID,
            schedules: list[Any],
            commit: bool = True,
        ) -> None:
            replace_calls.append((workflow_id, list(schedules), commit))

    await draft.replace_workflow_schedules(
        service=cast(Any, _FakeWorkflowSchedulesService()),
        workflow_id=cast(Any, workflow_id),
        schedules=[
            draft.WorkflowSchedule(
                cron="0 * * * *",
                status="offline",
                inputs={},
                timeout=0,
            ),
            draft.WorkflowSchedule(
                cron="30 * * * *",
                status="online",
                inputs={},
                timeout=0,
            ),
        ],
    )

    assert len(replace_calls) == 1
    called_workflow_id, created_params, commit = replace_calls[0]
    assert called_workflow_id == workflow_id
    assert commit is False
    assert [params.status for params in created_params] == ["offline", "online"]


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_apply_workflow_yaml_update_replaces_schedules_without_stale_state(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: replacing schedules must not leave deleted Schedule
    instances in the eagerly-loaded workflow.schedules collection, where the
    save-update cascade from session.add(workflow) raises
    "Instance '<Schedule ...>' has been deleted".
    """

    async def _create_schedule(**kwargs: Any) -> Any:
        _ = kwargs
        return SimpleNamespace(id="fake-temporal-handle")

    async def _delete_schedule(schedule_id: Any) -> None:
        _ = schedule_id

    monkeypatch.setattr(schedules_bridge, "create_schedule", _create_schedule)
    monkeypatch.setattr(schedules_bridge, "delete_schedule", _delete_schedule)

    workflow = Workflow(
        title="Scheduled workflow",
        description="Schedule replacement regression test",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.flush()
    schedule = Schedule(
        workspace_id=svc_role.workspace_id,
        workflow_id=workflow.id,
        every=timedelta(hours=1),
        inputs={},
        status="offline",
        timeout=0,
    )
    session.add(schedule)
    await session.commit()
    old_schedule_id = schedule.id

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None

    await mcp_server._apply_workflow_yaml_update(
        role=svc_role,
        service=service,
        workflow=loaded,
        workflow_id=workflow_id,
        update_params=mcp_server.WorkflowUpdate(),
        yaml_payload=mcp_server.WorkflowYamlPayload(
            schedules=[
                draft.WorkflowSchedule(
                    every=timedelta(hours=2),
                    status="offline",
                    inputs={},
                    timeout=0,
                )
            ]
        ),
        definition_yaml=None,
        update_mode="replace",
    )

    result = await session.execute(
        select(Schedule).where(Schedule.workflow_id == workflow.id)
    )
    persisted = result.scalars().all()
    assert [s.every for s in persisted] == [timedelta(hours=2)]
    assert old_schedule_id not in {s.id for s in persisted}


@pytest.mark.anyio
async def test_apply_workflow_yaml_update_bumps_graph_version_on_definition(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: rewriting the action graph via the YAML update path must
    bump graph_version so a builder holding a stale base_version gets a 409 from
    the graph API instead of silently applying ops against the old graph.
    """

    async def _validate_dsl(*_args: Any, **_kwargs: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(mcp_server, "validate_dsl", _validate_dsl)

    workflow = Workflow(
        title="Graph version workflow",
        description="Graph version regression test",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.commit()
    assert workflow.graph_version == 1

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None

    definition_yaml = (
        "definition:\n"
        "  title: Graph version workflow\n"
        "  description: Graph version regression test\n"
        "  entrypoint:\n"
        "    ref: start\n"
        "  actions:\n"
        "    - ref: start\n"
        "      action: core.transform.reshape\n"
        "      args:\n"
        "        value: hello\n"
        "  config:\n"
        "    scheduler: static\n"
    )
    yaml_payload = mcp_server._parse_workflow_yaml_payload(definition_yaml)

    await mcp_server._apply_workflow_yaml_update(
        role=svc_role,
        service=service,
        workflow=loaded,
        workflow_id=workflow_id,
        update_params=mcp_server.WorkflowUpdate(),
        yaml_payload=yaml_payload,
        definition_yaml=definition_yaml,
        update_mode="replace",
    )
    await session.commit()

    refreshed = (
        await session.execute(select(Workflow).where(Workflow.id == workflow.id))
    ).scalar_one()
    assert refreshed.graph_version == 2


async def _workflow_updates(
    session: AsyncSession, workflow_id: uuid.UUID
) -> list[WorkflowUpdatedEvent]:
    result = await session.execute(
        select(WorkflowEvent.data)
        .where(WorkflowEvent.workflow_id == workflow_id)
        .order_by(WorkflowEvent.seq)
    )
    return [WorkflowUpdatedEvent.model_validate(data) for data in result.scalars()]


@pytest.mark.anyio
async def test_apply_workflow_yaml_update_records_changes_for_long_description(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _validate_dsl(*_args: Any, **_kwargs: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(mcp_server, "validate_dsl", _validate_dsl)
    workflow = Workflow(
        title="Long description workflow",
        description="Short",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.commit()

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None
    long_description = "x" * 1500
    definition_yaml = (
        "definition:\n"
        "  title: Long description workflow\n"
        f"  description: {long_description}\n"
        "  entrypoint:\n"
        "    ref: start\n"
        "  actions:\n"
        "    - ref: start\n"
        "      action: core.transform.reshape\n"
        "      args:\n"
        "        value: hello\n"
        "  config:\n"
        "    scheduler: static\n"
    )

    await mcp_server._apply_workflow_yaml_update(
        role=svc_role,
        service=service,
        workflow=loaded,
        workflow_id=workflow_id,
        update_params=mcp_server.WorkflowUpdate(),
        yaml_payload=mcp_server._parse_workflow_yaml_payload(definition_yaml),
        definition_yaml=definition_yaml,
        update_mode="replace",
    )

    refreshed = (
        await session.execute(select(Workflow).where(Workflow.id == workflow.id))
    ).scalar_one()
    assert refreshed.description == long_description
    [update] = await _workflow_updates(session, workflow.id)
    assert update.metadata is not None
    assert update.metadata.new == {"description": long_description}
    assert update.definition is not None
    assert update.definition.actions_added == ["start"]


@pytest.mark.anyio
async def test_apply_workflow_yaml_update_records_changes_for_short_stored_title(
    session: AsyncSession, svc_role: Role
) -> None:
    workflow = Workflow(
        title="ab",
        description="Stored title is below the edit bound",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.commit()

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None

    await mcp_server._apply_workflow_yaml_update(
        role=svc_role,
        service=service,
        workflow=loaded,
        workflow_id=workflow_id,
        update_params=mcp_server.WorkflowUpdate(description="Updated"),
        yaml_payload=None,
        definition_yaml=None,
        update_mode="patch",
    )

    [update] = await _workflow_updates(session, workflow.id)
    assert update.metadata is not None
    assert update.metadata.old == {
        "description": "Stored title is below the edit bound"
    }
    assert update.metadata.new == {"description": "Updated"}
    assert update.definition is None


@pytest.mark.anyio
async def test_apply_workflow_yaml_update_records_changes_for_non_mapping_inputs(
    session: AsyncSession, svc_role: Role
) -> None:
    workflow = Workflow(
        title="Scalar inputs workflow",
        description="Stored action inputs are not a mapping",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.flush()
    session.add(
        Action(
            workspace_id=svc_role.workspace_id,
            workflow_id=workflow.id,
            type="core.transform.reshape",
            title="Scalar inputs",
            description="",
            inputs="just a string",
        )
    )
    await session.commit()

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None

    await mcp_server._apply_workflow_yaml_update(
        role=svc_role,
        service=service,
        workflow=loaded,
        workflow_id=workflow_id,
        update_params=mcp_server.WorkflowUpdate(title="Renamed scalar workflow"),
        yaml_payload=None,
        definition_yaml=None,
        update_mode="patch",
    )

    refreshed = (
        await session.execute(select(Workflow).where(Workflow.id == workflow.id))
    ).scalar_one()
    assert refreshed.title == "Renamed scalar workflow"
    [update] = await _workflow_updates(session, workflow.id)
    assert update.metadata is not None
    assert update.metadata.new == {"title": "Renamed scalar workflow"}
    assert update.definition is None


@pytest.mark.anyio
async def test_persist_workflow_edit_document_bumps_graph_version_on_definition(
    session: AsyncSession, svc_role: Role
) -> None:
    """Regression test: rewriting the action graph through the edit-document path
    must bump graph_version so concurrent builder graph ops with a stale
    base_version are rejected with a 409 instead of applied against the old graph.
    """
    workflow = Workflow(
        title="Edit doc workflow",
        description="Edit-document graph version regression test",
        status="offline",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.commit()
    assert workflow.graph_version == 1

    service = mcp_server.WorkflowsManagementService(session, role=svc_role)
    workflow_id = mcp_server.WorkflowUUID.new(workflow.id)
    loaded = await service.get_workflow(workflow_id, for_update=True)
    assert loaded is not None

    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, loaded)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    updated_payload["definition"]["actions"] = [
        {
            "ref": "step_a",
            "action": "core.transform.reshape",
            "args": {"value": "hello"},
            "depends_on": [],
            "description": "",
        }
    ]
    updated_payload["layout"]["actions"] = [{"ref": "step_a", "x": 0.0, "y": 0.0}]
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    await draft.persist_workflow_edit_document(
        role=svc_role,
        service=service,
        workflow=loaded,
        original_document=original_document,
        updated_document=updated_document,
    )

    refreshed = (
        await session.execute(select(Workflow).where(Workflow.id == workflow.id))
    ).scalar_one()
    assert refreshed.graph_version == 2


def _drop_layout_fields(payload: dict[str, Any]) -> None:
    del payload["layout"]["trigger"]["x"]
    del payload["layout"]["viewport"]["x"]
    del payload["layout"]["actions"][0]["x"]


def _drop_first_action_layout(payload: dict[str, Any]) -> None:
    payload["layout"]["actions"] = [payload["layout"]["actions"][1]]


def _drop_layout_object(payload: dict[str, Any]) -> None:
    del payload["layout"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        pytest.param(
            _drop_layout_fields,
            {
                "trigger": (0.0, 20.0),
                "viewport": (0.0, 40.0, 1.5),
                "step_a": (0.0, 50.0),
                "step_b": (60.0, 70.0),
            },
            id="fields",
        ),
        pytest.param(
            _drop_first_action_layout,
            {
                "trigger": (10.0, 20.0),
                "viewport": (30.0, 40.0, 1.5),
                "step_a": (0.0, 0.0),
                "step_b": (60.0, 70.0),
            },
            id="actions",
        ),
        pytest.param(
            _drop_layout_object,
            {
                "trigger": (0.0, 0.0),
                "viewport": (0.0, 0.0, 1.0),
                "step_a": (0.0, 0.0),
                "step_b": (0.0, 0.0),
            },
            id="object",
        ),
    ],
)
async def test_persist_workflow_edit_document_resets_removed_layout(
    mutate: Callable[[dict[str, Any]], None],
    expected: dict[str, tuple[float, ...]],
) -> None:
    def _action(ref: str, x: float, y: float) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid.uuid4(),
            ref=ref,
            type="core.noop",
            title=ref,
            description="",
            status="offline",
            inputs="{}",
            control_flow={},
            is_interactive=False,
            interaction=None,
            upstream_edges=[],
            position_x=x,
            position_y=y,
        )

    action_a = _action("step_a", 40.0, 50.0)
    action_b = _action("step_b", 60.0, 70.0)
    workflow = _workflow_stub(
        trigger_position_x=10.0,
        trigger_position_y=20.0,
        viewport_x=30.0,
        viewport_y=40.0,
        viewport_zoom=1.5,
        actions=[action_a, action_b],
    )
    original_document = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, workflow)
    )
    updated_payload = draft.workflow_edit_document_payload(original_document)
    mutate(updated_payload)
    updated_document = mcp_server.WorkflowEditDocument.model_validate(updated_payload)

    class _FakeSession:
        def add(self, obj: Any) -> None:
            _ = obj

        async def refresh(self, obj: Any, attrs: list[str] | None = None) -> None:
            _ = obj, attrs

        async def commit(self) -> None:
            return None

    service = SimpleNamespace(
        session=_FakeSession(),
        workspace_id=uuid.uuid4(),
        events=_events_stub(),
    )
    await draft.persist_workflow_edit_document(
        role=_edit_role(),
        service=cast(Any, service),
        workflow=cast(Any, workflow),
        original_document=original_document,
        updated_document=updated_document,
    )

    assert (workflow.trigger_position_x, workflow.trigger_position_y) == expected[
        "trigger"
    ]
    assert (
        workflow.viewport_x,
        workflow.viewport_y,
        workflow.viewport_zoom,
    ) == expected["viewport"]
    assert (action_a.position_x, action_a.position_y) == expected["step_a"]
    assert (action_b.position_x, action_b.position_y) == expected["step_b"]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_workflow_returns_inline_definition_when_requested(monkeypatch):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = object()

        async def get_workflow(self, _wf_id):
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )
    monkeypatch.setattr(
        mcp_server,
        "_build_workflow_yaml_envelope",
        lambda **_kwargs: asyncio.sleep(
            0, result={"definition": {"title": "Inline workflow"}}
        ),
    )

    payload = _payload(
        await _tool(mcp_server.get_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            include_definition_yaml=True,
        )
    )
    assert payload["definition_transport"] == "inline"
    assert payload["definition_size_bytes"] <= payload["inline_limit_bytes"]
    assert "definition_yaml" in payload
    assert "Inline workflow" in payload["definition_yaml"]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_workflow_returns_too_large_metadata_when_inline_is_too_large(
    monkeypatch,
):
    workflow_id = uuid.uuid4()
    workflow = _workflow_stub(id=workflow_id)

    class _WorkflowService:
        def __init__(self) -> None:
            self.session = object()

        async def get_workflow(self, _wf_id):
            return workflow

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )
    monkeypatch.setattr(
        mcp_server,
        "_build_workflow_yaml_envelope",
        lambda **_kwargs: asyncio.sleep(
            0,
            result={
                "definition": {
                    "description": "x"
                    * (mcp_server._inline_workflow_yaml_max_bytes() + 1024)
                }
            },
        ),
    )

    payload = _payload(
        await _tool(mcp_server.get_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(workflow_id),
            include_definition_yaml=True,
        )
    )
    assert payload["definition_transport"] == "too_large"
    assert payload["definition_size_bytes"] > payload["inline_limit_bytes"]
    assert "definition_yaml" not in payload


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_create_workflow_rejects_oversized_inline_definition_yaml():
    with pytest.raises(ToolError, match="edit_workflow"):
        await _tool(mcp_server.create_workflow)(
            workspace_id=str(uuid.uuid4()),
            title="Example",
            definition_yaml="x" * (mcp_server._inline_workflow_yaml_max_bytes() + 1),
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_create_workflow_surfaces_builtin_registry_sync_pending(monkeypatch):
    class _WorkflowService:
        async def create_workflow_from_external_definition(self, *_args, **_kwargs):
            raise BuiltinRegistryHasNoSelectionError(
                "Builtin registry sync is still in progress. Please retry shortly.",
                detail={"origin": "tracecat_registry"},
            )

    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    with pytest.raises(ToolError, match="retry shortly"):
        await _tool(mcp_server.create_workflow)(
            workspace_id=str(uuid.uuid4()),
            title="Example",
            definition_yaml="definition:\n  title: Example\n",
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_update_workflow_rejects_oversized_inline_definition_yaml():
    with pytest.raises(ToolError, match="edit_workflow"):
        await _tool(mcp_server.update_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=str(uuid.uuid4()),
            definition_yaml="x" * (mcp_server._inline_workflow_yaml_max_bytes() + 1),
        )


@pytest.mark.anyio
async def test_publish_workflow_builtin_registry_not_ready_returns_validation_failure(
    monkeypatch,
):
    from tracecat.workflow.management.management import WorkflowPublishResult

    workspace_id = uuid.uuid4()
    workflow_id = uuid.uuid4()
    role = SimpleNamespace()

    # The publish orchestration lives in WorkflowsManagementService.publish_workflow;
    # the MCP tool just renders its WorkflowPublishResult. Simulate the
    # builtin-sync-pending failure as the service would return it.
    failure = WorkflowPublishResult(
        version=None,
        errors=[
            ValidationResult.new(
                type=ValidationResultType.DSL,
                status="error",
                msg="Builtin registry sync is still in progress. Please retry shortly.",
                detail=[
                    ValidationDetail(
                        type="registry.builtin_sync_pending",
                        msg="Builtin registry sync is still in progress. Please retry shortly.",
                        loc=("registry_lock",),
                    )
                ],
            )
        ],
    )

    class _WorkflowService:
        def __init__(self):
            self.session = object()

        async def publish_workflow(self, wf_id):
            assert wf_id == mcp_server.WorkflowUUID.new(workflow_id)
            return failure

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    result = await _tool(mcp_server.publish_workflow)(
        workspace_id=str(workspace_id),
        workflow_id=str(workflow_id),
    )

    payload = _payload(result)
    assert payload["workflow_id"] == str(workflow_id)
    assert payload["status"] == "failure"
    assert payload["message"] == "1 validation error(s)"
    error = payload["errors"][0]
    assert error["type"] == "dsl"
    assert "retry shortly" in error["message"]
    assert error["details"][0]["type"] == "registry.builtin_sync_pending"


_SLACK_SECRET_REQ: authoring_context.ActionRequirementPayload = {
    "type": "secret",
    "name": "slack",
    "required_keys": ["SLACK_BOT_TOKEN"],
    "optional_keys": [],
    "optional": False,
}
_URLSCAN_SECRET_REQ: authoring_context.ActionRequirementPayload = {
    "type": "secret",
    "name": "urlscan",
    "required_keys": ["URLSCAN_API_KEY"],
    "optional_keys": [],
    "optional": False,
}
# A wholly-optional secret that declares keys (e.g. the mtls / ca_cert secrets
# inherited from core.http_request) must not block readiness.
_OPTIONAL_MTLS_SECRET_REQ: authoring_context.ActionRequirementPayload = {
    "type": "secret",
    "name": "mtls",
    "required_keys": ["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
    "optional_keys": [],
    "optional": True,
}
_GITHUB_KEY = ProviderKey(id="github", grant_type=OAuthGrantType.AUTHORIZATION_CODE)


def _github_oauth_requirements(
    *, optional: bool = False
) -> list[authoring_context.ActionRequirementPayload]:
    return authoring_context.secrets_to_requirements(
        [
            RegistryOAuthSecret(
                provider_id="github",
                grant_type="authorization_code",
                optional=optional,
            )
        ]
    )


@pytest.mark.parametrize(
    ("requirements", "workspace_inventory", "oauth_inventory", "expected"),
    [
        pytest.param(
            [_SLACK_SECRET_REQ],
            {"slack": set()},
            None,
            (False, ["missing key: slack.SLACK_BOT_TOKEN"]),
            id="missing-workspace-secret-key",
        ),
        pytest.param(
            _github_oauth_requirements(),
            {},
            {_GITHUB_KEY},
            (True, []),
            id="oauth-configured",
        ),
        pytest.param(
            _github_oauth_requirements(),
            {},
            set(),
            (False, ["missing oauth integration: github (authorization_code)"]),
            id="oauth-missing",
        ),
        pytest.param(
            _github_oauth_requirements(optional=True),
            {},
            set(),
            (True, []),
            id="optional-oauth-skipped",
        ),
        pytest.param(
            [_OPTIONAL_MTLS_SECRET_REQ],
            {},
            None,
            (True, []),
            id="optional-secret-with-keys-skipped",
        ),
        pytest.param(
            [_URLSCAN_SECRET_REQ, _OPTIONAL_MTLS_SECRET_REQ],
            {"urlscan": {"URLSCAN_API_KEY"}},
            None,
            (True, []),
            id="required-present-optional-absent",
        ),
        pytest.param(
            [_URLSCAN_SECRET_REQ, _OPTIONAL_MTLS_SECRET_REQ],
            {},
            None,
            (False, ["missing secret: urlscan"]),
            id="reports-required-not-optional",
        ),
    ],
)
def test_evaluate_configuration(
    requirements: list[authoring_context.ActionRequirementPayload],
    workspace_inventory: dict[str, set[str]],
    oauth_inventory: set[ProviderKey] | None,
    expected: tuple[bool, list[str]],
) -> None:
    assert (
        authoring_context.evaluate_configuration(
            requirements, workspace_inventory, oauth_inventory
        )
        == expected
    )


def test_secrets_to_requirements_represents_oauth_as_oauth():
    requirements = authoring_context.secrets_to_requirements(
        [RegistryOAuthSecret(provider_id="github", grant_type="authorization_code")]
    )

    assert requirements == [
        {
            "type": "oauth",
            "name": "github_oauth",
            "provider_id": "github",
            "grant_type": "authorization_code",
            "optional": False,
        }
    ]


@pytest.mark.anyio
async def test_load_oauth_inventory_includes_only_connected(monkeypatch):
    # Only CONNECTED integrations can inject a token at runtime; a
    # configured-but-not-connected provider must be excluded from readiness.
    connected = SimpleNamespace(
        provider_id="github",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        status=IntegrationStatus.CONNECTED,
    )
    configured_only = SimpleNamespace(
        provider_id="slack",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        status=IntegrationStatus.CONFIGURED,
    )
    not_configured = SimpleNamespace(
        provider_id="notion",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        status=IntegrationStatus.NOT_CONFIGURED,
    )

    class _IntegrationService:
        async def list_integrations(self):
            return [connected, configured_only, not_configured]

    monkeypatch.setattr(
        mcp_server.IntegrationService,
        "with_session",
        lambda role, session=None: _AsyncContext(_IntegrationService()),
    )

    inventory = await authoring_context.load_oauth_inventory(
        cast(Any, SimpleNamespace(scopes=frozenset({"integration:read"})))
    )

    assert inventory == {
        ProviderKey(id="github", grant_type=OAuthGrantType.AUTHORIZATION_CODE)
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_action_includes_configuration(monkeypatch):
    indexed_action = SimpleNamespace(
        manifest=SimpleNamespace(),
        index_entry=SimpleNamespace(options=None, replaces_builtin=True),
    )
    registry_service = SimpleNamespace(
        aggregate_secrets_from_manifest=lambda _manifest, _action_name: [
            RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN"]),
            RegistrySecret(
                name="mtls",
                keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                optional=True,
            ),
        ],
    )

    async def _get_indexed(_action_name):
        return indexed_action

    registry_service.get_action_from_index = _get_indexed

    async def _create_tool(_action_name, _indexed):
        return SimpleNamespace(
            description="Post to Slack",
            parameters_json_schema={
                "type": "object",
                "properties": {"channel": {"type": "string"}},
                "required": ["channel"],
            },
        )

    async def _secret_inventory(_role):
        return {"slack": {"SLACK_BOT_TOKEN"}}

    async def _oauth_inventory(_role):
        return set()

    monkeypatch.setattr(
        mcp_server,
        "load_secret_inventory",
        _secret_inventory,
    )
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(registry_service),
    )
    monkeypatch.setattr(mcp_server, "create_tool_from_registry", _create_tool)

    result = await _tool(mcp_server.get_action)(
        workspace_id=str(uuid.uuid4()),
        action_name="tools.slack.post_message",
    )
    payload = _payload(result)
    assert payload["action_name"] == "tools.slack.post_message"
    # The optional mtls secret is absent but must not block configuration.
    assert payload["configured"] is True
    assert payload["missing_requirements"] == []
    assert payload["required_secrets"][0]["name"] == "slack"
    assert payload["optional_secrets"] == ["mtls"]
    assert payload["replaces_builtin"] is True


def _github_oauth_registry_service() -> SimpleNamespace:
    """Registry service stub for a GitHub OAuth-backed REST action."""
    indexed_action = SimpleNamespace(
        manifest=SimpleNamespace(),
        index_entry=SimpleNamespace(options=None, replaces_builtin=True),
    )
    registry_service = SimpleNamespace(
        aggregate_secrets_from_manifest=lambda _manifest, _action_name: [
            RegistryOAuthSecret(provider_id="github", grant_type="authorization_code")
        ],
    )

    async def _get_indexed(_action_name):
        return indexed_action

    registry_service.get_action_from_index = _get_indexed
    return registry_service


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_action_oauth_configured_when_integration_exists(monkeypatch):
    async def _create_tool(_action_name, _indexed):
        return SimpleNamespace(
            description="Get a GitHub issue",
            parameters_json_schema={
                "type": "object",
                "properties": {"issue_number": {"type": "integer"}},
                "required": ["issue_number"],
            },
        )

    async def _secret_inventory(_role):
        return {}

    async def _oauth_inventory(_role):
        return {ProviderKey(id="github", grant_type=OAuthGrantType.AUTHORIZATION_CODE)}

    monkeypatch.setattr(mcp_server, "load_secret_inventory", _secret_inventory)
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(_github_oauth_registry_service()),
    )
    monkeypatch.setattr(mcp_server, "create_tool_from_registry", _create_tool)

    result = await _tool(mcp_server.get_action)(
        workspace_id=str(uuid.uuid4()),
        action_name="tools.github.get_issue",
    )
    payload = _payload(result)
    assert payload["configured"] is True
    assert payload["missing_requirements"] == []
    oauth_req = payload["required_secrets"][0]
    assert oauth_req["type"] == "oauth"
    assert oauth_req["provider_id"] == "github"
    assert oauth_req["grant_type"] == "authorization_code"
    # Regression: OAuth requirements must not be reported as workspace secrets.
    assert "missing secret: github_oauth" not in payload["missing_requirements"]


@pytest.mark.anyio
async def test_list_secrets_metadata_returns_keys_not_values(monkeypatch):
    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace(scopes=frozenset({"secret:read"}))

    workspace_secret = SimpleNamespace(
        id=uuid.uuid4(),
        name="slack",
        type="custom",
        description=None,
        environment="default",
        tags={"team": "soc"},
        encrypted_keys=b"encrypted",
    )

    async def _list_secrets():
        return [workspace_secret]

    secret_service = SimpleNamespace(
        list_secrets=_list_secrets,
        decrypt_keys=lambda _encrypted: [
            SimpleNamespace(key="API_KEY", value="super-secret-value")
        ],
    )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        "tracecat.secrets.service.SecretsService.with_session",
        lambda role: _AsyncContext(secret_service),
    )

    result = await _tool(mcp_server.list_secrets_metadata)(
        workspace_id=str(uuid.uuid4()),
    )
    payload = _payload(result)
    assert payload["items"][0]["keys"] == ["API_KEY"]
    assert payload["items"][0]["type"] == "custom"
    assert payload["items"][0]["tags"] == {"team": "soc"}
    assert "super-secret-value" not in json.dumps(payload)
    assert payload["has_more"] is False


@pytest.mark.anyio
async def test_get_secret_metadata_missing_secret_names_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Any]:
        return uuid.uuid4(), SimpleNamespace(scopes=frozenset({"secret:read"}))

    secret_service = SimpleNamespace(
        read_secret_by_name=AsyncMock(side_effect=TracecatNotFoundError("missing"))
    )
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SecretsService,
        "with_session",
        lambda role: _AsyncContext(secret_service),
    )

    with pytest.raises(
        ToolError,
        match="'slack' not found in environment 'prod'.*list_secrets_metadata",
    ):
        await _tool(mcp_server.get_secret_metadata)(
            workspace_id=str(uuid.uuid4()), secret_name="slack", environment="prod"
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_get_secret_metadata_audits_the_read(
    session: AsyncSession, svc_admin_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = mcp_server.SecretsService(session, role=svc_admin_role)
    secret = await service.create_secret(
        SecretCreate(
            name="slack",
            keys=[SecretKeyValue(key="API_KEY", value=SecretStr("super-secret"))],
        )
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return uuid.uuid4(), svc_admin_role

    create_event = AsyncMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SecretsService,
        "with_session",
        lambda role: _AsyncContext(mcp_server.SecretsService(session, role=role)),
    )
    monkeypatch.setattr(AuditService, "create_event", create_event)

    payload = _payload(
        await _tool(mcp_server.get_secret_metadata)(
            workspace_id=str(svc_admin_role.workspace_id), secret_name="slack"
        )
    )

    assert payload["keys"] == ["API_KEY"]
    create_event.assert_awaited_once_with(
        resource_type="secret",
        action="read",
        resource_id=secret.id,
        data={"secret_name": "slack"},
    )


# ---------------------------------------------------------------------------
# Case tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_case_passes_tags_into_the_create(monkeypatch):
    """Tags go into the case's own create so they commit with it."""
    _scoped_workspace(monkeypatch, "case:create")
    captured: dict[str, Any] = {}
    case_id = uuid.uuid4()

    async def _create_case(params, *, tags, create_missing_tags):
        captured["summary"] = params.summary
        captured["tags"] = tags
        captured["create_missing_tags"] = create_missing_tags
        return SimpleNamespace(id=case_id, short_id="CASE-0001", assignee_id=None)

    case_service = SimpleNamespace(create_case=_create_case)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(case_service)),
    )

    result = await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="Tagged",
        description="Created with tags",
        status="new",
        priority="medium",
        severity="low",
        tags=["phishing", "triage"],
        create_missing_tags=True,
    )

    assert captured == {
        "summary": "Tagged",
        "tags": ["phishing", "triage"],
        "create_missing_tags": True,
    }
    assert _payload(result)["id"] == str(case_id)


@pytest.mark.anyio
async def test_create_case_reports_unassignable_assignee(monkeypatch):
    """MCP create_case signals when an unassignable assignee was dropped."""
    _scoped_workspace(monkeypatch, "case:create")
    assigned_id = uuid.uuid4()
    requested_invalid_id = uuid.uuid4()

    async def _create_case(params, *, tags, create_missing_tags):
        kept = assigned_id if params.assignee_id == assigned_id else None
        return SimpleNamespace(id=uuid.uuid4(), short_id="CASE-0002", assignee_id=kept)

    case_service = SimpleNamespace(create_case=_create_case)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(case_service)),
    )

    assigned = await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="Assigned",
        description="Assigned case",
        status="new",
        priority="medium",
        severity="low",
        assignee_id=str(assigned_id),
    )
    assert _payload(assigned)["message"] == "Case created successfully"
    assert _payload(assigned)["assignee_id"] == str(assigned_id)

    dropped = await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="Unassigned fallback",
        description="Assignee could not be assigned",
        status="new",
        priority="medium",
        severity="low",
        assignee_id=str(requested_invalid_id),
    )
    assert _payload(dropped)["message"] == "Case created, but couldn't be assigned"
    assert _payload(dropped)["assignee_id"] is None

    # Viewer lacks case:create and must be refused before any service call runs.
    called = False

    async def _unexpected_create(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("service should not run")

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(create_case=_unexpected_create)
            )
        ),
    )
    viewer_workspace_id = _scoped_workspace(monkeypatch, "case:read")
    with pytest.raises(ToolError, match="Missing required scope"):
        await _tool(mcp_server.create_case)(
            workspace_id=str(viewer_workspace_id),
            summary="Denied",
            description="Viewer cannot create",
            status="new",
            priority="medium",
            severity="low",
        )
    assert not called


@pytest.mark.anyio
async def test_create_case_rejects_retired_case_type() -> None:
    with pytest.raises(MCPError, match="Unexpected keyword argument"):
        await mcp_server.mcp.call_tool(
            "create_case",
            {
                "workspace_id": str(uuid.uuid4()),
                "summary": "New case",
                "description": "Created without a type",
                "status": "new",
                "priority": "medium",
                "severity": "low",
                "case_type": "legacy",
            },
        )


@pytest.mark.anyio
async def test_create_case_passes_verdict(monkeypatch):
    _scoped_workspace(monkeypatch, "case:create")
    captured: dict[str, Any] = {}

    async def _create_case(params, *, tags, create_missing_tags):
        captured["verdict"] = params.verdict
        return SimpleNamespace(id=uuid.uuid4(), short_id="CASE-0001", assignee_id=None)

    case_service = SimpleNamespace(create_case=_create_case)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(case_service)),
    )

    await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="Verdict",
        description="Created with a verdict",
        status="new",
        priority="medium",
        severity="low",
        verdict="false_positive",
    )
    assert captured["verdict"] == CaseVerdict.FALSE_POSITIVE

    await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="No verdict",
        description="Created without a verdict",
        status="new",
        priority="medium",
        severity="low",
    )
    assert captured["verdict"] is None


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
@pytest.mark.parametrize(
    ("verdict", "expected_fields", "expected_verdict"),
    [
        ("true_positive", {"verdict"}, CaseVerdict.TRUE_POSITIVE),
        ("none", {"verdict"}, None),
        (None, set(), None),
    ],
)
async def test_update_case_sets_or_clears_verdict(
    monkeypatch,
    verdict: str | None,
    expected_fields: set[str],
    expected_verdict: CaseVerdict | None,
):
    captured: dict[str, Any] = {}

    async def _update_case(case, params):
        captured["params"] = params

    case_service = SimpleNamespace(
        get_case=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
        update_case=_update_case,
    )
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(case_service)),
    )

    await _tool(mcp_server.update_case)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(uuid.uuid4()),
        verdict=verdict,
    )

    params = captured["params"]
    assert params.model_fields_set == expected_fields
    assert params.verdict == expected_verdict


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_update_case_rejects_invalid_verdict(monkeypatch):
    case_service = SimpleNamespace(get_case=AsyncMock(), update_case=AsyncMock())
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(case_service)),
    )

    with pytest.raises(ToolError):
        await _tool(mcp_server.update_case)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(uuid.uuid4()),
            verdict="malicious",
        )
    case_service.update_case.assert_not_awaited()


# ---------------------------------------------------------------------------
# Case field tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_case_field_parses_kind(monkeypatch):
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(scopes=frozenset({"case:create"}))

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    captured: dict[str, Any] = {}

    async def _create_field(params):
        captured["name"] = params.name
        captured["type"] = params.type
        captured["kind"] = params.kind

    field_service = SimpleNamespace(create_field=_create_field)

    monkeypatch.setattr(
        mcp_server,
        "CaseFieldsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(field_service)),
    )

    result = await _tool(mcp_server.create_case_field)(
        workspace_id=str(uuid.uuid4()),
        name="details",
        type="TEXT",
        kind="LONG_TEXT",
    )
    payload = _payload(result)
    assert captured["name"] == "details"
    assert str(captured["type"]) == "TEXT"
    assert captured["kind"].value == "LONG_TEXT"
    assert "created successfully" in payload["message"]


@pytest.mark.anyio
async def test_create_case_field_rejects_invalid_kind_pair(monkeypatch):
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(scopes=frozenset({"case:create"}))

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    field_service = SimpleNamespace(create_field=lambda _params: None)

    monkeypatch.setattr(
        mcp_server,
        "CaseFieldsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(field_service)),
    )

    with pytest.raises(ToolError, match="Case field kind LONG_TEXT requires type TEXT"):
        await _tool(mcp_server.create_case_field)(
            workspace_id=str(uuid.uuid4()),
            name="bad_details",
            type="INTEGER",
            kind="LONG_TEXT",
        )


@pytest.mark.anyio
async def test_case_field_tools_return_definitions_and_keep_empty_options(
    monkeypatch,
):
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(scopes=frozenset({"case:read", "case:update"}))

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    updates: list[tuple[str, Any]] = []

    async def _list_field_definitions():
        return [
            CaseFieldReadMinimal(
                id="severity_note",
                name="severity_note",
                display_name="Severity note",
                type=CaseFieldReadType.SELECT,
                description="",
                nullable=True,
                default=None,
                reserved=False,
                options=["low", "high"],
            )
        ]

    async def _update_field(field_id, params):
        updates.append((field_id, params))

    monkeypatch.setattr(
        mcp_server,
        "CaseFieldsService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(
                    list_field_definitions=_list_field_definitions,
                    update_field=_update_field,
                )
            )
        ),
    )
    workspace_id = str(uuid.uuid4())

    listed = _payload(await _tool(mcp_server.list_case_fields)(workspace_id))
    # Nulls and the `id` alias of `name` are left out
    assert listed["items"] == [
        {
            "name": "severity_note",
            "display_name": "Severity note",
            "type": "SELECT",
            "description": "",
            "nullable": True,
            "reserved": False,
            "options": ["low", "high"],
            "required_on_closure": False,
        }
    ]
    assert listed["has_more"] is False

    await _tool(mcp_server.update_case_field)(
        workspace_id=workspace_id, field_id="severity_note", display_name="Note"
    )
    assert updates[-1][0] == "severity_note"
    assert updates[-1][1].model_fields_set == {"display_name"}
    # An explicit empty list clears the options; omitting it keeps them
    await _tool(mcp_server.update_case_field)(
        workspace_id=workspace_id, field_id="severity_note", type="TEXT", options=[]
    )
    assert updates[-1][1].model_fields_set == {"type", "options"}
    assert updates[-1][1].options == []


@pytest.mark.anyio
async def test_case_field_position_and_reorder_tools(monkeypatch):
    workspace_id = uuid.uuid4()
    created: list[Any] = []
    updated: list[tuple[str, Any]] = []
    reordered: list[list[str]] = []

    def _field(name: str, *, reserved: bool = False, position: int | None = None):
        return CaseFieldReadMinimal(
            id=name,
            name=name,
            display_name=name.title(),
            type=CaseFieldReadType.TEXT,
            description="",
            nullable=True,
            default=None,
            reserved=reserved,
            position=position,
        )

    async def _create_field(params):
        created.append(params)

    async def _update_field(field_id, params):
        updated.append((field_id, params))

    async def _reorder_fields(field_ids):
        reordered.append(list(field_ids))
        return [
            _field("id", reserved=True),
            *[_field(name, position=idx) for idx, name in enumerate(field_ids)],
        ]

    field_service = SimpleNamespace(
        create_field=_create_field,
        update_field=_update_field,
        reorder_fields=_reorder_fields,
    )
    monkeypatch.setattr(
        mcp_server,
        "CaseFieldsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(field_service)),
    )

    role = SimpleNamespace(scopes=VIEWER_SCOPES)

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    # Viewer role is rejected before reaching the service on create, update, and reorder.
    with pytest.raises(ToolError, match="Missing required scope: case:create"):
        await _tool(mcp_server.create_case_field)(
            workspace_id=str(workspace_id),
            name="priority_score",
            type="INTEGER",
            position=3,
        )
    assert created == []

    with pytest.raises(ToolError, match="Missing required scope: case:update"):
        await _tool(mcp_server.update_case_field)(
            workspace_id=str(workspace_id),
            field_id="priority_score",
            position=0,
        )
    assert updated == []

    with pytest.raises(ToolError, match="Missing required scope: case:update"):
        await _tool(mcp_server.reorder_case_fields)(
            workspace_id=str(workspace_id),
            field_ids=["beta", "alpha"],
        )
    assert reordered == []

    # Authorized caller can create/update/clear position and reorder.
    role.scopes = frozenset({"case:create", "case:update", "case:read"})
    await _tool(mcp_server.create_case_field)(
        workspace_id=str(workspace_id),
        name="priority_score",
        type="INTEGER",
        position=3,
    )
    assert created[-1].position == 3

    await _tool(mcp_server.update_case_field)(
        workspace_id=str(workspace_id),
        field_id="priority_score",
        position=0,
    )
    assert updated[-1][1].model_fields_set == {"position"}
    assert updated[-1][1].position == 0

    await _tool(mcp_server.update_case_field)(
        workspace_id=str(workspace_id),
        field_id="priority_score",
        clear_position=True,
    )
    assert updated[-1][1].model_fields_set == {"position"}
    assert updated[-1][1].position is None

    with pytest.raises(ToolError, match="clear_position"):
        await _tool(mcp_server.update_case_field)(
            workspace_id=str(workspace_id),
            field_id="priority_score",
            position=1,
            clear_position=True,
        )

    result = _payload(
        await _tool(mcp_server.reorder_case_fields)(
            workspace_id=str(workspace_id),
            field_ids=["beta", "alpha"],
        )
    )
    assert reordered == [["beta", "alpha"]]
    assert [(item["name"], item["position"]) for item in result] == [
        ("beta", 0),
        ("alpha", 1),
    ]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_case_tag_tools_call_service(monkeypatch):
    tag = SimpleNamespace(id=uuid.uuid4(), name="Phishing", ref="phishing", color=None)
    calls: dict[str, Any] = {}

    class _Service:
        async def list_workspace_tags(self):
            return [tag]

        async def list_tags_for_case(self, case_id):
            calls["list_for_case"] = case_id
            return [tag]

        async def create_tag(self, params):
            calls["create"] = params
            return tag

        async def get_tag_by_ref_or_id(self, tag_id):
            if tag_id == "missing":
                raise NoResultFound
            return tag

        async def update_tag(self, found, params):
            calls["update"] = (found, params)
            return tag

        async def delete_tag(self, found):
            calls["delete"] = found

        async def add_case_tag(self, case_id, tag_identifier):
            calls["add"] = (case_id, tag_identifier)
            return tag

        async def remove_case_tag(self, case_id, tag_identifier):
            calls["remove"] = (case_id, tag_identifier)

    monkeypatch.setattr(
        mcp_server,
        "CaseTagsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(_Service())),
    )
    workspace_id = str(uuid.uuid4())
    tag_role = SimpleNamespace(
        scopes=frozenset({"case:read", "case:create", "case:update", "case:delete"})
    )

    async def _resolve(_workspace_id):
        return uuid.UUID(workspace_id), tag_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    case_id = uuid.uuid4()
    expected = {"id": str(tag.id), "name": "Phishing", "ref": "phishing", "color": None}

    listed = _payload(await _tool(mcp_server.list_case_tags)(workspace_id))
    assert listed["items"] == [expected]
    on_case = _payload(
        await _tool(mcp_server.list_tags_for_case)(workspace_id, case_id)
    )
    assert on_case["items"] == [expected]
    assert calls["list_for_case"] == case_id

    created = await _tool(mcp_server.create_case_tag)(
        workspace_id=workspace_id, name="Phishing", color="#ff0000"
    )
    assert _payload(created) == expected
    assert (calls["create"].name, calls["create"].color) == ("Phishing", "#ff0000")

    await _tool(mcp_server.update_case_tag)(
        workspace_id=workspace_id, tag_id="phishing", color="#00ff00"
    )
    assert calls["update"][0] is tag
    assert calls["update"][1].model_fields_set == {"color"}

    added = await _tool(mcp_server.add_case_tag)(
        workspace_id=workspace_id, case_id=case_id, tag_identifier="Phishing"
    )
    assert _payload(added) == expected
    assert calls["add"] == (case_id, "Phishing")

    removed = await _tool(mcp_server.remove_case_tag)(
        workspace_id=workspace_id, case_id=case_id, tag_identifier="phishing"
    )
    assert calls["remove"] == (case_id, "phishing")
    assert "removed" in _payload(removed)["message"]

    deleted = await _tool(mcp_server.delete_case_tag)(
        workspace_id=workspace_id, tag_id="phishing"
    )
    assert calls["delete"] is tag
    assert "deleted" in _payload(deleted)["message"]

    # A tag that does not exist says where to find one, and nothing is written
    calls.clear()
    for tool in (mcp_server.update_case_tag, mcp_server.delete_case_tag):
        with pytest.raises(ToolError, match="list_case_tags"):
            await _tool(tool)(workspace_id=workspace_id, tag_id="missing")
    assert calls == {}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "scope", "method_name"),
    [
        ("list_case_tags", {}, "case:read", "list_workspace_tags"),
        (
            "list_tags_for_case",
            {"case_id": uuid.uuid4()},
            "case:read",
            "list_tags_for_case",
        ),
        (
            "create_case_tag",
            {"name": "Example"},
            "case:create",
            "create_tag",
        ),
        (
            "update_case_tag",
            {"tag_id": "example", "name": "Updated"},
            "case:update",
            "update_tag",
        ),
        (
            "delete_case_tag",
            {"tag_id": "example"},
            "case:delete",
            "delete_tag",
        ),
        (
            "add_case_tag",
            {"case_id": uuid.uuid4(), "tag_identifier": "example"},
            "case:update",
            "add_case_tag",
        ),
        (
            "remove_case_tag",
            {"case_id": uuid.uuid4(), "tag_identifier": "example"},
            "case:update",
            "remove_case_tag",
        ),
        ("get_case", {"case_id": uuid.uuid4()}, "case:read", "get_case"),
    ],
)
async def test_case_tag_and_get_case_tools_match_route_scopes(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
    scope: str,
    method_name: str,
) -> None:
    tag = SimpleNamespace(id=uuid.uuid4(), name="Example", ref="example", color=None)
    methods = {
        "list_workspace_tags": AsyncMock(return_value=[tag]),
        "list_tags_for_case": AsyncMock(return_value=[tag]),
        "create_tag": AsyncMock(return_value=tag),
        "get_tag_by_ref_or_id": AsyncMock(return_value=tag),
        "update_tag": AsyncMock(return_value=tag),
        "delete_tag": AsyncMock(),
        "add_case_tag": AsyncMock(return_value=tag),
        "remove_case_tag": AsyncMock(),
    }
    tag_service = SimpleNamespace(**methods)
    case_service = SimpleNamespace(get_case=AsyncMock(return_value=None))
    monkeypatch.setattr(
        mcp_server,
        "CaseTagsService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(tag_service),
        ),
    )
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(case_service),
        ),
    )
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        scopes=frozenset() if scope == "case:read" else VIEWER_SCOPES
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    invoke = _tool(getattr(mcp_server, tool_name))
    tool_arguments = {"workspace_id": str(workspace_id), **arguments}

    with pytest.raises(ToolError, match=f"Missing required scope: {scope}"):
        await invoke(**tool_arguments)
    assert all(method.await_count == 0 for method in methods.values())
    case_service.get_case.assert_not_awaited()

    role.scopes = frozenset({scope})
    if tool_name == "get_case":
        with pytest.raises(ToolError):
            await invoke(**tool_arguments)
        case_service.get_case.assert_awaited_once()
    else:
        await invoke(**tool_arguments)
        methods[method_name].assert_awaited()


_CASE_CONFIG_TOOL_ANNOTATIONS = {
    "list_response_actions": "_READ_ONLY",
    "create_response_action": "_ADDITIVE",
    "update_response_action": "_IDEMPOTENT",
    "check_response_action_run": "_EXECUTES",
    "revert_response_action_run": "_EXECUTES",
    "list_defend_techniques": "_READ_ONLY",
    "list_case_tags": "_READ_ONLY",
    "create_case_tag": "_ADDITIVE",
    "update_case_tag": "_IDEMPOTENT",
    "delete_case_tag": "_DESTRUCTIVE",
    "list_tags_for_case": "_READ_ONLY",
    "add_case_tag": "_IDEMPOTENT",
    "remove_case_tag": "_DESTRUCTIVE",
    "list_case_fields": "_READ_ONLY",
    "create_case_field": "_ADDITIVE",
    "update_case_field": "_IDEMPOTENT",
    "reorder_case_fields": "_IDEMPOTENT",
}


@pytest.mark.anyio
async def test_case_config_tools_are_annotated_and_lean():
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name, preset in _CASE_CONFIG_TOOL_ANNOTATIONS.items():
        tool = tools[name].to_mcp_tool()
        assert tool.annotations == getattr(mcp_server, preset), name
        assert "Args:" not in (tool.description or ""), name
        output_schema = json.dumps(tool.output_schema)
        assert "workspace_id" not in output_schema, name
        # Nested models are inlined once at most, and nulls are left out
        assert len(output_schema) < 3000, name

    # Finite sets are enums
    field_schema = tools["create_case_field"].to_mcp_tool().input_schema
    assert field_schema["properties"]["type"]["enum"] == [t.value for t in SqlType]
    kind_schema = field_schema["properties"]["kind"]["anyOf"][0]
    assert kind_schema["enum"] == ["LONG_TEXT", "URL"]
    # Paginated tools share one shape
    for name in (
        "list_response_actions",
        "list_case_tags",
        "list_tags_for_case",
        "list_case_fields",
    ):
        page_schema = tools[name].to_mcp_tool().output_schema
        assert page_schema is not None, name
        assert set(page_schema["properties"]) == {
            "items",
            "next_cursor",
            "prev_cursor",
            "has_more",
            "has_previous",
        }, name


# ---------------------------------------------------------------------------
# Case dropdown tests
# ---------------------------------------------------------------------------


def _fake_dropdown_definition(**overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "Threat Level",
        "ref": "threat_level",
        "icon_name": None,
        "is_ordered": True,
        "required_on_closure": False,
        "position": 0,
        "options": [],
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _fake_dropdown_option(**overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "label": "High",
        "ref": "high",
        "icon_name": None,
        "color": None,
        "position": 0,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _patch_dropdown_definitions_service(monkeypatch, service: SimpleNamespace) -> None:
    monkeypatch.setattr(
        mcp_server,
        "CaseDropdownDefinitionsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )


def _patch_duration_definitions_service(monkeypatch, service: SimpleNamespace) -> None:
    monkeypatch.setattr(
        mcp_server,
        "CaseDurationDefinitionService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )


def _resolve_duration_role(
    monkeypatch: pytest.MonkeyPatch, scopes: frozenset[str]
) -> Role:
    """Resolve every workspace to a role holding exactly ``scopes``."""
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        assert role.workspace_id is not None
        return role.workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    return role


def _anchor(payload: dict[str, Any]) -> mcp_server.MCPCaseDurationAnchor:
    """An anchor as FastMCP hands it to a duration tool."""
    return mcp_server.MCPCaseDurationAnchor.model_validate(payload)


def _fake_duration_definition(**updates: Any) -> CaseDurationDefinitionRead:
    return CaseDurationDefinitionRead.model_validate(
        {
            "id": uuid.uuid4(),
            "name": "Time in triage",
            "start_anchor": {"kind": "change", "field": "status", "to_values": ["new"]},
            "end_anchor": {"event_type": "case_closed"},
            **updates,
        }
    )


@pytest.mark.anyio
async def test_create_case_duration_definition_accepts_change_anchors(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:create"}))
    captured: dict[str, Any] = {}

    async def _create_definition(params):
        captured["params"] = params
        return _fake_duration_definition(
            name=params.name,
            start_anchor=params.start_anchor.model_dump(),
            end_anchor=params.end_anchor.model_dump(),
        )

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(create_definition=_create_definition)
    )

    result = await _tool(mcp_server.create_case_duration_definition)(
        workspace_id=str(uuid.uuid4()),
        name="Time to first human action",
        start_anchor=_anchor({"kind": "event", "event_type": "case_created"}),
        end_anchor=_anchor(
            {
                "kind": "change",
                "field": "status",
                "actor": {"types": ["user"], "via": ["direct"]},
            }
        ),
    )
    payload = _payload(result)
    params = captured["params"]
    assert isinstance(params.start_anchor, CaseDurationEventAnchor)
    assert isinstance(params.end_anchor, CaseDurationChangeAnchor)
    assert params.end_anchor.actor is not None
    assert params.end_anchor.actor.types == ["user"]
    assert payload["end_anchor"]["kind"] == "change"


@pytest.mark.anyio
async def test_create_case_duration_definition_rejects_bad_field(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:create"}))
    _patch_duration_definitions_service(monkeypatch, SimpleNamespace())

    with pytest.raises(ToolError, match="Unsupported change anchor field"):
        await _tool(mcp_server.create_case_duration_definition)(
            workspace_id=str(uuid.uuid4()),
            name="Bad",
            start_anchor=_anchor({"kind": "change", "field": "colour"}),
            end_anchor=_anchor({"event_type": "case_closed"}),
        )


@pytest.mark.anyio
async def test_create_case_duration_definition_reports_unavailable_change_anchors(
    monkeypatch,
):
    _resolve_duration_role(monkeypatch, frozenset({"case:create"}))

    async def _create_definition(params):
        raise TracecatValidationError(CHANGE_ANCHORS_UNAVAILABLE)

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(create_definition=_create_definition)
    )

    with pytest.raises(ToolError, match="about a day after upgrading"):
        await _tool(mcp_server.create_case_duration_definition)(
            workspace_id=str(uuid.uuid4()),
            name="Time to close",
            start_anchor=_anchor({"event_type": "case_created"}),
            end_anchor=_anchor(
                {"kind": "change", "field": "status", "to_values": ["closed"]}
            ),
        )


@pytest.mark.anyio
async def test_update_case_duration_definition_sends_only_given_fields(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:update"}))
    captured: dict[str, Any] = {}
    definition_id = uuid.uuid4()

    async def _update_definition(duration_id, params):
        captured["args"] = (duration_id, params)
        return _fake_duration_definition(id=duration_id)

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(update_definition=_update_definition)
    )

    await _tool(mcp_server.update_case_duration_definition)(
        workspace_id=str(uuid.uuid4()),
        definition_id=definition_id,
        end_anchor=_anchor(
            {"kind": "change", "field": "status", "to_values": ["closed"]}
        ),
    )

    duration_id, params = captured["args"]
    assert duration_id == definition_id
    assert params.model_fields_set == {"end_anchor"}


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_and_get_case_duration_definitions(monkeypatch):
    definition = _fake_duration_definition()

    async def _list_definitions():
        return [definition]

    async def _get_definition(duration_id):
        assert duration_id == definition.id
        return definition

    _patch_duration_definitions_service(
        monkeypatch,
        SimpleNamespace(
            list_definitions=_list_definitions, get_definition=_get_definition
        ),
    )

    listed = _payload(
        await _tool(mcp_server.list_case_duration_definitions)(
            workspace_id=str(uuid.uuid4())
        )
    )
    got = _payload(
        await _tool(mcp_server.get_case_duration_definition)(
            workspace_id=str(uuid.uuid4()), definition_id=definition.id
        )
    )

    assert [item["id"] for item in listed["items"]] == [str(definition.id)]
    assert got["start_anchor"]["field"] == "status"


@pytest.mark.anyio
async def test_list_case_duration_definitions_needs_case_read(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset())

    async def _list_definitions():
        raise ScopeDeniedError(
            required_scopes=["case:read"], missing_scopes=["case:read"]
        )

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(list_definitions=_list_definitions)
    )

    with pytest.raises(ToolError, match="Missing required scope: case:read"):
        await _tool(mcp_server.list_case_duration_definitions)(
            workspace_id=str(uuid.uuid4())
        )


@pytest.mark.anyio
async def test_case_duration_definition_reads_need_case_read() -> None:
    """The service itself denies a role without case:read, before it reads."""
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    service = CaseDurationDefinitionService(session=AsyncMock(), role=role)

    with pytest.raises(ScopeDeniedError):
        await service.list_definitions()
    with pytest.raises(ScopeDeniedError):
        await service.get_definition(uuid.uuid4())
    with pytest.raises(ScopeDeniedError):
        await service.get_capabilities()


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_case_duration_capabilities(monkeypatch):
    async def _get_capabilities():
        return CaseDurationCapabilities(change_anchors=False)

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(get_capabilities=_get_capabilities)
    )

    result = await _tool(mcp_server.get_case_duration_capabilities)(
        workspace_id=str(uuid.uuid4())
    )

    assert _payload(result) == {"change_anchors": False}


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_case_duration_capabilities_reports_missing_scope(monkeypatch):
    async def _get_capabilities():
        raise ScopeDeniedError(
            required_scopes=["case:read"], missing_scopes=["case:read"]
        )

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(get_capabilities=_get_capabilities)
    )

    with pytest.raises(ToolError, match="Missing required scope: case:read"):
        await _tool(mcp_server.get_case_duration_capabilities)(
            workspace_id=str(uuid.uuid4())
        )


@pytest.mark.anyio
async def test_update_case_duration_definition_clears_description(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:update"}))
    captured: dict[str, Any] = {}

    async def _update_definition(duration_id, params):
        captured["params"] = params
        return _fake_duration_definition(id=duration_id)

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(update_definition=_update_definition)
    )

    await _tool(mcp_server.update_case_duration_definition)(
        workspace_id=str(uuid.uuid4()),
        definition_id=uuid.uuid4(),
        description="",
    )

    params = captured["params"]
    assert params.model_fields_set == {"description"}
    assert params.description is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "scope"),
    [
        (
            "create_case_duration_definition",
            {
                "name": "Time in triage",
                "start_anchor": _anchor(
                    {"kind": "event", "event_type": "case_created"}
                ),
                "end_anchor": _anchor({"kind": "event", "event_type": "case_closed"}),
            },
            "case:create",
        ),
        (
            "update_case_duration_definition",
            {"definition_id": str(uuid.uuid4()), "name": "Renamed"},
            "case:update",
        ),
    ],
    ids=["create", "update"],
)
async def test_case_duration_definition_writes_need_write_scope(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
    scope: str,
) -> None:
    """The real service's `@require_scope` refuses a read-only role.

    The tool builds an actual `CaseDurationDefinitionService`, so the scope
    check runs as in production. It must fail before the database is touched.
    """
    role = _resolve_duration_role(monkeypatch, frozenset({"case:read"}))
    session = AsyncMock()
    monkeypatch.setattr(
        mcp_server.CaseDurationDefinitionService,
        "with_session",
        lambda role: _AsyncContext(
            mcp_server.CaseDurationDefinitionService(session, role=role)
        ),
    )

    with pytest.raises(ToolError, match=f"^Missing required scope: {scope}$"):
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(role.workspace_id), **arguments
        )

    assert session.mock_calls == []


def _patch_dropdown_values_service(monkeypatch, service: SimpleNamespace) -> None:
    monkeypatch.setattr(
        mcp_server,
        "CaseDropdownValuesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_case_dropdowns_missing_scope(monkeypatch):
    async def _list_definitions():
        raise ScopeDeniedError(
            required_scopes=["case:read"], missing_scopes=["case:read"]
        )

    _patch_dropdown_definitions_service(
        monkeypatch, SimpleNamespace(list_definitions=_list_definitions)
    )

    with pytest.raises(ToolError, match="Missing required scope: case:read"):
        await _tool(mcp_server.list_case_dropdowns)(workspace_id=str(uuid.uuid4()))


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_create_case_dropdown_slugifies_refs(monkeypatch):
    captured: dict[str, Any] = {}

    async def _create_definition(params):
        captured["params"] = params
        return _fake_dropdown_definition(
            name=params.name,
            ref=params.ref,
            options=[
                _fake_dropdown_option(
                    label=opt.label, ref=opt.ref, position=opt.position
                )
                for opt in params.options
            ],
        )

    _patch_dropdown_definitions_service(
        monkeypatch, SimpleNamespace(create_definition=_create_definition)
    )

    result = await _tool(mcp_server.create_case_dropdown)(
        workspace_id=str(uuid.uuid4()),
        name="Threat Level",
        options=[
            mcp_server.CaseDropdownOptionInput(label="Very High!"),
            mcp_server.CaseDropdownOptionInput(label="Low"),
        ],
    )
    payload = _payload(result)
    params = captured["params"]
    assert params.ref == "threat_level"
    assert params.options[0].ref == "very_high"
    assert params.options[0].position == 0
    assert params.options[1].ref == "low"
    assert params.options[1].position == 1
    assert payload["ref"] == "threat_level"
    assert payload["options"][0]["ref"] == "very_high"


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_set_case_dropdown_value_not_entitled(monkeypatch):
    async def _set_value_from_input(cid, value):
        raise EntitlementRequired("case_addons")

    _patch_dropdown_values_service(
        monkeypatch, SimpleNamespace(set_value_from_input=_set_value_from_input)
    )

    with pytest.raises(ToolError, match="requires an upgraded plan"):
        await _tool(mcp_server.set_case_dropdown_value)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(uuid.uuid4()),
            definition_ref="threat_level",
            option_ref="high",
        )


_CASE_ADDON_TOOL_ANNOTATIONS = {
    "list_case_duration_definitions": "_READ_ONLY",
    "get_case_duration_definition": "_READ_ONLY",
    "get_case_duration_capabilities": "_READ_ONLY",
    "create_case_duration_definition": "_ADDITIVE",
    "update_case_duration_definition": "_IDEMPOTENT",
    "list_case_dropdowns": "_READ_ONLY",
    "create_case_dropdown": "_ADDITIVE",
    "update_case_dropdown": "_IDEMPOTENT",
    "delete_case_dropdown": "_DESTRUCTIVE",
    "add_case_dropdown_option": "_ADDITIVE",
    "update_case_dropdown_option": "_IDEMPOTENT",
    "delete_case_dropdown_option": "_DESTRUCTIVE",
    "set_case_dropdown_value": "_IDEMPOTENT",
}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "preset"), sorted(_CASE_ADDON_TOOL_ANNOTATIONS.items())
)
async def test_case_addon_tool_annotations(tool_name: str, preset: str) -> None:
    tool = await mcp_server.mcp.get_tool(tool_name)

    assert tool is not None
    assert tool.annotations == getattr(mcp_server, preset)


@pytest.mark.anyio
async def test_case_duration_tools_keep_anchor_schemas_small() -> None:
    """Anchors are a `kind` plus free-form keys, documented once on create."""
    create = await mcp_server.mcp.get_tool("create_case_duration_definition")
    assert create is not None
    input_schema = json.dumps(create.to_mcp_tool().input_schema)

    assert '"additionalProperties": true' in input_schema
    assert "event_type" not in input_schema
    assert len(input_schema) < 1500
    description = create.description or ""
    for event_type in mcp_server.CaseEventType:
        assert event_type.value in description
    for name in ("from_values", "to_values", "actor", "ignore_creation", "filters"):
        assert f"`{name}`" in description


@pytest.mark.anyio
async def test_case_duration_definition_returns_every_anchor_field(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:read"}))
    definition = _fake_duration_definition(
        description="Triage",
        start_anchor={
            "kind": "change",
            "field": "status",
            "from_values": [None],
            "to_values": ["new"],
            "actor": {"types": ["user"], "via": ["mcp"], "overrides_only": True},
            "selection": "last",
        },
        end_anchor={
            "event_type": "status_changed",
            "filters": {"new_values": ["closed"]},
        },
    )

    async def _get_definition(duration_id):
        return definition

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(get_definition=_get_definition)
    )

    got = _payload(
        await _tool(mcp_server.get_case_duration_definition)(
            workspace_id=str(uuid.uuid4()), definition_id=definition.id
        )
    )

    assert got == definition.model_dump(mode="json")
    assert got["start_anchor"]["actor"]["overrides_only"] is True
    assert got["end_anchor"]["kind"] == "event"
    assert got["end_anchor"]["filters"]["new_values"] == ["closed"]


@pytest.mark.anyio
async def test_update_case_duration_definition_round_trips_a_read_anchor(
    monkeypatch,
):
    """An anchor sent back exactly as it reads reaches the service unchanged."""
    _resolve_duration_role(monkeypatch, frozenset({"case:update"}))
    definition = _fake_duration_definition()
    captured: dict[str, Any] = {}

    async def _update_definition(duration_id, params):
        captured["params"] = params
        return definition

    _patch_duration_definitions_service(
        monkeypatch, SimpleNamespace(update_definition=_update_definition)
    )
    read = definition.model_dump(mode="json")

    await _tool(mcp_server.update_case_duration_definition)(
        workspace_id=str(uuid.uuid4()),
        definition_id=definition.id,
        start_anchor=_anchor(read["start_anchor"]),
        end_anchor=_anchor(read["end_anchor"]),
    )

    params = captured["params"]
    assert params.start_anchor == definition.start_anchor
    assert params.end_anchor == definition.end_anchor


@pytest.mark.anyio
async def test_create_case_duration_definition_explains_bad_anchor_keys(monkeypatch):
    _resolve_duration_role(monkeypatch, frozenset({"case:create"}))
    _patch_duration_definitions_service(monkeypatch, SimpleNamespace())

    with pytest.raises(ToolError, match="Invalid arguments.*event_type") as exc_info:
        await _tool(mcp_server.create_case_duration_definition)(
            workspace_id=str(uuid.uuid4()),
            name="Bad",
            start_anchor=_anchor({"event_type": "case_opened"}),
            end_anchor=_anchor({"event_type": "case_closed", "field": "status"}),
        )

    assert "case_created" in str(exc_info.value)
    assert "field" in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_case_dropdowns_returns_options(monkeypatch):
    option = _fake_dropdown_option(label="High", ref="high", color="#ff0000")
    definition = _fake_dropdown_definition(options=[option])

    async def _list_definitions():
        return [definition]

    _patch_dropdown_definitions_service(
        monkeypatch, SimpleNamespace(list_definitions=_list_definitions)
    )

    listed = _payload(
        await _tool(mcp_server.list_case_dropdowns)(workspace_id=str(uuid.uuid4()))
    )

    assert listed["has_more"] is False
    [item] = listed["items"]
    assert item["id"] == str(definition.id)
    assert item["options"] == [
        {
            "id": str(option.id),
            "label": "High",
            "ref": "high",
            "icon_name": None,
            "color": "#ff0000",
            "position": 0,
        }
    ]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_set_case_dropdown_value_returns_selection(monkeypatch):
    captured: dict[str, Any] = {}
    definition_id = uuid.uuid4()
    option_id = uuid.uuid4()

    async def _set_value_from_input(cid, value):
        captured["value"] = value
        return mcp_server.CaseDropdownValueRead(
            id=uuid.uuid4(),
            definition_id=definition_id,
            definition_ref="threat_level",
            definition_name="Threat Level",
            option_id=option_id,
            option_label="High",
            option_ref="high",
            option_icon_name="flame",
            option_color="#ff0000",
        )

    _patch_dropdown_values_service(
        monkeypatch, SimpleNamespace(set_value_from_input=_set_value_from_input)
    )

    result = await _tool(mcp_server.set_case_dropdown_value)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(uuid.uuid4()),
        definition_ref="threat_level",
        option_ref="high",
    )

    assert captured["value"].definition_ref == "threat_level"
    assert captured["value"].option_ref == "high"
    assert _payload(result) == {
        "definition_id": str(definition_id),
        "definition_ref": "threat_level",
        "definition_name": "Threat Level",
        "option_id": str(option_id),
        "option_ref": "high",
        "option_label": "High",
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_set_case_dropdown_value_rejects_two_definition_selectors(monkeypatch):
    _patch_dropdown_values_service(monkeypatch, SimpleNamespace())

    with pytest.raises(ToolError, match="Invalid arguments"):
        await _tool(mcp_server.set_case_dropdown_value)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(uuid.uuid4()),
            definition_id=str(uuid.uuid4()),
            definition_ref="threat_level",
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_update_case_dropdown_option_clears_color_with_empty_string(
    monkeypatch,
):
    captured: dict[str, Any] = {}
    dropdown_id = uuid.uuid4()
    option_id = uuid.uuid4()

    async def _get_definition(definition_id):
        return _fake_dropdown_definition(id=definition_id)

    async def _update_option(definition_id, oid, params):
        captured["args"] = (definition_id, oid, params)
        return _fake_dropdown_option(id=oid, label="High", ref="high")

    _patch_dropdown_definitions_service(
        monkeypatch,
        SimpleNamespace(get_definition=_get_definition, update_option=_update_option),
    )

    result = await _tool(mcp_server.update_case_dropdown_option)(
        workspace_id=str(uuid.uuid4()),
        dropdown_id=dropdown_id,
        option_id=option_id,
        color="",
    )

    definition_id, oid, params = captured["args"]
    assert (definition_id, oid) == (dropdown_id, option_id)
    assert params.model_dump(exclude_unset=True) == {"color": None}
    assert _payload(result)["id"] == str(option_id)


# ---------------------------------------------------------------------------
# Case CRUD tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("order_by", [None, "assignee", "tags"])
async def test_search_cases(monkeypatch, order_by):
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    from tracecat.cases.dropdowns.schemas import CaseDropdownValueRead
    from tracecat.cases.schemas import CaseParentRead, CaseReadMinimal
    from tracecat.cases.tags.schemas import CaseTagRead

    case_id = uuid.uuid4()
    assignee_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    now = datetime.now(UTC)

    search_result = CursorPaginatedResponse(
        items=[
            CaseReadMinimal(
                id=case_id,
                short_id="CASE-0042",
                created_at=now,
                updated_at=now,
                summary="Phishing alert",
                status=CaseStatus.IN_PROGRESS,
                priority=CasePriority.CRITICAL,
                severity=CaseSeverity.HIGH,
                assignee=UserRead(
                    id=assignee_id,
                    email="analyst@example.com",
                    role=UserRole.BASIC,
                    is_superuser=False,
                    is_verified=True,
                    settings={"theme": "dark"},
                ),
                tags=[
                    CaseTagRead(
                        id=uuid.uuid4(), name="Phishing", ref="phishing", color="#f00"
                    )
                ],
                dropdown_values=[
                    CaseDropdownValueRead(
                        id=uuid.uuid4(),
                        definition_id=uuid.uuid4(),
                        definition_ref="threat_level",
                        definition_name="Threat level",
                        option_id=uuid.uuid4(),
                        option_label="High",
                        option_ref="high",
                        option_icon_name="flame",
                        option_color="#f80",
                    )
                ],
                field_values={"region": "emea"},
                payload={"source": "synthetic"},
                num_tasks_completed=1,
                num_tasks_total=3,
                parent=CaseParentRead(
                    id=parent_id, short_id="CASE-0001", summary="Campaign"
                ),
                num_sub_cases=2,
            )
        ],
        total_estimate=1,
        next_cursor=None,
        prev_cursor=None,
        has_more=False,
        has_previous=False,
    )
    captured: dict[str, Any] = {}

    async def _search_cases(request):
        captured.update(request.model_dump())
        return search_result

    cases_service = SimpleNamespace(query_cases=_search_cases)

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(cases_service)),
    )

    result = await _tool(mcp_server.search_cases)(
        workspace_id=str(workspace_id),
        status="new,in_progress",
        priority="critical",
        search_term="phishing",
        order_by=order_by,
    )
    payload = _payload(result)
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["id"] == str(case_id)
    assert item["summary"] == "Phishing alert"
    assert (item["status"], item["priority"], item["severity"]) == (
        "in_progress",
        "critical",
        "high",
    )
    # Nested records keep every backend field under a loose schema.
    assert item["assignee"] == {
        "id": str(assignee_id),
        "email": "analyst@example.com",
        "is_active": True,
        "is_superuser": False,
        "is_verified": True,
        "role": "basic",
        "first_name": None,
        "last_name": None,
        "settings": {"theme": "dark"},
    }
    assert item["tags"][0]["color"] == "#f00"
    assert item["tags"][0]["ref"] == "phishing"
    assert item["dropdown_values"][0]["option_color"] == "#f80"
    assert item["dropdown_values"][0]["option_icon_name"] == "flame"
    assert item["dropdown_values"][0]["option_ref"] == "high"
    assert item["parent"]["id"] == str(parent_id)
    assert item["num_sub_cases"] == 2
    assert (item["num_tasks_completed"], item["num_tasks_total"]) == (1, 3)
    assert item["field_values"] == {"region": "emea"}
    assert item["payload"] == {"source": "synthetic"}
    assert payload["total_estimate"] == 1
    assert set(payload) == {
        "items",
        "next_cursor",
        "prev_cursor",
        "has_more",
        "has_previous",
        "total_estimate",
    }
    assert captured["search_term"] == "phishing"
    assert captured["order_by"] == order_by
    # Verify enum parsing for comma-separated values
    assert len(captured["status"]) == 2
    assert len(captured["priority"]) == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
@pytest.mark.parametrize("param", ["status", "priority", "severity"])
async def test_search_cases_names_valid_enum_values(param: str) -> None:
    with pytest.raises(ToolError, match=rf"Invalid {param} 'bogus'.*unknown"):
        await _tool(mcp_server.search_cases)(
            workspace_id=str(uuid.uuid4()), **{param: "unknown,bogus"}
        )


@pytest.mark.anyio
async def test_search_cases_forwards_canonical_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )
    case_id, parent_id = uuid.uuid4(), uuid.uuid4()
    duration_definition_id = uuid.uuid4()
    filters = {"not": {"field": "fields.region", "op": "is_null"}}
    result = CursorPaginatedResponse(items=[], total_estimate=None)
    query = AsyncMock(return_value=result)

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(SimpleNamespace(query_cases=query))
        ),
    )
    response = await _tool(mcp_server.search_cases)(
        workspace_id=workspace_id,
        cursor="synthetic-previous-cursor",
        search_term="powershell encoded",
        search_mode="full_text",
        search_columns=["description"],
        short_id="CASE-0042",
        case_id=case_id,
        parent_id=parent_id,
        filters=filters,
        tags=["synthetic-tag"],
        dropdown=["verdict:selected"],
        assignee_id=["unassigned"],
        include_rows=True,
        field_ids=["region"],
        include_payload=True,
        include_durations=True,
        duration_definition_ids=[duration_definition_id],
        include_count=False,
        cap_broad_matches=True,
        order_by="short_id",
        sort="asc",
    )
    assert "reverse" not in inspect.signature(_tool(mcp_server.search_cases)).parameters
    assert response.items == [] and response.total_estimate is None
    assert query.await_args is not None
    request = query.await_args.args[0]
    assert isinstance(request, CaseSearchRequest)
    assert request.cursor == "synthetic-previous-cursor"
    assert request.search_mode == "full_text" and request.search_columns == [
        "description"
    ]
    assert request.search_term == "powershell encoded"
    assert request.case_id == case_id and request.parent_id == parent_id
    assert request.model_dump(mode="json", exclude_none=True)["filters"] == filters
    assert (
        request.include_rows and request.include_payload and request.include_durations
    )
    assert request.duration_definition_ids == [duration_definition_id]
    assert request.include_count is False and request.field_ids == ["region"]
    assert request.cap_broad_matches is True
    assert request.tags == ["synthetic-tag"] and request.dropdown == [
        "verdict:selected"
    ]


@pytest.mark.anyio
async def test_search_cases_forwards_exclusions_and_time_of_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )
    result = CursorPaginatedResponse(items=[], total_estimate=None)
    query = AsyncMock(return_value=result)

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(SimpleNamespace(query_cases=query))
        ),
    )
    await _tool(mcp_server.search_cases)(
        workspace_id=workspace_id,
        exclude_tags=["noisy"],
        exclude_assignee_id=["unassigned"],
        exclude_dropdown=["verdict:false_positive"],
        created_time_of_day={
            "start": "09:00",
            "end": "17:00",
            "timezone": "America/New_York",
        },
    )
    assert query.await_args is not None
    request = query.await_args.args[0]
    assert request.exclude_tags == ["noisy"]
    assert request.exclude_assignee_id == ["unassigned"]
    assert request.exclude_dropdown == ["verdict:false_positive"]
    assert request.created_time_of_day is not None
    assert request.created_time_of_day.timezone == "America/New_York"


@pytest.mark.anyio
async def test_search_cases_forwards_view_id(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )
    result = CursorPaginatedResponse(items=[], total_estimate=None)
    query = AsyncMock(return_value=result)

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(SimpleNamespace(query_cases=query))
        ),
    )
    await _tool(mcp_server.search_cases)(
        workspace_id=workspace_id,
        view_id="assigned_to_me",
        filters={"field": "status", "op": "eq", "value": "new"},
    )
    assert query.await_args is not None
    request = query.await_args.args[0]
    assert request.view_id == "assigned_to_me"
    assert request.model_dump(mode="json", exclude_none=True)["filters"] == {
        "field": "status",
        "op": "eq",
        "value": "new",
    }


@pytest.mark.anyio
async def test_list_case_views_returns_builtins_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )
    builtin = CaseViewRead(
        id="assigned_to_me",
        kind="builtin",
        name="Assigned to me",
        visibility=CaseViewVisibility.WORKSPACE,
        query=CaseQuery(),
        can_edit=False,
    )
    saved = CaseViewRead(
        id=str(uuid.uuid4()),
        kind="custom",
        name="Synthetic view",
        visibility=CaseViewVisibility.PERSONAL,
        query=CaseQuery(),
        can_edit=True,
    )
    list_views = AsyncMock(
        side_effect=lambda *_args, **_kwargs: CursorPaginatedResponse(items=[saved])
    )
    list_builtins = AsyncMock(
        side_effect=lambda *, pinned_only: [] if pinned_only else [builtin]
    )

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CaseViewsService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(list_views=list_views, list_builtins=list_builtins)
            )
        ),
    )
    first = await _tool(mcp_server.list_case_views)(workspace_id=workspace_id)
    later = await _tool(mcp_server.list_case_views)(
        workspace_id=workspace_id, cursor="synthetic-cursor"
    )
    pinned = await _tool(mcp_server.list_case_views)(
        workspace_id=workspace_id, pinned=True
    )

    # Built-ins come back separately, so saved pages keep their size.
    assert [view.id for view in first.builtins] == ["assigned_to_me"]
    assert [view.id for view in first.saved.items] == [saved.id]
    assert [view.id for view in later.saved.items] == [saved.id]
    assert [view.id for view in later.builtins] == ["assigned_to_me"]
    assert pinned.builtins == []
    assert [view.id for view in pinned.saved.items] == [saved.id]
    assert [call.kwargs for call in list_views.await_args_list] == [
        {"pinned_only": False},
        {"pinned_only": False},
        {"pinned_only": True},
    ]
    assert [call.kwargs for call in list_builtins.await_args_list] == [
        {"pinned_only": False},
        {"pinned_only": False},
        {"pinned_only": True},
    ]


def _case_view_tool_env(
    monkeypatch: pytest.MonkeyPatch, service: SimpleNamespace
) -> uuid.UUID:
    """Route the case view tools to a stub service for a user role."""
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CaseViewsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )
    return workspace_id


_TOOL_VIEW = CaseViewRead(
    id=str(uuid.uuid4()),
    kind="custom",
    name="Open phishing",
    visibility=CaseViewVisibility.WORKSPACE,
    query=CaseCriteria(),
    can_edit=True,
)


@pytest.mark.anyio
async def test_create_case_view_validates_and_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_view = AsyncMock(return_value=_TOOL_VIEW)
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(create_view=create_view)
    )

    result = await _tool(mcp_server.create_case_view)(
        workspace_id=workspace_id,
        name="Open phishing",
        query={"status": ["new"], "tags": ["phishing"]},
        visibility="workspace",
        order_by="created_at",
        sort="asc",
        layout="columns",
    )

    assert _payload(result) == {
        "id": _TOOL_VIEW.id,
        "kind": "custom",
        "name": "Open phishing",
        "visibility": "workspace",
        "owner_id": None,
        "query": {"hierarchy": "all"},
        "order_by": None,
        "sort": None,
        "columns": None,
        "layout": None,
        "can_edit": True,
        "pinned": False,
        "pin_position": None,
        "created_at": None,
        "updated_at": None,
    }
    (params,) = create_view.await_args_list[0].args
    assert isinstance(params, CaseViewCreate)
    assert params.visibility == CaseViewVisibility.WORKSPACE
    assert params.query.tags == ["phishing"]
    assert (params.order_by, params.sort) == ("created_at", "asc")
    assert params.layout == CaseListLayout.COLUMNS


@pytest.mark.anyio
async def test_create_case_view_rejects_search_only_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_view = AsyncMock(return_value=_TOOL_VIEW)
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(create_view=create_view)
    )

    with pytest.raises(ToolError, match="Extra inputs"):
        await _tool(mcp_server.create_case_view)(
            workspace_id=workspace_id,
            name="Nested",
            query={"view_id": "assigned_to_me"},
        )
    create_view.assert_not_awaited()


@pytest.mark.anyio
async def test_update_case_view_sends_only_the_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_view = AsyncMock(return_value=_TOOL_VIEW)
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(update_view=update_view)
    )

    await _tool(mcp_server.update_case_view)(
        workspace_id=workspace_id,
        view_id=_TOOL_VIEW.id,
        changes={"visibility": "workspace", "order_by": None},
    )

    view_id, params = update_view.await_args_list[0].args
    assert view_id == _TOOL_VIEW.id
    assert isinstance(params, CaseViewUpdate)
    assert params.model_fields_set == {"visibility", "order_by"}


@pytest.mark.anyio
async def test_update_case_view_sets_and_rejects_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_view = AsyncMock(return_value=_TOOL_VIEW)
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(update_view=update_view)
    )

    await _tool(mcp_server.update_case_view)(
        workspace_id=workspace_id,
        view_id=_TOOL_VIEW.id,
        changes={"layout": "columns"},
    )
    _, params = update_view.await_args_list[0].args
    assert params.layout == CaseListLayout.COLUMNS

    with pytest.raises(ToolError, match="layout"):
        await _tool(mcp_server.update_case_view)(
            workspace_id=workspace_id,
            view_id=_TOOL_VIEW.id,
            changes={"layout": "grid"},
        )
    assert update_view.await_count == 1


@pytest.mark.anyio
async def test_pin_and_unpin_case_view(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_view = AsyncMock(return_value=_TOOL_VIEW)
    unpin_view = AsyncMock(return_value=None)
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(pin_view=pin_view, unpin_view=unpin_view)
    )

    await _tool(mcp_server.pin_case_view)(
        workspace_id=workspace_id, view_id=_TOOL_VIEW.id, position=0
    )
    message = await _tool(mcp_server.unpin_case_view)(
        workspace_id=workspace_id, view_id=_TOOL_VIEW.id
    )

    pin_view.assert_awaited_once_with(_TOOL_VIEW.id, position=0)
    unpin_view.assert_awaited_once_with(_TOOL_VIEW.id)
    assert _TOOL_VIEW.id in message.message


@pytest.mark.anyio
async def test_pin_case_view_rejects_an_out_of_range_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin_view = AsyncMock(return_value=_TOOL_VIEW)
    workspace_id = _case_view_tool_env(monkeypatch, SimpleNamespace(pin_view=pin_view))

    with pytest.raises(ToolError, match="greater than or equal to 0"):
        await _tool(mcp_server.pin_case_view)(
            workspace_id=workspace_id, view_id=_TOOL_VIEW.id, position=-1
        )
    with pytest.raises(ToolError, match="less than or equal to 10000"):
        await _tool(mcp_server.pin_case_view)(
            workspace_id=workspace_id, view_id=_TOOL_VIEW.id, position=3_000_000_000
        )
    pin_view.assert_not_awaited()


@pytest.mark.anyio
async def test_case_view_tools_report_a_missing_entitlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin_view = AsyncMock(side_effect=EntitlementRequired("case_addons"))
    workspace_id = _case_view_tool_env(monkeypatch, SimpleNamespace(pin_view=pin_view))

    with pytest.raises(ToolError, match="case add-ons entitlement"):
        await _tool(mcp_server.pin_case_view)(
            workspace_id=workspace_id, view_id=_TOOL_VIEW.id
        )


@pytest.mark.anyio
async def test_case_view_tools_report_permission_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_view = AsyncMock(
        side_effect=CaseViewPermissionError("Only the owner can change this view")
    )
    workspace_id = _case_view_tool_env(
        monkeypatch, SimpleNamespace(update_view=update_view)
    )

    with pytest.raises(ToolError, match="Only the owner"):
        await _tool(mcp_server.update_case_view)(
            workspace_id=workspace_id,
            view_id=_TOOL_VIEW.id,
            changes={"name": "Renamed"},
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        EntitlementRequired("case_addons"),
        TracecatValidationError("Unknown case tag refs"),
    ],
)
async def test_search_cases_transports_typed_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )

    async def resolve(_workspace_id):
        return role.workspace_id, role

    query = AsyncMock(side_effect=error)
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(SimpleNamespace(query_cases=query))
        ),
    )
    with pytest.raises(ToolError, match=str(error)):
        await _tool(mcp_server.search_cases)(workspace_id=role.workspace_id)


@pytest.mark.anyio
async def test_search_cases_requires_scope_and_validates_canonical_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset(),
    )

    async def resolve(_workspace_id):
        return role.workspace_id, role

    gateway = MagicMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(mcp_server, "CasesService", gateway)
    with pytest.raises(ToolError, match="Missing required scope: case:read"):
        await _tool(mcp_server.search_cases)(workspace_id=role.workspace_id)
    gateway.with_session.assert_not_called()
    role = role.model_copy(update={"scopes": frozenset({"case:read"})})
    with pytest.raises(ToolError, match="order_by"):
        await _tool(mcp_server.search_cases)(
            workspace_id=role.workspace_id, order_by="unsupported"
        )
    gateway.with_session.assert_not_called()


@pytest.mark.anyio
async def test_get_case(monkeypatch):
    ws_id = uuid.uuid4()

    async def _resolve(_workspace_id):
        return ws_id, SimpleNamespace(scopes=frozenset({"case:read"}))

    case_id = uuid.uuid4()
    now = datetime.now(UTC)
    case = SimpleNamespace(
        id=case_id,
        short_id="CASE-0001",
        created_at=now,
        updated_at=now,
        summary="Suspicious login",
        status=SimpleNamespace(value="new"),
        priority=SimpleNamespace(value="high"),
        severity=SimpleNamespace(value="medium"),
        verdict=None,
        description="Detailed description",
        assignee=None,
        payload={"key": "value"},
        tags=[],
    )

    async def _get_case(parsed_id, **kwargs):
        return case

    async def _read_fields(c):
        return [
            CaseFieldRead(
                id="my_field",
                name="my_field",
                display_name="my_field",
                type=CaseFieldReadType.TEXT,
                description="",
                nullable=True,
                default=None,
                reserved=False,
                value="hello",
            )
        ]

    fields_svc = SimpleNamespace(read_fields=_read_fields)

    async def _has_entitlement(_ent):
        return False

    async def _get_hierarchy(_cases):
        return {}

    cases_service = SimpleNamespace(
        get_case=_get_case,
        fields=fields_svc,
        session=SimpleNamespace(),
        hierarchy=SimpleNamespace(get_hierarchy=_get_hierarchy),
    )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(cases_service)),
    )
    monkeypatch.setattr(
        mcp_server,
        "CaseDropdownValuesService",
        lambda session, role: SimpleNamespace(has_entitlement=_has_entitlement),
    )

    result = await _tool(mcp_server.get_case)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(case_id),
    )
    payload = _payload(result)
    assert payload["id"] == str(case_id)
    assert payload["summary"] == "Suspicious login"
    assert payload["description"] == "Detailed description"
    assert payload["payload"] == {"key": "value"}
    assert payload["fields"] == [{"name": "my_field", "type": "TEXT", "value": "hello"}]
    assert payload["created_at"] == now.isoformat().replace("+00:00", "Z")
    assert payload["parent"] is None
    assert payload["num_sub_cases"] == 0
    assert payload["verdict"] is None


@pytest.mark.anyio
async def test_get_case_includes_hierarchy(monkeypatch):
    from tracecat.cases.hierarchy import CaseHierarchy
    from tracecat.cases.schemas import CaseParentRead

    case_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    now = datetime.now(UTC)
    case = SimpleNamespace(
        id=case_id,
        short_id="CASE-0002",
        created_at=now,
        updated_at=now,
        summary="Child alert",
        status=SimpleNamespace(value="new"),
        priority=SimpleNamespace(value="low"),
        severity=SimpleNamespace(value="low"),
        verdict=SimpleNamespace(value="benign"),
        description="",
        assignee=None,
        payload=None,
        tags=[],
    )

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace(scopes=frozenset({"case:read"}))

    async def _get_case(_case_id, **_kwargs):
        return case

    async def _empty_list(*_args):
        return []

    async def _get_hierarchy(cases):
        return {
            c.id: CaseHierarchy(
                parent=CaseParentRead(
                    id=parent_id, short_id="CASE-0001", summary="Parent incident"
                )
            )
            for c in cases
        }

    async def _has_entitlement(_ent):
        return False

    cases_service = SimpleNamespace(
        get_case=_get_case,
        fields=SimpleNamespace(read_fields=_empty_list),
        session=SimpleNamespace(),
        hierarchy=SimpleNamespace(get_hierarchy=_get_hierarchy),
    )
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(cases_service)),
    )
    monkeypatch.setattr(
        mcp_server,
        "CaseDropdownValuesService",
        lambda session, role: SimpleNamespace(has_entitlement=_has_entitlement),
    )

    payload = _payload(
        await _tool(mcp_server.get_case)(
            workspace_id=str(uuid.uuid4()), case_id=str(case_id)
        )
    )
    assert payload["parent"]["short_id"] == "CASE-0001"
    assert payload["num_sub_cases"] == 0
    assert payload["verdict"] == "benign"


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_search_cases_passes_hierarchy_filters(monkeypatch):
    from tracecat.pagination import CursorPaginatedResponse

    captured: dict[str, Any] = {}

    async def _query_cases(request):
        captured.update(request.model_dump())
        return CursorPaginatedResponse(
            items=[],
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(query_cases=_query_cases)
            )
        ),
    )
    parent_id = uuid.uuid4()
    await _tool(mcp_server.search_cases)(
        workspace_id=str(uuid.uuid4()), parent_id=str(parent_id)
    )
    assert captured["parent_id"] == parent_id
    assert captured["hierarchy"] == "all"


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_search_cases_maps_entitlement_error(monkeypatch):
    from tracecat.exceptions import EntitlementRequired

    async def _query_cases(request):
        raise EntitlementRequired("case_addons")

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(query_cases=_query_cases)
            )
        ),
    )
    with pytest.raises(ToolError, match="case_addons"):
        await _tool(mcp_server.search_cases)(
            workspace_id=str(uuid.uuid4()), parent_id=str(uuid.uuid4())
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_set_and_clear_case_parent(monkeypatch):
    from tracecat.cases.schemas import CaseBatchItemResult, CaseBatchResponse

    calls: list[tuple[str, list[uuid.UUID], uuid.UUID | None]] = []

    def _response(ids: list[uuid.UUID]) -> CaseBatchResponse:
        return CaseBatchResponse(
            results=[CaseBatchItemResult(case_id=i, success=True) for i in ids],
            succeeded=len(ids),
            failed=0,
        )

    async def _set(ids, parent_id):
        calls.append(("set", ids, parent_id))
        return _response(ids)

    async def _clear(ids):
        calls.append(("clear", ids, None))
        return _response(ids)

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(batch_set_parent=_set, batch_clear_parent=_clear)
            )
        ),
    )
    child_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    payload = _payload(
        await _tool(mcp_server.set_case_parent)(
            workspace_id=str(uuid.uuid4()),
            case_ids=[str(child_id)],
            parent_id=str(parent_id),
        )
    )
    assert payload["succeeded"] == 1
    payload = _payload(
        await _tool(mcp_server.clear_case_parent)(
            workspace_id=str(uuid.uuid4()), case_ids=[str(child_id)]
        )
    )
    assert payload["results"][0]["case_id"] == str(child_id)
    assert calls == [("set", [child_id], parent_id), ("clear", [child_id], None)]

    with pytest.raises(ToolError, match="between 1 and 1000"):
        await _tool(mcp_server.clear_case_parent)(
            workspace_id=str(uuid.uuid4()), case_ids=[]
        )


_CASE_TOOL_ANNOTATIONS = {
    "get_case": "_READ_ONLY",
    "create_case": "_ADDITIVE",
    "update_case": "_IDEMPOTENT",
    "set_case_parent": "_IDEMPOTENT",
    "clear_case_parent": "_IDEMPOTENT",
    "list_case_comments": "_READ_ONLY",
    "create_case_comment": "_EXECUTES",
    "update_case_comment": "_IDEMPOTENT",
    "delete_case_comment": "_DESTRUCTIVE",
    "list_case_tasks": "_READ_ONLY",
    "get_case_task": "_READ_ONLY",
    "create_case_task": "_ADDITIVE",
    "update_case_task": "_IDEMPOTENT",
    "run_case_task": "_EXECUTES",
    "list_case_events": "_READ_ONLY",
    "get_case_state_at": "_READ_ONLY",
}


@pytest.mark.anyio
async def test_case_tools_are_annotated_and_list_backend_enum_values() -> None:
    from tracecat.cases.enums import CaseTaskStatus

    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name, preset in _CASE_TOOL_ANNOTATIONS.items():
        assert tools[name].annotations == mcp_server.__dict__[preset], name

    def _enum(tool_name: str, param: str) -> list[str]:
        schema = tools[tool_name].parameters["properties"][param]
        values: list[str] = []
        for option in schema.get("anyOf", [schema]):
            values.extend(option.get("enum", []))
            if "const" in option:
                values.append(option["const"])
        return values

    # The tools spell these values out, so they must track the backend enums.
    assert set(_enum("create_case", "status")) == {s.value for s in CaseStatus}
    assert set(_enum("create_case", "priority")) == {p.value for p in CasePriority}
    assert set(_enum("create_case", "severity")) == {s.value for s in CaseSeverity}
    assert set(_enum("create_case", "verdict")) == {v.value for v in CaseVerdict}
    assert set(_enum("update_case", "verdict")) == {
        *(v.value for v in CaseVerdict),
        "none",
    }
    assert set(_enum("update_case_task", "status")) == {s.value for s in CaseTaskStatus}
    assert set(_enum("create_case_task", "priority")) == {p.value for p in CasePriority}


@pytest.mark.anyio
async def test_create_case_forwards_dropdown_selections(monkeypatch):
    _scoped_workspace(monkeypatch, "case:create")
    captured: dict[str, Any] = {}

    async def _create_case(params, *, tags, create_missing_tags):
        captured["dropdown_values"] = params.dropdown_values
        return SimpleNamespace(id=uuid.uuid4(), short_id="CASE-0001", assignee_id=None)

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(create_case=_create_case)
            )
        ),
    )
    option_id = uuid.uuid4()

    await _tool(mcp_server.create_case)(
        workspace_id=str(uuid.uuid4()),
        summary="Dropdowns",
        description="",
        status="new",
        priority="low",
        severity="low",
        dropdown_values=[
            mcp_server.MCPCaseDropdownSelection(
                definition_ref="environment", option_id=option_id
            )
        ],
    )

    [selection] = captured["dropdown_values"]
    assert (selection.definition_ref, selection.option_id) == ("environment", option_id)


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_update_case_rejects_unknown_tag_before_changing_the_case(monkeypatch):
    from sqlalchemy.exc import NoResultFound

    case_id = uuid.uuid4()
    changes: list[str] = []

    async def _get_case(_case_id, **kwargs):
        return SimpleNamespace(id=case_id)

    async def _update_case(case, params):
        changes.append("update")

    async def _get_tag(identifier):
        if identifier == "missing":
            raise NoResultFound("no such tag")
        return SimpleNamespace(ref=identifier)

    async def _list_tags_for_case(_case_id):
        return [SimpleNamespace(ref="old")]

    async def _remove_case_tag(_case_id, ref):
        changes.append(f"remove:{ref}")

    async def _add_case_tag(_case_id, tag, *, create_if_missing):
        changes.append(f"add:{tag}")

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(
                    get_case=_get_case,
                    update_case=_update_case,
                    tags=SimpleNamespace(
                        get_tag_by_ref_or_id=_get_tag,
                        list_tags_for_case=_list_tags_for_case,
                        remove_case_tag=_remove_case_tag,
                        add_case_tag=_add_case_tag,
                    ),
                )
            )
        ),
    )

    with pytest.raises(ToolError, match="nothing was changed"):
        await _tool(mcp_server.update_case)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(case_id),
            status="closed",
            tags=["triage", "missing"],
        )
    assert changes == []

    await _tool(mcp_server.update_case)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(case_id),
        verdict="none",
        tags=["triage"],
    )
    assert changes == ["update", "remove:old", "add:triage"]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_case_comments_flat_and_threaded(monkeypatch):
    from tracecat.cases.schemas import CaseCommentRead, CaseCommentThreadRead

    now = datetime.now(UTC)
    root_id = uuid.uuid4()
    author = UserRead(
        id=uuid.uuid4(),
        email="analyst@example.com",
        role=UserRole.BASIC,
        first_name="Test",
        last_name="User",
        settings={"theme": "dark"},
    )
    root = CaseCommentRead(
        id=root_id, created_at=now, updated_at=now, content="Root", user=author
    )
    reply = CaseCommentRead(
        id=uuid.uuid4(),
        created_at=now,
        updated_at=now,
        content="Reply",
        parent_id=root_id,
    )

    async def _get_case(_case_id):
        return SimpleNamespace(id=uuid.uuid4())

    class _Comments:
        def __init__(self, session, role):
            pass

        async def list_comments(self, case):
            return [root, reply]

        async def list_comment_threads(self, case):
            return [
                CaseCommentThreadRead(
                    comment=root, replies=[reply], reply_count=1, last_activity_at=now
                )
            ]

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(get_case=_get_case, session=object())
            )
        ),
    )
    monkeypatch.setattr(mcp_server, "CaseCommentsService", _Comments)

    flat = _payload(
        await _tool(mcp_server.list_case_comments)(
            workspace_id=str(uuid.uuid4()), case_id=str(uuid.uuid4())
        )
    )
    assert [c["content"] for c in flat] == ["Root", "Reply"]
    assert flat[1]["parent_id"] == str(root_id)
    assert flat[0]["replies"] is None
    # The author keeps identity fields; UI settings are dropped.
    assert flat[0]["user"] == {
        "id": str(author.id),
        "email": "analyst@example.com",
        "first_name": "Test",
        "last_name": "User",
        "role": "basic",
        "is_active": True,
    }

    [thread] = _payload(
        await _tool(mcp_server.list_case_comments)(
            workspace_id=str(uuid.uuid4()), case_id=str(uuid.uuid4()), threaded=True
        )
    )
    assert thread["id"] == str(root_id)
    assert thread["reply_count"] == 1
    assert [r["content"] for r in thread["replies"]] == ["Reply"]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_case_tasks_returns_ids_for_the_next_call(monkeypatch):
    now = datetime.now(UTC)
    case_id = uuid.uuid4()
    response_action_id = uuid.uuid4()
    task = SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        created_at=now,
        updated_at=now,
        title="Isolate host",
        description=None,
        priority=CasePriority.HIGH,
        status=SimpleNamespace(value="todo"),
        assignee=None,
        workflow_id=None,
        response_action_id=response_action_id,
        response_action=SimpleNamespace(action_name="tools.example.isolate_host"),
        default_trigger_values={"host": "srv-1"},
    )

    async def _list_tasks(_case_id):
        return [task]

    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(list_tasks=_list_tasks, session=object())
            )
        ),
    )
    [payload] = _payload(
        await _tool(mcp_server.list_case_tasks)(
            workspace_id=str(uuid.uuid4()), case_id=str(case_id)
        )
    )
    assert payload == {
        "id": str(task.id),
        "case_id": str(case_id),
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "updated_at": now.isoformat().replace("+00:00", "Z"),
        "title": "Isolate host",
        "description": None,
        "priority": "high",
        "status": "todo",
        "assignee": None,
        "workflow_id": None,
        "response_action_id": str(response_action_id),
        "action_name": "tools.example.isolate_host",
        "default_trigger_values": {"host": "srv-1"},
    }


# ---------------------------------------------------------------------------
# Case tasks tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_update_case_task_wrong_case(monkeypatch):
    """Updating a task that belongs to a different case should fail."""

    task_id = uuid.uuid4()

    existing_task = SimpleNamespace(
        id=task_id,
        case_id=uuid.uuid4(),  # Different case
    )

    async def _get_task(parsed_task_id):
        return existing_task

    task_service = SimpleNamespace(get_task=_get_task)

    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(task_service)),
    )

    with pytest.raises(ToolError, match="Task not found in the specified case"):
        await _tool(mcp_server.update_case_task)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(uuid.uuid4()),
            task_id=str(task_id),
            status="completed",
        )


@pytest.mark.anyio
async def test_run_case_task(monkeypatch):
    ws_id = uuid.uuid4()
    role = SimpleNamespace(scopes=frozenset({"case:read", "workflow:execute"}))

    async def _resolve(_workspace_id):
        return ws_id, role

    case_id = uuid.uuid4()
    task_id = uuid.uuid4()
    wf_id = uuid.uuid4()

    existing_task = SimpleNamespace(
        position=None,
        id=task_id,
        case_id=case_id,
        workflow_id=wf_id,
        response_action=None,
        default_trigger_values={"env": "prod"},
    )

    async def _get_task(parsed_task_id):
        return existing_task

    task_service = SimpleNamespace(get_task=_get_task)

    # Mock the workflow definition fetch
    defn = SimpleNamespace(
        content={
            "title": "Test Workflow",
            "description": "A test workflow",
            "entrypoint": {"expects": None, "ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "hello"},
                }
            ],
            "config": {"scheduler": "static"},
        },
        registry_lock=None,
    )

    class _FakeSession:
        async def execute(self, stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: defn))

    expected_execution_id = f"{mcp_server.WorkflowUUID.new(wf_id).short()}:exec-123"

    exec_response = {
        "wf_id": wf_id,
        "wf_exec_id": expected_execution_id,
        "message": "Workflow started",
    }

    class _ExecService:
        async def create_workflow_execution_wait_for_start(self, **kwargs):
            return exec_response

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(task_service)),
    )
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(_FakeSession()),
    )
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)

    result = await _tool(mcp_server.run_case_task)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(case_id),
        task_id=str(task_id),
        inputs={"override_key": "override_val"},
    )
    payload = _payload(result)
    assert payload["execution_id"] == expected_execution_id
    assert payload["task_id"] == str(task_id)
    assert payload["workflow_id"] == str(wf_id)


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["workflow", "response_action"])
async def test_run_case_task_requires_scopes_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    workspace_id = uuid.uuid4()
    case_id = uuid.uuid4()
    task_id = uuid.uuid4()
    role = SimpleNamespace(scopes=VIEWER_SCOPES)
    task = SimpleNamespace(
        id=task_id,
        case_id=case_id,
        workflow_id=uuid.uuid4() if path == "workflow" else None,
        response_action=(
            SimpleNamespace(workflow_id=None) if path == "response_action" else None
        ),
        default_trigger_values=None,
    )
    get_task = AsyncMock(return_value=task)
    with_session = MagicMock(
        return_value=_AsyncContext(SimpleNamespace(get_task=get_task))
    )
    monkeypatch.setattr(
        mcp_server,
        "_resolve_workspace_role",
        AsyncMock(return_value=(workspace_id, role)),
    )
    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(with_session=with_session),
    )
    create_execution = AsyncMock()
    connect = AsyncMock(
        return_value=SimpleNamespace(
            create_workflow_execution_wait_for_start=create_execution
        )
    )
    start_run = AsyncMock()
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", connect)
    monkeypatch.setattr(mcp_server, "start_run", start_run)

    with pytest.raises(ToolError, match="Missing required scope"):
        await _tool(mcp_server.run_case_task)(
            workspace_id=str(workspace_id),
            case_id=str(case_id),
            task_id=str(task_id),
        )

    with_session.assert_not_called()
    get_task.assert_not_awaited()
    connect.assert_not_awaited()
    create_execution.assert_not_awaited()
    start_run.assert_not_awaited()


@pytest.mark.anyio
async def test_run_case_task_runs_registry_action(monkeypatch):
    """A task attached to a response action that runs a registry action runs it as a one-step workflow."""
    ws_id = uuid.uuid4()
    case_id = uuid.uuid4()
    task_id = uuid.uuid4()
    response_action_id = uuid.uuid4()
    # An agent runs the same way a registry action does, in its own session
    agent_session_id = uuid.uuid4()
    response_action = SimpleNamespace(
        id=response_action_id,
        kind="agent",
        workflow_id=None,
        agent_preset_id=uuid.uuid4(),
    )
    role = SimpleNamespace(scopes=frozenset({"case:read", "workflow:execute"}))
    existing_task = SimpleNamespace(
        position=None,
        id=task_id,
        case_id=case_id,
        workflow_id=None,
        response_action=response_action,
        default_trigger_values={"value": "default"},
    )

    async def _resolve(_workspace_id):
        return ws_id, role

    async def _get_task(parsed_task_id):
        return existing_task

    built: dict[str, Any] = {}

    class _ResponseActions:
        def __init__(self, session, role):
            self.session = session
            self.role = role

        async def build_run_target(self, target, *, case_id):
            built["target"] = target
            built["case_id"] = case_id
            return SimpleNamespace(
                dsl="dsl",
                wf_id=mcp_server.WorkflowUUID.new(response_action_id),
                registry_lock=None,
                agent_session_id=agent_session_id,
            )

        @contextlib.asynccontextmanager
        async def starting(self, target):
            built["guarded"] = target.agent_session_id
            yield

        async def record_agent_run(self, target, wf_exec_id):
            built["recorded"] = wf_exec_id

    started: dict[str, Any] = {}
    execution_id = f"{mcp_server.WorkflowUUID.new(response_action_id).short()}:exec-1"
    dispatch = AsyncMock()
    monkeypatch.setattr(check_runs, "record_response_dispatch", dispatch)
    session = SimpleNamespace(commit=AsyncMock())

    class _ExecService:
        async def create_workflow_execution_wait_for_start(self, **kwargs):
            started.update(kwargs)
            return {
                "wf_id": response_action_id,
                "wf_exec_id": execution_id,
                "message": "Workflow started",
            }

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(get_task=_get_task, session=session)
            )
        ),
    )
    monkeypatch.setattr(mcp_server, "ResponseActionsService", _ResponseActions)
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)

    result = await _tool(mcp_server.run_case_task)(
        workspace_id=str(ws_id),
        case_id=str(case_id),
        task_id=str(task_id),
        inputs={"value": "override"},
    )
    payload = _payload(result)
    assert payload["execution_id"] == execution_id
    # Run inputs reach the action through TRIGGER, never as its arguments
    assert built["target"] is response_action
    # The agent's session is listed under the case and returned to the caller
    assert built["case_id"] == case_id
    assert built["guarded"] == agent_session_id
    assert built["recorded"] == execution_id
    # The run's dispatch is recorded on the case before the run starts
    assert dispatch.await_args is not None
    _, _, dispatched_case_id, event = dispatch.await_args.args
    assert (dispatched_case_id, event.response_action_id) == (
        case_id,
        response_action_id,
    )
    assert started["wf_exec_id"] == event.execution_id
    session.commit.assert_awaited()
    assert payload["agent_session_id"] == str(agent_session_id)
    assert started["payload"] == {
        "value": "override",
        "case_id": str(case_id),
        "task_id": str(task_id),
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_create_case_comment_forwards_response_action(monkeypatch):
    """A comment can run a response action, the way a / command does."""
    case_id = uuid.uuid4()
    response_action_id = uuid.uuid4()
    case = SimpleNamespace(id=case_id)
    comment_id = uuid.uuid4()
    created: dict[str, Any] = {}

    async def _get_case(_case_id):
        return case

    class _Comments:
        def __init__(self, session, role):
            pass

        async def create_comment(self, comment_case, params):
            created["case"] = comment_case
            created["params"] = params
            return SimpleNamespace(
                id=comment_id, workflow_wf_exec_id="wf_response/exec_comment"
            )

    monkeypatch.setattr(
        mcp_server,
        "CasesService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(get_case=_get_case, session=object())
            )
        ),
    )
    monkeypatch.setattr(mcp_server, "CaseCommentsService", _Comments)

    payload = _payload(
        await _tool(mcp_server.create_case_comment)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(case_id),
            content="",
            response_action_id=str(response_action_id),
        )
    )

    # The caller gets the comment to reply to and the run to follow.
    assert payload["id"] == str(comment_id)
    assert payload["execution_id"] == "wf_response/exec_comment"
    assert created["case"] is case
    assert created["params"].response_action_id == response_action_id
    assert created["params"].workflow_id is None


@pytest.mark.anyio
async def test_mentioning_a_member_is_documented_and_parseable():
    """The mention syntax the tool describes is the one the parser reads."""
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    content = tools["create_case_comment"].parameters["properties"]["content"]
    syntax = "[@Name](mention://user/<user_id>)"
    assert syntax in content["description"]

    user_id = uuid.uuid4()
    [mention] = parse_mentions(syntax.replace("<user_id>", str(user_id)))
    assert mention.target_type is MentionTargetType.USER
    assert mention.target_id == user_id


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_response_action_tools_call_service(monkeypatch):
    """list, create, and update response action tools delegate to the service."""
    response_action_id = uuid.uuid4()
    read = ResponseActionRead(
        id=response_action_id,
        ref="reshape",
        kind=mcp_server.ResponseActionKind.ACTION,
        title="Reshape",
        action_name="core.transform.reshape",
        args={"value": "x"},
        task_count=0,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    calls: dict[str, Any] = {}

    class _Service:
        async def list_response_actions(self, **kwargs):
            calls["list"] = kwargs
            return mcp_server.Page(items=[read], next_cursor=None, prev_cursor=None)

        async def create_response_action(self, params):
            calls["create"] = params
            return SimpleNamespace(id=response_action_id)

        async def update_response_action(self, parsed_id, params):
            calls["update"] = (parsed_id, params)
            return SimpleNamespace(id=response_action_id)

        async def to_read(self, response_actions):
            return [read]

    monkeypatch.setattr(
        mcp_server,
        "ResponseActionsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(_Service())),
    )
    workspace_id = str(uuid.uuid4())

    listed = _payload(
        await _tool(mcp_server.list_response_actions)(
            workspace_id=workspace_id, search="resh", kind="action", descending=True
        )
    )
    assert listed["items"][0]["action_name"] == "core.transform.reshape"
    # Nulls are left out; everything the backend model holds is returned
    assert set(listed["items"][0]) == {
        "id",
        "ref",
        "kind",
        "title",
        "action_name",
        "available",
        "args",
        "classification",
        "revertible",
        "task_count",
        "created_at",
        "updated_at",
    }
    assert set(mcp_server._ResponseAction.model_fields) == set(
        ResponseActionRead.model_fields
    )
    assert set(mcp_server._ResponseActionCall.model_fields) == set(
        ResponseActionCallRead.model_fields
    )
    assert calls["list"]["kind"] == mcp_server.ResponseActionKind.ACTION
    assert calls["list"]["search"] == "resh"
    assert calls["list"]["descending"] is True
    assert calls["list"]["defend_technique"] is None

    await _tool(mcp_server.list_response_actions)(
        workspace_id=workspace_id, defend_technique=" d3-ni ", defend_tactic="Isolate"
    )
    assert calls["list"]["defend_technique"] == "D3-NI"
    assert calls["list"]["defend_tactic"] == mcp_server.DefendTactic.ISOLATE

    created = _payload(
        await _tool(mcp_server.create_response_action)(
            workspace_id=workspace_id,
            action_name="core.transform.reshape",
            args={"value": "x"},
        )
    )
    assert created["id"] == str(response_action_id)
    assert created["ref"] == "reshape"
    # Create and update return a summary; the list returns it in full
    assert set(created) == {"id", "ref", "kind", "title", "revertible"}
    assert calls["create"].action_name == "core.transform.reshape"
    assert calls["create"].classification is None
    assert calls["create"].ref is None

    await _tool(mcp_server.create_response_action)(
        workspace_id=workspace_id,
        action_name="core.transform.reshape",
        ref="reshape_case",
    )
    assert calls["create"].ref == "reshape_case"

    # A response action is named by its ref or its ID
    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id, response_action_id="reshape", ref="reshape_v2"
    )
    name, update = calls["update"]
    assert name == "reshape"
    assert update.model_fields_set == {"ref"}
    assert update.ref == "reshape_v2"
    with pytest.raises(ToolError):
        await _tool(mcp_server.update_response_action)(
            workspace_id=workspace_id, response_action_id="reshape", ref="Not A Ref"
        )

    # Revert and check: filter, set, keep when omitted, remove
    assert calls["list"]["revertible"] is None
    await _tool(mcp_server.list_response_actions)(
        workspace_id=workspace_id, revertible=True
    )
    assert calls["list"]["revertible"] is True
    revert = {
        "action_name": "core.http_request",
        "args": {"url": "https://example.com/${{ RUN.result.host_id }}"},
    }
    check = {"action_name": "core.http_request", "args": {"url": "x"}}
    call_input = mcp_server._ResponseActionCallInput.model_validate
    classification_input = mcp_server._ResponseActionClassificationInput.model_validate
    await _tool(mcp_server.create_response_action)(
        workspace_id=workspace_id,
        action_name="core.transform.reshape",
        revert=call_input(revert),
        check=call_input(check),
    )
    assert calls["create"].revert.model_dump(exclude_none=True) == revert
    assert calls["create"].check.model_dump(exclude_none=True) == check
    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id="reshape",
        revert=call_input(revert),
    )
    assert calls["update"][1].model_fields_set == {"revert"}
    assert calls["update"][1].revert.action_name == "core.http_request"
    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id="reshape",
        remove_revert=True,
        remove_check=True,
    )
    assert calls["update"][1].model_fields_set == {"revert", "check"}
    assert (calls["update"][1].revert, calls["update"][1].check) == (None, None)
    with pytest.raises(ToolError, match="not both"):
        await _tool(mcp_server.update_response_action)(
            workspace_id=workspace_id,
            response_action_id="reshape",
            revert=call_input(revert),
            remove_revert=True,
        )

    # Reverting a run goes through the same service path as the API
    started: dict[str, Any] = {}

    async def _start_revert_run(svc, executions, wf_exec_id):
        started["wf_exec_id"] = wf_exec_id
        if wf_exec_id == "reverted":
            raise mcp_server.TracecatConflictError("already reverted")
        return {
            "message": "started",
            "wf_id": uuid.uuid4(),
            "wf_exec_id": "wf_1/exec_2",
        }

    async def _connect(role):
        return SimpleNamespace()

    required_scopes: list[str] = []
    monkeypatch.setattr(
        mcp_server, "check_scopes", lambda _role, scope: required_scopes.append(scope)
    )
    monkeypatch.setattr(mcp_server, "start_revert_run", _start_revert_run)
    monkeypatch.setattr(
        mcp_server, "WorkflowExecutionsService", SimpleNamespace(connect=_connect)
    )
    reverted = _payload(
        await _tool(mcp_server.revert_response_action_run)(
            workspace_id=workspace_id, execution_id="wf_1/exec_1"
        )
    )
    assert started["wf_exec_id"] == "wf_1/exec_1"
    assert required_scopes == ["workflow:execute"]
    assert reverted["execution_id"] == "wf_1/exec_2"
    with pytest.raises(ToolError, match="already reverted"):
        await _tool(mcp_server.revert_response_action_run)(
            workspace_id=workspace_id, execution_id="reverted"
        )

    # So does checking one
    async def _start_check_run(svc, executions, response_action_id, params):
        started["check"] = (response_action_id, params)
        return {
            "message": "started",
            "wf_id": uuid.uuid4(),
            "wf_exec_id": "wf_1/exec_3",
        }

    monkeypatch.setattr(mcp_server, "start_check_run", _start_check_run)
    task_id = uuid.uuid4()
    checked = _payload(
        await _tool(mcp_server.check_response_action_run)(
            workspace_id=workspace_id,
            response_action_id="reshape",
            inputs={"host_id": "host-1"},
            case_task_id=task_id,
        )
    )
    assert checked["execution_id"] == "wf_1/exec_3"
    assert required_scopes == ["workflow:execute"] * 3
    assert started["check"][0] == "reshape"
    assert started["check"][1].inputs == {"host_id": "host-1"}
    assert started["check"][1].case_task_id == task_id
    assert started["check"][1].wf_exec_id is None
    # A check of a finished run reads that run, so it takes no inputs
    await _tool(mcp_server.check_response_action_run)(
        workspace_id=workspace_id,
        response_action_id="reshape",
        execution_id="wf_1/exec_1",
    )
    assert started["check"][1].wf_exec_id == "wf_1/exec_1"
    assert started["check"][1].inputs is None
    assert required_scopes == ["workflow:execute"] * 4
    with pytest.raises(ToolError, match="cannot be combined"):
        await _tool(mcp_server.check_response_action_run)(
            workspace_id=workspace_id,
            response_action_id="reshape",
            execution_id="wf_1/exec_1",
            inputs={"host_id": "host-1"},
        )

    assert checked["agent_session_id"] is None

    # An agent target: a preset slug and a prompt, in every slot
    await _tool(mcp_server.list_response_actions)(
        workspace_id=workspace_id, kind="agent"
    )
    assert calls["list"]["kind"] == mcp_server.ResponseActionKind.AGENT
    agent_revert = {
        "agent": "rds-operator",
        "prompt": "Restore from ${{ RUN.result.output.snapshot }}.",
    }
    await _tool(mcp_server.create_response_action)(
        workspace_id=workspace_id,
        agent="rds-operator",
        prompt="Delete ${{ TRIGGER.db_instance_id }}.",
        revert=call_input(agent_revert),
    )
    assert (calls["create"].agent, calls["create"].prompt) == (
        "rds-operator",
        "Delete ${{ TRIGGER.db_instance_id }}.",
    )
    assert calls["create"].revert.model_dump(exclude_none=True) == agent_revert
    with pytest.raises(ToolError):
        await _tool(mcp_server.create_response_action)(
            workspace_id=workspace_id, agent="rds-operator"
        )
    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id="reshape",
        agent="dba",
        prompt="Drop it.",
        check=call_input(agent_revert | {"prompt": "Confirm it exists."}),
    )
    assert calls["update"][1].model_fields_set == {"agent", "prompt", "check"}
    assert (calls["update"][1].agent, calls["update"][1].prompt) == ("dba", "Drop it.")
    assert calls["update"][1].check.agent == "rds-operator"

    # A check or a revert that an agent runs returns the agent's session
    agent_session_id = uuid.uuid4()

    async def _start_agent_check_run(svc, executions, response_action_id, params):
        return {
            "message": "started",
            "wf_id": uuid.uuid4(),
            "wf_exec_id": "wf_1/exec_4",
            "agent_session_id": agent_session_id,
        }

    monkeypatch.setattr(mcp_server, "start_check_run", _start_agent_check_run)
    checked = _payload(
        await _tool(mcp_server.check_response_action_run)(
            workspace_id=workspace_id, response_action_id="reshape"
        )
    )
    assert checked["agent_session_id"] == str(agent_session_id)

    await _tool(mcp_server.create_response_action)(
        workspace_id=workspace_id,
        action_name="core.transform.reshape",
        classification=classification_input({"defend": ["D3-NI"]}),
    )
    assert calls["create"].classification.defend == ["D3-NI"]

    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id=str(response_action_id),
        classification=classification_input({"defend": []}),
    )
    _, update = calls["update"]
    assert update.model_fields_set == {"classification"}
    assert update.classification.model_fields_set == {"defend"}
    assert update.classification.defend is None

    with pytest.raises(ToolError):
        await _tool(mcp_server.update_response_action)(
            workspace_id=workspace_id,
            response_action_id=str(response_action_id),
            classification=classification_input({"defend": ["network isolation"]}),
        )

    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id, response_action_id=str(response_action_id), args={}
    )
    updated_id, update = calls["update"]
    assert updated_id == str(response_action_id)
    assert update.model_fields_set == {"args"}
    assert update.args is None

    # Fields left out are not sent, so saved arguments survive other edits
    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id=str(response_action_id),
        title="Contain host",
        description="",
    )
    _, update = calls["update"]
    assert update.model_fields_set == {"title", "description"}
    assert update.title == "Contain host"
    assert update.description is None

    await _tool(mcp_server.update_response_action)(
        workspace_id=workspace_id,
        response_action_id=str(response_action_id),
        icon="lucide:shield-check",
        icon_color="",
    )
    _, update = calls["update"]
    assert update.icon == "lucide:shield-check"
    assert "icon_color" in update.model_fields_set
    assert update.icon_color is None

    with pytest.raises(ToolError):
        await _tool(mcp_server.update_response_action)(
            workspace_id=workspace_id,
            response_action_id=str(response_action_id),
            icon="not-an-icon",
        )

    with pytest.raises(ToolError):
        await _tool(mcp_server.create_response_action)(workspace_id=workspace_id)


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_defend_techniques_reads_the_bundled_catalog():
    """The D3FEND lookup filters the bundled catalog by tactic and search."""
    workspace_id = str(uuid.uuid4())
    listed = _payload(
        await _tool(mcp_server.list_defend_techniques)(
            workspace_id=workspace_id, tactic="Isolate", search="network isolation"
        )
    )
    assert listed["version"]
    techniques = listed["techniques"]
    assert {technique["tactic"] for technique in techniques} == {"Isolate"}
    assert "D3-NI" in {technique["id"] for technique in techniques}


@pytest.mark.anyio
async def test_list_response_action_runs_lists_runs_from_case_tasks(monkeypatch):
    """Only runs that carry a case task correlation ID are listed."""
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workflow:read"}),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        assert role.workspace_id is not None
        return role.workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    calls: dict[str, Any] = {}

    class _ExecService:
        async def list_executions_paginated(self, **kwargs):
            calls.update(kwargs)
            return SimpleNamespace(
                items=[],
                next_cursor="next",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)
    page = _payload(
        await _tool(mcp_server.list_response_action_runs)(
            workspace_id=str(uuid.uuid4()), status=["FAILED"], limit=5
        )
    )
    assert page["items"] == []
    assert page["next_cursor"] == "next"
    assert calls["correlation_kind"] == "case-task"
    assert calls["statuses"] == {"FAILED"}
    assert calls["pagination"].limit == 5


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_response_action_runs_requires_workflow_read():
    with pytest.raises(ToolError, match="workflow:read"):
        await _tool(mcp_server.list_response_action_runs)(
            workspace_id=str(uuid.uuid4())
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workflow_editor")
async def test_list_defend_techniques_requires_case_read():
    with pytest.raises(ToolError, match="case:read"):
        await _tool(mcp_server.list_defend_techniques)(workspace_id=str(uuid.uuid4()))


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_run_case_task_wrong_case(monkeypatch):
    """Running a task belonging to a different case should fail."""

    task_id = uuid.uuid4()

    existing_task = SimpleNamespace(
        id=task_id,
        case_id=uuid.uuid4(),  # Different case
        workflow_id=uuid.uuid4(),
        response_action=None,
        default_trigger_values=None,
    )

    async def _get_task(parsed_task_id):
        return existing_task

    task_service = SimpleNamespace(get_task=_get_task)

    monkeypatch.setattr(
        mcp_server,
        "CaseTasksService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(task_service)),
    )
    role = SimpleNamespace(scopes=VIEWER_SCOPES | frozenset({"workflow:execute"}))

    async def _resolve(_workspace_id):
        return uuid.uuid4(), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(ToolError, match="Task not found in the specified case"):
        await _tool(mcp_server.run_case_task)(
            workspace_id=str(uuid.uuid4()),
            case_id=str(uuid.uuid4()),
            task_id=str(task_id),
        )


# ---------------------------------------------------------------------------
# Case events tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_case_events(monkeypatch):
    case_id = uuid.uuid4()
    user_id = uuid.uuid4()
    now = datetime.now(UTC)
    response_action_id = uuid.uuid4()

    events = [
        CaseEventRead.model_validate(
            {
                "type": "case_created",
                "user_id": user_id,
                "created_at": now,
                "actor": {"actor_type": "user", "actor_id": user_id},
            }
        ),
        CaseEventRead.model_validate(
            {
                "type": "response_action_revert",
                "created_at": now,
                "actor": {"actor_type": "user", "actor_id": user_id},
                "response_action_id": response_action_id,
                "execution_id": "wf_revert/exec_revert",
                "source_execution_id": "wf_response/exec_response",
                "source_run_id": "source",
                "attempt": 2,
                "outcome": "terminated",
                "started_at": now,
                "finished_at": now,
            }
        ),
    ]

    fake_users = [
        SimpleNamespace(
            id=user_id,
            email="analyst@example.com",
            first_name="Test",
            last_name="User",
            role="basic",
            settings={},
            is_active=True,
            is_superuser=False,
            is_verified=True,
        ),
    ]

    requested: list[uuid.UUID] = []

    async def _list_events_with_users(requested_id: uuid.UUID) -> CaseEventsWithUsers:
        # By ID, so a deleted case's events are read too.
        requested.append(requested_id)
        if requested_id != case_id:
            raise TracecatNotFoundError(f"Case with ID {requested_id} not found")
        return CaseEventsWithUsers(
            events=events,
            users=[
                UserRead.model_validate(u, from_attributes=True) for u in fake_users
            ],
        )

    events_svc = SimpleNamespace(list_events_with_users=_list_events_with_users)
    monkeypatch.setattr(
        mcp_server,
        "CaseEventsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(events_svc)),
    )

    result = await _tool(mcp_server.list_case_events)(
        workspace_id=str(uuid.uuid4()),
        case_id=str(case_id),
    )
    payload = _payload(result)
    assert len(payload["events"]) == 2
    assert payload["events"][1]["response_action_id"] == str(response_action_id)
    assert payload["events"][1]["source_run_id"] == "source"
    assert payload["events"][1]["outcome"] == "terminated"
    # Unset actor keys are left out rather than sent as nulls.
    assert payload["events"][0]["actor"] == {
        "actor_type": "user",
        "actor_id": str(user_id),
    }
    assert payload["events"][0]["type"] == "case_created"
    assert payload["users"] == [
        {
            "id": str(user_id),
            "email": "analyst@example.com",
            "first_name": "Test",
            "last_name": "User",
            "role": "basic",
            "is_active": True,
        }
    ]

    # A case that never existed and has no events is not found.
    missing = uuid.uuid4()
    with pytest.raises(ToolError, match="not found"):
        await _tool(mcp_server.list_case_events)(
            workspace_id=str(uuid.uuid4()), case_id=str(missing)
        )
    assert requested == [case_id, missing]


@pytest.mark.anyio
async def test_list_table_schema_events(monkeypatch: pytest.MonkeyPatch) -> None:
    table_id = uuid.uuid4()
    user_id = uuid.uuid4()
    event = TableSchemaEventRead(
        id=uuid.uuid4(),
        type=TableSchemaEventType.COLUMN_UPDATED,
        data=TableSchemaChange(
            column_id=uuid.uuid4(),
            column_name="source_ip",
            old={"name": "ip"},
            new={"name": "source_ip"},
        ),
        created_at=datetime.now(UTC),
        actor=ChangeSetRead(actor_type=ChangeActorType.USER, actor_id=user_id),
    )
    requests: list[tuple[uuid.UUID, PageParams]] = []

    class _SchemaEventsService:
        async def list_events(
            self, requested_table_id: uuid.UUID, page: PageParams
        ) -> TableSchemaEventsRead:
            requests.append((requested_table_id, page))
            return TableSchemaEventsRead(
                items=[event],
                next_cursor="next",
                has_more=True,
                users=[
                    UserRead(
                        id=user_id,
                        email="analyst@example.com",
                        role=UserRole.BASIC,
                        first_name="Test",
                        last_name="User",
                        settings={},
                    )
                ],
            )

    monkeypatch.setattr(
        mcp_server.TableSchemaEventsService,
        "with_session",
        lambda role: _AsyncContext(_SchemaEventsService()),
    )

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    result = await _tool(mcp_server.list_table_schema_events)(
        workspace_id=str(uuid.uuid4()), table_id=str(table_id), limit=5
    )
    payload = _payload(result)
    assert [item["type"] for item in payload["items"]] == ["column_updated"]
    assert payload["items"][0]["actor"]["actor_type"] == "user"
    assert payload["next_cursor"] == "next"
    assert payload["has_more"] is True
    # The actor's user comes back with the page, so the actor can be named.
    assert [(u["id"], u["email"]) for u in payload["users"]] == [
        (str(user_id), "analyst@example.com")
    ]
    assert payload["items"][0]["actor"]["actor_id"] == str(user_id)
    assert requests == [(table_id, PageParams(limit=5))]


@pytest.mark.anyio
async def test_list_table_schema_events_needs_table_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        scopes=frozenset({"table:create"}),
    )

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws_id, role

    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableSchemaEventsService,
        "with_session",
        lambda role: _AsyncContext(TableSchemaEventsService(session, role)),
    )

    with pytest.raises(ToolError, match="Missing required scope: table:read"):
        await _tool(mcp_server.list_table_schema_events)(
            workspace_id=str(workspace_id), table_id=str(uuid.uuid4())
        )
    session.execute.assert_not_called()


# ---------------------------------------------------------------------------
# Middleware tests
# ---------------------------------------------------------------------------


def _make_tool_context(
    arguments: dict[str, object] | None = None,
    tool_name: str = "test_tool",
) -> MiddlewareContext[CallToolRequestParams]:
    """Build a minimal MiddlewareContext for tool-call middleware tests."""
    params = CallToolRequestParams(name=tool_name, arguments=arguments)
    return MiddlewareContext(
        message=params,
        method="tools/call",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_bytes", "arguments"),
    [
        pytest.param(1024, {"yaml": "small string"}, id="normal-input"),
        pytest.param(10, {"count": 999999}, id="non-string-args"),
    ],
)
async def test_input_size_limit_allows(
    max_bytes: int, arguments: dict[str, object]
) -> None:
    from tracecat.mcp.middleware import MCPInputSizeLimitMiddleware

    mw = MCPInputSizeLimitMiddleware(max_bytes=max_bytes)
    ctx = _make_tool_context(arguments=arguments)

    sentinel = object()

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        return cast(ToolResult, sentinel)

    result = await mw.on_call_tool(ctx, _call_next)
    assert result is sentinel


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_bytes", "value"),
    [
        pytest.param(10, "x" * 200, id="oversized"),
        # 3 chars, 6 bytes in UTF-8.
        pytest.param(4, "ééé", id="counts-utf8-bytes"),
    ],
)
async def test_input_size_limit_rejects(max_bytes: int, value: str) -> None:
    from tracecat.mcp.middleware import MCPInputSizeLimitMiddleware

    mw = MCPInputSizeLimitMiddleware(max_bytes=max_bytes)
    ctx = _make_tool_context(arguments={"yaml": value})

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        raise AssertionError("should not be called")

    with pytest.raises(ToolError, match="exceeds maximum size"):
        await mw.on_call_tool(ctx, _call_next)


@pytest.mark.anyio
async def test_a_tool_refusal_reads_as_itself_not_an_internal_error() -> None:
    """An expected refusal (a ToolError) keeps its message; anything else
    still becomes an MCP internal error without its details changing."""
    mw = MCPErrorHandlingMiddleware(include_traceback=False, transform_errors=True)
    ctx = _make_tool_context()
    refusal = ToolError("A schedule trigger runs its schedule's workflow only")

    async def _refuse(context: MiddlewareContext[CallToolRequestParams]) -> Any:
        raise refusal

    async def _fail(context: MiddlewareContext[CallToolRequestParams]) -> Any:
        raise RuntimeError("boom")

    with pytest.raises(ToolError) as refused:
        await mw.on_message(ctx, _refuse)
    assert refused.value is refusal
    assert str(refused.value) == "A schedule trigger runs its schedule's workflow only"

    with pytest.raises(MCPError, match="Internal error: boom"):
        await mw.on_message(ctx, _fail)


@pytest.mark.anyio
async def test_a_tool_refusal_logs_a_warning_and_a_fault_an_error() -> None:
    """A refusal is an expected answer: WARNING. A server fault stays ERROR.
    Both are counted as before."""
    logged = MagicMock()
    mw = MCPErrorHandlingMiddleware(
        logger=logged, include_traceback=False, transform_errors=True
    )
    ctx = _make_tool_context()

    async def _refuse(context: MiddlewareContext[CallToolRequestParams]) -> Any:
        raise ToolError("refused")

    async def _fail(context: MiddlewareContext[CallToolRequestParams]) -> Any:
        raise RuntimeError("boom")

    with pytest.raises(ToolError):
        await mw.on_message(ctx, _refuse)
    with pytest.raises(MCPError):
        await mw.on_message(ctx, _fail)

    method = ctx.method or "unknown"
    logged.warning.assert_called_once_with(f"Error in {method}: ToolError: refused")
    logged.error.assert_called_once_with(f"Error in {method}: RuntimeError: boom")
    assert mw.get_error_stats() == {
        f"ToolError:{method}": 1,
        f"RuntimeError:{method}": 1,
    }


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.mark.anyio
async def test_a_tool_refusal_logs_no_error_through_the_whole_pipeline() -> None:
    """Every emitter in a real call (FastMCP's own tool log, the logging and
    error middlewares) logs a refusal below ERROR. A fault, and a FastMCP
    error that is not a ``ToolError``, still log ERROR.

    The FastMCP filter comes from importing ``tracecat.mcp.server``.
    """

    def refuse() -> str:
        raise ToolError("refused")

    def fail() -> str:
        raise RuntimeError("boom")

    def deny() -> str:
        raise AuthorizationError("denied")

    server = FastMCP("refusal-logging")
    server.tool(refuse)
    server.tool(fail)
    server.tool(deny)
    server.add_middleware(
        MCPErrorHandlingMiddleware(include_traceback=False, transform_errors=True)
    )
    server.add_middleware(MCPLoggingMiddleware(methods=["tools/call"]))
    records = _Records()
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.addHandler(records)
    # An in-process alembic run on this worker (logging ``fileConfig``)
    # disables every existing logger, FastMCP's children included, so their
    # records never reach this handler. Re-enable them for the test.
    fastmcp_loggers = [
        logger
        for name, logger in logging.root.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
        and (name == "fastmcp" or name.startswith("fastmcp."))
    ]
    disabled = [logger for logger in fastmcp_loggers if logger.disabled]
    for logger in disabled:
        logger.disabled = False
    previous_level = fastmcp_logger.level
    fastmcp_logger.setLevel(logging.DEBUG)
    try:
        async with Client(server) as client:
            await client.call_tool("refuse", {}, raise_on_error=False)
            refusal = list(records.records)
            records.records.clear()
            await client.call_tool("fail", {}, raise_on_error=False)
            fault = list(records.records)
            records.records.clear()
            # FastMCP 4 answers a non-ToolError FastMCP error as a protocol error.
            with pytest.raises(MCPError):
                await client.call_tool("deny", {}, raise_on_error=False)
            other_fastmcp_error = list(records.records)
    finally:
        fastmcp_logger.removeHandler(records)
        fastmcp_logger.setLevel(previous_level)
        for logger in disabled:
            logger.disabled = True

    assert refusal, "the refusal was not logged at all"
    assert max(record.levelno for record in refusal) == logging.WARNING
    assert max(record.levelno for record in fault) == logging.ERROR
    assert max(record.levelno for record in other_fastmcp_error) == logging.ERROR


@pytest.mark.anyio
async def test_timeout_middleware_allows_fast_calls():
    from tracecat.mcp.middleware import MCPTimeoutMiddleware

    mw = MCPTimeoutMiddleware(timeout_seconds=5)
    ctx = _make_tool_context()

    sentinel = object()

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        return cast(ToolResult, sentinel)

    result = await mw.on_call_tool(ctx, _call_next)
    assert result is sentinel


@pytest.mark.anyio
async def test_timeout_middleware_raises_on_slow_calls():
    from tracecat.mcp.middleware import MCPTimeoutMiddleware

    mw = MCPTimeoutMiddleware(timeout_seconds=0)
    ctx = _make_tool_context()

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        await asyncio.sleep(10)
        return ToolResult(content=None)

    with pytest.raises(ToolError, match="timed out"):
        await mw.on_call_tool(ctx, _call_next)


@contextlib.contextmanager
def _signed_in_as(token: AccessToken | None) -> Iterator[None]:
    """Set the MCP SDK's per-request auth context, as its bearer middleware does."""
    reset = auth_context_var.set(
        AuthenticatedUser(token) if token is not None else None
    )
    try:
        yield
    finally:
        auth_context_var.reset(reset)


def _oauth_token(claims: dict[str, Any]) -> AccessToken:
    return AccessToken(
        token="oauth-token", client_id="oauth-client", scopes=[], claims=claims
    )


def _rate_limit_context() -> MiddlewareContext[CallToolRequestParams]:
    """A middleware context with a real FastMCP ``Context``, as in a live request."""
    return MiddlewareContext(
        message=CallToolRequestParams(name="t", arguments=None),
        fastmcp_context=Context(FastMCP("rate-limit-test")),
        method="tools/call",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("token", "expected"),
    [
        pytest.param(
            _oauth_token({"email": "user@example.com", "client_id": "claude"}),
            "user@example.com",
            id="oauth-email",
        ),
        pytest.param(
            _oauth_token({"upstream_claims": {"email": " user@example.com "}}),
            "user@example.com",
            id="oauth-upstream-claims-email",
        ),
        pytest.param(
            _oauth_token({"sub": "user-sub", "client_id": "claude"}),
            "user-sub",
            id="oauth-no-email-uses-subject",
        ),
        pytest.param(
            _oauth_token({"client_id": "claude"}), "claude", id="oauth-claims-client-id"
        ),
        pytest.param(_oauth_token({}), "oauth-client", id="oauth-token-client-id"),
        pytest.param(None, "anonymous", id="no-token"),
    ],
)
async def test_get_mcp_client_id(token: AccessToken | None, expected: str) -> None:
    from tracecat.mcp.middleware import get_mcp_client_id

    with _signed_in_as(token):
        assert get_mcp_client_id(_rate_limit_context()) == expected


@pytest.mark.anyio
async def test_get_mcp_client_id_keys_a_personal_access_token_by_its_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.mcp.middleware import get_mcp_client_id

    identity = SimpleNamespace(
        key_id="key123",
        user_id=uuid.uuid4(),
        email="pat-user@example.com",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        expires_at=None,
    )
    monkeypatch.setattr(
        mcp_auth,
        "verify_mcp_personal_access_token",
        AsyncMock(return_value=identity),
    )
    token = await mcp_auth.MCPPATTokenVerifier().verify_token(f"{MCP_PAT_PREFIX}secret")
    assert token is not None

    with _signed_in_as(token):
        assert get_mcp_client_id(_rate_limit_context()) == "pat-user@example.com"


@pytest.mark.anyio
async def test_mcp_rate_limit_throttles_each_principal_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tracecat.mcp.middleware as mcp_middleware

    log = MagicMock()
    monkeypatch.setattr(mcp_middleware, "logger", log)
    limiter = MCPRateLimitingMiddleware(max_requests_per_second=0.001, burst_capacity=2)
    call_next = AsyncMock(return_value="ok")
    alice = _oauth_token({"email": "alice@example.com"})
    bob = _oauth_token({"email": "bob@example.com"})

    with _signed_in_as(alice):
        for _ in range(2):
            assert await limiter.on_request(_rate_limit_context(), call_next) == "ok"
        with pytest.raises(
            RateLimitError, match="Rate limit exceeded for client: alice@example.com"
        ):
            await limiter.on_request(_rate_limit_context(), call_next)
    log.warning.assert_called_once_with(
        "MCP request refused by rate limit",
        client_id="alice@example.com",
        method="tools/call",
    )

    with _signed_in_as(bob):
        assert await limiter.on_request(_rate_limit_context(), call_next) == "ok"
    with _signed_in_as(None):
        assert await limiter.on_request(_rate_limit_context(), call_next) == "ok"
    assert set(limiter.limiters) == {
        "alice@example.com",
        "bob@example.com",
        "anonymous",
    }


def test_mcp_server_runs_the_rate_limiter_before_tracecat_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Undo the autouse ``no_mcp_rate_limit`` filter to see the real pipeline.
    monkeypatch.undo()
    tracecat_middleware = [
        mw
        for mw in mcp_server.mcp.middleware
        if type(mw).__module__.startswith("tracecat.")
    ]
    assert isinstance(tracecat_middleware[0], MCPRateLimitingMiddleware)
    assert (
        sum(isinstance(mw, MCPRateLimitingMiddleware) for mw in tracecat_middleware)
        == 1
    )


# ---------------------------------------------------------------------------
# Resource registration tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_action_catalog_resource(monkeypatch):
    """The action catalog resource returns actions grouped by namespace."""

    async def _secret_inventory(_role):
        return {"slack": {"SLACK_BOT_TOKEN"}}

    class _IndexEntry:
        def __init__(self, namespace, name, description):
            self.namespace = namespace
            self.name = name
            self.description = description
            self.options = {"include_in_schema": True}
            self.replaces_builtin = name == "lookup_url"

    entries = [
        (_IndexEntry("core", "http_request", "Make an HTTP request"), "platform"),
        (_IndexEntry("core.transform", "reshape", "Reshape data"), "platform"),
        (_IndexEntry("tools.slack", "post_message", "Post a message"), "platform"),
        (_IndexEntry("tools.slack", "list_channels", "List channels"), "platform"),
    ]

    indexed_action = SimpleNamespace(
        manifest=SimpleNamespace(),
        index_entry=SimpleNamespace(options=None, replaces_builtin=True),
    )

    class _RegistryService:
        async def list_actions_from_index(self, **_kwargs):
            return entries

        async def search_actions_from_index(self, _query, *, limit=None):
            _ = limit
            return entries

        async def get_action_from_index(self, _action_name):
            return indexed_action

        def aggregate_secrets_from_manifest(self, _manifest, _action_name):
            return []

    monkeypatch.setattr(mcp_server, "load_secret_inventory", _secret_inventory)
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _empty_oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(_RegistryService()),
    )

    result = await mcp_server._build_action_catalog(uuid.uuid4())
    payload = _payload(result)
    assert payload["total_actions"] == 4
    assert "core" in payload["namespaces"]
    assert "tools.slack" in payload["namespaces"]
    assert payload["namespaces"]["core"]["action_count"] == 2
    assert payload["namespaces"]["tools.slack"]["action_count"] == 2
    slack_actions = payload["namespaces"]["tools.slack"]["actions"]
    action_names = [a["name"] for a in slack_actions]
    assert "tools.slack.post_message" in action_names


# ---------------------------------------------------------------------------
# list_actions browse mode tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_actions_surfaces_optional_secrets(monkeypatch):
    """Optional secrets appear under optional_secrets, not missing_requirements."""

    async def _secret_inventory(_role):
        # Only the required urlscan secret is configured.
        return {"urlscan": {"URLSCAN_API_KEY"}}

    class _IndexEntry:
        def __init__(self, namespace, name, description):
            self.namespace = namespace
            self.name = name
            self.description = description
            self.options = {"include_in_schema": True}
            self.replaces_builtin = name == "lookup_url"

    entries = [
        (_IndexEntry("tools.urlscan", "lookup_url", "Lookup a URL"), "platform"),
    ]
    indexed_action = SimpleNamespace(
        manifest=SimpleNamespace(),
        index_entry=SimpleNamespace(options=None, replaces_builtin=True),
    )

    class _RegistryService:
        async def list_actions_from_index(self, **_kwargs):
            return entries

        async def search_actions_from_index(self, _query, *, limit=None):
            _ = limit
            return entries

        async def get_action_from_index(self, _action_name):
            return indexed_action

        def aggregate_secrets_from_manifest(self, _manifest, _action_name):
            # Mirrors lookup_url: required urlscan secret plus the optional
            # mtls/ca_cert secrets inherited from core.http_request.
            return [
                RegistrySecret(name="urlscan", keys=["URLSCAN_API_KEY"]),
                RegistrySecret(
                    name="mtls",
                    keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                    optional=True,
                ),
                RegistrySecret(name="ca_cert", keys=["CA_CERTIFICATE"], optional=True),
            ]

    monkeypatch.setattr(mcp_server, "load_secret_inventory", _secret_inventory)
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _empty_oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(_RegistryService()),
    )

    result = await _tool(mcp_server.list_actions)(
        workspace_id=str(uuid.uuid4()),
    )
    payload = _payload(result)
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["action_name"] == "tools.urlscan.lookup_url"
    assert item["configured"] is True
    assert item["missing_requirements"] == []
    assert item["optional_secrets"] == ["mtls", "ca_cert"]
    assert item["replaces_builtin"] is True


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_actions_paginates_and_rejects_mismatched_cursor(monkeypatch):
    async def _secret_inventory(_role):
        return {}

    class _IndexEntry:
        def __init__(self, namespace, name, description):
            self.namespace = namespace
            self.name = name
            self.description = description
            self.options = {"include_in_schema": True}
            self.replaces_builtin = name == "lookup_url"

    entries = [
        (_IndexEntry("core", "one", "One"), "platform"),
        (_IndexEntry("core", "two", "Two"), "platform"),
        (_IndexEntry("core", "zthree", "Three"), "platform"),
    ]
    indexed_action = SimpleNamespace(
        manifest=SimpleNamespace(),
        index_entry=SimpleNamespace(options=None, replaces_builtin=True),
    )

    class _RegistryService:
        async def list_actions_from_index(self, **_kwargs):
            return entries

        async def search_actions_from_index(self, _query, *, limit=None):
            _ = limit
            return entries

        async def get_action_from_index(self, _action_name):
            return indexed_action

        def aggregate_secrets_from_manifest(self, _manifest, _action_name):
            return []

    monkeypatch.setattr(mcp_server, "load_secret_inventory", _secret_inventory)
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _empty_oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(_RegistryService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_actions)(
            workspace_id=str(uuid.uuid4()),
            limit=2,
        )
    )
    assert len(first_page["items"]) == 2
    assert first_page["has_more"] is True
    assert first_page["next_cursor"] is not None

    second_page = _payload(
        await _tool(mcp_server.list_actions)(
            workspace_id=str(uuid.uuid4()),
            limit=2,
            cursor=first_page["next_cursor"],
        )
    )
    assert [item["action_name"] for item in second_page["items"]] == ["core.zthree"]

    with pytest.raises(ToolError, match="Cursor no longer matches current filters"):
        await _tool(mcp_server.list_actions)(
            workspace_id=str(uuid.uuid4()),
            search="two",
            cursor=first_page["next_cursor"],
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_list_actions_enriches_only_requested_page(monkeypatch):
    async def _secret_inventory(_role):
        return {"primary": {"TOKEN"}}

    entries = [
        (
            SimpleNamespace(
                namespace="tools.example",
                name=f"event_{index:03d}",
                description="Search events",
                options={"include_in_schema": True},
                replaces_builtin=False,
            ),
            "platform",
        )
        for index in range(60)
    ]
    fetched: list[str] = []

    class _RegistryService:
        async def search_actions_from_index(self, _query, *, limit=None):
            assert limit is None
            return entries

        async def get_action_from_index(self, action_name):
            fetched.append(action_name)
            return SimpleNamespace(manifest=SimpleNamespace())

        def aggregate_secrets_from_manifest(self, _manifest, action_name):
            secret_name = (
                "primary" if action_name.endswith("event_000") else "secondary"
            )
            return [RegistrySecret(name=secret_name, keys=["TOKEN"])]

    monkeypatch.setattr(mcp_server, "load_secret_inventory", _secret_inventory)
    monkeypatch.setattr(mcp_server, "load_oauth_inventory", _empty_oauth_inventory)
    monkeypatch.setattr(
        "tracecat.registry.actions.service.RegistryActionsService.with_session",
        lambda role: _AsyncContext(_RegistryService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_actions)(
            workspace_id=str(uuid.uuid4()), search="example", limit=1
        )
    )
    assert len(fetched) == 1
    assert first_page["items"][0]["configured"] is True
    assert first_page["has_more"] is True

    second_page = _payload(
        await _tool(mcp_server.list_actions)(
            workspace_id=str(uuid.uuid4()),
            search="example",
            limit=1,
            cursor=first_page["next_cursor"],
        )
    )
    assert len(fetched) == 2
    assert second_page["items"][0]["action_name"] == "tools.example.event_001"
    assert second_page["items"][0]["configured"] is False
    assert second_page["items"][0]["missing_requirements"] == [
        "missing secret: secondary"
    ]


# ---------------------------------------------------------------------------
# Multitenant isolation tests
# ---------------------------------------------------------------------------

WS_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa")
WS_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb")


def _registry_role(
    *, scopes: frozenset[str] = frozenset({"org:registry:update"})
) -> SimpleNamespace:
    return SimpleNamespace(organization_id=uuid.uuid4(), scopes=scopes)


def _registry_repo(origin: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), origin=origin)


def _sync_response(repo: SimpleNamespace, *, forced: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        success=True,
        repository_id=repo.id,
        origin=repo.origin,
        version="2026.04.25",
        commit_sha="a" * 40,
        actions_count=2,
        forced=forced,
    )


def _patch_sync_custom_registry(
    monkeypatch,
    *,
    role: SimpleNamespace,
    repositories: list[SimpleNamespace] | None = None,
    sync_response: SimpleNamespace | None = None,
    sync_error: Exception | None = None,
) -> AsyncMock:
    """Wire role + a mock RegistryReposService into mcp_server."""

    async def _resolve_org(
        org_id: uuid.UUID | None = None,
    ) -> SimpleNamespace:
        if org_id is not None:
            role.organization_id = org_id
        return role

    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve_org)

    repos_service = AsyncMock()
    repos_service.list_repositories.return_value = repositories or []
    if sync_error is not None:
        repos_service.sync_repository.side_effect = sync_error
    elif sync_response is not None:
        repos_service.sync_repository.return_value = sync_response

    def _repos_service_factory(_session, role_arg):
        repos_service.created_role = role_arg
        return repos_service

    monkeypatch.setattr(mcp_server, "RegistryReposService", _repos_service_factory)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(MagicMock()),
    )
    return repos_service


@pytest.mark.anyio
async def test_sync_custom_registry_surfaces_scope_denied(monkeypatch):
    """A ScopeDeniedError from the service is surfaced as a ToolError."""
    from tracecat.exceptions import ScopeDeniedError

    repos_service = AsyncMock()
    repos_service.list_repositories.side_effect = ScopeDeniedError(
        required_scopes=["org:registry:read"],
        missing_scopes=["org:registry:read"],
    )

    async def _resolve_org(
        org_id: uuid.UUID | None = None,
    ) -> SimpleNamespace:
        assert org_id is None
        return _registry_role()

    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve_org)
    monkeypatch.setattr(
        mcp_server, "RegistryReposService", lambda *_, **__: repos_service
    )
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(MagicMock()),
    )

    with pytest.raises(ToolError, match="org:registry:read"):
        await _tool(mcp_server.sync_custom_registry)()


@pytest.mark.anyio
async def test_sync_custom_registry_requires_organization_context(monkeypatch):
    role = SimpleNamespace(
        organization_id=None, scopes=frozenset({"org:registry:update"})
    )
    _patch_sync_custom_registry(monkeypatch, role=role)

    with pytest.raises(ToolError, match="organization context"):
        await _tool(mcp_server.sync_custom_registry)()


def test_sync_custom_registry_public_signature_drops_repo_selectors() -> None:
    """Force-sync deletes the current registry version and is not MCP-reachable."""
    signature = inspect.signature(_tool(mcp_server.sync_custom_registry))
    assert "repository_id" not in signature.parameters
    assert "origin" not in signature.parameters
    assert "workspace_id" not in signature.parameters
    assert "force" not in signature.parameters
    assert "org_id" in signature.parameters


@pytest.mark.anyio
async def test_sync_custom_registry_all_excludes_platform_registry(monkeypatch):
    platform_repo = _registry_repo(mcp_server.DEFAULT_REGISTRY_ORIGIN)
    custom_repo = _registry_repo("custom_actions")
    repos_service = _patch_sync_custom_registry(
        monkeypatch,
        role=_registry_role(),
        repositories=[platform_repo, custom_repo],
        sync_response=_sync_response(custom_repo),
    )

    result = await _tool(mcp_server.sync_custom_registry)()
    payload = _payload(result)

    assert payload["success"] is True
    assert repos_service.sync_repository.await_args.args[0] is custom_repo
    assert [item["origin"] for item in payload["results"]] == [custom_repo.origin]


@pytest.mark.anyio
async def test_sync_custom_registry_excludes_local_registry(monkeypatch):
    platform_repo = _registry_repo(mcp_server.DEFAULT_REGISTRY_ORIGIN)
    local_repo = _registry_repo(mcp_server.DEFAULT_LOCAL_REGISTRY_ORIGIN)
    custom_repo = _registry_repo("custom_actions")
    repos_service = _patch_sync_custom_registry(
        monkeypatch,
        role=_registry_role(),
        repositories=[platform_repo, local_repo, custom_repo],
        sync_response=_sync_response(custom_repo),
    )

    result = await _tool(mcp_server.sync_custom_registry)()
    payload = _payload(result)

    assert payload["success"] is True
    assert repos_service.sync_repository.await_args.args[0] is custom_repo
    assert [item["origin"] for item in payload["results"]] == [custom_repo.origin]


@pytest.mark.anyio
async def test_sync_custom_registry_rejects_no_custom_registry(monkeypatch):
    platform_repo = _registry_repo(mcp_server.DEFAULT_REGISTRY_ORIGIN)
    _patch_sync_custom_registry(
        monkeypatch, role=_registry_role(), repositories=[platform_repo]
    )

    with pytest.raises(ToolError, match="No custom registry repository is configured"):
        await _tool(mcp_server.sync_custom_registry)()


@pytest.mark.anyio
async def test_sync_custom_registry_rejects_multiple_custom_registries(monkeypatch):
    repos = [_registry_repo("custom_one"), _registry_repo("custom_two")]
    _patch_sync_custom_registry(monkeypatch, role=_registry_role(), repositories=repos)

    with pytest.raises(ToolError, match="Expected exactly one custom registry"):
        await _tool(mcp_server.sync_custom_registry)()


@pytest.mark.anyio
async def test_sync_custom_registry_reports_per_repo_failure(monkeypatch):
    from tracecat.exceptions import RegistryError

    bad_repo = _registry_repo("custom_bad")
    _patch_sync_custom_registry(
        monkeypatch,
        role=_registry_role(),
        repositories=[bad_repo],
        sync_error=RegistryError("sync failed"),
    )

    result = await _tool(mcp_server.sync_custom_registry)()
    payload = _payload(result)

    assert payload["success"] is False
    assert len(payload["results"]) == 1
    assert payload["results"][0]["origin"] == bad_repo.origin
    assert payload["results"][0]["error"] == "sync failed"
    assert set(payload["results"][0]) == {
        "repository_id",
        "origin",
        "version",
        "commit_sha",
        "actions_count",
        "forced",
        "error",
    }


@pytest.mark.anyio
async def test_list_workflow_tree_paginates_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace()

    class _Item:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
            assert mode == "json"
            return self._payload

    class _FolderService:
        async def get_directory_items(
            self, path: str, order_by: str = "desc"
        ) -> list[_Item]:
            assert order_by == "desc"
            if path == "/":
                return [
                    _Item({"type": "folder", "path": "/a/", "name": "a"}),
                    _Item(
                        {
                            "type": "workflow",
                            "id": str(uuid.uuid4()),
                            "title": "Root workflow",
                            "alias": None,
                            "status": "offline",
                            "tags": [],
                        }
                    ),
                ]
            return []

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_workflow_tree)(
            workspace_id=str(workspace_id),
            limit=1,
        )
    )
    assert len(first_page["items"]) == 1
    assert first_page["has_more"] is True
    assert first_page["next_cursor"] is not None


@pytest.mark.anyio
async def test_list_agent_tree_paginates_and_traverses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    calls: list[str] = []

    class _Item:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
            assert mode == "json"
            return self._payload

    class _FolderService:
        async def get_directory_items(
            self, path: str, order_by: str = "desc"
        ) -> list[_Item]:
            assert order_by == "desc"
            calls.append(path)
            if path == "/":
                return [
                    _Item({"type": "folder", "path": "/soc/", "name": "soc"}),
                    _Item(
                        {
                            "type": "preset",
                            "slug": "root-agent",
                            "name": "Root agent",
                            "model_provider": "openai",
                            "model_name": "gpt-4o-mini",
                            "tags": [],
                        }
                    ),
                ]
            if path == "/soc/":
                return [
                    _Item(
                        {
                            "type": "preset",
                            "slug": "soc-agent",
                            "name": "SOC agent",
                            "model_provider": "openai",
                            "model_name": "gpt-4o",
                            "tags": [{"name": "triage"}],
                        }
                    )
                ]
            return []

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_agent_tree)(
            workspace_id=str(workspace_id),
            depth=2,
            limit=1,
        )
    )
    assert len(first_page["items"]) == 1
    assert first_page["has_more"] is True
    assert first_page["next_cursor"] is not None
    assert first_page["items"][0]["type"] == "folder"
    assert calls == ["/"]

    full_page = _payload(
        await _tool(mcp_server.list_agent_tree)(
            workspace_id=str(workspace_id),
            depth=2,
            limit=10,
        )
    )
    assert [item["type"] for item in full_page["items"]] == [
        "folder",
        "preset",
        "preset",
    ]
    assert full_page["items"][2]["preset_slug"] == "soc-agent"
    assert full_page["items"][2]["folder_path"] == "/soc/"
    assert calls == ["/", "/", "/soc/"]


@pytest.mark.anyio
async def test_list_skill_tree_paginates_and_traverses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    triage_id = uuid.uuid4()
    calls: list[str] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _Item:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
            assert mode == "json"
            return self._payload

    class _FolderService:
        async def get_directory_items(
            self, path: str, order_by: str = "desc"
        ) -> list[_Item]:
            assert order_by == "desc"
            calls.append(path)
            if path == "/":
                return [
                    _Item({"type": "folder", "path": "/soc/", "name": "soc"}),
                    _Item(
                        {
                            "type": "skill",
                            "id": str(triage_id),
                            "name": "Triage",
                            "slug": "triage",
                            "description": "Triage skill",
                            "current_version_id": None,
                            "tags": [],
                            "created_at": "2026-01-01T00:00:00Z",
                            "updated_at": "2026-01-01T00:00:00Z",
                        }
                    ),
                ]
            if path == "/soc/":
                return [
                    _Item(
                        {
                            "type": "skill",
                            "id": str(uuid.uuid4()),
                            "name": "Investigate",
                            "slug": "investigate",
                            "description": None,
                            "current_version_id": None,
                            "tags": [{"name": "ops"}],
                            "created_at": "2026-01-01T00:00:00Z",
                            "updated_at": "2026-01-01T00:00:00Z",
                        }
                    )
                ]
            return []

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    result = _payload(
        await _tool(mcp_server.list_skill_tree)(
            workspace_id=str(workspace_id),
            depth=2,
            limit=1,
        )
    )

    assert result["items"][0]["type"] == "folder"
    assert result["has_more"] is True
    assert result["next_cursor"] is not None
    assert calls == ["/"]

    second_page = _payload(
        await _tool(mcp_server.list_skill_tree)(
            workspace_id=str(workspace_id),
            depth=2,
            limit=1,
            cursor=result["next_cursor"],
        )
    )
    assert second_page["items"][0]["type"] == "skill"
    assert second_page["items"][0]["skill_slug"] == "triage"
    assert second_page["items"][0]["skill_id"] == str(triage_id)
    assert "slug" not in second_page["items"][0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "service_name"),
    [
        ("create_workflow_folder", "WorkflowFolderService"),
        ("create_table_folder", "TableFolderService"),
        ("create_agent_folder", "AgentFolderService"),
        ("create_skill_folder", "SkillFolderService"),
    ],
)
async def test_create_folder_creates_missing_parents(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    service_name: str,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    created_paths: list[str] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        def __init__(self) -> None:
            self.folders: dict[str, SimpleNamespace] = {}

        async def get_folder_by_path(self, path: str) -> SimpleNamespace | None:
            return self.folders.get(path)

        async def create_folder(
            self, name: str, parent_path: str = "/", commit: bool = True
        ) -> SimpleNamespace:
            _ = commit
            path = f"{parent_path}{name}/" if parent_path != "/" else f"/{name}/"
            folder = SimpleNamespace(id=uuid.uuid4(), name=name, path=path)
            self.folders[path] = folder
            created_paths.append(path)
            return folder

    folder_service = _FolderService()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        getattr(mcp_server, service_name),
        "with_session",
        lambda role: _AsyncContext(folder_service),
    )

    result = _payload(
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(workspace_id),
            path="/soc/triage/",
            parents=True,
        )
    )

    assert result["path"] == "/soc/triage/"
    assert result["created_paths"] == ["/soc/", "/soc/triage/"]
    assert result["already_existed"] is False
    assert created_paths == ["/soc/", "/soc/triage/"]


class _TreeItem:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
        assert mode == "json"
        return self._payload


@pytest.mark.anyio
async def test_list_workflow_tree_stops_reading_when_page_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    calls: list[str] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace()

    class _FolderService:
        async def get_directory_items(
            self, path: str, order_by: str = "desc"
        ) -> list[_TreeItem]:
            assert order_by == "desc"
            calls.append(path)
            if path == "/":
                return [
                    _TreeItem({"type": "folder", "path": "/a/", "name": "a"}),
                    _TreeItem({"type": "folder", "path": "/b/", "name": "b"}),
                ]
            return [
                _TreeItem(
                    {
                        "type": "workflow",
                        "id": str(uuid.uuid4()),
                        "title": f"Workflow in {path}",
                        "alias": None,
                        "status": "offline",
                        "tags": [],
                    }
                )
            ]

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_workflow_tree)(
            workspace_id=str(workspace_id), depth=0, limit=2
        )
    )
    assert [item["path"] for item in first_page["items"]] == ["/a/", "/b/"]
    assert first_page["has_more"] is True
    assert calls == ["/", "/a/"]

    calls.clear()
    second_page = _payload(
        await _tool(mcp_server.list_workflow_tree)(
            workspace_id=str(workspace_id),
            depth=0,
            limit=2,
            cursor=first_page["next_cursor"],
        )
    )
    assert [item["folder_path"] for item in second_page["items"]] == ["/a/", "/b/"]
    assert second_page["has_more"] is False
    assert second_page["has_previous"] is True
    assert calls == ["/", "/a/", "/b/"]


@pytest.mark.anyio
async def test_list_table_tree_paginates_and_traverses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    nested_table_id = uuid.uuid4()
    calls: list[str] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace()

    class _FolderService:
        async def get_directory_items(
            self, path: str, order_by: str = "desc"
        ) -> list[_TreeItem]:
            assert order_by == "desc"
            calls.append(path)
            if path == "/":
                return [
                    _TreeItem({"type": "folder", "path": "/soc/", "name": "soc"}),
                    _TreeItem(
                        {"type": "table", "id": str(uuid.uuid4()), "name": "assets"}
                    ),
                ]
            if path == "/soc/":
                return [
                    _TreeItem(
                        {"type": "table", "id": str(nested_table_id), "name": "iocs"}
                    )
                ]
            return []

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    first_page = _payload(
        await _tool(mcp_server.list_table_tree)(
            workspace_id=str(workspace_id), depth=2, limit=1
        )
    )
    assert first_page["items"] == [
        {"type": "folder", "path": "/soc/", "name": "soc", "depth": 1}
    ]
    assert first_page["has_more"] is True
    assert calls == ["/"]

    full_page = _payload(
        await _tool(mcp_server.list_table_tree)(
            workspace_id=str(workspace_id), depth=2, limit=10
        )
    )
    assert [item["type"] for item in full_page["items"]] == [
        "folder",
        "table",
        "table",
    ]
    assert full_page["items"][2] == {
        "type": "table",
        "table_id": str(nested_table_id),
        "name": "iocs",
        "folder_path": "/soc/",
        "depth": 2,
    }

    folders_only = _payload(
        await _tool(mcp_server.list_table_tree)(
            workspace_id=str(workspace_id), depth=2, include_tables=False
        )
    )
    assert [item["type"] for item in folders_only["items"]] == ["folder"]

    with pytest.raises(ToolError, match="depth must be >= 0"):
        await _tool(mcp_server.list_table_tree)(
            workspace_id=str(workspace_id), depth=-1
        )


@pytest.mark.anyio
async def test_folder_tools_map_service_errors_to_clean_tool_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _WorkflowFolderService:
        async def get_directory_items(self, path: str, **_kwargs: Any) -> list[Any]:
            raise TracecatNotFoundError(f"Folder {path} not found")

    class _AgentFolderService:
        async def get_folder_by_path(self, path: str) -> SimpleNamespace:
            return SimpleNamespace(id=uuid.uuid4(), path=path)

        async def rename_folder(self, _folder_id: uuid.UUID, _name: str) -> None:
            raise ScopeDeniedError(
                required_scopes=["agent:update"], missing_scopes=["agent:update"]
            )

    class _TableFolderService:
        async def get_folder_by_path(self, path: str) -> SimpleNamespace:
            return SimpleNamespace(id=uuid.uuid4(), path=path)

        async def delete_folder(self, folder_id: uuid.UUID, **_kwargs: Any) -> None:
            raise ManagedResourceLockedError("table", folder_id)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    for service_cls, fake in (
        (mcp_server.WorkflowFolderService, _WorkflowFolderService()),
        (mcp_server.AgentFolderService, _AgentFolderService()),
        (mcp_server.TableFolderService, _TableFolderService()),
    ):
        monkeypatch.setattr(
            service_cls, "with_session", lambda role, fake=fake: _AsyncContext(fake)
        )

    with pytest.raises(ToolError, match=r"^Folder /missing/ not found$"):
        await _tool(mcp_server.list_workflow_tree)(
            workspace_id=str(workspace_id), path="/missing"
        )
    with pytest.raises(ToolError, match=r"^Missing required scope: agent:update$"):
        await _tool(mcp_server.rename_agent_folder)(
            workspace_id=str(workspace_id), path="/soc/", new_name="ops"
        )
    with pytest.raises(ToolError, match=rf"^{re.escape(mcp_server.LOCKED_MESSAGE)}$"):
        await _tool(mcp_server.delete_table_folder)(
            workspace_id=str(workspace_id), path="/soc/"
        )


class _TableMoveFolderService:
    def __init__(self, workspace_id: uuid.UUID, tables: dict[uuid.UUID, str]) -> None:
        self.workspace_id = workspace_id
        self.tables = tables
        self.folders = {"/soc/": SimpleNamespace(id=uuid.uuid4(), path="/soc/")}
        self.moves: list[tuple[uuid.UUID, SimpleNamespace | None]] = []
        self.failing_ids: set[uuid.UUID] = set()
        self.managed_ids: set[uuid.UUID] = set()
        self.expired: set[int] = set()
        self.session = SimpleNamespace(rollback=self._rollback)
        self.queries = 0

    async def get_table_names(self, table_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        self.queries += 1
        return {
            table_id: name
            for table_id, name in self.tables.items()
            if table_id in table_ids
        }

    async def _rollback(self) -> None:
        self.expired.update(id(folder) for folder in self.folders.values())
        self.folders = {
            path: SimpleNamespace(id=folder.id, path=folder.path)
            for path, folder in self.folders.items()
        }

    async def get_managed_table_ids(self, table_ids: Any) -> set[uuid.UUID]:
        return self.managed_ids & set(table_ids)

    async def get_folder_by_path(self, path: str) -> SimpleNamespace | None:
        return self.folders.get(path)

    async def move_table(
        self, table_id: uuid.UUID, folder: SimpleNamespace | None
    ) -> None:
        if folder is not None and id(folder) in self.expired:
            raise RuntimeError("expired folder accessed after rollback")
        if table_id in self.failing_ids:
            raise TracecatValidationError("Table is managed")
        self.moves.append((table_id, folder))


def _patch_table_move_service(
    monkeypatch: pytest.MonkeyPatch, service: _TableMoveFolderService
) -> None:
    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return service.workspace_id, SimpleNamespace()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableFolderService,
        "with_session",
        lambda role: _AsyncContext(service),
    )


@pytest.mark.anyio
async def test_move_tables_dry_run_reports_invalid_and_missing_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table_id = uuid.uuid4()
    missing_id = uuid.uuid4()
    service = _TableMoveFolderService(uuid.uuid4(), {table_id: "iocs"})
    _patch_table_move_service(monkeypatch, service)

    result = _payload(
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id),
            table_ids=[str(table_id), "not-a-uuid", str(missing_id)],
            destination_path="/soc",
            dry_run=True,
        )
    )

    assert result["destination_path"] == "/soc/"
    assert result["requested_count"] == 3
    assert result["movable_count"] == 1
    assert result["movable_tables"] == [{"table_id": str(table_id), "name": "iocs"}]
    assert [error["table_id"] for error in result["errors"]] == [
        "not-a-uuid",
        str(missing_id),
    ]
    assert service.queries == 1
    assert service.moves == []


@pytest.mark.anyio
async def test_move_tables_dry_run_reports_managed_tables_as_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table_id = uuid.uuid4()
    managed_id = uuid.uuid4()
    service = _TableMoveFolderService(
        uuid.uuid4(), {table_id: "iocs", managed_id: "synced"}
    )
    service.managed_ids.add(managed_id)
    _patch_table_move_service(monkeypatch, service)

    result = _payload(
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id),
            table_ids=[str(managed_id), str(table_id)],
            dry_run=True,
        )
    )

    assert result["movable_tables"] == [{"table_id": str(table_id), "name": "iocs"}]
    assert result["errors"] == [
        {"table_id": str(managed_id), "error": mcp_server.LOCKED_MESSAGE}
    ]


@pytest.mark.anyio
async def test_move_tables_moves_to_root_and_continues_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved_id = uuid.uuid4()
    failing_id = uuid.uuid4()
    service = _TableMoveFolderService(
        uuid.uuid4(), {moved_id: "assets", failing_id: "managed"}
    )
    service.failing_ids.add(failing_id)
    _patch_table_move_service(monkeypatch, service)

    result = _payload(
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id),
            table_ids=[str(failing_id), str(moved_id)],
            destination_path="/",
        )
    )

    assert result["moved_count"] == 1
    assert result["moved_tables"] == [{"table_id": str(moved_id), "name": "assets"}]
    assert result["errors"] == [
        {"table_id": str(failing_id), "error": "Table is managed"}
    ]
    assert service.moves == [(moved_id, None)]


@pytest.mark.anyio
async def test_move_tables_reloads_destination_after_failed_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved_id = uuid.uuid4()
    failing_id = uuid.uuid4()
    service = _TableMoveFolderService(
        uuid.uuid4(), {moved_id: "assets", failing_id: "broken"}
    )
    service.failing_ids.add(failing_id)
    _patch_table_move_service(monkeypatch, service)

    result = _payload(
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id),
            table_ids=[str(failing_id), str(moved_id)],
            destination_path="/soc/",
        )
    )

    assert result["moved_tables"] == [{"table_id": str(moved_id), "name": "assets"}]
    assert [error["table_id"] for error in result["errors"]] == [str(failing_id)]
    assert service.moves == [(moved_id, service.folders["/soc/"])]


@pytest.mark.anyio
async def test_move_tables_rejects_missing_destination_and_empty_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _TableMoveFolderService(uuid.uuid4(), {})
    _patch_table_move_service(monkeypatch, service)

    with pytest.raises(ToolError, match="Folder /missing/ not found"):
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id),
            table_ids=[str(uuid.uuid4())],
            destination_path="/missing/",
        )
    with pytest.raises(ToolError, match="table_ids must not be empty"):
        await _tool(mcp_server.move_tables)(
            workspace_id=str(service.workspace_id), table_ids=[]
        )


@pytest.mark.anyio
async def test_table_folder_lifecycle_tools_resolve_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    folder = SimpleNamespace(id=uuid.uuid4(), path="/soc/", name="soc")
    parent = SimpleNamespace(id=uuid.uuid4(), path="/archive/", name="archive")
    calls: list[tuple[Any, ...]] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace()

    class _FolderService:
        async def get_folder_by_path(self, path: str) -> SimpleNamespace | None:
            return {"/soc/": folder, "/archive/": parent}.get(path)

        async def rename_folder(
            self, folder_id: uuid.UUID, new_name: str
        ) -> SimpleNamespace:
            calls.append(("rename", folder_id, new_name))
            return SimpleNamespace(id=folder_id, path=f"/{new_name}/")

        async def move_folder(
            self, folder_id: uuid.UUID, new_parent_id: uuid.UUID | None
        ) -> SimpleNamespace:
            calls.append(("move", folder_id, new_parent_id))
            return SimpleNamespace(id=folder_id, path="/archive/soc/")

        async def delete_folder(
            self, folder_id: uuid.UUID, recursive: bool = False
        ) -> None:
            calls.append(("delete", folder_id, recursive))

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    renamed = _payload(
        await _tool(mcp_server.rename_table_folder)(
            workspace_id=str(workspace_id), path="/soc", new_name="detections"
        )
    )
    assert renamed["path"] == "/detections/"

    moved = _payload(
        await _tool(mcp_server.move_table_folder)(
            workspace_id=str(workspace_id),
            path="/soc/",
            destination_parent_path="/archive/",
        )
    )
    assert moved["path"] == "/archive/soc/"

    deleted = _payload(
        await _tool(mcp_server.delete_table_folder)(
            workspace_id=str(workspace_id), path="/soc/", recursive=True
        )
    )
    assert deleted["recursive"] is True
    assert calls == [
        ("rename", folder.id, "detections"),
        ("move", folder.id, parent.id),
        ("delete", folder.id, True),
    ]

    with pytest.raises(ToolError, match="Folder /missing/ not found"):
        await _tool(mcp_server.rename_table_folder)(
            workspace_id=str(workspace_id), path="/missing/", new_name="x"
        )


@pytest.mark.anyio
async def test_create_agent_folder_without_parents_requires_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        async def get_folder_by_path(self, _path: str) -> None:
            return None

        async def create_folder(
            self, name: str, parent_path: str = "/", commit: bool = True
        ) -> None:
            _ = name, parent_path, commit
            raise TracecatValidationError("Parent path /soc/ not found")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    with pytest.raises(ToolError, match="Parent path /soc/ not found"):
        await _tool(mcp_server.create_agent_folder)(
            workspace_id=str(workspace_id),
            path="/soc/triage/",
            parents=False,
        )


@pytest.mark.anyio
async def test_move_workflows_dry_run_batches_lookup_and_reports_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    movable = mcp_server.WorkflowUUID.new_uuid4()
    locked = mcp_server.WorkflowUUID.new_uuid4()
    missing = mcp_server.WorkflowUUID.new_uuid4()
    lookups: list[set[mcp_server.WorkflowUUID]] = []

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _FolderService:
        async def get_folder_by_path(self, path: str) -> SimpleNamespace | None:
            return SimpleNamespace(id=uuid.uuid4(), path=path)

        async def get_workflow_titles(
            self, workflow_ids: set[mcp_server.WorkflowUUID]
        ) -> dict[mcp_server.WorkflowUUID, str]:
            lookups.append(set(workflow_ids))
            titles = {movable: "Triage", locked: "Synced"}
            return {wf_id: titles[wf_id] for wf_id in workflow_ids if wf_id in titles}

        async def get_managed_workflow_ids(
            self, workflow_ids: Any
        ) -> set[mcp_server.WorkflowUUID]:
            return {locked} & set(workflow_ids)

        async def move_workflow(self, *_args: Any) -> None:
            raise AssertionError("dry run must not move workflows")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    result = _payload(
        await _tool(mcp_server.move_workflows)(
            workspace_id=str(workspace_id),
            workflow_ids=[movable.short(), "not-an-id", missing.short(), str(locked)],
            destination_path="/soc",
            dry_run=True,
        )
    )

    assert lookups == [{movable, missing, locked}]
    assert len(result["movable_workflows"]) == 1
    assert result["movable_workflows"] == [
        {"workflow_id": str(uuid.UUID(int=movable.int)), "title": "Triage"}
    ]
    errors = [error["error"] for error in result["errors"]]
    assert len(errors) == 3
    assert errors[1:] == [
        f"Workflow {missing.short()} not found",
        mcp_server.LOCKED_MESSAGE,
    ]


@pytest.mark.anyio
async def test_move_agent_presets_dry_run_reports_invalid_and_missing_slugs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    destination_folder = SimpleNamespace(id=uuid.uuid4(), path="/soc/")
    preset_id = uuid.uuid4()
    locked_preset_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        session = SimpleNamespace(rollback=AsyncMock())

        async def get_folder_by_path(self, path: str) -> SimpleNamespace | None:
            return destination_folder if path == "/soc/" else None

        async def get_managed_preset_ids(self, preset_ids: Any) -> set[uuid.UUID]:
            return {locked_preset_id} & set(preset_ids)

    class _PresetService:
        async def get_preset_by_slug(self, slug: str) -> SimpleNamespace | None:
            if slug == "triage":
                return SimpleNamespace(id=preset_id, slug=slug, name="Triage")
            if slug == "locked":
                return SimpleNamespace(id=locked_preset_id, slug=slug, name="Locked")
            return None

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    result = _payload(
        await _tool(mcp_server.move_agent_presets)(
            workspace_id=str(workspace_id),
            preset_slugs=["triage", "", "missing", "locked"],
            destination_path="/soc/",
            dry_run=True,
        )
    )

    assert result["destination_path"] == "/soc/"
    assert result["requested_count"] == 4
    assert result["movable_count"] == 1
    assert result["movable_presets"] == [{"preset_slug": "triage", "name": "Triage"}]
    assert [error["preset_slug"] for error in result["errors"]] == [
        "",
        "missing",
        "locked",
    ]
    assert result["errors"][-1]["error"] == mcp_server.LOCKED_MESSAGE


@pytest.mark.anyio
async def test_move_agent_presets_to_root_moves_with_none_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    preset_id = uuid.uuid4()
    moved: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        session = SimpleNamespace(rollback=AsyncMock())

        async def move_preset(
            self, requested_preset_id: uuid.UUID, folder: Any | None = None
        ) -> None:
            moved["preset_id"] = requested_preset_id
            moved["folder"] = folder

        async def get_managed_preset_ids(self, _preset_ids: Any) -> set[uuid.UUID]:
            return set()

    class _PresetService:
        async def get_preset_by_slug(self, slug: str) -> SimpleNamespace | None:
            return SimpleNamespace(id=preset_id, slug=slug, name="Triage")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    result = _payload(
        await _tool(mcp_server.move_agent_presets)(
            workspace_id=str(workspace_id),
            preset_slugs=["triage"],
            destination_path="/",
        )
    )

    assert moved == {"preset_id": preset_id, "folder": None}
    assert result["moved_count"] == 1
    assert result["moved_presets"][0]["preset_slug"] == "triage"


@pytest.mark.anyio
async def test_move_agent_presets_rejects_missing_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        async def get_folder_by_path(self, _path: str) -> None:
            return None

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )

    with pytest.raises(ToolError, match="Folder /missing/ not found"):
        await _tool(mcp_server.move_agent_presets)(
            workspace_id=str(workspace_id),
            preset_slugs=["triage"],
            destination_path="/missing/",
        )


@pytest.mark.anyio
async def test_publish_skill_maps_scope_denied_to_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _SkillService:
        async def publish_skill(self, _skill_id: uuid.UUID) -> None:
            raise ScopeDeniedError(
                required_scopes=["table:update"], missing_scopes=["table:update"]
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    with pytest.raises(ToolError, match=r"^Missing required scope: table:update$"):
        await _tool(mcp_server.publish_skill)(
            workspace_id=str(workspace_id), skill_id=str(uuid.uuid4())
        )


@pytest.mark.anyio
async def test_list_skills_returns_summaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    folder_id = uuid.uuid4()
    version_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    captured: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _SkillService:
        async def list_skills(self, params):
            captured["params"] = params
            return CursorPaginatedResponse(
                items=[
                    SkillReadMinimal(
                        id=skill_id,
                        workspace_id=workspace_id,
                        name="triage-skill",
                        slug="triage-skill",
                        description="Triage alerts",
                        current_version_id=version_id,
                        folder_id=folder_id,
                        tags=[TagRead(id=tag_id, name="ops", ref="ops", color="#fff")],
                        created_at=now,
                        updated_at=now,
                    )
                ],
                next_cursor="next",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    payload = _payload(
        await _tool(mcp_server.list_skills)(
            workspace_id=str(workspace_id), limit=1, cursor="start"
        )
    )

    assert captured["params"].limit == 1
    assert captured["params"].cursor == "start"
    assert payload["next_cursor"] == "next"
    assert payload["has_more"] is True
    assert payload["has_previous"] is False
    assert set(payload["items"][0]) == {
        "id",
        "name",
        "slug",
        "description",
        "current_version_id",
        "folder_id",
        "tags",
        "created_at",
        "updated_at",
    }
    assert payload["items"][0]["id"] == str(skill_id)
    assert payload["items"][0]["current_version_id"] == str(version_id)
    assert payload["items"][0]["folder_id"] == str(folder_id)
    assert payload["items"][0]["tags"] == [
        {"id": str(tag_id), "name": "ops", "ref": "ops", "color": "#fff"}
    ]


@pytest.mark.anyio
async def test_publish_skill_returns_version_without_internal_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    version_id = uuid.uuid4()
    now = datetime(2026, 1, 1, tzinfo=UTC)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _SkillService:
        async def publish_skill(self, requested_skill_id: uuid.UUID):
            assert requested_skill_id == skill_id
            return SkillVersionRead(
                id=version_id,
                skill_id=skill_id,
                workspace_id=workspace_id,
                version=3,
                manifest_sha256="a" * 64,
                file_count=1,
                total_size_bytes=42,
                name="triage-skill",
                description="Triage alerts",
                created_at=now,
                updated_at=now,
                files=[
                    SkillFileEntry(
                        path="SKILL.md",
                        blob_id=uuid.uuid4(),
                        sha256="1" * 64,
                        size_bytes=42,
                        content_type="text/markdown; charset=utf-8",
                    )
                ],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    payload = _payload(
        await _tool(mcp_server.publish_skill)(
            workspace_id=str(workspace_id), skill_id=skill_id
        )
    )

    assert payload["id"] == str(version_id)
    assert payload["skill_id"] == str(skill_id)
    assert payload["version"] == 3
    assert payload["manifest_sha256"] == "a" * 64
    assert payload["file_count"] == 1
    assert payload["total_size_bytes"] == 42
    assert payload["name"] == "triage-skill"
    assert payload["description"] == "Triage alerts"
    assert payload["created_at"] == payload["updated_at"]
    assert "workspace_id" not in payload
    assert payload["files"] == [
        {
            "path": "SKILL.md",
            "sha256": "1" * 64,
            "size_bytes": 42,
            "content_type": "text/markdown; charset=utf-8",
        }
    ]


_SKILL_TOOL_ANNOTATIONS = {
    "list_skill_tree": mcp_server._READ_ONLY,
    "list_skills": mcp_server._READ_ONLY,
    "get_skill": mcp_server._READ_ONLY,
    "prepare_skill_download": mcp_server._READ_ONLY,
    "create_skill_folder": mcp_server._IDEMPOTENT,
    "rename_skill_folder": mcp_server._IDEMPOTENT,
    "move_skill_folder": mcp_server._IDEMPOTENT,
    "move_skills": mcp_server._IDEMPOTENT,
    "prepare_skill_upload": mcp_server._ADDITIVE,
    "publish_skill": mcp_server._ADDITIVE,
    "delete_skill_folder": mcp_server._DESTRUCTIVE,
    "complete_skill_upload": mcp_server._DESTRUCTIVE,
}


@pytest.mark.anyio
async def test_skill_tools_are_annotated_and_describe_parameters_in_schema() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    for name, expected in _SKILL_TOOL_ANNOTATIONS.items():
        tool = tools[name]
        assert tool.annotations == expected, name
        assert "Args:" not in (tool.description or ""), name

    properties = tools["get_skill"].parameters["properties"]
    assert "list_skills" in properties["skill_id"]["description"]
    assert "description" not in properties["workspace_id"]
    assert set(tools["move_skills"].parameters["properties"]) == {
        "workspace_id",
        "skill_slugs",
        "destination_path",
        "dry_run",
    }


@pytest.mark.anyio
async def test_move_skills_dry_run_resolves_slugs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    skill_id = uuid.uuid4()
    locked_skill_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _FolderService:
        async def get_folder_by_path(self, _path: str) -> SimpleNamespace:
            return SimpleNamespace(id=uuid.uuid4(), path="/soc/")

        async def get_managed_skill_ids(self, skill_ids: Any) -> set[uuid.UUID]:
            return {locked_skill_id} & set(skill_ids)

    class _SkillService:
        async def get_skill_by_identifier(self, slug: str) -> SimpleNamespace | None:
            if slug == "missing":
                return None
            if slug == "locked":
                return SimpleNamespace(id=locked_skill_id, slug=slug, name="Locked")
            return SimpleNamespace(id=skill_id, slug=slug, name="Triage")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillFolderService,
        "with_session",
        lambda role: _AsyncContext(_FolderService()),
    )
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = _payload(
        await _tool(mcp_server.move_skills)(
            workspace_id=str(workspace_id),
            skill_slugs=["triage", "missing", " ", "locked"],
            destination_path="/soc/",
            dry_run=True,
        )
    )

    assert result["requested_count"] == 4
    assert result["movable_count"] == 1
    assert result["movable_skills"][0]["skill_slug"] == "triage"
    assert [error["skill_slug"] for error in result["errors"]] == [
        "missing",
        " ",
        "locked",
    ]
    assert result["errors"][-1]["error"] == mcp_server.LOCKED_MESSAGE


def test_destructive_case_tools_removed():
    removed_tools = {
        "delete_case",
        "delete_case_task",
        "delete_case_field",
    }
    for tool_name in removed_tools:
        assert not hasattr(mcp_server, tool_name)


@pytest.mark.anyio
async def test_export_csv_remote_returns_download_metadata(monkeypatch):
    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace(
            workspace_id=uuid.uuid4(), scopes=frozenset({"table:read"})
        )

    table_id = uuid.uuid4()
    uploaded: dict[str, Any] = {}

    class _FakeColumn:
        def __init__(self, name):
            self.name = name

    fake_table = SimpleNamespace(
        id=table_id,
        name="remote_table",
        columns=[_FakeColumn("city")],
    )

    class _TablesService:
        async def get_table(self, _table_id):
            return fake_table

        async def iter_rows_csv(self, _table, *, include_header=True):
            if include_header:
                yield "city\r\n"
            yield "NYC\r\n"

    async def _upload_file(
        content: bytes, key: str, bucket: str, content_type: str | None = None
    ):
        uploaded["content"] = content
        uploaded["key"] = key
        uploaded["bucket"] = bucket
        uploaded["content_type"] = content_type

    async def _download_url(
        *,
        key: str,
        bucket: str,
        expiry: int | None = None,
        override_content_type: str | None = None,
    ):
        uploaded["download_args"] = {
            "key": key,
            "bucket": bucket,
            "expiry": expiry,
            "override_content_type": override_content_type,
        }
        return "https://example.test/table.csv"

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )
    monkeypatch.setattr(mcp_server.blob, "upload_file", _upload_file)
    monkeypatch.setattr(
        mcp_server.blob, "generate_presigned_download_url", _download_url
    )

    payload = _payload(
        await _tool(mcp_server.export_csv)(
            workspace_id=str(uuid.uuid4()),
            table_id=str(table_id),
            ctx=_fake_ctx(session_id="csv-session"),
        )
    )
    lines = uploaded["content"].decode("utf-8").strip().splitlines()
    assert payload["download_url"] == "https://example.test/table.csv"
    assert payload["transport"] == "streamable-http"
    assert uploaded["content_type"] == "text/csv"
    assert "/mcp/table-csv/csv-session/" in uploaded["key"]
    assert uploaded["key"].count("/mcp/table-csv/") == 1
    assert lines == ["city", "NYC"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "scope", "service_name"),
    [
        (
            "create_column_index",
            {"table_id": uuid.uuid4(), "column_id": uuid.uuid4()},
            "table:update",
            "TablesService",
        ),
        (
            "drop_column_index",
            {"table_id": uuid.uuid4(), "column_id": uuid.uuid4()},
            "table:update",
            "TablesService",
        ),
        (
            "update_case_comment",
            {
                "case_id": uuid.uuid4(),
                "comment_id": uuid.uuid4(),
                "content": "Updated",
            },
            "case:update",
            "CasesService",
        ),
    ],
)
async def test_column_index_and_comment_update_match_route_scopes(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
    scope: str,
    service_name: str,
) -> None:
    with_session = MagicMock()
    monkeypatch.setattr(
        mcp_server, service_name, SimpleNamespace(with_session=with_session)
    )
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id):
        return workspace_id, SimpleNamespace(scopes=VIEWER_SCOPES)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(ToolError, match=f"Missing required scope: .*{scope}"):
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(workspace_id), **arguments
        )
    with_session.assert_not_called()


@pytest.mark.anyio
async def test_export_csv_requires_table_read_scope(monkeypatch):
    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace(
            workspace_id=uuid.uuid4(), scopes=frozenset({"case:read"})
        )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(ToolError, match="Missing required scope: .*table:read"):
        await _tool(mcp_server.export_csv)(
            workspace_id=str(uuid.uuid4()),
            table_id=str(uuid.uuid4()),
            ctx=_fake_ctx(session_id="csv-session"),
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_export_csv_rejects_stdio_transport(monkeypatch):
    table_id = uuid.uuid4()

    class _FakeColumn:
        def __init__(self, name):
            self.name = name

    fake_table = SimpleNamespace(
        id=table_id,
        name="collision_table",
        columns=[_FakeColumn("city")],
    )

    class _TablesService:
        async def get_table(self, _table_id):
            return fake_table

        async def iter_rows_csv(self, _table, *, include_header=True):
            if include_header:
                yield "city\r\n"
            yield "NYC\r\n"

    monkeypatch.setattr(
        TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    with pytest.raises(
        ToolError, match="only supported for remote streamable-http MCP clients"
    ):
        await _tool(mcp_server.export_csv)(
            workspace_id=str(uuid.uuid4()),
            table_id=str(table_id),
            ctx=_fake_ctx(transport="stdio"),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("last_stream_id", "expected_start_id"),
    [
        ("1717426372766-0", "0-0"),
        (None, "0-0"),
    ],
)
async def test_run_agent_preset_uses_session_stream_cursor(
    monkeypatch: pytest.MonkeyPatch,
    last_stream_id: str | None,
    expected_start_id: str,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id, scopes=frozenset({"agent:execute"})
    )
    preset = SimpleNamespace(id=uuid.uuid4())
    version = SimpleNamespace(id=uuid.uuid4())
    session = SimpleNamespace(id=uuid.uuid4(), last_stream_id=last_stream_id)
    created_session_request: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, _preset_slug: str) -> SimpleNamespace:
            return preset

        async def resolve_agent_preset_version(
            self,
            *,
            slug: str,
        ) -> SimpleNamespace:
            assert slug == "triage"
            return version

    class _SessionService:
        async def create_session(self, create: Any) -> SimpleNamespace:
            created_session_request["value"] = create
            return session

        async def run_turn(
            self,
            _session_id: uuid.UUID,
            _request: Any,
            *,
            active_stream_id: uuid.UUID | None = None,
        ) -> None:
            captured["active_stream_id"] = active_stream_id
            return None

    captured: dict[str, Any] = {}

    async def _collect(
        session_id: uuid.UUID,
        workspace_id_arg: uuid.UUID,
        timeout: float,
        last_id: str,
        stream_id: uuid.UUID | None = None,
    ) -> str:
        captured["session_id"] = session_id
        captured["workspace_id"] = workspace_id_arg
        captured["timeout"] = timeout
        captured["last_id"] = last_id
        captured["stream_id"] = stream_id
        return "agent response"

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentSessionService,
        "with_session",
        lambda role: _AsyncContext(_SessionService()),
    )
    monkeypatch.setattr(mcp_server, "_collect_agent_response", _collect)

    result = await _tool(mcp_server.run_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="triage",
        prompt="check alerts",
    )

    assert result == "agent response"
    assert created_session_request["value"].agent_preset_id == preset.id
    assert created_session_request["value"].agent_preset_version_id == version.id
    assert captured["session_id"] == session.id
    assert captured["workspace_id"] == workspace_id
    assert captured["timeout"] == 120
    assert captured["last_id"] == expected_start_id
    # Producer (run_turn) and consumer (_collect) must share the minted id.
    assert captured["stream_id"] is not None
    assert captured["stream_id"] == captured["active_stream_id"]


@pytest.mark.anyio
async def test_run_agent_preset_requires_agent_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=VIEWER_SCOPES)
    create_session = AsyncMock()
    run_turn = AsyncMock()
    session_service = SimpleNamespace(
        create_session=create_session,
        run_turn=run_turn,
    )
    preset_with_session = MagicMock(return_value=_AsyncContext(SimpleNamespace()))
    session_with_session = MagicMock(return_value=_AsyncContext(session_service))
    monkeypatch.setattr(
        mcp_server,
        "_resolve_workspace_role",
        AsyncMock(return_value=(workspace_id, role)),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService, "with_session", preset_with_session
    )
    monkeypatch.setattr(
        mcp_server.AgentSessionService, "with_session", session_with_session
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:execute"):
        await _tool(mcp_server.run_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="triage",
            prompt="check alerts",
        )

    preset_with_session.assert_not_called()
    session_with_session.assert_not_called()
    create_session.assert_not_awaited()
    run_turn.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["create_agent_preset", "update_agent_preset"])
async def test_agent_preset_tools_expose_use_in_chat_only_on_request(
    tool_name: str,
) -> None:
    tool = next(
        tool for tool in await mcp_server.mcp.list_tools() if tool.name == tool_name
    )

    use_in_chat = tool.parameters["properties"]["use_in_chat"]
    assert "use_in_chat" not in tool.parameters.get("required", [])
    assert use_in_chat["default"] is None
    assert "explicitly asks" in use_in_chat["description"]


@pytest.mark.anyio
async def test_run_agent_preset_does_not_expose_preset_version() -> None:
    tool = next(
        tool
        for tool in await mcp_server.mcp.list_tools()
        if tool.name == "run_agent_preset"
    )

    assert "preset_version" not in tool.parameters["properties"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("list_agent_models", mcp_server._READ_ONLY),
        ("create_agent_preset", mcp_server._ADDITIVE),
        ("update_agent_preset", mcp_server._IDEMPOTENT),
        ("list_agent_tree", mcp_server._READ_ONLY),
        ("create_agent_folder", mcp_server._IDEMPOTENT),
        ("rename_agent_folder", mcp_server._IDEMPOTENT),
        ("move_agent_folder", mcp_server._IDEMPOTENT),
        ("delete_agent_folder", mcp_server._DESTRUCTIVE),
        ("move_agent_presets", mcp_server._IDEMPOTENT),
        ("list_agent_presets", mcp_server._READ_ONLY),
        ("get_agent_preset", mcp_server._READ_ONLY),
        ("list_agent_preset_approver_options", mcp_server._READ_ONLY),
        ("list_agent_preset_approvers", mcp_server._READ_ONLY),
        ("add_agent_preset_approvers", mcp_server._IDEMPOTENT),
        ("remove_agent_preset_approvers", mcp_server._DESTRUCTIVE),
        ("run_agent_preset", mcp_server._EXECUTES),
    ],
)
async def test_agent_tools_carry_annotations_and_field_descriptions(
    tool_name: str, expected: Any
) -> None:
    tool = next(
        tool for tool in await mcp_server.mcp.list_tools() if tool.name == tool_name
    )

    assert tool.annotations == expected
    # Parameter help lives in the input schema, not in the description.
    assert "Args:" not in (tool.description or "")


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["create_agent_preset", "update_agent_preset"])
async def test_agent_preset_write_tools_describe_nested_inputs(tool_name: str) -> None:
    tool = next(
        tool for tool in await mcp_server.mcp.list_tools() if tool.name == tool_name
    )

    props = tool.parameters["properties"]
    assert "skill_id" in props["skills"]["description"]
    assert "preset_version" in props["subagents"]["description"]
    assert "resource_id" in props["resource_bindings"]["description"]
    assert props["reasoning_effort"]["anyOf"][0]["enum"] == [
        level.value for level in ReasoningLevel
    ]
    assert "$defs" not in tool.parameters


@pytest.mark.anyio
async def test_create_agent_preset_rejects_bad_nested_inputs_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id, scopes=frozenset({"agent:create"})
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    def _no_service(role: Any) -> Any:
        raise AssertionError("the preset service must not be reached")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.AgentPresetService, "with_session", _no_service)

    create = _tool(mcp_server.create_agent_preset)
    # Unknown keys on a subagent ref are rejected.
    with pytest.raises(ToolError, match="tools"):
        await create(
            workspace_id=str(workspace_id),
            name="Parent",
            inherit_default_model=True,
            subagents=[{"preset": "child", "tools": ["core.http_request"]}],
        )
    with pytest.raises(ToolError, match="access"):
        await create(
            workspace_id=str(workspace_id),
            name="Parent",
            inherit_default_model=True,
            resource_bindings=[
                {"kind": "table", "resource_id": str(uuid.uuid4()), "access": "own"}
            ],
        )
    with pytest.raises(ToolError, match="skill_id"):
        await create(
            workspace_id=str(workspace_id),
            name="Parent",
            inherit_default_model=True,
            skills=[{"id": str(uuid.uuid4())}],
        )
    with pytest.raises(ToolError, match="output_type"):
        await create(
            workspace_id=str(workspace_id),
            name="Parent",
            inherit_default_model=True,
            output_type="tuple",
        )


@pytest.mark.anyio
async def test_list_mcp_integrations_and_oauth_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    current_user_id = uuid.uuid4()
    role = Role(
        type="user",
        user_id=current_user_id,
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        scopes=frozenset({"integration:read"}),
    )
    # An authorization_code integration connected by another workspace member.
    # Public MCP must report workspace-level status, not the caller's own row.
    other_user_integration = SimpleNamespace(
        provider_id="slack",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        user_id=uuid.uuid4(),
        status=IntegrationStatus.CONNECTED,
    )
    # The caller's own row is only configured; listed last to prove the most
    # progressed status wins deterministically regardless of ordering.
    oauth_integration = SimpleNamespace(
        provider_id="slack",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        user_id=current_user_id,
        status=IntegrationStatus.CONFIGURED,
    )
    mcp_integration_id = uuid.uuid4()
    mcp_integration = SimpleNamespace(
        id=mcp_integration_id,
        name="GitHub MCP",
        slug="github-mcp",
        description="GitHub tools",
        server_type="http",
        auth_type=MCPAuthType.NONE,
        oauth_integration_id=None,
        tunnel_id=None,
        timeout=30,
        encrypted_headers=b"encrypted",
    )
    custom_provider = SimpleNamespace(
        provider_id="custom-crm",
        name="Custom CRM",
        description="Internal CRM",
        grant_type=OAuthGrantType.CLIENT_CREDENTIALS,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    class _SlackProvider:
        id = "slack"
        grant_type = OAuthGrantType.AUTHORIZATION_CODE
        metadata = SimpleNamespace(
            name="Slack",
            description="Slack integration",
            enabled=True,
            requires_config=False,
        )

    class _IntegrationService:
        async def list_integrations(self):
            return [other_user_integration, oauth_integration]

        async def list_mcp_integrations(self):
            return [mcp_integration]

        async def list_custom_providers(self):
            return [custom_provider]

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "all_providers", lambda: [_SlackProvider])
    monkeypatch.setattr(
        mcp_server, "stored_header_names", lambda _encrypted: ["X-Api-Key"]
    )
    monkeypatch.setattr(
        mcp_server.IntegrationService,
        "with_session",
        lambda role: _AsyncContext(_IntegrationService()),
    )

    mcp_items = _payload(
        await _tool(mcp_server.list_mcp_integrations)(workspace_id=str(workspace_id))
    )
    assert len(mcp_items) == 1
    assert mcp_items[0]["id"] == str(mcp_integration_id)
    assert mcp_items[0]["slug"] == "github-mcp"
    assert mcp_items[0]["auth_type"] == MCPAuthType.NONE.value
    assert mcp_items[0]["timeout"] == 30
    # Header names are listed; values never leave the service.
    assert mcp_items[0]["custom_header_names"] == ["X-Api-Key"]

    mcp_filtered = _payload(
        await _tool(mcp_server.list_mcp_integrations)(
            workspace_id=str(workspace_id), search="nomatch"
        )
    )
    assert mcp_filtered == []

    oauth_items = _payload(
        await _tool(mcp_server.list_oauth_providers)(workspace_id=str(workspace_id))
    )
    assert [p["provider_id"] for p in oauth_items] == ["slack", "custom-crm"]
    assert oauth_items[0]["integration_status"] == "connected"
    assert oauth_items[1]["integration_status"] == "not_configured"
    assert oauth_items[0]["grant_type"] == "authorization_code"
    assert oauth_items[1]["grant_type"] == "client_credentials"

    oauth_configured = _payload(
        await _tool(mcp_server.list_oauth_providers)(
            workspace_id=str(workspace_id), configured_only=True
        )
    )
    assert [p["provider_id"] for p in oauth_configured] == ["slack"]

    oauth_searched = _payload(
        await _tool(mcp_server.list_oauth_providers)(
            workspace_id=str(workspace_id), search="crm"
        )
    )
    assert [p["provider_id"] for p in oauth_searched] == ["custom-crm"]


@pytest.mark.anyio
async def test_integration_listing_tools_require_integration_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        scopes=frozenset(),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(ToolError, match="Missing required scope: integration:read"):
        await _tool(mcp_server.list_mcp_integrations)(workspace_id=str(workspace_id))

    with pytest.raises(ToolError, match="Missing required scope: integration:read"):
        await _tool(mcp_server.list_oauth_providers)(workspace_id=str(workspace_id))


@pytest.mark.parametrize("reauth_first", [False, True])
@pytest.mark.parametrize(
    "other_status,expected_status",
    [
        (IntegrationStatus.NOT_CONFIGURED, IntegrationStatus.REAUTH_REQUIRED),
        (IntegrationStatus.CONFIGURED, IntegrationStatus.REAUTH_REQUIRED),
        (IntegrationStatus.CONNECTED, IntegrationStatus.CONNECTED),
    ],
)
@pytest.mark.anyio
async def test_integrations_inventory_ranks_status_deterministically(
    monkeypatch: pytest.MonkeyPatch,
    reauth_first: bool,
    other_status: IntegrationStatus,
    expected_status: IntegrationStatus,
) -> None:
    other = SimpleNamespace(
        provider_id="slack",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        status=other_status,
    )
    reauth_required = SimpleNamespace(
        provider_id="slack",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        status=IntegrationStatus.REAUTH_REQUIRED,
    )
    integrations = [reauth_required, other]
    if not reauth_first:
        integrations.reverse()

    class _SlackProvider:
        id = "slack"
        grant_type = OAuthGrantType.AUTHORIZATION_CODE
        metadata = SimpleNamespace(
            name="Slack",
            description="Slack integration",
            enabled=True,
            requires_config=False,
        )

    class _IntegrationService:
        async def list_integrations(self):
            return integrations

        async def list_mcp_integrations(self):
            return []

        async def list_custom_providers(self):
            return []

    monkeypatch.setattr(mcp_server, "all_providers", lambda: [_SlackProvider])
    monkeypatch.setattr(
        mcp_server.IntegrationService,
        "with_session",
        lambda role: _AsyncContext(_IntegrationService()),
    )

    oauth_providers = await mcp_server._list_oauth_providers(
        cast(Any, SimpleNamespace())
    )

    assert oauth_providers[0].integration_status == expected_status.value


def _sample_workspace_model(
    *,
    model_id: uuid.UUID | None = None,
    model_provider: str = "openai",
    model_name: str = "gpt-5.4",
    custom_provider_name: str | None = None,
    custom_provider_base_url: str | None = None,
    model_metadata: dict[str, Any] | None = None,
) -> WorkspaceAgentModelRead:
    return WorkspaceAgentModelRead(
        id=model_id or uuid.uuid4(),
        custom_provider_id=uuid.uuid4() if custom_provider_name else None,
        organization_id=None,
        model_provider=model_provider,
        model_name=model_name,
        model_metadata=model_metadata,
        custom_provider_name=custom_provider_name,
        custom_provider_base_url=custom_provider_base_url,
    )


@pytest.mark.anyio
async def test_list_agent_models_returns_workspace_models_and_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset({"agent:read"}))
    anthropic_id = uuid.uuid4()
    custom_id = uuid.uuid4()

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def list_workspace_models(
            self, requested_workspace_id: uuid.UUID
        ) -> WorkspaceAgentModelListResponse:
            assert requested_workspace_id == workspace_id
            return WorkspaceAgentModelListResponse(
                items=[
                    _sample_workspace_model(
                        model_id=anthropic_id,
                        model_provider="anthropic",
                        model_name="claude-sonnet-4-6",
                    ),
                    _sample_workspace_model(
                        model_id=custom_id,
                        model_provider="custom",
                        model_name="llama-3.3-70b",
                        custom_provider_name="Internal vLLM",
                        custom_provider_base_url="https://vllm.internal/v1",
                    ),
                ],
                default_catalog_id=anthropic_id,
                has_org_default=True,
                workspace_subset_disabled=False,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )

    payload = _payload(
        await _tool(mcp_server.list_agent_models)(workspace_id=str(workspace_id))
    )
    assert "default_catalog_id" not in payload
    assert payload["default_model"] == {
        "model_provider": "anthropic",
        "model_name": "claude-sonnet-4-6",
    }
    assert set(payload["items"][0]) == {
        "model_provider",
        "model_name",
        "is_default",
        "reasoning_levels",
        "default_reasoning_level",
        "context_window_warning",
        "lifecycle",
    }
    assert payload["has_org_default"] is True
    assert payload["workspace_subset_disabled"] is False
    assert [item["model_name"] for item in payload["items"]] == [
        "claude-sonnet-4-6",
        "llama-3.3-70b",
    ]
    assert payload["items"][0]["is_default"] is True
    assert payload["items"][1]["is_default"] is False
    assert "id" not in payload["items"][0]
    assert "model_metadata" not in payload["items"][0]


@pytest.mark.anyio
async def test_list_agent_models_filters_by_provider_and_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset({"agent:read"}))
    models = [
        _sample_workspace_model(
            model_provider="anthropic", model_name="claude-sonnet-4-6"
        ),
        _sample_workspace_model(model_provider="openai", model_name="gpt-5.4"),
        _sample_workspace_model(
            model_provider="custom",
            model_name="qwen-32b",
            custom_provider_name="Corp Gateway",
        ),
    ]

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def list_workspace_models(
            self, _workspace_id: uuid.UUID
        ) -> WorkspaceAgentModelListResponse:
            return WorkspaceAgentModelListResponse(items=models)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )

    by_provider = _payload(
        await _tool(mcp_server.list_agent_models)(
            workspace_id=str(workspace_id),
            provider="ANTHROPIC",
        )
    )
    assert [item["model_name"] for item in by_provider["items"]] == [
        "claude-sonnet-4-6"
    ]

    by_search = _payload(
        await _tool(mcp_server.list_agent_models)(
            workspace_id=str(workspace_id),
            search="qwen",
        )
    )
    assert [item["model_name"] for item in by_search["items"]] == ["qwen-32b"]


@pytest.mark.anyio
async def test_list_agent_models_propagates_scope_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset())

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def list_workspace_models(
            self, _workspace_id: uuid.UUID
        ) -> WorkspaceAgentModelListResponse:
            raise mcp_server.ScopeDeniedError(["agent:read"], ["agent:read"])

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:read"):
        await _tool(mcp_server.list_agent_models)(workspace_id=str(workspace_id))


@pytest.mark.anyio
async def test_removed_and_renamed_mcp_tools() -> None:
    tools = await mcp_server.mcp.list_tools()
    by_name = {tool.name: tool for tool in tools}
    tool_names = set(by_name)
    for expected in (
        "list_agent_models",
        "get_action",
        "list_mcp_integrations",
        "list_oauth_providers",
        "insert_table_rows",
        "update_table_rows",
        "search_cases",
        "list_case_comments",
    ):
        assert expected in tool_names

    for removed in (
        "get_agent_preset_authoring_context",
        "get_workflow_authoring_context",
        "get_action_context",
        "list_integrations",
        "list_cases",
        "list_case_comment_threads",
        "insert_table_row",
        "insert_rows",
        "update_table_row",
        "update_rows",
        "get_agent_catalog_model_match",
        "set_agent_catalog_model_match",
        "clear_agent_catalog_model_match",
    ):
        assert removed not in tool_names

    for preset_tool in ("create_agent_preset", "update_agent_preset"):
        props = by_name[preset_tool].parameters.get("properties", {})
        assert "enable_thinking" not in props
        assert "catalog_id" not in props


@pytest.mark.anyio
async def test_create_agent_preset_uses_default_model_and_passes_optional_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    created: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AgentManagementService:
        async def get_default_model_selection(self) -> SimpleNamespace:
            return SimpleNamespace(
                catalog_id=catalog_id,
                model_name="gpt-4o-mini",
                model_provider="openai",
            )

    class _AccessService:
        async def is_catalog_enabled(
            self, requested_catalog_id: uuid.UUID, *, workspace_id: uuid.UUID
        ) -> bool:
            assert requested_catalog_id == catalog_id
            return True

    class _PresetService(_PresetReadBuilder):
        async def create_preset(self, params: Any) -> SimpleNamespace:
            created["params"] = params
            now = datetime.now(UTC)
            return SimpleNamespace(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                name=params.name,
                slug=params.slug or "security-triage",
                description=params.description,
                instructions=params.instructions,
                model_name=params.model_name,
                model_provider=params.model_provider,
                catalog_id=params.catalog_id,
                base_url=params.base_url,
                output_type=params.output_type,
                actions=params.actions,
                namespaces=params.namespaces,
                tool_approvals=params.tool_approvals,
                mcp_integrations=params.mcp_integrations,
                retries=params.retries,
                reasoning_effort=params.reasoning_effort,
                enable_internet_access=params.enable_internet_access,
                current_version_id=None,
                created_at=now,
                updated_at=now,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentManagementService,
        "with_session",
        lambda role: _AsyncContext(_AgentManagementService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    result = await _tool(mcp_server.create_agent_preset)(
        workspace_id=str(workspace_id),
        name="Security triage",
        description="Investigate alerts",
        instructions="Summarize the incident.",
        output_type={"type": "object", "properties": {"summary": {"type": "string"}}},
        actions=["tools.slack.post_message"],
        namespaces=["tools.slack"],
        tool_approvals={"tools.slack.post_message": False},
        mcp_integration_ids=[str(uuid.uuid4())],
        retries=5,
        reasoning_effort=ReasoningLevel.OFF,
        enable_internet_access=True,
        use_in_chat=True,
    )

    payload = _payload(result)
    params = created["params"]
    assert params.use_in_chat is True
    assert params.model_name == "gpt-4o-mini"
    assert params.model_provider == "openai"
    assert params.catalog_id == catalog_id
    assert params.mcp_integrations is not None
    assert params.reasoning_effort == ReasoningLevel.OFF
    assert params.enable_internet_access is True
    assert params.output_type == {
        "type": "object",
        "properties": {"summary": {"type": "string"}},
    }
    assert set(payload) == {
        "id",
        "slug",
        "name",
        "current_version_id",
        "inherit_default_model",
        "model_provider",
        "model_name",
        "reasoning_effort",
        "context_window_warning",
    }
    assert payload["model_name"] == "gpt-4o-mini"
    assert payload["reasoning_effort"] == "off"


@pytest.mark.anyio
async def test_update_agent_preset_clears_set_explicit_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    captured: dict[str, Any] = {}
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Security triage",
        slug="security-triage",
        description=None,
        instructions="Original prompt",
        model_name="gpt-4o-mini",
        model_provider="openai",
        catalog_id=None,
        base_url=None,
        output_type={"type": "object"},
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        agents={},
        retries=3,
        reasoning_effort="low",
        enable_internet_access=False,
        current_version_id=None,
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            assert preset_slug == "security-triage"
            return preset

        async def update_preset(
            self, current_preset: Any, params: Any
        ) -> SimpleNamespace:
            assert current_preset is preset
            captured["params"] = params
            return SimpleNamespace(**{**preset.__dict__, "updated_at": now})

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    await _tool(mcp_server.update_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="security-triage",
        clear_output_type=True,
        clear_reasoning_effort=True,
    )

    params = captured["params"]
    assert {"output_type", "reasoning_effort"} <= params.model_fields_set
    assert params.output_type is None
    assert params.reasoning_effort is None


@pytest.mark.anyio
async def test_update_agent_preset_rejects_output_type_with_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(
        ToolError, match="Pass either output_type or clear_output_type, not both"
    ):
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
            output_type={"type": "object"},
            clear_output_type=True,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reasoning_effort", "high"),
    ],
)
async def test_update_agent_preset_rejects_a_level_with_clear(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(
        ToolError, match=f"Pass either {field} or clear_reasoning_effort, not both"
    ):
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
            clear_reasoning_effort=True,
            **{field: value},
        )


@pytest.mark.anyio
async def test_update_agent_preset_resolves_explicit_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Security triage",
        slug="security-triage",
        description=None,
        instructions="Original prompt",
        model_name="gpt-4o-mini",
        model_provider="openai",
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        retries=3,
        reasoning_effort="low",
        enable_internet_access=False,
        current_version_id=None,
        created_at=now,
        updated_at=now,
    )
    captured: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    async def _resolve_model(
        resolved_role: Any,
        *,
        model_name: str | None,
        model_provider: str | None,
    ) -> tuple[str, str, uuid.UUID | None]:
        assert resolved_role is role
        assert model_name == "gpt-5-mini"
        assert model_provider == "openai"
        return "gpt-5-mini", "openai", None

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            assert preset_slug == "security-triage"
            return preset

        async def update_preset(
            self, current_preset: Any, params: Any
        ) -> SimpleNamespace:
            assert current_preset is preset
            captured["params"] = params
            updated_fields = {
                **preset.__dict__,
                "model_name": params.model_name,
                "model_provider": params.model_provider,
                "updated_at": datetime.now(UTC),
            }
            return SimpleNamespace(**updated_fields)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_resolve_agent_preset_model", _resolve_model)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    result = await _tool(mcp_server.update_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="security-triage",
        model_name="gpt-5-mini",
        model_provider="openai",
        reasoning_effort=ReasoningLevel.HIGH,
    )

    payload = _payload(result)
    params = captured["params"]
    assert params.model_name == "gpt-5-mini"
    assert params.model_provider == "openai"
    assert params.reasoning_effort == ReasoningLevel.HIGH
    assert payload["model_name"] == "gpt-5-mini"
    assert payload["model_provider"] == "openai"


@pytest.mark.anyio
async def test_get_agent_preset_lists_channel_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset({"agent:read"}))
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Triage",
        slug="triage",
        model_name="gpt-5-mini",
        model_provider="openai",
        tool_approvals={"internal.slack.post_message": True},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    group = AgentPresetChannelToolGroup(
        provider="slack",
        title="Slack",
        label="as @Tracecat",
        tools=[
            AgentPresetChannelTool(
                name="internal.slack.post_message",
                title="Post message",
                description="Post a message.",
                requires_approval=False,
            )
        ],
        supersedes=["tools.slack"],
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            assert preset_slug == "triage"
            return preset

        async def list_channel_tools(
            self, preset_id: uuid.UUID
        ) -> AgentPresetChannelToolsRead:
            assert preset_id == preset.id
            return AgentPresetChannelToolsRead(groups=[group], failed_plugins=["p1"])

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    payload = _payload(
        await _tool(mcp_server.get_agent_preset)(
            workspace_id=str(workspace_id), preset_slug="triage"
        )
    )

    assert set(payload) == {
        "id",
        "slug",
        "name",
        "description",
        "use_in_chat",
        "folder_id",
        "current_version_id",
        "created_at",
        "updated_at",
        "instructions",
        "inherit_default_model",
        "model_provider",
        "model_name",
        "catalog_id",
        "base_url",
        "output_type",
        "actions",
        "namespaces",
        "tool_approvals",
        "tool_tunnels",
        "mcp_integration_ids",
        "retries",
        "reasoning_effort",
        "enable_internet_access",
        "skills",
        "subagents",
        "resource_bindings",
        "skill_resource_bindings",
        "tool_policy",
        "context_window_warning",
        "channel_tools",
        "channel_tools_failed_plugins",
    }
    assert payload["id"] == str(preset.id)
    assert payload["slug"] == "triage"
    assert payload["tool_approvals"] == {"internal.slack.post_message": True}
    assert payload["channel_tools"] == [group.model_dump(mode="json")]
    assert payload["channel_tools_failed_plugins"] == ["p1"]
    assert payload["skill_resource_bindings"] == []
    assert payload["context_window_warning"] is None


@pytest.mark.anyio
async def test_get_agent_preset_returns_values_update_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read", "agent:update"}),
    )
    skill_id = uuid.uuid4()
    skill_version_id = uuid.uuid4()
    child_id = uuid.uuid4()
    child_version_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    table_id = uuid.uuid4()
    captured: dict[str, Any] = {}
    integration_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Parent",
        slug="parent",
        model_name="gpt-5-mini",
        model_provider="openai",
        catalog_id=catalog_id,
        mcp_integrations=[integration_id],
        reasoning_effort="high",
        agents={
            "subagents": [
                {
                    "preset": "child",
                    "preset_id": str(child_id),
                    "preset_version_id": str(child_version_id),
                    "preset_version": 2,
                    "name": "helper",
                    "max_turns": 4,
                }
            ]
        },
        skills=[
            {
                "skill_id": str(skill_id),
                "skill_version_id": str(skill_version_id),
                "skill_name": "triage",
                "skill_version": 3,
            }
        ],
        resource_bindings=[
            {
                "kind": "table",
                "resource_id": str(table_id),
                "access": "read",
                "name": "assets",
                "tools": [
                    {
                        "name": "table_assets_search",
                        "operation": "search",
                        "access": "read",
                        "action": "core.table.search_rows",
                        "requires_approval": False,
                        "rule_names": ["table_assets_search"],
                    }
                ],
            }
        ],
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, _slug: str) -> SimpleNamespace:
            return preset

        async def update_preset(self, _preset: Any, params: Any) -> SimpleNamespace:
            captured["params"] = params
            return preset

        async def list_channel_tools(
            self, _preset_id: uuid.UUID
        ) -> AgentPresetChannelToolsRead:
            return AgentPresetChannelToolsRead()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    payload = _payload(
        await _tool(mcp_server.get_agent_preset)(
            workspace_id=str(workspace_id), preset_slug="parent"
        )
    )

    assert payload["mcp_integration_ids"] == [integration_id]
    assert payload["reasoning_effort"] == "high"
    assert payload["subagents"] == [
        {
            "preset": "child",
            "preset_version": 2,
            "name": "helper",
            "description": None,
            "max_turns": 4,
            "preset_id": str(child_id),
            "preset_version_id": str(child_version_id),
        }
    ]
    assert payload["skills"] == [
        {
            "skill_id": str(skill_id),
            "skill_version_id": str(skill_version_id),
            "skill_name": "triage",
            "skill_version": 3,
        }
    ]
    assert payload["catalog_id"] == str(catalog_id)
    assert payload["resource_bindings"][0]["name"] == "assets"
    assert payload["resource_bindings"][0]["tools"][0]["name"] == "table_assets_search"
    assert payload["tool_policy"]["has_approvals"] is False
    # Echoes and internal IDs stay out of the MCP result.
    for dropped in ("workspace_id", "agents", "enable_thinking"):
        assert dropped not in payload
    # The read values are accepted as-is by the write tool.
    await _tool(mcp_server.update_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="parent",
        skills=payload["skills"],
        subagents=payload["subagents"],
        resource_bindings=payload["resource_bindings"],
    )
    params = captured["params"]
    assert [skill.skill_id for skill in params.skills] == [skill_id]
    assert params.agents.subagents == [
        AttachedSubagentRef(
            preset="child", preset_version=2, name="helper", max_turns=4
        )
    ]
    assert params.resource_bindings == [
        ResourceBinding(
            kind=ResourceKind.TABLE,
            resource_id=table_id,
            access=ResourceAccess.READ,
        )
    ]


@pytest.mark.anyio
async def test_mcp_preset_tools_return_context_window_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent.catalog.types import ModelContextWindowWarning

    workspace_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read", "agent:create", "agent:update"}),
    )
    warning = ModelContextWindowWarning(
        max_input_tokens=32_768,
        recommended_min_tokens=64_000,
        message=(
            "Model small-32k has a 32,768-token context window, "
            "below the recommended 64,000-token minimum for agents."
        ),
    )
    now = datetime.now(UTC)
    stored_preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Small Window Agent",
        slug="small-window-agent",
        model_name="small-32k",
        model_provider="openai",
        catalog_id=catalog_id,
        context_window_warning=warning,
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def get_workspace_models(
            self, _workspace_id: uuid.UUID
        ) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    id=catalog_id,
                    custom_provider_id=None,
                    model_name="small-32k",
                    model_provider="openai",
                )
            ]

    class _PresetService(_PresetReadBuilder):
        async def create_preset(self, _params: Any) -> SimpleNamespace:
            return stored_preset

        async def get_preset_by_slug(self, _slug: str) -> SimpleNamespace:
            return stored_preset

        async def update_preset(self, _preset: Any, _params: Any) -> SimpleNamespace:
            return stored_preset

        async def list_channel_tools(
            self, _preset_id: uuid.UUID
        ) -> AgentPresetChannelToolsRead:
            return AgentPresetChannelToolsRead()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    expected = warning.model_dump(mode="json")
    created = _payload(
        await _tool(mcp_server.create_agent_preset)(
            workspace_id=str(workspace_id),
            name="Small Window Agent",
            model_name="small-32k",
            model_provider="openai",
        )
    )
    updated = _payload(
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="small-window-agent",
            description="Updated",
        )
    )
    fetched = _payload(
        await _tool(mcp_server.get_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="small-window-agent",
        )
    )
    assert created["context_window_warning"] == warning.message
    assert updated["context_window_warning"] == warning.message
    assert fetched["context_window_warning"] == expected


@pytest.mark.anyio
async def test_get_agent_preset_requires_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(
            workspace_id=workspace_id, scopes=frozenset()
        )

    service = MagicMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(service),
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:read"):
        await _tool(mcp_server.get_agent_preset)(
            workspace_id=str(workspace_id), preset_slug="triage"
        )
    assert not service.mock_calls


@pytest.mark.anyio
async def test_update_agent_preset_requires_existing_slug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService:
        async def get_preset_by_slug(self, preset_slug: str) -> None:
            assert preset_slug == "missing-preset"
            return None

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    with pytest.raises(ToolError, match="Agent preset 'missing-preset' not found"):
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="missing-preset",
            instructions="Updated prompt",
        )


_APPROVER_SCOPES = frozenset({"agent:read", "agent:update", "workspace:member:read"})


def _patch_approver_services(
    monkeypatch: pytest.MonkeyPatch,
    workspace_id: uuid.UUID,
    approver_service: Any,
    *,
    scopes: frozenset[str] = _APPROVER_SCOPES,
) -> uuid.UUID:
    preset_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=scopes)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService:
        session = object()

        async def get_preset_by_slug(self, preset_slug: str) -> Any:
            return SimpleNamespace(id=preset_id) if preset_slug == "triage" else None

    approver_service_class = MagicMock(return_value=approver_service)
    approver_service_class.with_session.return_value = _AsyncContext(approver_service)
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )
    monkeypatch.setattr(
        mcp_server, "AgentPresetApproverService", approver_service_class
    )
    return preset_id


@pytest.mark.anyio
async def test_agent_preset_approver_tools_call_the_approver_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    user = AgentPresetApproverRead(kind="user", id=uuid.uuid4(), name="Ana")
    ref = AgentPresetApproverRef(kind="user", id=user.id)
    service = SimpleNamespace(
        list_options=AsyncMock(
            return_value=CursorPaginatedResponse(items=[user], next_cursor="next")
        ),
        list_approvers=AsyncMock(
            return_value=CursorPaginatedResponse(items=[user], next_cursor="more")
        ),
        add_approvers=AsyncMock(return_value=[user]),
        remove_approvers=AsyncMock(return_value=None),
    )
    preset_id = _patch_approver_services(monkeypatch, workspace_id, service)

    options = await _tool(mcp_server.list_agent_preset_approver_options)(
        workspace_id=str(workspace_id)
    )
    listed = await _tool(mcp_server.list_agent_preset_approvers)(
        workspace_id=str(workspace_id), preset_slug="triage", limit=5, cursor="c1"
    )
    added = await _tool(mcp_server.add_agent_preset_approvers)(
        workspace_id=str(workspace_id), preset_slug="triage", approvers=[ref]
    )
    removed = await _tool(mcp_server.remove_agent_preset_approvers)(
        workspace_id=str(workspace_id), preset_slug="triage", approvers=[ref]
    )

    assert options.items == [user] and options.next_cursor == "next"
    assert listed.items == [user] and listed.next_cursor == "more"
    assert added == [user] and "no longer listed" in removed
    service.list_approvers.assert_awaited_once_with(
        preset_id, PageParams(limit=5, cursor="c1")
    )
    service.add_approvers.assert_awaited_once_with(preset_id, [ref])
    service.remove_approvers.assert_awaited_once_with(preset_id, [ref])


_APPROVER_TOOL_CALLS: list[tuple[str, dict[str, Any], str]] = [
    ("list_agent_preset_approver_options", {}, "agent:update"),
    ("list_agent_preset_approvers", {"preset_slug": "triage"}, "agent:read"),
    (
        "add_agent_preset_approvers",
        {"preset_slug": "triage", "approvers": []},
        "agent:update",
    ),
    (
        "remove_agent_preset_approvers",
        {"preset_slug": "triage", "approvers": []},
        "agent:update",
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("tool_name", "kwargs", "scope"), _APPROVER_TOOL_CALLS)
async def test_agent_preset_approver_tools_require_the_route_scopes(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    kwargs: dict[str, Any],
    scope: str,
) -> None:
    workspace_id = uuid.uuid4()
    service = MagicMock()
    _patch_approver_services(monkeypatch, workspace_id, service, scopes=frozenset())

    with pytest.raises(ToolError, match=f"Missing required scope: .*{scope}"):
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(workspace_id), **kwargs
        )
    assert not service.mock_calls


@pytest.mark.anyio
async def test_approver_options_tool_refuses_read_only_viewers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    service = MagicMock()
    _patch_approver_services(
        monkeypatch,
        workspace_id,
        service,
        scopes=frozenset({"agent:read", "workspace:member:read"}),
    )

    with pytest.raises(ToolError, match="Missing required scope: .*agent:update"):
        await _tool(mcp_server.list_agent_preset_approver_options)(
            workspace_id=str(workspace_id)
        )
    assert not service.mock_calls


@pytest.mark.anyio
async def test_agent_preset_approver_tools_need_rbac_addons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    refused = AsyncMock(side_effect=EntitlementRequired("rbac_addons"))
    service = SimpleNamespace(
        list_options=refused,
        list_approvers=refused,
        add_approvers=refused,
        remove_approvers=refused,
    )
    _patch_approver_services(monkeypatch, workspace_id, service)

    for tool_name, kwargs, _ in _APPROVER_TOOL_CALLS:
        with pytest.raises(ToolError, match="RBAC add-ons entitlement"):
            await _tool(getattr(mcp_server, tool_name))(
                workspace_id=str(workspace_id), **kwargs
            )


@pytest.mark.anyio
async def test_add_agent_preset_approvers_validates_like_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    service = SimpleNamespace(
        add_approvers=AsyncMock(
            side_effect=TracecatValidationError(
                "Approvers must be members, groups, or roles of this workspace"
            )
        )
    )
    _patch_approver_services(monkeypatch, workspace_id, service)
    ref = AgentPresetApproverRef(kind="group", id=uuid.uuid4())

    with pytest.raises(ToolError, match="Agent preset 'missing' not found"):
        await _tool(mcp_server.add_agent_preset_approvers)(
            workspace_id=str(workspace_id), preset_slug="missing", approvers=[ref]
        )
    with pytest.raises(ToolError, match="roles of this workspace"):
        await _tool(mcp_server.add_agent_preset_approvers)(
            workspace_id=str(workspace_id), preset_slug="triage", approvers=[ref]
        )


@pytest.mark.anyio
async def test_create_agent_preset_requires_default_model_when_model_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AgentManagementService:
        async def get_default_model_selection(self) -> None:
            return None

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentManagementService,
        "with_session",
        lambda role: _AsyncContext(_AgentManagementService()),
    )

    with pytest.raises(ToolError, match="No default model is enabled"):
        await _tool(mcp_server.create_agent_preset)(
            workspace_id=str(workspace_id),
            name="Security triage",
        )


@pytest.mark.anyio
async def test_create_agent_preset_rejects_unenabled_explicit_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def get_workspace_models(
            self, _workspace_id: uuid.UUID
        ) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    id=uuid.uuid4(),
                    custom_provider_id=None,
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                )
            ]

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )

    with pytest.raises(ToolError, match="not enabled for this workspace"):
        await _tool(mcp_server.create_agent_preset)(
            workspace_id=str(workspace_id),
            name="Security triage",
            model_name="gpt-4o-mini",
            model_provider="opneai",
        )


@pytest.mark.anyio
async def test_create_agent_preset_resolves_catalog_id_for_custom_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    custom_provider_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    created: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _AccessService:
        async def get_workspace_models(
            self, requested_workspace_id: uuid.UUID
        ) -> list[SimpleNamespace]:
            assert requested_workspace_id == workspace_id
            return [
                SimpleNamespace(
                    id=catalog_id,
                    custom_provider_id=custom_provider_id,
                    model_name="customer-alias",
                    model_provider="custom-model-provider",
                )
            ]

    class _PresetService(_PresetReadBuilder):
        async def create_preset(self, params: Any) -> SimpleNamespace:
            created["params"] = params
            now = datetime.now(UTC)
            return SimpleNamespace(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                name=params.name,
                slug=params.slug or "security-triage",
                description=params.description,
                instructions=params.instructions,
                model_name=params.model_name,
                model_provider=params.model_provider,
                catalog_id=params.catalog_id,
                base_url=params.base_url,
                output_type=params.output_type,
                actions=params.actions,
                namespaces=params.namespaces,
                tool_approvals=params.tool_approvals,
                mcp_integrations=params.mcp_integrations,
                retries=params.retries,
                reasoning_effort=params.reasoning_effort,
                enable_internet_access=params.enable_internet_access,
                current_version_id=None,
                created_at=now,
                updated_at=now,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentModelAccessService,
        "with_session",
        lambda role: _AsyncContext(_AccessService()),
    )
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    result = await _tool(mcp_server.create_agent_preset)(
        workspace_id=str(workspace_id),
        name="Security triage",
        model_name="customer-alias",
        model_provider="custom-model-provider",
    )

    payload = _payload(result)
    params = created["params"]
    assert params.model_name == "customer-alias"
    assert params.model_provider == "custom-model-provider"
    assert params.catalog_id == catalog_id
    assert payload["model_provider"] == "custom-model-provider"


@pytest.mark.anyio
async def test_update_agent_preset_can_clear_skill_bindings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    captured: dict[str, Any] = {}
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Security triage",
        slug="security-triage",
        description=None,
        instructions="Original prompt",
        model_name="gpt-4o-mini",
        model_provider="openai",
        catalog_id=None,
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        agents={},
        retries=3,
        reasoning_effort="low",
        enable_internet_access=False,
        current_version_id=None,
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            assert preset_slug == "security-triage"
            return preset

        async def update_preset(
            self, current_preset: Any, params: Any
        ) -> SimpleNamespace:
            assert current_preset is preset
            captured["params"] = params
            return SimpleNamespace(**{**preset.__dict__, "updated_at": now})

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    await _tool(mcp_server.update_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="security-triage",
        skills=[],
    )

    assert captured["params"].skills == []


@pytest.mark.anyio
async def test_get_skill_returns_mutable_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    case_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read"}),
    )
    files = [
        SkillFileEntry(
            path="SKILL.md",
            blob_id=uuid.uuid4(),
            sha256="1" * 64,
            size_bytes=42,
            content_type="text/markdown; charset=utf-8",
        ),
        SkillFileEntry(
            path="scripts/helper.py",
            blob_id=uuid.uuid4(),
            sha256="2" * 64,
            size_bytes=84,
            content_type="text/x-python; charset=utf-8",
        ),
    ]

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def get_draft(self, requested_skill_id):
            assert requested_skill_id == skill_id
            return SkillDraftRead(
                skill_id=skill_id,
                skill_name="triage-skill",
                draft_revision=7,
                name="triage-skill",
                description="Triage alerts",
                files=files,
                resources=SkillResources(
                    tables=[SkillTableResource(name="alerts")],
                    cases=[SkillCaseResource(id=case_id, access=ResourceAccess.WRITE)],
                ),
                is_publishable=True,
                validation_errors=[],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.get_skill)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
    )

    payload = _payload(result)
    assert payload["skill_id"] == str(skill_id)
    assert payload["draft_revision"] == 7
    assert payload["resources"] == {
        "tables": [{"name": "alerts", "access": "read"}],
        "cases": [{"id": str(case_id), "access": "write"}],
    }
    assert payload["is_publishable"] is True
    assert payload["validation_errors"] == []
    assert [file["path"] for file in payload["files"]] == [
        "SKILL.md",
        "scripts/helper.py",
    ]
    assert [file["sha256"] for file in payload["files"]] == ["1" * 64, "2" * 64]
    assert [file["size_bytes"] for file in payload["files"]] == [42, 84]
    assert all("blob_id" not in file for file in payload["files"])


@pytest.mark.anyio
async def test_get_skill_with_path_returns_inline_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    expected_skill_id = skill_id
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read"}),
    )
    text_content = "---\nname: triage-skill\n---\n"

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def get_draft_file(self, *, skill_id, path, url_expiry_seconds):
            assert skill_id == expected_skill_id
            assert path == "SKILL.md"
            assert (
                url_expiry_seconds
                == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
            )
            return SkillDraftFileRead(
                kind="inline",
                path=path,
                content_type="text/markdown; charset=utf-8",
                size_bytes=len(text_content.encode()),
                sha256="3" * 64,
                text_content=text_content,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.get_skill)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
        path="SKILL.md",
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    assert payload["kind"] == "inline"
    assert payload["path"] == "SKILL.md"
    assert payload["sha256"] == "3" * 64
    assert payload["text_content"] == text_content
    assert payload["download_url"] is None


@pytest.mark.anyio
async def test_get_skill_with_path_returns_presigned_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    expected_skill_id = skill_id
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read"}),
    )
    download_url = "https://downloads.example/helper.py?signature=secret"

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def get_draft_file(self, *, skill_id, path, url_expiry_seconds):
            assert skill_id == expected_skill_id
            assert path == "scripts/helper.py"
            assert (
                url_expiry_seconds
                == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
            )
            return SkillDraftFileRead(
                kind="download",
                path=path,
                content_type="application/octet-stream",
                size_bytes=1_000_000,
                sha256="4" * 64,
                download_url=download_url,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.get_skill)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
        path="scripts/helper.py",
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    assert payload["kind"] == "download"
    assert payload["download_url"] == download_url
    assert payload["text_content"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "extra_kwargs"),
    [
        ("get_skill", {"path": "SKILL.md"}),
        ("prepare_skill_download", {}),
    ],
)
async def test_skill_file_tools_reject_stdio_transport(
    tool_name: str, extra_kwargs: dict[str, Any]
) -> None:
    with pytest.raises(
        ToolError, match="only supported for remote streamable-http MCP clients"
    ):
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(uuid.uuid4()),
            skill_id=uuid.uuid4(),
            ctx=_fake_ctx(transport="stdio"),
            **extra_kwargs,
        )


@pytest.mark.anyio
@pytest.mark.parametrize("path", [None, "SKILL.md"])
async def test_get_skill_requires_agent_read_scope(
    monkeypatch: pytest.MonkeyPatch,
    path: str | None,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset())

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not be opened without agent:read")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:read"):
        await _tool(mcp_server.get_skill)(
            workspace_id=str(workspace_id),
            skill_id=uuid.uuid4(),
            path=path,
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_prepare_skill_download_returns_complete_presigned_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:read"}),
    )
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    expected_skill_id = skill_id
    files = [
        SkillDownloadPreparedFile(
            path="SKILL.md",
            sha256="5" * 64,
            size_bytes=42,
            content_type="text/markdown; charset=utf-8",
            download_url="https://downloads.example/SKILL.md?signature=one",
            expires_at=expires_at,
        ),
        SkillDownloadPreparedFile(
            path="scripts/helper.py",
            sha256="6" * 64,
            size_bytes=84,
            content_type="text/x-python; charset=utf-8",
            download_url="https://downloads.example/helper.py?signature=two",
            expires_at=expires_at,
        ),
    ]

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def prepare_draft_download(self, *, skill_id, url_expiry_seconds):
            assert skill_id == expected_skill_id
            assert (
                url_expiry_seconds
                == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
            )
            return SkillDownloadPreparedResponse(
                workspace_id=workspace_id,
                skill_id=skill_id,
                skill_name="triage-skill",
                draft_revision=7,
                files=files,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.prepare_skill_download)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    assert payload["skill_id"] == str(skill_id)
    assert payload["skill_name"] == "triage-skill"
    assert payload["draft_revision"] == 7
    assert [file["download_url"] for file in payload["files"]] == [
        "https://downloads.example/SKILL.md?signature=one",
        "https://downloads.example/helper.py?signature=two",
    ]
    assert [file["sha256"] for file in payload["files"]] == ["5" * 64, "6" * 64]


@pytest.mark.anyio
async def test_prepare_skill_download_requires_agent_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset())

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not be opened without agent:read")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:read"):
        await _tool(mcp_server.prepare_skill_download)(
            workspace_id=str(workspace_id),
            skill_id=uuid.uuid4(),
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_prepare_skill_upload_creates_skill_and_presigned_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:create", "agent:update"}),
    )
    now = datetime.now(UTC)
    upload_ids = [uuid.uuid4(), uuid.uuid4()]
    captured: dict[str, Any] = {"uploads": []}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def prepare_new_skill_draft_uploads(
            self,
            *,
            skill_params,
            params,
            url_expiry_seconds,
        ):
            captured["create"] = skill_params
            captured["uploads"] = list(params)
            assert (
                url_expiry_seconds
                == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
            )
            return SkillUploadSessionBatchRead(
                skill_id=skill_id,
                draft_revision=4,
                created=True,
                uploads=[
                    SkillUploadSessionRead(
                        upload_id=upload_ids[index],
                        upload_url=(
                            f"https://uploads.example/{index}?signature=secret"
                        ),
                        headers={
                            "Content-Type": upload.content_type,
                            "Content-Length": str(upload.size_bytes),
                        },
                        expires_at=now + timedelta(minutes=5),
                        bucket="skills",
                        key=f"staged/{index}",
                    )
                    for index, upload in enumerate(params)
                ],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.prepare_skill_upload)(
        workspace_id=str(workspace_id),
        name="triage-skill",
        description="Triage alerts",
        files=[
            mcp_server.SkillUploadFileMetadata(
                path="SKILL.md",
                sha256="A" * 64,
                size_bytes=42,
                content_type="text/markdown; charset=utf-8",
            ),
            mcp_server.SkillUploadFileMetadata(
                path="scripts/__init__.py",
                sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                size_bytes=0,
                content_type="text/x-python; charset=utf-8",
            ),
        ],
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    assert captured["create"].name == "triage-skill"
    assert captured["uploads"][1].size_bytes == 0
    assert "workspace_id" not in payload
    assert payload["skill_id"] == str(skill_id)
    assert payload["base_revision"] == 4
    assert payload["created"] is True
    assert payload["files"][0]["sha256"] == "a" * 64
    assert payload["files"][0]["upload_id"] == str(upload_ids[0])
    assert payload["files"][0]["upload_url"].startswith("https://uploads.example/")
    assert "bucket" not in payload["files"][0]
    assert "key" not in payload["files"][0]


@pytest.mark.anyio
async def test_prepare_skill_upload_reuses_existing_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    upload_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:update"}),
    )
    now = datetime.now(UTC)
    captured: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def prepare_draft_uploads(
            self,
            *,
            skill_id,
            params,
            url_expiry_seconds,
        ):
            captured["skill_id"] = skill_id
            captured["params"] = list(params)
            assert (
                url_expiry_seconds
                == mcp_server.TRACECAT_MCP__FILE_TRANSFER_URL_EXPIRY_SECONDS
            )
            return SkillUploadSessionBatchRead(
                skill_id=skill_id,
                draft_revision=6,
                created=False,
                uploads=[
                    SkillUploadSessionRead(
                        upload_id=upload_id,
                        upload_url=("https://uploads.example/skill?signature=secret"),
                        headers={
                            "Content-Type": params[0].content_type,
                            "Content-Length": str(params[0].size_bytes),
                        },
                        expires_at=now + timedelta(minutes=5),
                        bucket="skills",
                        key="staged/skill",
                    )
                ],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.prepare_skill_upload)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
        files=[
            mcp_server.SkillUploadFileMetadata(
                path="SKILL.md",
                sha256="a" * 64,
                size_bytes=42,
                content_type="text/markdown; charset=utf-8",
            )
        ],
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    assert captured["skill_id"] == skill_id
    assert payload["skill_id"] == str(skill_id)
    assert payload["base_revision"] == 6
    assert payload["created"] is False


@pytest.mark.anyio
async def test_prepare_skill_upload_checks_update_scope_before_creating_skill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:create"}),
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not be opened before all scopes are checked")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:update"):
        await _tool(mcp_server.prepare_skill_upload)(
            workspace_id=str(workspace_id),
            name="triage-skill",
            files=[
                mcp_server.SkillUploadFileMetadata(
                    path="SKILL.md",
                    sha256="a" * 64,
                    size_bytes=42,
                    content_type="text/markdown; charset=utf-8",
                )
            ],
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "paths",
    [
        ["SKILL.md", "references", "references/example.md"],
        ["SKILL.md", "references/example.md", "references"],
    ],
)
async def test_prepare_skill_upload_rejects_path_prefix_collisions_before_service(
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
) -> None:
    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not open for a path prefix collision")

    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    files = [
        mcp_server.SkillUploadFileMetadata(
            path=path,
            sha256="a" * 64,
            size_bytes=1,
            content_type="text/plain",
        )
        for path in paths
    ]
    with pytest.raises(ToolError, match="conflicts with file path 'references'"):
        await _tool(mcp_server.prepare_skill_upload)(
            workspace_id=str(uuid.uuid4()),
            name="triage-skill",
            files=files,
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_prepare_skill_upload_rejects_oversized_manifest_before_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_server.config,
        "TRACECAT__MAX_SKILL_MANIFEST_SIZE_BYTES",
        1,
    )

    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not open for an oversized manifest")

    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    with pytest.raises(ToolError, match="Root SKILL.md exceeds the size limit"):
        await _tool(mcp_server.prepare_skill_upload)(
            workspace_id=str(uuid.uuid4()),
            name="triage-skill",
            files=[
                mcp_server.SkillUploadFileMetadata(
                    path="SKILL.md",
                    sha256="a" * 64,
                    size_bytes=2,
                    content_type="text/markdown; charset=utf-8",
                )
            ],
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_complete_skill_upload_replaces_the_entire_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:update"}),
    )
    skill_md_upload_id = uuid.uuid4()
    helper_upload_id = uuid.uuid4()
    existing_files = [
        SkillFileEntry(
            path="SKILL.md",
            blob_id=uuid.uuid4(),
            sha256="1" * 64,
            size_bytes=10,
            content_type="text/markdown; charset=utf-8",
        ),
        SkillFileEntry(
            path="references/obsolete.md",
            blob_id=uuid.uuid4(),
            sha256="2" * 64,
            size_bytes=20,
            content_type="text/markdown; charset=utf-8",
        ),
    ]
    captured: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def get_draft(self, requested_skill_id):
            assert requested_skill_id == skill_id
            return SkillDraftRead(
                skill_id=skill_id,
                skill_name="triage-skill",
                draft_revision=7,
                name="triage-skill",
                description="Triage alerts",
                files=existing_files,
                is_publishable=True,
                validation_errors=[],
            )

        async def patch_draft(self, *, skill_id, params):
            captured["skill_id"] = skill_id
            captured["params"] = params
            return SkillDraftRead(
                skill_id=skill_id,
                skill_name="triage-skill",
                draft_revision=8,
                name="triage-skill",
                description="Triage alerts",
                files=existing_files,
                is_publishable=True,
                validation_errors=[],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    result = await _tool(mcp_server.complete_skill_upload)(
        workspace_id=str(workspace_id),
        skill_id=skill_id,
        base_revision=7,
        files=[
            mcp_server.SkillUploadedFile(path="SKILL.md", upload_id=skill_md_upload_id),
            mcp_server.SkillUploadedFile(
                path="scripts/helper.py", upload_id=helper_upload_id
            ),
        ],
        ctx=_fake_ctx(),
    )

    payload = _payload(result)
    params = captured["params"]
    assert captured["skill_id"] == skill_id
    assert params.base_revision == 7
    assert isinstance(params.operations[0], SkillDraftDeleteFileOp)
    assert params.operations[0].path == "references/obsolete.md"
    assert isinstance(params.operations[1], SkillDraftAttachUploadedBlobOp)
    assert params.operations[1].path == "SKILL.md"
    assert params.operations[1].upload_id == skill_md_upload_id
    assert isinstance(params.operations[2], SkillDraftAttachUploadedBlobOp)
    assert params.operations[2].path == "scripts/helper.py"
    assert params.operations[2].upload_id == helper_upload_id
    assert payload["skill_id"] == str(skill_id)
    assert payload["draft_revision"] == 8
    assert payload["file_count"] == 2
    assert payload["is_publishable"] is True
    assert payload["validation_errors"] == []
    assert "files" not in payload


@pytest.mark.anyio
async def test_complete_skill_upload_reports_current_revision_on_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id,
        scopes=frozenset({"agent:update"}),
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _SkillService:
        async def get_draft(self, requested_skill_id):
            assert requested_skill_id == skill_id
            return SkillDraftRead(
                skill_id=skill_id,
                skill_name="triage-skill",
                draft_revision=9,
                name="triage-skill",
                description=None,
                files=[],
                is_publishable=True,
                validation_errors=[],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        lambda role: _AsyncContext(_SkillService()),
    )

    with pytest.raises(
        ToolError,
        match="draft_revision_conflict.*current_revision.*9",
    ):
        await _tool(mcp_server.complete_skill_upload)(
            workspace_id=str(workspace_id),
            skill_id=skill_id,
            base_revision=8,
            files=[
                mcp_server.SkillUploadedFile(path="SKILL.md", upload_id=uuid.uuid4())
            ],
            ctx=_fake_ctx(),
        )


@pytest.mark.anyio
async def test_complete_skill_upload_checks_update_scope_before_reading_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset())

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    def _unexpected_with_session(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("SkillService must not be opened before all scopes are checked")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.SkillService,
        "with_session",
        _unexpected_with_session,
    )

    with pytest.raises(ToolError, match="Missing required scope: agent:update"):
        await _tool(mcp_server.complete_skill_upload)(
            workspace_id=str(workspace_id),
            skill_id=skill_id,
            base_revision=7,
            files=[
                mcp_server.SkillUploadedFile(path="SKILL.md", upload_id=uuid.uuid4())
            ],
            ctx=_fake_ctx(),
        )


def _prompt_source_text() -> str:
    return "\n".join(
        [
            mcp_server._MCP_INSTRUCTIONS_RENDERED,
            mcp_server._DSL_REFERENCE_TEXT,
            mcp_server._AUTHORING_GUIDE_TEXT,
            inspect.cleandoc(mcp_server.edit_workflow.__doc__ or ""),
        ]
    )


def _prompt_fenced_blocks(language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)\n```", _prompt_source_text(), re.DOTALL)


def _prompt_yaml_action_fragments() -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    for block in _prompt_fenced_blocks("yaml"):
        parsed = yaml.safe_load(block)
        if isinstance(parsed, list):
            fragments.extend(
                item
                for item in parsed
                if isinstance(item, dict)
                and isinstance(item.get("ref"), str)
                and isinstance(item.get("action"), str)
            )
        elif isinstance(parsed, dict) and isinstance(parsed.get("actions"), list):
            fragments.extend(
                item
                for item in parsed["actions"]
                if isinstance(item, dict)
                and isinstance(item.get("ref"), str)
                and isinstance(item.get("action"), str)
            )
        elif (
            isinstance(parsed, dict)
            and isinstance(parsed.get("definition"), dict)
            and isinstance(parsed["definition"].get("actions"), list)
        ):
            fragments.extend(
                item
                for item in parsed["definition"]["actions"]
                if isinstance(item, dict)
                and isinstance(item.get("ref"), str)
                and isinstance(item.get("action"), str)
            )
        elif (
            isinstance(parsed, dict)
            and isinstance(parsed.get("ref"), str)
            and isinstance(parsed.get("action"), str)
        ):
            fragments.append(parsed)
    return fragments


def test_prompt_json_patch_examples_are_structurally_valid() -> None:
    examples = [
        parsed
        for block in _prompt_fenced_blocks("json")
        if isinstance(parsed := json.loads(block), dict) and parsed.get("patch_ops")
    ]

    assert len(examples) >= 1
    for example in examples:
        for op in example["patch_ops"]:
            assert op["op"] in {"add", "copy", "move", "remove", "replace", "test"}
            path_parts = [part for part in op["path"].split("/") if part]
            assert path_parts[0] in {"definition", "layout"}


def test_prompt_complete_workflow_yaml_examples_are_schema_valid() -> None:
    complete_examples = []
    for block in _prompt_fenced_blocks("yaml"):
        parsed = yaml.safe_load(block)
        if isinstance(parsed, dict) and parsed.get("definition") is not None:
            complete_examples.append(parsed)

    assert complete_examples
    for block in complete_examples:
        payload = mcp_server.WorkflowYamlPayload.model_validate(block)
        assert payload.definition is not None
        assert payload.definition.entrypoint.expects
        assert payload.definition.actions
        assert payload.definition.returns


def test_prompt_action_args_match_registry_signatures() -> None:
    from tracecat_registry.core.http import http_paginate, http_request
    from tracecat_registry.core.python import run_python

    action_functions = {
        "core.script.run_python": run_python,
        "core.http_request": http_request,
        "core.http_paginate": http_paginate,
    }

    seen_actions: set[str] = set()
    for fragment in _prompt_yaml_action_fragments():
        if (action_name := fragment["action"]) not in action_functions:
            continue
        seen_actions.add(action_name)
        action_refs = set(
            re.findall(r"ACTIONS\.([A-Za-z_][A-Za-z0-9_]*)", json.dumps(fragment))
        )
        upstream_stubs = [
            {"ref": ref, "action": "core.transform.reshape", "args": {"value": {}}}
            for ref in sorted(action_refs - {fragment["ref"]})
        ]
        actions = [*upstream_stubs, fragment]
        dsl = mcp_server.DSLInput.model_validate(
            {
                "title": f"Prompt eval {fragment['ref']}",
                "description": "Validate MCP prompt action fragment.",
                "entrypoint": {"ref": actions[0]["ref"], "expects": {}},
                "actions": actions,
            }
        )
        assert dsl.actions[-1].ref == fragment["ref"]

        signature = inspect.signature(action_functions[fragment["action"]])
        params = set(signature.parameters)
        args = set(fragment["args"])
        required = {
            name
            for name, param in signature.parameters.items()
            if param.default is inspect.Parameter.empty
            and param.kind
            in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
        }
        assert args <= params
        assert required <= args

    assert seen_actions == set(action_functions)


def test_prompt_expressions_respect_prompt_action_result_shapes() -> None:
    action_refs = {
        fragment["ref"]: fragment["action"]
        for fragment in _prompt_yaml_action_fragments()
    }
    list_result_refs = {
        ref
        for ref, action_name in action_refs.items()
        if action_name == "core.http_paginate"
    }

    invalid_dereferences = []
    for ref in list_result_refs:
        invalid_dereferences.extend(
            re.findall(
                rf"ACTIONS\.{re.escape(ref)}\.result\.([A-Za-z_][A-Za-z0-9_]*)",
                _prompt_source_text(),
            )
        )

    assert not invalid_dereferences


def test_mcp_instruction_text_stays_within_context_budget() -> None:
    assert len(mcp_server._MCP_INSTRUCTIONS_RENDERED) <= 6500, (
        "MCP instructions exceeded the prompt budget. Always-on instructions "
        "carry only the map of tools and rules that fail hard when violated; "
        "move long-form guidance into a `tracecat://platform/*` resource or a "
        "tool description, or intentionally raise this ceiling with a clear "
        "reason."
    )


def test_mcp_instruction_named_placeholders_are_all_rendered() -> None:
    assert not re.findall(
        r"\{_[A-Z][A-Z0-9_]*\}",
        mcp_server._MCP_INSTRUCTIONS_RENDERED,
    )
    assert mcp_server._SKILL_FILE_WARNING in mcp_server._MCP_INSTRUCTIONS_RENDERED


def test_dsl_reference_documents_action_description() -> None:
    assert "| `description` | str |" in mcp_server._DSL_REFERENCE_TEXT
    assert any("description" in action for action in _prompt_yaml_action_fragments())


def test_dsl_reference_text_stays_within_context_budget() -> None:
    assert len(mcp_server._DSL_REFERENCE_TEXT) <= 16000


def test_authoring_guide_text_stays_within_context_budget() -> None:
    assert len(mcp_server._AUTHORING_GUIDE_TEXT) <= 10000


def test_dsl_reference_lists_every_expression_function() -> None:
    section = mcp_server._DSL_REFERENCE_TEXT.split("### Built-in Functions (FN.)")[
        1
    ].split("\n## ")[0]
    listed = {
        name
        for line in section.splitlines()
        if line and not line.startswith("#")
        for name in re.findall(r"[a-z_0-9]+", line.split("**: ")[-1])
    }

    assert listed == set(_FUNCTION_MAPPING)


_GUIDE_TOOL_VERBS = (
    "add|cancel|complete|create|delete|edit|export|get|insert|list|lock|lookup"
    "|prepare|publish|remove|rerun|run|search|update|validate"
)
# Backticked names that look like tools but are a DSL field and a tool parameter.
_GUIDE_NON_TOOL_NAMES = {"run_if", "rerun_from_ref"}


@pytest.mark.anyio
async def test_guide_text_names_only_existing_tools_and_parameters() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    text = "\n".join(
        [
            mcp_server._MCP_INSTRUCTIONS_RENDERED,
            mcp_server._DSL_REFERENCE_TEXT,
            mcp_server._AUTHORING_GUIDE_TEXT,
        ]
    )

    mentioned = set(re.findall(rf"`((?:{_GUIDE_TOOL_VERBS})_[a-z_]+)`", text))
    mentioned -= _GUIDE_NON_TOOL_NAMES
    assert len(mentioned) > 50
    assert mentioned <= set(tools)

    # Parameters the guidance names, checked against the tool input schemas.
    named_parameters = {
        "create_workflow": {"definition_yaml"},
        "update_workflow": {"definition_yaml"},
        "list_actions": {"search", "namespace", "cursor"},
        "edit_workflow": {"base_revision", "validate_only"},
        "run_workflow": {"inputs", "use_draft"},
        "get_workflow_execution": {"action_refs", "include_results"},
        "rerun_workflow_execution": {"dry_run", "rerun_from_ref"},
        "lock_workflow_action": {"execution_id"},
        "update_webhook": {"status"},
        "update_case_trigger": {"event_types"},
        "update_form": {"config"},
        "search_cases": {"view_id"},
        "create_case": {"fields", "tags"},
        "update_case": {"fields", "tags"},
        "create_case_comment": {"response_action_id"},
        "update_variable": {"values"},
        "insert_table_rows": {"upsert"},
        "create_agent_preset": {
            "actions",
            "mcp_integration_ids",
            "subagents",
            "output_type",
            "use_in_chat",
        },
    }
    for tool_name, parameters in named_parameters.items():
        assert parameters <= set(tools[tool_name].parameters["properties"]), tool_name
    assert "case_type" not in tools["create_case"].parameters["properties"]


@pytest.mark.anyio
async def test_guide_resources_named_in_instructions_exist() -> None:
    resources = {
        str(resource.uri) for resource in await mcp_server.mcp.list_resources()
    }
    templates = {
        template.uri_template
        for template in await mcp_server.mcp.list_resource_templates()
    }

    named = set(re.findall(r"`(tracecat://[^`]+)`", mcp_server._MCP_INSTRUCTIONS))
    assert named
    assert named <= resources | templates


@pytest.mark.anyio
async def test_collect_agent_response_returns_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()

    class _Stream:
        async def _stream_events(self, _not_disconnected, *, last_id: str):
            assert last_id == "1717426372766-0"
            yield StreamDelta(
                id="1717426372767-0",
                event=UnifiedStreamEvent(
                    type=StreamEventType.TEXT_DELTA,
                    text="hello ",
                ),
            )
            yield StreamDelta(
                id="1717426372768-0",
                event=UnifiedStreamEvent(
                    type=StreamEventType.TEXT_DELTA,
                    text="world",
                ),
            )
            yield StreamEnd(id="1717426372769-0")

    async def _new(
        *,
        session_id: uuid.UUID,
        workspace_id: uuid.UUID,
        stream_id: uuid.UUID | None = None,
    ) -> _Stream:
        return _Stream()

    monkeypatch.setattr(mcp_server.AgentStream, "new", _new)
    result = await mcp_server._collect_agent_response(
        session_id=session_id,
        workspace_id=workspace_id,
        timeout=5.0,
        last_id="1717426372766-0",
    )

    assert result == "hello world"


@pytest.mark.anyio
async def test_collect_agent_response_surfaces_approval_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()

    class _Stream:
        async def _stream_events(self, _not_disconnected, *, last_id: str):
            assert last_id == "1717426372766-0"
            yield StreamDelta(
                id="1717426372767-0",
                event=UnifiedStreamEvent(
                    type=StreamEventType.TEXT_DELTA,
                    text="I can do that.",
                ),
            )
            yield StreamDelta(
                id="1717426372768-0",
                event=UnifiedStreamEvent.approval_request_event(
                    [
                        ToolCallContent(
                            id="toolu_123",
                            name="core.http_request",
                            input={"url": "https://example.com"},
                        )
                    ]
                ),
            )
            yield StreamEnd(id="1717426372769-0")

    async def _new(
        *,
        session_id: uuid.UUID,
        workspace_id: uuid.UUID,
        stream_id: uuid.UUID | None = None,
    ) -> _Stream:
        return _Stream()

    monkeypatch.setattr(mcp_server.AgentStream, "new", _new)
    result = await mcp_server._collect_agent_response(
        session_id=session_id,
        workspace_id=workspace_id,
        timeout=5.0,
        last_id="1717426372766-0",
    )
    payload = _payload(result)

    assert payload["status"] == "awaiting_approval"
    assert payload["session_id"] == str(session_id)
    assert payload["partial_output"] == "I can do that."
    assert payload["items"] == [
        {
            "tool_call_id": "toolu_123",
            "tool_name": "core.http_request",
            "args": {"url": "https://example.com"},
        }
    ]


def _minimal_edit_document_payload() -> dict[str, Any]:
    """A minimal valid WorkflowEditDocument payload: trigger -> a -> b."""
    return {
        "metadata": {"title": "Test workflow", "description": "", "status": "offline"},
        "definition": {
            "entrypoint": {"ref": "a", "expects": {}},
            "actions": [
                {"ref": "a", "action": "core.transform.reshape", "args": {"value": 1}},
                {"ref": "b", "action": "core.transform.reshape", "args": {"value": 2}},
            ],
        },
    }


def test_validate_patch_payload_accepts_error_edge_dependency() -> None:
    """`depends_on: ['<ref>.error']` is the supported on-failure branch syntax."""
    payload = _minimal_edit_document_payload()
    # Run a new action only when action `a` fails.
    payload["definition"]["actions"].append(
        {
            "ref": "a_error_handler",
            "action": "core.transform.reshape",
            "args": {"value": "handled"},
            "depends_on": ["a.error"],
        }
    )

    document = draft.validate_workflow_patch_payload(payload)

    handler = next(
        action
        for action in document.definition.actions
        if action.ref == "a_error_handler"
    )
    assert handler.depends_on == ["a.error"]


def test_validate_patch_payload_rejects_invented_on_error_field() -> None:
    """An invented `on_error` action field yields a structured 400-able error.

    Regression: this previously escaped as a raw pydantic ValidationError and
    surfaced to the agent as an opaque 500. It must now be a WorkflowEditError
    that names the offending field and points at the real error-edge syntax.
    """
    payload = _minimal_edit_document_payload()
    payload["definition"]["actions"][0]["on_error"] = "a_error_handler"

    with pytest.raises(draft.WorkflowEditError) as exc_info:
        draft.validate_workflow_patch_payload(payload)

    error = exc_info.value
    assert error.code == "validation_error"
    assert error.details is not None
    assert error.details["type"] == "validation_error"
    # The structured errors pinpoint the offending field.
    locs = {tuple(item["loc"]) for item in error.details["errors"]}
    assert ("definition", "actions", 0, "on_error") in locs
    # The message steers the model to the real error-edge syntax.
    assert "depends_on" in error.message
    assert ".error" in error.message


@pytest.mark.anyio
async def test_request_audit_middleware_sets_context_during_tool_call(
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace

    from tracecat.contexts import RequestAuditContext, ctx_request_audit
    from tracecat.mcp import middleware as mcp_middleware

    fake_request = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path="/mcp"),
        headers={"X-Forwarded-For": "203.0.113.7, 10.0.0.1", "User-Agent": "curl/8.5"},
        client=SimpleNamespace(host="10.0.0.2"),
    )
    monkeypatch.setattr(mcp_middleware, "get_http_request", lambda: fake_request)
    mw = mcp_middleware.MCPRequestAuditMiddleware()
    sentinel = object()
    seen: dict[str, RequestAuditContext | None] = {}

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        seen["audit"] = ctx_request_audit.get()
        return cast(ToolResult, sentinel)

    result = await mw.on_call_tool(_make_tool_context(), _call_next)
    assert result is sentinel
    audit = seen["audit"]
    assert audit is not None
    assert audit.client_ip == "203.0.113.7"
    assert audit.user_agent == "curl/8.5"
    assert ctx_request_audit.get() is None


@pytest.mark.anyio
async def test_request_audit_middleware_tolerates_missing_http_request(
    monkeypatch: pytest.MonkeyPatch,
):
    from tracecat.contexts import ctx_request_audit
    from tracecat.mcp import middleware as mcp_middleware

    def _raise() -> object:
        raise RuntimeError("no active HTTP request")

    monkeypatch.setattr(mcp_middleware, "get_http_request", _raise)
    mw = mcp_middleware.MCPRequestAuditMiddleware()
    sentinel = object()

    async def _call_next(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> ToolResult:
        assert ctx_request_audit.get() is None
        return cast(ToolResult, sentinel)

    result = await mw.on_call_tool(_make_tool_context(), _call_next)
    assert result is sentinel


# ---------------------------------------------------------------------------
# Execution results: filtering, result stripping, and per-action windows
# ---------------------------------------------------------------------------


def _compact_event(
    ref: str,
    *,
    result: Any,
    source_event_id: int = 1,
    stream_id: StreamID = ROOT_STREAM,
) -> WorkflowExecutionEventCompact[Any, Any, Any]:
    now = datetime.now(UTC)
    return WorkflowExecutionEventCompact(
        source_event_id=source_event_id,
        schedule_time=now,
        start_time=now,
        close_time=now,
        curr_event_type=WorkflowEventType.ACTIVITY_TASK_COMPLETED,
        status=WorkflowExecutionEventStatus.COMPLETED,
        action_name="core.transform.reshape",
        action_ref=ref,
        action_result=result,
        stream_id=stream_id,
    )


def _patch_execution_read(
    monkeypatch,
    events: list[WorkflowExecutionEventCompact[Any, Any, Any]],
) -> str:
    """Fake the workspace, workflow, and execution lookups; return an exec id."""
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    execution_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex[:8]}"

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    class _WorkflowService:
        async def get_workflow(self, _wf_id):
            return SimpleNamespace(id=wf_id)

    class _ExecService:
        async def get_execution(self, _execution_id, *, run_id=None):
            return SimpleNamespace(
                id=execution_id,
                run_id=run_id or str(uuid.uuid4()),
                status=WorkflowExecutionStatus.COMPLETED,
                start_time=datetime.now(UTC),
                close_time=datetime.now(UTC),
                typed_search_attributes=None,
                history_length=len(events),
            )

        async def list_workflow_execution_events_compact(
            self, _execution_id, *, run_id=None
        ):
            # A reset run's earlier attempt has its own history
            if run_id is not None:
                return [_compact_event("attempt", result=run_id)]
            return events

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)
    return execution_id


@pytest.mark.anyio
async def test_execution_tools_read_the_run_selected_by_run_id(monkeypatch) -> None:
    execution_id = _patch_execution_read(
        monkeypatch, [_compact_event("latest", result="latest")]
    )
    workspace_id = uuid.uuid4()
    run_id = uuid.uuid4()

    latest = _payload(
        await _tool(mcp_server.get_workflow_execution)(
            workspace_id=workspace_id, execution_id=execution_id
        )
    )
    assert [event["action_ref"] for event in latest["events"]] == ["latest"]

    earlier = _payload(
        await _tool(mcp_server.get_workflow_execution)(
            workspace_id=workspace_id, execution_id=execution_id, run_id=run_id
        )
    )
    assert earlier["run_id"] == str(run_id)
    assert [event["action_ref"] for event in earlier["events"]] == ["attempt"]

    result = _payload(
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=workspace_id,
            execution_id=execution_id,
            action_ref="attempt",
            run_id=run_id,
        )
    )
    assert json.loads(result["result"]) == str(run_id)


def test_window_result_text_pages_by_bytes() -> None:
    text = "0123456789"

    first = window_result_text(text, offset=0, max_bytes=4)
    assert (first.result, first.total_bytes, first.offset) == ("0123", 10, 0)
    assert first.truncated is True
    assert first.next_offset == 4

    last = window_result_text(text, offset=8, max_bytes=4)
    assert last.result == "89"
    assert last.truncated is False
    assert last.next_offset is None

    beyond = window_result_text(text, offset=50, max_bytes=4)
    assert (beyond.result, beyond.offset, beyond.truncated) == ("", 10, False)


def test_window_result_text_never_splits_multibyte_characters() -> None:
    text = "abécd"  # "é" is two bytes in UTF-8

    window = window_result_text(text, offset=0, max_bytes=3)
    assert window.result == "ab"
    assert window.next_offset == 2

    rest = window_result_text(text, offset=2, max_bytes=100)
    assert rest.result == "écd"
    assert rest.truncated is False


def test_select_execution_events_keeps_synthetic_workflow_events() -> None:
    events = [
        _compact_event(WF_TRIGGER_REF, result=None),
        _compact_event("fetch_events", result=[1]),
        _compact_event("classify", result="ok"),
        _compact_event(WF_COMPLETED_REF, result=None),
    ]

    kept = select_execution_events(events, action_refs=["classify"])
    assert [event.action_ref for event in kept] == [
        WF_TRIGGER_REF,
        "classify",
        WF_COMPLETED_REF,
    ]
    assert select_execution_events(events, action_refs=None) == events


@pytest.mark.anyio
async def test_get_workflow_execution_filters_refs_and_strips_results(
    monkeypatch,
):
    events = [
        _compact_event(WF_TRIGGER_REF, result=None, source_event_id=1),
        _compact_event("fetch_events", result={"count": 2}, source_event_id=2),
        _compact_event("classify", result={"label": "benign"}, source_event_id=3),
    ]
    execution_id = _patch_execution_read(monkeypatch, events)

    full = _payload(
        await _tool(mcp_server.get_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_refs=["classify"],
        )
    )
    assert [event["action_ref"] for event in full["events"]] == [
        WF_TRIGGER_REF,
        "classify",
    ]
    assert full["events"][1]["result"] == {"label": "benign"}

    lean = _payload(
        await _tool(mcp_server.get_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            include_results=False,
        )
    )
    assert len(lean["events"]) == 3
    assert all(event["result"] is None for event in lean["events"])
    assert all(event["result_truncated"] is None for event in lean["events"])
    assert lean["events"][2]["status"] == "COMPLETED"


_ACTIONS_RUNS_TOOL_ANNOTATIONS = {
    "list_actions": mcp_server._READ_ONLY,
    "sync_custom_registry": mcp_server._IDEMPOTENT,
    "get_action": mcp_server._READ_ONLY,
    "validate_workflow": mcp_server._READ_ONLY,
    "prepare_template_file_upload": mcp_server._ADDITIVE,
    "validate_template_action": mcp_server._IDEMPOTENT,
    "publish_workflow": mcp_server._ADDITIVE,
    "run_workflow": mcp_server._EXECUTES,
    "list_workflow_action_runs": mcp_server._READ_ONLY,
    "lock_workflow_action": mcp_server._IDEMPOTENT,
    "list_workflow_executions": mcp_server._READ_ONLY,
    "list_workflow_activity": mcp_server._READ_ONLY,
    "rerun_workflow_execution": mcp_server._EXECUTES,
    "get_workflow_execution": mcp_server._READ_ONLY,
    "cancel_workflow_execution": mcp_server._DESTRUCTIVE,
    "get_execution_action_result": mcp_server._READ_ONLY,
}


async def _actions_runs_mcp_tools() -> dict[str, Any]:
    return {
        tool.name: tool.to_mcp_tool()
        for tool in await mcp_server.mcp.list_tools()
        if tool.name in _ACTIONS_RUNS_TOOL_ANNOTATIONS
    }


@pytest.mark.anyio
async def test_actions_and_runs_tools_are_annotated_and_compact() -> None:
    tools = await _actions_runs_mcp_tools()

    assert set(tools) == set(_ACTIONS_RUNS_TOOL_ANNOTATIONS)
    for name, expected in _ACTIONS_RUNS_TOOL_ANNOTATIONS.items():
        tool = tools[name]
        assert tool.annotations == expected, name
        size = (
            len(tool.description or "")
            + len(json.dumps(tool.inputSchema))
            + len(json.dumps(tool.outputSchema))
        )
        assert size <= 3500, f"{name} is {size} characters"
        assert "Args:" not in (tool.description or ""), name


@pytest.mark.anyio
async def test_actions_and_runs_tool_schemas() -> None:
    tools = await _actions_runs_mcp_tools()

    list_actions_props = tools["list_actions"].inputSchema["properties"]
    assert set(list_actions_props) == {
        "workspace_id",
        "search",
        "namespace",
        "limit",
        "cursor",
    }
    for name in (
        "rerun_workflow_execution",
        "get_workflow_execution",
        "cancel_workflow_execution",
        "get_execution_action_result",
    ):
        execution_id = tools[name].inputSchema["properties"]["execution_id"]
        assert execution_id["type"] == "string"
        assert "pattern" not in execution_id
        assert "list_workflow_executions" in execution_id["description"]

    activity_item = tools["list_workflow_activity"].outputSchema["properties"]["items"][
        "items"
    ]
    assert activity_item["additionalProperties"] is True
    assert activity_item["properties"]["type"]["enum"] == [
        "workflow_created",
        "workflow_updated",
        "workflow_published",
        "workflow_deleted",
        "run_viewed",
        "run_started",
    ]
    assert set(tools["run_workflow"].outputSchema["properties"]) == {
        "workflow_id",
        "execution_id",
        "message",
    }
    assert set(tools["get_execution_action_result"].outputSchema["properties"]) == {
        "stream_id",
        "status",
        "result",
        "total_bytes",
        "offset",
        "truncated",
        "next_offset",
    }


@pytest.mark.anyio
async def test_run_workflow_returns_execution_id(monkeypatch):
    raw_workflow_id = uuid.uuid4()
    wf_id = mcp_server.WorkflowUUID.new(raw_workflow_id)
    execution_id = f"{wf_id.short()}:exec-example"
    calls: list[dict[str, Any]] = []

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    class _WorkflowService:
        async def run_workflow(self, workflow_id, **kwargs):
            calls.append({"workflow_id": workflow_id, **kwargs})
            return {
                "wf_id": wf_id,
                "wf_exec_id": execution_id,
                "message": "Workflow execution started",
            }

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    payload = _payload(
        await _tool(mcp_server.run_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=wf_id.short(),
            inputs={"alert_id": "example"},
            use_draft=False,
            version=2,
        )
    )

    assert payload == {
        "workflow_id": str(raw_workflow_id),
        "execution_id": execution_id,
        "message": "Workflow execution started",
    }
    assert calls == [
        {
            "workflow_id": wf_id,
            "inputs": {"alert_id": "example"},
            "use_draft": False,
            "version": 2,
        }
    ]


@pytest.mark.anyio
async def test_run_workflow_names_missing_scope(monkeypatch):
    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    class _WorkflowService:
        async def run_workflow(self, workflow_id, **kwargs):
            raise ScopeDeniedError(
                required_scopes=["workflow:execute"],
                missing_scopes=["workflow:execute"],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )

    with pytest.raises(ToolError, match="Missing required scope: workflow:execute"):
        await _tool(mcp_server.run_workflow)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=mcp_server.WorkflowUUID.new(uuid.uuid4()).short(),
        )


def _patch_execution_rerun(monkeypatch, result: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    role = SimpleNamespace(scopes=VIEWER_SCOPES | frozenset({"workflow:execute"}))

    async def _resolve(_workspace_id):
        return uuid.uuid4(), role

    class _WorkflowService:
        async def rerun_workflow_execution(self, execution_id, **kwargs):
            calls.append({"execution_id": execution_id, **kwargs})
            return result

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )
    return calls


def _rerun_plan(wf_id: Any, execution_id: str) -> WorkflowRerunPlan:
    return WorkflowRerunPlan(
        source_execution_id=execution_id,
        workflow_id=wf_id.short(),
        use_draft=False,
        version=4,
        actions=[
            WorkflowRerunActionMatch(
                ref="fetch_events",
                status=WorkflowRerunActionStatus.FIXED,
                source_action="core.http_request",
                target_action="core.http_request",
            ),
            WorkflowRerunActionMatch(
                ref="classify",
                status=WorkflowRerunActionStatus.RUNS,
                reason="No reusable result",
            ),
        ],
        fixed_action_refs=["fetch_events"],
        unmatched_refs=["removed_step"],
        inputs_error=None,
    )


@pytest.mark.anyio
async def test_rerun_workflow_execution_matches_route_scope(monkeypatch):
    workspace_id = uuid.uuid4()
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    execution_id = f"{wf_id.short()}:exec-example"
    role = SimpleNamespace(scopes=VIEWER_SCOPES)
    rerun = AsyncMock(return_value=_rerun_plan(wf_id, execution_id))
    with_session = MagicMock(
        return_value=_AsyncContext(SimpleNamespace(rerun_workflow_execution=rerun))
    )

    async def _resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService, "with_session", with_session
    )
    invoke = _tool(mcp_server.rerun_workflow_execution)
    arguments = {
        "workspace_id": str(workspace_id),
        "execution_id": execution_id,
    }

    with pytest.raises(ToolError, match="Missing required scope: workflow:execute"):
        await invoke(**arguments)

    with_session.assert_not_called()
    rerun.assert_not_awaited()

    role.scopes = VIEWER_SCOPES | frozenset({"workflow:execute"})
    payload = _payload(await invoke(**arguments))

    assert payload["started"] is False
    with_session.assert_called_once()
    rerun.assert_awaited_once()


@pytest.mark.anyio
async def test_rerun_workflow_execution_dry_run_returns_plan(monkeypatch):
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    execution_id = f"{wf_id.short()}:exec-example"
    calls = _patch_execution_rerun(monkeypatch, _rerun_plan(wf_id, execution_id))

    payload = _payload(
        await _tool(mcp_server.rerun_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            use_draft=False,
            version=4,
            fixed_action_refs=["fetch_events"],
            rerun_from_ref="classify",
            dry_run=True,
        )
    )

    assert calls == [
        {
            "execution_id": execution_id,
            "use_draft": False,
            "version": 4,
            "fixed_action_refs": ["fetch_events"],
            "rerun_from_ref": "classify",
            "dry_run": True,
        }
    ]
    assert payload["started"] is False
    assert payload["execution_id"] is None
    assert payload["plan"] == {
        "workflow_id": wf_id.short(),
        "version": 4,
        "actions": [
            {
                "ref": "fetch_events",
                "status": "fixed",
                "source_action": "core.http_request",
                "target_action": "core.http_request",
                "reason": None,
            },
            {
                "ref": "classify",
                "status": "runs",
                "source_action": None,
                "target_action": None,
                "reason": "No reusable result",
            },
        ],
        "fixed_action_refs": ["fetch_events"],
        "unmatched_refs": ["removed_step"],
        "inputs_error": None,
    }


@pytest.mark.anyio
async def test_rerun_workflow_execution_returns_new_execution_id(monkeypatch):
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    execution_id = f"{wf_id.short()}:exec-example"
    new_execution_id = f"{wf_id.short()}:exec-rerun"
    _patch_execution_rerun(
        monkeypatch,
        WorkflowRerunResponse(
            message="Workflow rerun started",
            wf_id=wf_id.short(),
            wf_exec_id=new_execution_id,
            plan=_rerun_plan(wf_id, execution_id),
        ),
    )

    payload = _payload(
        await _tool(mcp_server.rerun_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
        )
    )

    assert payload["started"] is True
    assert payload["execution_id"] == new_execution_id
    assert payload["plan"]["fixed_action_refs"] == ["fetch_events"]


@pytest.mark.anyio
async def test_rerun_workflow_execution_rejects_malformed_execution_id(monkeypatch):
    calls = _patch_execution_rerun(monkeypatch, None)

    with pytest.raises(ToolError, match="list_workflow_executions"):
        await _tool(mcp_server.rerun_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id="not-an-execution-id",
        )

    assert calls == []


@pytest.mark.anyio
async def test_list_workflow_executions_returns_summaries(monkeypatch):
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    run_id = uuid.uuid4()
    execution_id = f"{wf_id.short()}:exec-example"
    seen: dict[str, Any] = {}

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace()

    class _ExecService:
        async def list_executions_paginated(self, *, pagination, workflow_id):
            seen["pagination"] = pagination
            seen["workflow_id"] = workflow_id
            return SimpleNamespace(
                items=[object()],
                next_cursor="next",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)
    monkeypatch.setattr(
        mcp_server,
        "build_execution_summary",
        lambda _execution: WorkflowExecutionSummaryResponse(
            id=execution_id,
            run_id=run_id,
            status="COMPLETED",
            start_time="2026-01-01T00:00:00+00:00",
            close_time="2026-01-01T00:00:05+00:00",
            trigger_type="manual",
            execution_type="draft",
        ),
    )

    payload = _payload(
        await _tool(mcp_server.list_workflow_executions)(
            workspace_id=str(uuid.uuid4()),
            workflow_id=wf_id.short(),
            limit=500,
            cursor="previous",
        )
    )

    assert seen["workflow_id"] == wf_id
    assert seen["pagination"].limit == 100
    assert seen["pagination"].cursor == "previous"
    assert payload == {
        "items": [
            {
                "id": execution_id,
                "run_id": str(run_id),
                "status": "COMPLETED",
                "start_time": "2026-01-01T00:00:00+00:00",
                "close_time": "2026-01-01T00:00:05+00:00",
                "trigger_type": "manual",
                "execution_type": "draft",
            }
        ],
        "next_cursor": "next",
        "prev_cursor": None,
        "has_more": True,
        "has_previous": False,
    }


def _patch_execution_cancel(
    monkeypatch,
    *,
    scopes: frozenset[str],
    workflow_in_workspace: bool = True,
    cancel_error: Exception | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fake the role, workflow lookup, and cancel call; return an exec id."""
    wf_id = mcp_server.WorkflowUUID.new(uuid.uuid4())
    execution_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex[:8]}"
    calls: dict[str, Any] = {"get_workflow": [], "cancel": []}

    async def _resolve(_workspace_id):
        return uuid.uuid4(), SimpleNamespace(scopes=scopes)

    class _WorkflowService:
        async def get_workflow(self, requested_wf_id):
            calls["get_workflow"].append(requested_wf_id)
            return SimpleNamespace(id=wf_id) if workflow_in_workspace else None

    class _ExecService:
        async def cancel_workflow_execution(self, requested_execution_id):
            calls["cancel"].append(requested_execution_id)
            if cancel_error is not None:
                raise cancel_error

    async def _connect(*, role):
        return _ExecService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.WorkflowsManagementService,
        "with_session",
        lambda role: _AsyncContext(_WorkflowService()),
    )
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)
    return execution_id, calls


@pytest.mark.anyio
async def test_cancel_workflow_execution_requests_cancellation(monkeypatch):
    execution_id, calls = _patch_execution_cancel(
        monkeypatch, scopes=frozenset({"workflow:terminate"})
    )

    payload = _payload(
        await _tool(mcp_server.cancel_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
        )
    )

    assert payload["execution_id"] == execution_id
    assert "Cancellation requested" in payload["message"]
    assert calls["cancel"] == [execution_id]
    assert len(calls["get_workflow"]) == 1


@pytest.mark.anyio
async def test_cancel_workflow_execution_requires_terminate_scope(monkeypatch):
    execution_id, calls = _patch_execution_cancel(
        monkeypatch,
        scopes=frozenset({"workflow:read", "workflow:execute"}),
    )

    with pytest.raises(ToolError, match="Missing required scope: workflow:terminate"):
        await _tool(mcp_server.cancel_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
        )

    assert calls["get_workflow"] == []
    assert calls["cancel"] == []


@pytest.mark.anyio
async def test_cancel_workflow_execution_rejects_other_workspace(monkeypatch):
    execution_id, calls = _patch_execution_cancel(
        monkeypatch,
        scopes=frozenset({"workflow:terminate"}),
        workflow_in_workspace=False,
    )

    with pytest.raises(ToolError, match="not found in workspace"):
        await _tool(mcp_server.cancel_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
        )

    assert calls["cancel"] == []


@pytest.mark.anyio
async def test_cancel_workflow_execution_surfaces_missing_execution(monkeypatch):
    execution_id, _ = _patch_execution_cancel(
        monkeypatch,
        scopes=frozenset({"workflow:terminate"}),
        cancel_error=WorkflowExecutionNotFoundError("Workflow execution not found"),
    )

    with pytest.raises(ToolError, match="Workflow execution not found"):
        await _tool(mcp_server.cancel_workflow_execution)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
        )


@pytest.mark.anyio
async def test_get_execution_action_result_windows_full_inline_result(
    monkeypatch,
):
    findings = [{"id": index, "note": "x" * 100} for index in range(50)]
    execution_id = _patch_execution_read(
        monkeypatch, [_compact_event("build_alert", result=findings)]
    )
    expected = json.dumps(findings, default=str)
    assert len(expected) > MAX_EVENT_RESULT_CHARS

    chunks: list[str] = []
    offset = 0
    while True:
        payload = _payload(
            await _tool(mcp_server.get_execution_action_result)(
                workspace_id=str(uuid.uuid4()),
                execution_id=execution_id,
                action_ref="build_alert",
                max_bytes=2048,
                offset=offset,
            )
        )
        assert payload["total_bytes"] == len(expected.encode())
        assert payload["offset"] == offset
        assert payload["stream_id"] == str(ROOT_STREAM)
        assert payload["status"] == "COMPLETED"
        chunks.append(payload["result"])
        if not payload["truncated"]:
            assert payload["next_offset"] is None
            break
        assert payload["next_offset"] == offset + 2048
        offset = payload["next_offset"]

    assert len(chunks) > 1
    assert json.loads("".join(chunks)) == findings


@pytest.mark.anyio
async def test_get_execution_action_result_clamps_max_bytes(monkeypatch):
    execution_id = _patch_execution_read(
        monkeypatch, [_compact_event("build_alert", result="y" * 10)]
    )

    payload = _payload(
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="build_alert",
            max_bytes=0,
        )
    )
    # Clamped up to the configured minimum limit rather than returning nothing.
    assert len(payload["result"]) == mcp_server.config.TRACECAT__LIMIT_MIN
    assert payload["truncated"] is True

    payload = _payload(
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="build_alert",
            max_bytes=10**9,
        )
    )
    assert payload["truncated"] is False


@pytest.mark.anyio
async def test_get_execution_action_result_unknown_ref_lists_available(
    monkeypatch,
):
    execution_id = _patch_execution_read(
        monkeypatch,
        [
            _compact_event("fetch_events", result=1, source_event_id=1),
            _compact_event("classify", result=2, source_event_id=2),
        ],
    )

    with pytest.raises(ToolError, match="No event for action ref 'ghost'") as exc:
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="ghost",
        )
    assert "'classify'" in str(exc.value)
    assert "'fetch_events'" in str(exc.value)


@pytest.mark.anyio
async def test_get_execution_action_result_requires_stream_id_for_scatter(
    monkeypatch,
):
    stream_a = StreamID.new("scatter_items", 0)
    stream_b = StreamID.new("scatter_items", 1)
    execution_id = _patch_execution_read(
        monkeypatch,
        [
            _compact_event(
                "classify", result="a", source_event_id=1, stream_id=stream_a
            ),
            _compact_event(
                "classify", result="b", source_event_id=2, stream_id=stream_b
            ),
        ],
    )

    with pytest.raises(ToolError, match="pass stream_id") as exc:
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="classify",
        )
    assert str(stream_a) in str(exc.value)
    assert str(stream_b) in str(exc.value)

    payload = _payload(
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="classify",
            stream_id=str(stream_b),
        )
    )
    assert payload["result"] == '"b"'
    assert payload["stream_id"] == str(stream_b)

    with pytest.raises(ToolError, match="in stream 'nope'"):
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="classify",
            stream_id="nope",
        )


@pytest.mark.anyio
async def test_get_execution_action_result_dereferences_external_result(
    monkeypatch,
):
    external = ExternalObject(
        ref=ObjectRef(
            bucket="placeholder-bucket",
            key="placeholder/key.json",
            size_bytes=1,
            sha256="0" * 64,
        )
    )
    stored_payload = {"summary": "s" * 5000, "items": list(range(20))}
    loaded: list[Any] = []

    async def _fake_retrieve(stored):
        loaded.append(stored)
        return stored_payload

    monkeypatch.setattr(mcp_server, "retrieve_stored_object", _fake_retrieve)
    execution_id = _patch_execution_read(
        monkeypatch, [_compact_event("classify", result=external)]
    )

    payload = _payload(
        await _tool(mcp_server.get_execution_action_result)(
            workspace_id=str(uuid.uuid4()),
            execution_id=execution_id,
            action_ref="classify",
            max_bytes=1024 * 1024,
        )
    )

    assert loaded == [external]
    assert payload["truncated"] is False
    assert json.loads(payload["result"]) == stored_payload


# ---------------------------------------------------------------------------
# Form tools
# ---------------------------------------------------------------------------

_FORM_BUILDER_SCOPES = frozenset(
    {"form:read", "form:create", "form:update", "form:submission:read"}
)
_FORM_TOOL_ARGUMENTS: dict[str, dict[str, Any]] = {
    "list_forms": {},
    "get_form": {"form_id": str(uuid.uuid4())},
    "update_form": {"workflow_id": str(uuid.uuid4())},
}


def _patch_forms(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scopes: frozenset[str] = _FORM_BUILDER_SCOPES,
    entitled: bool = True,
    **methods: Any,
) -> SimpleNamespace:
    """Stand in for the forms service behind the MCP form tools."""
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=scopes,
    )

    async def _resolve(workspace_id):
        return workspace_id, role

    async def _has_entitlement(entitlement):
        return entitled and entitlement is mcp_server.Entitlement.FORMS

    service = SimpleNamespace(
        role=role, has_entitlement=_has_entitlement, opened=False, **methods
    )

    def _with_session(role):
        service.opened = True
        return _AsyncContext(service)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.FormsService, "with_session", _with_session)
    return service


def _form_read(**overrides: Any) -> FormRead:
    """A form as the forms service reads it for a builder."""
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "workflow_id": str(uuid.uuid4()),
        "workflow_title": "Laptop request",
        "workflow_version": None,
        "status": "online",
        "config": {
            "title": "Laptop request",
            "layout": [{"field": "model", "widget": "cards"}],
        },
        "config_version": "v1",
        "issues": [
            {
                "severity": "error",
                "code": "unknown_field",
                "message": "The workflow has no input named 'model'",
                "loc": ["layout", 0, "field"],
            }
        ],
        "url": "https://app.example.com/forms/abc",
        "counts": None,
        "created_at": now,
        "updated_at": now,
    }
    return FormRead.model_validate(values | overrides)


async def _call_form_tool(name: str, **arguments: Any) -> Any:
    return await _tool(getattr(mcp_server, name))(
        workspace_id=str(uuid.uuid4()), **(_FORM_TOOL_ARGUMENTS[name] | arguments)
    )


@pytest.mark.anyio
async def test_form_tools_are_registered_without_submission_tools() -> None:
    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}

    assert set(_FORM_TOOL_ARGUMENTS) <= tools
    # Submissions stay off the external MCP server.
    assert not [name for name in tools if "submission" in name]


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", list(_FORM_TOOL_ARGUMENTS))
@pytest.mark.parametrize(
    ("gate", "error"),
    [
        ({"entitled": False}, "Feature 'forms' requires"),
        # Scope order in the message is not stable.
        (
            {"scopes": frozenset({"workflow:read"})},
            "Missing required scope: .*form:read",
        ),
    ],
    ids=["no-entitlement", "no-scope"],
)
async def test_form_tools_are_gated(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, gate: dict[str, Any], error: str
) -> None:
    # The stand-in service has no methods: a call that got past the gate
    # would fail with a different message.
    service = _patch_forms(monkeypatch, **gate)

    with pytest.raises(ToolError, match=error):
        await _call_form_tool(tool_name)

    assert service.opened


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scopes", "found"),
    [(_FORM_BUILDER_SCOPES, True), (frozenset({"form:read", "form:submit"}), False)],
    ids=["builder", "intake-only"],
)
async def test_get_form_returns_the_config_only_to_a_builder(
    monkeypatch: pytest.MonkeyPatch, scopes: frozenset[str], found: bool
) -> None:
    form, read = object(), _form_read()
    get_form = AsyncMock(return_value=form)
    read_form = AsyncMock(return_value=read)
    _patch_forms(monkeypatch, scopes=scopes, get_form=get_form, read_form=read_form)

    if found:
        result = await _call_form_tool("get_form")
        read_form.assert_awaited_once_with(form)
        # Everything the form holds but the workspace the caller passed in.
        assert result.model_dump(mode="json") == read.model_dump(
            mode="json", exclude={"workspace_id"}, exclude_none=True
        )
        assert result.config == {
            "title": "Laptop request",
            "layout": [{"field": "model", "widget": "cards"}],
        }
        assert result.issues[0].loc == ["layout", 0, "field"]
    else:
        # Same answer as for no form: the caller learns nothing.
        with pytest.raises(ToolError, match="not found"):
            await _call_form_tool("get_form")
        get_form.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("exists", "scopes"),
    [
        (True, {"form:read", "form:update"}),
        (False, {"form:read", "form:update"}),
        (False, {"form:read", "form:update", "form:create"}),
    ],
    ids=["update", "create-without-form-create", "create"],
)
async def test_update_form_upserts_and_needs_form_create_only_to_create(
    monkeypatch: pytest.MonkeyPatch, exists: bool, scopes: set[str]
) -> None:
    workflow_id, form, read = uuid.uuid4(), object(), _form_read()
    upsert_form = AsyncMock(return_value=form)
    _patch_forms(
        monkeypatch,
        scopes=frozenset(scopes),
        get_form_by_workflow_id=AsyncMock(return_value=form if exists else None),
        upsert_form=upsert_form,
        read_form=AsyncMock(return_value=read),
    )
    config = mcp_server.FormConfig(title="Laptop request")
    call = _call_form_tool(
        "update_form", workflow_id=str(workflow_id), status="online", config=config
    )

    if not exists and "form:create" not in scopes:
        with pytest.raises(ToolError, match="Missing required scope: form:create"):
            await call
        upsert_form.assert_not_awaited()
        return
    assert (await call).id == read.id
    upsert_form.assert_awaited_once_with(
        workflow_id,
        mcp_server.FormUpdate(status=mcp_server.FormStatus.ONLINE, config=config),
    )


@pytest.mark.anyio
async def test_form_tool_reports_config_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.forms.enums import FormErrorCode, FormIssueCode, FormIssueSeverity
    from tracecat.forms.schemas import FormIssue

    issue = FormIssue(
        severity=FormIssueSeverity.ERROR,
        code=FormIssueCode.UNKNOWN_FIELD,
        message="The workflow has no input named 'laptop'",
        loc=["layout", 0, "field"],
    )
    error = mcp_server.FormError(
        FormErrorCode.FORM_CONFIG_INVALID, "The form config has errors", issues=[issue]
    )
    _patch_forms(
        monkeypatch,
        get_form_by_workflow_id=AsyncMock(return_value=object()),
        upsert_form=AsyncMock(side_effect=error),
    )

    with pytest.raises(ToolError) as exc_info:
        await _call_form_tool("update_form")

    assert str(exc_info.value) == (
        "The form config has errors: "
        "layout.0.field: The workflow has no input named 'laptop'"
    )


# ---------------------------------------------------------------------------
# Trigger tools
# ---------------------------------------------------------------------------

_TRIGGER_SCOPES = frozenset(
    {
        "trigger:read",
        "trigger:create",
        "trigger:update",
        "workflow:execute",
        "agent:execute",
    }
)
_SNS_CONFIG = {
    "kind": "aws_sns",
    "topic_arn": "arn:aws:sns:us-east-1:123456789012:bucket-events",
}
_TRIGGER_TOOL_ARGUMENTS: dict[str, tuple[dict[str, Any], str]] = {
    "list_event_sources": ({}, "trigger:read"),
    "get_event_source": ({"source_id": str(uuid.uuid4())}, "trigger:read"),
    "create_event_source": (
        {
            "name": "bucket",
            "config": mcp_server.EventSourceCreate.model_validate(
                {"name": "x", "config": _SNS_CONFIG}
            ).config,
        },
        "trigger:create",
    ),
    "update_event_source": ({"source_id": str(uuid.uuid4())}, "trigger:update"),
    "get_managed_sns_settings": ({}, "trigger:read"),
    "list_triggers": ({}, "trigger:read"),
    "get_trigger": ({"trigger_id": str(uuid.uuid4())}, "trigger:read"),
    "create_trigger": (
        {
            "name": "uploads",
            "config": mcp_server.TriggerCreate.model_validate(
                {
                    "name": "x",
                    "config": {
                        "kind": "object_storage",
                        "source_id": str(uuid.uuid4()),
                    },
                }
            ).config,
        },
        "trigger:create",
    ),
    "update_trigger": ({"trigger_id": str(uuid.uuid4())}, "trigger:update"),
    "create_trigger_binding": (
        {
            "trigger_id": str(uuid.uuid4()),
            "target": mcp_server.TriggerBindingCreate.model_validate(
                {"target": {"type": "workflow", "workflow_id": str(uuid.uuid4())}}
            ).target,
        },
        "trigger:update",
    ),
    "update_trigger_binding": (
        {"trigger_id": str(uuid.uuid4()), "binding_id": str(uuid.uuid4())},
        "trigger:update",
    ),
    "list_trigger_runs": ({"trigger_id": str(uuid.uuid4())}, "trigger:read"),
    "list_trigger_stopped_events": (
        {"trigger_id": str(uuid.uuid4())},
        "trigger:read",
    ),
    "get_trigger_run_origin": ({"wf_exec_id": "wf_x/exec_y"}, "trigger:read"),
}


def _patch_triggers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scopes: frozenset[str] = _TRIGGER_SCOPES,
    entitled: bool = True,
    **methods: Any,
) -> SimpleNamespace:
    """Stand in for the triggers service behind the MCP trigger tools."""
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=scopes,
    )

    async def _resolve(workspace_id):
        return workspace_id, role

    async def _has_entitlement(entitlement):
        return entitled and entitlement is mcp_server.Entitlement.OBJECT_TRIGGERS

    service = SimpleNamespace(
        role=role, has_entitlement=_has_entitlement, opened=False, **methods
    )

    def _with_session(role):
        service.opened = True
        return _AsyncContext(service)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.TriggersService, "with_session", _with_session)
    return service


def _trigger_binding_read(
    trigger_id: uuid.UUID, **overrides: Any
) -> TriggerBindingRead:
    """A workflow binding as the triggers service reads it."""
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "trigger_id": trigger_id,
        "target_type": TriggerTargetType.WORKFLOW,
        "target_id": uuid.uuid4(),
        "target_name": "Triage",
        "instruction": None,
        "status": "online",
        "health": TriggerBindingHealth.OK,
        "health_reason": None,
        "created_at": now,
        "updated_at": now,
    }
    return TriggerBindingRead.model_validate(values | overrides)


def _trigger_read(trigger_id: uuid.UUID | None = None) -> TriggerRead:
    """An object storage trigger with one binding, as the service reads it."""
    now = datetime.now(UTC)
    trigger_id = trigger_id or uuid.uuid4()
    return TriggerRead(
        id=trigger_id,
        kind=mcp_server.TriggerKind.OBJECT_STORAGE,
        name="Uploads",
        status=mcp_server.TriggerStatus.ONLINE,
        config=ObjectStorageTriggerConfigRead(
            kind=mcp_server.TriggerKind.OBJECT_STORAGE,
            source_id=uuid.uuid4(),
            source_name="Bucket",
            key_prefix="in/",
        ),
        bindings=[_trigger_binding_read(trigger_id)],
        created_at=now,
        updated_at=now,
    )


async def _call_trigger_tool(tool_name: str, /, **arguments: Any) -> Any:
    defaults, _ = _TRIGGER_TOOL_ARGUMENTS[tool_name]
    return await _tool(getattr(mcp_server, tool_name))(
        workspace_id=str(uuid.uuid4()), **(defaults | arguments)
    )


@pytest.mark.anyio
async def test_trigger_tools_are_registered_without_delete_tools() -> None:
    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}

    assert set(_TRIGGER_TOOL_ARGUMENTS) <= tools
    # Removing a source, trigger or binding stays off MCP: take it offline.
    assert not [
        name
        for name in tools
        if name.startswith("delete_") and ("trigger" in name or "event_source" in name)
    ]


@pytest.mark.anyio
async def test_list_triggers_sends_forms_to_list_forms() -> None:
    """Forms are not triggers: list_triggers has no form kind and says so."""
    tool = next(
        tool
        for tool in await mcp_server.mcp.list_tools()
        if tool.name == "list_triggers"
    )

    kinds = tool.parameters["properties"]["kind"]["anyOf"][0]["enum"]
    assert "form" not in kinds
    assert tool.description is not None
    assert "Forms are not listed here" in tool.description
    assert "`list_forms`" in tool.description


_EVENT_SOURCE_TOOLS = [
    name
    for name in _TRIGGER_TOOL_ARGUMENTS
    if "event_source" in name or "managed_sns" in name
]


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", _EVENT_SOURCE_TOOLS)
async def test_event_source_tools_need_the_entitlement(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    # The stand-in service has no methods: a call that got past the gate
    # would fail with a different message.
    service = _patch_triggers(monkeypatch, entitled=False)

    with pytest.raises(ToolError, match="Feature 'object_triggers' requires"):
        await _call_trigger_tool(tool_name)

    assert service.opened


def _stored_source(params: Any, source_id: uuid.UUID) -> SimpleNamespace:
    """An event source row as the service saves it from create or update params."""
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=source_id,
        kind="aws_sns",
        name=params.name or "bucket",
        config=params.config.model_dump(
            mode="json", exclude={"kind"}, exclude_none=True
        ),
        status="online",
        provisioning_status="ready",
        provisioning_error=None,
        subscription_status="confirmed",
        subscription_ref=None,
        endpoint_token="t" * 43,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.anyio
async def test_event_source_tools_set_show_and_clear_the_bucket_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id = uuid.uuid4()
    saved: list[Any] = []

    async def _create(params: Any) -> SimpleNamespace:
        saved.append(params)
        return _stored_source(params, source_id)

    async def _update(_: uuid.UUID, params: Any) -> SimpleNamespace:
        saved.append(params)
        return _stored_source(params, source_id)

    _patch_triggers(
        monkeypatch,
        create_event_source=_create,
        update_event_source=_update,
    )
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    assert "bucket" in json.dumps(tools["create_event_source"].parameters)

    # Through the tool's own argument validation, as an MCP client sends it.
    created = await mcp_server.mcp.call_tool(
        "create_event_source",
        {
            "workspace_id": str(uuid.uuid4()),
            "name": "bucket",
            "config": {**_SNS_CONFIG, "bucket": "arn:aws:s3:::uploads-bucket"},
        },
    )
    assert created.structured_content is not None
    assert created.structured_content["config"]["bucket"] == "uploads-bucket"
    assert saved[-1].config.bucket == "uploads-bucket"

    # The argument check refuses it before the service runs.
    with pytest.raises(MCPError, match="Not an S3 bucket name"):
        await mcp_server.mcp.call_tool(
            "create_event_source",
            {
                "workspace_id": str(uuid.uuid4()),
                "name": "bucket",
                "config": {**_SNS_CONFIG, "bucket": "Not A Bucket"},
            },
        )

    cleared = await mcp_server.mcp.call_tool(
        "update_event_source",
        {
            "workspace_id": str(uuid.uuid4()),
            "source_id": str(source_id),
            "config": _SNS_CONFIG,
        },
    )
    assert cleared.structured_content is not None
    assert cleared.structured_content["config"].get("bucket") is None
    assert saved[-1].config.bucket is None
    assert len(saved) == 2

    assert len(saved) == 2


_MANAGED_CONFIG = {
    "kind": "aws_sns_managed",
    "bucket": "arn:aws:s3:::uploads-bucket",
    "aws_account_id": "123456789012",
    "region": "us-east-1",
}
_MANAGED_TOPIC_ARN = "arn:aws:sns:us-east-1:987654321098:tracecat-ingest-" + "a" * 32


def _stored_managed_source(
    params: Any, source_id: uuid.UUID, *, topic_arn: str | None
) -> SimpleNamespace:
    """A managed source row as the service saves it, with its topic once made."""
    stored = _stored_source(params, source_id)
    stored.kind = "aws_sns_managed"
    if topic_arn is not None:
        stored.config = {**stored.config, "topic_arn": topic_arn}
    stored.provisioning_status = "ready" if topic_arn else "pending"
    stored.subscription_status = "confirmed" if topic_arn else "pending"
    return stored


@pytest.mark.anyio
async def test_event_source_tools_create_update_and_show_a_managed_sns_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id = uuid.uuid4()
    saved: list[Any] = []

    async def _create(params: Any) -> SimpleNamespace:
        saved.append(params)
        return _stored_managed_source(params, source_id, topic_arn=None)

    async def _update(requested_id: uuid.UUID, params: Any) -> SimpleNamespace:
        assert requested_id == source_id
        saved.append(params)
        return _stored_managed_source(params, source_id, topic_arn=_MANAGED_TOPIC_ARN)

    _patch_triggers(
        monkeypatch, create_event_source=_create, update_event_source=_update
    )

    # Through the tool's own argument validation, as an MCP client sends it.
    created = await mcp_server.mcp.call_tool(
        "create_event_source",
        {
            "workspace_id": str(uuid.uuid4()),
            "name": "managed-bucket",
            "config": _MANAGED_CONFIG,
        },
    )
    content = created.structured_content
    assert content is not None
    assert content["kind"] == "aws_sns_managed"
    assert content["provisioning_status"] == "pending"
    assert content["config"]["bucket"] == "uploads-bucket"
    assert content["config"].get("topic_arn") is None
    # Tracecat subscribes its own topic: there is no URL to hand out.
    assert "endpoint_url" not in content
    assert isinstance(saved[-1].config, AwsSnsManagedSourceConfig)

    updated = await mcp_server.mcp.call_tool(
        "update_event_source",
        {
            "workspace_id": str(uuid.uuid4()),
            "source_id": str(source_id),
            "config": {**_MANAGED_CONFIG, "aws_account_id": "210987654321"},
            "status": "online",
        },
    )
    content = updated.structured_content
    assert content is not None
    assert content["provisioning_status"] == "ready"
    assert content["config"]["topic_arn"] == _MANAGED_TOPIC_ARN
    assert "endpoint_url" not in content
    assert saved[-1].config.aws_account_id == "210987654321"
    assert len(saved) == 2

    # The argument check refuses a bad account ID before the service runs.
    with pytest.raises(MCPError, match="aws_account_id"):
        await mcp_server.mcp.call_tool(
            "create_event_source",
            {
                "workspace_id": str(uuid.uuid4()),
                "name": "managed-bucket",
                "config": {**_MANAGED_CONFIG, "aws_account_id": "1234"},
            },
        )
    assert len(saved) == 2


@pytest.mark.anyio
async def test_event_source_tools_pass_managed_sns_refusals_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = mcp_server.TriggerError(
        TriggerErrorCode.INVALID,
        "A managed SNS source's region cannot change.",
    )
    _patch_triggers(monkeypatch, update_event_source=AsyncMock(side_effect=refusal))

    with pytest.raises(ToolError, match="region cannot change"):
        await _call_trigger_tool(
            "update_event_source",
            config=mcp_server.EventSourceCreate.model_validate(
                {"name": "x", "config": {**_MANAGED_CONFIG, "region": "eu-west-1"}}
            ).config,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enabled", "regions"), [(False, ()), (True, ("us-east-1", "eu-west-1"))]
)
async def test_get_managed_sns_settings_reports_the_deployment_settings(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, regions: tuple[str, ...]
) -> None:
    _patch_triggers(monkeypatch)
    monkeypatch.setattr(tracecat_config, "TRACECAT__MANAGED_SNS_ENABLED", enabled)
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", regions
    )

    result = await _call_trigger_tool("get_managed_sns_settings")

    assert result.enabled is enabled
    assert result.allowed_regions == list(regions)


@pytest.mark.anyio
async def test_trigger_tools_leave_the_entitlement_to_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schedules need no plan feature; the service checks each kind's, and
    counts the triggers a missing feature hides."""
    hidden = LockedTriggerCount(
        kind=mcp_server.TriggerKind.OBJECT_STORAGE,
        entitlement=mcp_server.Entitlement.OBJECT_TRIGGERS,
        count=2,
    )
    page = TriggerListResponse(items=[], locked=[hidden])
    _patch_triggers(
        monkeypatch, entitled=False, list_triggers=AsyncMock(return_value=page)
    )

    result = await _call_trigger_tool("list_triggers", kind="schedule")

    assert result.items == []
    assert [item.model_dump() for item in result.locked] == [
        {"kind": "object_storage", "count": 2, "entitlement": "object_triggers"}
    ]

    denied = mcp_server.EntitlementRequired("object_triggers")
    _patch_triggers(
        monkeypatch, entitled=False, create_trigger=AsyncMock(side_effect=denied)
    )
    with pytest.raises(ToolError, match="Feature 'object_triggers' requires"):
        await _call_trigger_tool("create_trigger")


@pytest.mark.anyio
async def test_create_trigger_accepts_a_schedule_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger_id, read = uuid.uuid4(), _trigger_read()
    create_trigger = AsyncMock(return_value=SimpleNamespace(id=trigger_id))
    _patch_triggers(
        monkeypatch,
        create_trigger=create_trigger,
        get_trigger=AsyncMock(return_value=read),
    )
    workflow_id = uuid.uuid4()
    config = mcp_server.TriggerCreate.model_validate(
        {
            "name": "x",
            "config": {
                "kind": "schedule",
                "workflow_id": str(workflow_id),
                "cron": "0 9 * * *",
            },
        }
    ).config

    result = await _call_trigger_tool(
        "create_trigger", name="Nightly", config=config, status="online"
    )

    assert result.id == read.id
    [call] = create_trigger.await_args_list
    params = call.args[0]
    assert params.name == "Nightly"
    assert params.status is mcp_server.TriggerStatus.ONLINE
    assert params.config.kind is mcp_server.TriggerKind.SCHEDULE
    assert params.config.workflow_id == workflow_id
    assert params.config.cron == "0 9 * * *"


@pytest.mark.anyio
async def test_create_trigger_accepts_a_case_trigger_with_no_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A case trigger config without ``workflow_id`` reaches the service as a
    case trigger with no workflow of its own; the service checks the plan."""
    trigger_id, read = uuid.uuid4(), _trigger_read()
    create_trigger = AsyncMock(return_value=SimpleNamespace(id=trigger_id))
    _patch_triggers(
        monkeypatch,
        create_trigger=create_trigger,
        get_trigger=AsyncMock(return_value=read),
    )
    config = mcp_server.TriggerCreate.model_validate(
        {
            "name": "x",
            "config": {"kind": "case_trigger", "event_types": ["case_updated"]},
        }
    ).config

    result = await _call_trigger_tool(
        "create_trigger", name="Case triage", config=config
    )

    assert result.id == read.id
    [call] = create_trigger.await_args_list
    params = call.args[0]
    assert params.config.kind is mcp_server.TriggerKind.CASE_TRIGGER
    assert params.config.workflow_id is None
    assert [e.value for e in params.config.event_types] == ["case_updated"]
    assert "status" not in params.model_fields_set


@pytest.mark.anyio
async def test_trigger_tools_take_the_webhook_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger_id, read = uuid.uuid4(), _trigger_read()
    create_trigger = AsyncMock(return_value=SimpleNamespace(id=trigger_id))
    page = TriggerListResponse(items=[])
    list_triggers = AsyncMock(return_value=page)
    _patch_triggers(
        monkeypatch,
        entitled=False,
        create_trigger=create_trigger,
        get_trigger=AsyncMock(return_value=read),
        list_triggers=list_triggers,
    )
    workflow_id = uuid.uuid4()
    config = mcp_server.TriggerCreate.model_validate(
        {
            "name": "x",
            "config": {
                "kind": "webhook",
                "workflow_id": str(workflow_id),
                "methods": ["GET", "POST"],
                "allowlisted_cidrs": ["10.0.0.1"],
            },
        }
    ).config

    result = await _call_trigger_tool("create_trigger", name="Intake", config=config)
    await _call_trigger_tool("list_triggers", kind="webhook")

    assert result.id == read.id
    [call] = create_trigger.await_args_list
    params = call.args[0]
    assert params.config.kind is mcp_server.TriggerKind.WEBHOOK
    assert params.config.workflow_id == workflow_id
    # No status given: the webhook keeps its own (a live one stays live).
    assert "status" not in params.model_fields_set
    assert params.config.methods == ["GET", "POST"]
    assert params.config.allowlisted_cidrs == ["10.0.0.1/32"]
    [list_call] = list_triggers.await_args_list
    assert list_call.kwargs["kind"] is mcp_server.TriggerKind.WEBHOOK


@pytest.mark.anyio
async def test_update_trigger_sets_webhook_wait_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait mode travels in the webhook config; the service checks the plan."""
    trigger_id, read = uuid.uuid4(), _trigger_read()
    update_trigger = AsyncMock()
    _patch_triggers(
        monkeypatch,
        update_trigger=update_trigger,
        get_trigger=AsyncMock(return_value=read),
    )
    workflow_id = uuid.uuid4()
    config = mcp_server.TriggerUpdate.model_validate(
        {
            "config": {
                "kind": "webhook",
                "workflow_id": str(workflow_id),
                "awaitable": False,
            }
        }
    ).config

    result = await _call_trigger_tool(
        "update_trigger", trigger_id=str(trigger_id), config=config
    )

    assert result.id == read.id
    [call] = update_trigger.await_args_list
    params = call.args[1]
    assert params.config.awaitable is False
    assert params.config.model_fields_set == {"kind", "workflow_id", "awaitable"}


@pytest.mark.anyio
async def test_trigger_tools_take_the_case_trigger_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger_id, read = uuid.uuid4(), _trigger_read()
    create_trigger = AsyncMock(return_value=SimpleNamespace(id=trigger_id))
    list_triggers = AsyncMock(return_value=TriggerListResponse(items=[]))
    _patch_triggers(
        monkeypatch,
        entitled=False,
        create_trigger=create_trigger,
        get_trigger=AsyncMock(return_value=read),
        list_triggers=list_triggers,
    )
    workflow_id = uuid.uuid4()
    config = mcp_server.TriggerCreate.model_validate(
        {
            "name": "x",
            "config": {
                "kind": "case_trigger",
                "workflow_id": str(workflow_id),
                "event_types": ["case_closed", "case_closed"],
                "tag_filters": [" phishing ", ""],
            },
        }
    ).config

    result = await _call_trigger_tool("create_trigger", name="Closed", config=config)
    await _call_trigger_tool("list_triggers", kind="case_trigger")

    assert result.id == read.id
    [call] = create_trigger.await_args_list
    params = call.args[0]
    assert params.config.kind is mcp_server.TriggerKind.CASE_TRIGGER
    assert params.config.workflow_id == workflow_id
    # No status given: the case trigger keeps its own (a live one stays live).
    assert "status" not in params.model_fields_set
    assert params.config.event_types == ["case_closed"]
    assert params.config.tag_filters == ["phishing"]
    [list_call] = list_triggers.await_args_list
    assert list_call.kwargs["kind"] is mcp_server.TriggerKind.CASE_TRIGGER


@pytest.mark.anyio
async def test_trigger_tools_take_the_table_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger_id, read = uuid.uuid4(), _trigger_read()
    create_trigger = AsyncMock(return_value=SimpleNamespace(id=trigger_id))
    list_triggers = AsyncMock(return_value=TriggerListResponse(items=[]))
    _patch_triggers(
        monkeypatch,
        entitled=False,
        create_trigger=create_trigger,
        get_trigger=AsyncMock(return_value=read),
        list_triggers=list_triggers,
    )
    table_id = uuid.uuid4()
    config = mcp_server.TriggerCreate.model_validate(
        {
            "name": "x",
            "config": {
                "kind": "table",
                "table_id": str(table_id),
                "operations": ["update", "insert"],
                "filter": {"and": [{"field": "severity", "op": "eq", "value": "high"}]},
            },
        }
    ).config

    result = await _call_trigger_tool("create_trigger", name="High", config=config)
    await _call_trigger_tool("list_triggers", kind="table")

    assert result.id == read.id
    [call] = create_trigger.await_args_list
    params = call.args[0]
    assert params.config.kind is mcp_server.TriggerKind.TABLE
    assert params.config.table_id == table_id
    assert [op.value for op in params.config.operations] == ["insert", "update"]
    [list_call] = list_triggers.await_args_list
    assert list_call.kwargs["kind"] is mcp_server.TriggerKind.TABLE

    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    kinds = tools["list_triggers"].parameters["properties"]["kind"]["anyOf"][0]["enum"]
    assert "table" in kinds
    assert "table_triggers" in (tools["create_trigger"].description or "")


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", list(_TRIGGER_TOOL_ARGUMENTS))
async def test_trigger_tools_need_their_scope(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    _, scope = _TRIGGER_TOOL_ARGUMENTS[tool_name]
    # `trigger:update` also grants `trigger:read`.
    implied_by = {"trigger:update"} if scope == "trigger:read" else set()
    _patch_triggers(monkeypatch, scopes=_TRIGGER_SCOPES - {scope} - implied_by)

    with pytest.raises(ToolError, match=f"Missing required scope: .*{scope}"):
        await _call_trigger_tool(tool_name)


@pytest.mark.anyio
async def test_list_triggers_passes_its_filters_to_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = TriggerListResponse(items=[])
    list_triggers = AsyncMock(return_value=page)
    _patch_triggers(monkeypatch, list_triggers=list_triggers)
    workflow_id, preset_id, source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    result = await _call_trigger_tool(
        "list_triggers",
        kind="object_storage",
        source_id=source_id,
        workflow_id=str(workflow_id),
        agent_preset_id=preset_id,
        status="online",
        search="uploads",
        order_by="name",
        sort="desc",
        limit=5,
    )

    assert result.items == []
    assert result.counts == []
    [call] = list_triggers.await_args_list
    assert call.args[0].limit == 5
    assert call.kwargs == {
        "kind": mcp_server.TriggerKind.OBJECT_STORAGE,
        "source_id": source_id,
        "workflow_id": mcp_server.WorkflowUUID.new(workflow_id),
        "agent_preset_id": preset_id,
        "status": mcp_server.TriggerStatus.ONLINE,
        "search": "uploads",
        "order_by": "name",
        "sort": "desc",
    }


@pytest.mark.anyio
async def test_list_triggers_sorts_newest_first_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_triggers = AsyncMock(return_value=TriggerListResponse(items=[]))
    _patch_triggers(monkeypatch, list_triggers=list_triggers)

    await _call_trigger_tool("list_triggers")

    [call] = list_triggers.await_args_list
    assert call.kwargs["order_by"] == "created_at"
    assert call.kwargs["sort"] is None


@pytest.mark.anyio
async def test_list_triggers_offers_the_route_sort_fields() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    properties = tools["list_triggers"].parameters["properties"]

    assert properties["order_by"]["enum"] == ["created_at", "name", "kind", "status"]
    assert {"enum": ["asc", "desc"], "type": "string"} in properties["sort"]["anyOf"]


@pytest.mark.anyio
async def test_list_triggers_caps_search_as_the_route_does() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    search = tools["list_triggers"].parameters["properties"]["search"]

    assert {"type": "string", "maxLength": 255} in search["anyOf"]


@pytest.mark.anyio
async def test_update_trigger_builds_the_update_and_reads_it_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger_id, read = uuid.uuid4(), _trigger_read()
    update_trigger = AsyncMock()
    _patch_triggers(
        monkeypatch,
        update_trigger=update_trigger,
        get_trigger=AsyncMock(return_value=read),
    )

    result = await _call_trigger_tool(
        "update_trigger", trigger_id=str(trigger_id), status="offline"
    )

    assert result.id == read.id
    update_trigger.assert_awaited_once_with(
        trigger_id,
        mcp_server.TriggerUpdate(status=mcp_server.TriggerStatus.OFFLINE),
    )


@pytest.mark.anyio
async def test_execute_scope_denials_from_the_service_reach_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = ScopeDeniedError(
        required_scopes=["workflow:execute"], missing_scopes=["workflow:execute"]
    )
    _patch_triggers(
        monkeypatch,
        create_binding=AsyncMock(side_effect=denied),
        update_binding=AsyncMock(side_effect=denied),
    )

    for tool_name in ("create_trigger_binding", "update_trigger_binding"):
        with pytest.raises(
            ToolError, match="^Missing required scope: workflow:execute$"
        ):
            await _call_trigger_tool(tool_name)


@pytest.mark.anyio
async def test_unexpected_trigger_tool_errors_hide_their_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = RuntimeError("relation trigger: constraint uq_x, value 'internal'")
    _patch_triggers(monkeypatch, get_trigger=AsyncMock(side_effect=secret))

    with pytest.raises(ToolError, match="^Failed to get trigger$"):
        await _call_trigger_tool("get_trigger")


@pytest.mark.anyio
async def test_trigger_tool_reports_service_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.triggers.enums import TriggerErrorCode

    error = mcp_server.TriggerError(TriggerErrorCode.NOT_FOUND, "Trigger not found")
    _patch_triggers(monkeypatch, get_trigger=AsyncMock(side_effect=error))

    with pytest.raises(ToolError, match="^Trigger not found$"):
        await _call_trigger_tool("get_trigger")


@pytest.mark.anyio
async def test_schedule_targets_use_the_binding_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schedule's other targets go through the service, refusals included."""
    from tracecat.triggers.enums import TriggerErrorCode
    from tracecat.triggers.handlers.schedule import _SCHEDULE_TARGET_FIXED

    trigger_id = uuid.uuid4()
    target = mcp_server.TriggerBindingCreate.model_validate(
        {
            "target": {
                "type": "agent",
                "agent_preset_id": str(uuid.uuid4()),
                "instruction": "Summarize the night",
            }
        }
    ).target
    binding = SimpleNamespace(id=uuid.uuid4())
    read = _trigger_binding_read(trigger_id, id=binding.id)
    create_binding = AsyncMock(return_value=binding)
    _patch_triggers(
        monkeypatch,
        create_binding=create_binding,
        read_binding=AsyncMock(return_value=read),
    )

    result = await _call_trigger_tool(
        "create_trigger_binding", trigger_id=str(trigger_id), target=target
    )

    assert result.id == binding.id
    create_binding.assert_awaited_once_with(
        trigger_id,
        mcp_server.TriggerBindingCreate(
            target=target, status=mcp_server.TriggerStatus.ONLINE
        ),
    )

    # Without trigger_targets the service keeps today's refusal.
    locked = mcp_server.TriggerError(TriggerErrorCode.INVALID, _SCHEDULE_TARGET_FIXED)
    _patch_triggers(monkeypatch, create_binding=AsyncMock(side_effect=locked))
    with pytest.raises(ToolError, match="runs its schedule's workflow only"):
        await _call_trigger_tool(
            "create_trigger_binding", trigger_id=str(trigger_id), target=target
        )


@pytest.mark.anyio
async def test_trigger_tools_return_binding_health_and_bind_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list_triggers, get_trigger, create_trigger_binding and update_trigger_binding expose binding health."""
    now = datetime.now(UTC)
    trigger_id = uuid.uuid4()
    workflow_id = uuid.uuid4()
    unhealthy = TriggerBindingRead(
        id=uuid.uuid4(),
        trigger_id=trigger_id,
        target_type=TriggerTargetType.WORKFLOW,
        target_id=workflow_id,
        target_name="Draft workflow",
        instruction=None,
        status=mcp_server.TriggerStatus.ONLINE,
        health=TriggerBindingHealth.CANNOT_START,
        health_reason=(
            "This workflow has not been published yet. Publish it before"
            " events can start it."
        ),
        created_at=now,
        updated_at=now,
    )
    trigger = TriggerRead(
        id=trigger_id,
        kind=mcp_server.TriggerKind.OBJECT_STORAGE,
        name="Uploads",
        status=mcp_server.TriggerStatus.ONLINE,
        config=ObjectStorageTriggerConfigRead(
            kind=mcp_server.TriggerKind.OBJECT_STORAGE,
            source_id=uuid.uuid4(),
            source_name="Bucket",
            key_prefix="",
        ),
        bindings=[unhealthy],
        created_at=now,
        updated_at=now,
    )
    page = TriggerListResponse(items=[trigger])
    _patch_triggers(
        monkeypatch,
        list_triggers=AsyncMock(return_value=page),
        get_trigger=AsyncMock(return_value=trigger),
        create_binding=AsyncMock(return_value=SimpleNamespace(id=unhealthy.id)),
        update_binding=AsyncMock(return_value=SimpleNamespace(id=unhealthy.id)),
        read_binding=AsyncMock(return_value=unhealthy),
    )

    listed = await _call_trigger_tool("list_triggers")
    assert listed.items[0].bindings[0].health == "cannot_start"
    assert listed.items[0].bindings[0].health_reason == unhealthy.health_reason

    fetched = await _call_trigger_tool("get_trigger", trigger_id=str(trigger_id))
    assert fetched.bindings[0].health == "cannot_start"

    target = mcp_server.TriggerBindingCreate.model_validate(
        {"target": {"type": "workflow", "workflow_id": str(workflow_id)}}
    ).target
    created = await _call_trigger_tool(
        "create_trigger_binding", trigger_id=str(trigger_id), target=target
    )
    assert created.health == "cannot_start"
    assert created.health_reason == unhealthy.health_reason

    updated = await _call_trigger_tool(
        "update_trigger_binding",
        trigger_id=str(trigger_id),
        binding_id=str(unhealthy.id),
        status="online",
    )
    assert updated.health == "cannot_start"

    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name in ("list_triggers", "get_trigger", "create_trigger_binding"):
        assert "cannot_start" in (tools[name].description or "")


@pytest.mark.anyio
async def test_trigger_run_tools_read_through_the_runs_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _patch_triggers(monkeypatch, session=object())
    trigger_id = uuid.uuid4()
    run = TriggerRunRead(
        target_type=TriggerTargetType.WORKFLOW,
        wf_exec_id="wf_x/exec_y",
        status="COMPLETED",
        start_time=datetime.now(UTC),
    )
    origin = TriggerRunOrigin(
        trigger_id=trigger_id,
        name="Firewall queue",
        kind="event_queue",
        deleted=False,
    )
    runs = SimpleNamespace(
        list_runs=AsyncMock(
            return_value=SimpleNamespace(
                items=[run],
                next_cursor="n",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )
        ),
        list_stopped_events=AsyncMock(
            return_value=SimpleNamespace(
                items=[], next_cursor=None, has_more=False, has_previous=False
            )
        ),
        run_origin=AsyncMock(return_value=origin),
    )
    built: list[tuple[object, object]] = []

    def _runs_service(session: object, role: object) -> SimpleNamespace:
        built.append((session, role))
        return runs

    monkeypatch.setattr(mcp_server, "TriggerRunsService", _runs_service)

    workflow_id = uuid.uuid4()
    page = await _call_trigger_tool(
        "list_trigger_runs",
        trigger_id=str(trigger_id),
        status=["RUNNING", "FAILED"],
        workflow_id=str(workflow_id),
        target_type="workflow",
        limit=5,
        cursor="c",
    )
    stopped = await _call_trigger_tool(
        "list_trigger_stopped_events", trigger_id=str(trigger_id)
    )
    found = await _call_trigger_tool("get_trigger_run_origin")

    assert (page.next_cursor, page.has_more) == ("n", True)
    assert [item.model_dump() for item in page.items] == [
        run.model_dump(mode="json", exclude_none=True) | {"start_time": run.start_time}
    ]
    [call] = runs.list_runs.await_args_list
    assert call.args[0] == trigger_id
    assert (call.args[1].limit, call.args[1].cursor) == (5, "c")
    assert call.kwargs == {
        "statuses": {"RUNNING", "FAILED"},
        "workflow_id": mcp_server.WorkflowUUID.new(workflow_id),
        "target_type": mcp_server.TriggerTargetType.WORKFLOW,
    }
    assert stopped.items == []
    assert found.model_dump() == {
        "trigger_id": trigger_id,
        "name": "Firewall queue",
        "kind": "event_queue",
        "deleted": False,
    }
    runs.run_origin.assert_awaited_once_with(wf_exec_id="wf_x/exec_y", session_id=None)
    # Same session and role as the trigger tools' checks.
    assert built == [(service.session, service.role)] * 3


_TRIGGER_DOMAIN_ANNOTATIONS: dict[str, str] = {
    "get_webhook": "_READ_ONLY",
    "update_webhook": "_IDEMPOTENT",
    "get_case_trigger": "_READ_ONLY",
    "update_case_trigger": "_IDEMPOTENT",
    "list_forms": "_READ_ONLY",
    "get_form": "_READ_ONLY",
    "update_form": "_IDEMPOTENT",
    "list_event_sources": "_READ_ONLY",
    "get_event_source": "_READ_ONLY",
    "get_managed_sns_settings": "_READ_ONLY",
    "create_event_source": "_ADDITIVE",
    "update_event_source": "_IDEMPOTENT",
    "list_triggers": "_READ_ONLY",
    "get_trigger": "_READ_ONLY",
    "list_trigger_runs": "_READ_ONLY",
    "list_trigger_stopped_events": "_READ_ONLY",
    "get_trigger_run_origin": "_READ_ONLY",
    "create_trigger": "_ADDITIVE",
    "update_trigger": "_IDEMPOTENT",
    "create_trigger_binding": "_ADDITIVE",
    "update_trigger_binding": "_IDEMPOTENT",
    "list_workflow_tags": "_READ_ONLY",
    "create_workflow_tag": "_ADDITIVE",
    "update_workflow_tag": "_IDEMPOTENT",
    "delete_workflow_tag": "_DESTRUCTIVE",
    "list_tags_for_workflow": "_READ_ONLY",
    "add_workflow_tag": "_IDEMPOTENT",
    "remove_workflow_tag": "_DESTRUCTIVE",
}


@pytest.mark.anyio
async def test_trigger_domain_tools_are_annotated_and_lean() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    for name, preset in _TRIGGER_DOMAIN_ANNOTATIONS.items():
        tool = tools[name]
        assert tool.annotations == getattr(mcp_server, preset), name
        # Parameters are described in the schema, not in an `Args:` block.
        assert "Args:" not in (tool.description or ""), name
        assert tool.output_schema is not None, name
        # Backend read models (and their nested definitions) stay out.
        assert len(json.dumps(tool.output_schema)) < 2000, name


@pytest.mark.anyio
async def test_trigger_config_schemas_name_every_backend_field() -> None:
    """The hand-written config schemas offer what the backend models accept."""
    from pydantic import TypeAdapter

    from tracecat.triggers.schemas import (
        BindingTarget,
        EventSourceConfig,
        TriggerConfig,
    )

    def backend(model: Any, key: str) -> dict[str, tuple[set[str], set[str]]]:
        defs = TypeAdapter(model).json_schema()["$defs"]
        return {
            schema["properties"][key]["const"]: (
                set(schema["properties"]),
                set(schema.get("required", [])),
            )
            for schema in defs.values()
            if "const" in schema.get("properties", {}).get(key, {})
        }

    def declared(schema: dict[str, Any], key: str) -> dict[str, Any]:
        return {
            branch["properties"][key]["const"]: (
                set(branch["properties"]),
                set(branch["required"]),
            )
            for branch in schema["oneOf"]
        }

    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    def parameter(tool_name: str, name: str) -> dict[str, Any]:
        return tools[tool_name].parameters["properties"][name]

    assert declared(parameter("create_trigger", "config"), "kind") == backend(
        TriggerConfig, "kind"
    )
    assert declared(parameter("create_event_source", "config"), "kind") == backend(
        EventSourceConfig, "kind"
    )
    assert declared(parameter("create_trigger_binding", "target"), "type") == backend(
        BindingTarget, "type"
    )


@pytest.mark.anyio
async def test_trigger_lists_are_summaries_and_get_has_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = _trigger_read()
    binding = trigger.bindings[0].model_copy(update={"instruction": "Triage it"})
    trigger = trigger.model_copy(update={"bindings": [binding]})
    _patch_triggers(
        monkeypatch,
        list_triggers=AsyncMock(return_value=TriggerListResponse(items=[trigger])),
        get_trigger=AsyncMock(return_value=trigger),
    )

    listed = (await _call_trigger_tool("list_triggers")).model_dump(mode="json")
    fetched = (
        await _call_trigger_tool("get_trigger", trigger_id=str(trigger.id))
    ).model_dump(mode="json")

    # get_trigger returns everything the service read, nulls left out.
    assert fetched == trigger.model_dump(mode="json", exclude_none=True)
    [summary] = listed["items"]
    assert summary["config"] == fetched["config"]
    assert summary["config"]["source_name"] == "Bucket"
    assert set(fetched) - set(summary) == {"created_at", "updated_at"}
    assert set(fetched["bindings"][0]) - set(summary["bindings"][0]) == {
        "trigger_id",
        "instruction",
        "created_at",
        "updated_at",
    }
    assert summary["bindings"][0]["target_id"] == str(binding.target_id)


@pytest.mark.anyio
async def test_update_webhook_sets_include_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = SimpleNamespace(workspace_id=uuid.uuid4())

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return role.workspace_id, role

    @contextlib.asynccontextmanager
    async def _session() -> AsyncIterator[object]:
        yield object()

    update_webhook = AsyncMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "get_async_session_context_manager", _session)
    monkeypatch.setattr(mcp_server.webhook_service, "update_webhook", update_webhook)

    await _tool(mcp_server.update_webhook)(
        workspace_id=str(role.workspace_id),
        workflow_id=str(uuid.uuid4()),
        include_headers=True,
    )

    [call] = update_webhook.await_args_list
    params = call.kwargs["params"]
    # Only the argument passed is set, so nothing else is overwritten.
    assert params.model_dump(exclude_unset=True) == {"include_headers": True}


@pytest.mark.anyio
async def test_list_workflow_action_runs_marks_lockable_and_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    workflow_id = mcp_server.WorkflowUUID.new_uuid4()
    events = {
        "wf_example/exec_ok": [SimpleNamespace(action_ref="a", status="COMPLETED")],
        "wf_example/exec_failed": [SimpleNamespace(action_ref="a", status="FAILED")],
        "wf_example/exec_absent": [SimpleNamespace(action_ref="b", status="COMPLETED")],
    }

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    async def _actions(_ws: Any, _wf: Any) -> dict[str, Any]:
        return {"a": SimpleNamespace(locked_execution_id="wf_example/exec_ok")}

    class _ExecutionService:
        async def list_executions_paginated(self, **_: Any) -> SimpleNamespace:
            return SimpleNamespace(
                items=[
                    SimpleNamespace(
                        id=exec_id,
                        run_id="run",
                        status=WorkflowExecutionStatus.COMPLETED,
                        start_time=datetime.now(UTC),
                        close_time=None,
                        typed_search_attributes=None,
                    )
                    for exec_id in events
                ]
            )

        async def list_workflow_execution_events_compact(self, exec_id: str) -> Any:
            return events[exec_id]

        async def get_execution(self, exec_id: str) -> Any:
            return object() if exec_id in events else None

    async def _connect(*, role: Any) -> _ExecutionService:
        return _ExecutionService()

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_draft_actions_by_ref", _actions)
    monkeypatch.setattr(mcp_server.WorkflowExecutionsService, "connect", _connect)

    payload = _payload(
        await _tool(mcp_server.list_workflow_action_runs)(
            workspace_id=workspace_id, workflow_id=str(workflow_id), ref="a"
        )
    )
    assert payload["locked_execution_id"] == "wf_example/exec_ok"
    assert payload["locked_run_available"] is True
    runs = {run["execution_id"]: run for run in payload["runs"]}
    assert (
        runs["wf_example/exec_ok"]["lockable"] and runs["wf_example/exec_ok"]["locked"]
    )
    assert runs["wf_example/exec_failed"]["action_status"] == "FAILED"
    assert not runs["wf_example/exec_failed"]["lockable"]
    assert runs["wf_example/exec_absent"]["action_status"] is None
    assert not runs["wf_example/exec_absent"]["lockable"]


def _patch_action_service(monkeypatch: pytest.MonkeyPatch, updates: list[Any]) -> None:
    from tracecat.workflow.actions.service import WorkflowActionService

    action = SimpleNamespace(ref="a", locked_execution_id="wf_example/exec_old")

    class _Service:
        async def list_actions(self, _wf: Any) -> list[Any]:
            return [action]

        async def update_action(self, target: Any, params: Any) -> Any:
            updates.append(params.model_dump(exclude_unset=True))
            target.locked_execution_id = params.locked_execution_id
            return target

    monkeypatch.setattr(
        WorkflowActionService, "with_session", lambda role: _AsyncContext(_Service())
    )


@pytest.mark.anyio
async def test_lock_workflow_action_locks_and_unlocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    workflow_id = mcp_server.WorkflowUUID.new_uuid4()
    updates: list[Any] = []

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    async def _load(_ws: Any, _exec_id: str) -> tuple[Any, list[Any]]:
        return None, [SimpleNamespace(action_ref="a", status="COMPLETED")]

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_load_execution_with_events", _load)
    _patch_action_service(monkeypatch, updates)

    locked = _payload(
        await _tool(mcp_server.lock_workflow_action)(
            workspace_id=workspace_id,
            workflow_id=str(workflow_id),
            ref="a",
            execution_id="wf_example/exec_new",
        )
    )
    unlocked = _payload(
        await _tool(mcp_server.lock_workflow_action)(
            workspace_id=workspace_id,
            workflow_id=str(workflow_id),
            ref="a",
            execution_id=None,
        )
    )
    assert locked["locked_execution_id"] == "wf_example/exec_new"
    assert unlocked["locked_execution_id"] is None
    assert updates == [
        {"locked_execution_id": "wf_example/exec_new"},
        {"locked_execution_id": None},
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["FAILED", None])
async def test_lock_workflow_action_rejects_unusable_run(
    monkeypatch: pytest.MonkeyPatch, status: str | None
) -> None:
    workspace_id = uuid.uuid4()
    updates: list[Any] = []

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    async def _load(_ws: Any, _exec_id: str) -> tuple[Any, list[Any]]:
        if status is None:
            return None, []
        return None, [SimpleNamespace(action_ref="a", status=status)]

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_load_execution_with_events", _load)
    _patch_action_service(monkeypatch, updates)

    with pytest.raises(ToolError, match="did not complete"):
        await _tool(mcp_server.lock_workflow_action)(
            workspace_id=workspace_id,
            workflow_id=str(mcp_server.WorkflowUUID.new_uuid4()),
            ref="a",
            execution_id="wf_example/exec_bad",
        )
    assert updates == []


def test_auto_generate_layout_leaves_room_below_trigger():
    layout = layout_module.auto_generate_layout(
        [
            {"ref": "first", "depends_on": []},
            {"ref": "second", "depends_on": ["first"]},
        ]
    )
    first, second = layout["actions"]
    trigger_gap = first["y"] - (
        layout["trigger"]["y"] + layout_module.TRIGGER_NODE_HEIGHT
    )
    row_gap = second["y"] - (first["y"] + layout_module.ACTION_NODE_HEIGHT)

    assert trigger_gap == row_gap > 0


def _variable_stub(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "splunk",
        "description": None,
        "environment": "default",
        "values": {"url": "https://splunk.example.com"},
        "tags": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_variables_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scopes: frozenset[str],
    existing: SimpleNamespace | None = None,
    write_error: Exception | None = None,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {
        "create": [],
        "lookup": [],
        "update": [],
        "delete": [],
    }

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Any]:
        return uuid.uuid4(), SimpleNamespace(scopes=scopes)

    class _VariablesService:
        async def create_variable(self, params):
            calls["create"].append(params)
            if write_error is not None:
                raise write_error
            return _variable_stub(
                name=params.name,
                description=params.description,
                environment=params.environment,
                values=params.values,
                tags=params.tags,
            )

        async def get_variable_by_name(self, name, *, environment=None):
            calls["lookup"].append((name, environment))
            if existing is None:
                raise TracecatNotFoundError(f"Variable {name} not found")
            return existing

        async def update_variable(self, variable, params):
            calls["update"].append(params)
            if write_error is not None:
                raise write_error
            for field, value in params.model_dump(exclude_unset=True).items():
                setattr(variable, field, value)
            return variable

        async def delete_variable(self, variable):
            calls["delete"].append(variable)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.VariablesService,
        "with_session",
        lambda role: _AsyncContext(_VariablesService()),
    )
    return calls


@pytest.mark.anyio
async def test_create_variable_returns_created_variable(monkeypatch):
    calls = _patch_variables_service(
        monkeypatch, scopes=frozenset({"variable:create", "variable:read"})
    )

    payload = _payload(
        await _tool(mcp_server.create_variable)(
            workspace_id=str(uuid.uuid4()),
            name="splunk",
            values={"url": "https://splunk.example.com", "index": "main"},
            description="Splunk config",
        )
    )

    assert payload["name"] == "splunk"
    assert payload["keys"] == ["index", "url"]
    assert payload["values"]["index"] == "main"
    assert payload["environment"] == "default"
    assert payload["tags"] is None
    assert len(calls["create"]) == 1
    assert calls["create"][0].description == "Splunk config"


@pytest.mark.anyio
async def test_create_variable_omits_values_without_read_scope(monkeypatch):
    _patch_variables_service(monkeypatch, scopes=frozenset({"variable:create"}))

    payload = _payload(
        await _tool(mcp_server.create_variable)(
            workspace_id=str(uuid.uuid4()),
            name="splunk",
            values={"url": "https://splunk.example.com"},
        )
    )

    assert payload["keys"] == ["url"]
    assert payload["values"] == {}


@pytest.mark.anyio
async def test_create_variable_requires_create_scope(monkeypatch):
    calls = _patch_variables_service(monkeypatch, scopes=frozenset({"variable:read"}))

    with pytest.raises(ToolError, match="Missing required scope: variable:create"):
        await _tool(mcp_server.create_variable)(
            workspace_id=str(uuid.uuid4()),
            name="splunk",
            values={"url": "https://splunk.example.com"},
        )

    assert calls["create"] == []


@pytest.mark.anyio
async def test_create_variable_rejects_empty_values(monkeypatch):
    calls = _patch_variables_service(monkeypatch, scopes=frozenset({"variable:create"}))

    with pytest.raises(ToolError):
        await _tool(mcp_server.create_variable)(
            workspace_id=str(uuid.uuid4()),
            name="splunk",
            values={},
        )

    assert calls["create"] == []


@pytest.mark.anyio
async def test_create_variable_reports_duplicate(monkeypatch):
    _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:create"}),
        write_error=IntegrityError("INSERT", {}, Exception("duplicate key")),
    )

    with pytest.raises(ToolError, match="already exists in environment 'default'"):
        await _tool(mcp_server.create_variable)(
            workspace_id=str(uuid.uuid4()),
            name="splunk",
            values={"url": "https://splunk.example.com"},
        )


@pytest.mark.anyio
async def test_update_variable_applies_only_provided_fields(monkeypatch):
    existing = _variable_stub(description="Original")
    calls = _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:update", "variable:read"}),
        existing=existing,
    )

    payload = _payload(
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            values={"url": "https://splunk2.example.com"},
        )
    )

    assert calls["lookup"] == [("splunk", "default")]
    assert calls["update"][0].model_fields_set == {"values"}
    assert payload["values"] == {"url": "https://splunk2.example.com"}
    assert payload["description"] == "Original"


@pytest.mark.anyio
async def test_update_variable_returns_values_with_update_scope_only(monkeypatch):
    _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:update"}),
        existing=_variable_stub(),
    )

    payload = _payload(
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            description="Updated",
        )
    )

    assert payload["description"] == "Updated"
    assert payload["values"] == {"url": "https://splunk.example.com"}


@pytest.mark.anyio
async def test_update_variable_requires_fields(monkeypatch):
    calls = _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:update"}),
        existing=_variable_stub(),
    )

    with pytest.raises(ToolError, match="No fields to update"):
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
        )

    assert calls["lookup"] == []
    assert calls["update"] == []


@pytest.mark.anyio
async def test_update_variable_requires_update_scope(monkeypatch):
    calls = _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:read", "variable:create"}),
        existing=_variable_stub(),
    )

    with pytest.raises(ToolError, match="Missing required scope: variable:update"):
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            description="New",
        )

    assert calls["update"] == []


@pytest.mark.anyio
async def test_update_variable_reports_missing_variable(monkeypatch):
    _patch_variables_service(monkeypatch, scopes=frozenset({"variable:update"}))

    with pytest.raises(ToolError, match="'missing' not found in environment"):
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="missing",
            description="New",
        )


@pytest.mark.anyio
async def test_update_variable_reports_name_conflict(monkeypatch):
    _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:update"}),
        existing=_variable_stub(),
        write_error=IntegrityError("UPDATE", {}, Exception("duplicate key")),
    )

    with pytest.raises(ToolError, match="already exists in the target environment"):
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            new_name="taken",
        )


@pytest.mark.anyio
async def test_delete_variable_deletes_by_name(monkeypatch):
    existing = _variable_stub()
    calls = _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:delete"}),
        existing=existing,
    )

    payload = _payload(
        await _tool(mcp_server.delete_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            environment="prod",
        )
    )

    assert "deleted successfully" in payload["message"]
    assert calls["lookup"] == [("splunk", "prod")]
    assert calls["delete"] == [existing]


@pytest.mark.anyio
async def test_delete_variable_requires_delete_scope(monkeypatch):
    calls = _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:read", "variable:update"}),
        existing=_variable_stub(),
    )

    with pytest.raises(ToolError, match="Missing required scope: variable:delete"):
        await _tool(mcp_server.delete_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
        )

    assert calls["lookup"] == []
    assert calls["delete"] == []


@pytest.mark.anyio
async def test_delete_variable_reports_missing_variable(monkeypatch):
    calls = _patch_variables_service(monkeypatch, scopes=frozenset({"variable:delete"}))

    with pytest.raises(ToolError, match="'missing' not found in environment"):
        await _tool(mcp_server.delete_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="missing",
        )

    assert calls["delete"] == []


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_get_variable_audits_the_read(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = mcp_server.VariablesService(session, role=svc_role)
    variable = await service.create_variable(
        VariableCreate(name="splunk", values={"url": "https://splunk.example.com"})
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return uuid.uuid4(), svc_role

    create_event = AsyncMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.VariablesService,
        "with_session",
        lambda role: _AsyncContext(mcp_server.VariablesService(session, role=role)),
    )
    monkeypatch.setattr(AuditService, "create_event", create_event)

    payload = _payload(
        await _tool(mcp_server.get_variable)(
            workspace_id=str(svc_role.workspace_id), variable_name="splunk"
        )
    )

    assert payload["keys"] == ["url"]
    assert payload["values"] == {"url": "https://splunk.example.com"}
    assert "tags" in payload
    create_event.assert_awaited_once_with(
        resource_type="workspace_variable",
        action="read",
        resource_id=variable.id,
        data={"variable_name": "splunk", "key_names": ["url"]},
    )


@pytest.mark.anyio
async def test_get_variable_reports_missing_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Any]:
        return uuid.uuid4(), SimpleNamespace(scopes=frozenset({"variable:read"}))

    service = SimpleNamespace(
        read_variable_by_name=AsyncMock(side_effect=TracecatNotFoundError("missing"))
    )
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.VariablesService,
        "with_session",
        lambda role: _AsyncContext(service),
    )

    with pytest.raises(
        ToolError, match="'missing' not found in environment 'default'.*list_variables"
    ):
        await _tool(mcp_server.get_variable)(
            workspace_id=str(uuid.uuid4()), variable_name="missing"
        )


@pytest.mark.anyio
async def test_update_variable_returns_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_variables_service(
        monkeypatch,
        scopes=frozenset({"variable:update"}),
        existing=_variable_stub(),
    )

    payload = _payload(
        await _tool(mcp_server.update_variable)(
            workspace_id=str(uuid.uuid4()),
            variable_name="splunk",
            tags={"team": "soc"},
        )
    )

    assert payload["tags"] == {"team": "soc"}


_CONFIGURATION_TOOL_ANNOTATIONS = {
    "list_variables": "_READ_ONLY",
    "get_variable": "_READ_ONLY",
    "create_variable": "_ADDITIVE",
    "update_variable": "_IDEMPOTENT",
    "delete_variable": "_DESTRUCTIVE",
    "list_secrets_metadata": "_READ_ONLY",
    "get_secret_metadata": "_READ_ONLY",
    "list_mcp_integrations": "_READ_ONLY",
    "list_oauth_providers": "_READ_ONLY",
    "get_content_pack_status": "_READ_ONLY",
    "install_content_pack": "_IDEMPOTENT",
    "test_content_pack_connection": "_EXECUTES",
    "list_tunnels": "_READ_ONLY",
    "get_tunnel_status": "_READ_ONLY",
    "create_native_tunnel": "_ADDITIVE",
    "issue_tunnel_enroll_code": "_DESTRUCTIVE",
}


@pytest.mark.anyio
async def test_configuration_tools_annotations_and_lean_schemas() -> None:
    tools = {
        tool.name: tool.to_mcp_tool() for tool in await mcp_server.mcp.list_tools()
    }

    for name, preset in _CONFIGURATION_TOOL_ANNOTATIONS.items():
        tool = tools[name]
        assert tool.annotations == getattr(mcp_server, preset), name
        assert "Args:" not in (tool.description or ""), name
        size = (
            len(tool.description or "")
            + len(json.dumps(tool.input_schema))
            + len(json.dumps(tool.output_schema))
        )
        # get_content_pack_status names the keys of its free-form lists.
        assert size <= (4000 if name == "get_content_pack_status" else 3500), name

    def _output_props(name: str) -> dict[str, Any]:
        schema = tools[name].output_schema
        assert schema is not None, name
        return schema["properties"]

    # Echoes of the caller's own arguments are not declared in the results.
    tunnel_item = _output_props("list_tunnels")["items"]["items"]
    assert "workspace_id" not in tunnel_item["properties"]
    assert set(tunnel_item["properties"]) >= {
        "id",
        "name",
        "provider",
        "endpoint",
        "client_id",
        "allowed_targets",
        "enabled",
        "has_gateway_key",
        "managed",
    }
    for name in ("get_tunnel_status", "issue_tunnel_enroll_code"):
        assert "tunnel_id" not in _output_props(name), name
    assert "connection_id" not in _output_props("test_content_pack_connection")
    assert set(_output_props("install_content_pack")) == {
        "version",
        "install",
    }
    assert set(_output_props("get_content_pack_status")) == {
        "version",
        "categories",
        "connections",
        "skills",
        "agents",
        "workflows",
        "response_actions",
        "tables",
        "model",
        "install",
    }


def test_workflow_artifact_redis_uses_resolved_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The artifact client honours REDIS_URL__ARN through resolve_redis_url()."""
    sentinel = object()
    seen: list[str] = []

    def fake_create(url: str, **kwargs: object) -> object:
        del kwargs
        seen.append(url)
        return sentinel

    monkeypatch.setattr(mcp_server, "_workflow_artifact_redis", None)
    monkeypatch.setattr(
        mcp_server, "resolve_redis_url", lambda: "rediss://resolved.example:6379"
    )
    monkeypatch.setattr(mcp_server, "create_redis_client", fake_create)

    assert mcp_server._get_workflow_artifact_redis() is sentinel
    assert mcp_server._get_workflow_artifact_redis() is sentinel
    assert seen == ["rediss://resolved.example:6379"]


def _patch_concurrency_limits_role(monkeypatch, role: Role) -> list[uuid.UUID | None]:
    """Resolve every org role to ``role`` and record the requested org IDs."""
    requested: list[uuid.UUID | None] = []

    async def _resolve_org(org_id: uuid.UUID | None = None) -> Role:
        requested.append(org_id)
        return role

    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve_org)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(MagicMock()),
    )
    return requested


def _concurrency_limits_role(
    *, scopes: frozenset[str], organization_id: uuid.UUID | None
) -> Role:
    return Role(
        type="user",
        service_id="tracecat-mcp",
        organization_id=organization_id,
        user_id=uuid.uuid4(),
        scopes=scopes,
    )


@pytest.mark.anyio
async def test_get_concurrency_limits_returns_unlimited_self_hosted_limits(
    monkeypatch,
):
    monkeypatch.setattr(mcp_server.config, "TRACECAT__EE_MULTI_TENANT", False)
    org_id = uuid.uuid4()
    requested = _patch_concurrency_limits_role(
        monkeypatch,
        _concurrency_limits_role(
            scopes=frozenset({"org:read"}), organization_id=org_id
        ),
    )

    result = await _tool(mcp_server.get_concurrency_limits)(org_id=org_id)
    payload = _payload(result)

    assert requested == [org_id]
    assert [entry["name"] for entry in payload["concurrency"]] == [
        "max_concurrent_workflows",
        "max_concurrent_actions",
        "max_concurrent_tool_calls",
        "max_concurrent_agent_turns",
    ]
    for entry in payload["concurrency"]:
        assert entry["limit"] is None
        assert entry["in_use"] is None
        assert entry["observed_at"] is None


@pytest.mark.anyio
async def test_get_concurrency_limits_requires_org_read(monkeypatch):
    _patch_concurrency_limits_role(
        monkeypatch,
        _concurrency_limits_role(
            scopes=frozenset({"org:member:read"}), organization_id=uuid.uuid4()
        ),
    )

    with pytest.raises(ToolError, match="Missing required scope: org:read"):
        await _tool(mcp_server.get_concurrency_limits)()


@pytest.mark.anyio
async def test_get_concurrency_limits_requires_organization_context(monkeypatch):
    _patch_concurrency_limits_role(
        monkeypatch,
        _concurrency_limits_role(scopes=frozenset({"org:read"}), organization_id=None),
    )

    with pytest.raises(ToolError, match="organization context"):
        await _tool(mcp_server.get_concurrency_limits)()


async def _seed_case_trigger(
    session: AsyncSession,
    role: Role,
    *,
    status: Literal["online", "offline"],
    event_types: list[str],
    tag_filters: list[str],
) -> uuid.UUID:
    """A published workflow with a case trigger holding the given settings.

    Returns the workflow ID: the tools commit on this session, which expires
    the ORM objects.
    """
    workflow = Workflow(
        title="Case trigger MCP update",
        description="MCP update_case_trigger test",
        status="offline",
        workspace_id=role.workspace_id,
        version=1,
    )
    session.add(workflow)
    await session.flush()
    definition = mcp_server.DSLInput.model_validate(
        {
            "title": "Case trigger MCP update",
            "description": "MCP update_case_trigger test",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    session.add(
        WorkflowDefinition(
            workspace_id=role.workspace_id,
            workflow_id=workflow.id,
            version=1,
            content=definition.model_dump(exclude_unset=True),
        )
    )
    session.add(
        CaseTrigger(
            workspace_id=role.workspace_id,
            workflow_id=workflow.id,
            status=status,
            event_types=event_types,
            tag_filters=tag_filters,
        )
    )
    workflow_id = workflow.id
    await session.commit()
    return workflow_id


def _patch_case_triggers_session(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, role: Role
) -> None:
    """Run the case trigger tools on the test session as ``role``."""

    async def _resolve(workspace_id):
        return workspace_id, role

    def _with_session(*, role: Role):
        return _AsyncContext(mcp_server.CaseTriggersService(session, role=role))

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.CaseTriggersService, "with_session", _with_session)


async def _saved_case_trigger(
    session: AsyncSession, workflow_id: uuid.UUID
) -> CaseTrigger:
    session.expire_all()
    return (
        await session.execute(
            select(CaseTrigger).where(CaseTrigger.workflow_id == workflow_id)
        )
    ).scalar_one()


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("before", "after"), [("online", "offline"), ("offline", "online")]
)
async def test_update_case_trigger_status_only_keeps_settings(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    before: Literal["online", "offline"],
    after: Literal["online", "offline"],
) -> None:
    """A status-only call turns the trigger on or off and keeps its events
    and tag filters (it used to clear them, and refuse turning on)."""
    workflow_id = await _seed_case_trigger(
        session,
        svc_role,
        status=before,
        event_types=["case_closed", "case_created"],
        tag_filters=["phishing"],
    )
    _patch_case_triggers_session(monkeypatch, session, svc_role)

    await _tool(mcp_server.update_case_trigger)(
        workspace_id=str(svc_role.workspace_id),
        workflow_id=str(workflow_id),
        status=after,
    )

    saved = await _saved_case_trigger(session, workflow_id)
    assert saved.status == after
    assert sorted(saved.event_types) == ["case_closed", "case_created"]
    assert saved.tag_filters == ["phishing"]


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_update_case_trigger_empty_lists_clear_settings(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit empty list still clears, and leaves the other field alone."""
    workflow_id = await _seed_case_trigger(
        session,
        svc_role,
        status="offline",
        event_types=["case_closed"],
        tag_filters=["phishing"],
    )
    _patch_case_triggers_session(monkeypatch, session, svc_role)
    update = _tool(mcp_server.update_case_trigger)
    workspace_id = str(svc_role.workspace_id)

    await update(
        workspace_id=workspace_id, workflow_id=str(workflow_id), tag_filters=[]
    )

    saved = await _saved_case_trigger(session, workflow_id)
    assert saved.tag_filters == []
    assert saved.event_types == ["case_closed"]

    await update(
        workspace_id=workspace_id, workflow_id=str(workflow_id), event_types=[]
    )

    saved = await _saved_case_trigger(session, workflow_id)
    assert saved.event_types == []
    assert saved.status == "offline"


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_update_case_trigger_online_without_events_is_refused(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_id = await _seed_case_trigger(
        session, svc_role, status="offline", event_types=[], tag_filters=[]
    )
    _patch_case_triggers_session(monkeypatch, session, svc_role)

    with pytest.raises(ToolError, match="event_types must be non-empty"):
        await _tool(mcp_server.update_case_trigger)(
            workspace_id=str(svc_role.workspace_id),
            workflow_id=str(workflow_id),
            status="online",
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("tool_name", "arguments", "held", "missing"),
    [
        # `workflow:update` implies `workflow:read`, so the reader holds neither.
        ("get_case_trigger", {}, {"case:read"}, "workflow:read"),
        (
            "update_case_trigger",
            {"status": "offline"},
            {"workflow:read"},
            "workflow:update",
        ),
    ],
)
async def test_case_trigger_tools_need_the_route_scopes(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
    held: set[str],
    missing: str,
) -> None:
    """The tools need the same scopes as the /case-trigger routes; a viewer
    (no workflow:update) can't turn a case trigger off or on."""
    workflow_id = await _seed_case_trigger(
        session,
        svc_role,
        status="online",
        event_types=["case_closed"],
        tag_filters=["phishing"],
    )
    viewer = svc_role.model_copy(update={"scopes": frozenset(held)})
    _patch_case_triggers_session(monkeypatch, session, viewer)

    with pytest.raises(ToolError, match=f"Missing required scope: {missing}"):
        await _tool(getattr(mcp_server, tool_name))(
            workspace_id=str(svc_role.workspace_id),
            workflow_id=str(workflow_id),
            **arguments,
        )

    saved = await _saved_case_trigger(session, workflow_id)
    assert saved.status == "online"
    assert saved.event_types == ["case_closed"]


def _saved_view_tool_env(
    monkeypatch: pytest.MonkeyPatch,
    service_name: str,
    service: SimpleNamespace,
    scopes: frozenset[str],
) -> uuid.UUID:
    """Route the session or run view tools to a stub service for a user role."""
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        service_name,
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )
    return workspace_id


@pytest.mark.anyio
async def test_search_agent_sessions_forwards_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = CursorPaginatedResponse(
        items=[], next_cursor=None, prev_cursor=None, has_more=False
    )
    list_items = AsyncMock(return_value=page)
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentSessionSearchService",
        SimpleNamespace(),
        frozenset({"agent:read"}),
    )
    monkeypatch.setattr(
        mcp_server,
        "AgentSessionSearchService",
        lambda session, role: SimpleNamespace(list_items=list_items),
    )
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(SimpleNamespace()),
    )

    result = await _tool(mcp_server.search_agent_sessions)(
        workspace_id=workspace_id,
        status=["approval_required", "error"],
        search="  triage ",
        participating=True,
        order_by="updated_at",
    )

    empty_page = {
        "items": [],
        "next_cursor": None,
        "prev_cursor": None,
        "has_more": False,
        "has_previous": False,
    }
    assert _payload(result) == empty_page
    kwargs = list_items.await_args_list[0].kwargs
    assert kwargs["statuses"] == {"approval_required", "error"}
    assert kwargs["search"] == "triage"
    assert kwargs["participating"] is True
    assert kwargs["order_by"] == "updated_at"
    assert kwargs["case_id"] is None

    # Filtering by case needs no entitlement
    case_id = uuid.uuid4()
    assert (
        _payload(
            await _tool(mcp_server.search_agent_sessions)(
                workspace_id=workspace_id, case_id=case_id
            )
        )
        == empty_page
    )
    assert list_items.await_args_list[1].kwargs["case_id"] == case_id


@pytest.mark.anyio
async def test_search_agent_sessions_returns_trigger_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    session_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    item = AgentSessionSearchItem(
        id=session_id,
        type=AgentSessionItemType.AGENT_RUN,
        title="Triage alert 4412",
        preview="Execution completed",
        status=AgentSessionItemStatus.COMPLETED,
        status_group=AgentSessionStatusGroup.COMPLETED,
        unread=False,
        created_at=now,
        updated_at=now,
        trigger=TriggerSummary(
            id=trigger_id,
            name="hourly-triage",
            kind=mcp_server.TriggerKind.SCHEDULE,
        ),
        source_id=session_id,
        source_type="agent_session",
    )
    page = CursorPaginatedResponse(
        items=[item], next_cursor=None, prev_cursor=None, has_more=False
    )
    list_items = AsyncMock(return_value=page)
    expected_scopes = frozenset({"agent:read", "trigger:read", "schedule:read"})
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentSessionSearchService",
        SimpleNamespace(),
        expected_scopes,
    )
    constructed: list[tuple[Any, Role]] = []
    db_session = SimpleNamespace()

    def _build_service(session: Any, role: Role) -> Any:
        constructed.append((session, role))
        return SimpleNamespace(list_items=list_items)

    monkeypatch.setattr(mcp_server, "AgentSessionSearchService", _build_service)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(db_session),
    )

    result = await _tool(mcp_server.search_agent_sessions)(workspace_id=workspace_id)

    assert len(constructed) == 1
    passed_session, passed_role = constructed[0]
    assert passed_session is db_session
    assert passed_role.workspace_id == workspace_id
    assert passed_role.scopes == expected_scopes
    assert len(result.items) == 1
    assert _payload(result.items[0]) == {
        "id": str(session_id),
        "type": "agent_run",
        "title": "Triage alert 4412",
        "preview": "Execution completed",
        "status": "completed",
        "status_group": "completed",
        "unread": False,
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "updated_at": now.isoformat().replace("+00:00", "Z"),
        "source_id": str(session_id),
        "source_type": "agent_session",
        "workflow": None,
        "trigger": {
            "id": str(trigger_id),
            "name": "hourly-triage",
            "kind": "schedule",
        },
        "created_by": None,
        "metadata": None,
        "channel_thread": None,
    }


@pytest.mark.anyio
async def test_search_agent_sessions_requires_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentSessionSearchService",
        SimpleNamespace(),
        frozenset({"workflow:read"}),
    )

    with pytest.raises(ToolError, match="agent:read"):
        await _tool(mcp_server.search_agent_sessions)(workspace_id=workspace_id)


@pytest.mark.anyio
async def test_list_agent_session_views_keeps_builtins_without_entitlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = AgentSessionViewRead.__value__(
        id="approval_required",
        kind="builtin",
        name="Approval required",
        visibility=ViewVisibility.WORKSPACE,
        query=AgentSessionViewQuery(),
        can_edit=False,
    )
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "BuiltinAgentSessionViewsService",
        SimpleNamespace(list_builtins=AsyncMock(return_value=[builtin])),
        frozenset({"agent:read"}),
    )
    monkeypatch.setattr(
        mcp_server,
        "AgentSessionViewsService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(
                    list_views=AsyncMock(
                        side_effect=EntitlementRequired("custom_views")
                    )
                )
            )
        ),
    )

    result = await _tool(mcp_server.list_agent_session_views)(workspace_id=workspace_id)

    assert [_payload(view) for view in result.builtins] == [
        {
            "id": "approval_required",
            "kind": "builtin",
            "name": "Approval required",
            "visibility": "workspace",
            "owner_id": None,
            "query": {},
            "order_by": None,
            "sort": None,
            "columns": None,
            "can_edit": False,
            "pinned": False,
            "pin_position": None,
            "created_at": None,
            "updated_at": None,
        }
    ]
    assert result.saved.items == []


@pytest.mark.anyio
async def test_create_and_update_agent_session_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = AgentSessionViewRead.__value__(
        id=str(uuid.uuid4()),
        kind="custom",
        name="Failed workflows",
        visibility=ViewVisibility.PERSONAL,
        query=AgentSessionViewQuery(),
        can_edit=True,
    )
    create_view = AsyncMock(return_value=saved)
    update_view = AsyncMock(return_value=saved)
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentSessionViewsService",
        SimpleNamespace(create_view=create_view, update_view=update_view),
        frozenset({"agent:read"}),
    )

    await _tool(mcp_server.create_agent_session_view)(
        workspace_id=workspace_id,
        name="Failed workflows",
        query={"status": ["error"], "entity_type": "workflow"},
        order_by="updated_at",
        sort="desc",
    )
    (params,) = create_view.await_args_list[0].args
    assert params.query.status == ["error"]
    assert (params.order_by, params.sort) == ("updated_at", "desc")

    view_id = uuid.uuid4()
    await _tool(mcp_server.update_agent_session_view)(
        workspace_id=workspace_id,
        view_id=view_id,
        changes={"visibility": "workspace"},
    )
    updated_id, changes = update_view.await_args_list[0].args
    assert updated_id == view_id
    assert changes.model_fields_set == {"visibility"}

    with pytest.raises(ToolError):
        await _tool(mcp_server.create_agent_session_view)(
            workspace_id=workspace_id, name="Bad", query={"unknown": 1}
        )


def _peer_group_read() -> AgentPeerGroupRead:
    now = datetime.now(UTC)
    return AgentPeerGroupRead(
        id=uuid.uuid4(),
        name="triage",
        description=None,
        max_hops=4,
        max_turns=20,
        created_by=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.anyio
async def test_agent_peer_group_tools_call_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = _peer_group_read()
    member = AgentPeerGroupMemberRead(
        group_id=group.id,
        session_id=uuid.uuid4(),
        title="Responder",
        created_at=datetime.now(UTC),
    )
    service = SimpleNamespace(
        create_group=AsyncMock(return_value=group),
        list_groups=AsyncMock(return_value=Page(items=[group])),
        list_members=AsyncMock(return_value=Page(items=[member])),
        add_member=AsyncMock(return_value=member),
        remove_member=AsyncMock(),
    )
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentPeerGroupService",
        service,
        frozenset({"agent:read", "agent:create", "agent:execute"}),
    )

    created = await _tool(mcp_server.create_agent_peer_group)(
        workspace_id=workspace_id, name="triage", max_hops=4, max_turns=20
    )
    assert created.id == group.id
    (params,) = service.create_group.await_args.args
    assert (params.name, params.max_hops, params.max_turns) == ("triage", 4, 20)

    listed = await _tool(mcp_server.list_agent_peer_groups)(workspace_id=workspace_id)
    assert [item.id for item in listed.items] == [group.id]
    assert set(_payload(listed)) == {
        "items",
        "next_cursor",
        "prev_cursor",
        "has_more",
        "has_previous",
    }

    members = await _tool(mcp_server.list_agent_peer_group_members)(
        workspace_id=workspace_id, group_id=group.id
    )
    assert members.items == [member]

    added = await _tool(mcp_server.add_agent_peer_group_member)(
        workspace_id=workspace_id, group_id=group.id, session_id=member.session_id
    )
    assert added == member
    service.add_member.assert_awaited_once_with(group.id, member.session_id)

    removed = await _tool(mcp_server.remove_agent_peer_group_member)(
        workspace_id=workspace_id, group_id=group.id, session_id=member.session_id
    )
    assert str(member.session_id) in removed.message
    service.remove_member.assert_awaited_once_with(group.id, member.session_id)

    with pytest.raises(ToolError):
        await _tool(mcp_server.create_agent_peer_group)(
            workspace_id=workspace_id, name="bad", max_hops=0
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "kwargs", "scope"),
    [
        ("list_agent_peer_groups", {}, "agent:read"),
        ("create_agent_peer_group", {"name": "x"}, "agent:create"),
        (
            "add_agent_peer_group_member",
            {"group_id": uuid.uuid4(), "session_id": uuid.uuid4()},
            "agent:execute",
        ),
        (
            "remove_agent_peer_group_member",
            {"group_id": uuid.uuid4(), "session_id": uuid.uuid4()},
            "agent:execute",
        ),
    ],
)
async def test_agent_peer_group_tools_require_their_scope(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    kwargs: dict[str, Any],
    scope: str,
) -> None:
    workspace_id = _saved_view_tool_env(
        monkeypatch, "AgentPeerGroupService", SimpleNamespace(), frozenset()
    )
    with pytest.raises(ToolError, match=scope):
        await _tool(getattr(mcp_server, tool_name))(workspace_id=workspace_id, **kwargs)


@pytest.mark.anyio
async def test_agent_peer_group_member_tool_reports_service_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "AgentPeerGroupService",
        SimpleNamespace(
            add_member=AsyncMock(
                side_effect=TracecatConflictError(
                    "Session is already in another peer group"
                )
            )
        ),
        frozenset({"agent:execute"}),
    )
    with pytest.raises(ToolError, match="another peer group"):
        await _tool(mcp_server.add_agent_peer_group_member)(
            workspace_id=workspace_id, group_id=uuid.uuid4(), session_id=uuid.uuid4()
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("search_cases", mcp_server._READ_ONLY),
        ("list_case_views", mcp_server._READ_ONLY),
        ("create_case_view", mcp_server._ADDITIVE),
        ("update_case_view", mcp_server._IDEMPOTENT),
        ("pin_case_view", mcp_server._IDEMPOTENT),
        ("unpin_case_view", mcp_server._IDEMPOTENT),
        ("search_agent_sessions", mcp_server._READ_ONLY),
        ("list_agent_session_views", mcp_server._READ_ONLY),
        ("create_agent_session_view", mcp_server._ADDITIVE),
        ("update_agent_session_view", mcp_server._IDEMPOTENT),
        ("list_agent_peer_groups", mcp_server._READ_ONLY),
        ("create_agent_peer_group", mcp_server._ADDITIVE),
        ("list_agent_peer_group_members", mcp_server._READ_ONLY),
        ("add_agent_peer_group_member", mcp_server._IDEMPOTENT),
        ("remove_agent_peer_group_member", mcp_server._IDEMPOTENT),
        ("list_workflow_run_views", mcp_server._READ_ONLY),
        ("create_workflow_run_view", mcp_server._ADDITIVE),
        ("update_workflow_run_view", mcp_server._IDEMPOTENT),
    ],
)
async def test_search_and_view_tools_carry_annotations_and_lean_schemas(
    tool_name: str, expected: Any
) -> None:
    tool = next(
        tool for tool in await mcp_server.mcp.list_tools() if tool.name == tool_name
    )

    assert tool.annotations == expected
    # Parameter help lives in the input schema, not in the description.
    assert "Args:" not in (tool.description or "")
    # Output schemas stay loose: no inlined backend models.
    assert "$defs" not in (tool.output_schema or {})
    assert len(json.dumps(tool.output_schema)) < 3000


@pytest.mark.anyio
async def test_search_and_view_tools_declare_enum_parameters() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    sessions = tools["search_agent_sessions"].parameters["properties"]
    assert sessions["status"]["anyOf"][0]["items"]["enum"] == [
        "approval_required",
        "running",
        "error",
        "completed",
    ]
    assert "copilot" in sessions["entity_type"]["anyOf"][0]["enum"]
    for name in (
        "create_case_view",
        "create_agent_session_view",
        "create_workflow_run_view",
    ):
        visibility = tools[name].parameters["properties"]["visibility"]
        assert visibility["enum"] == ["personal", "workspace"]
        assert visibility["default"] == "personal"
    cases = tools["search_cases"].parameters["properties"]
    assert "tags" in cases["order_by"]["anyOf"][0]["enum"]


def test_mcp_server_has_no_delete_peer_group_tool() -> None:
    assert not hasattr(mcp_server, "delete_agent_peer_group")


@pytest.mark.anyio
async def test_workflow_run_view_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = WorkflowRunViewRead.__value__(
        id=str(uuid.uuid4()),
        kind="custom",
        name="Failed runs",
        visibility=ViewVisibility.PERSONAL,
        query=WorkflowRunViewQuery(),
        can_edit=True,
    )
    page = CursorPaginatedResponse(
        items=[saved], next_cursor=None, prev_cursor=None, has_more=False
    )
    service = SimpleNamespace(
        list_views=AsyncMock(return_value=page),
        create_view=AsyncMock(return_value=saved),
        update_view=AsyncMock(return_value=saved),
    )
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "WorkflowRunViewsService",
        service,
        frozenset({"workflow:read"}),
    )

    listed = await _tool(mcp_server.list_workflow_run_views)(
        workspace_id=workspace_id, pinned=True
    )
    assert [(view.id, view.name, view.can_edit) for view in listed.items] == [
        (saved.id, "Failed runs", True)
    ]
    assert listed.items[0].query == {}
    assert (listed.next_cursor, listed.has_more) == (None, False)
    assert service.list_views.await_args_list[0].kwargs == {"pinned_only": True}

    created = await _tool(mcp_server.create_workflow_run_view)(
        workspace_id=workspace_id,
        name="Failed runs",
        query={"status": ["FAILED"], "trigger": ["webhook"]},
        order_by="start_time",
    )
    assert created.id == saved.id
    (params,) = service.create_view.await_args_list[0].args
    assert params.query.status == ["FAILED"]
    assert params.order_by == "start_time"

    await _tool(mcp_server.update_workflow_run_view)(
        workspace_id=workspace_id,
        view_id=uuid.uuid4(),
        changes={"name": "Broken runs"},
    )
    _, changes = service.update_view.await_args_list[0].args
    assert changes.model_fields_set == {"name"}


@pytest.mark.anyio
async def test_workflow_run_view_tools_report_missing_entitlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _saved_view_tool_env(
        monkeypatch,
        "WorkflowRunViewsService",
        SimpleNamespace(
            list_views=AsyncMock(side_effect=EntitlementRequired("custom_views"))
        ),
        frozenset({"workflow:read"}),
    )

    with pytest.raises(ToolError, match="custom views entitlement"):
        await _tool(mcp_server.list_workflow_run_views)(workspace_id=workspace_id)


@pytest.mark.anyio
async def test_get_platform_version_returns_build_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    resolve_role = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(mcp_server, "resolve_role_for_request", resolve_role)
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__BUILD_VERSION", "1.2.3+20261201171319.6c5c6a0"
    )
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", "6c5c6a0")
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", "2026-12-01T12:34:56Z")

    payload = _payload(await _tool(mcp_server.get_platform_version)(workspace_id))

    assert payload == {
        "version": "1.2.3+20261201171319.6c5c6a0",
        "commit": "6c5c6a0",
        "built_at": "2026-12-01T12:34:56Z",
    }
    resolve_role.assert_awaited_once_with(workspace_id)


@pytest.mark.anyio
async def test_get_platform_version_falls_back_to_package_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_server, "resolve_role_for_request", AsyncMock(return_value=MagicMock())
    )
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", None)

    payload = _payload(await _tool(mcp_server.get_platform_version)(uuid.uuid4()))

    assert payload == {"version": APP_VERSION, "commit": None, "built_at": None}


@pytest.mark.anyio
async def test_get_platform_version_requires_workspace_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_server,
        "resolve_role_for_request",
        AsyncMock(side_effect=ValueError("Workspace access denied")),
    )

    with pytest.raises(ToolError, match="Workspace access denied"):
        await _tool(mcp_server.get_platform_version)(uuid.uuid4())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("resource_bindings", "expect_set"),
    [
        (None, False),
        ([], True),
        (
            [
                {
                    "kind": "table",
                    "resource_id": "00000000-0000-0000-0000-0000000000aa",
                    "access": "write",
                }
            ],
            True,
        ),
    ],
)
async def test_update_agent_preset_passes_resource_bindings(
    monkeypatch: pytest.MonkeyPatch,
    resource_bindings: list[dict[str, str]] | None,
    expect_set: bool,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    captured: dict[str, Any] = {}
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Security triage",
        slug="security-triage",
        description=None,
        instructions="Original prompt",
        model_name="gpt-4o-mini",
        model_provider="openai",
        catalog_id=None,
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        agents={},
        retries=3,
        reasoning_effort="low",
        enable_internet_access=False,
        current_version_id=None,
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            return preset

        async def update_preset(
            self, current_preset: Any, params: Any
        ) -> SimpleNamespace:
            captured["params"] = params
            return preset

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    await _tool(mcp_server.update_agent_preset)(
        workspace_id=str(workspace_id),
        preset_slug="security-triage",
        resource_bindings=resource_bindings,
    )

    params = captured["params"]
    assert ("resource_bindings" in params.model_fields_set) is expect_set
    if resource_bindings:
        assert params.resource_bindings == [
            ResourceBinding(
                kind=ResourceKind.TABLE,
                resource_id=uuid.UUID("00000000-0000-0000-0000-0000000000aa"),
                access=ResourceAccess.WRITE,
            )
        ]


@pytest.mark.anyio
async def test_update_agent_preset_reports_missing_resource_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(workspace_id=workspace_id)

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            return SimpleNamespace(slug=preset_slug)

        async def update_preset(self, current_preset: Any, params: Any) -> None:
            raise ScopeDeniedError(
                required_scopes=["table:read"], missing_scopes=["table:read"]
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    with pytest.raises(ToolError, match="Missing required scope: table:read"):
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
            resource_bindings=[],
        )


def test_preset_mcp_tools_document_resource_bindings() -> None:
    for tool in (mcp_server.create_agent_preset, mcp_server.update_agent_preset):
        assert "resource_bindings" in (tool.__doc__ or "")


@pytest.mark.anyio
async def test_search_table_rows_clamps_limit_to_cursor_max_and_passes_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, SimpleNamespace(
            workspace_id=workspace_id, scopes=frozenset({"table:read"})
        )

    class _TablesService:
        async def get_table(self, tid: uuid.UUID) -> SimpleNamespace:
            assert tid == table_id
            return SimpleNamespace(id=table_id, name="events")

        async def search_rows(
            self,
            table: Any,
            *,
            search_term: str | None = None,
            limit: int | None = None,
            cursor: str | None = None,
        ) -> CursorPaginatedResponse[dict[str, Any]]:
            captured["table_id"] = table.id
            captured["search_term"] = search_term
            captured["limit"] = limit
            captured["cursor"] = cursor
            return CursorPaginatedResponse(
                items=[
                    {
                        "id": row_id,
                        "created_at": datetime.now(UTC),
                        "updated_at": datetime.now(UTC),
                        "case_id": None,
                        "event": "login",
                    }
                ],
                next_cursor="cursor-2",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    result = _payload(
        await _tool(mcp_server.search_table_rows)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            search="login",
            limit=1000,
            cursor="cursor-1",
        )
    )

    assert captured == {
        "table_id": table_id,
        "search_term": "login",
        "limit": mcp_server.config.TRACECAT__LIMIT_CURSOR_MAX,
        "cursor": "cursor-1",
    }
    assert result["has_more"] is True
    assert result["next_cursor"] == "cursor-2"
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == str(row_id)


@pytest.mark.anyio
async def test_lookup_table_rows_clamps_limit_and_forwards_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset({"table:read"}))
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, role

    class _TablesService:
        async def get_table(self, tid: uuid.UUID) -> Any:
            return SimpleNamespace(id=tid, name="alerts")

        async def lookup_rows_page(
            self,
            table_name: str,
            *,
            columns: list[str],
            values: list[Any],
            limit: int | None = None,
            cursor: str | None = None,
        ) -> CursorPaginatedResponse[dict[str, Any]]:
            captured["table_name"] = table_name
            captured["columns"] = columns
            captured["values"] = values
            captured["limit"] = limit
            captured["cursor"] = cursor
            return CursorPaginatedResponse(
                items=[
                    {
                        "id": row_id,
                        "created_at": datetime.now(UTC),
                        "updated_at": datetime.now(UTC),
                        "case_id": None,
                        "status": "open",
                    }
                ],
                next_cursor="cursor-2",
                prev_cursor=None,
                has_more=True,
                has_previous=False,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    result = _payload(
        await _tool(mcp_server.lookup_table_rows)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            column="status",
            value="open",
            limit=1000,
            cursor="cursor-1",
        )
    )

    assert captured == {
        "table_name": "alerts",
        "columns": ["status"],
        "values": ["open"],
        "limit": mcp_server.config.TRACECAT__LIMIT_CURSOR_MAX,
        "cursor": "cursor-1",
    }
    assert result["has_more"] is True
    assert result["next_cursor"] == "cursor-2"
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == str(row_id)


@pytest.mark.anyio
async def test_lookup_table_rows_requires_table_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset())

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)

    with pytest.raises(ToolError, match="^Missing required scope: table:read$"):
        await _tool(mcp_server.lookup_table_rows)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            column="status",
            value="open",
        )


_TABLES_TOOL_ANNOTATIONS = {
    "list_tables": "_READ_ONLY",
    "create_table": "_ADDITIVE",
    "get_table": "_READ_ONLY",
    "update_table": "_IDEMPOTENT",
    "list_table_row_history": "_READ_ONLY",
    "get_table_row_state_at": "_READ_ONLY",
    "list_overrides": "_READ_ONLY",
    "export_overrides": "_READ_ONLY",
    "list_table_schema_events": "_READ_ONLY",
    "list_table_tree": "_READ_ONLY",
    "create_table_folder": "_IDEMPOTENT",
    "rename_table_folder": "_IDEMPOTENT",
    "move_table_folder": "_IDEMPOTENT",
    "delete_table_folder": "_DESTRUCTIVE",
    "move_tables": "_IDEMPOTENT",
    "create_column": "_ADDITIVE",
    "insert_table_rows": "_ADDITIVE",
    "update_table_rows": "_IDEMPOTENT",
    "search_table_rows": "_READ_ONLY",
    "lookup_table_rows": "_READ_ONLY",
    "export_csv": "_READ_ONLY",
    "create_column_index": "_IDEMPOTENT",
    "drop_column_index": "_IDEMPOTENT",
}


@pytest.mark.anyio
async def test_tables_tools_are_annotated_and_lean() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name, preset in _TABLES_TOOL_ANNOTATIONS.items():
        tool = tools[name]
        assert tool.annotations == vars(mcp_server)[preset], name
        surface = (
            len(tool.description or "")
            + len(json.dumps(tool.parameters))
            + len(json.dumps(tool.output_schema))
        )
        assert surface <= 4500, f"{name} is {surface} characters"
        # Parameters are described in the schema, not in the docstring.
        assert "Args:" not in (tool.description or ""), name


def test_tables_results_omit_null_fields() -> None:
    change = mcp_server.TableRowChange(
        id=uuid.uuid4(),
        operation=RowChangeOperation.INSERT,
        new={"name": "a"},
        created_at=datetime.now(UTC),
    )
    page = mcp_server.TableRowHistoryResponse(items=[change])
    dumped = page.model_dump(mode="json")
    assert set(dumped["items"][0]) == {
        "id",
        "operation",
        "new",
        "created_at",
        "is_override",
    }
    # Shared pagination fields keep their nulls.
    assert dumped["next_cursor"] is None
    assert dumped["users"] == []


@pytest.mark.anyio
async def test_create_table_passes_column_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    captured: list[mcp_server.TableCreate] = []

    class _TablesService:
        async def create_table(self, params: mcp_server.TableCreate) -> SimpleNamespace:
            captured.append(params)
            return SimpleNamespace(id=table_id, name=params.name, audit_enabled=True)

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    result = await _tool(mcp_server.create_table)(
        workspace_id=workspace_id,
        name="indicators",
        columns=[
            mcp_server.TableColumnInput(
                name="value", type=mcp_server.SqlType.TEXT, is_index=True
            ),
            mcp_server.TableColumnInput(
                name="verdict",
                type=mcp_server.SqlType.SELECT,
                nullable=False,
                default="unknown",
                options=["unknown", "malicious"],
            ),
        ],
    )

    assert _payload(result) == {
        "id": str(table_id),
        "name": "indicators",
        "audit_enabled": True,
    }
    [params] = captured
    assert [column.model_dump() for column in params.columns] == [
        {
            "name": "value",
            "type": mcp_server.SqlType.TEXT,
            "nullable": True,
            "default": None,
            "is_index": True,
            "options": None,
        },
        {
            "name": "verdict",
            "type": mcp_server.SqlType.SELECT,
            "nullable": False,
            "default": "unknown",
            "is_index": False,
            "options": ["unknown", "malicious"],
        },
    ]


@pytest.mark.anyio
async def test_create_table_rejects_bad_columns_before_resolving_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)

    with pytest.raises(ToolError, match="options"):
        await _tool(mcp_server.create_table)(
            workspace_id=uuid.uuid4(),
            name="indicators",
            columns=[
                mcp_server.TableColumnInput(
                    name="value", type=mcp_server.SqlType.TEXT, options=["a"]
                )
            ],
        )
    resolve.assert_not_called()


@pytest.mark.anyio
async def test_update_table_needs_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)

    with pytest.raises(ToolError, match="^Nothing to update: pass name"):
        await _tool(mcp_server.update_table)(
            workspace_id=uuid.uuid4(), table_id=uuid.uuid4()
        )
    resolve.assert_not_called()


@pytest.mark.anyio
async def test_insert_and_update_table_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    table = SimpleNamespace(id=table_id, name="indicators")
    calls: list[tuple[Any, ...]] = []

    class _TablesService:
        async def get_table(self, tid: uuid.UUID) -> SimpleNamespace:
            assert tid == table_id
            return table

        async def batch_insert_rows(
            self, tbl: Any, rows: list[dict[str, Any]], *, upsert: bool = False
        ) -> int:
            calls.append(("insert", rows, upsert))
            return len(rows)

        async def batch_update_rows(
            self, tbl: Any, row_ids: list[uuid.UUID], data: dict[str, Any]
        ) -> int:
            calls.append(("update", row_ids, data))
            return len(row_ids)

    resolve = AsyncMock(
        return_value=(workspace_id, SimpleNamespace(workspace_id=workspace_id))
    )
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    inserted = await _tool(mcp_server.insert_table_rows)(
        workspace_id=workspace_id,
        table_id=table_id,
        rows=[{"value": "198.51.100.7", "verdict": "malicious"}],
        upsert=True,
    )
    updated = await _tool(mcp_server.update_table_rows)(
        workspace_id=workspace_id,
        table_id=table_id,
        row_ids=[row_id],
        row={"verdict": "unknown"},
    )

    assert _payload(inserted) == {"rows_inserted": 1}
    assert _payload(updated) == {"rows_updated": 1}
    assert calls == [
        ("insert", [{"value": "198.51.100.7", "verdict": "malicious"}], True),
        ("update", [row_id], {"verdict": "unknown"}),
    ]

    resolve.reset_mock()
    with pytest.raises(ToolError, match="more than 1000 rows; split"):
        await _tool(mcp_server.insert_table_rows)(
            workspace_id=workspace_id, table_id=table_id, rows=[{"value": "x"}] * 1001
        )
    with pytest.raises(ToolError, match="at least one row"):
        await _tool(mcp_server.insert_table_rows)(
            workspace_id=workspace_id, table_id=table_id, rows=[]
        )
    resolve.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "is_index"),
    [("create_column_index", True), ("drop_column_index", False)],
)
async def test_column_index_tools_return_column_state(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, is_index: bool
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    column_id = uuid.uuid4()
    updates: list[mcp_server.TableColumnUpdate] = []

    class _TablesService:
        async def get_column(self, tid: uuid.UUID, cid: uuid.UUID) -> SimpleNamespace:
            assert (tid, cid) == (table_id, column_id)
            return SimpleNamespace(id=column_id, name="value")

        async def update_column(
            self, column: Any, params: mcp_server.TableColumnUpdate
        ) -> Any:
            updates.append(params)
            return column

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(
            workspace_id=ws_id, scopes=frozenset({"table:update"})
        )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    result = await _tool(vars(mcp_server)[tool_name])(
        workspace_id=workspace_id, table_id=table_id, column_id=column_id
    )

    assert _payload(result) == {
        "column_id": str(column_id),
        "column": "value",
        "is_index": is_index,
    }
    assert [update.model_dump(exclude_unset=True) for update in updates] == [
        {"is_index": is_index}
    ]


@pytest.mark.anyio
async def test_get_table_not_found_says_where_to_find_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TablesService:
        async def get_table(self, tid: uuid.UUID) -> Any:
            raise TracecatNotFoundError("Table not found")

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(
            workspace_id=ws_id, scopes=frozenset({"table:read"})
        )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    with pytest.raises(
        ToolError,
        match=r"^Table not found\. Find table IDs with list_tables or list_table_tree\.$",
    ):
        await _tool(mcp_server.get_table)(
            workspace_id=uuid.uuid4(), table_id=uuid.uuid4()
        )


# === Content pack ===


def _content_pack_role(scopes: set[str]) -> Role:
    return Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset(scopes),
    )


def _content_pack_status() -> Any:
    from tracecat.content_pack.evaluate import evaluate_content_pack
    from tracecat.content_pack.manifest import load_manifest
    from tracecat.content_pack.schemas import InstallStatusRead, ModelStatusRead
    from tracecat.content_pack.types import ConnectionFacts

    return evaluate_content_pack(
        load_manifest(),
        ConnectionFacts(
            populated_secret_keys={},
            connected_oauth_providers=frozenset(),
            set_variable_keys={},
        ),
        model=ModelStatusRead(ready=True, model_name="m", model_provider="p"),
        install=InstallStatusRead(installed=False),
    )


class _ContentPackService:
    def __init__(self) -> None:
        self.installed = False

    async def get_status(self) -> Any:
        return _content_pack_status()

    async def install(self) -> Any:
        self.installed = True
        return _content_pack_status()


@pytest.mark.anyio
async def test_install_content_pack_requires_agent_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _content_pack_role({"agent:read"})
    service = _ContentPackService()

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(service),
    )

    with pytest.raises(ToolError, match="agent:create"):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(role.workspace_id)
        )
    assert not service.installed


@pytest.mark.anyio
@pytest.mark.usefixtures("fixture_content_pack_dir")
async def test_get_content_pack_status_returns_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _content_pack_role({"agent:read"})

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_ContentPackService()),
    )

    payload = _payload(
        await _tool(mcp_server.get_content_pack_status)(
            workspace_id=str(role.workspace_id)
        )
    )
    assert {agent["slug"] for agent in payload["agents"]} == {
        "tc-detection-agent",
        "tc-endpoint-triage-agent",
        "tc-identity-agent",
    }
    assert not any(agent["ready"] for agent in payload["agents"])
    # The free-form lists still carry every field of the backend status.
    expected = _content_pack_status().model_dump(mode="json")
    assert payload == expected


@pytest.mark.anyio
@pytest.mark.usefixtures("fixture_content_pack_dir")
async def test_install_content_pack_returns_install_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _content_pack_role(
        {
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
            "workflow:create",
            "workflow:update",
            "schedule:create",
            "schedule:update",
        }
    )
    service = _ContentPackService()

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(service),
    )

    payload = _payload(
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(role.workspace_id)
        )
    )

    assert service.installed
    status = _content_pack_status().model_dump(mode="json")
    assert payload == {"version": status["version"], "install": status["install"]}


@pytest.mark.anyio
async def test_install_content_pack_disabled_in_multi_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.content_pack.service import ContentPackDisabledError

    role = _content_pack_role(
        {
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
            "workflow:create",
            "workflow:update",
            "schedule:create",
            "schedule:update",
        }
    )

    class _DisabledContentPackService:
        async def install(self) -> Any:
            raise ContentPackDisabledError(
                "Built-in content pack installation is not available on this deployment."
            )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_DisabledContentPackService()),
    )

    with pytest.raises(ToolError, match="not available on this deployment"):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(role.workspace_id)
        )


@pytest.mark.anyio
async def test_install_content_pack_refuses_managed_rollout_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.exceptions import TracecatConflictError

    role = _content_pack_role(
        {
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
            "workflow:create",
            "workflow:update",
            "schedule:create",
            "schedule:update",
        }
    )

    class _ManagedConflictService:
        async def install(self) -> Any:
            raise TracecatConflictError(
                "This workspace is managed by Tracecat rollouts and cannot install the built-in content pack.",
                detail={"code": "content_pack_managed_workspace_conflict"},
            )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_ManagedConflictService()),
    )

    with pytest.raises(ToolError, match="managed by Tracecat rollouts"):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(role.workspace_id)
        )


@pytest.mark.anyio
async def test_install_content_pack_requires_workflow_create_and_surfaces_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.exceptions import TracecatConflictError

    # Missing workflow:create must fail closed before calling ContentPackService.
    incomplete_role = _content_pack_role(
        {
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
        }
    )
    service = _ContentPackService()

    async def _resolve_incomplete(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, incomplete_role.workspace_id), incomplete_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve_incomplete)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(service),
    )
    with pytest.raises(ToolError, match="workflow:create"):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(incomplete_role.workspace_id)
        )
    assert not service.installed

    # With all required scopes, name-collision conflicts surface clearly via ToolError.
    full_role = _content_pack_role(
        {
            "agent:create",
            "agent:update",
            "table:create",
            "table:update",
            "workflow:create",
            "workflow:update",
            "schedule:create",
            "schedule:update",
        }
    )

    class _CollisionService:
        async def install(self) -> Any:
            raise TracecatConflictError(
                "Built-in content pack installation is blocked by a name conflict on table 'tc_devices'.",
                detail={"code": "content_pack_name_collision"},
            )

    async def _resolve_full(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, full_role.workspace_id), full_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve_full)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_CollisionService()),
    )
    with pytest.raises(ToolError, match="tc_devices"):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(full_role.workspace_id)
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "missing_scope", ["table:update", "workflow:update", "schedule:update"]
)
async def test_install_content_pack_requires_update_scopes(
    monkeypatch: pytest.MonkeyPatch,
    missing_scope: str,
) -> None:
    scopes = {
        "agent:create",
        "agent:update",
        "table:create",
        "table:update",
        "workflow:create",
        "workflow:update",
        "schedule:create",
        "schedule:update",
    } - {missing_scope}
    role = _content_pack_role(scopes)
    service = _ContentPackService()

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(service),
    )
    with pytest.raises(ToolError, match=missing_scope):
        await _tool(mcp_server.install_content_pack)(
            workspace_id=str(role.workspace_id)
        )
    assert not service.installed


@pytest.mark.anyio
@pytest.mark.usefixtures("fixture_content_pack_dir")
async def test_get_content_pack_status_includes_workflows_and_last_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from tracecat.content_pack.evaluate import evaluate_content_pack
    from tracecat.content_pack.manifest import load_manifest
    from tracecat.content_pack.schemas import (
        ConnectionTestOutcome,
        ConnectionTestRead,
        InstallStatusRead,
        ModelStatusRead,
    )
    from tracecat.content_pack.types import ConnectionFacts

    role = _content_pack_role({"agent:read"})
    status = evaluate_content_pack(
        load_manifest(),
        ConnectionFacts(
            populated_secret_keys={
                "crowdstrike": frozenset(
                    {"CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"}
                )
            },
            connected_oauth_providers=frozenset(),
            set_variable_keys={},
        ),
        model=ModelStatusRead(ready=True, model_name="m", model_provider="p"),
        install=InstallStatusRead(installed=False),
    )
    cs_conn = next(c for c in status.connections if c.id == "crowdstrike")
    cs_conn.last_test = ConnectionTestRead(
        connection_id="crowdstrike",
        outcome=ConnectionTestOutcome.AUTH_FAILED,
        definitive_auth_failure=True,
        http_status=401,
        message="CrowdStrike Falcon rejected these credentials (HTTP 401).",
        tested_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
    )

    class _StatusService:
        async def get_status(self) -> Any:
            return status

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, role.workspace_id), role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_StatusService()),
    )

    pack_payload = _payload(
        await _tool(mcp_server.get_content_pack_status)(
            workspace_id=str(role.workspace_id)
        )
    )
    workflow_aliases = {wf["alias"] for wf in pack_payload["workflows"]}
    assert workflow_aliases == {
        "tc_inventory_crowdstrike",
        "tc_inventory_sentinelone",
    }
    assert pack_payload["response_actions"] == []
    cs = next(
        item for item in pack_payload["connections"] if item["id"] == "crowdstrike"
    )
    assert cs["status"] == "connected"
    assert cs["last_test"]["outcome"] == "auth_failed"
    assert cs["last_test"]["definitive_auth_failure"] is True


@pytest.mark.anyio
async def test_test_content_pack_connection_enforces_scopes_and_forwards_to_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from tracecat.content_pack.schemas import (
        ConnectionTestOutcome,
        ConnectionTestRead,
        ConnectionTestRequest,
    )
    from tracecat.exceptions import TracecatNotFoundError

    recorded: list[tuple[str, ConnectionTestRequest | None]] = []

    class _ConnectionTestService:
        async def test_connection(
            self,
            connection_id: str,
            request: ConnectionTestRequest | None = None,
        ) -> ConnectionTestRead:
            recorded.append((connection_id, request))
            if connection_id == "missing":
                raise TracecatNotFoundError(
                    f"Unknown content pack connection: {connection_id}"
                )
            return ConnectionTestRead(
                connection_id=connection_id,
                outcome=ConnectionTestOutcome.OK,
                definitive_auth_failure=False,
                http_status=200,
                message="Connected to Okta (HTTP 200).",
                tested_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
            )

    # Missing variable:update must be refused without invoking service.
    partial_role = _content_pack_role({"secret:update"})

    async def _resolve_partial(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, partial_role.workspace_id), partial_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve_partial)
    monkeypatch.setattr(
        mcp_server.ContentPackService,
        "with_session",
        lambda role: _AsyncContext(_ConnectionTestService()),
    )
    with pytest.raises(ToolError, match="variable:update"):
        await _tool(mcp_server.test_content_pack_connection)(
            workspace_id=str(partial_role.workspace_id),
            connection_id="okta",
        )
    assert recorded == []

    # With both scopes, forwards auth_id + persist and returns ConnectionTestRead.
    full_role = _content_pack_role({"secret:update", "variable:update"})

    async def _resolve_full(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return cast(uuid.UUID, full_role.workspace_id), full_role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve_full)
    result_payload = _payload(
        await _tool(mcp_server.test_content_pack_connection)(
            workspace_id=str(full_role.workspace_id),
            connection_id="okta",
            auth_id="api_token",
            persist=False,
        )
    )
    assert set(result_payload) == {
        "outcome",
        "definitive_auth_failure",
        "http_status",
        "message",
        "tested_at",
    }
    assert result_payload["outcome"] == "ok"
    assert result_payload["http_status"] == 200
    assert result_payload["message"] == "Connected to Okta (HTTP 200)."
    assert len(recorded) == 1
    assert recorded[0][0] == "okta"
    assert recorded[0][1] == ConnectionTestRequest(auth_id="api_token", persist=False)

    # Unknown connection maps TracecatNotFoundError to ToolError.
    with pytest.raises(ToolError, match="Unknown content pack connection"):
        await _tool(mcp_server.test_content_pack_connection)(
            workspace_id=str(full_role.workspace_id),
            connection_id="missing",
        )

    # Confirm no destructive content-pack uninstall/disconnect MCP tool exists.
    assert not hasattr(mcp_server, "uninstall_content_pack")
    assert not hasattr(mcp_server, "disconnect_content_pack_connection")


@pytest.mark.anyio
async def test_create_agent_preset_with_inherit_default_model_skips_default_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id)
    created: dict[str, Any] = {}

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, SimpleNamespace]:
        return workspace_id, role

    async def _fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("_resolve_agent_preset_model should not be called")

    class _PresetService(_PresetReadBuilder):
        async def create_preset(self, params: Any) -> SimpleNamespace:
            created["params"] = params
            now = datetime.now(UTC)
            return SimpleNamespace(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                name=params.name,
                slug=params.slug or "inherited-agent",
                description=params.description,
                instructions=params.instructions,
                inherit_default_model=params.inherit_default_model,
                model_name=params.model_name,
                model_provider=params.model_provider,
                catalog_id=params.catalog_id,
                base_url=params.base_url,
                output_type=params.output_type,
                actions=params.actions,
                namespaces=params.namespaces,
                tool_approvals=params.tool_approvals,
                mcp_integrations=params.mcp_integrations,
                retries=params.retries,
                reasoning_effort=params.reasoning_effort,
                enable_internet_access=params.enable_internet_access,
                current_version_id=None,
                created_at=now,
                updated_at=now,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "_resolve_agent_preset_model", _fail_if_called)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    payload = _payload(
        await _tool(mcp_server.create_agent_preset)(
            workspace_id=str(workspace_id),
            name="Inherited agent",
            inherit_default_model=True,
        )
    )

    assert created["params"].inherit_default_model is True
    assert created["params"].model_name is None
    assert created["params"].model_provider is None
    assert payload["inherit_default_model"] is True
    assert payload["model_name"] is None
    assert payload["model_provider"] is None

    with pytest.raises(ToolError, match="inherit_default_model"):
        await _tool(mcp_server.create_agent_preset)(
            workspace_id=str(workspace_id),
            name="Conflict agent",
            inherit_default_model=True,
            model_name="gpt-5-mini",
            model_provider="openai",
        )


@pytest.mark.anyio
async def test_update_and_get_agent_preset_expose_inherit_default_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read", "agent:update"}),
    )
    captured: dict[str, Any] = {}
    now = datetime.now(UTC)
    preset = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Security triage",
        slug="security-triage",
        description=None,
        instructions="Original prompt",
        model_name="gpt-4o-mini",
        model_provider="openai",
        catalog_id=None,
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        agents={},
        retries=3,
        enable_thinking=True,
        enable_internet_access=False,
        current_version_id=None,
        created_at=now,
        updated_at=now,
    )

    async def _resolve(_workspace_id: str) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    class _PresetService(_PresetReadBuilder):
        async def get_preset_by_slug(self, preset_slug: str) -> SimpleNamespace:
            assert preset_slug == "security-triage"
            return preset

        async def update_preset(
            self, current_preset: Any, params: Any
        ) -> SimpleNamespace:
            captured["params"] = params
            # The stored sentinel pair is the only inherit fact.
            preset.model_name = INHERITED_MODEL_SENTINEL
            preset.model_provider = INHERITED_MODEL_SENTINEL
            return preset

        async def list_channel_tools(self, preset_id: uuid.UUID) -> Any:
            return SimpleNamespace(groups=[], failed_plugins=[])

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentPresetService,
        "with_session",
        lambda role: _AsyncContext(_PresetService()),
    )

    with pytest.raises(ToolError, match="inherit_default_model"):
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
            inherit_default_model=True,
            model_name="gpt-4o-mini",
            model_provider="openai",
        )

    updated = _payload(
        await _tool(mcp_server.update_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
            inherit_default_model=True,
        )
    )
    assert captured["params"].inherit_default_model is True
    assert updated["inherit_default_model"] is True
    assert updated["model_name"] is None

    fetched = _payload(
        await _tool(mcp_server.get_agent_preset)(
            workspace_id=str(workspace_id),
            preset_slug="security-triage",
        )
    )
    assert fetched["inherit_default_model"] is True
    assert fetched["model_name"] is None
    assert fetched["model_provider"] is None


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
@pytest.mark.parametrize("tool_name", ["list_case_tasks", "get_case_task"])
async def test_case_task_reads_need_case_read(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    """Task text can hold case field and table values, so it needs case:read."""

    def _deny(_role: Any, scope: str) -> None:
        raise ScopeDeniedError(required_scopes=[scope], missing_scopes=[scope])

    monkeypatch.setattr(mcp_server, "check_scopes", _deny)
    arg = "case_id" if tool_name == "list_case_tasks" else "task_id"

    with pytest.raises(ToolError, match="Missing required scope: case:read"):
        await _tool(mcp_server.__dict__[tool_name])(
            workspace_id=str(uuid.uuid4()), **{arg: str(uuid.uuid4())}
        )


@pytest.mark.anyio
async def test_update_table_sets_audit_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    class _TablesService:
        async def get_table(self, tid: uuid.UUID) -> Any:
            return SimpleNamespace(id=tid, name="alerts", audit_enabled=True)

        async def update_table(self, table: Any, params: Any) -> Any:
            captured["params"] = params.model_dump(exclude_none=True)
            return SimpleNamespace(
                id=table.id, name=table.name, audit_enabled=params.audit_enabled
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService,
        "with_session",
        lambda role: _AsyncContext(_TablesService()),
    )

    result = _payload(
        await _tool(mcp_server.update_table)(
            workspace_id=str(workspace_id), table_id=str(table_id), audit_enabled=False
        )
    )

    assert captured["params"] == {"audit_enabled": False}
    assert result == {"id": str(table_id), "name": "alerts", "audit_enabled": False}


@pytest.mark.anyio
async def test_update_table_audit_enabled_needs_table_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        scopes=frozenset({"table:read"}),
    )
    table = SimpleNamespace(id=uuid.uuid4(), name="alerts", audit_enabled=True)

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws_id, role

    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    service = TablesService(session, role)
    monkeypatch.setattr(service, "get_table", AsyncMock(return_value=table))
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TablesService, "with_session", lambda role: _AsyncContext(service)
    )

    with pytest.raises(ToolError, match="Missing required scope: table:update"):
        await _tool(mcp_server.update_table)(
            workspace_id=str(workspace_id),
            table_id=str(table.id),
            audit_enabled=False,
        )
    session.execute.assert_not_called()
    assert table.audit_enabled is True


@pytest.mark.anyio
async def test_list_table_row_history_returns_changes_with_actors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    class _HistoryService:
        async def list_row_history(
            self, tid: uuid.UUID, rid: uuid.UUID, page: PageParams
        ) -> TableRowHistoryRead:
            captured.update(table_id=tid, row_id=rid, page=page)
            return TableRowHistoryRead(
                items=[
                    TableRowChangeRead(
                        id=uuid.uuid4(),
                        operation=RowChangeOperation.UPDATE,
                        old={"severity": "low"},
                        new={"severity": "high"},
                        created_at=datetime.now(UTC),
                        actor=ChangeSetRead(
                            actor_type=ChangeActorType.AGENT, via=ChangeVia.MCP
                        ),
                    )
                ],
                next_cursor="cursor-2",
                has_more=True,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableRowHistoryService,
        "with_session",
        lambda role: _AsyncContext(_HistoryService()),
    )

    result = _payload(
        await _tool(mcp_server.list_table_row_history)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            row_id=str(row_id),
            limit=1000,
            cursor="cursor-1",
        )
    )

    assert captured == {
        "table_id": table_id,
        "row_id": row_id,
        "page": PageParams(
            limit=mcp_server.config.TRACECAT__LIMIT_CURSOR_MAX, cursor="cursor-1"
        ),
    }
    [line] = result["items"]
    assert (line["operation"], line["old"], line["new"]) == (
        "update",
        {"severity": "low"},
        {"severity": "high"},
    )
    assert (line["actor"]["actor_type"], line["actor"]["via"]) == ("agent", "mcp")
    assert result["next_cursor"] == "cursor-2"


@pytest.mark.anyio
async def test_list_overrides_passes_filters_and_returns_both_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    version_id = uuid.uuid4()
    since = datetime(2026, 12, 1, tzinfo=UTC)
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    class _OverridesService:
        async def list_overrides(
            self, filters: OverrideFilters, page: PageParams
        ) -> OverrideListRead:
            captured.update(filters=filters, page=page)
            return OverrideListRead(
                items=[
                    OverrideRead(
                        id=uuid.uuid4(),
                        kind=OverrideKind.TABLE_ROW,
                        table_id=table_id,
                        row_id=row_id,
                        columns=["severity"],
                        old={"severity": "high"},
                        new={"severity": "low"},
                        created_at=datetime.now(UTC),
                        actor=ChangeSetRead(actor_type=ChangeActorType.USER),
                        overridden=OverriddenChangeRead(
                            id=uuid.uuid4(),
                            value={"severity": "high"},
                            created_at=datetime.now(UTC),
                            actor=ChangeSetRead(
                                actor_type=ChangeActorType.AGENT,
                                agent_preset_version_id=version_id,
                            ),
                        ),
                    )
                ],
                next_cursor="cursor-2",
                has_more=True,
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.OverridesService,
        "with_session",
        lambda role: _AsyncContext(_OverridesService()),
    )

    result = _payload(
        await _tool(mcp_server.list_overrides)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            row_id=str(row_id),
            agent_preset_version_id=str(version_id),
            since=since,
            limit=1000,
            cursor="cursor-1",
        )
    )

    assert captured == {
        "filters": OverrideFilters(
            table_id=table_id,
            row_id=row_id,
            agent_preset_version_id=version_id,
            since=since,
        ),
        "page": PageParams(
            limit=mcp_server.config.TRACECAT__LIMIT_CURSOR_MAX, cursor="cursor-1"
        ),
    }
    [item] = result["items"]
    assert (item["kind"], item["columns"], item["new"]) == (
        "table_row",
        ["severity"],
        {"severity": "low"},
    )
    assert item["overridden"]["value"] == {"severity": "high"}
    assert item["overridden"]["actor"]["actor_type"] == "agent"
    assert result["next_cursor"] == "cursor-2"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scopes", "filters", "missing"),
    [
        # A table's overrides need table:read, even with case:read.
        ({"case:read"}, {"table_id": str(uuid.uuid4())}, "table:read"),
        ({"workflow:read"}, {}, "case:read"),
    ],
)
async def test_list_overrides_needs_the_kinds_read_scope(
    monkeypatch: pytest.MonkeyPatch,
    scopes: set[str],
    filters: dict[str, str],
    missing: str,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        scopes=frozenset(scopes),
    )

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws_id, role

    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.OverridesService,
        "with_session",
        lambda role: _AsyncContext(OverridesService(session, role)),
    )

    with pytest.raises(ToolError, match=f"Missing required scope: .*{missing}"):
        await _tool(mcp_server.list_overrides)(
            workspace_id=str(workspace_id), **filters
        )
    session.execute.assert_not_called()


@pytest.mark.anyio
async def test_export_overrides_returns_a_page_of_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    case_id = uuid.uuid4()
    session_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    async def export_override_records(
        role: Any, filters: OverrideFilters, cursor: str | None, max_records: int
    ) -> AsyncIterator[OverrideRecord | OverrideExportCutOff]:
        captured.update(filters=filters, cursor=cursor, max_records=max_records)
        yield OverrideRecord(
            kind=OverrideKind.CASE,
            override_id=uuid.uuid4(),
            overridden_id=uuid.uuid4(),
            case_id=case_id,
            field_key="severity",
            before_value="low",
            agent_value="high",
            human_value="medium",
            agent_changed_at=datetime.now(UTC),
            human_changed_at=datetime.now(UTC),
            agent_actor_type=ChangeActorType.AGENT,
            agent_session_id=session_id,
            transcript_url=f"/workspaces/{workspace_id}/chat/{session_id}",
        )
        yield OverrideExportCutOff(next_cursor="cursor-2")

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server, "export_override_records", export_override_records)

    result = _payload(
        await _tool(mcp_server.export_overrides)(
            workspace_id=str(workspace_id),
            case_id=str(case_id),
            since=datetime(2026, 12, 1),
            limit=1000,
            cursor="cursor-1",
        )
    )

    # The page size is capped, and a time without a zone is UTC.
    assert captured == {
        "filters": OverrideFilters(
            case_id=case_id, since=datetime(2026, 12, 1, tzinfo=UTC)
        ),
        "cursor": "cursor-1",
        "max_records": mcp_server.config.TRACECAT__LIMIT_CURSOR_MAX,
    }
    [record] = result["items"]
    assert (
        record["before_value"],
        record["agent_value"],
        record["human_value"],
    ) == ("low", "high", "medium")
    assert record["agent_session_id"] == str(session_id)
    assert record["transcript_url"] == f"/workspaces/{workspace_id}/chat/{session_id}"
    # The cut-off is the next page's cursor.
    assert (result["next_cursor"], result["has_more"]) == ("cursor-2", True)


@pytest.mark.anyio
async def test_get_case_state_at_returns_the_rebuilt_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    case_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    at = datetime(2026, 12, 1, tzinfo=UTC)
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    class _StateService:
        async def state_at(
            self, cid: uuid.UUID, moment: datetime | None
        ) -> CaseStateRead:
            captured.update(case_id=cid, at=moment)
            if moment is None:
                raise TracecatConflictError("can't be rebuilt")
            return CaseStateRead(
                case_id=cid,
                as_of=moment,
                deleted=False,
                case=CaseState(
                    id=cid,
                    summary="Phishing",
                    description="Draft",
                    status=CaseStatus.NEW,
                    priority=CasePriority.LOW,
                    severity=CaseSeverity.HIGH,
                    tags=[CaseSnapshotTag(id=tag_id, ref="triage")],
                ),
                applied_change_ids=[uuid.uuid4()],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.CaseStateService,
        "with_session",
        lambda role: _AsyncContext(_StateService()),
    )

    result = _payload(
        await _tool(mcp_server.get_case_state_at)(
            workspace_id=str(workspace_id), case_id=str(case_id), at=at
        )
    )

    assert captured == {"case_id": case_id, "at": at}
    assert (result["case_id"], result["deleted"]) == (str(case_id), False)
    assert (result["case"]["severity"], result["case"]["tags"]) == (
        "high",
        [{"id": str(tag_id), "ref": "triage"}],
    )
    with pytest.raises(ToolError, match="can't be rebuilt"):
        await _tool(mcp_server.get_case_state_at)(
            workspace_id=str(workspace_id), case_id=str(case_id)
        )


@pytest.mark.anyio
async def test_get_table_row_state_at_returns_the_rebuilt_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    table_id = uuid.uuid4()
    row_id = uuid.uuid4()
    at = datetime(2026, 12, 1, tzinfo=UTC)
    captured: dict[str, Any] = {}

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Any]:
        return ws_id, SimpleNamespace(workspace_id=ws_id)

    class _HistoryService:
        async def row_state_at(
            self, tid: uuid.UUID, rid: uuid.UUID, moment: datetime | None
        ) -> TableRowStateRead:
            captured.update(table_id=tid, row_id=rid, at=moment)
            return TableRowStateRead(
                table_id=tid,
                row_id=rid,
                as_of=at,
                deleted=True,
                row={"severity": "high"},
                inserted_at=at - timedelta(days=1),
                deleted_at=at,
                applied_change_ids=[uuid.uuid4(), uuid.uuid4()],
            )

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableRowHistoryService,
        "with_session",
        lambda role: _AsyncContext(_HistoryService()),
    )

    result = _payload(
        await _tool(mcp_server.get_table_row_state_at)(
            workspace_id=str(workspace_id),
            table_id=str(table_id),
            row_id=str(row_id),
            at=at,
        )
    )

    assert captured == {"table_id": table_id, "row_id": row_id, "at": at}
    assert (result["deleted"], result["row"]) == (True, {"severity": "high"})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "service", "args", "missing"),
    [
        (
            mcp_server.get_case_state_at,
            CaseStateService,
            {"case_id": str(uuid.uuid4())},
            "case:read",
        ),
        (
            mcp_server.get_table_row_state_at,
            TableRowHistoryService,
            {"table_id": str(uuid.uuid4()), "row_id": str(uuid.uuid4())},
            "table:read",
        ),
        (mcp_server.export_overrides, OverridesService, {}, "case:read"),
    ],
)
async def test_replay_and_export_tools_need_read_scopes(
    monkeypatch: pytest.MonkeyPatch,
    tool: Any,
    service: Any,
    args: dict[str, str],
    missing: str,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        scopes=frozenset({"workflow:read"}),
    )

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws_id, role

    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        service, "with_session", lambda role: _AsyncContext(service(session, role))
    )

    with pytest.raises(ToolError, match=f"Missing required scope: .*{missing}"):
        await _tool(tool)(workspace_id=str(workspace_id), **args)
    session.execute.assert_not_called()
    session.scalar.assert_not_called()


@pytest.mark.anyio
async def test_list_table_row_history_needs_table_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-mcp",
        scopes=frozenset({"table:create"}),
    )

    async def _resolve(ws_id: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws_id, role

    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.TableRowHistoryService,
        "with_session",
        lambda role: _AsyncContext(TableRowHistoryService(session, role)),
    )

    with pytest.raises(ToolError, match="Missing required scope: table:read"):
        await _tool(mcp_server.list_table_row_history)(
            workspace_id=str(workspace_id),
            table_id=str(uuid.uuid4()),
            row_id=str(uuid.uuid4()),
        )
    session.execute.assert_not_called()


@pytest.mark.anyio
async def test_table_reads_need_table_read(monkeypatch):
    """`list_tables` and `get_table` need `table:read`, as the REST routes do,
    and say which scope is missing."""
    viewer = Role(
        type="user",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID | None, Role]:
        return viewer.workspace_id, viewer

    opened = MagicMock()
    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(mcp_server.TablesService, "with_session", opened)

    with pytest.raises(ToolError, match="Missing required scope: table:read"):
        await _tool(mcp_server.list_tables)(workspace_id=str(viewer.workspace_id))
    with pytest.raises(ToolError, match="Missing required scope: table:read"):
        await _tool(mcp_server.get_table)(
            workspace_id=str(viewer.workspace_id), table_id=str(uuid.uuid4())
        )
    opened.assert_not_called()


# ---------------------------------------------------------------------------
# Tunnel tools
# ---------------------------------------------------------------------------


def _tunnel_tool_env(
    monkeypatch: pytest.MonkeyPatch,
    service: SimpleNamespace,
    scopes: frozenset[str],
) -> uuid.UUID:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )

    async def resolve(_workspace_id):
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    monkeypatch.setattr(
        mcp_server,
        "TunnelsService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )
    return workspace_id


def _native_tunnel(workspace_id: uuid.UUID) -> WorkspaceTunnel:
    now = datetime.now(UTC)
    return WorkspaceTunnel(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="onprem-splunk",
        provider="native",
        allowed_targets=[{"host": "splunk.internal", "ports": [8089]}],
        enabled=True,
        managed=False,
        created_at=now,
        updated_at=now,
    )


def _native_enrollment(tunnel_id: uuid.UUID) -> NativeTunnelEnrollment:
    return NativeTunnelEnrollment(
        tunnel_id=tunnel_id,
        enroll_code="TT-SYNTHETIC",
        enroll_code_expires_at=datetime.now(UTC),
        server="tunnels.example.com:443",
        ca_sha256="0" * 64,
        docker_install_command=None,
        kubernetes_install_command=None,
        linux_install_command=None,
    )


@pytest.mark.anyio
async def test_list_tunnels_returns_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(list_tunnels=AsyncMock())
    workspace_id = _tunnel_tool_env(monkeypatch, service, frozenset({"tunnel:read"}))
    tunnel = _native_tunnel(workspace_id)
    service.list_tunnels.return_value = Page(items=[tunnel], next_cursor="next")

    page = await _tool(mcp_server.list_tunnels)(workspace_id=workspace_id, limit=5)

    assert [item.id for item in page.items] == [tunnel.id]
    assert page.items[0].provider == "native"
    item = page.items[0].model_dump(mode="json")
    expected = TunnelRead.from_database(tunnel).model_dump(mode="json")
    assert expected.pop("workspace_id") == str(workspace_id)
    assert item == expected
    assert page.next_cursor == "next"
    assert page.has_more is True
    assert service.list_tunnels.await_args.args[0].limit == 5


@pytest.mark.anyio
async def test_tunnel_tools_require_their_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        list_tunnels=AsyncMock(),
        create_native_tunnel=AsyncMock(),
        get_tunnel=AsyncMock(),
        issue_enroll_code=AsyncMock(),
    )
    workspace_id = _tunnel_tool_env(monkeypatch, service, frozenset({"tunnel:read"}))

    with pytest.raises(ToolError, match="tunnel:create"):
        await _tool(mcp_server.create_native_tunnel)(
            workspace_id=workspace_id,
            name="onprem-splunk",
            allowed_targets=[{"host": "splunk.internal", "ports": [8089]}],
        )
    with pytest.raises(ToolError, match="tunnel:update"):
        await _tool(mcp_server.issue_tunnel_enroll_code)(
            workspace_id=workspace_id, tunnel_id=uuid.uuid4()
        )
    service.create_native_tunnel.assert_not_awaited()
    service.issue_enroll_code.assert_not_awaited()


@pytest.mark.anyio
async def test_create_native_tunnel_returns_the_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(create_native_tunnel=AsyncMock())
    workspace_id = _tunnel_tool_env(monkeypatch, service, frozenset({"tunnel:create"}))
    tunnel = _native_tunnel(workspace_id)
    created = NativeTunnelCreated(
        tunnel=TunnelRead.from_database(tunnel),
        enrollment=_native_enrollment(tunnel.id),
    )
    service.create_native_tunnel.return_value = created

    result = await _tool(mcp_server.create_native_tunnel)(
        workspace_id=workspace_id,
        name="onprem-splunk",
        allowed_targets=[{"host": "Splunk.Internal.", "ports": [8089]}],
    )

    assert result.tunnel.id == tunnel.id
    assert result.tunnel.allowed_targets[0].model_dump() == {
        "host": "splunk.internal",
        "ports": [8089],
    }
    expected_enrollment = created.enrollment.model_dump()
    assert expected_enrollment.pop("tunnel_id") == tunnel.id
    assert result.enrollment.model_dump() == expected_enrollment
    params = service.create_native_tunnel.await_args.args[0]
    assert params.name == "onprem-splunk"
    assert params.allowed_targets[0].host == "splunk.internal"


@pytest.mark.anyio
async def test_create_native_tunnel_reports_unavailable_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        create_native_tunnel=AsyncMock(
            side_effect=TunnelGatewayUnavailableError("Tunnel server is off")
        )
    )
    workspace_id = _tunnel_tool_env(monkeypatch, service, frozenset({"tunnel:create"}))

    with pytest.raises(ToolError, match="Tunnel server is off"):
        await _tool(mcp_server.create_native_tunnel)(
            workspace_id=workspace_id,
            name="onprem-splunk",
            allowed_targets=[{"host": "splunk.internal", "ports": [8089]}],
        )


@pytest.mark.anyio
async def test_issue_tunnel_enroll_code_and_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        get_tunnel=AsyncMock(),
        issue_enroll_code=AsyncMock(),
        get_tunnel_status=AsyncMock(),
    )
    workspace_id = _tunnel_tool_env(
        monkeypatch, service, frozenset({"tunnel:read", "tunnel:update"})
    )
    tunnel = _native_tunnel(workspace_id)
    service.get_tunnel.return_value = tunnel
    enrollment = _native_enrollment(tunnel.id)
    service.issue_enroll_code.return_value = enrollment
    status = TunnelStatusRead(tunnel_id=tunnel.id, managed=True, site_online=True)
    service.get_tunnel_status.return_value = status

    issued = await _tool(mcp_server.issue_tunnel_enroll_code)(
        workspace_id=workspace_id, tunnel_id=tunnel.id
    )
    read = await _tool(mcp_server.get_tunnel_status)(
        workspace_id=workspace_id, tunnel_id=tunnel.id
    )

    expected_enrollment = enrollment.model_dump()
    assert expected_enrollment.pop("tunnel_id") == tunnel.id
    assert issued.model_dump() == expected_enrollment
    assert read.model_dump() == {
        "managed": True,
        "site_online": True,
        "gateway_ready": None,
    }
    service.issue_enroll_code.assert_awaited_once_with(tunnel)
    service.get_tunnel_status.assert_awaited_once_with(tunnel)


@pytest.mark.anyio
async def test_issue_tunnel_enroll_code_reports_missing_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        get_tunnel=AsyncMock(side_effect=TracecatNotFoundError("Tunnel not found")),
        issue_enroll_code=AsyncMock(),
    )
    workspace_id = _tunnel_tool_env(monkeypatch, service, frozenset({"tunnel:update"}))

    with pytest.raises(ToolError, match="Tunnel not found"):
        await _tool(mcp_server.issue_tunnel_enroll_code)(
            workspace_id=workspace_id, tunnel_id=uuid.uuid4()
        )
    service.issue_enroll_code.assert_not_awaited()


@pytest.mark.anyio
async def test_catalog_model_match_tools_are_not_registered() -> None:
    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}

    for name in (
        "get_agent_catalog_model_match",
        "set_agent_catalog_model_match",
        "clear_agent_catalog_model_match",
    ):
        assert name not in tools, (
            f"{name} was removed from the MCP surface and must not be registered"
        )


_SUBSCRIPTION_TOOLS = ("get_subscription", "set_subscription")


def _patch_subscription_service(monkeypatch: pytest.MonkeyPatch, service: Any) -> None:
    monkeypatch.setattr(
        mcp_server,
        "NotificationSubscriptionService",
        SimpleNamespace(with_session=lambda role: _AsyncContext(service)),
    )


@pytest.mark.anyio
async def test_subscription_tools_are_registered_without_delete_tools() -> None:
    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}

    assert set(_SUBSCRIPTION_TOOLS) <= tools
    assert "list_subscribers" not in tools
    assert not [n for n in tools if "subscription" in n and "delete" in n]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_subscription_returns_state_and_subscribers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.notifications.enums import (
        NotificationResourceType,
        SubscriptionReason,
        SubscriptionState,
    )
    from tracecat.notifications.subscriptions.schemas import (
        MySubscriptionRead,
        SubscriberRead,
    )

    resource_id = uuid.uuid4()
    user_id = uuid.uuid4()
    pages: list[Any] = []

    async def _get_mine(resource: Any) -> MySubscriptionRead:
        return MySubscriptionRead(
            resource_type=resource.resource_type,
            resource_id=resource.resource_id,
            state=SubscriptionState.SUBSCRIBED,
            reason=SubscriptionReason.MANUAL,
        )

    async def _list_subscribers(_resource: Any, page: Any) -> Any:
        pages.append(page)
        return SimpleNamespace(
            items=[
                SubscriberRead(
                    user_id=user_id,
                    reason=SubscriptionReason.MANUAL,
                    created_at=datetime.now(UTC),
                )
            ],
            next_cursor="next",
            prev_cursor=None,
            has_more=True,
            has_previous=False,
        )

    _patch_subscription_service(
        monkeypatch,
        SimpleNamespace(get_mine=_get_mine, list_subscribers=_list_subscribers),
    )

    result = await _tool(mcp_server.get_subscription)(
        workspace_id=str(uuid.uuid4()),
        resource_type=NotificationResourceType.CASE,
        resource_id=str(resource_id),
        limit=5,
        cursor="cur",
    )

    payload = _payload(result)
    assert payload["state"] == "subscribed"
    assert payload["resource_id"] == str(resource_id)
    assert payload["subscribers"]["items"][0]["user_id"] == str(user_id)
    assert payload["subscribers"]["next_cursor"] == "next"
    assert pages[0].limit == 5
    assert pages[0].cursor == "cur"


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_subscription_maps_a_scope_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.notifications.enums import NotificationResourceType

    async def _get_mine(_resource: Any) -> Any:
        raise ScopeDeniedError(
            required_scopes=["workflow:read"], missing_scopes=["workflow:read"]
        )

    _patch_subscription_service(monkeypatch, SimpleNamespace(get_mine=_get_mine))

    with pytest.raises(ToolError, match="Missing required scope: workflow:read"):
        await _tool(mcp_server.get_subscription)(
            workspace_id=str(uuid.uuid4()),
            resource_type=NotificationResourceType.WORKFLOW,
            resource_id=str(uuid.uuid4()),
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_get_subscription_maps_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.notifications.enums import NotificationResourceType

    async def _get_mine(_resource: Any) -> Any:
        raise TracecatNotFoundError("case not found")

    _patch_subscription_service(monkeypatch, SimpleNamespace(get_mine=_get_mine))

    with pytest.raises(ToolError, match="case not found"):
        await _tool(mcp_server.get_subscription)(
            workspace_id=str(uuid.uuid4()),
            resource_type=NotificationResourceType.CASE,
            resource_id=str(uuid.uuid4()),
        )


_NOTIFICATION_TOOLS = (
    "list_notifications",
    "update_notifications",
    "get_notification_preferences",
    "set_notification_preference",
    "send_notification",
)


@pytest.mark.anyio
async def test_notification_tools_are_registered_without_delete_tools() -> None:
    tools = {tool.name for tool in await mcp_server.mcp.list_tools()}

    assert set(_NOTIFICATION_TOOLS) <= tools
    assert "get_unread_notification_count" not in tools
    assert "mark_all_notifications_read" not in tools
    assert not [n for n in tools if "notification" in n and "delete" in n]


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_send_notification_maps_a_missing_broadcast_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _send_message(_params: Any) -> None:
        raise ScopeDeniedError(
            required_scopes=["notification:broadcast"],
            missing_scopes=["notification:broadcast"],
        )

    monkeypatch.setattr(
        mcp_server,
        "NotificationSendService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(send_message=_send_message)
            )
        ),
    )

    with pytest.raises(
        ToolError, match="Missing required scope: notification:broadcast"
    ):
        await _tool(mcp_server.send_notification)(
            workspace_id=str(uuid.uuid4()), title="Hi", to_workspace=True
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("resolved_workspace")
async def test_send_notification_rejects_an_external_link() -> None:
    with pytest.raises(
        ToolError,
        match="link must be a Tracecat page path under /workspaces/ or /organization/",
    ):
        await _tool(mcp_server.send_notification)(
            workspace_id=str(uuid.uuid4()),
            title="Hi",
            link="https://evil.example.com",
            to_workspace=True,
        )


@pytest.mark.anyio
async def test_update_notifications_all_unread_and_empty_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )

    async def _resolve(_org_id: Any) -> Role:
        return role

    calls: list[Any] = []

    async def _mark_all_read(*, workspace_id: Any) -> int:
        calls.append(workspace_id)
        return 4

    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve)
    monkeypatch.setattr(
        mcp_server,
        "NotificationInboxService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(mark_all_read=_mark_all_read)
            )
        ),
    )

    workspace_id = uuid.uuid4()
    result = await _tool(mcp_server.update_notifications)(all_unread=True)
    assert _payload(result)["message"] == "Marked 4 notifications read"
    result = await _tool(mcp_server.update_notifications)(
        all_unread=True, read=True, workspace_id=workspace_id
    )
    assert _payload(result)["message"] == "Marked 4 notifications read"
    assert calls == [None, workspace_id]
    with pytest.raises(ToolError, match="all_unread only marks notifications read"):
        await _tool(mcp_server.update_notifications)(all_unread=True, archived=True)
    with pytest.raises(ToolError, match="all_unread only marks notifications read"):
        await _tool(mcp_server.update_notifications)(all_unread=True, read=False)
    with pytest.raises(ToolError, match="workspace_id applies only with all_unread"):
        await _tool(mcp_server.update_notifications)(
            notification_ids=[uuid.uuid4()], read=True, workspace_id=workspace_id
        )
    with pytest.raises(ToolError, match="notification_ids is empty"):
        await _tool(mcp_server.update_notifications)(notification_ids=[], read=True)
    with pytest.raises(ToolError, match="Set read, archived, or both"):
        await _tool(mcp_server.update_notifications)(notification_ids=[uuid.uuid4()])


@pytest.mark.anyio
async def test_list_notifications_includes_unread_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.notifications.enums import (
        NotificationResourceType,
        NotificationStatus,
    )

    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    workspace_id = uuid.uuid4()
    seen: list[Any] = []

    async def _list_notifications(_page: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return SimpleNamespace(
            items=[],
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    async def _unread_count(*, workspace_id: Any) -> int:
        seen.append(workspace_id)
        return 3

    monkeypatch.setattr(mcp_server, "_resolve_org_role", AsyncMock(return_value=role))
    monkeypatch.setattr(
        mcp_server,
        "NotificationInboxService",
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(
                SimpleNamespace(
                    list_notifications=_list_notifications,
                    unread_count=_unread_count,
                )
            )
        ),
    )

    resource_id = uuid.uuid4()
    result = await _tool(mcp_server.list_notifications)(
        workspace_id=workspace_id,
        status=NotificationStatus.ARCHIVED,
        type="message",
        resource_type=NotificationResourceType.CASE,
        resource_id=str(resource_id),
    )

    payload = _payload(result)
    assert payload["unread_count"] == 3
    assert payload["items"] == []
    assert seen == [
        {
            "workspace_id": workspace_id,
            "status": NotificationStatus.ARCHIVED,
            "type_key": "message",
            "resource_type": NotificationResourceType.CASE,
            "resource_id": resource_id,
        },
        workspace_id,
    ]


# ---------------------------------------------------------------------------
# Aggregation, bulk updates, members, run search, versions and skill tags
# ---------------------------------------------------------------------------


def _scoped_workspace(monkeypatch: pytest.MonkeyPatch, *scopes: str) -> uuid.UUID:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-mcp",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset(scopes),
    )

    async def resolve(_workspace_id: Any) -> tuple[uuid.UUID, Role]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", resolve)
    return workspace_id


def _service(monkeypatch: pytest.MonkeyPatch, name: str, **methods: Any) -> None:
    monkeypatch.setattr(
        mcp_server,
        name,
        SimpleNamespace(
            with_session=lambda role: _AsyncContext(SimpleNamespace(**methods))
        ),
    )


def _closure_services(
    monkeypatch: pytest.MonkeyPatch,
    *,
    workspace: Any = None,
    entitled: bool = True,
) -> SimpleNamespace:
    """Stub the three services behind the closure requirement tools."""
    if workspace is None:
        workspace = SimpleNamespace(
            settings={"case_closure_required_properties": ["verdict"]}
        )
    dropdowns = [
        SimpleNamespace(ref="disposition", required_on_closure=True),
        SimpleNamespace(ref="source", required_on_closure=False),
    ]

    async def require_entitlement(entitlement: Entitlement) -> None:
        if not entitled:
            raise EntitlementRequired(entitlement.value)

    async def update_workspace(_workspace: Any, *, params: Any) -> Any:
        return SimpleNamespace(
            settings=params.settings.model_dump(mode="json", exclude_unset=True)
        )

    mocks = SimpleNamespace(
        workspace=workspace,
        dropdowns={d.ref: d for d in dropdowns},
        get_workspace=AsyncMock(return_value=workspace),
        update_workspace=AsyncMock(side_effect=update_workspace),
        update_field=AsyncMock(),
        update_definition=AsyncMock(),
        commit=AsyncMock(),
    )
    session = SimpleNamespace(commit=mocks.commit)

    def _shared_session_service(name: str, **methods: Any) -> None:
        def build(given: Any, *, role: Any) -> SimpleNamespace:
            assert given is session
            return SimpleNamespace(**methods)

        monkeypatch.setattr(mcp_server, name, build)

    _service(
        monkeypatch,
        "WorkspaceService",
        session=session,
        get_workspace=mocks.get_workspace,
        update_workspace=mocks.update_workspace,
    )
    _shared_session_service(
        "CaseFieldsService",
        get_field_schema=AsyncMock(
            return_value={"root_cause": {"required_on_closure": True}, "notes": {}}
        ),
        list_field_definitions=AsyncMock(
            return_value=[
                SimpleNamespace(name="root_cause", reserved=False),
                SimpleNamespace(name="notes", reserved=False),
                SimpleNamespace(name="created_at", reserved=True),
            ]
        ),
        update_field=mocks.update_field,
    )
    _shared_session_service(
        "CaseDropdownDefinitionsService",
        require_entitlement=require_entitlement,
        list_definitions=AsyncMock(return_value=dropdowns),
        update_definition=mocks.update_definition,
    )
    return mocks


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scopes", "arguments", "missing"),
    [
        (("case:read",), {}, "workspace:read"),
        (("workspace:read",), {}, "case:read"),
        (
            ("workspace:read", "case:read", "case:update"),
            {"properties": ["verdict"]},
            "workspace:update",
        ),
        (
            ("workspace:read", "case:read", "workspace:update"),
            {"fields": []},
            "case:update",
        ),
        (
            ("workspace:read", "case:read", "workspace:update"),
            {"dropdowns": []},
            "case:update",
        ),
    ],
)
async def test_case_closure_requirements_denies_missing_scope(
    monkeypatch: pytest.MonkeyPatch,
    scopes: tuple[str, ...],
    arguments: dict[str, list[str]],
    missing: str,
) -> None:
    workspace_id = _scoped_workspace(monkeypatch, *scopes)
    services = {
        name: MagicMock()
        for name in (
            "WorkspaceService",
            "CaseFieldsService",
            "CaseDropdownDefinitionsService",
        )
    }
    for name, service in services.items():
        monkeypatch.setattr(mcp_server, name, service)

    tool = (
        mcp_server.update_case_closure_requirements
        if arguments
        else mcp_server.get_case_closure_requirements
    )
    with pytest.raises(ToolError, match=f"Missing required scope: .*{missing}"):
        await _tool(tool)(workspace_id=workspace_id, **arguments)
    assert all(service.mock_calls == [] for service in services.values())


@pytest.mark.anyio
@pytest.mark.parametrize("write", [False, True])
async def test_case_closure_requirements_requires_entitlement(
    monkeypatch: pytest.MonkeyPatch, write: bool
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "workspace:update"
    )
    mocks = _closure_services(monkeypatch, entitled=False)

    with pytest.raises(ToolError, match="case_addons"):
        if write:
            await _tool(mcp_server.update_case_closure_requirements)(
                workspace_id=workspace_id, properties=["verdict"]
            )
        else:
            await _tool(mcp_server.get_case_closure_requirements)(
                workspace_id=workspace_id
            )
    mocks.get_workspace.assert_not_awaited()
    mocks.update_workspace.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("configured", [None, ["verdict"]])
async def test_get_case_closure_requirements(
    monkeypatch: pytest.MonkeyPatch, configured: list[str] | None
) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "workspace:read", "case:read")
    mocks = _closure_services(
        monkeypatch,
        workspace=SimpleNamespace(
            settings={"case_closure_required_properties": configured}
        ),
    )

    result = await _tool(mcp_server.get_case_closure_requirements)(
        workspace_id=workspace_id
    )

    assert _payload(result) == {
        "properties": configured or [],
        "fields": ["root_cause"],
        "dropdowns": ["disposition"],
    }
    mocks.get_workspace.assert_awaited_once_with(workspace_id)
    mocks.update_workspace.assert_not_awaited()
    mocks.update_field.assert_not_awaited()
    mocks.update_definition.assert_not_awaited()


@pytest.mark.anyio
async def test_update_case_closure_requirements_replaces_given_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "workspace:update", "case:update"
    )
    mocks = _closure_services(monkeypatch)

    result = await _tool(mcp_server.update_case_closure_requirements)(
        workspace_id=workspace_id,
        properties=[],
        fields=["notes"],
        dropdowns=["disposition", "source"],
    )

    assert _payload(result) == {
        "properties": [],
        "fields": ["notes"],
        "dropdowns": ["disposition", "source"],
    }
    params = mocks.update_workspace.call_args.kwargs["params"]
    assert params.model_dump(mode="json", exclude_unset=True) == {
        "settings": {"case_closure_required_properties": []}
    }
    assert [
        (call.args[0], call.args[1].required_on_closure)
        for call in mocks.update_field.await_args_list
    ] == [("notes", True), ("root_cause", False)]
    # `disposition` is already required, so only `source` changes.
    mocks.update_definition.assert_awaited_once()
    definition, update = mocks.update_definition.call_args.args
    assert definition is mocks.dropdowns["source"]
    assert update.model_dump(exclude_unset=True) == {"required_on_closure": True}
    # Nothing commits on its own; the tool commits once at the end.
    for call in mocks.update_field.await_args_list:
        assert call.kwargs == {"commit": False}
    assert mocks.update_definition.call_args.kwargs == {"commit": False}
    mocks.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_update_case_closure_requirements_managed_resource_saves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "workspace:update", "case:update"
    )
    mocks = _closure_services(monkeypatch)
    mocks.update_definition.side_effect = ManagedResourceLockedError(
        SyncResourceType.CASE_DROPDOWN, uuid.uuid4()
    )

    with pytest.raises(ToolError, match="Managed by Tracecat"):
        await _tool(mcp_server.update_case_closure_requirements)(
            workspace_id=workspace_id,
            properties=[],
            fields=["notes"],
            dropdowns=["source"],
        )

    mocks.update_field.assert_awaited()
    mocks.update_workspace.assert_not_awaited()
    mocks.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_update_case_closure_requirements_leaves_omitted_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "case:update"
    )
    mocks = _closure_services(monkeypatch)

    result = await _tool(mcp_server.update_case_closure_requirements)(
        workspace_id=workspace_id, dropdowns=[]
    )

    assert _payload(result) == {
        "properties": ["verdict"],
        "fields": ["root_cause"],
        "dropdowns": [],
    }
    mocks.update_workspace.assert_not_awaited()
    mocks.update_field.assert_not_awaited()
    mocks.update_definition.assert_awaited_once()


@pytest.mark.anyio
async def test_update_case_closure_requirements_is_one_transaction(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against the database: a refused dropdown undoes the field change too."""
    await seed_workspace(session, svc_role, fake_vcs=FakeVcsServer())
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None

    @asynccontextmanager
    async def with_test_session(role: Role) -> AsyncIterator[WorkspaceService]:
        yield WorkspaceService(session, role=role)

    monkeypatch.setattr(mcp_server.WorkspaceService, "with_session", with_test_session)
    before = await mcp_server._case_closure_requirements(workspace_id, svc_role)

    fields = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == workspace_id)
    )
    assert fields is not None and fields.schema
    field_id = next(iter(fields.schema))
    dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == workspace_id
        )
    )
    assert dropdown is not None
    await mark_managed(session, svc_role, SyncResourceType.CASE_DROPDOWN, dropdown.id)
    await session.commit()

    with pytest.raises(ManagedResourceLockedError):
        await mcp_server._case_closure_requirements(
            workspace_id,
            svc_role,
            properties=[],
            fields=sorted(set(before.fields) ^ {field_id}),
            dropdowns=sorted(set(before.dropdowns) ^ {dropdown.ref}),
        )
    # Production sessions roll back when the failed call leaves its context.
    await session.rollback()

    after = await mcp_server._case_closure_requirements(workspace_id, svc_role)
    assert after == before


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "Pass at least one of properties, fields or dropdowns"),
        (
            {"fields": ["created_at"], "dropdowns": ["source"]},
            "Unknown case fields: created_at",
        ),
        (
            {"fields": ["notes"], "dropdowns": ["missing"]},
            "Unknown case dropdowns: missing",
        ),
    ],
)
async def test_update_case_closure_requirements_rejects_before_writing(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, list[str]], message: str
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "workspace:update", "case:update"
    )
    mocks = _closure_services(monkeypatch)

    with pytest.raises(ToolError, match=message):
        await _tool(mcp_server.update_case_closure_requirements)(
            workspace_id=workspace_id, **arguments
        )
    mocks.update_workspace.assert_not_awaited()
    mocks.update_field.assert_not_awaited()
    mocks.update_definition.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("write", [False, True])
async def test_case_closure_requirements_workspace_not_found(
    monkeypatch: pytest.MonkeyPatch, write: bool
) -> None:
    workspace_id = _scoped_workspace(
        monkeypatch, "workspace:read", "case:read", "workspace:update"
    )
    mocks = _closure_services(monkeypatch)
    mocks.get_workspace.return_value = None

    with pytest.raises(ToolError, match=f"Workspace {workspace_id} not found"):
        if write:
            await _tool(mcp_server.update_case_closure_requirements)(
                workspace_id=workspace_id, properties=[]
            )
        else:
            await _tool(mcp_server.get_case_closure_requirements)(
                workspace_id=workspace_id
            )
    mocks.update_workspace.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("sub_case", [False, True])
async def test_case_update_tools_forward_closure_failures(
    monkeypatch: pytest.MonkeyPatch, sub_case: bool
) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "case:update")
    case_id = uuid.uuid4()
    if sub_case:
        detail = SubCaseClosureRequirementsDetail(
            case_id=str(uuid.uuid4()),
            case_short_id="CASE-2",
            missing_properties=[CaseClosureProperty.VERDICT],
        ).model_dump_json()
    else:
        detail = ClosureRequirementsDetail(
            missing_properties=[CaseClosureProperty.VERDICT],
        ).model_dump_json()
    _service(
        monkeypatch,
        "CasesService",
        get_case=AsyncMock(return_value=SimpleNamespace(id=case_id)),
        update_case=AsyncMock(side_effect=TracecatValidationError(detail)),
        batch_update_cases=AsyncMock(
            return_value=CaseBatchResponse(
                results=[
                    CaseBatchItemResult(case_id=case_id, success=False, error=detail)
                ],
                succeeded=0,
                failed=1,
            )
        ),
    )

    with pytest.raises(ToolError) as exc:
        await _tool(mcp_server.update_case)(
            workspace_id=workspace_id, case_id=case_id, status="closed"
        )
    assert str(exc.value) == detail

    result = await _tool(mcp_server.update_cases)(
        workspace_id=workspace_id, case_ids=[case_id], status="closed"
    )
    assert _payload(result) == {
        "results": [{"case_id": str(case_id), "success": False, "error": detail}],
        "succeeded": 0,
        "failed": 1,
    }


_EXPANSION_TOOL_ANNOTATIONS = {
    "update_cases": "_IDEMPOTENT",
    "aggregate_cases": "_READ_ONLY",
    "list_workspace_members": "_READ_ONLY",
    "list_workspace_assignees": "_READ_ONLY",
    "aggregate_table_rows": "_READ_ONLY",
    "search_workflow_executions": "_READ_ONLY",
    "list_workflow_versions": "_READ_ONLY",
    "get_workflow_version": "_READ_ONLY",
    "validate_expression": "_READ_ONLY",
    "list_agent_preset_versions": "_READ_ONLY",
    "get_agent_preset_version": "_READ_ONLY",
    "list_skill_versions": "_READ_ONLY",
    "get_skill_version": "_READ_ONLY",
    "list_skill_tags": "_READ_ONLY",
    "create_skill_tag": "_ADDITIVE",
    "add_skill_tag": "_IDEMPOTENT",
    "remove_skill_tag": "_DESTRUCTIVE",
}


@pytest.mark.anyio
async def test_expansion_tools_are_annotated_and_lean() -> None:
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    for name, preset in _EXPANSION_TOOL_ANNOTATIONS.items():
        mcp_tool = tools[name].to_mcp_tool()
        assert mcp_tool.annotations == getattr(mcp_server, preset), name
        assert "Args:" not in (mcp_tool.description or ""), name
        assert "workspace_id" not in json.dumps(mcp_tool.output_schema), name
        size = (
            len(mcp_tool.description or "")
            + len(json.dumps(mcp_tool.input_schema))
            + len(json.dumps(mcp_tool.output_schema or {}))
        )
        assert size < 5000, f"{name} is {size} characters"

    # Both aggregate tools take the same request shape as the services.
    for name in ("aggregate_cases", "aggregate_table_rows"):
        properties = tools[name].parameters["properties"]
        assert {
            "group_by",
            "aggs",
            "filters",
            "min_count",
            "order_by",
            "sort",
            "limit",
        } <= set(properties), name
    assert "tags" in tools["list_workflows"].parameters["properties"]


@pytest.mark.anyio
async def test_update_cases_forwards_only_passed_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "case:update")
    seen: list[Any] = []

    async def _batch_update(case_ids, params):
        seen.append((case_ids, params))
        return CaseBatchResponse(
            results=[
                CaseBatchItemResult(case_id=case_ids[0], success=True),
                CaseBatchItemResult(case_id=case_ids[1], success=False, error="gone"),
            ],
            succeeded=1,
            failed=1,
        )

    _service(monkeypatch, "CasesService", batch_update_cases=_batch_update)
    first, second, assignee = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    payload = _payload(
        await _tool(mcp_server.update_cases)(
            workspace_id=workspace_id,
            case_ids=[str(first), str(second)],
            status="closed",
            verdict="none",
            assignee_id=str(assignee),
        )
    )

    assert payload["succeeded"] == 1
    assert payload["results"][1] == {
        "case_id": str(second),
        "success": False,
        "error": "gone",
    }
    case_ids, params = seen[0]
    assert case_ids == [first, second]
    assert params.model_fields_set == {"status", "verdict", "assignee_id"}
    assert params.status.value == "closed"
    assert params.verdict is None
    assert params.assignee_id == assignee

    with pytest.raises(ToolError, match="at least one field"):
        await _tool(mcp_server.update_cases)(
            workspace_id=workspace_id, case_ids=[str(first)]
        )
    with pytest.raises(ToolError, match="between 1 and 1000"):
        await _tool(mcp_server.update_cases)(
            workspace_id=workspace_id, case_ids=[], status="closed"
        )


@pytest.mark.anyio
async def test_aggregate_cases_builds_the_service_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.cases.schemas import CaseAggregateResponse
    from tracecat.query.aggregations import AggSpec, GroupBySpec

    workspace_id = _scoped_workspace(monkeypatch, "case:read")
    seen: list[Any] = []

    async def _aggregate(request):
        seen.append(request)
        return CaseAggregateResponse(
            groups=[{"severity": "high", "count": 3}], truncated=True
        )

    _service(monkeypatch, "CasesService", aggregate_cases=_aggregate)

    payload = _payload(
        await _tool(mcp_server.aggregate_cases)(
            workspace_id=workspace_id,
            group_by=[GroupBySpec(field="severity")],
            filters={"field": "status", "op": "in", "value": ["new"]},
            order_by="count",
            sort="desc",
            limit=5,
        )
    )

    assert payload == {"groups": [{"severity": "high", "count": 3}], "truncated": True}
    request = seen[0]
    assert [group.field for group in request.group_by] == ["severity"]
    # Omitted metrics fall back to the service default, a row count.
    assert [agg.function.value for agg in request.aggs] == ["count"]
    assert request.filters is not None
    assert (request.order_by, request.sort.value, request.limit) == ("count", "desc", 5)

    with pytest.raises(ToolError):
        await _tool(mcp_server.aggregate_cases)(
            workspace_id=workspace_id,
            group_by=[GroupBySpec(field="severity")],
            aggs=[AggSpec.model_validate({"function": "count"})],
            limit=0,
        )
    assert len(seen) == 1


@pytest.mark.anyio
async def test_aggregate_table_rows_resolves_the_table_and_checks_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.query.aggregations import AggSpec, GroupBySpec
    from tracecat.tables.schemas import AggregateResponse

    workspace_id = _scoped_workspace(monkeypatch, "table:read")
    table_id = uuid.uuid4()
    seen: list[Any] = []

    async def _get_table(requested_id):
        assert requested_id == table_id
        return SimpleNamespace(name="alerts")

    async def _aggregate(table_name, request):
        seen.append((table_name, request))
        return AggregateResponse(groups=[{"total": 7.5}], truncated=False)

    _service(
        monkeypatch, "TablesService", get_table=_get_table, aggregate_rows=_aggregate
    )

    payload = _payload(
        await _tool(mcp_server.aggregate_table_rows)(
            workspace_id=workspace_id,
            table_id=str(table_id),
            group_by=[],
            aggs=[
                AggSpec.model_validate(
                    {"function": "sum", "field": "score", "alias": "total"}
                )
            ],
        )
    )

    assert payload == {"groups": [{"total": 7.5}], "truncated": False}
    table_name, request = seen[0]
    assert table_name == "alerts"
    assert request.aggs[0].alias == "total"

    _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="table:read"):
        await _tool(mcp_server.aggregate_table_rows)(
            workspace_id=workspace_id,
            table_id=str(table_id),
            group_by=[GroupBySpec(field="status")],
        )


@pytest.mark.anyio
async def test_list_workspace_members_filters_and_requires_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.workspaces.schemas import WorkspaceMember

    workspace_id = _scoped_workspace(monkeypatch, "workspace:member:read")
    members = [
        WorkspaceMember(
            user_id=uuid.uuid4(),
            first_name="Ada",
            last_name="Example",
            email="ada@example.com",
            role_name="Editor",
            via_group=False,
            mfa_enabled=True,
        ),
        WorkspaceMember(
            user_id=uuid.uuid4(),
            first_name=None,
            last_name=None,
            email="bob@example.com",
            role_name="Viewer",
            via_group=True,
            mfa_enabled=False,
        ),
    ]

    class _Membership:
        def __init__(self, session, role=None):
            pass

        async def list_workspace_members(self, requested_id):
            assert requested_id == workspace_id
            return members

    monkeypatch.setattr(mcp_server, "MembershipService", _Membership)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(SimpleNamespace()),
    )

    everyone = await _tool(mcp_server.list_workspace_members)(workspace_id=workspace_id)
    assert [member.email for member in everyone] == [
        "ada@example.com",
        "bob@example.com",
    ]
    assert [member.mfa_enabled for member in everyone] == [True, False]
    assert "workspace_id" not in everyone[0].model_dump()
    matched = await _tool(mcp_server.list_workspace_members)(
        workspace_id=workspace_id, search="  EXAMPLE.com "
    )
    assert len(matched) == 2
    matched = await _tool(mcp_server.list_workspace_members)(
        workspace_id=workspace_id, search="ada ex"
    )
    assert [member.user_id for member in matched] == [members[0].user_id]

    _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="workspace:member:read"):
        await _tool(mcp_server.list_workspace_members)(workspace_id=workspace_id)


@pytest.mark.anyio
async def test_list_workspace_assignees_filters_and_requires_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.pagination import CursorPaginatedResponse
    from tracecat.workspaces.schemas import WorkspaceAssignee

    workspace_id = _scoped_workspace(monkeypatch, "workspace:member:read")
    assignees = [
        WorkspaceAssignee(
            user_id=uuid.uuid4(),
            first_name="Ada",
            last_name="Admin",
            email="ada@example.com",
        ),
        WorkspaceAssignee(
            user_id=uuid.uuid4(),
            first_name=None,
            last_name=None,
            email="bob@example.com",
        ),
    ]
    calls: list[tuple[uuid.UUID, int, str | None, str | None]] = []

    class _Membership:
        def __init__(self, session, role=None):
            pass

        async def list_workspace_assignees(
            self, requested_id, page=None, *, search=None
        ):
            assert page is not None
            calls.append((requested_id, page.limit, page.cursor, search))
            items = assignees[:1] if search else assignees
            return CursorPaginatedResponse(
                items=items,
                next_cursor="next-tok" if not search else None,
                prev_cursor=None,
                has_more=not search,
                has_previous=False,
            )

    monkeypatch.setattr(mcp_server, "MembershipService", _Membership)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(SimpleNamespace()),
    )

    page = await _tool(mcp_server.list_workspace_assignees)(
        workspace_id=workspace_id, limit=50, cursor="prev-tok"
    )
    assert [a.email for a in page.items] == ["ada@example.com", "bob@example.com"]
    assert page.next_cursor == "next-tok"
    assert page.has_more is True
    assert set(page.items[0].model_dump()) == {
        "user_id",
        "email",
        "first_name",
        "last_name",
    }

    matched = await _tool(mcp_server.list_workspace_assignees)(
        workspace_id=workspace_id, search="ada ad", limit=999
    )
    assert [a.user_id for a in matched.items] == [assignees[0].user_id]
    assert matched.has_more is False
    assert calls == [
        (workspace_id, 50, "prev-tok", None),
        (workspace_id, 200, None, "ada ad"),
    ]

    calls.clear()
    _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="workspace:member:read"):
        await _tool(mcp_server.list_workspace_assignees)(workspace_id=workspace_id)
    assert calls == []


@pytest.mark.anyio
async def test_search_workflow_executions_passes_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.workflow.executions.enums import ExecutionType, TriggerType

    workspace_id = _scoped_workspace(monkeypatch, "workflow:read")
    list_page = AsyncMock(
        return_value=SimpleNamespace(
            items=[],
            next_cursor="next",
            prev_cursor=None,
            has_more=True,
            has_previous=False,
        )
    )
    monkeypatch.setattr(
        mcp_server.WorkflowExecutionsService,
        "connect",
        AsyncMock(return_value=SimpleNamespace(list_executions_paginated=list_page)),
    )
    since = datetime(2030, 1, 1, tzinfo=UTC)

    page = await _tool(mcp_server.search_workflow_executions)(
        workspace_id=workspace_id,
        statuses=["FAILED", "TIMED_OUT"],
        trigger_types=["webhook"],
        start_time_from=since,
        limit=500,
    )

    assert page.next_cursor == "next"
    assert list_page.await_args is not None
    kwargs = list_page.await_args.kwargs
    assert kwargs["statuses"] == {"FAILED", "TIMED_OUT"}
    assert kwargs["trigger_types"] == {TriggerType.WEBHOOK}
    assert kwargs["start_time_from"] == since
    assert kwargs["workflow_id"] is None
    assert kwargs["execution_types"] == {ExecutionType.PUBLISHED}
    assert kwargs["pagination"].limit == 100

    await _tool(mcp_server.search_workflow_executions)(
        workspace_id=workspace_id, include_drafts=True
    )
    assert list_page.await_args is not None
    assert list_page.await_args.kwargs["execution_types"] is None

    with pytest.raises(ToolError, match="start_time_from must be before"):
        await _tool(mcp_server.search_workflow_executions)(
            workspace_id=workspace_id,
            start_time_from=since,
            start_time_to=since - timedelta(hours=1),
        )
    _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="workflow:read"):
        await _tool(mcp_server.search_workflow_executions)(workspace_id=workspace_id)


@pytest.mark.anyio
async def test_workflow_version_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "workflow:read")
    workflow_id = uuid.uuid4()
    created = datetime(2030, 1, 1, tzinfo=UTC)
    definitions = [
        SimpleNamespace(version=1, created_at=created, content={"title": "v1"}),
        SimpleNamespace(version=2, created_at=created, content={"title": "v2"}),
    ]

    async def _get_workflow(_workflow_id):
        return SimpleNamespace(id=workflow_id, version=2)

    _service(
        monkeypatch,
        "WorkflowsManagementService",
        get_workflow=_get_workflow,
        session=SimpleNamespace(),
    )

    class _Definitions:
        def __init__(self, session, role=None):
            pass

        async def list_workflow_defitinions(self, workflow_id=None):
            return definitions

        async def get_definition_by_workflow_id(
            self, _workflow_id, *, version=None, load_relationships=True
        ):
            assert load_relationships is False
            return next((d for d in definitions if d.version == version), None)

    monkeypatch.setattr(mcp_server, "WorkflowDefinitionsService", _Definitions)

    versions = await _tool(mcp_server.list_workflow_versions)(
        workspace_id=workspace_id, workflow_id=str(workflow_id)
    )
    assert [(v.version, v.is_current) for v in versions] == [(2, True), (1, False)]

    version = await _tool(mcp_server.get_workflow_version)(
        workspace_id=workspace_id, workflow_id=str(workflow_id), version=1
    )
    assert version.definition == {"title": "v1"}
    assert version.is_current is False

    with pytest.raises(ToolError, match="no version 9"):
        await _tool(mcp_server.get_workflow_version)(
            workspace_id=workspace_id, workflow_id=str(workflow_id), version=9
        )


@pytest.mark.anyio
async def test_list_workflows_forwards_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    _scoped_workspace(monkeypatch, "workflow:read")
    list_workflows = AsyncMock(
        return_value=SimpleNamespace(
            items=[],
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )
    )
    _service(monkeypatch, "WorkflowsManagementService", list_workflows=list_workflows)

    await _tool(mcp_server.list_workflows)(
        workspace_id=str(uuid.uuid4()), tags=["phishing"]
    )

    assert list_workflows.await_args is not None
    assert list_workflows.await_args.kwargs["tags"] == ["phishing"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("expression", "is_valid", "message"),
    [
        ("ACTIONS.fetch.result.items[0]", True, None),
        ("${{ FN.length(TRIGGER.items) > 0 && VARS.cfg.enabled }}", True, None),
        (
            "https://x.example/${{ TRIGGER.id }}/${{ FN.lowercase(TRIGGER.kind) }}",
            True,
            None,
        ),
        ("${{ ACTIONS.fetch.result + }}", False, "Failed to parse"),
        (
            "${{ FN.does_not_exist(TRIGGER.id) }}",
            False,
            "Unknown function FN.does_not_exist",
        ),
        ("", True, None),
    ],
)
async def test_validate_expression(
    monkeypatch: pytest.MonkeyPatch,
    expression: str,
    is_valid: bool,
    message: str | None,
) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "workflow:read")

    result = await _tool(mcp_server.validate_expression)(
        workspace_id=workspace_id, expression=expression
    )

    assert result.is_valid is is_valid
    if message is None:
        assert result.errors == []
    else:
        assert message in result.errors[0].message
        # The parser's list of every acceptable token is not passed on.
        assert "Expected one of" not in result.errors[0].message


@pytest.mark.anyio
async def test_validate_expression_requires_workflow_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="workflow:read"):
        await _tool(mcp_server.validate_expression)(
            workspace_id=workspace_id, expression="TRIGGER.id"
        )


@pytest.mark.anyio
async def test_agent_preset_version_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = _scoped_workspace(monkeypatch, "agent:read")
    created = datetime(2030, 1, 1, tzinfo=UTC)
    current_id, older_id = uuid.uuid4(), uuid.uuid4()
    preset = SimpleNamespace(id=uuid.uuid4(), current_version_id=current_id)
    versions = {
        current_id: SimpleNamespace(id=current_id, version=2, created_at=created),
        older_id: SimpleNamespace(id=older_id, version=1, created_at=created),
    }
    compared: list[Any] = []

    async def _get_preset_by_slug(slug):
        return preset if slug == "triage" else None

    async def _list_versions(preset_id, params):
        assert preset_id == preset.id
        return SimpleNamespace(
            items=list(versions.values()),
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    async def _get_active_version(*, preset_id, version_id):
        return versions.get(version_id)

    async def _build_version_read(version):
        return SimpleNamespace(
            id=version.id,
            version=version.version,
            created_at=version.created_at,
            model_dump=lambda **kwargs: {"instructions": "Triage alerts"},
        )

    async def _compare_versions(base, compare):
        compared.append((base.id, compare.id))
        return SimpleNamespace(model_dump=lambda **kwargs: {"total_changes": 1})

    _service(
        monkeypatch,
        "AgentPresetService",
        get_preset_by_slug=_get_preset_by_slug,
        list_versions=_list_versions,
        get_active_version=_get_active_version,
        build_version_read=_build_version_read,
        compare_versions=_compare_versions,
    )

    page = await _tool(mcp_server.list_agent_preset_versions)(
        workspace_id=workspace_id, preset_slug="triage"
    )
    assert [(item.version, item.is_current) for item in page.items] == [
        (2, True),
        (1, False),
    ]

    version = await _tool(mcp_server.get_agent_preset_version)(
        workspace_id=workspace_id,
        preset_slug="triage",
        version_id=current_id,
        compare_to=older_id,
    )
    assert version.config == {"instructions": "Triage alerts"}
    assert version.diff == {"total_changes": 1}
    # The diff reads from the older version to the one requested.
    assert compared == [(older_id, current_id)]

    with pytest.raises(ToolError, match="list_agent_preset_versions"):
        await _tool(mcp_server.get_agent_preset_version)(
            workspace_id=workspace_id, preset_slug="triage", version_id=uuid.uuid4()
        )
    with pytest.raises(ToolError, match="list_agent_presets"):
        await _tool(mcp_server.list_agent_preset_versions)(
            workspace_id=workspace_id, preset_slug="missing"
        )


@pytest.mark.anyio
async def test_skill_version_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from tracecat.agent.skill.schemas import (
        SkillFileEntry,
        SkillVersionRead,
        SkillVersionReadMinimal,
    )

    workspace_id = _scoped_workspace(monkeypatch, "agent:read")
    skill_id, version_id = uuid.uuid4(), uuid.uuid4()
    created = datetime(2030, 1, 1, tzinfo=UTC)
    summary: dict[str, Any] = {
        "id": version_id,
        "skill_id": skill_id,
        "workspace_id": workspace_id,
        "version": 3,
        "manifest_sha256": "a" * 64,
        "file_count": 1,
        "total_size_bytes": 12,
        "name": "triage",
        "description": None,
        "created_at": created,
        "updated_at": created,
    }

    async def _get_skill(requested_id):
        return SimpleNamespace(id=skill_id) if requested_id == skill_id else None

    async def _list_versions(*, skill_id, params):
        return SimpleNamespace(
            items=[SkillVersionReadMinimal(**summary)],
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    async def _get_version_read(*, skill_id, version_id):
        return SkillVersionRead(
            **summary,
            files=[
                SkillFileEntry(
                    path="SKILL.md",
                    blob_id=uuid.uuid4(),
                    sha256="b" * 64,
                    size_bytes=12,
                    content_type="text/markdown",
                )
            ],
        )

    _service(
        monkeypatch,
        "SkillService",
        get_skill=_get_skill,
        list_versions=_list_versions,
        get_version_read=_get_version_read,
    )

    page = await _tool(mcp_server.list_skill_versions)(
        workspace_id=workspace_id, skill_id=skill_id
    )
    assert _payload(page)["items"][0]["version"] == 3
    assert "workspace_id" not in _payload(page)["items"][0]

    version = await _tool(mcp_server.get_skill_version)(
        workspace_id=workspace_id, skill_id=skill_id, version_id=version_id
    )
    assert _payload(version)["files"] == [
        {
            "path": "SKILL.md",
            "sha256": "b" * 64,
            "size_bytes": 12,
            "content_type": "text/markdown",
        }
    ]

    with pytest.raises(ToolError, match="list_skills"):
        await _tool(mcp_server.list_skill_versions)(
            workspace_id=workspace_id, skill_id=uuid.uuid4()
        )
    # Reading a file hands out a download URL, so it needs the remote transport.
    with pytest.raises(ToolError, match="requires MCP context"):
        await _tool(mcp_server.get_skill_version)(
            workspace_id=workspace_id,
            skill_id=skill_id,
            version_id=version_id,
            path="SKILL.md",
        )


@pytest.mark.anyio
async def test_skill_tag_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from tracecat.exceptions import TracecatNotFoundError

    workspace_id = _scoped_workspace(monkeypatch, "agent:read", "agent:update")
    skill_id = uuid.uuid4()
    tag = SimpleNamespace(id=uuid.uuid4(), name="Phishing", ref="phishing", color=None)
    calls: list[Any] = []

    async def _get_tag(tag_id):
        calls.append(("get_tag", tag_id))
        return tag

    async def _get_tag_by_ref(ref):
        if ref != tag.ref:
            raise TracecatNotFoundError("Skill tag not found")
        return tag

    async def _add_skill_tag(requested_skill, tag_id):
        calls.append(("add", requested_skill, tag_id))

    async def _get_skill_tag(requested_skill, tag_id):
        return ("link", requested_skill, tag_id)

    async def _remove_skill_tag(link):
        calls.append(("remove", link))

    async def _create_tag(params):
        calls.append(("create", params.name, params.color))
        return tag

    async def _list_tags_paginated(params):
        return SimpleNamespace(
            items=[tag],
            next_cursor=None,
            prev_cursor=None,
            has_more=False,
            has_previous=False,
        )

    _service(
        monkeypatch,
        "SkillTagsService",
        get_tag=_get_tag,
        get_tag_by_ref=_get_tag_by_ref,
        add_skill_tag=_add_skill_tag,
        get_skill_tag=_get_skill_tag,
        remove_skill_tag=_remove_skill_tag,
        create_tag=_create_tag,
        list_tags_paginated=_list_tags_paginated,
    )

    page = await _tool(mcp_server.list_skill_tags)(workspace_id=workspace_id)
    assert [item.ref for item in page.items] == ["phishing"]
    created = await _tool(mcp_server.create_skill_tag)(
        workspace_id=workspace_id, name="Phishing", color="#ff0000"
    )
    assert created.id == tag.id

    added = await _tool(mcp_server.add_skill_tag)(
        workspace_id=workspace_id, skill_id=skill_id, tag="phishing"
    )
    assert added.ref == "phishing"
    await _tool(mcp_server.add_skill_tag)(
        workspace_id=workspace_id, skill_id=skill_id, tag=str(tag.id)
    )
    removed = await _tool(mcp_server.remove_skill_tag)(
        workspace_id=workspace_id, skill_id=skill_id, tag="phishing"
    )
    assert "phishing" in removed.message
    assert calls == [
        ("create", "Phishing", "#ff0000"),
        ("add", skill_id, tag.id),
        ("get_tag", tag.id),
        ("add", skill_id, tag.id),
        ("remove", ("link", skill_id, tag.id)),
    ]

    with pytest.raises(ToolError, match="Skill tag not found"):
        await _tool(mcp_server.add_skill_tag)(
            workspace_id=workspace_id, skill_id=skill_id, tag="unknown"
        )

    # Without `agent:update`, a known and an unknown ref fail the same way.
    _scoped_workspace(monkeypatch, "agent:read")
    for tool in (mcp_server.add_skill_tag, mcp_server.remove_skill_tag):
        for ref in ("phishing", "unknown"):
            with pytest.raises(ToolError, match="agent:update"):
                await _tool(tool)(workspace_id=workspace_id, skill_id=skill_id, tag=ref)


@pytest.mark.anyio
async def test_slack_udf_channel_bot_auth_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    expected = mcp_server.SlackChannelBotUdfAuthRead(
        bot_id=bot_id,
        is_active=True,
        agent_name="SOC Agent",
    )

    get_mock = AsyncMock(return_value=expected)
    set_mock = AsyncMock(return_value=expected)
    entitlement_mock = AsyncMock(return_value=None)
    fake_session = AsyncMock()

    @asynccontextmanager
    async def _fake_session_cm() -> AsyncIterator[Any]:
        yield fake_session

    monkeypatch.setattr(
        mcp_server, "get_async_session_context_manager", _fake_session_cm
    )
    monkeypatch.setattr(mcp_server, "get_slack_udf_bot_auth", get_mock)
    monkeypatch.setattr(mcp_server, "set_slack_udf_bot_auth", set_mock)
    monkeypatch.setattr(mcp_server, "check_entitlement", entitlement_mock)

    # Missing scope fails before calling service or entitlement checks.
    _scoped_workspace(monkeypatch)
    with pytest.raises(ToolError, match="Missing required scope"):
        await _tool(mcp_server.get_slack_udf_channel_bot_auth)(
            workspace_id=workspace_id
        )
    get_mock.assert_not_awaited()

    _scoped_workspace(monkeypatch, "secret:read", "agent:read")
    with pytest.raises(ToolError, match="Missing required scope"):
        await _tool(mcp_server.set_slack_udf_channel_bot_auth)(
            workspace_id=workspace_id, bot_id=bot_id
        )
    set_mock.assert_not_awaited()
    entitlement_mock.assert_not_awaited()

    # Read succeeds with secret:read.
    read_result = await _tool(mcp_server.get_slack_udf_channel_bot_auth)(
        workspace_id=workspace_id
    )
    assert read_result.bot_id == bot_id
    assert read_result.is_active is True
    get_mock.assert_awaited_once()

    # Write succeeds with agent:update + secret:update.
    _scoped_workspace(monkeypatch, "agent:update", "secret:update")
    write_result = await _tool(mcp_server.set_slack_udf_channel_bot_auth)(
        workspace_id=workspace_id, bot_id=bot_id
    )
    assert write_result.bot_id == bot_id
    entitlement_mock.assert_awaited_once()
    set_mock.assert_awaited_once()


_TOOLS_LIST_BUDGET_CHARS = 400_000
_TOOL_BUDGET_CHARS = 12_000
_TOOL_FUNCTION_SPEC_BUDGET_BYTES = 8_000

_ESSENTIAL_DISCOVERY_TOOLS = frozenset(
    {
        "list_workspaces",
        "list_workflows",
        "list_tables",
        "get_table",
        "search_table_rows",
        "lookup_table_rows",
        "insert_table_rows",
        "update_table_rows",
        "search_cases",
    }
)


@pytest.mark.anyio
async def test_every_tool_is_annotated_and_tools_list_stays_within_budget() -> None:
    """Clients load the whole `tools/list` payload into context on connect."""
    total = 0
    for tool in await mcp_server.mcp.list_tools():
        mcp_tool = tool.to_mcp_tool()
        assert mcp_tool.annotations is not None, f"{tool.name} has no annotations"
        size = (
            len(mcp_tool.description or "")
            + len(orjson.dumps(mcp_tool.input_schema))
            + len(orjson.dumps(mcp_tool.output_schema or {}))
        )
        assert size <= _TOOL_BUDGET_CHARS, f"{tool.name} is {size} characters"
        total += size

    assert total <= _TOOLS_LIST_BUDGET_CHARS, f"tools/list is {total} characters"


@pytest.mark.anyio
async def test_tools_list_is_unpaginated_and_exposes_essential_discovery_tools() -> (
    None
):
    """Ensure `tools/list` returns the full unpaginated catalog with lean tool specs."""
    assert mcp_server.mcp._list_page_size is None

    tools = await mcp_server.mcp.list_tools()
    tool_names = {tool.name for tool in tools}
    missing = _ESSENTIAL_DISCOVERY_TOOLS - tool_names
    assert not missing, f"Missing essential discovery tools: {sorted(missing)}"

    for tool in tools:
        mcp_tool = tool.to_mcp_tool()
        spec_bytes = len(
            orjson.dumps(
                {
                    "name": mcp_tool.name,
                    "description": mcp_tool.description or "",
                    "strict": False,
                    "parameters": mcp_tool.input_schema,
                }
            )
        )
        assert spec_bytes <= _TOOL_FUNCTION_SPEC_BUDGET_BYTES, (
            f"{mcp_tool.name} serialized function spec is {spec_bytes} bytes "
            f"(limit {_TOOL_FUNCTION_SPEC_BUDGET_BYTES})"
        )


@pytest.fixture
def provider_key_tools(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, svc_workspace: Any
) -> Role:
    """Route provider key tools to the test session with an org-wide role."""
    from cryptography.fernet import Fernet

    from tracecat.agent.provider_key import service as provider_key_service

    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=svc_workspace.organization_id,
        service_id="tracecat-api",
        scopes=frozenset({"agent:read", "agent:update"}),
    )

    async def _resolve_org(org_id: uuid.UUID | None = None) -> Role:
        return role

    async def _check_provider_key(*_args: Any) -> None:
        return None

    monkeypatch.setattr(
        tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    monkeypatch.setattr(provider_key_service, "check_provider_key", _check_provider_key)
    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve_org)
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: _AsyncContext(session),
    )
    return role


async def _create_provider_key(session: AsyncSession, role: Role, name: str) -> Any:
    """Create a key through the service, since MCP never accepts key values."""
    from pydantic import SecretStr

    from tracecat.agent.provider_key.schemas import AgentProviderKeyCreate
    from tracecat.agent.provider_key.service import AgentProviderKeyService

    return await AgentProviderKeyService(session, role=role).create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name=name,
            credentials={"OPENAI_API_KEY": SecretStr("sk-plaintext")},
        )
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_provider_key_tools_round_trip_without_values(
    provider_key_tools: Role, session: AsyncSession, svc_workspace: Any
) -> None:
    from tracecat.db.models import AgentPreset

    # A failed bind rolls back and expires loaded rows, so keep plain IDs.
    workspace_id = svc_workspace.id
    preset = AgentPreset(
        workspace_id=workspace_id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="gpt-5",
        model_provider="openai",
    )
    session.add(preset)
    await session.commit()
    preset_id = preset.id
    created = await _create_provider_key(session, provider_key_tools, "SOC budget")
    renamed = await _tool(mcp_server.rename_agent_provider_key)(
        key_id=created.id, name="SOC primary"
    )
    keys = await _tool(mcp_server.list_agent_provider_keys)(provider="openai")
    binding = await _tool(mcp_server.create_agent_provider_key_binding)(
        key_id=created.id, workspace_id=workspace_id
    )
    preset_binding = await _tool(mcp_server.create_agent_provider_key_binding)(
        key_id=created.id, workspace_id=workspace_id, preset_id=preset_id
    )
    bindings = await _tool(mcp_server.list_agent_provider_key_bindings)(
        key_id=created.id
    )
    with pytest.raises(ToolError, match="already has a openai binding"):
        await _tool(mcp_server.create_agent_provider_key_binding)(
            key_id=created.id, workspace_id=workspace_id
        )
    deleted = await _tool(mcp_server.delete_agent_provider_key_binding)(
        binding_id=binding.id
    )
    await _tool(mcp_server.delete_agent_provider_key_binding)(
        binding_id=preset_binding.id
    )
    remaining = await _tool(mcp_server.list_agent_provider_key_bindings)()

    assert (renamed.id, renamed.name) == (created.id, "SOC primary")
    assert [key.name for key in keys.items] == ["SOC primary"]
    assert [key.credential_keys for key in keys.items] == [["OPENAI_API_KEY"]]
    assert "sk-" not in keys.model_dump_json() + renamed.model_dump_json()
    assert (preset_binding.preset_id, preset_binding.workspace_id) == (
        preset_id,
        workspace_id,
    )
    assert {b.id for b in bindings.items} == {binding.id, preset_binding.id}
    assert deleted.message == f"Provider key binding {binding.id} deleted"
    assert remaining.items == []


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_workload_identity_key_tool_creates_a_key_without_a_secret(
    provider_key_tools: Role, svc_workspace: Any
) -> None:
    created = await _tool(mcp_server.create_workload_identity_agent_provider_key)(
        provider="openai",
        name="Federated",
        settings={
            "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
            "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
        },
    )
    openrouter = await _tool(mcp_server.create_workload_identity_agent_provider_key)(
        provider="openrouter",
        name="Federated",
        settings={
            "OPENROUTER_FEDERATION_POLICY_ID": "4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b"
        },
    )
    with pytest.raises(ToolError, match="does not support workload identity"):
        await _tool(mcp_server.create_workload_identity_agent_provider_key)(
            provider="gemini", name="Nope", settings={"GEMINI_API_KEY": "x"}
        )
    # A secret passed as a setting is rejected, never stored.
    with pytest.raises(ToolError, match="auth_method='api_key'"):
        await _tool(mcp_server.create_workload_identity_agent_provider_key)(
            provider="openai", name="Secret", settings={"OPENAI_API_KEY": "sk-x"}
        )
    with pytest.raises(ToolError, match="name"):
        await _tool(mcp_server.create_workload_identity_agent_provider_key)(
            provider="openai", name="", settings={"OPENAI_SERVICE_ACCOUNT_ID": "sa"}
        )

    assert created.auth_method == "workload_identity"
    assert created.credential_keys == [
        "OPENAI_IDENTITY_PROVIDER_ID",
        "OPENAI_SERVICE_ACCOUNT_ID",
    ]
    assert created.workload_identity is not None
    assert created.workload_identity.subject == (
        f"organization:{svc_workspace.organization_id}"
    )
    assert openrouter.credential_keys == ["OPENROUTER_FEDERATION_POLICY_ID"]
    assert openrouter.workload_identity is not None
    assert openrouter.workload_identity.audience == "https://openrouter.ai"


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_workload_identity_key_tool_updates_settings_in_place(
    provider_key_tools: Role, session: AsyncSession, svc_workspace: Any
) -> None:
    from tracecat.agent.provider_key.service import decrypt_provider_key_values
    from tracecat.db.models import AgentProviderKey

    workspace_id = svc_workspace.id
    update = _tool(mcp_server.update_workload_identity_agent_provider_key)
    created = await _tool(mcp_server.create_workload_identity_agent_provider_key)(
        provider="openai",
        name="Federated",
        settings={
            "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
            "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
        },
    )
    binding = await _tool(mcp_server.create_agent_provider_key_binding)(
        key_id=created.id, workspace_id=workspace_id
    )

    # A blank value keeps the stored identity provider.
    updated = await update(
        key_id=created.id,
        settings={
            "OPENAI_IDENTITY_PROVIDER_ID": "",
            "OPENAI_SERVICE_ACCOUNT_ID": "sa_2",
        },
    )
    with pytest.raises(ToolError, match="auth_method='api_key'"):
        await update(key_id=created.id, settings={"OPENAI_API_KEY": "sk-x"})
    api_key = await _create_provider_key(session, provider_key_tools, "Static")
    with pytest.raises(ToolError, match="is api_key, not workload_identity"):
        await update(key_id=api_key.id, settings={"OPENAI_SERVICE_ACCOUNT_ID": "sa_3"})
    bindings = await _tool(mcp_server.list_agent_provider_key_bindings)(
        key_id=created.id
    )
    stored = await session.get(AgentProviderKey, created.id, populate_existing=True)
    keys = await _tool(mcp_server.list_agent_provider_keys)(provider="openai")

    assert (updated.id, updated.auth_method) == (created.id, "workload_identity")
    assert [b.id for b in bindings.items] == [binding.id]
    assert stored is not None
    assert decrypt_provider_key_values(stored) == {
        "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_2",
    }
    assert {key.name: key.auth_method for key in keys.items} == {
        "Federated": "workload_identity",
        "Static": "api_key",
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_rename_tool_succeeds_on_an_undecryptable_key(
    provider_key_tools: Role, session: AsyncSession
) -> None:
    import sqlalchemy as sa
    from cryptography.fernet import Fernet
    from pydantic import SecretStr

    from tracecat.db.models import AgentProviderKey
    from tracecat.secrets.encryption import encrypt_keyvalues
    from tracecat.secrets.schemas import SecretKeyValue

    created = await _create_provider_key(session, provider_key_tools, "SOC budget")
    await session.execute(
        sa.update(AgentProviderKey)
        .where(AgentProviderKey.id == created.id)
        .values(
            encrypted_keys=encrypt_keyvalues(
                [SecretKeyValue(key="OPENAI_API_KEY", value=SecretStr("sk-lost"))],
                key=Fernet.generate_key().decode(),
            )
        )
    )
    await session.commit()

    renamed = await _tool(mcp_server.rename_agent_provider_key)(
        key_id=created.id, name="SOC primary"
    )

    assert (renamed.name, renamed.credential_keys) == ("SOC primary", [])
    assert renamed.is_corrupted


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "create_agent_provider_key_binding",
            {"key_id": uuid.uuid4(), "workspace_id": uuid.uuid4()},
        ),
        (
            "create_agent_provider_key_binding",
            {
                "key_id": uuid.uuid4(),
                "workspace_id": uuid.uuid4(),
                "preset_id": uuid.uuid4(),
            },
        ),
        ("delete_agent_provider_key_binding", {"binding_id": uuid.uuid4()}),
        ("rename_agent_provider_key", {"key_id": uuid.uuid4(), "name": "denied"}),
        (
            "create_workload_identity_agent_provider_key",
            {
                "provider": "openai",
                "name": "denied",
                "settings": {
                    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
                    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
                },
            },
        ),
        (
            "update_workload_identity_agent_provider_key",
            {
                "key_id": uuid.uuid4(),
                "settings": {"OPENAI_SERVICE_ACCOUNT_ID": "sa_1"},
            },
        ),
        (
            "create_agent_provider_key_binding",
            {"provider": "openai", "workspace_id": uuid.uuid4()},
        ),
    ],
    ids=[
        "bind-workspace",
        "bind-preset",
        "unbind",
        "rename",
        "create-workload-identity",
        "update-workload-identity",
        "block-default",
    ],
)
async def test_provider_key_writes_require_org_level_agent_update(
    monkeypatch: pytest.MonkeyPatch,
    provider_key_tools: Role,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    read_only = provider_key_tools.model_copy(
        update={"scopes": frozenset({"agent:read"})}
    )
    monkeypatch.setattr(
        mcp_server, "_resolve_org_role", AsyncMock(return_value=read_only)
    )

    with pytest.raises(ToolError, match="agent:update"):
        await _tool(mcp_server.__dict__[tool_name])(**arguments)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_binding_tool_without_a_key_blocks_the_default_credentials(
    provider_key_tools: Role, session: AsyncSession, svc_workspace: Any
) -> None:
    workspace_id = svc_workspace.id
    create = _tool(mcp_server.create_agent_provider_key_binding)

    blocked = await create(provider="openai", workspace_id=workspace_id)
    with pytest.raises(ToolError, match="already has a openai binding"):
        await create(provider="openai", workspace_id=workspace_id)
    with pytest.raises(ToolError, match="Give a key to bind, or a provider"):
        await create(workspace_id=workspace_id)
    listed = await _tool(mcp_server.list_agent_provider_key_bindings)(
        workspace_id=workspace_id
    )
    await _tool(mcp_server.delete_agent_provider_key_binding)(binding_id=blocked.id)
    key = await _create_provider_key(session, provider_key_tools, "SOC budget")
    bound = await create(key_id=key.id, workspace_id=workspace_id)

    assert (blocked.key_id, blocked.provider, blocked.preset_id) == (
        None,
        "openai",
        None,
    )
    assert [binding.id for binding in listed.items] == [blocked.id]
    assert bound.key_id == key.id


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_provider_key_write_tools_commit(
    provider_key_tools: Role,
    session: AsyncSession,
    svc_workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each tool call gets its own session, which rolls back unless the tool commits."""
    from tracecat.db.models import AgentProviderKey, AgentProviderKeyBinding

    key = await _create_provider_key(session, provider_key_tools, "SOC budget")
    key_id, workspace_id = key.id, svc_workspace.id
    monkeypatch.setattr(
        mcp_server,
        "get_async_session_context_manager",
        lambda: AsyncSession(
            bind=session.bind,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        ),
    )

    await _tool(mcp_server.rename_agent_provider_key)(key_id=key_id, name="SOC")
    blocked = await _tool(mcp_server.create_agent_provider_key_binding)(
        provider="anthropic", workspace_id=workspace_id
    )
    kept = await _tool(mcp_server.create_agent_provider_key_binding)(
        key_id=key_id, workspace_id=workspace_id
    )
    await _tool(mcp_server.delete_agent_provider_key_binding)(binding_id=blocked.id)

    session.expire_all()
    renamed = await session.get(AgentProviderKey, key_id)
    bindings = (
        await session.scalars(
            select(AgentProviderKeyBinding.id).where(
                AgentProviderKeyBinding.workspace_id == workspace_id
            )
        )
    ).all()
    assert renamed is not None and renamed.name == "SOC"
    assert bindings == [kept.id]


def _schema_property_names(schema: Any) -> set[str]:
    """Collect every property name in a JSON schema, including nested definitions."""
    if isinstance(schema, list):
        return set().union(*(_schema_property_names(item) for item in schema))
    if not isinstance(schema, dict):
        return set()
    names = set(schema.get("properties", {}))
    return names.union(*(_schema_property_names(value) for value in schema.values()))


@pytest.mark.anyio
async def test_provider_key_tools_never_accept_key_values() -> None:
    tools = [
        tool
        for tool in await mcp_server.mcp.list_tools()
        if "provider_key" in tool.name
    ]

    assert {tool.name for tool in tools} == {
        "list_agent_provider_keys",
        "rename_agent_provider_key",
        "create_workload_identity_agent_provider_key",
        "update_workload_identity_agent_provider_key",
        "list_agent_provider_key_bindings",
        "create_agent_provider_key_binding",
        "delete_agent_provider_key_binding",
    }
    for tool in tools:
        names = {name.lower() for name in _schema_property_names(tool.parameters)}
        assert not {
            name
            for name in names
            if any(
                part in name for part in ("credential", "value", "secret", "api_key")
            )
        }, tool.name


@pytest.mark.anyio
async def test_provider_key_tools_carry_their_annotations() -> None:
    tools = {
        tool.name: tool.to_mcp_tool() for tool in await mcp_server.mcp.list_tools()
    }
    expected = {
        "list_agent_provider_keys": mcp_server._READ_ONLY,
        "rename_agent_provider_key": mcp_server._IDEMPOTENT,
        "create_workload_identity_agent_provider_key": mcp_server._ADDITIVE,
        "update_workload_identity_agent_provider_key": mcp_server._IDEMPOTENT,
        "list_agent_provider_key_bindings": mcp_server._READ_ONLY,
        "create_agent_provider_key_binding": mcp_server._ADDITIVE,
        "delete_agent_provider_key_binding": mcp_server._DESTRUCTIVE,
    }
    for name, preset in expected.items():
        assert tools[name].annotations == preset, name
        assert "Args:" not in (tools[name].description or ""), name


@pytest.mark.anyio
async def test_get_agent_usage_routes_by_scope_and_flattens_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from decimal import Decimal

    from tracecat.agent.usage.schemas import (
        AgentUsageModelBreakdown,
        AgentUsageTotals,
        SessionAgentUsageRead,
    )

    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    role = SimpleNamespace(workspace_id=workspace_id, scopes=frozenset({"agent:read"}))
    own = AgentUsageTotals(input_tokens=10, output_tokens=5, cost_usd=Decimal("0.25"))
    sub = AgentUsageTotals(input_tokens=4, output_tokens=1, cost_usd=Decimal("0.05"))

    class _Reporting:
        async def get_session_usage(
            self, ws_id: uuid.UUID, sess_id: uuid.UUID
        ) -> SessionAgentUsageRead:
            assert (ws_id, sess_id) == (workspace_id, session_id)
            return SessionAgentUsageRead(
                session_id=sess_id,
                workspace_id=ws_id,
                observed_at=datetime.now(UTC),
                totals=own + sub,
                own_totals=own,
                subagent_totals=sub,
                by_model=[
                    AgentUsageModelBreakdown(
                        model_provider="openai",
                        model_name="gpt-5",
                        catalog_id=catalog_id,
                        totals=own + sub,
                    )
                ],
            )

    @asynccontextmanager
    async def _with_session(*, role: Any):
        yield _Reporting()

    async def _resolve(_workspace_id: Any) -> tuple[uuid.UUID, Any]:
        return workspace_id, role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve)
    monkeypatch.setattr(
        mcp_server.AgentUsageReportingService, "with_session", _with_session
    )
    get_usage = _tool(mcp_server.get_agent_usage)

    with pytest.raises(ToolError, match="workspace_id is required"):
        await get_usage(scope="workspace")
    with pytest.raises(ToolError, match="session_id is required"):
        await get_usage(scope="session", workspace_id=workspace_id)

    usage = await get_usage(
        scope="session", workspace_id=workspace_id, session_id=session_id
    )
    assert usage.totals.total_tokens == 20
    assert usage.totals.cost_usd == pytest.approx(0.30)
    assert [
        (row.group, row.id, row.name, row.total_tokens) for row in usage.breakdown
    ] == [
        ("own", session_id, None, 15),
        ("subagents", None, None, 5),
        ("model", catalog_id, "openai/gpt-5", 20),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "workspace", "scopes", "missing"),
    [
        (
            "get_agent_usage",
            {"scope": "organization"},
            False,
            VIEWER_SCOPES,
            "org:settings:read",
        ),
        ("get_agent_usage", {"scope": "workspace"}, True, frozenset(), "agent:read"),
        (
            "get_agent_usage",
            {"scope": "session", "session_id": str(uuid.uuid4())},
            True,
            frozenset(),
            "agent:read",
        ),
    ],
)
async def test_agent_usage_tool_checks_scopes_before_the_service(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
    workspace: bool,
    scopes: frozenset[str],
    missing: str,
) -> None:
    workspace_id = uuid.uuid4()
    role = SimpleNamespace(
        workspace_id=workspace_id if workspace else None,
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )
    entered: list[str] = []

    def _with_session(*, role: Any) -> Any:
        entered.append(tool_name)
        raise AssertionError("service ran before the scope check")

    async def _resolve_ws(_workspace_id: Any) -> tuple[uuid.UUID, Any]:
        return workspace_id, role

    async def _resolve_org(_org_id: Any = None) -> Any:
        return role

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _resolve_ws)
    monkeypatch.setattr(mcp_server, "_resolve_org_role", _resolve_org)
    monkeypatch.setattr(
        mcp_server.AgentUsageReportingService, "with_session", _with_session
    )
    if workspace:
        arguments = {**arguments, "workspace_id": str(workspace_id)}

    with pytest.raises(ToolError, match=f"Missing required scope.*{missing}"):
        await _tool(getattr(mcp_server, tool_name))(**arguments)
    assert entered == []


@pytest.mark.anyio
async def test_agent_usage_tool_carries_its_annotations() -> None:
    tools = {
        tool.name: tool.to_mcp_tool() for tool in await mcp_server.mcp.list_tools()
    }
    tool = tools["get_agent_usage"]
    assert tool.annotations == mcp_server._READ_ONLY
    # Parameter help lives in the input schema, not in the description.
    assert "Args:" not in (tool.description or "")
    assert all(
        prop.get("description") for prop in tool.input_schema["properties"].values()
    )
