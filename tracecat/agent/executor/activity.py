"""Temporal activities for agent runtime execution."""

from __future__ import annotations

import asyncio
import errno
import functools
import shutil
import tempfile
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, cast

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import AliasChoices, BaseModel, Field
from temporalio import activity
from tracecat_ee.workspace_chat.policy import (
    is_workspace_chat_entitled,
)

from tracecat import config as app_config
from tracecat.admission import gate
from tracecat.admission.gate import (
    Lease,
    NotAdmittedError,
    activity_lease_deadline,
    activity_lease_id,
)
from tracecat.admission.live import holding
from tracecat.admission.types import ConcurrencyResource, NotAdmitted
from tracecat.agent.artifacts.working_set import ArtifactWorkingSetInput
from tracecat.agent.backends.access import can_use_backend
from tracecat.agent.backends.base import AgentBackend
from tracecat.agent.backends.registry import DEFAULT_AGENT_BACKEND, get_agent_backends
from tracecat.agent.cancellation import (
    TURN_CANCEL_POLL_INTERVAL_SECONDS,
    read_turn_cancel_signal,
)
from tracecat.agent.catalog.model_lookup import (
    load_selected_model_facts,
    log_context_window_warnings,
)
from tracecat.agent.catalog.reasoning import resolve_reasoning_effort
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.config import (
    TRACECAT__AGENT_SANDBOX_MEMORY_MB,
    TRACECAT__EXECUTOR_BACKEND,
)
from tracecat.agent.common.exceptions import (
    AgentModelUnpricedError,
    AgentSandboxExecutionError,
    AgentSandboxValidationError,
)
from tracecat.agent.common.fs import force_rmtree
from tracecat.agent.common.protocol import RuntimeInitPayload
from tracecat.agent.common.stream_types import HarnessType, ToolCallContent
from tracecat.agent.common.types import (
    MCPServerConfig,
    MCPToolDefinition,
    SandboxAgentConfig,
    SandboxSubagentConfig,
    is_stdio_mcp_server,
    requires_sandbox_internet_access,
)
from tracecat.agent.diagnostics import LLMErrorDiagnostics
from tracecat.agent.error_policy import (
    agent_executor_protocol_failed,
    agent_executor_timed_out,
    agent_llm_model_unpriced,
    agent_provider_credentials_missing,
    agent_runtime_failure,
    invalid_agent_configuration,
)
from tracecat.agent.executor.loopback import (
    LoopbackHandler,
    LoopbackInput,
    LoopbackResult,
)
from tracecat.agent.filesystem import hydrate_agent_work_dir, persist_agent_work_dir
from tracecat.agent.llm_routing import get_agent_target_model_name
from tracecat.agent.mcp.internal_tools import (
    INTERNAL_TOOL_HANDLERS,
    INTERNAL_TOOL_PREFIX,
    PEER_INTERNAL_TOOL_NAMES,
)
from tracecat.agent.mcp.stdio_probe_types import (
    StdioMCPProbeInput,
    StdioMCPProbeResult,
    sanitize_stdio_probe_error,
)
from tracecat.agent.mcp.stdio_runner import StdioMCPServer
from tracecat.agent.metrics import (
    TurnOutcome,
    TurnTokens,
    backend_label,
    record_turn,
    record_usage_record_failure,
)
from tracecat.agent.otel_config import (
    AgentOtelConfig,
    ResolvedAgentOtelConfig,
    resolve_agent_otel_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.runtime.claude_code.broker import (
    ClaudeRuntimeBroker,
    ClaudeTurnRequest,
    ConcurrentSessionTurnError,
)
from tracecat.agent.runtime.claude_code.reasoning import claude_code_reasoning_levels
from tracecat.agent.runtime.session_paths import build_agent_sandbox_path_mapping
from tracecat.agent.runtime_services import (
    get_claude_runtime_broker,
    get_otel_delivery_pool,
)
from tracecat.agent.sandbox.llm_proxy import (
    LLM_SOCKET_NAME,
    LLMProxyError,
    LLMRoutingPlan,
    LLMSocketProxy,
    build_llm_routing_plan,
)
from tracecat.agent.sandbox.llm_routing import materialize_routing_plan
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.sandbox.otel_relay import (
    OTEL_SOCKET_NAME,
    OtelRoutingPlan,
    OtelSocketReceiver,
    PlatformTraceParent,
)
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.skill.builtin import PLATFORM_SKILL_PLUGIN_DIR
from tracecat.agent.skill.builtin.staging import (
    cached_platform_skill_plugin,
    stage_platform_skill_plugin,
)
from tracecat.agent.skill.service import SkillService
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.agent.tokens import verify_llm_token
from tracecat.agent.types import AgentConfig, clamp_agent_timeout_seconds
from tracecat.agent.usage.budget import RunBudget, budgeted_agents
from tracecat.agent.usage.budget_service import load_run_budget
from tracecat.agent.usage.types import BudgetScopes
from tracecat.auth.types import Role
from tracecat.chat.schemas import ChatMessage
from tracecat.concurrency import (
    gather_or_cancel,
    get_blocking_io_executor,
    run_blocking_rejoin_on_cancel,
)
from tracecat.config import (
    TRACECAT__AGENT_SKILL_CACHE_DIR,
    TRACECAT__AGENT_SKILL_CACHE_MAX_CONCURRENT_DOWNLOADS,
)
from tracecat.db.engine import SupportsExecute
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    TracecatException,
)
from tracecat.feature_flags import FeatureFlag, is_feature_enabled
from tracecat.identifiers import OrganizationID
from tracecat.integrations.mcp_validation import MCPSecretResolutionError
from tracecat.integrations.service import IntegrationService
from tracecat.logger import logger
from tracecat.observability.otel import (
    platform_otel_collector_env,
    platform_span,
    set_current_span_attributes,
)
from tracecat.observability.sentry import capture_activity_failure
from tracecat.observability.types import PlatformErrorCapture
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import RuntimeErrorClassification, RuntimeErrorKind
from tracecat.settings.service import SettingsService
from tracecat.storage import blob

from .schemas import (
    ApprovedToolCall,
    DeniedToolCall,
    ToolExecutionResult,
)

if TYPE_CHECKING:
    from tracecat.db.models import SkillBlob


BROKER_TASK_CANCEL_TIMEOUT_SECONDS = 5.0
GRACEFUL_CANCEL_TIMEOUT_SECONDS = 30.0

# Turns on the sandbox runtime's native trace exporter for platform tracing.
_PLATFORM_TELEMETRY_ENV = {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
    "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
}

# Silences every tenant-facing signal when the tenant has no OTel config of
# their own, so platform tracing alone never emits their prompts or tool I/O.
_PLATFORM_ONLY_TELEMETRY_ENV = {
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_LOGS_EXPORTER": "none",
    "OTEL_LOG_USER_PROMPTS": "0",
    "OTEL_LOG_TOOL_DETAILS": "0",
    "OTEL_LOG_TOOL_CONTENT": "0",
}


class AgentRuntimeOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    APPROVAL = "approval"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class AgentOtelInputs:
    """Org-saved Agent OTel config plus its decrypted exporter headers."""

    config: AgentOtelConfig | None
    headers: dict[str, str] | None


async def load_org_agent_otel_inputs(*, role: Role) -> AgentOtelInputs:
    """Load the org's saved Agent OTel config and decrypted headers.

    Both fields are ``None`` when the org has no settings rows yet so the
    resolver can fall back to its defaults.
    """
    async with SettingsService.with_session(role=role) as service:
        settings = await service.list_org_settings(
            keys={"agent_otel_config", "agent_otel_headers"}
        )
        values, _ = service.get_values_with_decryption_fallback(settings)

    raw_config = values.get("agent_otel_config")
    config_value: AgentOtelConfig | None = None
    if isinstance(raw_config, dict):
        config_value = AgentOtelConfig.model_validate(raw_config)

    raw_headers = values.get("agent_otel_headers")
    headers_value: dict[str, str] | None = None
    if isinstance(raw_headers, dict):
        headers_value = {str(k): str(v) for k, v in raw_headers.items()}

    return AgentOtelInputs(config=config_value, headers=headers_value)


