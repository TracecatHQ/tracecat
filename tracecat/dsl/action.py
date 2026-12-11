from __future__ import annotations

import asyncio
import concurrent.futures
import os
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Never, cast

import dateparser
import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from temporalio import activity
from temporalio.common import RawValue
from temporalio.exceptions import ApplicationError, is_cancelled_exception
from tracecat_ee.agent.schemas import AgentActionArgs, PresetAgentActionArgs
from tracecat_registry import secrets as registry_secrets
from tracecat_registry.integrations.agents.slack import (
    SlackbotContext,
    finalize_slackbot,
    prepare_slackbot,
)

from tracecat import config
from tracecat.agent.common.types import MCPServerConfig
from tracecat.agent.preset.service import AgentPresetService
from tracecat.auth.types import Role
from tracecat.common import is_iterable
from tracecat.concurrency import map_bounded
from tracecat.contexts import ctx_role
from tracecat.dsl.common import (
    MAX_LOOP_ITERATIONS,
    DSLInput,
    ExecuteSubflowArgs,
    PreparedSubflowResult,
    ResolvedSubflowBatch,
    ResolvedSubflowConfig,
)
from tracecat.dsl.compiler import (
    clear_dsl_dependency_plan_cache as clear_dsl_dependency_plan_cache,
)
from tracecat.dsl.compiler import compile_dsl_dependencies_payload
from tracecat.dsl.enums import StreamErrorHandlingStrategy
from tracecat.dsl.error_transport import is_classified_action_error_payload
from tracecat.dsl.schemas import (
    ActionStatement,
    DSLConfig,
    DSLDependencyPlan,
    ExecutionContext,
    MaterializedExecutionContext,
    MaterializedTaskResult,
    RunActionInput,
    StreamID,
    TaskResult,
)
from tracecat.dsl.types import ActionErrorInfo
from tracecat.dsl.validation import (
    format_input_schema_validation_error,
    normalize_trigger_inputs,
)
from tracecat.exceptions import (
    TracecatException,
    TracecatExpressionError,
    TracecatValidationError,
)
from tracecat.executor import registry_resolver
from tracecat.executor.service import get_workspace_variables
from tracecat.expressions.common import ExprContext
from tracecat.expressions.core import TemplateExpression
from tracecat.expressions.eval import (
    collect_expressions,
    eval_templated_object,
    get_iterables_from_expression,
    is_template_only,
)
from tracecat.expressions.schemas import ExpectedField
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.integrations.mcp_validation import MCPValidationError
from tracecat.logger import logger
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.secrets import secrets_manager
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.storage.backends.inline import InlineObjectStorage
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.collection import (
    COLLECTION_IO_MAX_CONCURRENCY,
    COLLECTION_IO_YIELD_EVERY,
    get_collection_item,
    materialize_collection_values,
    store_collection,
)
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    ObjectStorage,
    StoredObject,
    StoredObjectValidator,
    collection_item_key,
    get_object_storage,
    retrieve_stored_object,
)
from tracecat.storage.utils import (
    is_retryable_storage_transport_error,
    serialize_object,
)
from tracecat.temporal.errors import (
    activity_error_boundary,
    build_error_transport_detail,
    extract_error_classification,
    raise_application_error_from_classification,
    raise_wrapped_application_error,
)
from tracecat.temporal.exceptions import UserError
from tracecat.validation.schemas import ValidationDetail

_RUN_SYNC_POLL_INTERVAL_SECONDS = 0.5
_RUN_SYNC_SHUTDOWN_TIMEOUT_SECONDS = 30.0


def _strict_json_equal(left: Any, right: Any) -> bool:
    """Compare JSON-like values strictly without bool/int/float coercion."""
    if left is right:
        return True
    if left != right:
        return False
    try:
        return orjson.dumps(left, option=orjson.OPT_SORT_KEYS) == orjson.dumps(
            right, option=orjson.OPT_SORT_KEYS
        )
    except TypeError:
        return False


class _CollectionItemStageError(Exception):
    """Carry a stage classifier out of a bounded worker so failure is logged once."""

    def __init__(
        self,
        classify: Callable[[Exception], RuntimeErrorClassification],
        error: Exception,
    ) -> None:
        super().__init__()
        self.classify = classify
        self.error = error


class SubflowDefinitionNotFoundError(UserError):
    """A requested child workflow definition could not be resolved."""


