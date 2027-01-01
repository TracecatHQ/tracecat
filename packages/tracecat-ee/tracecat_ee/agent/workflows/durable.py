from __future__ import annotations

import functools
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from temporalio import workflow
from temporalio.common import RetryPolicy, TypedSearchAttributes
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)
from temporalio.exceptions import (
    CancelledError as TemporalCancelledError,
)
from temporalio.exceptions import TimeoutError as TemporalTimeoutError

with workflow.unsafe.imports_passed_through():
    from tracecat import config
    from tracecat.admission.types import ConcurrencyResource, NotAdmitted
    from tracecat.admission.waiting import RunAdmission
    from tracecat.agent.backends.schemas import (
        AgentWorkflowArgs as AgentWorkflowArgs,
    )
    from tracecat.agent.backends.schemas import (
        WorkflowApprovalSubmission as WorkflowApprovalSubmission,
    )
    from tracecat.agent.backends.schemas import (
        WorkflowCancelRequest as WorkflowCancelRequest,
    )
    from tracecat.agent.channel_notifier import (
        TURN_START_PUSH_BUDGET,
        RunUpdate,
        TurnFinished,
        push_budget,
    )
    from tracecat.agent.common.stream_types import HarnessType
    from tracecat.agent.common.types import (
        MCPToolDefinition,
        SandboxAgentConfig,
        SandboxSubagentConfig,
    )
    from tracecat.agent.constants import AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS
    from tracecat.agent.error_policy import (
        agent_executor_timed_out,
        agent_executor_unclassified,
        agent_preparation_failed,
        agent_session_initialization_failed,
        agent_workflow_internal_error,
        invalid_agent_configuration,
    )
    from tracecat.agent.executor.activity import (
        AgentExecutorInput,
        AgentExecutorResult,
        ApprovedToolCall,
        DeniedToolCall,
        resolve_prompt_author_id,
        run_agent_activity,
    )
    from tracecat.agent.executor.schemas import ToolExecutionResult
    from tracecat.agent.gateway_providers import is_gateway_provider
    from tracecat.agent.llm_routing import get_litellm_route_model
    from tracecat.agent.mcp.executor import (
        AGENT_TOOL_PRIORITY,
        build_run_input,
        build_tracecat_mcp_role,
    )
    from tracecat.agent.mcp.metadata import strip_proxy_tool_metadata
    from tracecat.agent.mcp.utils import (
        LEGACY_REGISTRY_MCP_SERVER_NAME,
        REGISTRY_MCP_SERVER_NAME,
        action_name_to_mcp_tool_name,
        normalize_mcp_tool_name,
    )
    from tracecat.agent.parsers import resolve_agent_output
    from tracecat.agent.preset.activities import (
        AgentPresetRef,
        PrepareAgentRunActivityInput,
        PrepareAgentRunResult,
        ResolveAgentConfigActivityInput,
        ResolveAgentPresetConfigActivityInput,
        ResolveAgentsConfigActivityInput,
        prepare_agent_run_activity,
        resolve_agent_config_activity,
        resolve_agent_preset_config_activity,
        resolve_agents_config_activity,
        resolve_custom_model_provider_config_activity,
    )
    from tracecat.agent.preset.resolver import (
        ResolvedAgentsRuntimeConfig,
        ResolvedSubagentConfig,
    )
    from tracecat.agent.preset.types import AgentPresetVersionRef
    from tracecat.agent.resources.kinds import tools_running
    from tracecat.agent.schemas import AgentOutput, RunUsage, ToolFilters
    from tracecat.agent.session.activities import (
        CreateSessionInput,
        FinalizeTurnInput,
        FinalizeTurnResult,
        LoadSessionInput,
        LoadSessionMessagesInput,
        LoadSessionResult,
        PendingToolResult,
        ReconcileToolResultsInput,
        create_session_activity,
        finalize_turn_activity,
        load_session_activity,
        load_session_messages_activity,
        reconcile_tool_results_activity,
    )
    from tracecat.agent.session.types import AgentSessionEntity
    from tracecat.agent.subagents import (
        AgentSubagentsConfig,
        ResolvedAgentsConfig,
        has_manual_tool_approvals,
    )
    from tracecat.agent.tokens import (
        InternalToolContext,
        LLMRouteClaim,
        mint_agent_otel_token,
        mint_llm_token,
        mint_mcp_token,
    )
    from tracecat.agent.tool_search import (
        count_stdio_mcp_tools,
        select_always_load_actions,
    )
    from tracecat.agent.types import (
        AgentConfig,
        ToolApproved,
        ToolDenied,
        apply_preset_overrides,
        clamp_agent_timeout_seconds,
    )
    from tracecat.agent.usage.types import LLMUsageClaim
    from tracecat.agent.workflow_config import (
        agent_config_from_payload,
        agent_config_to_payload,
        with_root_subagent_tools,
    )
    from tracecat.agent.workflow_schemas import AgentConfigPayload
    from tracecat.auth.types import Role
    from tracecat.chat.schemas import ChatMessage
    from tracecat.contexts import ctx_role
    from tracecat.dsl.common import RETRY_POLICIES
    from tracecat.dsl.workflow_logging import WorkflowRuntimeLogger
    from tracecat.executor.activities import ExecutorActivities
    from tracecat.logger import logger
    from tracecat.registry.constants import reserved_tool_namespace
    from tracecat.registry.lock.types import RegistryLock
    from tracecat.runtime.errors import RuntimeErrorClassification
    from tracecat.temporal.error_chain import iter_error_chain
    from tracecat.temporal.errors import (
        build_error_transport_detail,
        extract_error_classifications,
        raise_application_error_from_classification,
        raise_wrapped_application_error,
    )
    from tracecat.temporal.patches import DurableAgentWorkflowPatch
    from tracecat.workflow.executions.correlation import (
        build_agent_session_correlation_id,
    )
    from tracecat.workflow.executions.enums import (
        ExecutionType,
        TemporalSearchAttr,
        TriggerType,
    )
    from tracecat_ee.agent.activities import (
        AgentActivities,
        BuildAgentScopeToolDefsArgs,
        BuildAgentToolDefsArgs,
        BuildToolDefsArgs,
        BuildToolDefsResult,
        EmitSessionCancelledInputs,
        EmitSessionDoneInputs,
        EmitSessionErrorInputs,
        ExecuteRemoteMCPToolArgs,
    )
    from tracecat_ee.agent.approvals.service import ApprovalManager
    from tracecat_ee.agent.context import AgentContext
    from tracecat_ee.agent.types import AgentWorkflowID


ROOT_AGENT_SCOPE = "root"
AGENT_TOOL_DEFINITION_ERROR = "AgentToolDefinitionError"
AGENT_RUNTIME_EXECUTION_ERROR = "AgentRuntimeExecutionError"


@dataclass(frozen=True, slots=True)
class LLMRouteResolution:
    route_model: str
    claim: LLMRouteClaim


def _activity_error_message(error: ActivityError) -> str:
    cause = error.cause
    if cause is not None:
        return str(cause)
    return str(error)


def _agent_activity_classification(
    error: ActivityError,
) -> RuntimeErrorClassification:
    """Classify an untyped pre-executor activity failure at its workflow boundary."""
    if classifications := extract_error_classifications(
        error,
        include_implicit_context=False,
    ):
        classification = classifications[0]
        return classification
    cause = error.cause or error
    retryable = not (isinstance(cause, ApplicationError) and cause.non_retryable)
    return agent_preparation_failed(cause, retryable=retryable)


def _executor_activity_classification(
    error: ActivityError,
) -> RuntimeErrorClassification:
    """Classify activity transport failures that return no executor result."""
    if classifications := extract_error_classifications(
        error,
        include_implicit_context=False,
    ):
        classification = classifications[0]
        return classification
    cause = error.cause or error
    if any(
        isinstance(current, TemporalTimeoutError)
        for current in iter_error_chain(error, include_implicit_context=False)
    ):
        return agent_executor_timed_out(cause)
    return agent_executor_unclassified(cause)


def _agent_token_ttl_seconds(activity_timeout_seconds: int) -> int:
    """Cover one active turn plus the executor queue and setup window."""
    return activity_timeout_seconds + int(config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT)


def _apply_configured_timeout(
    executor_input: AgentExecutorInput,
    configured_timeout_seconds: int | None,
) -> AgentExecutorInput:
    """Pin explicit timeouts while preserving deployment-level inheritance."""
    if configured_timeout_seconds is None:
        return executor_input
    return executor_input.model_copy(
        update={"timeout_seconds": configured_timeout_seconds}
    )


def _build_approved_tool_run_input(
    *,
    tool_call: ApprovedToolCall,
    registry_lock: RegistryLock,
    workflow_id: uuid.UUID,
    run_id: uuid.UUID,
    execution_id: uuid.UUID,
    logical_time: datetime,
    agent_session_id: uuid.UUID,
    environment: str,
    tool_tunnels: dict[str, str] | None = None,
):
    action_name = normalize_mcp_tool_name(tool_call.tool_name)
    return build_run_input(
        action_name=action_name,
        args=strip_proxy_tool_metadata(tool_call.args),
        registry_lock=registry_lock,
        workflow_id=workflow_id,
        run_id=run_id,
        execution_id=execution_id,
        logical_time=logical_time,
        environment=environment,
        agent_session_id=agent_session_id,
        tool_call_id=tool_call.tool_call_id,
        tunnel=(tool_tunnels or {}).get(action_name),
    )


def _approved_user_mcp_tool_name(tool_name: str) -> str | None:
    """Resolve an approved tool call to the tool name on its user MCP server.

    Approved user MCP tool calls arrive in one of two shapes: the normalized
    approval key (``mcp.{server}.{tool}``) or the raw proxy-routed runtime name
    (``mcp__tracecat-registry__mcp__{server}__{tool}``). Both map to the
    ``mcp__{server}__{tool}`` name expected by the trusted MCP router. Returns
    None for registry actions, which execute through the executor instead.
    """
    server, _, remote_tool = tool_name.removeprefix("mcp.").partition(".")
    is_normalized_user_mcp = (
        tool_name.startswith("mcp.")
        and bool(server and remote_tool)
        and server not in (REGISTRY_MCP_SERVER_NAME, LEGACY_REGISTRY_MCP_SERVER_NAME)
    )
    if not is_normalized_user_mcp:
        action_name = normalize_mcp_tool_name(tool_name)
        if not action_name.startswith("mcp."):
            return None
        server, _, remote_tool = action_name.removeprefix("mcp.").partition(".")
        if not server or not remote_tool:
            return None
        tool_name = action_name
    return action_name_to_mcp_tool_name(tool_name)


def _approved_internal_tool_name(tool_name: str) -> str | None:
    """Resolve an approved internal or resource tool call to its router name.

    Both run in the trusted MCP server, not the registry executor; resource
    tools read their resource from the token's signed grant.
    """
    action_name = normalize_mcp_tool_name(tool_name)
    if reserved_tool_namespace(action_name) is None:
        return None
    return action_name_to_mcp_tool_name(action_name)