class AgentExecutorInput(BaseModel):
    """Input for the agent executor activity."""

    # ``extra="ignore"`` keeps Temporal activity replay working after the
    # legacy ``use_workspace_credentials`` field was removed: activity input
    # stored in history still carries the old key and pydantic will silently
    # drop it instead of raising.
    model_config = {"arbitrary_types_allowed": True, "extra": "ignore"}

    session_id: uuid.UUID
    workspace_id: uuid.UUID
    # Per-turn stream id (Redis key suffix). Pinned at workflow start so the
    # producer writes to the same per-turn key the reader joins. None for legacy
    # executions that predate per-turn keys (falls back to the per-session key).
    active_stream_id: uuid.UUID | None = None
    # Workflow run id for this turn. Pinned so the producer tags persisted
    # history rows, letting mid-turn loads hide the active run's partial rows.
    curr_run_id: uuid.UUID | None = None
    user_prompt: str
    # Where the prompt entered the session, recorded on its history row.
    origin: UserMessageOrigin | None = None
    # The prompt's author when it is not the role's user: a linked channel sender.
    author_id: uuid.UUID | None = None
    # The agent session that sent the prompt, for a peer agent's message.
    from_session_id: uuid.UUID | None = None
    config: AgentConfig
    # Role for context
    role: Role
    # Authentication tokens (minted by workflow before calling activity)
    mcp_auth_token: str
    llm_gateway_auth_token: str = Field(
        validation_alias=AliasChoices("llm_gateway_auth_token", "litellm_auth_token"),
    )
    agent_otel_auth_token: str | None = None
    # Maximum continuous execution time, clamped to the deployment ceiling
    # at resolution; None inherits the default.
    timeout_seconds: int | None = None
    # Resolved tool definitions
    allowed_actions: dict[str, MCPToolDefinition] | None = None
    # Fully resolved subagent definitions, each with scoped tools/tokens/routes.
    subagents: list[SandboxSubagentConfig] = Field(default_factory=list)
    # Session resume data from previous runs
    sdk_session_id: str | None = None
    # Legacy replay compatibility only. New executions hydrate this inside
    # run_agent_activity instead of passing it over Temporal boundaries.
    sdk_session_data: str | None = Field(default=None, deprecated=True)
    # True when resuming after an approval decision.
    is_approval_continuation: bool = False
    # True when forking from parent session (SDK should use fork_session=True)
    is_fork: bool = False
    # When the user sent this turn, or resumed it after approvals, and the
    # session's surface. Turn metrics only; None on legacy inputs skips them.
    turn_started_at: datetime | None = None
    entity_type: AgentSessionEntity | None = None


class AgentExecutorResult(BaseModel):
    """Result from the agent executor activity."""

    success: bool
    error: str | None = None
    # Typed terminal attribution produced by the trusted executor boundary.
    # None keeps activity results recorded before this field replayable.
    classification: RuntimeErrorClassification | None = None
    diagnostic: LLMErrorDiagnostics | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sentry_capture: PlatformErrorCapture | None = Field(default=None)
    # None means a legacy activity result did not carry this field. The
    # workflow treats unknown failed results as already terminal-emitted so old
    # histories keep their original command shape.
    terminal_stream_error_emitted: bool | None = None
    approval_requested: bool = False
    approval_items: list[ToolCallContent] | None = None
    # Legacy replay compatibility only. New executions load terminal message
    # history in the durable workflow after the final executor turn completes.
    messages: list[ChatMessage] | None = None
    output: Any = Field(
        default=None,
        validation_alias=AliasChoices("output", "structured_output", "result_output"),
        serialization_alias="output",
    )
    result_usage: dict[str, Any] | None = None
    result_num_turns: int | None = None
    cancelled: bool = False
    cancelled_reason: str | None = None
    # Tool calls the interrupt aborted mid-flight (errored after cancellation
    # or never resolved). None on legacy results that predate this field.
    interrupted_tool_call_ids: list[str] | None = None
    # Worker-local timing for turn metrics; never sent over Temporal.
    first_token_at: datetime | None = Field(default=None, exclude=True)


def _record_failure(
    result: AgentExecutorResult,
    message: str | None,
    classification: RuntimeErrorClassification | None,
    *,
    diagnostic: LLMErrorDiagnostics | None = None,
) -> None:
    """Record one terminal attribution trio on an executor result.

    Message and classification are optional so a loopback turn that succeeded
    clears the trio through the same path a failed one sets it.

    Args:
        result: Activity result to update in place.
        message: Durable failure text, or None when there is no failure.
        classification: Terminal attribution, or None when there is no failure.
        diagnostic: Safe request context for an LLM failure.
    """
    result.error = message
    result.classification = classification
    result.diagnostic = diagnostic


def prompt_author_id(input: AgentExecutorInput) -> uuid.UUID | None:
    """The prompt's author: a linked channel sender, else the role's user.

    A channel message never falls back to the role: its sender may be unlinked.
    Nor does a peer agent's message: no person wrote it, and authorship would
    grant the role's user participation in the session.
    """
    return resolve_prompt_author_id(
        author_id=input.author_id,
        origin=input.origin,
        from_session_id=input.from_session_id,
        role=input.role,
    )


def resolve_prompt_author_id(
    *,
    author_id: uuid.UUID | None,
    origin: UserMessageOrigin | None,
    from_session_id: uuid.UUID | None,
    role: Role,
) -> uuid.UUID | None:
    """The prompt's author from its parts; see ``prompt_author_id``."""
    if (
        author_id is not None
        or origin == UserMessageOrigin.CHANNEL
        or from_session_id is not None
    ):
        return author_id
    return role.user_id if role.type == "user" else None


def _agent_correlation_attributes(input: AgentExecutorInput) -> dict[str, str]:
    """Build the single trusted correlation mapping for an agent turn."""
    values: dict[str, uuid.UUID | None] = {
        "tracecat.organization.id": input.role.organization_id,
        "tracecat.workspace.id": input.workspace_id,
        "tracecat.agent.session.id": input.session_id,
        "tracecat.agent.run.id": input.curr_run_id,
    }
    return {key: str(value) for key, value in values.items() if value is not None}


_CLAUDE_CODE_BACKEND = backend_label(DEFAULT_AGENT_BACKEND, HarnessType.CLAUDE_CODE)
_MODEL_ERROR_KINDS = frozenset(
    {
        RuntimeErrorKind.AGENT_LLM_GATEWAY_AUTH_FAILED,
        RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
        RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
        RuntimeErrorKind.AGENT_LLM_CONTEXT_WINDOW_EXCEEDED,
        RuntimeErrorKind.AGENT_LLM_MODEL_UNPRICED,
        RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
        RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT,
        RuntimeErrorKind.AGENT_LLM_STREAM_INTERRUPTED,
    }
)
_UNSETTLED_KINDS = frozenset(
    {
        RuntimeErrorKind.AGENT_EXECUTOR_TIMED_OUT,
        RuntimeErrorKind.EXECUTOR_ACTIVITY_TIMED_OUT,
    }
)


def _turn_outcome(result: AgentExecutorResult) -> TurnOutcome:
    # Cancellation wins over a pending approval, as it does in the workflow.
    if result.cancelled:
        return TurnOutcome.CANCELLED
    if result.approval_requested:
        return TurnOutcome.BLOCKED
    if result.success:
        return TurnOutcome.COMPLETED
    kind = result.classification.kind if result.classification else None
    if kind in _MODEL_ERROR_KINDS:
        return TurnOutcome.MODEL_ERROR
    if kind in _UNSETTLED_KINDS:
        return TurnOutcome.UNSETTLED
    return TurnOutcome.FAILED


def _turn_tokens(usage: dict[str, Any] | None) -> TurnTokens | None:
    """Read Claude Code's result usage; non-integer counts read as zero."""
    if usage is None:
        return None

    def count(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) else 0

    return TurnTokens(
        input=count("input_tokens"),
        output=count("output_tokens"),
        cache_read=count("cache_read_input_tokens"),
        cache_write=count("cache_creation_input_tokens"),
    )


def _record_turn_metrics(
    input: AgentExecutorInput,
    outcome: TurnOutcome,
    result: AgentExecutorResult | None = None,
) -> None:
    """Record one turn's metrics; a metrics failure never fails the turn."""
    if input.turn_started_at is None:
        return
    try:
        record_turn(
            backend=_CLAUDE_CODE_BACKEND,
            surface=input.entity_type,
            model_provider=input.config.model_provider,
            outcome=outcome,
            sent_at=input.turn_started_at,
            first_token_at=result.first_token_at if result else None,
            settled_at=datetime.now(UTC),
            tokens=_turn_tokens(result.result_usage) if result else None,
        )
    except Exception as e:
        logger.warning(
            "Failed to record agent turn metrics", error_type=type(e).__name__
        )


def _cancelled_outcome() -> TurnOutcome:
    """A Temporal activity timeout leaves the turn unsettled, not cancelled."""
    details = activity.cancellation_details()
    if details is not None and details.timed_out:
        return TurnOutcome.UNSETTLED
    return TurnOutcome.CANCELLED


@contextmanager
def _turn_metrics_on_raise(input: AgentExecutorInput) -> Iterator[None]:
    """Record turns that end by raising instead of returning a result."""
    try:
        yield
    except asyncio.CancelledError:
        _record_turn_metrics(input, _cancelled_outcome())
        raise
    except Exception:
        _record_turn_metrics(input, TurnOutcome.FAILED)
        raise