class _SharedIOLoop:
    """Single lazily-started background event loop shared by sync DSL activities.

    Sync DSL activities run in a ``ThreadPoolExecutor`` so CPU-bound expression
    evaluation and ``orjson`` serialization cannot trip Temporal's main-loop
    workflow deadlock detector. Sharing one background event loop across all
    activity threads keeps a single cached S3 client (via
    ``tracecat.storage.blob._STORAGE_CLIENTS``) instead of one per thread, while
    propagating the caller's ``contextvars`` per call via
    ``asyncio.run_coroutine_threadsafe``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def _start_loop_locked(self) -> asyncio.AbstractEventLoop:
        ready = threading.Event()
        started_loop: asyncio.AbstractEventLoop | None = None
        start_error: BaseException | None = None

        def _thread_main() -> None:
            nonlocal started_loop, start_error
            loop: asyncio.AbstractEventLoop | None = None
            try:
                # Can fail with OSError (e.g. EMFILE/ENFILE) when allocating
                # selector/self-pipe FDs; capture it so ready.wait() never hangs.
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                started_loop = loop
                loop.call_soon(ready.set)
                loop.run_forever()
            except BaseException as exc:
                if not ready.is_set():
                    start_error = exc
                    ready.set()
                else:
                    logger.warning(
                        "Shared DSL I/O event loop terminated unexpectedly",
                        error=exc,
                    )
            finally:
                if loop is not None:
                    # Detach before draining so callers woken by task
                    # cancellation start a fresh loop instead of submitting to
                    # this closing one. Skip when startup failed since
                    # _start_loop_locked still holds _lock while joining.
                    if start_error is None:
                        with self._lock:
                            if self._loop is loop:
                                self._loop = None
                                self._thread = None
                    self._drain_and_close_loop(loop)

        thread = threading.Thread(
            target=_thread_main,
            name="dsl-sync-io-loop",
            daemon=True,
        )
        thread.start()
        ready.wait()
        if start_error is not None or started_loop is None:
            thread.join(timeout=5.0)
            raise RuntimeError(
                "Failed to start shared DSL I/O event loop"
            ) from start_error

        self._loop = started_loop
        self._thread = thread
        return self._loop

    @staticmethod
    def _drain_and_close_loop(loop: asyncio.AbstractEventLoop) -> None:
        try:
            # Flush any run_coroutine_threadsafe callbacks queued before _loop
            # was detached so their tasks exist before we cancel pending work.
            loop.call_soon(loop.stop)
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            if pending:
                for task in pending:
                    task.cancel()
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        except Exception as exc:
            logger.warning(
                "Failed while draining shared DSL I/O event loop",
                error=exc,
            )
        finally:
            try:
                # Triggers blob._ensure_storage_client_loop_close_hook to close
                # the cached S3 client on this loop before original close().
                loop.close()
            except Exception as exc:
                logger.warning(
                    "Failed to close shared DSL I/O event loop",
                    error=exc,
                )
            asyncio.set_event_loop(None)

    def submit[T: Any](
        self, coro: Coroutine[Any, Any, T]
    ) -> concurrent.futures.Future[T]:
        with self._lock:
            loop = self._loop
            thread = self._thread
            if (
                loop is None
                or thread is None
                or not thread.is_alive()
                or loop.is_closed()
            ):
                loop = self._start_loop_locked()
            try:
                # Submit while holding the lock so every queued callback is
                # ordered strictly before any concurrent shutdown()'s loop.stop().
                return asyncio.run_coroutine_threadsafe(coro, loop)
            except RuntimeError:
                if not loop.is_closed():
                    raise
                loop = self._start_loop_locked()
                return asyncio.run_coroutine_threadsafe(coro, loop)

    def shutdown(self, timeout: float = _RUN_SYNC_SHUTDOWN_TIMEOUT_SECONDS) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    # Loop already closed concurrently.
                    pass

        if thread is None or thread is threading.current_thread():
            return

        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "Timed out waiting for shared DSL I/O event loop thread to stop",
                timeout_seconds=timeout,
            )

    def _reset_after_fork(self) -> None:
        self._lock = threading.Lock()
        self._loop = None
        self._thread = None


_shared_io_loop = _SharedIOLoop()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_shared_io_loop._reset_after_fork)


def shutdown_run_sync_loop(
    timeout: float = _RUN_SYNC_SHUTDOWN_TIMEOUT_SECONDS,
) -> None:
    """Stop and close the shared background I/O loop used by ``run_sync``.

    Closing the loop drains any cached storage client bound to it. Subsequent
    ``run_sync`` calls lazily start a fresh loop.
    """
    _shared_io_loop.shutdown(timeout=timeout)


async def _resolve_mcp_integrations(
    mcp_integration_ids: list[str], *, role: Role
) -> list[MCPServerConfig]:
    try:
        async with AgentPresetService.with_session(role=role) as svc:
            await svc.load_selected_mcp_integrations(mcp_integration_ids)
            servers = await svc.resolve_mcp_integration_refs(mcp_integration_ids)
    except (MCPValidationError, TracecatValidationError) as e:
        raise TracecatValidationError(str(e)) from None
    return servers or []


@dataclass(frozen=True, slots=True)
class _EvaluatedAgentArgs:
    """Evaluated agent action arguments paired with their resolved environment."""

    args: dict[str, Any]
    environment: str


async def _slackbot_secret_context(
    *, role: Role, registry_lock: RegistryLock | None, environment: str
) -> dict[str, str]:
    if not environment or not environment.strip():
        raise TracecatValidationError("Action environment must be a non-empty string")
    if registry_lock is None:
        raise ApplicationError(
            "Registry lock is required for the Slackbot interface",
            non_retryable=True,
        )
    if role.organization_id is None:
        raise ApplicationError(
            "Organization is required for the Slackbot interface",
            non_retryable=True,
        )

    role_token = ctx_role.set(role)
    try:
        await registry_resolver.prefetch_lock(registry_lock, role.organization_id)
        action_secrets = await registry_resolver.collect_action_secrets_from_manifest(
            "ai.slackbot",
            registry_lock,
            role.organization_id,
        )
        resolved = await secrets_manager.get_action_secrets(
            secret_exprs=set(),
            action_secrets=action_secrets,
            environment=environment,
        )
    finally:
        ctx_role.reset(role_token)
    slack = resolved.get("slack")
    if not isinstance(slack, dict) or not isinstance(
        token := slack.get("SLACK_BOT_TOKEN"), str
    ):
        raise ApplicationError(
            "Slack bot credentials are not configured",
            non_retryable=True,
            type="SlackCredentialsError",
        )
    return {"SLACK_BOT_TOKEN": token}


@asynccontextmanager
async def _slackbot_secret_scope(
    *, role: Role, registry_lock: RegistryLock | None, environment: str
) -> AsyncIterator[None]:
    """Bind the resolved Slackbot secret context for the duration of a call."""
    secret_context = await _slackbot_secret_context(
        role=role,
        registry_lock=registry_lock,
        environment=environment,
    )
    token = registry_secrets.set_context(secret_context)
    try:
        yield
    finally:
        registry_secrets.reset_context(token)


async def _apply_mcp_servers(
    evaled_args: dict[str, Any], *, input: BuildAgentArgsActivityInput
) -> None:
    """Resolve explicitly selected MCP integrations in place."""
    if mcp_integration_ids := evaled_args.pop("mcp_integrations", None):
        evaled_args["mcp_servers"] = await _resolve_mcp_integrations(
            mcp_integration_ids, role=input.role
        )


def _strip_string_values(args: dict[str, Any]) -> dict[str, Any]:
    """Strip leading/trailing whitespace from string values in args.

    This ensures expressions like ``  ${{ VARS.x }}  `` are recognized as
    template-only (rather than inline interpolation) so the resolved value
    is returned without surrounding spaces.
    """
    return {k: v.strip() if isinstance(v, str) else v for k, v in args.items()}


def _resolve_environment(
    task_environment: str | None,
    default_environment: str,
    materialized: MaterializedExecutionContext,
) -> str:
    """Resolve effective environment for an agent action.

    Precedence: task_environment > default_environment.
    If task_environment is a template expression it is evaluated against the
    materialized operand.
    """
    if task_environment is None:
        return (
            default_environment
            if default_environment.strip()
            else DEFAULT_SECRETS_ENVIRONMENT
        )
    env = task_environment.strip()
    if is_template_only(env):
        resolved = TemplateExpression(env, operand=materialized).result()
        if not isinstance(resolved, str) or not resolved.strip():
            raise TracecatValidationError(
                "Action environment expression must resolve to a non-empty string"
            )
        return resolved
    if not env:
        raise TracecatValidationError("Action environment must be a non-empty string")
    return env


class ScatterActionInput(BaseModel):
    """Input for the scatter action activity.

    This schema allows the scatter activity to be associated with an action_ref
    in the workflow execution event history.
    """

    task: ActionStatement
    """The scatter action statement (includes ref, title, action)."""

    stream_id: StreamID | None = None
    """Current stream ID for nested scatters."""

    collection: Any
    """The collection expression to evaluate."""

    operand: ExecutionContext
    """Context for expression evaluation."""

    key: str
    """Storage key prefix for the collection."""


class EvaluateLoopedSubflowInputActivityInput(BaseModel):
    """Input for evaluating looped subflow for_each expression."""

    for_each: str | list[str]
    """The for_each expression list."""

    operand: ExecutionContext
    """Context for expression evaluation."""


class SynchronizeCollectionObjectActivityInput(BaseModel):
    collection: list[StoredObject]
    key: str
    """Storage key prefix for the collection."""


class FinalizeGatherActivityInput(BaseModel):
    collection: list[StoredObject]
    key: str
    drop_nulls: bool = False
    error_strategy: StreamErrorHandlingStrategy = StreamErrorHandlingStrategy.PARTITION


class FinalizeGatherActivityResult(BaseModel):
    result: StoredObject
    """Result collection. CollectionObject if externalized, else InlineObject."""
    errors: list[ActionErrorInfo] = Field(default_factory=list)


class BuildAgentArgsActivityInput(BaseModel):
    action: str = "ai.agent"
    args: dict[str, Any]
    operand: ExecutionContext
    role: Role
    task_environment: str | None
    default_environment: str
    registry_lock: RegistryLock | None = None


class PreparedSlackbot(BaseModel):
    """Slackbot agent args paired with the Slack context for finalization."""

    args: AgentActionArgs
    context: SlackbotContext


class FinalizeSlackbotActivityInput(BaseModel):
    role: Role
    registry_lock: RegistryLock
    context: SlackbotContext
    succeeded: bool
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)


class EvaluateTemplatedObjectActivityInput(BaseModel):
    obj: Any
    operand: ExecutionContext
    key: str


class EvaluateForEachActivityInput(BaseModel):
    """Input for evaluating for_each loop iterations with materialized context."""

    task: ActionStatement
    operand: ExecutionContext


class NormalizeTriggerInputsActivityInputs(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    input_schema: dict[str, ExpectedField]
    trigger_inputs: StoredObject | None = None
    key: str


class ResolveSubflowBatchActivityInput(BaseModel):
    """Input for resolving subflow args per batch iteration."""

    task: ActionStatement
    """Full ActionStatement with environment override and args."""

    operand: ExecutionContext
    """Context for expression evaluation."""

    batch_start: int
    """Starting index for this batch."""

    batch_size: int
    """Number of iterations in this batch."""

    key: str
    """Storage key prefix for trigger_inputs CollectionObject."""


class PrepareSubflowActivityInput(BaseModel):
    """Input for prepare_subflow_activity that consolidates all subflow preparation."""

    role: Role
    """Role for service calls."""

    task: ActionStatement
    """Full ActionStatement with args (workflow_alias/id) and optional for_each."""

    operand: ExecutionContext
    """Context for expression evaluation."""

    key: str
    """Storage key prefix for CollectionObject."""

    use_committed: bool = True
    """Use committed WorkflowDefinition alias (True) or draft Workflow alias (False)."""


def run_sync[T: Any](coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine on the shared background I/O loop from a sync thread.

    Propagates the calling thread's ``contextvars`` snapshot per call, polls
    ``future.result`` so Temporal's asynchronous thread cancellation can fire,
    and cancels the scheduled task if the calling thread is interrupted.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        coro.close()
        raise RuntimeError("run_sync() cannot be called from a running event loop")

    try:
        future = _shared_io_loop.submit(coro)
    except BaseException:
        coro.close()
        raise

    try:
        while not future.done():
            concurrent.futures.wait((future,), timeout=_RUN_SYNC_POLL_INTERVAL_SECONDS)
        return future.result()
    except concurrent.futures.CancelledError as exc:
        # The shared background loop terminated/drained while this call was in
        # flight (Temporal activity cancellation injects
        # temporalio.exceptions.CancelledError directly into this thread).
        # Raise a retryable classified error so activity_error_boundary keeps
        # retryability and Temporal can retry on a fresh loop.
        raise_application_error_from_classification(
            RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
                message="Shared DSL I/O event loop stopped before the operation completed",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=exc,
            )
        )
    except BaseException:
        future.cancel()
        raise


def _dump_chunk_ref(stored: StoredObject) -> dict[str, Any]:
    # created_at differs per attempt; omit it so identical retries share chunk keys.
    return stored.model_dump(exclude={"ref": {"created_at"}})


async def _store_collection_as_refs(prefix: str, items: list[Any]) -> CollectionObject:
    """Store collection items as StoredObject handles and persist refs in chunks."""
    storage = get_object_storage()

    async def _store_item(i: int) -> dict[str, Any]:
        stored = await storage.store(collection_item_key(prefix, i), items[i])
        return _dump_chunk_ref(stored)

    refs = await map_bounded(
        range(len(items)),
        _store_item,
        max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
        yield_every=COLLECTION_IO_YIELD_EVERY,
    )
    return await store_collection(prefix, refs, element_kind="stored_object")


async def _retrieve_collection_items(
    storage: ObjectStorage,
    collection: Sequence[StoredObject],
) -> list[Any]:
    """Retrieve collection items with bounded parallelism under materialization boundary."""
    with activity_error_boundary(_materialization_error_classification):
        return await map_bounded(
            collection,
            storage.retrieve,
            max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
            yield_every=COLLECTION_IO_YIELD_EVERY,
        )


async def _store_list_result(key: str, items: list[Any]) -> StoredObject:
    """Store a list as a CollectionObject when result externalization is enabled.

    Falls back to an inline list for non-externalized deployments, which cannot
    use chunked storage.
    """
    if config.TRACECAT__RESULT_EXTERNALIZATION_ENABLED:
        return await _store_collection_as_refs(key, items)
    return InlineObject(data=items, typename="list")


async def _materialize_task_result(
    task_result: TaskResult,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> MaterializedTaskResult:
    """Materialize a TaskResult's StoredObject result to raw value.

    Handles collection_index for scatter items. When set:
    - CollectionObject retrieval resolves a single item via CollectionObject.at(index).
    - InlineObject(list) retrieval resolves the indexed list item directly.

    Args:
        task_result: A TaskResult
        on_bytes: Optional byte-budget callback charged across collection chunks/items.

    Returns:
        MaterializedTaskResult with raw result value
    """
    # Handle Pydantic TaskResult instance
    storage = get_object_storage()
    match task_result.result:
        case InlineObject(data=data):
            if task_result.collection_index is not None and isinstance(data, list):
                raw_result = data[task_result.collection_index]
            else:
                raw_result = data
        case ExternalObject():
            raw_result = await storage.retrieve(task_result.result)
        case CollectionObject() as collection:
            if task_result.collection_index is not None:
                if on_bytes is not None:
                    raw_result = await get_collection_item(
                        collection, task_result.collection_index, on_bytes=on_bytes
                    )
                else:
                    raw_result = await storage.retrieve(
                        collection.at(task_result.collection_index)
                    )
            else:
                raw_result = await materialize_collection_values(
                    collection, on_bytes=on_bytes
                )
        case _:
            raise TypeError(
                "Expected TaskResult.result to be a StoredObject, "
                f"got {type(task_result.result).__name__}"
            )

    return MaterializedTaskResult(
        result=raw_result,
        result_typename=task_result.result_typename,
        error=task_result.error,
        error_typename=task_result.error_typename,
    )


class _MaterializationByteBudget:
    """Shared cumulative byte budget for one materialize_context() call."""

    __slots__ = ("max_bytes", "used_bytes")

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.used_bytes = 0

    def consume(self, size_bytes: int) -> None:
        if size_bytes <= 0:
            return
        self.used_bytes += size_bytes
        if self.used_bytes > self.max_bytes:
            raise MaterializedContextLimitError(
                "Action input context exceeds maximum materialized size "
                f"({self.used_bytes} bytes > {self.max_bytes} bytes)"
            )


class MaterializedContextLimitError(TracecatException):
    """Raised when an action's externalized input context exceeds the host byte cap."""