def _apply_tool_approvals(
    spec: AgentScopeSpec, build_result: BuildToolDefsResult
) -> None:
    """Adopt the effective approval policy computed during tool compilation."""
    if build_result.tool_approvals is not None:
        spec.config.tool_approvals = build_result.tool_approvals


def _start_remote_mcp_tool_call(
    tool_call: ApprovedToolCall,
    *,
    remote_tool_name: str,
    mcp_auth_token: str,
) -> workflow.ActivityHandle[str]:
    """Route an approved user MCP tool call through the trusted MCP router."""
    return workflow.start_activity_method(
        AgentActivities.execute_remote_mcp_tool,
        arg=ExecuteRemoteMCPToolArgs(
            mcp_auth_token=mcp_auth_token,
            tool_name=remote_tool_name,
            args=tool_call.args,
        ),
        cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        start_to_close_timeout=timedelta(
            seconds=int(config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT)
        ),
        retry_policy=RETRY_POLICIES["activity:fail_fast"],
    )


def _start_registry_tool_call(
    tool_call: ApprovedToolCall,
    *,
    registry_lock: RegistryLock,
    service_role: Role,
    logical_time: datetime,
    agent_session_id: uuid.UUID,
    environment: str,
    tool_tunnels: dict[str, str] | None = None,
) -> workflow.ActivityHandle[Any]:
    """Execute an approved registry action on the executor task queue."""
    return workflow.start_activity(
        ExecutorActivities.execute_action_activity,
        args=[
            _build_approved_tool_run_input(
                tool_call=tool_call,
                registry_lock=registry_lock,
                workflow_id=workflow.uuid4(),
                run_id=workflow.uuid4(),
                execution_id=workflow.uuid4(),
                logical_time=logical_time,
                agent_session_id=agent_session_id,
                environment=environment,
                tool_tunnels=tool_tunnels,
            ),
            service_role,
        ],
        task_queue=config.TRACECAT__EXECUTOR_QUEUE,
        cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        start_to_close_timeout=timedelta(
            seconds=int(config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT)
        ),
        heartbeat_timeout=timedelta(seconds=config.TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT)
        if config.TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT > 0
        else None,
        retry_policy=RETRY_POLICIES["activity:fail_fast"],
        priority=AGENT_TOOL_PRIORITY,
    )


_DEFAULT_DENIAL_REASON = "Tool denied by user"


def _outside_tool_policy_result(tool_call: ApprovedToolCall) -> PendingToolResult:
    """Refuse an approved call to a tool this agent was never given."""
    return PendingToolResult(
        tool_call_id=tool_call.tool_call_id,
        tool_name=tool_call.tool_name,
        tool_input=tool_call.args,
        raw_result=(
            f"Tool '{tool_call.tool_name}' is not available to this agent. "
            "It was not executed."
        ),
        is_error=True,
    )


def _denied_tool_result_text(denied_tool: DeniedToolCall) -> str:
    """Build the tool_result text the model sees for a user-denied tool call."""
    reason = denied_tool.reason.strip()
    if not reason or reason == _DEFAULT_DENIAL_REASON:
        header = "Tool denied by user (no reason given)"
    else:
        header = f"Tool denied by user: {reason}"
    return (
        f"{header}\n\n"
        f"The user explicitly reviewed this '{denied_tool.tool_name}' call and "
        "chose not to allow it. It was not executed. Do not retry it, do not "
        "call the same tool with different arguments, and do not treat this as "
        "a transient error or an accident. Acknowledge the denial and the "
        "user's reason, do not offer to retry, and wait for the user to tell "
        "you how to proceed."
    )


def _cancelled_tool_result(
    tool_call: ApprovedToolCall, *, started: bool
) -> PendingToolResult:
    """Build the error result recorded for an approved tool skipped or stopped
    by a user cancel request."""
    phase = "during" if started else "before"
    return PendingToolResult(
        tool_call_id=tool_call.tool_call_id,
        tool_name=tool_call.tool_name,
        tool_input=tool_call.args,
        raw_result=f"Tool execution cancelled by user {phase} execution",
        is_error=True,
    )


def _llm_route_for_config(
    cfg: AgentConfig,
) -> LLMRouteResolution:
    route_model = get_litellm_route_model(
        model_provider=cfg.model_provider,
        model_name=cfg.model_name,
        passthrough=cfg.passthrough,
    )
    return LLMRouteResolution(
        route_model=route_model,
        claim=LLMRouteClaim(
            model=cfg.model_name,
            provider=cfg.model_provider,
            catalog_id=cfg.catalog_id,
            base_url=cfg.base_url,
            model_settings=cfg.model_settings or {},
        ),
    )


def _subagent_litellm_route_model(alias: str, route_model: str) -> str:
    """Return a unique incoming LiteLLM model key for one subagent scope."""
    return f"{route_model}::tracecat-subagent::{alias}"


class AgentScopeSpec(BaseModel):
    """Workflow-local description of one agent tool/token scope."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    name: str
    config: AgentConfig
    internal_tool_context: InternalToolContext | None = None
    session_id: uuid.UUID | None = None
    fail_on_mcp_discovery_error: bool = False
    inherited_internal_tools: list[str] | None = Field(default=None)
    """Internal tools of the root's grant a subagent scope gets too."""
    denied_actions: list[str] | None = Field(default=None)
    """Registry actions the root withholds from a subagent scope."""

    def to_tool_defs_arg(self) -> BuildAgentScopeToolDefsArgs:
        return BuildAgentScopeToolDefsArgs(
            scope=self.name,
            tool_filters=ToolFilters(
                namespaces=self.config.namespaces,
                actions=self.config.actions,
            ),
            tool_approvals=self.config.tool_approvals,
            tool_tunnels=self.config.tool_tunnels,
            mcp_servers=self.config.mcp_servers,
            internal_tool_context=self.internal_tool_context,
            resource_bindings=self.config.resource_bindings,
            session_id=self.session_id,
            fail_on_mcp_discovery_error=self.fail_on_mcp_discovery_error,
            inherited_internal_tools=self.inherited_internal_tools,
            denied_actions=self.denied_actions,
        )


class SubagentScopeSpec(BaseModel):
    """Subagent metadata paired with its shared compile scope."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    scope: AgentScopeSpec
    resolved: ResolvedSubagentConfig


class CompiledAgentScope(BaseModel):
    """Workflow-local compiled form of one agent scope."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    spec: AgentScopeSpec
    build_result: BuildToolDefsResult
    mcp_auth_token: str
    model_route: str | None = None

    @property
    def tool_definitions(self) -> dict[str, MCPToolDefinition]:
        return self.build_result.tool_definitions


class CompiledSubagentScope(BaseModel):
    """Compiled subagent scope plus child-only runtime metadata."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    scope: CompiledAgentScope
    resolved: ResolvedSubagentConfig

    def to_sandbox_subagent(self) -> SandboxSubagentConfig:
        return SandboxSubagentConfig(
            alias=self.resolved.alias,
            description=self.resolved.description,
            prompt=self.resolved.prompt,
            max_turns=self.resolved.max_turns,
            config=SandboxAgentConfig.from_agent_config(self.scope.spec.config),
            mcp_auth_token=self.scope.mcp_auth_token,
            model_route=self.scope.model_route,
            allowed_actions=self.scope.tool_definitions,
        )


class CompiledAgentRun(BaseModel):
    """Workflow-local compiled runtime inputs for a root agent plus subagents."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    root: CompiledAgentScope
    subagents: list[CompiledSubagentScope]
    registry_lock: RegistryLock
    """Root-agent lock used by parent-workflow approval execution."""
    llm_routes: dict[str, LLMRouteClaim]

    def subagent_denied_tools(self, config: AgentConfig) -> list[str]:
        """Root pinned resource tools that run an action subagents may not."""
        denied = frozenset(config.subagent_denied_actions or ())
        if not denied:
            return []
        return tools_running(self.root.build_result.resource_grants or {}, denied)

    @property
    def sandbox_subagents(self) -> list[SandboxSubagentConfig]:
        return [subagent.to_sandbox_subagent() for subagent in self.subagents]


def _use_per_turn_agent_bindings() -> bool:
    """Accept recorded activation histories without activating new turns yet.

    Ship the session activity compatibility support to every worker first.
    The activation release can remove the is_replaying guard. Until then,
    new turns retain session bindings, including after a workflow-task replay
    without this patch marker. Histories from an activated worker retain their
    recorded branch, making this release a compatible rollback target.
    """
    return workflow.unsafe.is_replaying() and workflow.patched(
        DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN
    )


def _agents_config_from_binding(
    binding: ResolvedAgentsConfig,
) -> AgentSubagentsConfig:
    return AgentSubagentsConfig.model_validate(binding.model_dump(mode="json"))


def _preserved_agents_binding(
    load_result: LoadSessionResult,
) -> ResolvedAgentsConfig | None:
    if not load_result.found:
        return None
    if load_result.agents_binding is not None:
        return load_result.agents_binding
    if load_result.has_resume_state:
        return ResolvedAgentsConfig()
    return None


_DIRECT_CHAT_PREP_DEADLINE = timedelta(minutes=2)


class _PrepRetryMode(StrEnum):
    """Prep retry mode selected once at the start of DurableAgentWorkflow.run()."""

    UNCAPPED = "uncapped"
    DIRECT_CHAT = "direct_chat"
    BOUNDED = "bounded"


@dataclass(frozen=True, slots=True)
class _TurnCancelledInFlight:
    """A user cancel stopped the turn activity before it returned a result."""


class _CancelledBeforeDispatch(Exception):
    """A user cancel arrived before dispatch (during prep or a capacity wait)."""


@dataclass(slots=True)
class _PendingTurn:
    """A turn's dispatch input, refreshed when it waits for turn capacity."""

    executor_input: AgentExecutorInput
    compiled_run: CompiledAgentRun
    dispatched: bool = False