def _agent_runtime_outcome(result: AgentExecutorResult) -> AgentRuntimeOutcome:
    if result.approval_requested:
        return AgentRuntimeOutcome.APPROVAL
    if result.cancelled:
        return AgentRuntimeOutcome.CANCELLED
    if result.success:
        return AgentRuntimeOutcome.SUCCESS
    return AgentRuntimeOutcome.FAILURE


class ExecuteApprovedToolsInput(BaseModel):
    """Deprecated compatibility input for approval-path tool execution."""

    model_config = {"arbitrary_types_allowed": True}

    session_id: uuid.UUID
    workspace_id: uuid.UUID
    role: Role
    approved_tools: list[ApprovedToolCall]
    denied_tools: list[DeniedToolCall]
    allowed_actions: list[str]
    registry_lock: RegistryLock


class ExecuteApprovedToolsResult(BaseModel):
    """Deprecated compatibility result for approval-path tool execution."""

    results: list[ToolExecutionResult]
    success: bool = True
    error: str | None = None


def _agent_fs_persistence_enabled() -> bool:
    """Return whether durable agent work-dir snapshots should run."""
    return is_feature_enabled(FeatureFlag.AGENT_FS_PERSISTENCE)


async def _cancel_task_with_timeout(
    task: asyncio.Task[Any] | None,
    *,
    task_name: str,
    timeout_seconds: float = BROKER_TASK_CANCEL_TIMEOUT_SECONDS,
) -> None:
    """Cancel an asyncio task without allowing cleanup to hang this activity."""
    if task is None or task.done():
        return
    task.cancel()
    done, pending = await asyncio.wait({task}, timeout=timeout_seconds)
    if pending:
        logger.warning(
            "Timed out waiting for cancelled task",
            task_name=task_name,
            timeout_seconds=timeout_seconds,
        )
        return
    [completed_task] = done
    try:
        await completed_task
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.debug(
            "Cancelled task finished with error",
            task_name=task_name,
            error=str(e),
            error_type=type(e).__name__,
        )


def _config_with_catalog_facts(
    config: SandboxAgentConfig, facts: CatalogModelFacts
) -> SandboxAgentConfig:
    config = config.model_copy(
        update={
            "max_input_tokens": facts.max_input_tokens,
            "max_output_tokens": facts.max_output_tokens,
            "target_model_name": facts.target_model_name,
        }
    )
    reasoning_effort = resolve_reasoning_effort(
        config.reasoning_effort,
        facts.reasoning_levels,
        runtime_supported=claude_code_reasoning_levels(
            model_provider=config.model_provider,
            model_name=get_agent_target_model_name(config),
        ),
    )
    return config.model_copy(update={"reasoning_effort": reasoning_effort})