def _materialization_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify one StoredObject materialization failure."""
    if isinstance(error, MaterializedContextLimitError):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED,
            message=str(error),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    retryable = is_retryable_storage_transport_error(error)
    return RuntimeErrorClassification.platform(
        kind=(
            RuntimeErrorKind.STORAGE_MATERIALIZATION_TRANSPORT_UNAVAILABLE
            if retryable
            else RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA
        ),
        message="Tracecat could not retrieve stored workflow data",
        retry_disposition=(
            RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )


def _trigger_input_storage_initialization_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify failure to initialize trigger-input object storage."""
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
        message="Tracecat could not initialize workflow input storage",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )


def _trigger_input_persistence_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify one normalized trigger-input persistence failure."""
    retryable = is_retryable_storage_transport_error(error)
    return RuntimeErrorClassification.platform(
        kind=(
            RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
            if retryable
            else RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION
        ),
        message="Tracecat could not persist normalized workflow inputs",
        retry_disposition=(
            RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )


def _expression_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify authored expression failures separately from runtime defects."""
    if isinstance(error, (TracecatExpressionError, TracecatValidationError)):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID,
            message="The workflow expression could not be evaluated",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
        message="Tracecat could not evaluate the workflow expression",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )


def _result_persistence_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify result persistence without changing the call-site retry budget."""
    transport_failure = is_retryable_storage_transport_error(error)
    return RuntimeErrorClassification.platform(
        kind=(
            RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
            if transport_failure
            else RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION
        ),
        message="Tracecat could not persist the workflow result",
        retry_disposition=(
            RetryDisposition.RETRYABLE
            if transport_failure
            else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )


def _agent_preparation_error_classification(
    error: Exception,
    *,
    retryable: bool = True,
) -> RuntimeErrorClassification:
    """Classify agent argument preparation at its typed activity boundary."""
    if isinstance(error, (TracecatException, ValidationError, UserError)):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.WORKFLOW_AGENT_INPUT_INVALID,
            message="The agent action inputs are invalid",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED,
        message="Tracecat could not prepare the agent action",
        retry_disposition=(
            RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )


def _agent_preparation_compute_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify deterministic compute/validation failures during agent arg building."""
    return _agent_preparation_error_classification(error, retryable=False)


