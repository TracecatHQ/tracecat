from __future__ import annotations

import asyncio
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Never

from temporalio import workflow
from temporalio.common import (
    RetryPolicy,
    SearchAttributePair,
    TypedSearchAttributes,
    WorkflowIDReusePolicy,
)
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    ChildWorkflowError,
    FailureError,
    TimeoutType,
    is_cancelled_exception,
)
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)

with workflow.unsafe.imports_passed_through():
    import dateparser  # noqa: F401
    import jsonpath_ng.ext.parser  # noqa: F401
    import jsonpath_ng.lexer  # noqa
    import jsonpath_ng.parser  # noqa
    import tracecat_registry  # noqa
    from pydantic import ValidationError
    from tracecat_ee.agent.schemas import AgentActionArgs
    from tracecat_ee.agent.types import AgentWorkflowID
    from tracecat_ee.agent.workflows.durable import (
        AgentWorkflowArgs,
        DurableAgentWorkflow,
    )
    from tracecat_registry.integrations.agents.slack import SlackbotContext

    from tracecat import config, identifiers
    from tracecat.admission.types import (
        ADMISSION_ACK_SIGNAL,
        ADMISSION_WAKE_SIGNAL,
        ConcurrencyResource,
    )
    from tracecat.admission.waiting import RunAdmission
    from tracecat.agent.aliases import build_agent_alias
    from tracecat.agent.channel_notifier import ChannelDestinationRef
    from tracecat.agent.preset.activities import (
        ResolveAgentPresetVersionRefActivityInput,
        resolve_agent_preset_version_ref_activity,
    )
    from tracecat.agent.schemas import AgentOutput, RunAgentArgs
    from tracecat.agent.session.types import AgentSessionEntity
    from tracecat.agent.types import AgentConfig
    from tracecat.agent.workflow_turns.activities import (
        check_channel_reply_thread_activity,
        open_channel_reply_thread_activity,
        select_workflow_agent_backend_activity,
    )
    from tracecat.agent.workflow_turns.schemas import (
        ChannelReplyThreadInput,
        WorkflowAgentTurnInput,
        workflow_agent_turn_workflow_id,
    )
    from tracecat.agent.workflow_turns.workflows import WorkflowAgentTurnWorkflow
    from tracecat.contexts import (
        ctx_logical_time,
        ctx_role,
        ctx_run,
        ctx_stream_id,
    )
    from tracecat.dsl.action import (
        BuildAgentArgsActivityInput,
        DSLActivities,
        EvaluateTemplatedObjectActivityInput,
        FinalizeSlackbotActivityInput,
        NormalizeTriggerInputsActivityInputs,
        PrepareSubflowActivityInput,
        SynchronizeCollectionObjectActivityInput,
    )
    from tracecat.dsl.common import (
        RETRY_POLICIES,
        AgentActionMemo,
        ChildWorkflowMemo,
        DSLInput,
        DSLRunArgs,
        PreparedSubflowResult,
        dsl_execution_error_from_exception,
        get_trigger_type,
    )
    from tracecat.dsl.enums import (
        FailStrategy,
        LoopStrategy,
        PlatformAction,
        WaitStrategy,
    )
    from tracecat.dsl.error_policy import (
        adapt_error_handler_details,
        build_terminal_application_error,
        is_worker_shutdown_error,
        raise_child_failures_application_error,
        raise_heartbeat_timeout_error,
        raise_worker_shutdown_error,
    )
    from tracecat.dsl.init_activities import (
        ResolveTimeAnchorActivityInputs,
        resolve_run_limits_activity,
        resolve_time_anchor_activity,
        resolve_workflow_concurrency_limits_enabled_activity,
    )
    from tracecat.dsl.scheduler import DSLScheduler, PlatformExecutionError
    from tracecat.dsl.schemas import (
        ROOT_STREAM,
        ActionStatement,
        DSLConfig,
        DSLDependencyPlan,
        DSLEnvironment,
        ExecutionContext,
        RunActionInput,
        RunContext,
        StreamID,
        TaskResult,
    )
    from tracecat.dsl.types import (
        ActionErrorInfo,
        TaskExceptionInfo,
    )
    from tracecat.dsl.validation import format_input_schema_validation_error
    from tracecat.dsl.workflow_logging import get_workflow_logger
    from tracecat.exceptions import (
        TracecatDSLError,
        TracecatException,
        TracecatExpressionError,
        TracecatNotFoundError,
    )
    from tracecat.executor.outcomes import (
        PendingResultPersistence,
        PersistActionResultInput,
        parse_pending_result_persistence,
    )
    from tracecat.expressions.eval import is_template_only
    from tracecat.identifiers.workflow import (
        WorkflowExecutionID,
        WorkflowID,
        exec_id_to_parts,
    )
    from tracecat.registry.lock.types import RegistryLock
    from tracecat.runtime.errors import (
        RetryDisposition,
        RuntimeErrorClassification,
        RuntimeErrorKind,
        RuntimeErrorOwner,
        select_error_classification,
    )
    from tracecat.storage.object import (
        CollectionObject,
        ExternalObject,
        InlineObject,
        StoredObject,
        StoredObjectValidator,
        action_collection_prefix,
        action_key,
        return_key,
        trigger_key,
    )
    from tracecat.temporal.errors import (
        extract_error_classification,
        extract_error_classifications,
        extract_workflow_user_retry_marker,
        raise_application_error_from_classification,
        raise_wrapped_application_error,
    )
    from tracecat.temporal.exceptions import UserError
    from tracecat.temporal.patches import WorkflowPatch
    from tracecat.tiers.activities import (
        GetTierLimitsInput,
        get_tier_limits_activity,
    )
    from tracecat.validation.schemas import ValidationDetailListTA
    from tracecat.workflow.executions.enums import (
        ExecutionType,
        TemporalSearchAttr,
        TriggerType,
    )
    from tracecat.workflow.executions.types import ErrorHandlerWorkflowInput
    from tracecat.workflow.management.definitions import (
        get_workflow_definition_activity,
        resolve_registry_lock_activity,
    )
    from tracecat.workflow.management.management import WorkflowsManagementService
    from tracecat.workflow.management.schemas import (
        GetErrorHandlerWorkflowIDActivityInputs,
        GetWorkflowDefinitionActivityInputs,
        ResolveRegistryLockActivityInputs,
        WorkflowDefinitionActivityResult,
    )
    from tracecat.workflow.schedules.schemas import GetScheduleActivityInputs
    from tracecat.workflow.schedules.service import WorkflowSchedulesService
    from tracecat.workspaces.activities import get_workspace_organization_id_activity


_CHILD_RUN_ARG_PREP_YIELD_EVERY = 8
AGENT_INTERFACE_ACTIONS_PATCH = "dsl-agent-interface-actions-v1"


_X1_PLATFORM_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=300),
    maximum_attempts=0,
)
"""Uncapped Temporal retry policy for platform failures under workflow-owned user retries (X1)."""

_X1_USER_RETRY_MAX_BACKOFF_SECONDS = 100.0
"""Upper bound on exponential user-retry backoff (1s * 2**(attempt-1), capped at 100s)."""


def _raise_workflow_application_error(
    task_exceptions: Mapping[str, TaskExceptionInfo],
) -> Never:
    """Raise the terminal workflow error without changing legacy payloads."""
    raise build_terminal_application_error(task_exceptions) from None


def _inherit_search_attributes_with_alias(
    base_attrs: TypedSearchAttributes | None,
    alias: str,
) -> TypedSearchAttributes:
    pairs: list[SearchAttributePair[Any]] = [
        TemporalSearchAttr.ALIAS.create_pair(alias)
    ]
    if base_attrs:
        pairs.extend(
            p
            for p in base_attrs.search_attributes
            if p.key != TemporalSearchAttr.ALIAS.key
        )
    return TypedSearchAttributes(search_attributes=pairs)


def _without_terminal_error_owner(
    attrs: TypedSearchAttributes,
) -> TypedSearchAttributes:
    """Prevent a successful child from inheriting its parent's terminal owner."""
    return TypedSearchAttributes(
        search_attributes=[
            pair
            for pair in attrs.search_attributes
            if pair.key != TemporalSearchAttr.ERROR_OWNER.key
        ]
    )


def _build_agent_child_search_attributes(
    info: workflow.Info,
    action_ref: str,
) -> TypedSearchAttributes:
    try:
        parent_wf_id, _ = exec_id_to_parts(info.workflow_id)
    except ValueError as e:
        raise RuntimeError(
            f"Malformed workflow ID when building agent child search attributes: {info.workflow_id}"
        ) from e
    alias = build_agent_alias(parent_wf_id, action_ref)
    return _inherit_search_attributes_with_alias(info.typed_search_attributes, alias)