@dataclass
class SandboxedAgentExecutor:
    """Executes an agent turn through the worker-global runtime broker.

    This executor:
    1. Creates a job directory with Unix sockets
    2. Starts the host-side LLM proxy
    3. Dispatches the turn to the runtime broker
    4. Cleans up on completion
    """

    input: AgentExecutorInput
    timeout_seconds: int = field(
        default_factory=lambda: clamp_agent_timeout_seconds(None)
    )
    memory_mb: int = field(default_factory=lambda: TRACECAT__AGENT_SANDBOX_MEMORY_MB)

    # Internal state
    _job_dir: Path | None = field(default=None, init=False, repr=False)
    _platform_plugin_dir: Path | None = field(default=None, init=False, repr=False)
    _llm_proxy: LLMSocketProxy | None = field(default=None, init=False, repr=False)
    _runtime_routing_plan: LLMRoutingPlan | None = field(
        default=None, init=False, repr=False
    )
    _run_budget: RunBudget | None = field(default=None, init=False, repr=False)
    _otel_receiver: OtelSocketReceiver | None = field(
        default=None, init=False, repr=False
    )
    _fatal_error: LLMProxyError | None = field(default=None, init=False, repr=False)
    _fatal_error_event: asyncio.Event = field(
        default_factory=asyncio.Event, init=False, repr=False
    )
    _agent_fs_hydration_failed: bool = field(default=False, init=False, repr=False)
    _turn_started_at: float = field(
        default_factory=perf_counter, init=False, repr=False
    )

    def _log_benchmark_phase(self, phase: str, **extra: object) -> None:
        """Emit a temporary structured benchmark log for this turn."""
        logger.info(
            "Agent benchmark phase",
            phase=phase,
            elapsed_ms=round((perf_counter() - self._turn_started_at) * 1000, 2),
            session_id=self.input.session_id,
            sandbox_mode=TRACECAT__EXECUTOR_BACKEND.value,
            **extra,
        )

    async def _create_llm_socket_proxy(
        self, socket_path: Path, init_payload: RuntimeInitPayload
    ) -> LLMSocketProxy:
        """Create the host-side LiteLLM transport proxy for this execution."""

        def on_error(error: LLMProxyError) -> None:
            self._fatal_error = error
            self._fatal_error_event.set()

        runtime_routing_plan = self._runtime_routing_plan
        if runtime_routing_plan is None:
            routing_plan = build_llm_routing_plan(
                init_payload.config, init_payload.subagents
            )
            runtime_routing_plan = await materialize_routing_plan(
                routing_plan, self.input.role
            )
            self._runtime_routing_plan = runtime_routing_plan

        logger.info(
            "Creating LLM socket proxy",
            passthrough=bool(runtime_routing_plan.direct_routes),
        )

        return LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=runtime_routing_plan,
            on_error=on_error,
            backend=_CLAUDE_CODE_BACKEND,
            usage_recorder=self._llm_usage_recorder(),
            run_budget=self._run_budget,
        )

    async def _resolve_run_budget(self) -> RunBudget | None:
        """Load active budgets and durable spend from Postgres for this activity.

        Called on every activity start, including approval continuations and
        retries, so spend carries over instead of resetting to zero.

        Raises:
            AgentModelUnpricedError: An active USD budget covers an unpriced model.
        """
        org_id = self.input.role.organization_id
        try:
            claims = verify_llm_token(self.input.llm_gateway_auth_token)
        except ValueError:
            logger.warning(
                "LLM gateway token failed verification; resolving run budget without token claims",
                session_id=self.input.session_id,
            )
            claims = None

        if org_id is None and claims is not None:
            org_id = claims.organization_id
        workspace_id = (
            claims.workspace_id if claims is not None else self.input.role.workspace_id
        )
        if org_id is None or workspace_id is None:
            return None

        scopes = (
            BudgetScopes.from_source(
                claims.usage,
                organization_id=org_id,
                workspace_id=workspace_id,
                session_id=self.input.session_id,
            )
            if claims is not None
            else BudgetScopes.resolve(
                organization_id=org_id,
                workspace_id=workspace_id,
                session_id=self.input.session_id,
            )
        )
        root_model, agents = budgeted_agents(self.input.config, self.input.subagents)
        has_direct_routes = self.input.config.passthrough or any(
            subagent.config.passthrough for subagent in self.input.subagents
        )
        materialized_credentials = (
            {
                model: route.credential_id
                for model, route in self._runtime_routing_plan.direct_routes.items()
            }
            if self._runtime_routing_plan is not None
            else {}
        )
        return await load_run_budget(
            role=self.input.role,
            scopes=scopes,
            root_model=root_model,
            agents=agents,
            materialized_credentials=materialized_credentials,
            allow_empty=has_direct_routes,
        )

    def _llm_usage_recorder(self) -> LLMUsageRecorder | None:
        """Record direct calls against the attribution the gateway token carries."""
        try:
            claims = verify_llm_token(self.input.llm_gateway_auth_token)
        except ValueError:
            logger.warning(
                "LLM gateway token failed verification; LLM usage will not be recorded",
                session_id=self.input.session_id,
            )
            record_usage_record_failure(service_id="tracecat-agent-executor")
            return None
        return LLMUsageRecorder(
            claims.usage.attribution(
                session_id=claims.session_id,
                workspace_id=claims.workspace_id,
                organization_id=claims.organization_id,
            ),
            # Direct routes and route claims share the subagent's scoped model key.
            subagent_presets={
                request_model: route.agent_preset
                for request_model, route in claims.routes.items()
                if route.agent_preset is not None
            },
        )

    async def _resolve_agent_otel_config(self) -> ResolvedAgentOtelConfig:
        """Resolve org OTel inputs into a runtime config.

        Header decryption happens here, inside the activity, so secrets never
        round-trip through the workflow payload.
        Errors are non-fatal: telemetry is best-effort and must not block agent
        execution.
        """
        try:
            org_inputs = await load_org_agent_otel_inputs(role=self.input.role)
            return resolve_agent_otel_config(
                org_config=org_inputs.config,
                org_headers=org_inputs.headers,
            )
        except Exception as exc:
            # No error text: a validation error echoes the input, which can
            # include a credential-bearing collector endpoint.
            logger.warning(
                "Failed to resolve Agent OTel config; running without telemetry",
                error_type=type(exc).__name__,
            )
            return ResolvedAgentOtelConfig(enabled=False)

    def _platform_trace_parent(self) -> PlatformTraceParent | None:
        """Capture the active host span and safe agent/workflow correlation."""
        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return None

        return PlatformTraceParent(
            trace_id=span_context.trace_id.to_bytes(16, byteorder="big"),
            span_id=span_context.span_id.to_bytes(8, byteorder="big"),
            trace_flags=int(span_context.trace_flags),
            resource_attributes=_agent_correlation_attributes(self.input),
        )

    @staticmethod
    def _build_sandbox_env(
        resolved: ResolvedAgentOtelConfig,
        *,
        otel_auth_token: str,
        platform_tracing: bool = False,
    ) -> dict[str, str]:
        """Build the sandbox-side OTel env.

        Injects the receiver's bearer JWT as ``OTEL_EXPORTER_OTLP_HEADERS`` so
        the Claude OTel exporter attaches it to outbound OTLP requests for the
        host-side socket receiver to verify.
        """
        sandbox_env = dict(resolved.sandbox_env)
        if platform_tracing:
            sandbox_env.update(_PLATFORM_TELEMETRY_ENV)
            if not resolved.enabled:
                sandbox_env.update(_PLATFORM_ONLY_TELEMETRY_ENV)
        sandbox_env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        sandbox_env["OTEL_EXPORTER_OTLP_HEADERS"] = (
            f"Authorization=Bearer {otel_auth_token}"
        )
        return sandbox_env

    def _build_runtime_init_payload(self) -> RuntimeInitPayload:
        """Build the runtime init payload for this execution."""
        sandbox_config = SandboxAgentConfig.from_agent_config(self.input.config)
        if requires_sandbox_internet_access(
            config=sandbox_config,
            subagents=self.input.subagents,
        ):
            sandbox_config = sandbox_config.model_copy(
                update={"enable_internet_access": True}
            )
        return RuntimeInitPayload(
            session_id=self.input.session_id,
            mcp_auth_token=self.input.mcp_auth_token,
            config=sandbox_config,
            user_prompt=self.input.user_prompt,
            llm_gateway_auth_token=self.input.llm_gateway_auth_token,
            allowed_actions=self.input.allowed_actions,
            subagents=self.input.subagents,
            # Plugin and peer tools are root-only; plugin tools are named without
            # loading plugins so a broken one fails closed.
            root_only_actions=sorted(
                name
                for name in self.input.allowed_actions or {}
                if name.startswith(INTERNAL_TOOL_PREFIX)
                and (
                    name not in INTERNAL_TOOL_HANDLERS
                    or name in PEER_INTERNAL_TOOL_NAMES
                )
            ),
            sdk_session_id=self.input.sdk_session_id,
            sdk_session_data=self.input.sdk_session_data,
            is_approval_continuation=self.input.is_approval_continuation,
            is_fork=self.input.is_fork,
        )

    async def _with_catalog_model_facts(
        self, payload: RuntimeInitPayload
    ) -> RuntimeInitPayload:
        """Return the payload with each agent's catalog token limits, and its
        reasoning effort rounded to what its model and runtime accept.

        Logs one structured warning per run if any agent's context window is
        below the recommended minimum; never blocks execution.
        """
        if (org_id := self.input.role.organization_id) is None:
            return payload
        root_facts, *subagent_facts = await load_selected_model_facts(
            org_id, [payload.config, *(s.config for s in payload.subagents)]
        )
        log_context_window_warnings(
            session_id=self.input.session_id,
            models_with_facts=[
                (payload.config.model_name, root_facts),
                *(
                    (subagent.config.model_name, facts)
                    for subagent, facts in zip(
                        payload.subagents, subagent_facts, strict=True
                    )
                ),
            ],
        )
        return replace(
            payload,
            config=_config_with_catalog_facts(payload.config, root_facts),
            subagents=[
                subagent.model_copy(
                    update={
                        "config": _config_with_catalog_facts(subagent.config, facts)
                    }
                )
                for subagent, facts in zip(
                    payload.subagents, subagent_facts, strict=True
                )
            ],
        )

    async def run(self) -> AgentExecutorResult:
        """Execute the agent through the brokered runtime.

        Returns:
            AgentExecutorResult with success status and any session updates.
        """
        result = AgentExecutorResult(
            success=False,
            terminal_stream_error_emitted=False,
        )
        self._log_benchmark_phase("activity_start")

        try:
            # Create job directory with sockets
            self._job_dir = await self._create_job_directory()
            socket_dir = self._job_dir / "sockets"
            self._log_benchmark_phase(
                "job_dir_ready",
                job_dir=str(self._job_dir),
                socket_dir=str(socket_dir),
            )
            init_payload = self._build_runtime_init_payload()
            init_payload = await self._with_catalog_model_facts(init_payload)
            routing_plan = build_llm_routing_plan(
                init_payload.config, init_payload.subagents
            )
            self._runtime_routing_plan = await materialize_routing_plan(
                routing_plan, self.input.role
            )
            run_budget = await self._resolve_run_budget()
            self._run_budget = run_budget

            # Resolve Agent OTel config inside the activity (org settings + headers
            # decryption stay trusted-side, never cross Temporal payload boundary).
            otel_socket_path: Path | None = None
            resolved_otel = await self._resolve_agent_otel_config()
            otel_plan = OtelRoutingPlan.build(
                collector_env=resolved_otel.collector_env,
                headers=resolved_otel.headers,
                platform_trace_parent=self._platform_trace_parent(),
                platform_collector_env=platform_otel_collector_env(),
            )
            platform_tracing = otel_plan.platform_endpoint is not None
            telemetry_enabled = resolved_otel.enabled or platform_tracing
            if telemetry_enabled:
                if self.input.agent_otel_auth_token is None:
                    logger.warning(
                        "Agent OTel enabled but auth token is missing; running without telemetry",
                        session_id=self.input.session_id,
                    )
                elif self.input.role.organization_id is None:
                    logger.warning(
                        "Agent OTel enabled but organization context is missing; running without telemetry",
                        session_id=self.input.session_id,
                    )
                else:
                    init_payload.agent_otel_sandbox_env = self._build_sandbox_env(
                        resolved_otel,
                        otel_auth_token=self.input.agent_otel_auth_token,
                        platform_tracing=platform_tracing,
                    )
                    otel_socket_path = socket_dir / OTEL_SOCKET_NAME
                    self._otel_receiver = OtelSocketReceiver(
                        socket_path=otel_socket_path,
                        plan=otel_plan,
                        pool=get_otel_delivery_pool(),
                        expected_workspace_id=self.input.workspace_id,
                        expected_organization_id=self.input.role.organization_id,
                        expected_session_id=self.input.session_id,
                    )

            # Create loopback handler
            loopback_input = LoopbackInput(
                session_id=self.input.session_id,
                workspace_id=self.input.workspace_id,
                active_stream_id=self.input.active_stream_id,
                curr_run_id=self.input.curr_run_id,
                author_id=prompt_author_id(self.input),
                origin=self.input.origin,
            )
            handler = LoopbackHandler(input=loopback_input)

            llm_socket_path = socket_dir / LLM_SOCKET_NAME
            self._llm_proxy = await self._create_llm_socket_proxy(
                llm_socket_path, init_payload
            )
            artifact_working_set = await self._load_artifact_working_set()

            await self._run_with_broker(
                result=result,
                handler=handler,
                init_payload=init_payload,
                socket_dir=socket_dir,
                llm_socket_path=llm_socket_path,
                artifact_working_set=artifact_working_set,
                otel_socket_path=otel_socket_path,
                run_budget=run_budget,
            )

        except AgentProviderCredentialsNotFoundError as e:
            logger.error("Agent provider credentials are missing", error=str(e))
            _record_failure(result, str(e), agent_provider_credentials_missing(e))
        except AgentModelUnpricedError as e:
            logger.error(
                "Agent model has no price under active USD budget", error=str(e)
            )
            _record_failure(result, str(e), agent_llm_model_unpriced(e))
        except AgentSandboxValidationError as e:
            logger.error("Agent configuration is invalid", error=str(e))
            _record_failure(result, str(e), invalid_agent_configuration(e))
        except AgentSandboxExecutionError as e:
            logger.error("Agent sandbox execution failed", error=str(e))
            failure = agent_runtime_failure(e, fallback_message=str(e))
            _record_failure(result, failure.message, failure.classification)
            result.sentry_capture = capture_activity_failure(
                e, failure.classification, existing_capture=result.sentry_capture
            )
        except Exception as e:
            logger.exception("Unexpected error in agent executor", error=str(e))
            failure = agent_runtime_failure(
                e, fallback_message=f"Unexpected error: {e}"
            )
            _record_failure(result, failure.message, failure.classification)
            result.sentry_capture = capture_activity_failure(
                e, failure.classification, existing_capture=result.sentry_capture
            )
        finally:
            await self._cleanup()

        return result

    async def _hydrate_agent_filesystem(self, work_dir: Path) -> None:
        """Hydrate the persistent agent work dir before runtime startup."""
        self._log_benchmark_phase("agent_fs_hydrate_start")
        self._agent_fs_hydration_failed = False
        try:
            await hydrate_agent_work_dir(
                role=self.input.role,
                session_id=self.input.session_id,
                work_dir=work_dir,
            )
        except Exception as e:
            logger.warning(
                "Failed to hydrate agent filesystem snapshot; using empty work dir",
                session_id=str(self.input.session_id),
                workspace_id=str(self.input.workspace_id),
                error=str(e),
            )
            self._agent_fs_hydration_failed = True
            # Best effort: a work dir we cannot reset must not fail the turn.
            try:
                force_rmtree(work_dir)
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to reset agent work dir after hydration failure",
                    work_dir=str(work_dir),
                    error=str(cleanup_error),
                )
            work_dir.mkdir(parents=True, exist_ok=True)
        self._log_benchmark_phase("agent_fs_hydrate_complete")

    async def _persist_agent_filesystem(self, work_dir: Path) -> None:
        """Persist the agent work dir after a successful runtime turn.

        Best-effort: a persistence failure is logged but does not fail the turn.
        The next turn falls back to the previous snapshot or an empty work dir.
        """
        self._log_benchmark_phase("agent_fs_snapshot_start")
        try:
            await persist_agent_work_dir(
                role=self.input.role,
                session_id=self.input.session_id,
                workspace_id=self.input.workspace_id,
                work_dir=work_dir,
            )
        except Exception as e:
            logger.exception(
                "Failed to persist agent filesystem snapshot",
                session_id=str(self.input.session_id),
                workspace_id=str(self.input.workspace_id),
                error=str(e),
            )
            return

        self._log_benchmark_phase("agent_fs_snapshot_complete")

    @staticmethod
    def _apply_loopback_result(
        result: AgentExecutorResult, loopback_result: LoopbackResult
    ) -> None:
        """Copy loopback result fields into the activity result."""
        result.success = loopback_result.success
        _record_failure(result, loopback_result.error, loopback_result.classification)
        result.sentry_capture = loopback_result.sentry_capture
        result.approval_requested = loopback_result.approval_requested
        result.approval_items = loopback_result.approval_items or None
        result.terminal_stream_error_emitted = (
            loopback_result.terminal_stream_error_emitted
        )
        # Approval turns pause before a final answer exists. Preserve the
        # existing output until the continuation completes and returns one.
        if not loopback_result.approval_requested:
            result.output = loopback_result.output
        result.result_usage = loopback_result.result_usage
        result.result_num_turns = loopback_result.result_num_turns
        result.cancelled = loopback_result.cancelled
        result.cancelled_reason = loopback_result.cancelled_reason
        result.interrupted_tool_call_ids = (
            loopback_result.interrupted_tool_call_ids or None
        )

    async def _run_with_broker(
        self,
        *,
        result: AgentExecutorResult,
        handler: LoopbackHandler,
        init_payload: RuntimeInitPayload,
        socket_dir: Path,
        llm_socket_path: Path,
        artifact_working_set: ArtifactWorkingSetInput | None,
        otel_socket_path: Path | None,
        run_budget: RunBudget | None = None,
    ) -> None:
        """Execute the Claude turn through the worker-global warm broker."""
        if self._job_dir is None:
            raise RuntimeError("Job directory must exist before broker execution")

        broker = get_claude_runtime_broker()

        if self._llm_proxy is None:
            raise RuntimeError("LLM proxy must exist before broker startup")
        await self._llm_proxy.start()
        logger.info(
            "Started LLM socket proxy",
            socket_path=str(llm_socket_path),
        )
        self._log_benchmark_phase("broker_llm_proxy_ready")

        if self._otel_receiver is not None:
            try:
                await self._otel_receiver.start()
            except Exception as e:
                logger.warning(
                    "Failed to start OTel receiver; running without telemetry",
                    error_type=type(e).__name__,
                    error=str(e),
                )
                self._otel_receiver = None
                otel_socket_path = None
                init_payload.agent_otel_sandbox_env = None
            else:
                self._log_benchmark_phase("broker_otel_relay_ready")

        request = ClaudeTurnRequest(
            init_payload=init_payload,
            job_dir=self._job_dir,
            socket_dir=socket_dir,
            llm_socket_path=llm_socket_path,
            enable_internet_access=init_payload.config.enable_internet_access,
            artifact_working_set=artifact_working_set,
            skills_dir=self._skills_dir(),
            platform_plugin_dir=self._platform_plugin_dir,
            hydrate_work_dir=self._hydrate_agent_filesystem
            if _agent_fs_persistence_enabled()
            else None,
            otel_socket_path=otel_socket_path,
            run_budget=run_budget,
        )

        async def wait_fatal_error() -> LLMProxyError:
            await self._fatal_error_event.wait()
            return self._fatal_error or LLMProxyError(
                message="Unknown LLM error",
                classification=agent_executor_protocol_failed(),
            )

        broker_task: asyncio.Task[None] | None = None
        fatal_error_task: asyncio.Task[LLMProxyError] | None = None
        cancel_signal_task: asyncio.Task[None] | None = None
        try:
            async with broker.session_turn_lease(str(self.input.session_id)):
                broker_task = asyncio.create_task(
                    broker.run_turn_in_session_lease(request, handler)
                )
                self._log_benchmark_phase("broker_turn_dispatched")

                cancel_signal_task = asyncio.create_task(
                    self._watch_cancel_signal(
                        broker=broker,
                        handler=handler,
                        broker_task=broker_task,
                    )
                )
                fatal_error_task = asyncio.create_task(wait_fatal_error())
                heartbeat_interval = 5
                elapsed = 0

                while elapsed < self.timeout_seconds:
                    wait_interval = min(
                        heartbeat_interval,
                        self.timeout_seconds - elapsed,
                    )
                    done, _ = await asyncio.wait(
                        [broker_task, fatal_error_task],
                        timeout=wait_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if not done:
                        elapsed += wait_interval
                        activity.heartbeat(
                            f"Agent running: {self.input.session_id} ({elapsed}s elapsed)"
                        )
                        continue

                    if fatal_error_task in done:
                        proxy_error = fatal_error_task.result()
                        _record_failure(
                            result,
                            proxy_error.message,
                            proxy_error.classification,
                            diagnostic=proxy_error.diagnostic,
                        )
                        result.sentry_capture = proxy_error.sentry_capture
                        result.terminal_stream_error_emitted = (
                            await handler.emit_terminal_error(
                                proxy_error.message,
                                classification=proxy_error.classification,
                            )
                        )
                        await broker.cancel_turn(str(self.input.session_id))
                        await _cancel_task_with_timeout(
                            broker_task,
                            task_name="broker_task",
                        )
                        broker_task = None
                        break

                    await broker_task
                    self._apply_loopback_result(result, handler.build_result())
                    self._log_benchmark_phase(
                        "broker_activity_complete",
                        success=result.success,
                        approval_requested=result.approval_requested,
                    )
                    if _agent_fs_persistence_enabled() and result.success:
                        if self._agent_fs_hydration_failed:
                            logger.warning(
                                "Skipping agent filesystem snapshot after hydrate fallback",
                                session_id=str(self.input.session_id),
                                workspace_id=str(self.input.workspace_id),
                            )
                        else:
                            path_mapping = build_agent_sandbox_path_mapping(
                                session_id=str(self.input.session_id),
                                disable_nsjail=not TRACECAT__EXECUTOR_BACKEND.uses_nsjail,
                            )
                            await self._persist_agent_filesystem(
                                path_mapping.host_work_dir
                            )
                    break
                else:
                    timeout_message = (
                        f"Agent execution timed out after {self.timeout_seconds}s"
                    )
                    timeout_classification = agent_executor_timed_out()
                    _record_failure(result, timeout_message, timeout_classification)
                    # Raise locally so the deadline event retains this source frame.
                    try:
                        raise TimeoutError(timeout_message)
                    except TimeoutError as error:
                        result.sentry_capture = capture_activity_failure(
                            error, timeout_classification
                        )
                    result.terminal_stream_error_emitted = (
                        await handler.emit_terminal_error(
                            timeout_message,
                            classification=timeout_classification,
                        )
                    )
                    await broker.cancel_turn(str(self.input.session_id))
                    await _cancel_task_with_timeout(
                        broker_task,
                        task_name="broker_task",
                    )
                    broker_task = None
        except Exception as e:
            # A jailed runtime that died from an rlimit is the caller's failure
            # and must win over the generic executor-unavailable attribution.
            failure = agent_runtime_failure(e, fallback_message=str(e))
            _record_failure(result, failure.message, failure.classification)
            result.sentry_capture = capture_activity_failure(
                e,
                failure.classification,
                existing_capture=handler.build_result().sentry_capture,
            )
            result.terminal_stream_error_emitted = await handler.emit_terminal_error(
                failure.message,
                classification=failure.classification,
            )
            if not isinstance(e, ConcurrentSessionTurnError):
                raise
        except asyncio.CancelledError:
            reason = "user_cancel"
            logger.info(
                "Agent activity cancellation requested",
                session_id=self.input.session_id,
                reason=reason,
            )
            handler.mark_cancelled(reason)
            try:
                async with asyncio.timeout(GRACEFUL_CANCEL_TIMEOUT_SECONDS):
                    # interrupt_turn no-ops while the runtime is still starting
                    # up (work-dir hydration) - retry until it reaches a live
                    # runtime or the turn ends on its own, mirroring the Redis
                    # cancel-signal watcher. The runtime dedupes the interrupt
                    # if both paths deliver it.
                    while broker_task is not None and not broker_task.done():
                        if await broker.interrupt_turn(
                            str(self.input.session_id), reason
                        ):
                            break
                        await asyncio.sleep(TURN_CANCEL_POLL_INTERVAL_SECONDS)
                    if broker_task is not None:
                        await broker_task
            except TimeoutError:
                logger.warning(
                    "Timed out gracefully cancelling agent activity",
                    session_id=self.input.session_id,
                )
                await broker.cancel_turn(str(self.input.session_id))
                # A missed shutdown deadline does not change the cancelled
                # outcome into an executor failure. Preserve any runtime error
                # already recorded by the handler below.
            except asyncio.CancelledError:
                await broker.cancel_turn(str(self.input.session_id))
                raise

            self._apply_loopback_result(result, handler.build_result())
            if result.error is None:
                result.success = True
            result.cancelled = True
            result.cancelled_reason = reason
        finally:
            # Error and deadline exits skip the loopback result, but output may
            # already have streamed.
            result.first_token_at = handler.build_result().first_token_at
            for task in (cancel_signal_task, fatal_error_task, broker_task):
                await _cancel_task_with_timeout(task, task_name="agent_executor_task")

    async def _watch_cancel_signal(
        self,
        *,
        broker: ClaudeRuntimeBroker,
        handler: LoopbackHandler,
        broker_task: asyncio.Task[None],
    ) -> None:
        """Poll the out-of-band user-cancel signal and stop the turn on demand.

        Temporal delivers activity cancellation only through throttled
        heartbeat RPCs, so a turn can finish before the CancelledError branch
        ever runs (see tracecat/agent/cancellation.py). This watcher reads the
        Redis signal written by the cancel endpoint and drives the same
        graceful interrupt directly, without depending on Temporal delivery.
        The CancelledError branch stays as the fallback; the runtime dedupes
        the interrupt if both fire.
        """
        run_id = self.input.curr_run_id
        if run_id is None:
            # Legacy/DSL turns have no pinned run id and no cancel endpoint.
            return

        reason: str | None = None
        while reason is None:
            try:
                reason = await read_turn_cancel_signal(str(run_id))
            except Exception as e:
                logger.warning(
                    "Failed to poll turn cancel signal",
                    session_id=self.input.session_id,
                    error=str(e),
                )
            if reason is None:
                await asyncio.sleep(TURN_CANCEL_POLL_INTERVAL_SECONDS)

        logger.info(
            "Agent turn cancel signal received",
            session_id=self.input.session_id,
            run_id=str(run_id),
            reason=reason,
        )
        handler.mark_cancelled(reason)
        try:
            async with asyncio.timeout(GRACEFUL_CANCEL_TIMEOUT_SECONDS):
                # interrupt_turn no-ops while the runtime is still starting up
                # (work-dir hydration) - retry until it reaches a live runtime
                # or the turn ends on its own.
                while not broker_task.done():
                    if await broker.interrupt_turn(str(self.input.session_id), reason):
                        break
                    await asyncio.sleep(TURN_CANCEL_POLL_INTERVAL_SECONDS)
                # Interrupt delivered; the runtime should now wind down and
                # complete the broker turn. Exceptions surface to the main
                # wait loop, not here.
                await asyncio.wait({broker_task})
        except TimeoutError:
            logger.warning(
                "Timed out gracefully stopping agent turn after cancel signal",
                session_id=self.input.session_id,
            )
            await broker.cancel_turn(str(self.input.session_id))
        except Exception as e:
            logger.warning(
                "Failed to gracefully stop agent turn after cancel signal",
                session_id=self.input.session_id,
                error=str(e),
            )
            await broker.cancel_turn(str(self.input.session_id))

    async def _create_job_directory(self) -> Path:
        """Create a temporary job directory with socket subdirectory."""
        job_id = str(self.input.session_id)[:12]
        # Hardcoded job socket directory for per-job control sockets
        base_dir = Path("/tmp/tracecat-agent-jobs")
        base_dir.mkdir(parents=True, exist_ok=True)

        job_dir = Path(tempfile.mkdtemp(prefix=f"agent-job-{job_id}-", dir=base_dir))
        try:
            socket_dir = job_dir / "sockets"
            socket_dir.mkdir(mode=0o700)
            skills_dir = job_dir / "home" / ".claude" / "skills"
            skills_dir.mkdir(parents=True, exist_ok=True)
            self._platform_plugin_dir = await self._stage_builtin_skills(job_dir)
            await self._stage_resolved_skills(skills_dir)

            # Note: The MCP socket directory is mounted directly into NSJail at /mcp-sockets
            # so we don't need to symlink it here
            logger.debug(
                "Created job directory",
                job_dir=str(job_dir),
                socket_dir=str(socket_dir),
            )
            return job_dir
        except BaseException:
            try:
                await asyncio.to_thread(force_rmtree, job_dir)
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to clean up job directory after setup failure",
                    job_dir=str(job_dir),
                    error=str(cleanup_error),
                )
            raise

    async def _load_artifact_working_set(self) -> ArtifactWorkingSetInput | None:
        """Load Workspace Chat artifact projection for the mount-only provider."""
        if (
            self.input.role.organization_id is None
            or self.input.role.workspace_id is None
            or (
                self.input.entity_type is not None
                and self.input.entity_type != AgentSessionEntity.WORKSPACE_CHAT
            )
        ):
            return None

        async with AgentSessionService.with_session(role=self.input.role) as svc:
            agent_session = await svc.get_session(self.input.session_id)
            if agent_session is None:
                return None
            if agent_session.entity_type != AgentSessionEntity.WORKSPACE_CHAT:
                return None
            if not await is_workspace_chat_entitled(svc.session, self.input.role):
                return None
            return ArtifactWorkingSetInput(
                workspace_id=self.input.workspace_id,
                role=self.input.role,
                artifacts=tuple(svc.list_artifacts(agent_session)),
            )

    def _skills_dir(self) -> Path | None:
        """Return the per-run staged skills directory."""
        if self._job_dir is None:
            return None
        skills_dir = self._job_dir / "home" / ".claude" / "skills"
        skills_dir.mkdir(parents=True, exist_ok=True)
        return skills_dir

    async def _stage_resolved_skills(self, skills_dir: Path) -> None:
        """Stage workspace skills independently of the platform plugin."""

        resolved_skills = self.input.config.resolved_skills or []
        if not resolved_skills:
            return
        duplicate_names = sorted(
            name
            for name, count in Counter(
                resolved_skill.skill_name for resolved_skill in resolved_skills
            ).items()
            if count > 1
        )
        if duplicate_names:
            raise ValueError(
                f"Resolved preset contains duplicate skill names: {duplicate_names}"
            )

        cache_root = Path(TRACECAT__AGENT_SKILL_CACHE_DIR)
        skills_by_sha: dict[str, list[ResolvedSkillRef]] = {}
        for resolved_skill in resolved_skills:
            skills_by_sha.setdefault(resolved_skill.manifest_sha256, []).append(
                resolved_skill
            )

        cached_dirs: dict[str, Path] = {}
        uncached_version_ids: list[uuid.UUID] = []
        for sha, group in skills_by_sha.items():
            cache_dir = cache_root / sha
            if cache_dir.exists():
                cached_dirs[sha] = cache_dir
            else:
                uncached_version_ids.append(group[0].skill_version_id)

        materializations: dict[uuid.UUID, list[tuple[str, SkillBlob]]] = {}
        if uncached_version_ids:
            async with SkillService.with_session(role=self.input.role) as service:
                materializations = await service.get_versions_file_materializations(
                    uncached_version_ids
                )

        download_semaphore = asyncio.Semaphore(
            max(1, TRACECAT__AGENT_SKILL_CACHE_MAX_CONCURRENT_DOWNLOADS)
        )
        io_executor = get_blocking_io_executor()

        async def _copy_skill(cached_dir: Path, skill: ResolvedSkillRef) -> None:
            await run_blocking_rejoin_on_cancel(
                functools.partial(
                    shutil.copytree,
                    cached_dir,
                    skills_dir / skill.skill_name,
                    dirs_exist_ok=True,
                ),
                executor=io_executor,
            )

        async def _stage_sha(sha: str, group: list[ResolvedSkillRef]) -> None:
            if (cached_dir := cached_dirs.get(sha)) is None:
                cached_dir = await self._ensure_cached_skill_dir(
                    manifest_sha256=sha,
                    version_files=materializations.get(group[0].skill_version_id, ()),
                    download_semaphore=download_semaphore,
                )
            await gather_or_cancel(*(_copy_skill(cached_dir, skill) for skill in group))

        await gather_or_cancel(
            *(_stage_sha(sha, group) for sha, group in skills_by_sha.items())
        )

    async def _stage_builtin_skills(self, job_dir: Path) -> Path | None:
        """Return the platform plugin for this run's skills, outside workspace skills.

        Under nsjail, runs on this worker that select the same platform skills
        share one copy, mounted read-only. Without a jail the runtime can write
        the worker's files, so a shared copy could carry one run's edits into
        other workspaces' runs: each run gets its own copy in its job directory.
        """
        config = self.input.config
        if not config.builtin_skills:
            return None
        vendored_root = Path(app_config.TRACECAT__COPILOT_SKILLS_DIR)
        if TRACECAT__EXECUTOR_BACKEND.uses_nsjail:
            return await asyncio.to_thread(
                cached_platform_skill_plugin,
                asset_names=config.builtin_skills,
                vendored_root=vendored_root,
                cache_root=Path(TRACECAT__AGENT_SKILL_CACHE_DIR),
            )
        plugin_dir = job_dir / PLATFORM_SKILL_PLUGIN_DIR
        await asyncio.to_thread(
            stage_platform_skill_plugin,
            asset_names=config.builtin_skills,
            vendored_root=vendored_root,
            plugin_root=plugin_dir,
        )
        return plugin_dir if plugin_dir.is_dir() else None

    async def _ensure_cached_skill_dir(
        self,
        *,
        manifest_sha256: str,
        version_files: Sequence[tuple[str, SkillBlob]],
        download_semaphore: asyncio.Semaphore | None = None,
    ) -> Path:
        """Populate the worker-local extracted skill cache if needed."""

        cache_root = Path(TRACECAT__AGENT_SKILL_CACHE_DIR)
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_dir = cache_root / manifest_sha256
        if cache_dir.exists():
            return cache_dir

        temp_dir = cache_root / f".tmp-{manifest_sha256}-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        def publish_cache_dir() -> None:
            try:
                temp_dir.rename(cache_dir)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                shutil.rmtree(temp_dir, ignore_errors=True)

        try:
            if not version_files:
                publish_cache_dir()
                return cache_dir
            semaphore = download_semaphore or asyncio.Semaphore(
                max(
                    1,
                    min(
                        len(version_files),
                        TRACECAT__AGENT_SKILL_CACHE_MAX_CONCURRENT_DOWNLOADS,
                    ),
                )
            )

            async def download_version_file(path: str, blob_row: SkillBlob) -> None:
                async with semaphore:
                    await blob.download_file_to_path(
                        key=blob_row.key,
                        bucket=blob_row.bucket,
                        output_path=temp_dir / path,
                        expected_sha256=blob_row.sha256,
                        max_bytes=blob_row.size_bytes,
                    )

            await gather_or_cancel(
                *(
                    download_version_file(path, blob_row)
                    for path, blob_row in version_files
                )
            )
            publish_cache_dir()
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        return cache_dir

    async def _cleanup(self) -> None:
        """Clean up resources after execution."""
        # Stop LLM socket proxy
        if self._llm_proxy:
            try:
                await self._llm_proxy.stop()
            except Exception as e:
                logger.warning("Failed to stop LLM proxy", error=str(e))
            self._llm_proxy = None

        # Stop Agent OTel ingress; admitted deliveries outlive this receiver.
        if self._otel_receiver:
            try:
                await self._otel_receiver.stop()
            except Exception as e:
                logger.warning("Failed to stop OTel receiver", error=str(e))
            self._otel_receiver = None

        # Clean up job directory
        if self._job_dir and self._job_dir.exists():
            try:
                await asyncio.to_thread(force_rmtree, self._job_dir)
                logger.debug("Cleaned up job directory", job_dir=str(self._job_dir))
            except Exception as e:
                logger.warning(
                    "Failed to clean up job directory",
                    job_dir=str(self._job_dir),
                    error=str(e),
                )