def _external_stored_object_bytes(stored: StoredObject) -> int:
    """Return known externalized payload size in bytes for OOM budgeting."""
    match stored:
        case ExternalObject(ref=ref):
            return max(0, ref.size_bytes)
        case CollectionObject(manifest_ref=ref):
            return max(0, ref.size_bytes)
        case _:
            return 0


async def materialize_context(ctx: ExecutionContext) -> MaterializedExecutionContext:
    """Retrieve StoredObjects and replace with raw values in context copy.

    With uniform envelope design, TaskResult.result is ALWAYS a StoredObject.
    This function materializes (retrieves) data from the storage layer.

    - InlineObject: data is already present, just unwrap
    - ExternalObject: fetch from S3/MinIO and unwrap

    Caches retrievals within the activity invocation keyed by (bucket, key, sha256).

    Args:
        ctx: Execution context containing ACTIONS, TRIGGER, etc.

    Returns:
        MaterializedExecutionContext with all StoredObjects replaced by raw values.

    Note:
        When ExecutionContext passes through Temporal activities, nested Pydantic
        models (TaskResult, StoredObject) are deserialized as plain dicts. This
        function validates them back to proper types before materialization.
    """
    result: MaterializedExecutionContext = {}

    action_refs: list[str] = []
    trigger_task_idx: int | None = None
    with activity_error_boundary(_materialization_error_classification):
        logger.debug("Materializing context", ctx=ctx, typ=type(ctx))

        # Validate every serialized value before constructing coroutine objects.
        # If a later payload is stale or malformed, this avoids leaking earlier
        # coroutine objects that were never awaited.
        validated_actions: list[tuple[str, TaskResult]] = []
        if actions := ctx.get("ACTIONS"):
            for ref, task_result in actions.items():
                validated_actions.append((ref, TaskResult.model_validate(task_result)))

        validated_trigger: StoredObject | None = None
        if trigger := ctx.get("TRIGGER"):
            validated_trigger = StoredObjectValidator.validate_python(trigger)

        max_context_bytes = config.TRACECAT__EXECUTOR_MAX_MATERIALIZED_CONTEXT_BYTES
        budget = (
            _MaterializationByteBudget(max_context_bytes)
            if max_context_bytes > 0
            else None
        )
        on_bytes = budget.consume if budget is not None else None
        if budget is not None:
            for _, task_result in validated_actions:
                budget.consume(_external_stored_object_bytes(task_result.result))
            if validated_trigger is not None:
                budget.consume(_external_stored_object_bytes(validated_trigger))

        action_refs.extend(ref for ref, _ in validated_actions)
        coros: list[Coroutine[Any, Any, Any]] = [
            _materialize_task_result(task_result, on_bytes=on_bytes)
            for _, task_result in validated_actions
        ]
        if validated_trigger is not None:
            trigger_task_idx = len(action_refs)
            if isinstance(validated_trigger, CollectionObject) and on_bytes is not None:
                if validated_trigger.index is not None:
                    coros.append(
                        get_collection_item(
                            validated_trigger,
                            validated_trigger.index,
                            on_bytes=on_bytes,
                        )
                    )
                else:
                    coros.append(
                        materialize_collection_values(
                            validated_trigger, on_bytes=on_bytes
                        )
                    )
            else:
                coros.append(retrieve_stored_object(validated_trigger))

        materialized_results = await asyncio.gather(*coros)

    # Reconstruct ACTIONS dict with materialized results
    if action_refs:
        result["ACTIONS"] = {
            ref: materialized_results[i] for i, ref in enumerate(action_refs)
        }

    # Extract TRIGGER result if it was materialized
    if trigger_task_idx is not None:
        result["TRIGGER"] = materialized_results[trigger_task_idx]

    # Copy through non-StoredObject fields unchanged
    if env := ctx.get("ENV"):
        result["ENV"] = env
    if secrets := ctx.get("SECRETS"):
        result["SECRETS"] = secrets
    if vars := ctx.get("VARS"):
        result["VARS"] = vars
    if var := ctx.get("var"):
        result["var"] = var

    return result


class ValidateActionActivityInput(BaseModel):
    role: Role
    task: ActionStatement