@workflow.defn
class DSLWorkflow:
    """Manage only the state and execution of the DSL workflow.

    Note: dsl, dispatch_type, registry_lock, runtime_config, wf_start_time,
    time_anchor, context, run_context, dep_list, and scheduler are initialized
    in run() before _run_workflow() is called. They are not set in __init__
    because Temporal workflow init must be synchronous and cannot make activity calls.
    """

    # Instance variables initialized in run() before _run_workflow()
    dsl: DSLInput
    dispatch_type: str
    registry_lock: RegistryLock
    runtime_config: DSLConfig
    wf_start_time: datetime
    time_anchor: datetime
    context: ExecutionContext
    run_context: RunContext
    organization_id: identifiers.OrganizationID
    dep_list: dict[str, list[str]]
    scheduler: DSLScheduler
    workspace_id: identifiers.WorkspaceID
    dependency_plan: DSLDependencyPlan | None = None

    # Tier limit tracking
    _max_actions_per_run: int | None = None
    _action_execution_count: int = 0
    _action_admission: RunAdmission
    _admission_acks_enabled: bool = False
    _admission_wake_enabled: bool = False
    """Whether this run is queued at the org's limit and woken on release."""
    _run_throttle: asyncio.Semaphore | None = None
    """Run throttle: keeps at most the org's action limit of action activities
    outstanding, so the run stops asking for slots it can't get. ``None`` means
    no throttle; the org's lease pool stays the only limit."""
    _deferred_persist_semaphore: asyncio.Semaphore | None = None
    """Serialize deferred persist activities so one workflow task never batches N x 1 MiB (>4 MiB gRPC cap)."""
    _workflow_owned_user_retries: bool = False
    """Whether this run uses workflow-owned user retries (X1) snapshotted at run start."""

    @workflow.init
    def __init__(self, args: DSLRunArgs) -> None:
        self.role = args.role
        ctx_role.set(self.role)
        self.start_to_close_timeout = args.timeout
        """The activity execution timeout."""
        self.execution_type = args.execution_type
        """Execution type (draft or published). Draft executions use draft aliases for child workflows."""
        self._deferred_persist_semaphore = asyncio.Semaphore(1)

    def _initialize_run(self, args: DSLRunArgs) -> None:
        """Initialize fallible workflow runtime state inside the interceptor."""
        wf_info = workflow.info()
        # Tracecat wf exec id == Temporal wf exec id
        self.wf_exec_id = wf_info.workflow_id
        # Tracecat wf run id == Temporal wf run id
        self.wf_run_id = wf_info.run_id
        if (workspace_id := self.role.workspace_id) is None:
            classification = RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.WORKFLOW_BOOTSTRAP_INVALID_DATA,
                message="Tracecat could not initialize the workflow workspace",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
            )
            raise_application_error_from_classification(classification)
        self.workspace_id = workspace_id
        self.logger = get_workflow_logger(
            wf_id=args.wf_id,
            wf_exec_id=self.wf_exec_id,
            wf_run_id=self.wf_run_id,
            role=self.role,
            service="dsl-workflow-runner",
        )
        self._action_admission = RunAdmission(
            resource=ConcurrencyResource.ACTIONS, logger=self.logger
        )
        # Set runtime args
        ctx_role.set(self.role)

        self.logger.debug(
            "DSL workflow started", args=args, execution_type=self.execution_type
        )
        try:
            self.logger.info(
                "Workflow info",
                run_timeout=wf_info.run_timeout,
                execution_timeout=wf_info.execution_timeout,
                task_timeout=wf_info.task_timeout,
                retry_policy=wf_info.retry_policy,
                history_events_length=wf_info.get_current_history_length(),
                history_events_size_bytes=wf_info.get_current_history_size(),
            )
        except Exception as e:
            self.logger.error("Failed to show workflow info", error=e)

    def get_context(self, stream_id: StreamID | None = None) -> ExecutionContext:
        """Get the current execution context."""
        sid = stream_id or ctx_stream_id.get()
        return self.scheduler.streams[sid]

    async def _resolve_organization_id(self) -> identifiers.OrganizationID:
        """Resolve organization_id for the role."""
        if self.role.organization_id is not None:
            return self.role.organization_id
        self.logger.warning(
            "Role missing organization_id; attempting workspace-based auto-heal",
            workspace_id=self.role.workspace_id,
        )
        organization_id = await workflow.execute_activity(
            get_workspace_organization_id_activity,
            arg=self.workspace_id,
            start_to_close_timeout=timedelta(seconds=30),
        )

        self.role = self.role.model_copy(update={"organization_id": organization_id})
        self.logger = self.logger.bind(role=self.role)
        ctx_role.set(self.role)
        self.logger.info(
            "Auto-healed role organization_id",
            organization_id=organization_id,
            workspace_id=self.role.workspace_id,
        )
        return organization_id

    @workflow.run
    async def run(self, args: DSLRunArgs) -> StoredObject:
        self._initialize_run(args)
        self.organization_id = await self._resolve_organization_id()

        # Set DSL and registry_lock
        registry_lock = None
        if args.dsl:
            # Use the provided DSL
            self.logger.debug("Using provided workflow definition")
            self.dsl = args.dsl
            # Use registry_lock from args if provided (e.g., from parent workflow)
            registry_lock = args.registry_lock
            self.dispatch_type = "push"
        else:
            # Otherwise, fetch the latest workflow definition
            self.logger.debug("Fetching latest workflow definition")
            result = await self._load_published_workflow_definition(args.wf_id)
            self.dsl = result.dsl
            registry_lock = result.registry_lock
            self.dispatch_type = "pull"

        # Resolve registry lock if not provided or empty
        # This ensures all trigger paths (schedules, child workflows, API) have a valid lock
        if not registry_lock:
            self.logger.debug("Resolving registry lock via activity")
            action_names = {task.action for task in self.dsl.actions}
            try:
                self.registry_lock = await workflow.execute_activity(
                    resolve_registry_lock_activity,
                    arg=ResolveRegistryLockActivityInputs(
                        role=self.role,
                        action_names=action_names,
                    ),
                    start_to_close_timeout=self.start_to_close_timeout,
                    retry_policy=RETRY_POLICIES["activity:fail_slow"],
                )
            except ActivityError as e:
                match cause := e.cause:
                    case ApplicationError():
                        # Preserve structured application errors from the activity,
                        # including entitlement failures and non-retryable flags.
                        raise cause from e
                    case _:
                        raise ApplicationError(
                            f"Failed to resolve registry lock: {e}",
                            non_retryable=True,
                            type=e.__class__.__name__,
                        ) from cause
        else:
            self.registry_lock = registry_lock

        # Log registry lock for debugging
        self.logger.debug(
            "Workflow registry lock",
            registry_lock=self.registry_lock,
            dispatch_type=self.dispatch_type,
        )

        await self._resolve_run_limits()

        # Note that we can't run the error handler above this
        # Run the workflow with error handling
        try:
            return await self._run_workflow(args)
        except ApplicationError as e:
            stamp_owner_after_handler = workflow.patched(
                WorkflowPatch.ERROR_OWNER_AFTER_HANDLER
            )
            if not stamp_owner_after_handler:
                self._upsert_terminal_error_owner(e)
            await self._handle_application_error(
                args,
                e,
                stamp_terminal_owner=stamp_owner_after_handler,
            )
        except Exception as e:
            # Platform error
            if is_cancelled_exception(e):
                self.logger.info("Workflow cancelled, skipping error logging")
            else:
                self.logger.error(
                    "Unexpected error running workflow",
                    type=e.__class__.__name__,
                    error=e,
                )
            raise e

    @workflow.signal(name=ADMISSION_ACK_SIGNAL)
    def _on_admission_ack(self, activity_id: str) -> None:
        """An executor admitted one of this run's probes."""
        if self._admission_acks_enabled:
            self._action_admission.acknowledge(activity_id)

    @workflow.signal(name=ADMISSION_WAKE_SIGNAL)
    def _on_admission_wake(self) -> None:
        """An executor freed units while this run was queued at the org's limit."""
        if self._admission_wake_enabled:
            self._action_admission.wake()

    async def _resolve_run_limits(self) -> None:
        """Freeze this run's action budget into history at the start of the run."""
        if workflow.patched(WorkflowPatch.ADMISSION_RUN_LIMITS):
            if workflow.patched(WorkflowPatch.RUN_LIMITS_REGULAR_ACTIVITY):
                snapshot = await workflow.execute_activity(
                    resolve_run_limits_activity,
                    arg=self.organization_id,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RETRY_POLICIES["activity:platform_retry"],
                )
            else:
                snapshot = await workflow.execute_local_activity(
                    resolve_run_limits_activity,
                    arg=self.organization_id,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RETRY_POLICIES["activity:fail_fast"],
                )
            self._max_actions_per_run = snapshot.max_action_executions_per_workflow
            self._workflow_owned_user_retries = snapshot.workflow_owned_user_retries
            # Histories recorded before this field decode it as None: no
            # throttle, so they issue the same commands on replay. A limit of 0
            # or less is no limit, as in the gate.
            limit = snapshot.max_concurrent_actions
            if limit is not None and limit > 0:
                self._run_throttle = asyncio.Semaphore(limit)
                # Only a run with a limit can be refused, so only it records the
                # marker. Histories recorded before it keep the plain timer wait.
                if workflow.patched(WorkflowPatch.ADMISSION_WAKE_ON_RELEASE):
                    self._admission_wake_enabled = True
                    self._action_admission.wake_enabled = True
            # Admission signals exist only in histories that recorded this patch.
            self._admission_acks_enabled = True
            self._action_admission.acks_enabled = True
            return

        # Pre-patch histories: flag snapshot, then a tier-limits activity when on.
        # Their permit activities are gone; the flag was never on in Cloud.
        limits_enabled = await workflow.execute_local_activity(
            resolve_workflow_concurrency_limits_enabled_activity,
            start_to_close_timeout=timedelta(seconds=5),
            retry_policy=RETRY_POLICIES["activity:fail_fast"],
        )
        if limits_enabled:
            tier_limits = await workflow.execute_activity(
                get_tier_limits_activity,
                arg=GetTierLimitsInput(org_id=self.organization_id),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
            self._max_actions_per_run = tier_limits.max_action_executions_per_workflow

    async def _run_workflow(self, args: DSLRunArgs) -> StoredObject:
        """Actual workflow execution logic."""
        wf_info = workflow.info()

        # Consolidate runtime config
        if "runtime_config" in args.model_fields_set:
            # XXX(warning): This section must be handled with care.
            # Particularly because of how Pydantic handles unset fields.
            # We allow incoming runtime config in args to override the DSL config.

            # Use the override runtime config if it's set
            # If we receive runtime config in args, we must
            # consolidate the args in this order:
            # 1. runtime_config.environment (override by caller)
            # 2. dsl.config.environment (set in wf defn)

            self.logger.debug(
                "Runtime config was set",
                args_config=args.runtime_config,
                dsl_config=self.dsl.config,
            )
            set_fields = args.runtime_config.model_dump(exclude_unset=True)
            self.runtime_config = self.dsl.config.model_copy(update=set_fields)
        else:
            # Otherwise default to the DSL config
            self.logger.debug(
                "Runtime config was not set, using DSL config",
                dsl_config=self.dsl.config,
            )
            self.runtime_config = self.dsl.config
        self.logger.debug("Runtime config after", runtime_config=self.runtime_config)

        # Consolidate trigger inputs
        if args.schedule_id:
            self.logger.debug("Fetching schedule trigger inputs")
            try:
                trigger_inputs = await self._get_schedule_trigger_inputs(
                    schedule_id=args.schedule_id, worflow_id=args.wf_id
                )
            except TracecatNotFoundError as e:
                raise ApplicationError(
                    "Failed to fetch trigger inputs as the schedule was not found",
                    non_retryable=True,
                    type=e.__class__.__name__,
                ) from e
        else:
            self.logger.debug("Using provided trigger inputs")
            trigger_inputs = (
                StoredObjectValidator.validate_python(args.trigger_inputs)
                if args.trigger_inputs is not None
                else None
            )
        # Validate and apply defaults from input schema to trigger inputs
        if input_schema := self.dsl.entrypoint.expects:
            try:
                trigger_inputs = await workflow.execute_activity(
                    DSLActivities.normalize_trigger_inputs_activity,
                    arg=NormalizeTriggerInputsActivityInputs(
                        input_schema=input_schema,
                        trigger_inputs=trigger_inputs,
                        key=trigger_key(str(self.workspace_id), self.wf_exec_id),
                    ),
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
                )
            except ActivityError as e:
                match cause := e.cause:
                    case ApplicationError() if extract_error_classification(cause):
                        raise cause from None
                    case ApplicationError(type=t, details=details) if (
                        t == ValidationError.__name__
                    ):
                        self.logger.warning(
                            "Validation error when normalizing trigger inputs",
                            error=e,
                            details=details,
                        )
                        [val_detail] = details
                        validated = ValidationDetailListTA.validate_python(val_detail)
                        raise ApplicationError(
                            format_input_schema_validation_error(validated),
                            details,
                            non_retryable=True,
                            type=ValidationError.__name__,
                        ) from cause
                    case _:
                        self.logger.warning(
                            "Unexpected error cause when normalizing trigger inputs",
                            error=e,
                        )
                        raise ApplicationError(
                            "Failed to normalize trigger inputs",
                            non_retryable=True,
                            type=e.__class__.__name__,
                        ) from cause

        # Store workflow start time for computing elapsed time
        self.wf_start_time = wf_info.start_time

        # Resolve time anchor - recorded in history for replay/reset determinism
        if args.time_anchor is not None:
            # Use explicitly provided time anchor (e.g., from parent workflow or API override)
            self.time_anchor = args.time_anchor
        else:
            # Compute time anchor via local activity (recorded in history)
            self.time_anchor = await workflow.execute_local_activity(
                resolve_time_anchor_activity,
                arg=ResolveTimeAnchorActivityInputs(
                    trigger_type=get_trigger_type(wf_info),
                    start_time=wf_info.start_time,
                    scheduled_start_time=self._get_scheduled_start_time(wf_info),
                ),
                start_to_close_timeout=timedelta(seconds=5),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )

        app_url = config.TRACECAT__PUBLIC_APP_URL.rstrip("/")
        workspace_url = f"{app_url}/workspaces/{self.workspace_id}"
        workflow_url = f"{workspace_url}/workflows/{args.wf_id.short()}"
        execution_url = (
            f"{workflow_url}/executions/{match.group('execution_id')}"
            if (
                match := re.match(
                    identifiers.workflow.WF_EXEC_ID_PATTERN, self.wf_exec_id
                )
            )
            else None
        )

        # Prepare user facing context
        # trigger_inputs is already a StoredObject from args or normalize_trigger_inputs_activity
        # TRIGGER is always present - None signals no trigger inputs were provided
        self.context = ExecutionContext(
            ACTIONS={},
            TRIGGER=trigger_inputs,
            ENV=DSLEnvironment(
                workflow={
                    "start_time": wf_info.start_time,
                    "time_anchor": self.time_anchor,
                    "dispatch_type": self.dispatch_type,
                    "execution_id": self.wf_exec_id,
                    "run_id": self.wf_run_id,
                    "trigger_type": get_trigger_type(wf_info),
                    "url": workflow_url,
                    "execution_url": execution_url,
                },
                environment=self.runtime_config.environment,
                workspace_id=str(self.workspace_id),
                app_url=app_url,
                workspace_url=workspace_url,
                variables={},
            ),
        )

        # All the starting config has been consolidated, can safely set the run context
        # Internal facing context
        self.run_context = RunContext(
            wf_id=args.wf_id,
            wf_exec_id=wf_info.workflow_id,
            wf_run_id=uuid.UUID(wf_info.run_id, version=4),
            environment=self.runtime_config.environment,
            logical_time=self.time_anchor,
            tunnel=self.runtime_config.tunnel,
            # A child run (subflow or error handler) continues its parent's chain.
            trigger_chain=(
                args.parent_run_context.trigger_chain
                if args.parent_run_context is not None
                else args.trigger_chain
            ),
        )
        ctx_run.set(self.run_context)

        self.dep_list = {task.ref: task.depends_on for task in self.dsl.actions}
        await self._compile_dependencies()

        self.logger.info(
            "Running DSL task workflow",
            runtime_config=self.runtime_config,
            activity_timeout=self.start_to_close_timeout,
            execution_timeout=wf_info.execution_timeout,
        )

        try:
            self.scheduler = DSLScheduler(
                executor=self.execute_task,
                dsl=self.dsl,
                dependency_plan=self.dependency_plan,
                max_pending_tasks=config.TRACECAT__DSL_SCHEDULER_MAX_PENDING_TASKS,
                context=self.context,
                role=self.role,
                run_context=self.run_context,
                logger=self.logger.bind(unit="dsl-scheduler"),
                fixed_action_results={
                    ref: fixed.result
                    for ref, fixed in args.fixed_action_results.items()
                },
            )
        except TracecatDSLError as e:
            raise_application_error_from_classification(
                RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.WORKFLOW_DEFINITION_INVALID,
                    message=f"The workflow definition is invalid: {e}",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=e,
                )
            )
        try:
            task_exceptions = await self.scheduler.start()
        except Exception as e:
            if is_cancelled_exception(e):
                raise
            classification = RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
                message="Tracecat could not complete workflow scheduling",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=e,
            )
            raise_wrapped_application_error(
                e,
                fallback_classification=classification,
                include_implicit_context=False,
            )

        if task_exceptions:
            # NOTE: This error is shown in the final activity in the workflow history
            _raise_workflow_application_error(task_exceptions)

        try:
            self.logger.info("DSL workflow completed")
            return await self._handle_return()
        except Exception as e:
            if is_cancelled_exception(e) and workflow.patched(
                WorkflowPatch.PRESERVE_RETURN_CANCELLATION
            ):
                raise
            if classifications := extract_error_classifications(
                e,
                include_implicit_context=False,
            ):
                classification = select_error_classification(classifications)
                raise_wrapped_application_error(
                    e,
                    fallback_classification=classification,
                    include_implicit_context=False,
                )
            classification = (
                RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID,
                    message="The workflow return expression could not be evaluated",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=e,
                )
                if isinstance(e, TracecatExpressionError)
                else RuntimeErrorClassification.platform(
                    kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
                    message="Tracecat could not finalize the workflow return value",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=e,
                )
            )
            raise_wrapped_application_error(
                e,
                fallback_classification=classification,
                include_implicit_context=False,
            )

    async def _handle_timers(self, task: ActionStatement) -> None:
        """Perform any timing control flow logic (start_delay, wait_until).

        Note
        -----
        - asyncio.sleep() produces a Temporal durable timer when called within a workflow.
        """
        ### Timing control flow logic
        # If we have a retry_until, we need to run wait_until inside.
        # If we have a wait_until, we need to create a durable timer
        if task.wait_until:
            self.logger.debug("Creating wait until timer", wait_until=task.wait_until)

            # Parse the delay until date
            wait_until = await workflow.execute_activity(
                DSLActivities.parse_wait_until_activity,
                task.wait_until,
                start_to_close_timeout=timedelta(seconds=10),
            )
            self.logger.debug("Parsed wait until date", wait_until=wait_until)
            if wait_until is None:
                # Unreachable as this should have been validated at the API level
                raise ApplicationError(
                    "Invalid wait until date",
                    non_retryable=True,
                )

            current_time = datetime.now(UTC)
            self.logger.debug("Current time", current_time=current_time)
            wait_until_dt = datetime.fromisoformat(wait_until)
            if wait_until_dt > current_time:
                duration = wait_until_dt - current_time
                self.logger.debug(
                    "Waiting until", wait_until=wait_until, duration=duration
                )
                await asyncio.sleep(duration.total_seconds())
            else:
                self.logger.warning(
                    "Wait until is in the past, skipping timer",
                    wait_until=wait_until,
                    current_time=current_time,
                )
        # Create a durable timer if we have a start_delay
        elif task.start_delay > 0:
            self.logger.debug("Starting action with delay", delay=task.start_delay)
            # In Temporal 1.9.0+, we can use workflow.sleep() as well
            await asyncio.sleep(task.start_delay)

    async def execute_task(self, task: ActionStatement) -> TaskResult:
        """Execute a task and manage the results."""
        if task.action == PlatformAction.TRANSFORM_GATHER:
            return await self._noop_gather_action(task)
        if task.action in (PlatformAction.LOOP_START, PlatformAction.LOOP_END):
            return await self._noop_loop_action(task)
        if task.retry_policy.retry_until:
            return await self._execute_task_until_condition(task)
        if self._is_executable_action(task):
            # Non-retry-until actions perform one execution attempt.
            self._check_action_execution_limit()
        return await self._execute_task(task)

    async def _execute_task_until_condition(self, task: ActionStatement) -> TaskResult:
        """Execute a task until a condition is met."""
        retry_until = task.retry_policy.retry_until
        if retry_until is None:
            raise ValueError("Retry until is not set")
        ctx = self.context.copy()
        result = None
        while True:
            if self._is_executable_action(task):
                # retry_until executes the action repeatedly; enforce per attempt.
                self._check_action_execution_limit()
            # NOTE: This only works with successful results
            result = await self._execute_task(task)
            ctx["ACTIONS"][task.ref] = result
            self._set_logical_time_context()
            retry_until_result = await workflow.execute_activity(
                DSLActivities.evaluate_single_expression_activity,
                args=(retry_until.strip(), ctx),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
            )
            if not isinstance(retry_until_result, bool):
                try:
                    retry_until_result = bool(retry_until_result)
                except Exception:
                    raise ApplicationError(
                        "Retry until result is not a boolean", non_retryable=True
                    ) from None
            if retry_until_result:
                break
        return result

    @staticmethod
    def _unwrap_temporal_failure_cause(
        error: BaseException,
    ) -> tuple[BaseException, str]:
        """Return the deepest nested Temporal cause and best-effort message."""
        current = error
        seen: set[int] = set()
        # Termination argument:
        # - Each non-breaking iteration adds one new exception object id to `seen`.
        # - If a cause object repeats, we break on the `seen` check (cycle guard).
        # - If `cause` is missing or not an exception, we break.
        # Therefore this traversal cannot loop indefinitely.
        while True:
            current_id = id(current)
            if current_id in seen:
                break
            seen.add(current_id)

            nested = getattr(current, "cause", None)
            if not isinstance(nested, BaseException):
                break
            current = nested

        message = str(current)
        if message:
            return current, message
        outer_message = str(error)
        if outer_message:
            return current, outer_message
        return current, current.__class__.__name__

    @staticmethod
    def _upsert_terminal_error_owner(error: BaseException) -> None:
        """Stamp attribution only when a classified error reaches this boundary."""
        # The escaping error owns terminal attribution. An error handler runs
        # while the original workflow error remains the active exception, so
        # following implicit ``__context__`` here can misclassify an
        # unclassified handler failure as the original error's owner.
        classifications = extract_error_classifications(
            error,
            include_implicit_context=False,
        )
        if not classifications:
            return
        if not workflow.patched(WorkflowPatch.ERROR_OWNER_SEARCH_ATTRIBUTE):
            return

        owner = select_error_classification(classifications).owner
        workflow.upsert_search_attributes(
            [TemporalSearchAttr.ERROR_OWNER.key.value_set(owner.value)]
        )

    @staticmethod
    def _has_user_error_cause(error: BaseException) -> bool:
        classifications = extract_error_classifications(error)
        if (
            classifications
            and select_error_classification(classifications).owner
            is RuntimeErrorOwner.USER
        ):
            return workflow.patched(WorkflowPatch.ERROR_OWNER_CONTROL_FLOW)

        current = error
        seen: set[int] = set()
        while True:
            current_id = id(current)
            if current_id in seen:
                return False
            seen.add(current_id)

            if UserError.matches(current):
                return True

            nested = getattr(current, "cause", None)
            if not isinstance(nested, BaseException):
                return False
            current = nested

    async def _execute_task(self, task: ActionStatement) -> TaskResult:
        """Purely execute a task and manage the results.


        Prelude
        ------
        - Before this point, we've already evaluated conditional branching logic (run_if) and decided
            that this node must be executed.
        - We should now perform any timing control flow logic (start_delay, wait_until).
        - Note that we're not inside an activity here, so any timers created are DURABLE TEMPORAL TIMERS

        Preflight checks
        ---------------
        1. Perform any timing control flow logic
            - Create a durable timer if we have a start_delay
            - Create a durable timer if we have a wait_until
            - If we have both, the wait_until timer will take precedence
        2. Decide whether we're running a child workflow or not
        """
        stream_id = ctx_stream_id.get()
        self.logger.debug(
            "Begin task execution", task_ref=task.ref, stream_id=stream_id
        )
        task_result = TaskResult.from_result(None)

        try:
            await self._handle_timers(task)

            # Do action stuff
            match task.action:
                case PlatformAction.CHILD_WORKFLOW_EXECUTE:
                    # NOTE: We don't support (nor recommend, unless a use case is justified) passing SECRETS to child workflows
                    # Single activity prepares everything: alias resolution, definition fetch, loop iteration data
                    self.logger.trace("Preparing child workflow")
                    try:
                        prepared = await workflow.execute_activity(
                            DSLActivities.prepare_subflow_activity,
                            arg=PrepareSubflowActivityInput(
                                role=self.role,
                                task=task,
                                operand=self._build_action_context(task, stream_id),
                                key=action_collection_prefix(
                                    str(self.workspace_id),
                                    self.wf_exec_id,
                                    stream_id,
                                    task.ref,
                                ),
                                use_committed=(
                                    self.execution_type != ExecutionType.DRAFT
                                ),
                            ),
                            start_to_close_timeout=timedelta(seconds=120),
                            retry_policy=RETRY_POLICIES["activity:fail_fast"],
                        )
                    except Exception as e:
                        if self._has_user_error_cause(e):
                            raise
                        if workflow.patched(WorkflowPatch.ERROR_OWNER_CONTROL_FLOW):
                            raise
                        root_error, root_message = self._unwrap_temporal_failure_cause(
                            e
                        )
                        platform_error = (
                            root_error if isinstance(root_error, Exception) else e
                        )
                        task_result = task_result.with_error(
                            root_message, platform_error.__class__.__name__
                        )
                        raise PlatformExecutionError(platform_error) from e
                    self.logger.trace("Child workflow prepared", prepared=prepared)
                    # Execute child workflow (handles both single and looped)
                    stored_result = await self._execute_child_workflow_prepared(
                        task=task, prepared=prepared
                    )
                    # _execute_child_workflow_prepared returns StoredObject directly
                    # Infer result_typename from the stored data
                    match stored_result:
                        case InlineObject(data=data) as inline:
                            result_typename = inline.typename or type(data).__name__
                        case ExternalObject() as external:
                            result_typename = external.typename or "external"
                        case CollectionObject() as collection:
                            result_typename = collection.typename or "list"
                    task_result = TaskResult(
                        result=stored_result,
                        result_typename=result_typename,
                    )
                    self.logger.trace(
                        "Child workflow completed successfully",
                        stored_result=stored_result,
                    )
                    # action_result handled - skip with_result below
                    action_result = None
                case PlatformAction.AI_SLACKBOT if workflow.patched(
                    AGENT_INTERFACE_ACTIONS_PATCH
                ):
                    self.logger.debug("Executing slackbot agent", task=task)
                    agent_operand = self._build_action_context(task, stream_id)
                    self._set_logical_time_context()
                    prepared = await workflow.execute_activity(
                        DSLActivities.prepare_slackbot_activity,
                        arg=BuildAgentArgsActivityInput(
                            action=task.action,
                            args=dict(task.args),
                            operand=agent_operand,
                            role=self.role,
                            task_environment=task.environment,
                            default_environment=self.run_context.environment,
                            registry_lock=self.registry_lock,
                        ),
                        start_to_close_timeout=timedelta(seconds=60),
                        retry_policy=RETRY_POLICIES["activity:fail_fast"],
                    )
                    succeeded = False
                    try:
                        action_result = await self._run_agent_child(
                            task, prepared.args, stream_id
                        )
                        succeeded = True
                    finally:
                        await self._run_cancellation_safe_cleanup(
                            lambda: self._finalize_slackbot(
                                prepared.context,
                                succeeded=succeeded,
                                environment=prepared.args.environment,
                            ),
                            operation="finalize_slackbot",
                        )
                case PlatformAction.AI_AGENT:
                    self.logger.debug("Executing agent", task=task)
                    agent_operand = self._build_action_context(task, stream_id)
                    self._set_logical_time_context()
                    action_args = await workflow.execute_activity(
                        DSLActivities.build_agent_args_activity,
                        arg=BuildAgentArgsActivityInput(
                            action=task.action,
                            args=dict(task.args),
                            operand=agent_operand,
                            role=self.role,
                            task_environment=task.environment,
                            default_environment=self.run_context.environment,
                            registry_lock=self.registry_lock,
                        ),
                        start_to_close_timeout=timedelta(seconds=60),
                        retry_policy=RETRY_POLICIES["activity:fail_fast"],
                    )
                    action_result = await self._run_agent_child(
                        task, action_args, stream_id
                    )
                case PlatformAction.AI_ACTION:
                    self.logger.debug("Executing AI action", task=task)
                    agent_operand = self._build_action_context(task, stream_id)
                    self._set_logical_time_context()
                    action_args = await workflow.execute_activity(
                        DSLActivities.build_agent_args_activity,
                        arg=BuildAgentArgsActivityInput(
                            action=task.action,
                            args=dict(task.args),
                            operand=agent_operand,
                            role=self.role,
                            task_environment=task.environment,
                            default_environment=self.run_context.environment,
                        ),
                        start_to_close_timeout=timedelta(seconds=60),
                        retry_policy=RETRY_POLICIES["activity:fail_fast"],
                    )
                    session_id = workflow.uuid4()
                    arg = AgentWorkflowArgs(
                        role=self.role,
                        environment=action_args.environment,
                        agent_args=RunAgentArgs(
                            user_prompt=action_args.user_prompt,
                            session_id=session_id,
                            config=AgentConfig(
                                model_name=action_args.model_name,
                                model_provider=action_args.model_provider,
                                catalog_id=action_args.catalog_id,
                                instructions=action_args.instructions,
                                output_type=action_args.output_type,
                                model_settings=action_args.model_settings,
                                retries=action_args.retries,
                                reasoning_effort=action_args.reasoning_effort,
                                base_url=action_args.base_url
                                if action_args.catalog_id is None
                                else None,
                                # AI action has no tools
                                actions=None,
                                tool_approvals=None,
                            ),
                            max_requests=action_args.max_requests,
                            # No tool calls for AI action
                            max_tool_calls=0,
                            timeout_seconds=task.retry_policy.timeout,
                        ),
                        title=self.dsl.title,
                        entity_type=AgentSessionEntity.WORKFLOW,
                        entity_id=self.run_context.wf_id,
                        trigger_chain=self.run_context.trigger_chain,
                        source_wf_exec_id=self.run_context.wf_exec_id,
                    )
                    action_result = await self._run_agent_turn(task, arg, stream_id)
                case PlatformAction.AI_PRESET_AGENT:
                    self.logger.debug("Executing preset agent", task=task)
                    agent_operand = self._build_action_context(task, stream_id)
                    self._set_logical_time_context()
                    preset_action_args = await workflow.execute_activity(
                        DSLActivities.build_preset_agent_args_activity,
                        arg=BuildAgentArgsActivityInput(
                            action=task.action,
                            args=dict(task.args),
                            operand=agent_operand,
                            role=self.role,
                            task_environment=task.environment,
                            default_environment=self.run_context.environment,
                        ),
                        start_to_close_timeout=timedelta(seconds=60),
                        retry_policy=RETRY_POLICIES["activity:platform_retry"],
                    )
                    preset_ref = await workflow.execute_activity(
                        resolve_agent_preset_version_ref_activity,
                        ResolveAgentPresetVersionRefActivityInput(
                            role=self.role,
                            preset_slug=preset_action_args.preset,
                            preset_version=preset_action_args.preset_version,
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=RETRY_POLICIES["activity:platform_retry"],
                    )

                    # Create override config with placeholder model/provider
                    # These will be ignored by DurableAgentWorkflow when preset_slug is present
                    # but are required by AgentConfig schema.
                    override_config = None
                    if (
                        preset_action_args.actions
                        or preset_action_args.instructions
                        or preset_action_args.output_type is not None
                    ):
                        override_config = AgentConfig(
                            model_name="preset-override",
                            model_provider="preset-override",
                            actions=preset_action_args.actions,
                            instructions=preset_action_args.instructions,
                            output_type=preset_action_args.output_type,
                        )

                    session_id = preset_action_args.session_id or workflow.uuid4()
                    agent_role = self.role
                    entity_type = AgentSessionEntity.WORKFLOW
                    entity_id = self.run_context.wf_id
                    reply_thread = None
                    if preset_action_args.channel is not None and workflow.patched(
                        WorkflowPatch.PRESET_AGENT_CHANNEL_REPLY
                    ):
                        # An ownerless channel session, as if the channel had started it.
                        agent_role = self.role.model_copy(update={"user_id": None})
                        entity_type = AgentSessionEntity.EXTERNAL_CHANNEL
                        entity_id = preset_ref.preset_id
                        reply_thread = ChannelReplyThreadInput(
                            role=agent_role,
                            preset_id=preset_ref.preset_id,
                            session_id=session_id,
                            destination=ChannelDestinationRef.from_input(
                                preset_action_args.channel
                            ),
                        )
                        await workflow.execute_activity(
                            check_channel_reply_thread_activity,
                            reply_thread,
                            task_queue=config.TRACECAT__AGENT_QUEUE,
                            start_to_close_timeout=timedelta(seconds=60),
                            retry_policy=RETRY_POLICIES["activity:fail_fast"],
                        )
                    arg = AgentWorkflowArgs(
                        role=agent_role,
                        environment=preset_action_args.environment,
                        agent_args=RunAgentArgs(
                            user_prompt=preset_action_args.user_prompt,
                            session_id=session_id,
                            preset_slug=preset_action_args.preset,
                            preset_version=preset_action_args.preset_version,
                            config=override_config,
                            max_requests=preset_action_args.max_requests,
                            max_tool_calls=preset_action_args.max_tool_calls,
                            timeout_seconds=task.retry_policy.timeout,
                        ),
                        title=self.dsl.title,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        agent_preset_id=preset_ref.preset_id,
                        agent_preset_version_id=preset_ref.preset_version_id,
                        continue_existing_session=preset_action_args.session_id
                        is not None,
                        trigger_chain=self.run_context.trigger_chain,
                        source_wf_exec_id=self.run_context.wf_exec_id,
                    )
                    action_result = await self._run_agent_turn(task, arg, stream_id)
                    if reply_thread is not None:
                        await workflow.execute_activity(
                            open_channel_reply_thread_activity,
                            reply_thread,
                            task_queue=config.TRACECAT__AGENT_QUEUE,
                            start_to_close_timeout=timedelta(seconds=60),
                            retry_policy=RETRY_POLICIES["activity:fail_fast"],
                        )
                case _:
                    # Below this point, we're executing the task
                    self.logger.trace(
                        "Running action",
                        task_ref=task.ref,
                        runtime_config=self.runtime_config,
                    )
                    stored_result = await self._run_action(task)
                    # _run_action returns StoredObject directly
                    # Infer result_typename from the stored data
                    match stored_result:
                        case InlineObject(data=data) as inline:
                            result_typename = inline.typename or type(data).__name__
                        case ExternalObject() as external:
                            result_typename = external.typename or "external"
                        case CollectionObject() as collection:
                            result_typename = collection.typename or "list"
                    task_result = TaskResult(
                        result=stored_result,
                        result_typename=result_typename,
                    )
                    self.logger.trace(
                        "Action completed successfully", stored_result=stored_result
                    )
                    # action_result handled - skip with_result below
                    action_result = None
            if action_result is not None:
                self.logger.trace(
                    "Action completed successfully", action_result=action_result
                )
                task_result = task_result.with_result(action_result)
        # NOTE: By the time we receive an exception, we've exhausted all retry attempts
        # Note that execute_task is called by the scheduler, so we don't have to return ApplicationError
        except (ActivityError, ChildWorkflowError, FailureError) as e:
            if is_cancelled_exception(e) and workflow.patched(
                WorkflowPatch.PRESERVE_TEMPORAL_CANCELLATION
            ):
                raise
            # These are deterministic and expected errors that
            err_type = e.__class__.__name__
            msg = self.ERROR_TYPE_TO_MESSAGE.get(err_type, "Workflow execution failed")
            cause = e if isinstance(e, ApplicationError) else e.cause
            root_error, root_message = self._unwrap_temporal_failure_cause(
                cause if isinstance(cause, BaseException) else e
            )
            self.logger.warning(
                msg,
                role=self.role,
                e=e,
                cause=cause,
                root_cause=root_error,
                root_message=root_message,
                type=err_type,
            )
            match cause:
                case ApplicationError(details=details) if details:
                    err_info = details[0]
                    err_type = cause.type or err_type
                    task_result = task_result.with_error(err_info, err_type)
                    # Reraise the cause, as it's wrapped by the ApplicationError
                    if cause is e:
                        raise
                    raise cause from e
                case ApplicationError() as app_err:
                    err_type = app_err.type or err_type
                    err_message = app_err.message or root_message
                    task_result = task_result.with_error(err_message, err_type)
                    if app_err is e:
                        raise
                    raise app_err from e
                case _:
                    resolved_type = root_error.__class__.__name__
                    self.logger.warning(
                        "Unexpected error cause",
                        cause=cause,
                        root_cause=root_error,
                        root_message=root_message,
                    )
                    task_result = task_result.with_error(root_message, resolved_type)
                    raise ApplicationError(
                        root_message, non_retryable=True, type=resolved_type
                    ) from e

        except PlatformExecutionError:
            raise

        except TracecatExpressionError as e:
            err_type = e.__class__.__name__
            detail = e.detail or "Error occurred when handling an expression"
            raise ApplicationError(detail, non_retryable=True, type=err_type) from e

        except ValidationError as e:
            self.logger.warning("Runtime validation error", error=e.errors())
            task_result = task_result.with_error(e.errors(), ValidationError.__name__)
            raise e
        except Exception as e:
            err_type = e.__class__.__name__
            msg = f"Task execution failed with unexpected error: {e}"
            self.logger.error(
                "Activity execution failed with unexpected error",
                error=msg,
                type=err_type,
            )
            task_result = task_result.with_error(msg, err_type)
            raise ApplicationError(msg, non_retryable=True, type=err_type) from e
        finally:
            self.logger.trace("Setting action result", task_result=task_result)
            context = self.get_context(stream_id)
            context["ACTIONS"][task.ref] = task_result
        return task_result

    ERROR_TYPE_TO_MESSAGE = {
        ActivityError.__name__: "Activity execution failed",
        ChildWorkflowError.__name__: "Child workflow execution failed",
        FailureError.__name__: "Workflow execution failed",
        ValidationError.__name__: "Runtime validation error",
    }

    async def _execute_child_workflow_prepared(
        self,
        task: ActionStatement,
        prepared: PreparedSubflowResult,
    ) -> StoredObject:
        """Execute a child workflow using PreparedSubflowResult.

        For single execution: evaluates trigger_inputs and spawns one child.
        For loops: iterates over prepared.trigger_inputs CollectionObject,
        passing collection + index to each child.
        """
        self.logger.debug("Execute child workflow (prepared)", prepared=prepared)

        # Compute time_anchor for child workflows
        child_time_anchor = self._compute_logical_time()

        if prepared.trigger_inputs is None:
            # Single execution: evaluate trigger_inputs separately
            stream_id = ctx_stream_id.get()
            key = action_key(
                str(self.workspace_id), self.wf_exec_id, stream_id, task.ref
            )
            trigger_inputs = await workflow.execute_activity(
                DSLActivities.evaluate_templated_object_activity,
                arg=EvaluateTemplatedObjectActivityInput(
                    obj=task.args.get("trigger_inputs"),
                    operand=self._build_action_context(task, stream_id),
                    key=key,
                ),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
            )

            runtime_config = prepared.get_config(0)
            sf_run_args = DSLRunArgs.model_construct(
                role=self.role,
                dsl=prepared.dsl,
                wf_id=prepared.wf_id,
                trigger_inputs=trigger_inputs,
                parent_run_context=self.run_context,
                runtime_config=runtime_config,
                execution_type=self.execution_type,
                time_anchor=child_time_anchor,
                registry_lock=prepared.registry_lock,
            )

            return await self._run_child_workflow(task, sf_run_args)
        else:
            # Looped execution: iterate over prepared.trigger_inputs
            return await self._execute_child_workflow_loop_prepared(
                task=task, prepared=prepared, child_time_anchor=child_time_anchor
            )

    async def _execute_child_workflow_loop_prepared(
        self,
        task: ActionStatement,
        prepared: PreparedSubflowResult,
        child_time_anchor: datetime,
    ) -> StoredObject:
        """Execute child workflow loop using PreparedSubflowResult.

        Iterates over prepared.trigger_inputs (CollectionObject), passing
        the collection reference + index to each child workflow.
        """
        loop_strategy = LoopStrategy(task.args.get("loop_strategy", LoopStrategy.BATCH))
        fail_strategy = FailStrategy(
            task.args.get("fail_strategy", FailStrategy.ISOLATED)
        )
        wait_strategy = WaitStrategy(task.args.get("wait_strategy", WaitStrategy.WAIT))
        total_count = prepared.count

        self.logger.trace(
            "Executing child workflow loop (prepared)",
            total_count=total_count,
            loop_strategy=loop_strategy,
            fail_strategy=fail_strategy,
        )

        # Determine logical batch size from strategy and resolve dispatch window.
        requested_batch_size = {
            LoopStrategy.SEQUENTIAL: 1,
            LoopStrategy.BATCH: int(task.args.get("batch_size", 32)),
            LoopStrategy.PARALLEL: total_count,
        }[loop_strategy]
        logical_batch_size, dispatch_window = self._resolve_child_loop_batch_plan(
            total_count=total_count,
            requested_batch_size=requested_batch_size,
        )

        self.logger.debug(
            "Child workflow loop execution plan",
            total_count=total_count,
            requested_batch_size=requested_batch_size,
            logical_batch_size=logical_batch_size,
            dispatch_window=dispatch_window,
            loop_strategy=loop_strategy,
        )
        if dispatch_window < logical_batch_size:
            self.logger.info(
                "Child workflow loop dispatch window capped",
                total_count=total_count,
                requested_batch_size=requested_batch_size,
                logical_batch_size=logical_batch_size,
                dispatch_window=dispatch_window,
            )

        # Process in logical batches and bound per-batch dispatch concurrency.
        all_results: list[StoredObject] = []
        batch_start = 0

        while batch_start < total_count:
            current_batch_size = min(logical_batch_size, total_count - batch_start)
            batch_results = await self._execute_child_workflow_batch_prepared(
                task=task,
                prepared=prepared,
                batch_start=batch_start,
                batch_size=current_batch_size,
                dispatch_window=dispatch_window,
                fail_strategy=fail_strategy,
                wait_strategy=wait_strategy,
                child_time_anchor=child_time_anchor,
            )
            all_results.extend(batch_results)
            batch_start += current_batch_size

        # Synchronize by converting Sequence[StoredObject] -> CollectionObject
        stream_id = ctx_stream_id.get()
        collection = await workflow.execute_activity(
            DSLActivities.synchronize_collection_object_activity,
            SynchronizeCollectionObjectActivityInput(
                collection=all_results,
                key=action_collection_prefix(
                    str(self.workspace_id), self.wf_exec_id, stream_id, task.ref
                ),
            ),
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
        )
        return collection

    async def _execute_child_workflow_batch_prepared(
        self,
        task: ActionStatement,
        prepared: PreparedSubflowResult,
        batch_start: int,
        batch_size: int,
        dispatch_window: int,
        wait_strategy: WaitStrategy,
        fail_strategy: FailStrategy,
        child_time_anchor: datetime,
    ) -> list[StoredObject]:
        """Execute a batch of child workflows with prepared data.

        Passes CollectionObject + index to each child, allowing it to
        retrieve its specific trigger_inputs.
        """

        dispatch_batch: list[
            Awaitable[workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject]]
        ] = []
        launched_handles: list[
            workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject] | BaseException
        ] = []

        for offset in range(batch_size):
            if offset and offset % _CHILD_RUN_ARG_PREP_YIELD_EVERY == 0:
                # Prepared subflow data has already been validated by the
                # activity. Checkpoint before another burst of trusted model
                # construction inside the workflow activation.
                await asyncio.sleep(0)

            loop_index = batch_start + offset
            dispatch_batch.append(
                self._prepare_child_workflow_dispatch(
                    task,
                    prepared,
                    loop_index=loop_index,
                    wait_strategy=wait_strategy,
                    fail_strategy=fail_strategy,
                    child_time_anchor=child_time_anchor,
                )
            )
            if len(dispatch_batch) >= dispatch_window:
                launched_handles.extend(
                    await self._flush_child_workflow_dispatch_batch(dispatch_batch)
                )
                await asyncio.sleep(0)

        if dispatch_batch:
            launched_handles.extend(
                await self._flush_child_workflow_dispatch_batch(dispatch_batch)
            )
        gather_result = await self._gather_dispatched_child_results(
            launched_handles=launched_handles,
            wait_strategy=wait_strategy,
        )

        if fail_strategy == FailStrategy.ALL:
            failures = [
                (index, val)
                for index, val in enumerate(gather_result, start=batch_start)
                if isinstance(val, BaseException)
            ]
            if failures:
                raise_child_failures_application_error(
                    task_ref=task.ref,
                    failures=failures,
                )

        result: list[StoredObject] = []
        for val in gather_result:
            match val:
                case BaseException():
                    result.append(
                        InlineObject(data=dsl_execution_error_from_exception(val))
                    )
                case _:
                    result.append(StoredObjectValidator.validate_python(val))
        return result

    def _prepare_child_workflow_dispatch(
        self,
        task: ActionStatement,
        prepared: PreparedSubflowResult,
        *,
        loop_index: int,
        wait_strategy: WaitStrategy,
        fail_strategy: FailStrategy,
        child_time_anchor: datetime,
    ) -> Awaitable[workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject]]:
        run_args = self._build_prepared_child_run_args(
            prepared=prepared,
            loop_index=loop_index,
            child_time_anchor=child_time_anchor,
        )
        self.logger.trace(
            "Run child workflow batch (prepared)",
            loop_index=loop_index,
            fail_strategy=fail_strategy,
        )
        return self._dispatch_child_workflow(
            task,
            run_args,
            loop_index=loop_index,
            wait_strategy=wait_strategy,
        )

    def _build_prepared_child_run_args(
        self,
        *,
        prepared: PreparedSubflowResult,
        loop_index: int,
        child_time_anchor: datetime,
    ) -> DSLRunArgs:
        return DSLRunArgs.model_construct(
            role=self.role,
            dsl=prepared.dsl,
            wf_id=prepared.wf_id,
            trigger_inputs=prepared.get_trigger_input_at(loop_index),
            parent_run_context=self.run_context,
            runtime_config=prepared.get_config(loop_index),
            execution_type=self.execution_type,
            time_anchor=child_time_anchor,
            registry_lock=prepared.registry_lock,
        )

    async def _flush_child_workflow_dispatch_batch(
        self,
        dispatch_batch: list[
            Awaitable[workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject]]
        ],
    ) -> list[workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject] | BaseException]:
        launched_handles = await asyncio.gather(
            *dispatch_batch,
            return_exceptions=True,
        )
        dispatch_batch.clear()
        return list(launched_handles)

    async def _gather_dispatched_child_results(
        self,
        launched_handles: list[
            workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject] | BaseException
        ],
        wait_strategy: WaitStrategy,
    ) -> list[StoredObject | BaseException]:
        """Resolve dispatched child handles into ordered results."""
        # For detached workflows, return immediately with workflow IDs
        # instead of waiting for completion
        if wait_strategy == WaitStrategy.DETACH:
            return [
                handle_or_exc
                if isinstance(handle_or_exc, BaseException)
                else InlineObject(data=handle_or_exc.id)
                for handle_or_exc in launched_handles
            ]

        # Await successful handles and pass through dispatch-time failures,
        # preserving the original order in a single gather call.
        async def _resolve(
            h: workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject] | BaseException,
        ) -> StoredObject | BaseException:
            return h if isinstance(h, BaseException) else await h

        return await asyncio.gather(
            *(_resolve(h) for h in launched_handles),
            return_exceptions=True,
        )

    async def _compile_dependencies(self) -> None:
        """Record dependencies once; old histories retain their original commands."""
        if not workflow.patched(WorkflowPatch.COMPILE_DSL_DEPENDENCIES):
            return
        try:
            self.dependency_plan = await workflow.execute_activity(
                DSLActivities.compile_dsl_dependencies_activity,
                args=[self.dsl],
                start_to_close_timeout=self.start_to_close_timeout,
                retry_policy=RETRY_POLICIES["activity:fail_slow"],
            )
        except ActivityError as error:
            if isinstance(error.cause, ApplicationError):
                raise error.cause from error
            raise

    async def _handle_return(self) -> StoredObject:
        self.logger.debug("Handling return", context=self.context)
        if self.dsl.returns is None:
            match config.TRACECAT__WORKFLOW_RETURN_STRATEGY:
                case "context":
                    # NOTE: This is used only during testing so we always return it inline
                    self.logger.trace("Returning DSL context")
                    self.context.pop("ENV", None)
                    return InlineObject(data=self.context)
                case "minimal":
                    return InlineObject(data=self.run_context)
        # Return some custom value that should be evaluated
        self.logger.trace("Returning value from expression")
        self._set_logical_time_context()
        key = return_key(str(self.workspace_id), self.wf_exec_id)
        operand = self.context
        if self.dependency_plan is not None:
            operand = self.context.copy()
            operand["ACTIONS"] = {
                ref: self.context["ACTIONS"][ref]
                for ref in self.dependency_plan.returns
                if ref in self.context["ACTIONS"]
            }
        return await workflow.execute_activity(
            DSLActivities.resolve_return_expression_activity,
            arg=EvaluateTemplatedObjectActivityInput(
                obj=self.dsl.returns, operand=operand, key=key
            ),
            start_to_close_timeout=self.start_to_close_timeout,
            retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
        )

    async def _load_published_workflow_definition(
        self,
        workflow_id: identifiers.WorkflowID,
    ) -> WorkflowDefinitionActivityResult:
        """Load a published definition and preserve classified activity failures."""
        try:
            return await self._get_workflow_definition(workflow_id)
        except ActivityError as error:
            if isinstance(
                error.cause, ApplicationError
            ) and extract_error_classification(error.cause):
                self._upsert_terminal_error_owner(error.cause)
                raise error.cause from error
            raise
        except TracecatException as error:
            self.logger.error("Failed to fetch workflow definition")
            raise ApplicationError(
                "Failed to fetch workflow definition",
                non_retryable=True,
                type=error.__class__.__name__,
            ) from error

    async def _get_workflow_definition(
        self, workflow_id: identifiers.WorkflowID, version: int | None = None
    ) -> WorkflowDefinitionActivityResult:
        activity_inputs = GetWorkflowDefinitionActivityInputs(
            role=self.role, workflow_id=workflow_id, version=version
        )

        self.logger.debug(
            "Running get workflow definition activity", activity_inputs=activity_inputs
        )
        return await workflow.execute_activity(
            get_workflow_definition_activity,
            arg=activity_inputs,
            start_to_close_timeout=self.start_to_close_timeout,
            retry_policy=RETRY_POLICIES["activity:fail_slow"],
        )

    async def _get_schedule_trigger_inputs(
        self, schedule_id: identifiers.ScheduleUUID, worflow_id: identifiers.WorkflowID
    ) -> StoredObject | None:
        """Get the trigger inputs for a schedule.

        Raises
        ------
        TracecatNotFoundError
            If the schedule is not found.
        """
        activity_inputs = GetScheduleActivityInputs(
            role=self.role, schedule_id=schedule_id, workflow_id=worflow_id
        )

        self.logger.debug(
            "Running get schedule activity", activity_inputs=activity_inputs
        )
        result = await workflow.execute_activity(
            WorkflowSchedulesService.get_schedule_trigger_inputs_activity,
            arg=activity_inputs,
            start_to_close_timeout=self.start_to_close_timeout,
            retry_policy=RETRY_POLICIES["activity:fail_fast"],
        )
        return StoredObjectValidator.validate_python(result) if result else None

    def _get_scheduled_start_time(self, wf_info: workflow.Info) -> datetime | None:
        """Extract TemporalScheduledStartTime from search attributes if available.

        This is the intended schedule time for scheduled workflows, which may differ
        from the actual start time if the worker was delayed.
        """
        from temporalio.common import SearchAttributeKey

        try:
            key = SearchAttributeKey.for_datetime("TemporalScheduledStartTime")
            return wf_info.typed_search_attributes.get(key)
        except Exception:
            return None

    async def _noop_gather_action(self, task: ActionStatement) -> Any:
        # Parent stream
        stream_id = ctx_stream_id.get()
        self.logger.debug(
            "Noop gather action", action_ref=task.ref, stream_id=stream_id
        )
        new_context = self._build_action_context(task, stream_id)

        arg = RunActionInput(
            task=task,
            run_context=self.run_context,
            exec_context=new_context,
            stream_id=stream_id,
            registry_lock=self.registry_lock,
        )

        return await workflow.execute_activity(
            DSLActivities.noop_gather_action_activity,
            args=(arg, self.role),
            start_to_close_timeout=timedelta(
                seconds=task.start_delay + task.retry_policy.timeout
            ),
            retry_policy=RetryPolicy(
                maximum_attempts=task.retry_policy.max_attempts,
            ),
        )

    async def _noop_loop_action(self, task: ActionStatement) -> Any:
        """Record a no-op activity for loop start/end interface actions."""
        stream_id = ctx_stream_id.get()
        self.logger.debug("Noop loop action", action_ref=task.ref, stream_id=stream_id)
        new_context = self._build_action_context(task, stream_id)
        # build_stream_aware_context is sparse and only includes referenced ACTIONS.
        # Loop control actions store scheduler metadata on their own ref
        # (iteration/continue), so we must explicitly include that self result.
        own_result = self.scheduler.get_stream_aware_action_result(task.ref, stream_id)
        if own_result is not None:
            actions = dict(new_context.get("ACTIONS", {}))
            actions[task.ref] = own_result
            new_context["ACTIONS"] = actions

        arg = RunActionInput(
            task=task,
            run_context=self.run_context,
            exec_context=new_context,
            stream_id=stream_id,
            registry_lock=self.registry_lock,
        )

        activity_fn = (
            DSLActivities.noop_loop_start_activity
            if task.action == PlatformAction.LOOP_START
            else DSLActivities.noop_loop_end_activity
        )

        return await workflow.execute_activity(
            activity_fn,
            args=(arg, self.role),
            start_to_close_timeout=timedelta(
                seconds=task.start_delay + task.retry_policy.timeout
            ),
            retry_policy=RetryPolicy(
                maximum_attempts=task.retry_policy.max_attempts,
            ),
        )

    async def _run_agent_child(
        self,
        task: ActionStatement,
        action_args: AgentActionArgs,
        stream_id: StreamID,
    ) -> AgentOutput:
        """Run an agent action built from agent action arguments."""
        session_id = action_args.session_id or workflow.uuid4()
        arg = AgentWorkflowArgs(
            role=self.role,
            environment=action_args.environment,
            agent_args=RunAgentArgs(
                user_prompt=action_args.user_prompt,
                session_id=session_id,
                config=AgentConfig(
                    model_name=action_args.model_name,
                    model_provider=action_args.model_provider,
                    catalog_id=action_args.catalog_id,
                    instructions=action_args.instructions,
                    output_type=action_args.output_type,
                    model_settings=action_args.model_settings,
                    retries=action_args.retries,
                    reasoning_effort=action_args.reasoning_effort,
                    base_url=action_args.base_url,
                    actions=action_args.actions,
                    tool_approvals=action_args.tool_approvals,
                    tool_tunnels=action_args.tool_tunnels,
                    agents=action_args.agents,
                    mcp_servers=action_args.mcp_servers,
                ),
                max_requests=action_args.max_requests,
                max_tool_calls=action_args.max_tool_calls,
                timeout_seconds=task.retry_policy.timeout,
            ),
            title=self.dsl.title,
            entity_type=AgentSessionEntity.WORKFLOW,
            entity_id=self.run_context.wf_id,
            continue_existing_session=action_args.session_id is not None,
            trigger_chain=self.run_context.trigger_chain,
            source_wf_exec_id=self.run_context.wf_exec_id,
        )
        return await self._run_agent_turn(task, arg, stream_id)

    async def _run_agent_turn(
        self,
        task: ActionStatement,
        arg: AgentWorkflowArgs,
        stream_id: StreamID,
    ) -> AgentOutput:
        """Run an agent action's turn on its session's backend.

        The built-in backend runs the durable agent workflow directly. Another
        backend's turn runs under a Tracecat parent workflow that starts it by
        type name, the way case comments run theirs, and returns its output as
        an AgentOutput.
        """
        backend_id: str | None = None
        if workflow.patched(WorkflowPatch.AGENT_ACTIONS_ON_SESSION_BACKEND):
            selected = await workflow.execute_activity(
                select_workflow_agent_backend_activity,
                arg,
                # The agent worker has the installed backends.
                task_queue=config.TRACECAT__AGENT_QUEUE,
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RETRY_POLICIES["activity:fail_slow"],
            )
            backend_id = selected.backend_id
        wf_info = workflow.info()
        search_attributes = _build_agent_child_search_attributes(wf_info, task.ref)
        memo = AgentActionMemo(
            action_ref=task.ref,
            action_title=task.title,
            stream_id=stream_id or ROOT_STREAM,
            mask_output=task.mask_output,
        ).model_dump()
        if backend_id is not None:
            run_id = workflow.uuid4()
            return await workflow.execute_child_workflow(
                WorkflowAgentTurnWorkflow.run,
                WorkflowAgentTurnInput(run_id=run_id, backend_id=backend_id, args=arg),
                id=workflow_agent_turn_workflow_id(run_id),
                # A session taken over from this turn claims this ID first. Then
                # this start is rejected rather than running beside the new turn.
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                task_queue=config.TRACECAT__AGENT_QUEUE,
                execution_timeout=wf_info.execution_timeout,
                task_timeout=wf_info.task_timeout,
                search_attributes=search_attributes,
                memo=memo,
            )
        return await workflow.execute_child_workflow(
            DurableAgentWorkflow.run,
            arg=arg,
            id=AgentWorkflowID(arg.agent_args.session_id),
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            # Route to agent worker queue for session activities
            task_queue=config.TRACECAT__AGENT_QUEUE,
            execution_timeout=wf_info.execution_timeout,
            task_timeout=wf_info.task_timeout,
            search_attributes=search_attributes,
            memo=memo,
        )

    def _build_action_context(
        self, task: ActionStatement, stream_id: StreamID
    ) -> ExecutionContext:
        """Construct the execution context for an action with resolved dependencies."""
        return self.scheduler.build_stream_aware_context(task, stream_id)

    def _compute_logical_time(self) -> datetime:
        """Compute the current logical time = time_anchor + elapsed workflow time.

        This provides deterministic time during workflow replay since workflow.now()
        is recorded in history and replayed identically.
        """
        elapsed = workflow.now() - self.wf_start_time
        return self.time_anchor + elapsed

    def _set_logical_time_context(self) -> None:
        """Set ctx_logical_time for deterministic FN.now() in template evaluations."""
        ctx_logical_time.set(self._compute_logical_time())

    async def _run_action(self, task: ActionStatement) -> StoredObject:
        # XXX(perf): We shouldn't pass the full execution context to the activity
        # We should only keep the contexts that are needed for the action
        stream_id = ctx_stream_id.get()
        new_context = self._build_action_context(task, stream_id)

        # Inject current logical_time into the workflow context for FN.now() etc.
        if env_context := new_context.get("ENV"):
            if workflow_ctx := env_context.get("workflow"):
                workflow_ctx["logical_time"] = self._compute_logical_time()

        # Check if action has environment override
        run_context = self.run_context
        if task.environment is not None:
            environment = task.environment.strip()
            # If it's an expr
            if is_template_only(environment):
                # Evaluate the environment expression
                self._set_logical_time_context()
                environment = await workflow.execute_activity(
                    DSLActivities.evaluate_single_expression_activity,
                    args=(task.environment, new_context),
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
                )
            # Create a new run context with the overridden environment
            run_context = self.run_context.model_copy(
                update={"environment": environment}
            )

        # Tells us where to get the redis stream
        # Legacy histories ran slackbot here without a stream id;
        # allocating one now would shift the deterministic uuid sequence on replay.
        session_id = (
            workflow.uuid4()
            if PlatformAction.is_streamable(task.action)
            and workflow.patched(AGENT_INTERFACE_ACTIONS_PATCH)
            else None
        )

        arg = RunActionInput(
            task=task,
            run_context=run_context,
            exec_context=new_context,
            stream_id=stream_id,
            session_id=session_id,
            registry_lock=self.registry_lock,
        )

        return await self._execute_action_activity(task, arg)

    async def _execute_action_activity(
        self, task: ActionStatement, arg: RunActionInput
    ) -> StoredObject:
        """Dispatch an action using either X1 workflow-owned user retries or legacy retries."""
        if self._workflow_owned_user_retries:
            stored = await self._execute_action_activity_x1(task, arg)
        else:
            stored = await self._execute_action_activity_legacy(task, arg)

        if (pending := parse_pending_result_persistence(stored)) is not None:
            stored = await self._persist_deferred_action_result(task, arg, pending)

        return StoredObjectValidator.validate_python(stored)

    async def _execute_action_activity_legacy(
        self, task: ActionStatement, arg: RunActionInput
    ) -> Any:
        """Legacy action dispatch (pre-X1 histories and Deploy 1 flag-off runs).

        Retains the single-retry interruption branches for heartbeat timeouts
        and ``WorkerShutdown`` so pre-deploy histories replay identically.
        """
        try:
            try:
                return await self._execute_action_activity_once(task, arg)
            except ActivityError as exc:
                if not self._should_retry_interrupted_action(task, exc.cause):
                    raise
                self.logger.warning(
                    "Retrying action after executor interruption",
                    task_ref=task.ref,
                    cause_type=type(exc.cause).__name__,
                )
                return await self._execute_action_activity_once(task, arg)
        except ActivityError as exc:
            self._raise_classified_activity_interruption(task, arg, exc)
            raise

    async def _execute_action_activity_x1(
        self, task: ActionStatement, arg: RunActionInput
    ) -> Any:
        """Dispatch an action with workflow-owned user retries and uncapped platform retries.

        Temporal retries platform failures indefinitely (``maximum_attempts=0``,
        ``2s -> 300s``) with zero workflow history growth while holding
        ``_run_throttle``. Retryable user failures return a
        ``WorkflowUserRetryMarker`` on a transport-non-retryable
        ``ApplicationError``; this loop releases ``_run_throttle`` (and the
        executor has already released its org lease), sleeps for exponential
        backoff (``1s * 2**(attempt-1)``, capped at ``100s``), and re-dispatches
        with the next logical ``user_attempt``.

        When ``task.retry_policy.max_attempts == 0`` (unlimited user retries),
        the executor raises plain retryable errors and Temporal owns retries
        with zero workflow history growth.
        """
        max_attempts = task.retry_policy.max_attempts
        if max_attempts == 0:
            unlimited_arg = arg.model_copy(
                update={
                    "workflow_owned_user_retries": True,
                    "user_attempt": 1,
                }
            )
            try:
                return await self._execute_action_activity_once(
                    task,
                    unlimited_arg,
                    retry_policy=_X1_PLATFORM_RETRY_POLICY,
                    admission_max_attempts=0,
                )
            except ActivityError as exc:
                self._raise_classified_activity_interruption(task, arg, exc)
                raise

        max_user_attempts = max(1, max_attempts)
        for user_attempt in range(1, max_user_attempts + 1):
            attempt_arg = arg.model_copy(
                update={
                    "workflow_owned_user_retries": True,
                    "user_attempt": user_attempt,
                }
            )
            try:
                return await self._execute_action_activity_once(
                    task,
                    attempt_arg,
                    retry_policy=_X1_PLATFORM_RETRY_POLICY,
                    admission_max_attempts=0,
                )
            except ActivityError as exc:
                marker = extract_workflow_user_retry_marker(exc)
                if marker is not None and user_attempt < max_user_attempts:
                    delay_seconds = (
                        marker.retry_delay_seconds
                        if (
                            marker.retry_delay_seconds is not None
                            and math.isfinite(marker.retry_delay_seconds)
                            and marker.retry_delay_seconds >= 0
                        )
                        else float(
                            min(
                                1 << min(user_attempt - 1, 7),
                                int(_X1_USER_RETRY_MAX_BACKOFF_SECONDS),
                            )
                        )
                    )
                    self.logger.info(
                        "Retrying action after retryable user error",
                        task_ref=task.ref,
                        user_attempt=user_attempt,
                        max_attempts=max_user_attempts,
                        backoff_seconds=delay_seconds,
                    )
                    await workflow.sleep(timedelta(seconds=delay_seconds))
                    continue
                self._raise_classified_activity_interruption(task, arg, exc)
                raise
        raise RuntimeError("Unreachable: X1 user retry loop must return or raise")

    @staticmethod
    def _raise_classified_activity_interruption(
        task: ActionStatement, arg: RunActionInput, exc: ActivityError
    ) -> None:
        """Classify terminal WorkerShutdown and HeartbeatTimeout interruptions."""
        # Classifying changes terminal owner attribution and error-path
        # control flow, so pre-patch histories keep the unclassified error.
        if is_worker_shutdown_error(exc.cause) and workflow.patched(
            WorkflowPatch.ACTION_WORKER_SHUTDOWN_RETRY
        ):
            raise_worker_shutdown_error(
                exc.cause, ref=task.ref, stream_id=arg.stream_id
            )
        if (
            isinstance(exc.cause, TemporalTimeoutError)
            and exc.cause.type is TimeoutType.HEARTBEAT
            and workflow.patched(WorkflowPatch.ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION)
        ):
            raise_heartbeat_timeout_error(
                exc.cause, ref=task.ref, stream_id=arg.stream_id
            )

    async def _persist_deferred_action_result(
        self,
        task: ActionStatement,
        arg: RunActionInput,
        pending: PendingResultPersistence,
    ) -> Any:
        """Persist an inline action result via the write-only persistence activity."""
        if self._deferred_persist_semaphore is None:
            self._deferred_persist_semaphore = asyncio.Semaphore(1)
        # Serialize deferred persist dispatches per workflow so N parallel 1 MiB
        # deferrals in one workflow task never batch >4 MiB into a single gRPC
        # RespondWorkflowTaskCompleted request.
        async with self._deferred_persist_semaphore:
            self.logger.warning(
                "Action result deferred for persistence; scheduling write-only persist activity",
                task_ref=task.ref,
                storage_key=pending.key,
            )
            try:
                return await workflow.execute_activity(
                    "persist_action_result_activity",
                    args=(
                        PersistActionResultInput(
                            key=pending.key,
                            data=pending.data,
                            typename=pending.typename,
                            task_ref=task.ref,
                            wf_id=str(arg.run_context.wf_id),
                            wf_exec_id=arg.run_context.wf_exec_id,
                            stream_id=str(arg.stream_id),
                        ),
                        self.role,
                    ),
                    task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=2),
                        maximum_interval=timedelta(minutes=5),
                        maximum_attempts=0,
                    ),
                )
            except ActivityError as exc:
                if is_cancelled_exception(exc) and workflow.patched(
                    WorkflowPatch.PRESERVE_TEMPORAL_CANCELLATION
                ):
                    raise
                # A persistence failure happens after the action already ran; treat
                # it as a platform failure so action `.error` edges cannot mask it.
                cause = exc.cause if isinstance(exc.cause, Exception) else exc
                raise PlatformExecutionError(cause) from exc

    @staticmethod
    def _should_retry_interrupted_action(
        task: ActionStatement, cause: BaseException | None
    ) -> bool:
        """Retry an executor interruption once when Temporal will not retry it.

        Each patch is checked only for its own failure so the marker is recorded
        exactly where the retry decision is made.
        """
        if task.retry_policy.max_attempts != 1:
            return False
        if isinstance(cause, TemporalTimeoutError):
            return cause.type is TimeoutType.HEARTBEAT and workflow.patched(
                WorkflowPatch.ACTION_HEARTBEAT_TIMEOUT_RETRY
            )
        if is_worker_shutdown_error(cause):
            return workflow.patched(WorkflowPatch.ACTION_WORKER_SHUTDOWN_RETRY)
        return False

    async def _execute_action_activity_once(
        self,
        task: ActionStatement,
        arg: RunActionInput,
        *,
        retry_policy: RetryPolicy | None = None,
        admission_max_attempts: int | None = None,
    ) -> Any:
        """Dispatch to the executor, waiting durably while the org is at its limit."""

        async def dispatch(max_attempts: int, probe_id: str | None) -> Any:
            # A probe asks the executor to signal its admission, and a run that
            # handles the wake asks to be queued if refused (see RunAdmission).
            update: dict[str, bool] = {}
            if probe_id is not None:
                update["ack_admission"] = True
            if self._admission_wake_enabled:
                update["wake_on_release"] = True
            if config.TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED:
                update["allow_inline_persist_fallback"] = True
            run_input = arg.model_copy(update=update) if update else arg
            effective_retry_policy = (
                retry_policy
                if retry_policy is not None
                else RetryPolicy(maximum_attempts=max_attempts)
            )
            # Dispatch to ExecutorWorker on shared-action-queue
            # Using string activity name since it's registered on a different worker
            return await workflow.execute_activity(
                "execute_action_activity",
                args=(run_input, self.role),
                activity_id=probe_id,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                # The executor enforces the action timeout around the function call.
                # This ceiling also allows for platform work in the activity.
                start_to_close_timeout=timedelta(
                    seconds=task.retry_policy.timeout
                    + config.TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT
                ),
                heartbeat_timeout=timedelta(
                    seconds=config.TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT
                )
                if config.TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT > 0
                else None,
                retry_policy=effective_retry_policy,
            )

        effective_max_attempts = (
            task.retry_policy.max_attempts
            if admission_max_attempts is None
            else admission_max_attempts
        )
        if self._run_throttle is None:
            return await self._action_admission.execute(
                dispatch, max_attempts=effective_max_attempts
            )
        # Run throttle: hold one place from dispatch to result, including any
        # wait for capacity (and, under X1, Temporal platform-retry backoff;
        # user-retry backoff sleeps outside this semaphore). The executor frees
        # its lease before the result arrives, so the next dispatch here is
        # admitted unless another run took the unit.
        async with self._run_throttle:
            return await self._action_admission.execute(
                dispatch, max_attempts=effective_max_attempts
            )

    async def _run_child_workflow(
        self, task: ActionStatement, run_args: DSLRunArgs, loop_index: int | None = None
    ) -> StoredObject:
        """Each run subflow call needs to know the object ref location of the trigger inputs.

        It should either receive as trigger inputs:
        - CollectionObject + loop_index
        - Single InlineObject / ExternalObject

        """
        wait_strategy = WaitStrategy(
            task.args.get("wait_strategy") or WaitStrategy.DETACH
        )
        self.logger.debug(
            "Running child workflow",
            wait_strategy=wait_strategy,
        )
        child_wf_handle = await self._dispatch_child_workflow(
            task,
            run_args,
            wait_strategy=wait_strategy,
            loop_index=loop_index,
        )
        match wait_strategy:
            case WaitStrategy.DETACH:
                return InlineObject(data=child_wf_handle.id)
            case WaitStrategy.WAIT:
                result = await child_wf_handle
                return StoredObjectValidator.validate_python(result)
            case _:
                raise ApplicationError(
                    (
                        "Invalid wait strategy: "
                        f"wait_strategy must be one of {WaitStrategy.values()}"
                    ),
                    non_retryable=True,
                    type="InvalidWaitStrategy",
                )

    async def _dispatch_child_workflow(
        self,
        task: ActionStatement,
        run_args: DSLRunArgs,
        *,
        wait_strategy: WaitStrategy,
        loop_index: int | None = None,
    ) -> workflow.ChildWorkflowHandle[DSLWorkflow, StoredObject]:
        wf_exec_id = identifiers.workflow.generate_exec_id(run_args.wf_id)
        wf_info = workflow.info()
        stream_id = ctx_stream_id.get()
        memo = ChildWorkflowMemo(
            action_ref=task.ref,
            loop_index=loop_index,
            wait_strategy=wait_strategy,
            stream_id=stream_id,
            mask_output=task.mask_output,
        ).model_dump()
        self.logger.debug(
            "Dispatching child workflow",
            wait_strategy=wait_strategy,
            memo=memo,
        )
        return await workflow.start_child_workflow(
            DSLWorkflow.run,
            run_args,
            id=wf_exec_id,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            # Propagate the parent workflow attributes to the child workflow
            task_queue=wf_info.task_queue,
            execution_timeout=wf_info.execution_timeout,
            task_timeout=wf_info.task_timeout,
            memo=memo,
            search_attributes=wf_info.typed_search_attributes,
            parent_close_policy=(
                workflow.ParentClosePolicy.ABANDON
                if wait_strategy == WaitStrategy.DETACH
                else workflow.ParentClosePolicy.TERMINATE  # Default is TERMINATE
            ),
        )

    async def _handle_application_error(
        self,
        args: DSLRunArgs,
        error: ApplicationError,
        *,
        stamp_terminal_owner: bool,
    ) -> Never:
        """Run an error handler before stamping the error that remains terminal."""
        self.logger.warning(
            "Error running workflow, running error handler",
            type=error.__class__.__name__,
        )
        handler_failure: Exception | None = None
        try:
            handler_wf_id = await self._get_error_handler_workflow_id(args)
            if handler_wf_id is None:
                self.logger.warning("No error handler workflow ID found, raising error")
            else:
                if error.details:
                    err_info_map = error.details[0]
                    self.logger.info("Raising error info", err_info_data=err_info_map)
                    if not isinstance(err_info_map, dict):
                        self.logger.error(
                            "Unexpected error info object",
                            err_info_map=err_info_map,
                            type=type(err_info_map).__name__,
                        )
                    errors = adapt_error_handler_details(error.details)
                else:
                    errors = None

                trigger_type = get_trigger_type(workflow.info())
                err_run_args = await self._prepare_error_handler_workflow(
                    message=error.message,
                    handler_wf_id=handler_wf_id,
                    orig_wf_id=args.wf_id,
                    orig_wf_exec_id=self.wf_exec_id,
                    orig_dsl=self.dsl,
                    trigger_type=TriggerType(trigger_type),
                    errors=errors,
                )
                await self._run_error_handler_workflow(err_run_args)
        except Exception as handler_error:
            self.logger.error(
                "Failed to run error handler workflow",
                error_type=type(handler_error).__name__,
            )
            if not workflow.patched(
                WorkflowPatch.PRESERVE_ORIGINAL_ERROR_AFTER_HANDLER_FAILURE
            ):
                if stamp_terminal_owner:
                    self._upsert_terminal_error_owner(handler_error)
                raise handler_error from error
            if is_cancelled_exception(handler_error):
                raise
            handler_failure = handler_error

        # Leave the failed handler in Temporal activity/child history and logs,
        # but keep the classified workflow failure as the terminal cause. The
        # interceptor owns the single terminal search-attribute upsert. Raising
        # outside the handler's except block avoids chaining it back onto `error`.
        if handler_failure is not None:
            raise error from None
        if stamp_terminal_owner:
            self._upsert_terminal_error_owner(error)
        raise error

    async def _get_error_handler_workflow_id(
        self, args: DSLRunArgs
    ) -> WorkflowID | None:
        """Get the error handler workflow ID.

        This is done by checking if the error is a TracecatValidationError or
        TracecatExpressionError.
        """
        return await workflow.execute_activity(
            WorkflowsManagementService.get_error_handler_workflow_id,
            arg=GetErrorHandlerWorkflowIDActivityInputs(args=args, role=self.role),
            start_to_close_timeout=self.start_to_close_timeout,
            retry_policy=RETRY_POLICIES["activity:fail_slow"],
        )

    async def _prepare_error_handler_workflow(
        self,
        *,
        message: str,
        handler_wf_id: WorkflowID,
        orig_wf_id: WorkflowID,
        orig_wf_exec_id: WorkflowExecutionID,
        orig_dsl: DSLInput,
        trigger_type: TriggerType,
        errors: list[ActionErrorInfo] | None = None,
    ) -> DSLRunArgs:
        """Grab a workflow definition and create error handler workflow run args"""

        result = await self._get_workflow_definition(handler_wf_id)
        dsl = result.dsl

        self.logger.debug(
            "Got workflow definition for error handler",
            dsl=dsl,
            dsl_config=dsl.config,
            self_config=self.runtime_config,
        )
        runtime_config = DSLConfig(
            # Override the environment in the runtime config,
            # otherwise use the default provided in the workflow definition
            environment=self.runtime_config.environment,
            timeout=self.runtime_config.timeout,
        )
        self.logger.debug("Runtime config", runtime_config=runtime_config)

        url = None
        if match := re.match(identifiers.workflow.WF_EXEC_ID_PATTERN, orig_wf_exec_id):
            if self.role.workspace_id is None:
                self.logger.warning(
                    "Workspace ID is required to create error handler URL"
                )
            else:
                try:
                    workflow_id = identifiers.workflow.WorkflowUUID.new(
                        match.group("workflow_id")
                    ).short()
                    exec_id = match.group("execution_id")
                    url = (
                        f"{config.TRACECAT__PUBLIC_APP_URL.rstrip('/')}/workspaces/{self.role.workspace_id}"
                        f"/workflows/{workflow_id}/executions/{exec_id}"
                    )
                except Exception as e:
                    self.logger.error("Error parsing workflow execution ID", error=e)

        return DSLRunArgs(
            role=self.role,
            dsl=dsl,
            wf_id=handler_wf_id,
            parent_run_context=ctx_run.get(),
            trigger_inputs=InlineObject(
                data=ErrorHandlerWorkflowInput(
                    message=message,
                    handler_wf_id=handler_wf_id,
                    orig_wf_id=orig_wf_id,
                    orig_wf_exec_id=orig_wf_exec_id,
                    orig_wf_exec_url=url,
                    orig_wf_title=orig_dsl.title,
                    errors=errors,
                    trigger_type=trigger_type,
                )
            ),
            runtime_config=runtime_config,
            execution_type=self.execution_type,
            # Use error handler's own registry_lock from its definition, not parent's
            registry_lock=result.registry_lock,
        )

    async def _run_error_handler_workflow(
        self,
        args: DSLRunArgs,
    ) -> None:
        self.logger.info("Running error handler workflow", args=args)
        wf_exec_id = identifiers.workflow.generate_exec_id(args.wf_id)
        wf_info = workflow.info()
        if args.dsl is None:
            raise ValueError("DSL is required to run error handler workflow")
        # Use Temporal memo to store the action ref in the child workflow run
        memo = ChildWorkflowMemo(action_ref=identifiers.action.ref(args.dsl.title))
        await workflow.execute_child_workflow(
            DSLWorkflow.run,
            args,
            id=wf_exec_id,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            # Propagate the parent workflow attributes to the child workflow
            task_queue=wf_info.task_queue,
            execution_timeout=wf_info.execution_timeout,
            task_timeout=wf_info.task_timeout,
            memo=memo.model_dump(),
            search_attributes=_without_terminal_error_owner(
                wf_info.typed_search_attributes
            ),
        )

    # ==================== Tier Limit Enforcement ====================

    @staticmethod
    def _is_executable_action(task: ActionStatement) -> bool:
        return task.action not in (
            PlatformAction.TRANSFORM_SCATTER,
            PlatformAction.TRANSFORM_GATHER,
        )

    def _resolve_child_loop_batch_plan(
        self,
        *,
        total_count: int,
        requested_batch_size: int,
    ) -> tuple[int, int]:
        """Resolve logical batch size and dispatch window for child loops."""
        logical_batch_size = max(1, min(requested_batch_size, total_count))
        dispatch_window = config.TRACECAT__CHILD_WORKFLOW_DISPATCH_WINDOW
        return logical_batch_size, dispatch_window

    async def _finalize_slackbot(
        self, context: SlackbotContext, *, succeeded: bool, environment: str
    ) -> None:
        """Clear the Slack ack; never let a cleanup failure mask the agent error."""
        try:
            await workflow.execute_activity(
                DSLActivities.finalize_slackbot_activity,
                arg=FinalizeSlackbotActivityInput(
                    role=self.role,
                    registry_lock=self.registry_lock,
                    context=context,
                    succeeded=succeeded,
                    environment=environment,
                ),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RETRY_POLICIES["activity:fail_fast"],
            )
        except Exception as exc:
            if succeeded:
                raise
            self.logger.warning(
                "Slack finalization failed after agent error", error=str(exc)
            )

    async def _run_cancellation_safe_cleanup(
        self,
        cleanup: Callable[[], Coroutine[Any, Any, None]],
        *,
        operation: str,
    ) -> None:
        """Run cleanup to completion even if workflow cancellation is requested."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A terminated or timed-out execution can be evicted while the
            # Worker event loop is shutting down. There is no task left to
            # clean up in that state, and no coroutine should be constructed.
            return
        cleanup_task = loop.create_task(cleanup())
        try:
            await asyncio.shield(cleanup_task)
        except BaseException as e:
            if not is_cancelled_exception(e):
                raise
            self.logger.info(
                "Cancellation requested during cleanup, waiting for cleanup step",
                operation=operation,
            )
            await asyncio.shield(cleanup_task)

    def _check_action_execution_limit(self) -> None:
        """Check if action execution limit has been exceeded.

        Raises ApplicationError if the limit is exceeded.
        """
        max_actions = self._max_actions_per_run
        if max_actions is None:
            return

        self._action_execution_count += 1

        if self._action_execution_count > max_actions:
            classification = RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.TENANT_QUOTA_EXHAUSTED,
                message="The workflow action execution limit was exceeded",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
            )
            raise_application_error_from_classification(classification)