async def _hydrate_stdio_env(
    mcp_servers: list[MCPServerConfig] | None, *, role: Role
) -> list[MCPServerConfig] | None:
    """Resolve stdio ``env`` secrets and return a new list before the runtime starts.

    HTTP MCP servers route through the trusted MCP server, which re-resolves
    secrets per call. Stdio servers are spawned directly by the Claude
    runtime from ``payload.config.mcp_servers``, so there's no later
    rehydration hook — env secrets must be present on the config dict when
    the runtime reads it.

    Returns a new list with hydrated stdio configs; HTTP configs are passed
    through unchanged. Secret data lives only for the lifetime of this
    activity frame.
    """
    if not mcp_servers:
        return mcp_servers

    for cfg in mcp_servers:
        if is_stdio_mcp_server(cfg) and not cfg.get("id"):
            raise AgentSandboxValidationError(
                "Stdio MCP server configuration is missing a source integration id"
            )

    result: list[MCPServerConfig] = []
    async with AgentPresetService.with_session(role=role) as svc:
        for cfg in mcp_servers:
            if not is_stdio_mcp_server(cfg):
                result.append(cfg)
            else:
                cfg_id = cast(str, cfg.get("id"))
                try:
                    env = await svc.resolve_mcp_integration_secrets(uuid.UUID(cfg_id))
                except (ValueError, MCPSecretResolutionError):
                    env = None
                result.append({**cfg, "env": env} if env else cfg)
    return result