class DSLActivities:
    """Container for all UDFs registered in the registry."""

    def __new__(cls):
        raise RuntimeError("This class should not be instantiated")

    @classmethod
    def load(cls) -> list[Callable[[RunActionInput], Any]]:
        """Load and return all UDFs in the class."""
        return [
            fn
            for method_name in dir(cls)
            if hasattr(
                fn := getattr(cls, method_name),
                "__temporal_activity_definition",
            )
        ]

    @staticmethod
    @activity.defn
    def compile_dsl_dependencies_activity(
        dsl: RawValue,
    ) -> DSLDependencyPlan | None:
        """Compile optional dependencies off the event loop with bounded TTL caching.

        Invariant: ``DSLDependencyPlan`` is a pure function of the serialized
        ``DSLInput`` payload bytes (with no tenant- or workspace-dependent data),
        and this internal activity is scheduled only by ``DSLWorkflow`` with an
        already-validated ``self.dsl``.
        """
        try:
            encoding = dsl.payload.metadata.get("encoding")
            if encoding not in (None, b"json/plain"):
                raise ValueError(
                    f"Unsupported payload encoding for dependency compilation: {encoding!r}"
                )
            return compile_dsl_dependencies_payload(dsl.payload.data)
        except Exception as error:
            if is_cancelled_exception(error):
                raise
            # Dependency selection is an optimization. Leave expression validation
            # to normal evaluation and do not log potentially sensitive operands.
            logger.warning(
                "Dependency compilation failed; using legacy context selection",
                error_type=type(error).__name__,
            )
            return None

    @staticmethod
    @activity.defn
    def noop_gather_action_activity(input: RunActionInput, role: Role) -> Any:
        """No-op gather action activity."""
        return input.exec_context.get("ACTIONS", {}).get(input.task.ref)

    @staticmethod
    @activity.defn
    def noop_loop_start_activity(input: RunActionInput, role: Role) -> Any:
        """No-op activity for loop start interface actions."""
        return input.exec_context.get("ACTIONS", {}).get(input.task.ref)

    @staticmethod
    @activity.defn
    def noop_loop_end_activity(input: RunActionInput, role: Role) -> Any:
        """No-op activity for loop end interface actions."""
        return input.exec_context.get("ACTIONS", {}).get(input.task.ref)

    @staticmethod
    @activity.defn
    def parse_wait_until_activity(
        wait_until: str,
    ) -> str | None:
        """Parse the wait until datetime. We wrap this in an activity to avoid
        non-determinism errors when using the `dateparser` library
        """
        dt = dateparser.parse(
            wait_until, settings={"TIMEZONE": "UTC", "RETURN_AS_TIMEZONE_AWARE": True}
        )
        return dt.isoformat() if dt else None

    @staticmethod
    @activity.defn
    async def store_workflow_payload_activity(
        key: str,
        data: Any,
    ) -> StoredObject:
        """Store workflow trigger payload and return StoredObject.

        Always returns StoredObject (InlineObject or ExternalObject depending on config/size).
        Temporal serializes Pydantic models automatically.
        """
        with activity_error_boundary(_result_persistence_error_classification):
            return await get_object_storage().store(key, data)

    @staticmethod
    @activity.defn
    def evaluate_single_expression_activity(
        expression: str,
        operand: ExecutionContext,
    ) -> Any:
        """Evaluate a single templated expression.

        Materializes any StoredObjects in operand before evaluation. This ensures
        that expressions evaluate against raw values even when results are externalized.

        Additional validation is performed so that *invalid* or *empty* expressions
        no longer fail silently – instead we raise a ``TracecatExpressionError``
        which will cause the activity to fail fast and surface an explicit error
        to the calling workflow.
        """
        with activity_error_boundary(_materialization_error_classification):
            materialized = run_sync(materialize_context(operand))

        with activity_error_boundary(_expression_error_classification):
            expr_str = expression.strip()

            # Fail fast on empty / whitespace‐only expressions so that users receive a
            # clear error instead of silently evaluating to ``False``.
            if not expr_str:
                raise TracecatExpressionError("Expression cannot be empty")

            # Evaluate the expression. Any parsing / evaluation errors raised inside
            # ``TemplateExpression`` are propagated unchanged so that Temporal marks
            # the activity as failed.
            expr = TemplateExpression(expr_str, operand=materialized)
            return expr.result()

    @staticmethod
    @activity.defn
    def evaluate_templated_object_activity(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        """Evaluate templated objects using the expression engine.

        Materializes any StoredObjects in operand before evaluation. This ensures
        that expressions evaluate against raw values even when results are externalized.
        """
        with activity_error_boundary(_materialization_error_classification):
            materialized = run_sync(materialize_context(input.operand))
        with activity_error_boundary(_expression_error_classification):
            result = eval_templated_object(input.obj, operand=materialized)
        with activity_error_boundary(_result_persistence_error_classification):
            return run_sync(get_object_storage().store(input.key, result))

    @staticmethod
    @activity.defn
    def handle_scatter_input_activity(
        input: ScatterActionInput,
    ) -> StoredObject:
        """Evaluate scatter collection and store for scatter iteration.

        This activity is associated with the scatter action's ref via ScatterActionInput,
        allowing it to appear in workflow execution event history as a compact event.

        Materializes any StoredObjects in operand before evaluation. This ensures
        that expressions evaluate against raw values even when results are externalized.

        Returns CollectionObject if externalized, InlineObject otherwise.
        """
        with activity_error_boundary(_materialization_error_classification):
            materialized = run_sync(materialize_context(input.operand))
        with activity_error_boundary(_expression_error_classification):
            result = eval_templated_object(input.collection, operand=materialized)
            if result is None:
                items: list[Any] = []
            elif not is_iterable(result):
                raise TracecatExpressionError(
                    "The scatter expression must evaluate to an iterable"
                )
            else:
                items = list(result)
        with activity_error_boundary(_result_persistence_error_classification):
            return run_sync(_store_list_result(input.key, items))

    @staticmethod
    @activity.defn
    def handle_looped_subflow_input_activity(
        input: EvaluateLoopedSubflowInputActivityInput,
    ) -> int:
        """Evaluate for_each expression to get iteration count for looped subflows."""
        with activity_error_boundary(_materialization_error_classification):
            materialized = run_sync(materialize_context(input.operand))
        with activity_error_boundary(_expression_error_classification):
            try:
                iterators = get_iterables_from_expression(
                    expr=input.for_each, operand=materialized
                )
            except ValueError as error:
                raise TracecatExpressionError(
                    "The loop expression must evaluate to iterable values"
                ) from error
            return len(list(zip(*iterators, strict=False)))

    @staticmethod
    @activity.defn
    def resolve_subflow_batch_activity(
        input: ResolveSubflowBatchActivityInput,
    ) -> ResolvedSubflowBatch:
        """Resolve subflow args for a batch of loop iterations.

        Evaluates task.args (including DSL primitives like environment, timeout)
        for each iteration in the batch, with var.item patched per iteration.

        Returns:
            ResolvedSubflowBatch with:
            - configs: Single config if all identical, list if varying per iteration
            - trigger_inputs: CollectionObject of evaluated trigger_inputs
        """
        with activity_error_boundary(_subflow_error_classification):
            return _resolve_subflow_batch(input)

    @staticmethod
    @activity.defn
    async def synchronize_collection_object_activity(
        input: SynchronizeCollectionObjectActivityInput,
    ) -> StoredObject:
        """Materialize a list of StoredObjects and store as a single result.

        This activity synchronizes multiple child workflow results (each a StoredObject)
        by materializing each result and combining them into a list, then storing
        that list as a single StoredObject.

        Returns CollectionObject if externalized, InlineObject otherwise.
        """
        # Guard CollectionObject: only use chunked storage when externalization
        # is enabled. Fall back to inline list for non-externalized deployments.
        storage = get_object_storage()
        if config.TRACECAT__RESULT_EXTERNALIZATION_ENABLED:

            async def _sync_item(i: int) -> dict[str, Any]:
                obj = input.collection[i]
                try:
                    value = await storage.retrieve(obj)
                except Exception as error:
                    if is_cancelled_exception(error):
                        raise
                    raise _CollectionItemStageError(
                        _materialization_error_classification, error
                    ) from None
                try:
                    stored = await storage.store(
                        collection_item_key(input.key, i), value
                    )
                except Exception as error:
                    if is_cancelled_exception(error):
                        raise
                    raise _CollectionItemStageError(
                        _result_persistence_error_classification, error
                    ) from None
                return _dump_chunk_ref(stored)

            refs: list[dict[str, Any]] = []
            stage_error: _CollectionItemStageError | None = None
            with activity_error_boundary(_result_persistence_error_classification):
                try:
                    refs = await map_bounded(
                        range(len(input.collection)),
                        _sync_item,
                        max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
                        yield_every=COLLECTION_IO_YIELD_EVERY,
                    )
                except _CollectionItemStageError as err:
                    stage_error = err
            if stage_error is not None:
                with activity_error_boundary(stage_error.classify):
                    raise stage_error.error
            with activity_error_boundary(_result_persistence_error_classification):
                return await store_collection(
                    input.key,
                    refs,
                    element_kind="stored_object",
                )

        values = await _retrieve_collection_items(storage, input.collection)
        return InlineObject(data=values, typename="list")

    @staticmethod
    @activity.defn
    async def finalize_gather_activity(
        input: FinalizeGatherActivityInput,
    ) -> FinalizeGatherActivityResult:
        """Finalize gather by materializing items and storing as CollectionObject.

        Takes a list of StoredObjects (one per execution stream), materializes
        each to its raw value, applies drop_nulls + error_strategy, and stores
        the resulting list as a CollectionObject.

        Returns the CollectionObject handle and any partitioned errors.
        """
        storage = get_object_storage()
        values = await _retrieve_collection_items(storage, input.collection)

        if input.drop_nulls:
            values = [v for v in values if v is not None]

        match input.error_strategy:
            case (
                StreamErrorHandlingStrategy.PARTITION
                | StreamErrorHandlingStrategy.RAISE
            ):
                # Caller is responsible for raising if errors are present.
                results, errors = _partition_errors(values)
            case StreamErrorHandlingStrategy.DROP:
                results, _ = _partition_errors(values)
                errors = []
            case StreamErrorHandlingStrategy.INCLUDE:
                results = list(values)
                errors = []
            case _:
                classification = RuntimeErrorClassification.platform(
                    kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
                    message="Tracecat could not finalize the workflow gather",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                )
                raise_application_error_from_classification(classification)

        with activity_error_boundary(_result_persistence_error_classification):
            stored = await _store_list_result(input.key, results)
        return FinalizeGatherActivityResult(result=stored, errors=errors)

    @staticmethod
    @activity.defn
    async def build_agent_args_activity(
        input: BuildAgentArgsActivityInput,
    ) -> AgentActionArgs:
        """Build AgentActionArgs via the shared _evaluate_agent_args helper."""
        with activity_error_boundary(_agent_preparation_error_classification):
            evaluated = await _evaluate_agent_args(input)
            await _apply_mcp_servers(evaluated.args, input=input)
            with activity_error_boundary(
                _agent_preparation_compute_error_classification
            ):
                return AgentActionArgs(
                    **evaluated.args, environment=evaluated.environment
                )

    @staticmethod
    @activity.defn
    async def prepare_slackbot_activity(
        input: BuildAgentArgsActivityInput,
    ) -> PreparedSlackbot:
        """Build Slackbot agent args and the Slack context for finalization."""
        with activity_error_boundary(_agent_preparation_error_classification):
            evaluated = await _evaluate_agent_args(input)
            evaled_args = evaluated.args
            async with _slackbot_secret_scope(
                role=input.role,
                registry_lock=input.registry_lock,
                environment=evaluated.environment,
            ):
                try:
                    prepared = await prepare_slackbot(
                        event=evaled_args.get("event"),
                        prompt=evaled_args["prompt"],
                        instructions=evaled_args["instructions"],
                        channel_id=evaled_args["channel_id"],
                        actions=evaled_args.get("actions"),
                        limit_messages=evaled_args.get("limit_messages", 5),
                    )
                except (KeyError, ValueError) as error:
                    raise_application_error_from_classification(
                        RuntimeErrorClassification.user(
                            kind=RuntimeErrorKind.WORKFLOW_AGENT_INPUT_INVALID,
                            message="The agent action inputs are invalid",
                            retry_disposition=RetryDisposition.NON_RETRYABLE,
                            cause=error,
                        )
                    )
                try:
                    for key in ("event", "prompt", "channel_id", "limit_messages"):
                        evaled_args.pop(key, None)
                    evaled_args["user_prompt"] = prepared.user_prompt
                    evaled_args["instructions"] = prepared.instructions
                    evaled_args["actions"] = prepared.actions
                    await _apply_mcp_servers(evaled_args, input=input)
                    with activity_error_boundary(
                        _agent_preparation_compute_error_classification
                    ):
                        return PreparedSlackbot(
                            args=AgentActionArgs(
                                **evaled_args, environment=evaluated.environment
                            ),
                            context=prepared.context,
                        )
                except BaseException:
                    # Slack was already acked; clear it even on cancellation.
                    try:
                        await finalize_slackbot(prepared.context, succeeded=False)
                    except Exception as exc:
                        logger.warning(
                            "Slack cleanup after prep failure failed", error=str(exc)
                        )
                    raise

    @staticmethod
    @activity.defn
    async def finalize_slackbot_activity(
        input: FinalizeSlackbotActivityInput,
    ) -> None:
        async with _slackbot_secret_scope(
            role=input.role,
            registry_lock=input.registry_lock,
            environment=input.environment,
        ):
            await finalize_slackbot(input.context, succeeded=input.succeeded)

    @staticmethod
    @activity.defn
    async def build_preset_agent_args_activity(
        input: BuildAgentArgsActivityInput,
    ) -> PresetAgentActionArgs:
        """Build PresetAgentActionArgs via the shared _evaluate_agent_args helper."""
        with activity_error_boundary(_agent_preparation_error_classification):
            evaluated = await _evaluate_agent_args(input)
            with activity_error_boundary(
                _agent_preparation_compute_error_classification
            ):
                return PresetAgentActionArgs(
                    **evaluated.args, environment=evaluated.environment
                )

    @staticmethod
    @activity.defn
    def resolve_return_expression_activity(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        """Evaluate templated objects using the expression engine.

        Materializes any StoredObjects in operand before evaluation. This ensures
        that expressions evaluate against raw values even when results are externalized.
        """
        with activity_error_boundary(_materialization_error_classification):
            materialized = run_sync(materialize_context(input.operand))
        with activity_error_boundary(_expression_error_classification):
            result = eval_templated_object(input.obj, operand=materialized)
        with activity_error_boundary(_result_persistence_error_classification):
            return run_sync(get_object_storage().store(input.key, result))

    @staticmethod
    @activity.defn
    def normalize_trigger_inputs_activity(
        inputs: NormalizeTriggerInputsActivityInputs,
    ) -> StoredObject:
        """Return trigger inputs with defaults applied according to DSL expects."""
        with activity_error_boundary(
            _trigger_input_storage_initialization_error_classification
        ):
            storage = get_object_storage()

        value = {}
        if inputs.trigger_inputs is not None:
            # Exact-type check keeps MagicMock and custom ObjectStorage test doubles off the fast path.
            if isinstance(inputs.trigger_inputs, InlineObject) and type(storage) in (
                InlineObjectStorage,
                S3ObjectStorage,
            ):
                value = inputs.trigger_inputs.data
            else:
                with activity_error_boundary(_materialization_error_classification):
                    value = run_sync(storage.retrieve(inputs.trigger_inputs))
        try:
            normalized = normalize_trigger_inputs(inputs.input_schema, value)
        except ValidationError as e:
            details = ValidationDetail.list_from_pydantic(e)
            message = format_input_schema_validation_error(details)
            classification = RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.WORKFLOW_TRIGGER_INPUT_INVALID,
                message=message,
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=e,
            )
            diagnostic = ActionErrorInfo(
                ref="__workflow_trigger__",
                message=message,
                type=type(e).__name__,
            )
            logger.info(
                "Validation error when normalizing trigger inputs",
                error_type=type(e).__name__,
                error_count=len(details),
            )
            raise_application_error_from_classification(
                classification,
                {
                    diagnostic.ref: build_error_transport_detail(
                        classification,
                        diagnostic,
                    ).model_dump(mode="json")
                },
            )
        except Exception as e:
            classification = RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
                message="Tracecat could not normalize the workflow trigger",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=e,
            )
            raise_wrapped_application_error(
                e,
                fallback_classification=classification,
                include_implicit_context=False,
            )
        if isinstance(inputs.trigger_inputs, ExternalObject) and _strict_json_equal(
            normalized, value
        ):
            return inputs.trigger_inputs
        with activity_error_boundary(_trigger_input_persistence_error_classification):
            # Exact-type checks keep MagicMock and custom ObjectStorage test doubles off the fast path.
            if type(storage) is InlineObjectStorage:
                return InlineObject(data=normalized)
            if type(storage) is S3ObjectStorage:
                serialized = serialize_object(normalized)
                if len(serialized) <= storage.threshold_bytes:
                    return InlineObject(data=normalized)
                return run_sync(
                    storage.store_serialized(inputs.key, normalized, serialized)
                )
            return run_sync(storage.store(inputs.key, normalized))

    @staticmethod
    @activity.defn
    async def prepare_subflow_activity(
        input: PrepareSubflowActivityInput,
    ) -> PreparedSubflowResult:
        """Single activity to prepare all data for subflow execution.

        Consolidates:
        1. Workflow alias resolution (if workflow_alias provided)
        2. Workflow definition fetch (DSL + registry_lock)
        3. For loops: evaluate all trigger_inputs → CollectionObject
        4. For loops: evaluate all runtime_configs → T|list[T] optimization

        Returns PreparedSubflowResult containing all shared data needed to spawn child workflows.
        """
        try:
            return await _prepare_subflow(input)
        except Exception as error:
            classification = _subflow_error_classification(error)
            if classification.owner is RuntimeErrorOwner.PLATFORM:
                logger.error(
                    "Platform error preparing child workflow",
                    error_type=type(error).__name__,
                    error_kind=classification.kind.value,
                    retry_disposition=classification.retry_disposition.value,
                    ref=input.task.ref,
                )
            _raise_classified_subflow_application_error(
                input=input,
                error=error,
                classification=classification,
            )