@workflow.defn
class DurableAgentWorkflow:
    # Instance variables initialized in run() before _run_with_agent_executor()
    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    # Set once at the start of _run_with_agent_executor(); every LLM gateway
    # token the run mints carries it.
    _llm_usage_claim: LLMUsageClaim

    @workflow.init
    def __init__(self, args: AgentWorkflowArgs):
        self.role = args.role
        ctx_role.set(args.role)
        AgentContext.set(session_id=args.agent_args.session_id)

        self._status: Literal["running", "waiting_for_results", "done"] = "running"
        self._turn: int = 0
        self.session_id = args.agent_args.session_id
        self.environment = args.environment
        self.active_stream_id = args.agent_args.active_stream_id
        self.harness_type = args.harness_type or "claude_code"
        self.agent_preset_id = args.agent_preset_id
        self.approvals = ApprovalManager(role=self.role)
        # Set when the session is linked to a channel: the run pushes updates to it.
        self.channel_run_id: uuid.UUID | None = None
        self.max_requests = args.agent_args.max_requests
        self.max_tool_calls = args.agent_args.max_tool_calls
        self._cancel_requested: bool = False
        self._cancel_reason: str | None = None
        self._executor_terminal_stream_error_emitted: bool | None = None
        self._prep_mode: _PrepRetryMode = _PrepRetryMode.BOUNDED
        self._prep_deadline: datetime | None = None
        # Turns and approved tool calls run one at a time, so no admission
        # signals are needed: nothing else in the run waits behind a probe.
        admission_logger = WorkflowRuntimeLogger().bind(
            organization_id=str(self.role.organization_id),
            session_id=str(self.session_id),
        )
        self._turn_admission = RunAdmission(
            resource=ConcurrencyResource.AGENT_TURNS, logger=admission_logger
        )
        self._tool_admission = RunAdmission(
            resource=ConcurrencyResource.TOOL_CALLS, logger=admission_logger
        )

    def _initialize_run(self) -> None:
        """Initialize fallible workflow runtime state inside the interceptor."""
        if (workspace_id := self.role.workspace_id) is None:
            raise_application_error_from_classification(agent_workflow_internal_error())
        if (organization_id := self.role.organization_id) is None:
            raise_application_error_from_classification(agent_workflow_internal_error())
        self.workspace_id = workspace_id
        self.organization_id = organization_id

    def _initialize_prep_mode(self, args: AgentWorkflowArgs) -> None:
        """Choose prep retry mode once at the start of run().

        - DSL children (`source_wf_exec_id is not None`) and trigger-started
          runs (`bool(args.trigger_chain)`): uncapped platform retries so
          transient DB/registry faults never fail automated runs.
        - Direct interactive chat (`parent is None` and no trigger): 2-minute
          shared prep deadline with immediate `request_cancel` interruption.
        - Case-comment children (all other child runs): preserve bounded retry
          policies so parent failure handling runs on exhausted retries.
        """
        if args.source_wf_exec_id is not None or args.trigger_chain:
            self._prep_mode = _PrepRetryMode.UNCAPPED
        elif workflow.info().parent is None:
            self._prep_mode = _PrepRetryMode.DIRECT_CHAT
            self._prep_deadline = workflow.now() + _DIRECT_CHAT_PREP_DEADLINE
        else:
            self._prep_mode = _PrepRetryMode.BOUNDED

    async def _execute_prep[ArgT, ResultT](
        self,
        activity_fn: Callable[[ArgT], Awaitable[ResultT]],
        arg: ArgT,
        *,
        start_to_close_timeout: timedelta,
        bounded_retry_policy: RetryPolicy,
        fresh_timeout: timedelta | None = None,
    ) -> ResultT:
        """Execute a prep read activity under the run's prep retry mode."""
        if self._prep_mode is _PrepRetryMode.BOUNDED:
            return await workflow.execute_activity(
                activity_fn,
                arg,
                start_to_close_timeout=start_to_close_timeout,
                retry_policy=bounded_retry_policy,
            )

        if not workflow.patched(DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL):
            retry_policy = (
                RETRY_POLICIES["activity:platform_retry"]
                if self._prep_mode is _PrepRetryMode.UNCAPPED
                else bounded_retry_policy
            )
            return await workflow.execute_activity(
                activity_fn,
                arg,
                start_to_close_timeout=start_to_close_timeout,
                retry_policy=retry_policy,
            )

        if self._cancel_requested:
            raise _CancelledBeforeDispatch()

        schedule_to_close_timeout: timedelta | None = None
        if self._prep_mode is _PrepRetryMode.DIRECT_CHAT:
            if fresh_timeout is not None:
                schedule_to_close_timeout = fresh_timeout
            else:
                deadline = self._prep_deadline
                assert deadline is not None
                remaining = deadline - workflow.now()
                if remaining <= timedelta(0):
                    raise_application_error_from_classification(
                        agent_preparation_failed(retryable=True)
                    )
                schedule_to_close_timeout = remaining

        handle = workflow.start_activity(
            activity_fn,
            arg,
            start_to_close_timeout=start_to_close_timeout,
            schedule_to_close_timeout=schedule_to_close_timeout,
            retry_policy=RETRY_POLICIES["activity:platform_retry"],
            cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL,
        )
        # ActivityHandle is an asyncio.Task subclass, so .done() is valid.
        # Neither wait_condition nor .done() emits history commands; only
        # handle.cancel() emits RequestCancelActivityTask (patch-gated above).
        await workflow.wait_condition(lambda: handle.done() or self._cancel_requested)
        if not handle.done():
            handle.cancel()
        try:
            result = await handle
        except ActivityError as e:
            if self._cancel_requested and isinstance(e.cause, TemporalCancelledError):
                raise _CancelledBeforeDispatch() from None
            raise
        if self._cancel_requested:
            raise _CancelledBeforeDispatch()
        return result

    def _upsert_tracecat_search_attributes(self) -> None:
        """Ensure direct agent runs have core Tracecat search attributes.

        For workflows started with existing Tracecat attributes (e.g. DSL child
        workflows), this only fills missing keys from role/defaults and does
        not overwrite existing values.
        """
        search_attributes = (
            workflow.info().typed_search_attributes or TypedSearchAttributes.empty
        )
        updates = []

        if search_attributes.get(TemporalSearchAttr.TRIGGER_TYPE.key) is None:
            updates.append(
                TemporalSearchAttr.TRIGGER_TYPE.key.value_set(TriggerType.MANUAL.value)
            )
        if search_attributes.get(TemporalSearchAttr.EXECUTION_TYPE.key) is None:
            updates.append(
                TemporalSearchAttr.EXECUTION_TYPE.key.value_set(
                    ExecutionType.PUBLISHED.value
                )
            )
        if (
            search_attributes.get(TemporalSearchAttr.TRIGGERED_BY_USER_ID.key) is None
            and self.role.user_id is not None
        ):
            updates.append(
                TemporalSearchAttr.TRIGGERED_BY_USER_ID.key.value_set(
                    str(self.role.user_id)
                )
            )
        if (
            search_attributes.get(TemporalSearchAttr.WORKSPACE_ID.key) is None
            and self.role.workspace_id is not None
        ):
            updates.append(
                TemporalSearchAttr.WORKSPACE_ID.key.value_set(
                    str(self.role.workspace_id)
                )
            )
        if search_attributes.get(TemporalSearchAttr.CORRELATION_ID.key) is None:
            updates.append(
                TemporalSearchAttr.CORRELATION_ID.key.value_set(
                    build_agent_session_correlation_id(self.session_id)
                )
            )

        if updates:
            workflow.upsert_search_attributes(updates)

    async def _apply_custom_model_provider_config(
        self,
        cfg: AgentConfig,
    ) -> None:
        if not is_gateway_provider(cfg.model_provider):
            return
        result = await workflow.execute_activity(
            resolve_custom_model_provider_config_activity,
            args=(self.role, cfg.catalog_id, False, cfg.model_provider),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
        )
        cfg.base_url = result.base_url
        cfg.passthrough = result.passthrough
        if result.model_name:
            cfg.model_name = result.model_name
        logger.info(
            "Applied gateway provider runtime config",
            provider=cfg.model_provider,
            passthrough=cfg.passthrough,
            has_model_name_override=result.model_name is not None,
            has_base_url=bool(cfg.base_url),
        )

    def _config_source(
        self, args: AgentWorkflowArgs
    ) -> AgentPresetRef | AgentConfigPayload:
        if args.preset_run:
            if args.agent_preset_version_id is not None:
                return AgentPresetRef(preset_version_id=args.agent_preset_version_id)
            return AgentPresetRef(
                preset_slug=args.agent_args.preset_slug,
                preset_version=args.agent_args.preset_version,
            )
        if (config := args.agent_args.config) is None:
            raise_application_error_from_classification(invalid_agent_configuration())
        payload = agent_config_to_payload(config)
        if payload.preset_id is None:
            # Legacy: inline configs built before named keys lack the preset id.
            payload = payload.model_copy(update={"preset_id": args.agent_preset_id})
        return payload

    async def _resolve_config(
        self,
        source: AgentPresetRef | AgentConfigPayload,
    ) -> AgentConfig:
        if workflow.patched(DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG):
            # Local: runs on this worker, so a rolling deploy never misses it.
            payload = await workflow.execute_local_activity(
                resolve_agent_config_activity,
                ResolveAgentConfigActivityInput(
                    role=self.role,
                    source=source,
                    environment=self.environment,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RETRY_POLICIES["activity:fail_slow"],
            )
        elif isinstance(source, AgentPresetRef):
            payload = await workflow.execute_activity(
                resolve_agent_preset_config_activity,
                ResolveAgentPresetConfigActivityInput(
                    role=self.role, **source.model_dump()
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
            )
        else:
            # Pre-patch histories ran inline configs as given.
            payload = source
        return agent_config_from_payload(payload)

    async def _build_config(self, args: AgentWorkflowArgs) -> AgentConfig:
        source = self._config_source(args)
        cfg = await self._resolve_config(source)
        if isinstance(source, AgentPresetRef):
            # When using a preset, the 'config' in args acts as an override layer
            cfg = apply_preset_overrides(cfg, args.agent_args.config)

        await self._apply_custom_model_provider_config(cfg)
        return cfg

    async def _prepare_agent_run(
        self,
        args: AgentWorkflowArgs,
    ) -> tuple[AgentConfig, PrepareAgentRunResult]:
        source = self._config_source(args)
        # Runs on the workflow's default task queue (same as load_session_activity
        # and resolve_agents_config_activity). Platform failures retry uncapped
        # for DSL children, up to the 2m shared deadline (with cancel race) for
        # direct chat, and under activity:retry_rollout for case-comment children.
        prep_result = await self._execute_prep(
            prepare_agent_run_activity,
            PrepareAgentRunActivityInput(
                role=self.role,
                source=source,
                session_id=self.session_id,
                parent_preset_id=args.agent_preset_id,
                parent_slug=args.agent_args.preset_slug,
                environment=self.environment,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
        )
        cfg = agent_config_from_payload(prep_result.config)
        if isinstance(source, AgentPresetRef):
            # When using a preset, the 'config' in args acts as an override layer
            cfg = apply_preset_overrides(cfg, args.agent_args.config)
        return cfg, prep_result

    async def _resolve_agents_config(
        self,
        args: AgentWorkflowArgs,
        cfg: AgentConfig,
        *,
        agents: AgentSubagentsConfig | None = None,
        follow_latest_versions: bool | None = None,
    ) -> ResolvedAgentsRuntimeConfig:
        agents_config = agents if agents is not None else cfg.agents
        if not agents_config.subagents:
            return ResolvedAgentsRuntimeConfig()
        return await self._execute_prep(
            resolve_agents_config_activity,
            ResolveAgentsConfigActivityInput(
                role=self.role,
                agents=agents_config,
                parent_preset_id=args.agent_preset_id,
                parent_slug=args.agent_args.preset_slug,
                follow_latest_versions=follow_latest_versions,
                environment=self.environment,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            bounded_retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
        )

    def _mint_scope_mcp_token(
        self,
        *,
        build_result: BuildToolDefsResult,
        scope_config: AgentConfig | None = None,
        internal_tool_context: InternalToolContext | None = None,
        ttl_seconds: int | None = None,
    ) -> str:
        info = workflow.info()
        always_load_actions: list[str] = []
        if scope_config is not None:
            stdio_count = count_stdio_mcp_tools(scope_config.mcp_servers)
            mcp_tool_count = (
                None
                if stdio_count is None
                else len(build_result.tool_definitions) + stdio_count
            )
            always_load_actions = select_always_load_actions(
                model_provider=scope_config.model_provider,
                model_name=scope_config.model_name,
                mcp_tool_count=mcp_tool_count,
                explicit_actions=scope_config.actions,
                available_tools=build_result.tool_definitions.keys(),
            )
        return mint_mcp_token(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            user_id=self.role.user_id,
            allowed_actions=build_result.allowed_actions(),
            session_id=self.session_id,
            environment=self.environment,
            parent_agent_workflow_id=info.workflow_id,
            parent_agent_run_id=info.run_id,
            user_mcp_servers=build_result.user_mcp_claims,
            allowed_internal_tools=build_result.allowed_internal_tools,
            internal_tool_context=internal_tool_context,
            registry_lock=build_result.registry_lock,
            tool_tunnels=build_result.tool_tunnels,
            resource_grants=build_result.resource_grants,
            always_load_actions=always_load_actions,
            ttl_seconds=ttl_seconds,
        )

    def _remint_scope_tokens(
        self,
        compiled_run: CompiledAgentRun,
        *,
        internal_tool_context: InternalToolContext | None,
        ttl_seconds: int | None,
    ) -> CompiledAgentRun:
        root = compiled_run.root.model_copy(
            update={
                "mcp_auth_token": self._mint_scope_mcp_token(
                    scope_config=compiled_run.root.spec.config,
                    build_result=compiled_run.root.build_result,
                    internal_tool_context=internal_tool_context,
                    ttl_seconds=ttl_seconds,
                )
            }
        )
        subagents = [
            subagent.model_copy(
                update={
                    "scope": subagent.scope.model_copy(
                        update={
                            "mcp_auth_token": self._mint_scope_mcp_token(
                                scope_config=subagent.scope.spec.config,
                                build_result=subagent.scope.build_result,
                                ttl_seconds=ttl_seconds,
                            )
                        }
                    )
                }
            )
            for subagent in compiled_run.subagents
        ]
        return compiled_run.model_copy(update={"root": root, "subagents": subagents})

    async def _compile_agent_run(
        self,
        *,
        cfg: AgentConfig,
        subagents: list[ResolvedSubagentConfig],
        internal_tool_context: InternalToolContext | None,
        token_ttl_seconds: int | None,
        skip_gateway_provider_activity: bool = False,
    ) -> CompiledAgentRun:
        root_spec = AgentScopeSpec(
            name=ROOT_AGENT_SCOPE,
            config=cfg,
            internal_tool_context=internal_tool_context,
            session_id=self.session_id,
        )
        if not workflow.patched(DurableAgentWorkflowPatch.BUILD_AGENT_TOOL_DEFINITIONS):
            try:
                legacy_build_result = await workflow.execute_activity_method(
                    AgentActivities.build_tool_definitions,
                    arg=BuildToolDefsArgs(
                        role=self.role,
                        tool_filters=ToolFilters(
                            namespaces=cfg.namespaces,
                            actions=cfg.actions,
                        ),
                        tool_approvals=cfg.tool_approvals,
                        tool_tunnels=cfg.tool_tunnels,
                        mcp_servers=cfg.mcp_servers,
                        internal_tool_context=internal_tool_context,
                        session_id=self.session_id,
                    ),
                    start_to_close_timeout=timedelta(seconds=120),
                    retry_policy=RETRY_POLICIES["activity:fail_fast"],
                )
            except ActivityError as e:
                if isinstance(e.cause, ApplicationError):
                    raise e.cause from e
                raise

            _apply_tool_approvals(root_spec, legacy_build_result)
            root_scope = CompiledAgentScope(
                spec=root_spec,
                build_result=legacy_build_result,
                mcp_auth_token=self._mint_scope_mcp_token(
                    scope_config=root_spec.config,
                    build_result=legacy_build_result,
                    internal_tool_context=internal_tool_context,
                    ttl_seconds=token_ttl_seconds,
                ),
            )
            return CompiledAgentRun(
                root=root_scope,
                subagents=[],
                registry_lock=legacy_build_result.registry_lock,
                llm_routes={},
            )

        subagent_specs: list[SubagentScopeSpec] = []
        scope_specs = [root_spec]
        for resolved_subagent in subagents:
            child_cfg = agent_config_from_payload(resolved_subagent.config)
            if has_manual_tool_approvals(child_cfg.tool_approvals):
                raise_application_error_from_classification(
                    invalid_agent_configuration()
                )
            if not skip_gateway_provider_activity:
                await self._apply_custom_model_provider_config(child_cfg)
            child_cfg = with_root_subagent_tools(child_cfg, cfg)
            scope_spec = AgentScopeSpec(
                name=resolved_subagent.alias,
                config=child_cfg,
                fail_on_mcp_discovery_error=True,
                inherited_internal_tools=cfg.subagent_internal_tools,
                denied_actions=cfg.subagent_denied_actions,
            )
            subagent_specs.append(
                SubagentScopeSpec(
                    scope=scope_spec,
                    resolved=resolved_subagent,
                )
            )
            scope_specs.append(scope_spec)

        try:
            build_result = await workflow.execute_activity_method(
                AgentActivities.build_agent_tool_definitions,
                arg=BuildAgentToolDefsArgs(
                    role=self.role,
                    scopes=[spec.to_tool_defs_arg() for spec in scope_specs],
                ),
                start_to_close_timeout=timedelta(
                    seconds=120 * max(1, len(scope_specs))
                ),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except ActivityError as e:
            if isinstance(e.cause, ApplicationError):
                raise e.cause from e
            raise

        root_build_result = build_result.scopes.get(ROOT_AGENT_SCOPE)
        if root_build_result is None:
            raise_application_error_from_classification(
                agent_preparation_failed(retryable=False)
            )

        _apply_tool_approvals(root_spec, root_build_result)
        root_scope = CompiledAgentScope(
            spec=root_spec,
            build_result=root_build_result,
            mcp_auth_token=self._mint_scope_mcp_token(
                scope_config=root_spec.config,
                build_result=root_build_result,
                internal_tool_context=internal_tool_context,
                ttl_seconds=token_ttl_seconds,
            ),
        )
        compiled_subagents: list[CompiledSubagentScope] = []
        llm_routes: dict[str, LLMRouteClaim] = {}

        for subagent_spec in subagent_specs:
            scope_spec = subagent_spec.scope
            child_build_result = build_result.scopes.get(scope_spec.name)
            if child_build_result is None:
                raise_application_error_from_classification(
                    agent_preparation_failed(retryable=False)
                )
            if has_manual_tool_approvals(child_build_result.tool_approvals):
                raise_application_error_from_classification(
                    invalid_agent_configuration()
                )
            _apply_tool_approvals(scope_spec, child_build_result)
            route_resolution = _llm_route_for_config(
                scope_spec.config,
            )
            scoped_route_model = _subagent_litellm_route_model(
                scope_spec.name,
                route_resolution.route_model,
            )
            binding = subagent_spec.resolved.binding
            llm_routes[scoped_route_model] = route_resolution.claim.model_copy(
                update={
                    "agent_preset": AgentPresetVersionRef(
                        preset_id=binding.preset_id,
                        preset_version_id=binding.preset_version_id,
                    )
                }
            )

            compiled_subagents.append(
                CompiledSubagentScope(
                    scope=CompiledAgentScope(
                        spec=scope_spec,
                        build_result=child_build_result,
                        mcp_auth_token=self._mint_scope_mcp_token(
                            scope_config=scope_spec.config,
                            build_result=child_build_result,
                            ttl_seconds=token_ttl_seconds,
                        ),
                        model_route=scoped_route_model,
                    ),
                    resolved=subagent_spec.resolved,
                )
            )

        return CompiledAgentRun(
            root=root_scope,
            subagents=compiled_subagents,
            registry_lock=root_build_result.registry_lock,
            llm_routes=llm_routes,
        )

    @workflow.run
    async def run(self, args: AgentWorkflowArgs) -> AgentOutput:
        """Run the agent until completion. The agent will call tools until it needs human approval."""
        self._initialize_run()
        self._initialize_prep_mode(args)

        try:
            if workflow.patched(
                DurableAgentWorkflowPatch.UPSERT_TRACECAT_SEARCH_ATTRIBUTES
            ):
                self._upsert_tracecat_search_attributes()
            logger.debug("DurableAgentWorkflow run", harness_type=self.harness_type)
            logger.debug("AGENT CONTEXT", agent_context=AgentContext.get())
            if workflow.unsafe.is_replaying():
                logger.debug("Workflow is replaying")
            else:
                logger.debug(
                    "Starting agent",
                    prompt_length=len(args.agent_args.user_prompt),
                )

            if workflow.patched(DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES):
                # Record the binding-preservation patch alongside batched prep so
                # histories carry the active binding contract while skipping the
                # separate legacy prep activities. Keep _use_per_turn_agent_bindings()
                # inside _run_with_agent_executor() (after _build_config) so replays
                # of activated RESOLVE_AGENTS_PER_TURN histories with a remote
                # root/gateway config activity still encounter that patch in its
                # original workflow task.
                workflow.patched(
                    DurableAgentWorkflowPatch.PRESERVE_RESUMED_AGENT_BINDINGS
                )
                cfg, prep_result = await self._prepare_agent_run(args)
                # Success needs no write: last_error was already cleared at turn
                # start, and last_error is the only persisted run-outcome signal.
                return await self._run_with_agent_executor(
                    args,
                    cfg,
                    prep_result=prep_result,
                )

            cfg = await self._build_config(args)
            # Success needs no write: last_error was already cleared at turn
            # start, and last_error is the only persisted run-outcome signal.
            return await self._run_with_agent_executor(args, cfg)
        except _CancelledBeforeDispatch:
            return await self._cancelled_turn_output(
                AgentExecutorResult(
                    success=True,
                    cancelled=True,
                    cancelled_reason=self._cancel_reason or "user_cancel",
                ),
                workflow.info(),
                emit_cancelled=True,
            )
        except ActivityError as e:
            if is_cancelled_exception(e):
                raise
            classification = _agent_activity_classification(e)
            # Pre-stream failure: persist last_error and stream it (the loopback
            # was not yet wired up to surface it inline).
            await self._finalize_session_error(
                classification.message,
                should_stream=workflow.patched(
                    DurableAgentWorkflowPatch.EMIT_PRE_STREAM_SESSION_ERRORS
                ),
            )
            raise_wrapped_application_error(
                e,
                fallback_classification=classification,
                include_implicit_context=False,
            )
        except ApplicationError as e:
            classifications = extract_error_classifications(
                e,
                include_implicit_context=False,
            )
            classification = (
                classifications[0]
                if classifications
                else agent_preparation_failed(e, retryable=not e.non_retryable)
            )
            # Runtime errors stream inline via the loopback, so persist-only.
            # Pre-stream errors (tool-definition / pre-runtime) stream too.
            should_stream = (
                not self._executor_terminal_stream_error_emitted
                if self._executor_terminal_stream_error_emitted is not None
                else e.type == AGENT_TOOL_DEFINITION_ERROR
                or (
                    e.type != AGENT_RUNTIME_EXECUTION_ERROR
                    and workflow.patched(
                        DurableAgentWorkflowPatch.EMIT_PRE_STREAM_SESSION_ERRORS
                    )
                )
            )
            await self._finalize_session_error(
                classification.message,
                should_stream=should_stream,
            )
            raise_wrapped_application_error(
                e,
                fallback_classification=classification,
                include_implicit_context=False,
            )
        except Exception as e:
            if is_cancelled_exception(e):
                raise
            # This is an intentional invariant fallback for workflow-owned code.
            # Executor and activity failures are classified at narrower boundaries.
            classification = agent_workflow_internal_error(e)
            await self._finalize_session_error(
                classification.message,
                should_stream=workflow.patched(
                    DurableAgentWorkflowPatch.EMIT_PRE_STREAM_SESSION_ERRORS
                ),
            )
            raise_application_error_from_classification(classification)
        finally:
            # Terminal boundary only: approval-pause awaits inside the executor
            # loop and never reaches here. Clear the active-turn pointers so the
            # mid-turn DB filter releases the final rows and reconnect -> 204.
            # The v2 patch folds Redis END into finalize_turn_activity. The
            # legacy branch preserves histories that recorded a standalone END,
            # with or without pointer cleanup, while the activity-result fallback
            # covers a v2 workflow whose task is picked up by a pre-v2 worker.
            terminal_stream_id = self.active_stream_id
            if workflow.patched(DurableAgentWorkflowPatch.FINALIZE_TURN_WITH_END):
                await self._finalize_turn(
                    terminal_stream_id,
                    emit_terminal_done=True,
                )
            else:
                if workflow.patched(DurableAgentWorkflowPatch.FINALIZE_TURN):
                    await self._finalize_turn(None, emit_terminal_done=False)
                await self._emit_terminal_done(terminal_stream_id)

    async def _finalize_turn(
        self,
        active_stream_id: uuid.UUID | None,
        *,
        emit_terminal_done: bool,
    ) -> None:
        """Finalize terminal state and bridge workers without combined support."""
        # Use the workflow-id token (same as the persisted curr_run_id), not
        # args.agent_args.curr_run_id, which is None for DSL/workflow callers and
        # would skip cleanup. workflow.info() is replay-safe.
        run_id = AgentWorkflowID.from_workflow_id(
            workflow.info().workflow_id
        ).session_id
        updates: list[RunUpdate] = []
        if self.channel_run_id is not None:
            # Closes an approval message the turn left open (a cancelled wait).
            updates = [
                *self.approvals.take_unpushed_decision(),
                TurnFinished(session_id=self.session_id, run_id=self.channel_run_id),
            ]
        try:
            result: FinalizeTurnResult | None = await workflow.execute_activity(
                finalize_turn_activity,
                FinalizeTurnInput(
                    role=self.role,
                    session_id=self.session_id,
                    run_id=run_id,
                    active_stream_id=active_stream_id,
                    emit_terminal_done=emit_terminal_done,
                    channel_updates=updates,
                ),
                # Preserve the two former 10-second operation budgets when DB
                # cleanup and Redis completion run inside one activity.
                start_to_close_timeout=timedelta(
                    seconds=20 if emit_terminal_done else 10
                )
                + push_budget(updates),
                # Retry-safe: pointer cleanup is compare-and-clear by run_id,
                # clients tolerate a duplicate END, and pushing is idempotent.
                retry_policy=RETRY_POLICIES["activity:fail_slow"],
            )
        except ActivityError as exc:
            logger.warning(
                "Failed to finalize agent turn",
                session_id=str(self.session_id),
                run_id=str(run_id),
                active_stream_id=str(active_stream_id),
                error=str(exc),
            )
            return

        if emit_terminal_done and (result is None or not result.terminal_done_emitted):
            await self._emit_terminal_done(active_stream_id)

    async def _finalize_session_error(
        self, message: str, *, should_stream: bool
    ) -> None:
        """Persist last_error (and optionally stream it) on terminal failure.

        Replay-gated and best-effort: the activity swallows its own persistence
        failures, and we guard the schedule so finalizing never masks the
        agent's real error or aborts the workflow's own error propagation.
        """
        if not workflow.patched(DurableAgentWorkflowPatch.PERSIST_SESSION_ERROR):
            # Pre-patch histories kept their original pre-stream-only behavior,
            # so preserve that command shape on replay.
            if not should_stream:
                return
        try:
            await workflow.execute_activity_method(
                AgentActivities.emit_session_error,
                EmitSessionErrorInputs(
                    role=self.role,
                    session_id=self.session_id,
                    workspace_id=self.workspace_id,
                    message=message,
                    # Chat turns pin a per-turn stream ID; the client reads that
                    # stream, so the error/done markers must land there.
                    # None falls back to the per-session key for non-chat turns.
                    active_stream_id=self.active_stream_id,
                    should_stream=should_stream,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except ActivityError as emit_error:
            logger.warning(
                "Failed to finalize terminal agent session error",
                session_id=self.session_id,
                error=str(emit_error),
            )

    async def _emit_session_cancelled(
        self,
        *,
        emit_stream: bool,
        interrupted_tool_call_ids: list[str] | None = None,
    ) -> None:
        """Record the cancelled turn (timeline marker + optional stream notice).

        The activity always persists the cancelled-marker history row so the
        divider survives DB reloads. Stream emission depends on the cancel
        path: cancellation during the mid-turn executor activity flows through
        the loopback handler, which emits the stream notice itself
        (``emit_stream=False`` here); cancelling while waiting on approval
        decisions never starts (or has already finished) that activity, so the
        workflow must emit the notice too (``emit_stream=True``).
        """
        try:
            await workflow.execute_activity_method(
                AgentActivities.emit_session_cancelled,
                EmitSessionCancelledInputs(
                    role=self.role,
                    session_id=self.session_id,
                    workspace_id=self.workspace_id,
                    reason=self._cancel_reason or "user_cancel",
                    # Chat turns pin a per-turn stream ID; the client reads that
                    # stream, so the cancelled/done markers must land there.
                    # None falls back to the per-session key for non-chat turns.
                    active_stream_id=self.active_stream_id,
                    emit_stream=emit_stream,
                    interrupted_tool_call_ids=interrupted_tool_call_ids,
                    # Pin the marker to this run explicitly: the session row's
                    # curr_run_id may already point at a newer turn by the time
                    # this cancelled workflow finalizes.
                    curr_run_id=AgentWorkflowID.from_workflow_id(
                        workflow.info().workflow_id
                    ).session_id,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except ActivityError as emit_error:
            logger.warning(
                "Failed to emit agent session cancelled notice",
                session_id=self.session_id,
                error=str(emit_error),
            )

    async def _emit_terminal_done(self, active_stream_id: uuid.UUID | None) -> None:
        """Close the stream for legacy histories or a legacy-worker fallback."""
        try:
            await workflow.execute_activity_method(
                AgentActivities.emit_session_done,
                EmitSessionDoneInputs(
                    role=self.role,
                    session_id=self.session_id,
                    workspace_id=self.workspace_id,
                    active_stream_id=active_stream_id,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                # Retry-safe: an ambiguous failure may append a duplicate END,
                # which clients already tolerate.
                retry_policy=RETRY_POLICIES["activity:fail_slow"],
            )
        except ActivityError as emit_error:
            logger.warning(
                "Failed to emit terminal agent stream done",
                session_id=self.session_id,
                active_stream_id=str(active_stream_id),
                error=str(emit_error),
            )

    async def _pause_for_approval(self, result: AgentExecutorResult) -> None:
        """Persist and push the requests, then close the UI segment."""
        logger.info("Agent waiting for approval", session_id=self.session_id)
        if result.approval_items:
            request_metadata = {
                item.id: item.metadata
                for item in result.approval_items
                if item.metadata
            }
            # Persist approval requests to DB (atomic with chat messages)
            await self.approvals.prepare(
                result.approval_items,
                request_metadata=request_metadata,
                push_to=self.channel_run_id,
                agent_preset_id=self.agent_preset_id,
            )
        await self._emit_approval_pause_done()

    async def _resolve_approvals(
        self, result: AgentExecutorResult, info: workflow.Info
    ) -> AgentOutput | None:
        """Record and push the decisions; output only if cancelled."""
        if self._cancel_requested:
            logger.info(
                "Agent turn cancelled while waiting for approval",
                session_id=self.session_id,
                reason=self._cancel_reason,
            )
            self.approvals.set(
                {
                    item.id: ToolDenied(message="Cancelled while waiting for approval")
                    for item in result.approval_items or []
                }
            )
            # Finalize pushes the decision, so Stop reaches the UI first.
            await self.approvals.handle_decisions(push=False)
            return await self._cancelled_turn_output(result, info, emit_cancelled=True)
        # Persist approval decisions to DB (atomic with chat messages)
        await self.approvals.handle_decisions()
        if self._cancel_requested:
            logger.info(
                "Agent turn cancelled after approval decisions",
                session_id=self.session_id,
                reason=self._cancel_reason,
            )
            return await self._cancelled_turn_output(result, info, emit_cancelled=True)
        return None

    async def _emit_approval_pause_done(self) -> None:
        """Close the approval-pause stream after approval rows are durable."""
        try:
            await workflow.execute_activity_method(
                AgentActivities.emit_session_done,
                EmitSessionDoneInputs(
                    role=self.role,
                    session_id=self.session_id,
                    workspace_id=self.workspace_id,
                    active_stream_id=self.active_stream_id,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except ActivityError as emit_error:
            logger.warning(
                "Failed to emit approval-pause stream done",
                session_id=self.session_id,
                error=str(emit_error),
            )

    @workflow.update
    def set_approvals(self, submission: WorkflowApprovalSubmission) -> bool:
        submission = WorkflowApprovalSubmission.model_validate(submission)
        logger.info(
            "Setting approvals",
            approvals=submission.approvals,
            approved_by=submission.approved_by,
            new_stream_id=str(submission.new_stream_id)
            if submission.new_stream_id
            else None,
        )
        self.approvals.set(
            submission.approvals,
            approved_by=submission.approved_by,
            decision_metadata=submission.decision_metadata,
        )
        # This synchronous handler cannot resume mid-update, and new_stream_id is
        # the compatibility gate (pre-rotation updates omit it). Keep the pointer
        # mutation last so a failed ApprovalManager.set cannot partially rotate to
        # a definitively rejected continuation attempt.
        if submission.new_stream_id is not None:
            self.active_stream_id = submission.new_stream_id
        return self.approvals.is_ready()

    @set_approvals.validator
    def validate_set_approvals(self, submission: WorkflowApprovalSubmission) -> None:
        """Ensure all expected tool approvals are provided."""
        submission = WorkflowApprovalSubmission.model_validate(submission)
        logger.info(
            "Validating approvals update",
            approvals=list(submission.approvals.keys()),
            approved_by=submission.approved_by,
        )
        self.approvals.validate_responses(submission.approvals)
        if submission.decision_metadata:
            unexpected_metadata_ids = set(submission.decision_metadata) - set(
                submission.approvals
            )
            if unexpected_metadata_ids:
                raise ValueError(
                    "Received decision metadata for unknown tool calls: "
                    + ", ".join(sorted(unexpected_metadata_ids))
                )

    @workflow.update
    def request_cancel(self, request: WorkflowCancelRequest) -> None:
        logger.info(
            "Agent cancellation requested",
            session_id=self.session_id,
            reason=request.reason,
        )
        if self._cancel_reason is None:
            self._cancel_reason = request.reason
        self._cancel_requested = True

    @request_cancel.validator
    def validate_request_cancel(self, request: WorkflowCancelRequest) -> None:
        WorkflowCancelRequest.model_validate(request)

    async def _run_with_agent_executor(
        self,
        args: AgentWorkflowArgs,
        cfg: AgentConfig,
        *,
        prep_result: PrepareAgentRunResult | None = None,
    ) -> AgentOutput:
        """Run the agent through the executor activity.

        This path:
        1. Resolves tool definitions from registry
        2. Loads session history from DB (for resume)
        3. Mints JWT/LLM gateway tokens
        4. Calls run_agent_activity, which dispatches one runtime turn
        5. Persists session history after execution
        6. Handles approval requests
        """
        logger.info("Running agent executor", session_id=self.session_id)

        timeout_seconds = clamp_agent_timeout_seconds(args.agent_args.timeout_seconds)
        activity_timeout_seconds = (
            timeout_seconds + AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS
        )
        token_ttl_seconds = _agent_token_ttl_seconds(activity_timeout_seconds)

        # Persist the workflow-id UUID token used to start this execution so
        # approval continuation can target the exact live workflow later.
        curr_run_id = AgentWorkflowID.from_workflow_id(
            workflow.info().workflow_id
        ).session_id
        self._llm_usage_claim = LLMUsageClaim(
            run_id=curr_run_id,
            user_id=resolve_prompt_author_id(
                author_id=args.agent_args.author_id,
                origin=args.agent_args.origin,
                from_session_id=args.agent_args.from_session_id,
                role=self.role,
            ),
            agent_preset_id=args.agent_preset_id,
            agent_preset_version_id=args.agent_preset_version_id,
            entity_type=args.entity_type,
            entity_id=args.entity_id,
        )
        load_result: LoadSessionResult | None = None
        if prep_result is not None:
            resolve_agents_per_turn = False
            load_result = prep_result.session
            agents_result = prep_result.agents
        else:
            resolve_agents_per_turn = _use_per_turn_agent_bindings()
            if resolve_agents_per_turn:
                # Each workflow is a new turn. The resolution activity result in
                # this workflow's history freezes its configuration, including
                # approval continuation; session history does not pin dependencies.
                agents_result = await self._resolve_agents_config(args, cfg)
            elif workflow.patched(
                DurableAgentWorkflowPatch.PRESERVE_RESUMED_AGENT_BINDINGS
            ):
                # Load session topology before resolving agents. A resumed session's
                # stored binding is the stable runtime contract, even if the preset
                # now follows a newer child version.
                load_result = await self._execute_prep(
                    load_session_activity,
                    LoadSessionInput(role=self.role, session_id=self.session_id),
                    start_to_close_timeout=timedelta(seconds=30),
                    bounded_retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
                )
                if preserved_binding := _preserved_agents_binding(load_result):
                    agents_result = await self._resolve_agents_config(
                        args,
                        cfg,
                        agents=_agents_config_from_binding(preserved_binding),
                        follow_latest_versions=False,
                    )
                else:
                    agents_result = await self._resolve_agents_config(args, cfg)
            else:
                agents_result = await self._resolve_agents_config(args, cfg)

        # Create or get the AgentSession - idempotent, safe to call on resume
        # Persist the active workflow token as curr_run_id for approval lookups.
        create_result = await workflow.execute_activity(
            create_session_activity,
            CreateSessionInput(
                role=self.role,
                session_id=self.session_id,
                require_existing=args.continue_existing_session,
                title=args.title,
                created_by=self.role.user_id,
                entity_type=args.entity_type,
                entity_id=args.entity_id,
                tools=args.tools,
                agent_preset_id=args.agent_preset_id,
                agent_preset_version_id=args.agent_preset_version_id,
                agents_binding=agents_result.to_agents_binding(),
                enforce_session_agents_binding=not resolve_agents_per_turn,
                harness_type=HarnessType(self.harness_type),
                curr_run_id=curr_run_id,
                prompt_run_id=args.prompt_run_id,
                trigger_chain=args.trigger_chain,
                source_wf_exec_id=args.source_wf_exec_id,
                initial_user_prompt=(
                    args.agent_args.user_prompt
                    if isinstance(args.agent_args.user_prompt, str)
                    else None
                ),
            ),
            start_to_close_timeout=timedelta(seconds=30) + TURN_START_PUSH_BUDGET,
            retry_policy=RETRY_POLICIES["activity:fail_fast"],
        )
        if not create_result.success:
            raise_application_error_from_classification(
                agent_session_initialization_failed(retryable=True)
            )
        if create_result.channel_linked:
            self.channel_run_id = curr_run_id

        # Build internal tool context for builder assistant sessions
        internal_tool_context: InternalToolContext | None = None
        if args.entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER:
            internal_tool_context = InternalToolContext(
                preset_id=args.entity_id,
                entity_type="agent_preset_builder",
            )

        # Resolve root and subagent tool definitions in one activity, while
        # preserving partitioned outputs for scope-specific tokens and tools.
        compiled_run = await self._compile_agent_run(
            cfg=cfg,
            subagents=agents_result.subagents,
            internal_tool_context=internal_tool_context,
            token_ttl_seconds=token_ttl_seconds,
            skip_gateway_provider_activity=prep_result is not None,
        )
        root_registry_lock = compiled_run.registry_lock
        allowed_actions = compiled_run.root.tool_definitions

        logger.debug(
            "Resolved tool definitions",
            action_count=len(allowed_actions),
            actions=list(allowed_actions.keys()),
            registry_lock_origins=list(root_registry_lock.origins.keys()),
        )

        if load_result is None:
            # New turns load conversation history independently of dependency
            # resolution. This also preserves the original command order before
            # session binding preservation was introduced.
            load_result = await self._execute_prep(
                load_session_activity,
                LoadSessionInput(role=self.role, session_id=self.session_id),
                start_to_close_timeout=timedelta(seconds=30),
                bounded_retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
            )

        if load_result.found and load_result.sdk_session_id:
            logger.info(
                "Resuming from existing session",
                sdk_session_id=load_result.sdk_session_id,
                is_fork=load_result.is_fork,
            )

        info = workflow.info()
        # Mint the LLM gateway token after compiling subagent routes. MCP tokens
        # are scoped and minted as part of the compiled agent run.
        llm_gateway_auth_token = self._mint_llm_gateway_token(
            cfg, compiled_run.llm_routes, ttl_seconds=token_ttl_seconds
        )
        # Replay bridge for histories that recorded the v2 marker. Keep this
        # until those histories have drained. This does not make pre-v2
        # histories that already advanced past an approval pause compatible
        # with the now-unconditional emit_session_done command; verify that no
        # such executions remain RUNNING before rollout.
        workflow.deprecate_patch(DurableAgentWorkflowPatch.APPROVAL_STREAM_V2)
        agent_otel_auth_token = mint_agent_otel_token(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            session_id=self.session_id,
        )
        # Prepare executor input
        executor_input = AgentExecutorInput(
            session_id=self.session_id,
            workspace_id=self.workspace_id,
            active_stream_id=args.agent_args.active_stream_id,
            curr_run_id=curr_run_id,
            user_prompt=args.agent_args.user_prompt,
            origin=args.agent_args.origin,
            author_id=args.agent_args.author_id,
            from_session_id=args.agent_args.from_session_id,
            config=cfg,
            role=self.role,
            mcp_auth_token=compiled_run.root.mcp_auth_token,
            llm_gateway_auth_token=llm_gateway_auth_token,
            agent_otel_auth_token=agent_otel_auth_token,
            allowed_actions=allowed_actions,
            subagents=compiled_run.sandbox_subagents,
            subagent_denied_tools=compiled_run.subagent_denied_tools(cfg),
            sdk_session_id=load_result.sdk_session_id,
            sdk_session_data=load_result.sdk_session_data,
            is_fork=load_result.is_fork,
            turn_started_at=workflow.info().start_time,
            entity_type=args.entity_type,
        )
        executor_input = _apply_configured_timeout(
            executor_input,
            args.agent_args.timeout_seconds,
        )

        # Run the executor activity
        while True:
            logger.info("Executing agent turn", turn=self._turn)

            # Run one executor activity turn with update-driven cancellation.
            # At the organization's turn limit, wait on a durable timer (a user
            # cancel ends the wait early) and dispatch again.
            pending_turn = _PendingTurn(
                executor_input=executor_input, compiled_run=compiled_run
            )
            try:
                turn = await self._turn_admission.execute(
                    functools.partial(
                        self._dispatch_turn,
                        turn=pending_turn,
                        cfg=cfg,
                        internal_tool_context=internal_tool_context,
                        token_ttl_seconds=token_ttl_seconds,
                        activity_timeout_seconds=activity_timeout_seconds,
                    ),
                    max_attempts=1,
                    interrupt=lambda: self._cancel_requested,
                )
            except ActivityError as e:
                if is_cancelled_exception(e):
                    raise
                raise_wrapped_application_error(
                    e,
                    fallback_classification=_executor_activity_classification(e),
                    include_implicit_context=False,
                )
            if isinstance(turn, _TurnCancelledInFlight | _CancelledBeforeDispatch):
                # The activity was cancelled without returning a loopback
                # result (never picked up, still in setup, or hard-cancelled),
                # so no executor wrote the cancelled/done frames to the per-turn
                # stream. Emit them here or the client's SSE reader blocks until
                # disconnect.
                return await self._cancelled_turn_output(
                    AgentExecutorResult(
                        success=True,
                        cancelled=True,
                        cancelled_reason=self._cancel_reason or "user_cancel",
                    ),
                    info,
                    emit_cancelled=True,
                )
            result: AgentExecutorResult = turn
            # A capacity wait may have refreshed the turn's tokens.
            executor_input = pending_turn.executor_input
            compiled_run = pending_turn.compiled_run

            if result.cancelled:
                logger.info(
                    "Agent turn cancelled",
                    session_id=self.session_id,
                    reason=result.cancelled_reason,
                )
                # Executor loopback already emitted the cancelled stream notice.
                return await self._cancelled_turn_output(
                    result, info, emit_cancelled=False
                )

            if not result.success:
                # Missing means a legacy activity result from before the flag
                # existed; preserve the old no-fallback behavior on replay.
                terminal_stream_error_emitted = (
                    result.terminal_stream_error_emitted is not False
                )
                self._executor_terminal_stream_error_emitted = (
                    terminal_stream_error_emitted
                )
                # A missing classification can only come from a legacy history or
                # a broken executor contract. Treat it as a platform invariant,
                # never infer ownership from the free-form error string.
                classification = (
                    result.classification or agent_workflow_internal_error()
                )
                raise_application_error_from_classification(
                    classification,
                    build_error_transport_detail(classification, result.diagnostic),
                    capture=result.sentry_capture,
                )

            if result.approval_requested:
                await self._pause_for_approval(result)
                # Wait for either approval decisions or a user cancellation.
                await workflow.wait_condition(
                    lambda: self.approvals.is_ready() or self._cancel_requested
                )
                resumed_at = workflow.now()
                if (output := await self._resolve_approvals(result, info)) is not None:
                    return output

                # Approval waits are unbounded. Tokens are turn-scoped, so resumed
                # user-MCP tool execution and the continuation need fresh tokens.
                if workflow.patched(DurableAgentWorkflowPatch.REMINT_SCOPE_TOKENS):
                    compiled_run = self._remint_scope_tokens(
                        compiled_run,
                        internal_tool_context=internal_tool_context,
                        ttl_seconds=token_ttl_seconds,
                    )
                    llm_gateway_auth_token = self._mint_llm_gateway_token(
                        cfg, compiled_run.llm_routes, ttl_seconds=token_ttl_seconds
                    )
                    agent_otel_auth_token = mint_agent_otel_token(
                        workspace_id=self.workspace_id,
                        organization_id=self.organization_id,
                        session_id=self.session_id,
                    )
                # Execute approved tools and reconcile the SDK transcript.
                approved_tools, denied_tools = self._build_tool_lists_from_approvals(
                    result.approval_items or []
                )

                if self._cancel_requested:
                    logger.info(
                        "Agent turn cancelled before approved tool execution",
                        session_id=self.session_id,
                        reason=self._cancel_reason,
                    )
                    return await self._cancelled_turn_output(
                        result, info, emit_cancelled=True
                    )

                tool_results: list[ToolExecutionResult] = []
                cancelled_tool_call_ids: list[str] = []
                if approved_tools or denied_tools:
                    (
                        tool_results,
                        cancelled_tool_call_ids,
                    ) = await self._execute_and_reconcile_approved_tools(
                        approved_tools=approved_tools,
                        denied_tools=denied_tools,
                        registry_lock=root_registry_lock,
                        mcp_build_result=compiled_run.root.build_result,
                        internal_tool_context=internal_tool_context,
                        token_ttl_seconds=token_ttl_seconds,
                        # Post-approval: emit to the (possibly rotated) stream.
                        # set_approvals rotated self.active_stream_id when the
                        # rotation patch is active; otherwise it is the original.
                        active_stream_id=self.active_stream_id,
                    )
                    logger.info(
                        "Tool execution completed",
                        result_count=len(tool_results),
                        session_id=self.session_id,
                    )

                if self._cancel_requested:
                    # A cancel arrived during approved tool execution. The
                    # transcript has already been reconciled with cancelled
                    # tool_result entries, so end the turn here instead of
                    # resuming the executor. The executor result predates the
                    # approved-tool run, so carry the aborted tool ids
                    # explicitly or the marker misses them and the UI renders
                    # the cancelled rows as tool errors.
                    logger.info(
                        "Agent turn cancelled during approved tool execution",
                        session_id=self.session_id,
                        reason=self._cancel_reason,
                    )
                    return await self._cancelled_turn_output(
                        result,
                        info,
                        emit_cancelled=True,
                        extra_interrupted_tool_call_ids=cancelled_tool_call_ids,
                    )

                # Reload session metadata after reconciliation. Full SDK history
                # is loaded inside run_agent_activity. Approval waits are
                # unbounded and outlive _prep_deadline, so direct chat gets a
                # fresh 2-minute deadline and cancel race here.
                reload_result = await self._execute_prep(
                    load_session_activity,
                    LoadSessionInput(role=self.role, session_id=self.session_id),
                    start_to_close_timeout=timedelta(seconds=30),
                    bounded_retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
                    fresh_timeout=_DIRECT_CHAT_PREP_DEADLINE,
                )

                # Refresh after reconciliation so the next turn
                # window receives a full token TTL.
                compiled_run = self._remint_scope_tokens(
                    compiled_run,
                    internal_tool_context=internal_tool_context,
                    ttl_seconds=token_ttl_seconds,
                )
                llm_gateway_auth_token = self._mint_llm_gateway_token(
                    cfg, compiled_run.llm_routes, ttl_seconds=token_ttl_seconds
                )

                # Update executor input for resume. Reconcile has replaced the
                # interrupt artifacts with the real tool_result entry; the
                # runtime only sends a hidden continuation tick. Emit the resumed
                # model output to the (possibly rotated) post-approval stream.
                executor_input = AgentExecutorInput(
                    session_id=self.session_id,
                    workspace_id=self.workspace_id,
                    active_stream_id=self.active_stream_id,
                    curr_run_id=curr_run_id,
                    user_prompt=args.agent_args.user_prompt,
                    origin=args.agent_args.origin,
                    author_id=args.agent_args.author_id,
                    from_session_id=args.agent_args.from_session_id,
                    config=cfg,
                    role=self.role,
                    mcp_auth_token=compiled_run.root.mcp_auth_token,
                    llm_gateway_auth_token=llm_gateway_auth_token,
                    agent_otel_auth_token=agent_otel_auth_token,
                    allowed_actions=allowed_actions,
                    subagents=compiled_run.sandbox_subagents,
                    subagent_denied_tools=compiled_run.subagent_denied_tools(cfg),
                    sdk_session_id=reload_result.sdk_session_id,
                    sdk_session_data=reload_result.sdk_session_data,
                    is_fork=reload_result.is_fork,
                    is_approval_continuation=True,
                    turn_started_at=resumed_at,
                    entity_type=args.entity_type,
                )
                executor_input = _apply_configured_timeout(
                    executor_input,
                    args.agent_args.timeout_seconds,
                )
                self._turn += 1
                continue

            # Agent completed successfully
            output = resolve_agent_output(result.output)
            message_history = await self._load_terminal_message_history(result)
            return AgentOutput(
                output=output,
                message_history=message_history,
                duration=(datetime.now(UTC) - info.start_time).total_seconds(),
                usage=RunUsage(
                    requests=result.result_num_turns or 0,
                    input_tokens=(result.result_usage or {}).get("input_tokens", 0),
                    output_tokens=(result.result_usage or {}).get("output_tokens", 0),
                ),
                session_id=self.session_id,
            )

    async def _cancelled_turn_output(
        self,
        result: AgentExecutorResult,
        info: workflow.Info,
        *,
        emit_cancelled: bool,
        extra_interrupted_tool_call_ids: list[str] | None = None,
    ) -> AgentOutput:
        """Build the terminal output for a cancelled turn.

        The executor-cancel loopback already emitted the cancelled stream
        notice, so that path passes emit_cancelled=False and the activity only
        persists the timeline marker. Approval-wait cancels have not emitted
        yet and pass emit_cancelled=True. Either way the marker is persisted
        before loading history so the terminal history includes it.

        ``extra_interrupted_tool_call_ids`` carries tool calls aborted after
        the executor result was produced (the approved-tool run), which the
        result's own ``interrupted_tool_call_ids`` cannot know about.
        """
        interrupted_ids = list(result.interrupted_tool_call_ids or [])
        for tool_call_id in extra_interrupted_tool_call_ids or []:
            if tool_call_id not in interrupted_ids:
                interrupted_ids.append(tool_call_id)
        await self._emit_session_cancelled(
            emit_stream=emit_cancelled,
            interrupted_tool_call_ids=interrupted_ids or None,
        )
        message_history = await self._load_terminal_message_history(result)
        return AgentOutput(
            output=None,
            message_history=message_history,
            duration=(datetime.now(UTC) - info.start_time).total_seconds(),
            usage=RunUsage(requests=0, input_tokens=0, output_tokens=0),
            session_id=self.session_id,
        )

    async def _load_terminal_message_history(
        self,
        result: AgentExecutorResult,
    ) -> list[ChatMessage] | None:
        """Load terminal chat history in a replay-compatible way.

        Legacy histories may already contain a completed run_agent_activity
        result with messages populated. Preserve that payload and avoid
        scheduling another activity.

        If a legacy history has messages=None, it also lacks the patch marker
        for the new load_session_messages_activity command. In that case,
        workflow.patched(...) returns False during replay, so the workflow keeps
        the old behavior and returns no terminal history.

        New executions record the patch marker, schedule the message-loading
        activity, and replay through the same branch later.
        """
        if result.messages is not None:
            return result.messages

        if not workflow.patched(
            DurableAgentWorkflowPatch.LOAD_TERMINAL_MESSAGE_HISTORY
        ):
            return None

        try:
            load_result = await workflow.execute_activity(
                load_session_messages_activity,
                LoadSessionMessagesInput(role=self.role, session_id=self.session_id),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except ActivityError as e:
            logger.warning(
                "Failed to load terminal agent message history",
                session_id=str(self.session_id),
                error=str(e),
            )
            return None

        if load_result.error is not None:
            logger.warning(
                "Terminal agent message history unavailable",
                session_id=str(self.session_id),
                error=load_result.error,
            )
        return load_result.messages

    def _build_tool_lists_from_approvals(
        self,
        approval_items: list,
    ) -> tuple[list[ApprovedToolCall], list[DeniedToolCall]]:
        """Build approved and denied tool lists from approval decisions.

        Uses the ApprovalManager's stored decisions to categorize each tool call.
        """
        approved: list[ApprovedToolCall] = []
        denied: list[DeniedToolCall] = []

        for item in approval_items:
            tool_call_id = item.id
            tool_name = item.name
            original_args = item.input or {}

            # Get the decision from ApprovalManager
            decision = self.approvals.get_decision(tool_call_id)

            if decision is None:
                # No decision found - treat as denied
                denied.append(
                    DeniedToolCall(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        reason="No approval decision received",
                    )
                )
            elif decision is True:
                # Simple approval - use original args
                approved.append(
                    ApprovedToolCall(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        args=original_args,
                    )
                )
            elif isinstance(decision, ToolApproved):
                # Approval with potential override args
                final_args = {**original_args, **(decision.override_args or {})}
                approved.append(
                    ApprovedToolCall(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        args=final_args,
                    )
                )
            elif isinstance(decision, ToolDenied):
                denied.append(
                    DeniedToolCall(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        reason=decision.message or _DEFAULT_DENIAL_REASON,
                    )
                )
            elif decision is False:
                denied.append(
                    DeniedToolCall(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        reason=_DEFAULT_DENIAL_REASON,
                    )
                )

        logger.info(
            "Built tool lists from approvals",
            approved_count=len(approved),
            denied_count=len(denied),
        )

        return approved, denied

    async def _dispatch_turn(
        self,
        _remaining: int,
        _probe_id: str | None,
        *,
        turn: _PendingTurn,
        cfg: AgentConfig,
        internal_tool_context: InternalToolContext | None,
        token_ttl_seconds: int | None,
        activity_timeout_seconds: int,
    ) -> (
        AgentExecutorResult
        | NotAdmitted
        | _TurnCancelledInFlight
        | _CancelledBeforeDispatch
    ):
        """Run one turn activity, cancelling it on a user cancel when patched.

        A dispatch after a capacity wait re-mints the turn's tokens first: the
        wait has no limit, so tokens minted before it can expire.
        """
        if turn.dispatched and self._cancel_requested:
            # Redispatch after a capacity wait: never start a turn the user
            # cancelled. The first dispatch keeps its original commands.
            return _CancelledBeforeDispatch()
        if turn.dispatched:
            self._refresh_turn_tokens(
                turn,
                cfg=cfg,
                internal_tool_context=internal_tool_context,
                token_ttl_seconds=token_ttl_seconds,
            )
        turn.dispatched = True
        executor_input = turn.executor_input
        if not workflow.patched(DurableAgentWorkflowPatch.AGENT_REQUEST_CANCEL):
            return await workflow.execute_activity(
                run_agent_activity,
                executor_input,
                task_queue=config.TRACECAT__AGENT_EXECUTOR_QUEUE,
                start_to_close_timeout=timedelta(seconds=activity_timeout_seconds),
                heartbeat_timeout=timedelta(seconds=60),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        activity_handle = workflow.start_activity(
            run_agent_activity,
            executor_input,
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            task_queue=config.TRACECAT__AGENT_EXECUTOR_QUEUE,
            start_to_close_timeout=timedelta(seconds=activity_timeout_seconds),
            heartbeat_timeout=timedelta(seconds=60),
            retry_policy=RETRY_POLICIES["activity:fail_fast"],
        )
        # ActivityHandle is an asyncio.Task subclass, so .done() is valid.
        # Neither wait_condition nor the handle poll emits history commands,
        # so this race stays replay-safe.
        await workflow.wait_condition(
            lambda: activity_handle.done() or self._cancel_requested
        )
        if not activity_handle.done():
            activity_handle.cancel()
        try:
            return await activity_handle
        except ActivityError as e:
            if self._cancel_requested and isinstance(e.cause, TemporalCancelledError):
                return _TurnCancelledInFlight()
            raise

    def _mint_llm_gateway_token(
        self,
        cfg: AgentConfig,
        routes: dict[str, LLMRouteClaim],
        *,
        ttl_seconds: int | None,
    ) -> str:
        """Mint the turn's LLM gateway token, with its usage attribution."""
        return mint_llm_token(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            session_id=self.session_id,
            model=cfg.model_name,
            provider=cfg.model_provider,
            catalog_id=cfg.catalog_id,
            base_url=cfg.base_url,
            model_settings=cfg.model_settings,
            preset_id=cfg.preset_id,
            routes=routes,
            usage=self._llm_usage_claim,
            ttl_seconds=ttl_seconds,
        )

    def _refresh_turn_tokens(
        self,
        turn: _PendingTurn,
        *,
        cfg: AgentConfig,
        internal_tool_context: InternalToolContext | None,
        token_ttl_seconds: int | None,
    ) -> None:
        """Give a waiting turn fresh scope, LLM gateway and telemetry tokens."""
        compiled_run = self._remint_scope_tokens(
            turn.compiled_run,
            internal_tool_context=internal_tool_context,
            ttl_seconds=token_ttl_seconds,
        )
        llm_gateway_auth_token = self._mint_llm_gateway_token(
            cfg, compiled_run.llm_routes, ttl_seconds=token_ttl_seconds
        )
        agent_otel_auth_token = mint_agent_otel_token(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            session_id=self.session_id,
        )
        turn.compiled_run = compiled_run
        turn.executor_input = turn.executor_input.model_copy(
            update={
                "mcp_auth_token": compiled_run.root.mcp_auth_token,
                "llm_gateway_auth_token": llm_gateway_auth_token,
                "agent_otel_auth_token": agent_otel_auth_token,
                "subagents": compiled_run.sandbox_subagents,
            }
        )

    async def _race_tool_activity_against_cancel[T](
        self, handle: workflow.ActivityHandle[T]
    ) -> T:
        """Await an approved tool activity, cancelling it on a user cancel.

        Mirrors the run_agent_activity cancel race: ActivityHandle is an
        asyncio.Task subclass so .done() is valid, and neither wait_condition
        nor the handle poll emits history commands, so this race stays
        replay-safe when no cancel occurs. A cancelled handle raises
        ActivityError with a CancelledError cause, handled by the caller.
        """
        await workflow.wait_condition(lambda: handle.done() or self._cancel_requested)
        if not handle.done():
            handle.cancel()
        return await handle

    async def _dispatch_approved_registry_tool(
        self,
        _remaining: int,
        _probe_id: str | None,
        *,
        tool_call: ApprovedToolCall,
        registry_lock: RegistryLock,
        service_role: Role,
        logical_time: datetime,
        tool_tunnels: dict[str, str] | None,
    ) -> Any:
        """Run one approved registry tool activity, raced against a user cancel.

        The loop checks for a cancel just before the first dispatch, with no
        wait in between, so this check only changes redispatches after a
        capacity wait: a cancelled tool is never started.
        """
        if self._cancel_requested:
            return _CancelledBeforeDispatch()
        return await self._race_tool_activity_against_cancel(
            _start_registry_tool_call(
                tool_call,
                registry_lock=registry_lock,
                service_role=service_role,
                logical_time=logical_time,
                agent_session_id=self.session_id,
                environment=self.environment,
                tool_tunnels=tool_tunnels,
            )
        )

    async def _execute_and_reconcile_approved_tools(
        self,
        *,
        approved_tools: list[ApprovedToolCall],
        denied_tools: list[DeniedToolCall],
        registry_lock: RegistryLock,
        mcp_build_result: BuildToolDefsResult,
        internal_tool_context: InternalToolContext | None,
        token_ttl_seconds: int | None,
        active_stream_id: uuid.UUID | None,
    ) -> tuple[list, list[str]]:
        """Returns the reconciled results and the tool call ids the user's
        cancel aborted (cancelled in flight or never started), so the caller
        can carry them on the cancelled marker for the UI."""
        logical_time = workflow.now()
        service_role = build_tracecat_mcp_role(
            workspace_id=self.role.workspace_id,
            organization_id=self.role.organization_id,
            user_id=self.role.user_id,
        )
        pending_results: list[PendingToolResult] = []
        cancelled_tool_call_ids: list[str] = []
        for index, tool_call in enumerate(approved_tools):
            if self._cancel_requested:
                # Stop launching new tool activities once a cancel arrives;
                # every not-yet-started tool still needs a tool_result entry.
                skipped_calls = approved_tools[index:]
                cancelled_tool_call_ids.extend(
                    skipped.tool_call_id for skipped in skipped_calls
                )
                pending_results.extend(
                    _cancelled_tool_result(skipped, started=False)
                    for skipped in skipped_calls
                )
                break
            remote_mcp_tool_name = _approved_user_mcp_tool_name(tool_call.tool_name)
            if remote_mcp_tool_name is None and (
                internal_tool_name := _approved_internal_tool_name(tool_call.tool_name)
            ):
                if workflow.patched(
                    DurableAgentWorkflowPatch.APPROVED_INTERNAL_TOOLS_VIA_MCP
                ):
                    remote_mcp_tool_name = internal_tool_name
            # Approved registry calls skip the trusted server, and the lock also
            # pins template steps and resource grants' actions; authorize here.
            if (
                remote_mcp_tool_name is None
                and normalize_mcp_tool_name(tool_call.tool_name)
                not in mcp_build_result.allowed_actions()
                and workflow.patched(
                    DurableAgentWorkflowPatch.DENY_APPROVED_ACTIONS_OUTSIDE_POLICY
                )
            ):
                pending_results.append(_outside_tool_policy_result(tool_call))
                continue
            try:
                if remote_mcp_tool_name is not None:
                    # Approved tools run sequentially and can each consume the
                    # full executor timeout, so no call reuses an aging token.
                    approved_tool_mcp_token = self._mint_scope_mcp_token(
                        build_result=mcp_build_result,
                        internal_tool_context=internal_tool_context,
                        ttl_seconds=token_ttl_seconds,
                    )
                    raw_result = await self._race_tool_activity_against_cancel(
                        _start_remote_mcp_tool_call(
                            tool_call,
                            remote_tool_name=remote_mcp_tool_name,
                            mcp_auth_token=approved_tool_mcp_token,
                        )
                    )
                    result = PendingToolResult(
                        tool_call_id=tool_call.tool_call_id,
                        tool_name=tool_call.tool_name,
                        tool_input=tool_call.args,
                        raw_result=raw_result,
                    )
                else:
                    # At the organization's tool-call limit, wait on a durable
                    # timer (a user cancel ends the wait early) and dispatch again.
                    stored = await self._tool_admission.execute(
                        functools.partial(
                            self._dispatch_approved_registry_tool,
                            tool_call=tool_call,
                            registry_lock=registry_lock,
                            service_role=service_role,
                            logical_time=logical_time,
                            tool_tunnels=mcp_build_result.tool_tunnels,
                        ),
                        max_attempts=1,
                        interrupt=lambda: self._cancel_requested,
                    )
                    if isinstance(stored, _CancelledBeforeDispatch):
                        # Cancelled while waiting for tool-call capacity: this
                        # and every later tool count as never started.
                        skipped_calls = approved_tools[index:]
                        cancelled_tool_call_ids.extend(
                            skipped.tool_call_id for skipped in skipped_calls
                        )
                        pending_results.extend(
                            _cancelled_tool_result(skipped, started=False)
                            for skipped in skipped_calls
                        )
                        break
                    result = PendingToolResult(
                        tool_call_id=tool_call.tool_call_id,
                        tool_name=tool_call.tool_name,
                        tool_input=tool_call.args,
                        stored_result=stored,
                    )
                pending_results.append(result)
            except ActivityError as e:
                if self._cancel_requested and isinstance(
                    e.cause, TemporalCancelledError
                ):
                    # The in-flight tool activity was cancelled by the user.
                    skipped_calls = approved_tools[index + 1 :]
                    cancelled_tool_call_ids.append(tool_call.tool_call_id)
                    cancelled_tool_call_ids.extend(
                        skipped.tool_call_id for skipped in skipped_calls
                    )
                    pending_results.append(
                        _cancelled_tool_result(tool_call, started=True)
                    )
                    pending_results.extend(
                        _cancelled_tool_result(skipped, started=False)
                        for skipped in skipped_calls
                    )
                    break
                pending_results.append(
                    PendingToolResult(
                        tool_call_id=tool_call.tool_call_id,
                        tool_name=tool_call.tool_name,
                        tool_input=tool_call.args,
                        raw_result=f"Tool execution failed: {_activity_error_message(e)}",
                        is_error=True,
                    )
                )

        for denied_tool in denied_tools:
            pending_results.append(
                PendingToolResult(
                    tool_call_id=denied_tool.tool_call_id,
                    tool_name=denied_tool.tool_name,
                    raw_result=_denied_tool_result_text(denied_tool),
                    is_error=True,
                )
            )

        reconcile = await workflow.execute_activity(
            reconcile_tool_results_activity,
            ReconcileToolResultsInput(
                session_id=self.session_id,
                workspace_id=self.workspace_id,
                role=self.role,
                pending_results=pending_results,
                active_stream_id=active_stream_id,
            ),
            start_to_close_timeout=timedelta(seconds=300),
            retry_policy=RETRY_POLICIES["activity:fail_fast"],
        )
        return reconcile.results, cancelled_tool_call_ids