async def _register_stdio_server_on_backend(
    backend_id: str,
    backend: AgentBackend[Any, Any],
    server: StdioMCPServer,
    env: dict[str, str] | None,
) -> StdioMCPProbeResult:
    try:
        result = await backend.register_stdio_mcp_server(server, env)
    except Exception as exc:
        result = StdioMCPProbeResult(
            success=False,
            message="Failed to run stdio MCP probe",
            error=f"{type(exc).__name__}: {exc}",
        )
    if not result.success:
        logger.warning(
            "Stdio MCP server failed to register on an agent backend",
            backend_id=backend_id,
            mcp_integration_id=str(server.mcp_integration_id),
        )
    return result


async def _register_stdio_server(
    session: SupportsExecute,
    organization_id: OrganizationID,
    server: StdioMCPServer,
    env: dict[str, str] | None,
) -> StdioMCPProbeResult:
    """Register a stdio server on every backend its organization may use.

    Each backend runs stdio servers its own way, so each one registers the
    server. A failure on any of them fails the verification. The built-in
    backend comes first and is always usable, so its tool list is the one
    saved.
    """
    usable = [
        (backend_id, backend)
        for backend_id, backend in get_agent_backends().items()
        if backend.is_enabled()
        and await can_use_backend(
            session, organization_id, backend_id, entity_type=None
        )
    ]
    results = await asyncio.gather(
        *(
            _register_stdio_server_on_backend(backend_id, backend, server, env)
            for backend_id, backend in usable
        )
    )
    return next((result for result in results if not result.success), results[0])