async def _evaluate_agent_args(
    input: BuildAgentArgsActivityInput,
) -> _EvaluatedAgentArgs:
    """Resolve environment and VARS, materialize the operand, and evaluate templated args."""
    operand = input.operand
    with activity_error_boundary(_materialization_error_classification):
        materialized = await materialize_context(operand)
    with activity_error_boundary(_agent_preparation_compute_error_classification):
        environment = await asyncio.to_thread(
            _resolve_environment,
            input.task_environment,
            input.default_environment,
            materialized,
        )
        collected = await asyncio.to_thread(collect_expressions, input.args)
    if collected.variables:
        with activity_error_boundary(_agent_preparation_error_classification):
            workspace_variables = await get_workspace_variables(
                variable_exprs=collected.variables,
                environment=environment,
                role=input.role,
            )
        if workspace_variables:
            operand["VARS"] = workspace_variables
            with activity_error_boundary(_materialization_error_classification):
                materialized = await materialize_context(operand)
    with activity_error_boundary(_agent_preparation_compute_error_classification):
        args = _strip_string_values(input.args)
        evaluated_args = await asyncio.to_thread(
            eval_templated_object, args, operand=materialized
        )
        # Action args must never override the server-resolved environment.
        evaluated_args.pop("environment", None)
        return _EvaluatedAgentArgs(args=evaluated_args, environment=environment)


def _subflow_error_classification(error: Exception) -> RuntimeErrorClassification:
    """Classify a subflow error without overriding established semantics."""
    if classification := extract_error_classification(error):
        return classification

    retry_disposition = (
        RetryDisposition.NON_RETRYABLE
        if isinstance(error, ApplicationError) and error.non_retryable
        else RetryDisposition.RETRYABLE
    )
    match error:
        case SubflowDefinitionNotFoundError():
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.WORKFLOW_DEFINITION_NOT_FOUND,
                message=error.message or "The child workflow could not be prepared",
                retry_disposition=retry_disposition,
                cause=error,
            )
        case TracecatExpressionError() | TracecatValidationError():
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.WORKFLOW_SUBFLOW_INPUT_INVALID,
                message="The child workflow inputs are invalid",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=error,
            )
        case ApplicationError() if UserError.matches(error):
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.WORKFLOW_SUBFLOW_INPUT_INVALID,
                message=error.message or "The child workflow inputs are invalid",
                retry_disposition=retry_disposition,
                cause=error,
            )
        case _:
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.WORKFLOW_SUBFLOW_PREPARATION_FAILED,
                message="Tracecat could not prepare the child workflow",
                retry_disposition=retry_disposition,
                cause=error,
            )


def _raise_classified_subflow_application_error(
    *,
    input: PrepareSubflowActivityInput,
    error: BaseException,
    classification: RuntimeErrorClassification,
) -> Never:
    """Raise a history-safe classified failure for subflow preparation."""
    if isinstance(error, ApplicationError):
        error_type = error.type or type(error).__name__
        legacy_details = tuple(
            detail
            for detail in error.details
            if is_classified_action_error_payload(detail)
        )
    else:
        error_type = type(error).__name__
        legacy_details = ()

    detail = build_error_transport_detail(
        classification,
        ActionErrorInfo(
            ref=input.task.ref,
            message=classification.message,
            type=error_type,
        ),
    )
    raise_wrapped_application_error(
        error,
        fallback_classification=classification,
        details=(detail, *legacy_details),
    )


def _patch_object(
    obj: dict[str, Any], *, path: str, value: Any, sep: str = "."
) -> None:
    """Patch a nested dict at the given path."""
    *stem, leaf = path.split(sep=sep)
    current: dict[str, Any] = obj
    for key in stem:
        current = current.setdefault(key, {})
    current[leaf] = value


def _partition_errors(
    items: list[Any],
) -> tuple[list[Any], list[ActionErrorInfo]]:
    results: list[Any] = []
    errors: list[ActionErrorInfo] = []
    for item in items:
        if info := _as_error_info(item):
            errors.append(info)
        else:
            results.append(item)
    return results, errors


def _as_error_info(detail: Any) -> ActionErrorInfo | None:
    try:
        return ActionErrorInfo.model_validate(detail)
    except Exception:
        return None


def _evaluate_subflow_args(
    args: Mapping[str, Any], operand: Mapping[str, Any]
) -> tuple[dict[str, Any], ExecuteSubflowArgs]:
    try:
        evaluated_args = cast(
            dict[str, Any],
            eval_templated_object(dict(args), operand=operand),
        )
        return evaluated_args, ExecuteSubflowArgs.model_validate(evaluated_args)
    except TracecatExpressionError as e:
        raise UserError(f"Error evaluating subflow arguments: {e}") from e
    except ValidationError as e:
        raise UserError(
            "Invalid subflow arguments",
            ValidationDetail.list_from_pydantic(e),
        ) from e