async def _resolve_and_probe_stdio_config(
    *,
    preset_svc: AgentPresetService,
    integrations_svc: IntegrationService,
    server: StdioMCPServer,
    stdio_env: dict[str, str] | None,
) -> StdioMCPProbeResult:
    """Resolve env templates, validate, and list an stdio server's tools.

    ``stdio_env`` carries template references and workspace-owned plaintext
    config loaded from the saved integration row; secrets are resolved here
    inside the executor, never across the workflow boundary.
    """
    if stdio_env:
        try:
            stdio_env = await preset_svc.resolve_stdio_env(
                stdio_env=stdio_env,
                mcp_integration_id=server.mcp_integration_id,
                mcp_integration_slug=server.name,
            )
        except (TracecatException, ValueError) as exc:
            return StdioMCPProbeResult(
                success=False,
                message="MCP integration stdio environment could not be resolved",
                error=sanitize_stdio_probe_error(str(exc), env=stdio_env),
            )

    try:
        integrations_svc.validate_stdio_server_config(
            command=server.command,
            args=list(server.args),
            env=stdio_env,
        )
    except ValueError as exc:
        return StdioMCPProbeResult(
            success=False,
            message="MCP integration stdio command is not allowed",
            error=sanitize_stdio_probe_error(str(exc), env=stdio_env),
        )

    # Backends see the resolved env. Redact it from the result's diagnostics
    # before they cross into workflow history.
    result = await _register_stdio_server(
        preset_svc.session, preset_svc.organization_id, server, stdio_env
    )
    return result.model_copy(
        update={
            "message": sanitize_stdio_probe_error(result.message, env=stdio_env),
            "error": sanitize_stdio_probe_error(result.error, env=stdio_env)
            if result.error is not None
            else None,
        }
    )