def _resolve_subflow_batch(
    input: ResolveSubflowBatchActivityInput,
) -> ResolvedSubflowBatch:
    """Resolve subflow args for a batch of iterations.

    1. Materialize context and evaluate for_each expression
    2. Slice to batch [start:start+size]
    3. For each item, patch context with var.item and evaluate args
    4. Detect if configs are uniform → return single or list
    5. Store trigger_inputs as CollectionObject

    Environment override precedence (highest to lowest):
    1. args.environment (subflow-specific)
    2. (Child DSL default is applied later in workflow)
    """
    task = input.task

    if not task.for_each:
        raise ApplicationError(
            "ResolveSubflowBatchActivityInput requires task.for_each",
            non_retryable=True,
        )

    # Materialize any StoredObjects in operand
    materialized = run_sync(materialize_context(input.operand))

    # Get iterables from for_each expression
    try:
        iterators = get_iterables_from_expression(
            expr=task.for_each, operand=materialized
        )
    except (TracecatExpressionError, ValueError) as error:
        raise UserError("The child workflow loop expression is invalid") from error

    # Collect all items and slice to batch
    all_items = list(zip(*iterators, strict=False))
    batch_items = all_items[input.batch_start : input.batch_start + input.batch_size]

    if not batch_items:
        raise ApplicationError(
            f"Empty batch: start={input.batch_start}, size={input.batch_size}, total={len(all_items)}",
            non_retryable=True,
        )

    # Evaluate args for each iteration in the batch
    configs: list[ResolvedSubflowConfig] = []
    trigger_inputs_list: list[Any] = []

    for items in batch_items:
        # Patch context with var.item (and other iterator variables)
        patched_context = cast(dict[str, Any], materialized.copy())
        for iterator_path, iterator_value in items:
            _patch_object(
                obj=patched_context,
                path=ExprContext.LOCAL_VARS + iterator_path,
                value=iterator_value,
            )

        # Evaluate the full task args with patched context
        evaluated_args = eval_templated_object(dict(task.args), operand=patched_context)

        # Extract DSL config fields
        configs.append(
            ResolvedSubflowConfig(
                environment=evaluated_args.get("environment"),
                timeout=evaluated_args.get("timeout"),
            )
        )

        # Extract trigger_inputs
        trigger_inputs_list.append(evaluated_args.get("trigger_inputs"))

    # Optimize: if all configs are identical, return single config
    first_config = configs[0]
    all_same = all(c == first_config for c in configs)
    final_configs: ResolvedSubflowConfig | list[ResolvedSubflowConfig] = (
        first_config if all_same else configs
    )

    # Store each trigger_inputs as individual StoredObject
    # This allows direct passing to each child workflow
    storage = get_object_storage()
    trigger_inputs_stored: list[StoredObject] = []
    for i, trigger_input in enumerate(trigger_inputs_list):
        key = collection_item_key(input.key, i)
        with activity_error_boundary(_result_persistence_error_classification):
            stored = run_sync(storage.store(key, trigger_input))
        trigger_inputs_stored.append(stored)

    return ResolvedSubflowBatch(
        configs=final_configs,
        trigger_inputs=trigger_inputs_stored,
    )


def _evaluate_loop_iterations(
    task: ActionStatement,
    materialized: MaterializedExecutionContext,
    dsl_config: DSLConfig,
) -> tuple[list[Any], DSLConfig | list[DSLConfig]]:
    """Evaluate trigger_inputs and configs for each loop iteration.

    CPU-bound function to be run in thread pool via asyncio.to_thread().

    Returns:
        Tuple of (trigger_inputs_list, runtime_configs).
        runtime_configs is single DSLConfig if all identical, else list.
    """
    if not task.for_each:
        raise UserError("task.for_each is required for loop iterations")
    try:
        iterators = get_iterables_from_expression(
            expr=task.for_each, operand=materialized
        )
    except (TracecatExpressionError, ValueError) as e:
        raise UserError(f"Error evaluating subflow for_each expression: {e}") from e
    all_items = list(zip(*iterators, strict=False))

    if len(all_items) > MAX_LOOP_ITERATIONS:
        raise UserError(
            f"Loop exceeds max iterations: {len(all_items)} > {MAX_LOOP_ITERATIONS}"
        )

    trigger_inputs_list: list[Any] = []
    configs_list: list[DSLConfig] = []
    first_config: DSLConfig | None = None
    all_configs_same = True

    for items in all_items:
        # Patch context with var.item (and other iterator variables)
        patched_context = cast(dict[str, Any], materialized.copy())
        for iterator_path, iterator_value in items:
            _patch_object(
                obj=patched_context,
                path=ExprContext.LOCAL_VARS + iterator_path,
                value=iterator_value,
            )

        # Evaluate the full task args with patched context
        _, iter_val_args = _evaluate_subflow_args(task.args, patched_context)

        # Environment precedence: args.environment > dsl.config
        resolved_environment = iter_val_args.environment or dsl_config.environment
        resolved_timeout = iter_val_args.timeout or dsl_config.timeout

        config = DSLConfig(
            environment=resolved_environment,
            timeout=resolved_timeout,
        )

        # Track if configs diverge
        if first_config is None:
            first_config = config
        elif all_configs_same and config != first_config:
            all_configs_same = False

        trigger_inputs_list.append(iter_val_args.trigger_inputs)
        configs_list.append(config)

    # T | list[T] optimization: return single config if all identical
    runtime_configs: DSLConfig | list[DSLConfig] = (
        first_config if all_configs_same and first_config else configs_list
    )

    return trigger_inputs_list, runtime_configs


async def _prepare_subflow(input: PrepareSubflowActivityInput) -> PreparedSubflowResult:
    """Implementation of prepare_subflow_activity."""
    # Late imports to avoid circular dependency
    from tracecat.workflow.management.definitions import WorkflowDefinitionsService
    from tracecat.workflow.management.management import WorkflowsManagementService

    task = input.task

    # Materialize any StoredObjects in operand
    materialized = await materialize_context(input.operand)

    # Evaluate task args to get workflow_id or workflow_alias
    # Run CPU-bound expression evaluation in thread to avoid blocking event loop
    evaluated_args, val_args = await asyncio.to_thread(
        _evaluate_subflow_args, task.args, materialized
    )

    # Resolve workflow ID
    wf_id: WorkflowUUID
    if workflow_alias := val_args.workflow_alias:
        # Resolve alias to workflow ID
        async with WorkflowsManagementService.with_session(input.role) as service:
            resolved_id = await service.resolve_workflow_alias(
                alias=workflow_alias,
                use_committed=input.use_committed,
            )
            if resolved_id is None:
                raise SubflowDefinitionNotFoundError(
                    f"Workflow alias '{workflow_alias}' not found"
                )
            wf_id = WorkflowUUID.new(resolved_id)
    elif workflow_id := val_args.workflow_id:
        wf_id = WorkflowUUID.new(workflow_id)
    else:
        raise UserError("Either workflow_id or workflow_alias must be provided")

    # Fetch workflow definition
    async with WorkflowDefinitionsService.with_session(role=input.role) as service:
        defn = await service.get_definition_by_workflow_id(
            wf_id, version=evaluated_args.get("version")
        )
        if not defn:
            raise SubflowDefinitionNotFoundError(
                f"Workflow definition not found for {wf_id.short()}"
            )
    dsl = DSLInput(**defn.content)
    registry_lock = (
        RegistryLock.model_validate(defn.registry_lock) if defn.registry_lock else None
    )

    # For single subflows (no for_each), evaluate args and return
    if not task.for_each:
        evaluated_args, val_args = await asyncio.to_thread(
            _evaluate_subflow_args, task.args, materialized
        )

        runtime_config = DSLConfig(
            environment=val_args.environment or dsl.config.environment,
            timeout=val_args.timeout or dsl.config.timeout,
        )

        return PreparedSubflowResult(
            wf_id=wf_id,
            dsl=dsl,
            registry_lock=registry_lock,
            trigger_inputs=None,
            runtime_configs=runtime_config,
        )

    # For looped subflows: evaluate all trigger_inputs and runtime_configs
    # Run CPU-bound expression evaluation in thread pool to avoid blocking event loop
    trigger_inputs_list, runtime_configs = await asyncio.to_thread(
        _evaluate_loop_iterations,
        task=task,
        materialized=materialized,
        dsl_config=dsl.config,
    )

    trigger_inputs_stored = await _store_list_result(
        f"{input.key}/trigger_inputs", trigger_inputs_list
    )

    return PreparedSubflowResult(
        wf_id=wf_id,
        dsl=dsl,
        registry_lock=registry_lock,
        trigger_inputs=trigger_inputs_stored,
        runtime_configs=runtime_configs,
    )