@activity.defn(name="probe_stdio_mcp_connection_activity")
async def probe_stdio_mcp_connection_activity(
    input: StdioMCPProbeInput,
) -> StdioMCPProbeResult:
    """Probe a saved stdio MCP integration inside the executor sandbox."""
    activity.heartbeat(f"Starting stdio MCP probe: {input.mcp_integration_id}")

    async with AgentPresetService.with_session(role=input.role) as preset_svc:
        integrations_svc = IntegrationService(preset_svc.session, role=input.role)
        integration = await integrations_svc.get_mcp_integration(
            mcp_integration_id=input.mcp_integration_id
        )
        if integration is None:
            return StdioMCPProbeResult(
                success=False,
                message="MCP integration not found",
                error="MCP integration not found",
            )
        if integration.server_type != "stdio":
            return StdioMCPProbeResult(
                success=False,
                message="MCP integration is not a stdio server",
                error="MCP integration is not a stdio server",
            )
        if not integration.stdio_command:
            return StdioMCPProbeResult(
                success=False,
                message="MCP integration is missing a stdio command",
                error="stdio_command is required for stdio-type servers",
            )

        result = await _resolve_and_probe_stdio_config(
            preset_svc=preset_svc,
            integrations_svc=integrations_svc,
            server=StdioMCPServer(
                workspace_id=integration.workspace_id,
                mcp_integration_id=integration.id,
                name=integration.slug,
                command=integration.stdio_command,
                args=tuple(integration.stdio_args or ()),
                timeout=integration.timeout,
            ),
            stdio_env=integrations_svc.decrypt_stdio_env(integration),
        )
        activity.heartbeat(f"Finished stdio MCP probe: {input.mcp_integration_id}")
        return result


@activity.defn
async def run_agent_activity(
    input: AgentExecutorInput,
) -> AgentExecutorResult | NotAdmitted:
    """Temporal activity that runs one brokered agent turn.

    This activity:
    1. Takes a lease on the organization's concurrent agent turn limit
       (returns ``NotAdmitted``, having done nothing, when it is full or
       admission is deferred: executor overloaded or limit unavailable)
    2. Creates a SandboxedAgentExecutor
    3. Dispatches the turn through the worker-global runtime broker
    4. Returns runtime status, approval state, usage, and terminal output

    The broker-owned transport decides whether the runtime shim runs with nsjail
    or as a direct subprocess based on TRACECAT__EXECUTOR_BACKEND.

    The activity is designed to be retryable - if it fails due to transient
    errors, Temporal will retry it. Session state is persisted on success
    so resumption works correctly.

    Args:
        input: Agent executor configuration and tokens.

    Returns:
        AgentExecutorResult with execution status and terminal output, or
        ``NotAdmitted`` when the organization is at its turn limit or admission
        was deferred (``reason`` says which).
    """
    activity_info = activity.info()
    set_current_span_attributes(
        {
            **_agent_correlation_attributes(input),
            "temporal.activity.attempt": activity_info.attempt,
            "temporal.task_queue": activity_info.task_queue,
        }
    )

    # Take the lease before any effect; it ends with this activity, so a turn
    # paused for approval holds nothing.
    lease: Lease | None = None
    if (org_id := input.role.organization_id) is not None:
        try:
            lease = await gate.acquire(
                org_id=org_id,
                resource=ConcurrencyResource.AGENT_TURNS,
                lease_id=activity_lease_id(activity_info),
                units=1,
                deadline=activity_lease_deadline(
                    activity_info,
                    fallback=timedelta(
                        seconds=clamp_agent_timeout_seconds(input.timeout_seconds)
                    ),
                ),
            )
        except NotAdmittedError as e:
            return NotAdmitted(
                resource=e.resource,
                in_use=e.in_use,
                limit=e.limit,
                attempt=activity_info.attempt,
                reason=e.reason,
            )
    async with holding(lease):
        return await _run_agent_turn(input)


async def _run_agent_turn(input: AgentExecutorInput) -> AgentExecutorResult:
    """Run one admitted agent turn."""
    activity.heartbeat(
        f"Starting agent execution ({TRACECAT__EXECUTOR_BACKEND.value} mode): "
        f"{input.session_id}"
    )

    with _turn_metrics_on_raise(input), platform_span("tracecat.agent.prepare"):
        input = await _hydrate_sdk_session_history(input)

        # Stdio MCP servers are spawned directly by the runtime; unlike HTTP
        # servers they have no per-call secret resolution hook downstream. The
        # configs in ``input.config.mcp_servers`` and each subagent's
        # ``config.mcp_servers`` arrive in refs-only shape (no ``env``) — hydrate
        # from the DB here so the spawned processes get their credentials.
        config = cast(Any, input.config)
        try:
            config.mcp_servers = await _hydrate_stdio_env(
                config.mcp_servers, role=input.role
            )
            for subagent in input.subagents:
                subagent.config.mcp_servers = await _hydrate_stdio_env(
                    subagent.config.mcp_servers, role=input.role
                )
        except AgentSandboxValidationError as e:
            classification = invalid_agent_configuration(e)
            result = AgentExecutorResult(
                success=False,
                error=classification.message,
                classification=classification,
                terminal_stream_error_emitted=False,
            )
            _record_turn_metrics(input, _turn_outcome(result), result)
            return result

        timeout_seconds = clamp_agent_timeout_seconds(input.timeout_seconds)
        executor = SandboxedAgentExecutor(
            input=input,
            timeout_seconds=timeout_seconds,
        )

    with (
        _turn_metrics_on_raise(input),
        platform_span(
            "tracecat.agent.runtime",
            attributes={"tracecat.agent.harness": "claude_code"},
        ) as runtime_span,
    ):
        result = await executor.run()
        turn_outcome = _turn_outcome(result)
        if turn_outcome is TurnOutcome.CANCELLED:
            # The executor turns a Temporal cancellation into a cancelled result.
            turn_outcome = _cancelled_outcome()
        _record_turn_metrics(input, turn_outcome, result)
        outcome = _agent_runtime_outcome(result)
        if runtime_span is not None:
            runtime_span.set_attribute("tracecat.agent.outcome", outcome)
            if outcome is AgentRuntimeOutcome.FAILURE:
                runtime_span.set_status(Status(status_code=StatusCode.ERROR))

    if result.success:
        activity.heartbeat(f"Agent execution completed: {input.session_id}")
    else:
        activity.heartbeat(f"Agent execution failed: {result.error}")

    return result


async def _hydrate_sdk_session_history(input: AgentExecutorInput) -> AgentExecutorInput:
    """Inject SDK JSONL into activity input before runtime startup."""
    # sdk_session_data is deprecated for new Temporal payloads, but old
    # scheduled/replayed activity inputs may still carry it and must remain
    # executable.
    if input.sdk_session_id and input.sdk_session_data:
        return input

    if input.sdk_session_id is None:
        return input.model_copy(
            update={"sdk_session_data": None, "is_fork": False},
        )

    async with AgentSessionService.with_session(role=input.role) as svc:
        history = await svc.load_session_history(input.session_id)

    if history is None:
        return input.model_copy(
            update={
                "sdk_session_id": None,
                "sdk_session_data": None,
                "is_fork": False,
            },
        )

    return input.model_copy(
        update={
            "sdk_session_id": history.sdk_session_id,
            "sdk_session_data": history.sdk_session_data,
            "is_fork": history.is_fork,
        },
    )
