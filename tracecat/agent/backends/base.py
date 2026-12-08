"""Shared session reservation and Temporal dispatch for agent backends."""

import asyncio
import copy
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any, ClassVar
from uuid import UUID

from mcp.types import CallToolResult
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowHandle,
    WorkflowUpdateFailedError,
)
from temporalio.common import (
    Priority,
    RetryPolicy,
    SearchAttributePair,
    TypedSearchAttributes,
    WorkflowIDReusePolicy,
)
from temporalio.service import RPCError, RPCStatusCode

from tracecat.agent.backends.dispatch import TurnDispatchClient
from tracecat.agent.backends.schemas import (
    WorkflowApprovalSubmission,
    WorkflowCancelRequest,
)
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    AgentWorkflow,
    PendingMessage,
    SessionCleanup,
    SessionDeleteContext,
    SessionDispatchUncertain,
    SessionForkContext,
    SessionHistoryAdapter,
    SessionTurnActiveError,
    SessionTurnContext,
    SessionWorkflowContext,
    SteerAlreadyDeliveredError,
    TurnAlreadyStarted,
    TurnResult,
    TurnStartState,
    WithdrawResult,
)
from tracecat.agent.cancellation import signal_turn_cancel
from tracecat.agent.control.enums import CommandState, CommandType
from tracecat.agent.mcp.stdio_probe_types import StdioMCPProbeResult
from tracecat.agent.mcp.stdio_runner import (
    StdioMCPCallUnsupportedError,
    StdioMCPServer,
)
from tracecat.agent.references.contracts import ReferenceCapabilities
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.types import AgentSessionEntity, TurnLifecycle
from tracecat.agent.stream.feed import SessionFeedEventType, publish_session_event
from tracecat.concurrency import rejoin_future_on_cancel
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import AgentSession, AgentSessionCommand
from tracecat.dsl.client import get_temporal_client
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.logger import logger
from tracecat.temporal.fairness import org_priority
from tracecat.workflow.executions.correlation import build_agent_session_correlation_id
from tracecat.workflow.executions.enums import (
    ExecutionType,
    TemporalSearchAttr,
    TriggerType,
)
from tracecat.workflow.executions.trigger_link import trigger_id_pairs

# A tombstone claims the workflow ID of a turn whose start outcome was lost. No
# worker registers this type or polls this queue: the execution only has to exist.
_TOMBSTONE_WORKFLOW = "AgentTurnStartTombstone"
_TOMBSTONE_TASK_QUEUE = "agent-turn-start-tombstone"
# Closes a tombstone whose termination was lost, so the next send can recover.
_TOMBSTONE_TIMEOUT = timedelta(seconds=10)
# sdk-core's default deadline, made explicit because recovery waits it out.
_START_RPC_TIMEOUT = timedelta(seconds=30)
# Until then a missing workflow may be a start still in flight. Tombstoning it
# would drop that turn for a quick second send, so keep the conflict instead.
_TOMBSTONE_MIN_AGE = _START_RPC_TIMEOUT + timedelta(seconds=5)
# Describe failures a retry of the same input can outlast.
_TRANSIENT_RPC_STATUSES = frozenset(
    {
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.CANCELLED,
    }
)


async def claim_unstarted_workflow_id(client: Client, workflow_id: str) -> bool:
    """Claim a workflow ID so a delayed start under it can never run.

    Callers start these workflows with ``REJECT_DUPLICATE``, so once any
    execution holds the ID, a delayed original start is rejected. The
    tombstone needs no worker and is terminated at once.

    Returns:
        True only when the tombstone started. False when the original start
        already holds the ID, or when the tombstone's own start outcome is
        unknown.
    """
    try:
        tombstone = await client.start_workflow(
            _TOMBSTONE_WORKFLOW,
            id=workflow_id,
            task_queue=_TOMBSTONE_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            execution_timeout=_TOMBSTONE_TIMEOUT,
            rpc_timeout=timedelta(seconds=5),
        )
    except Exception:
        return False
    try:
        await tombstone.terminate(
            reason="Agent turn could not be started",
            rpc_timeout=timedelta(seconds=5),
        )
    except Exception:
        # The ID is already claimed; the execution timeout closes the tombstone.
        logger.warning(
            "Failed to terminate agent turn tombstone", workflow_id=workflow_id
        )
    return True


async def _publish_run_finished(context: SessionTurnContext, run_id: UUID) -> None:
    """Tell open tabs a released reservation will not produce more output."""
    await publish_session_event(
        workspace_id=context.session.workspace_id,
        session_id=context.session.id,
        type=SessionFeedEventType.RUN_FINISHED,
        run_id=run_id,
    )


def workflow_context(context: SessionTurnContext) -> SessionWorkflowContext:
    """A data-only snapshot of a turn's context, for building its workflow arguments."""
    session = context.session
    return SessionWorkflowContext(
        session_id=session.id,
        backend_id=session.backend_id,
        harness_type=session.harness_type,
        title=session.title,
        entity_type=AgentSessionEntity(session.entity_type),
        entity_id=session.entity_id,
        tools=tuple(session.tools) if session.tools is not None else None,
        agent_preset_id=session.agent_preset_id,
        agent_preset_version_id=session.agent_preset_version_id,
        role=context.role.model_copy(deep=True),
        config=copy.deepcopy(context.config),
        prompt=context.prompt,
        run_id=context.run_id,
        stream_id=context.stream_id,
        origin=context.origin,
        author_id=context.author_id,
        prompt_run_id=context.prompt_run_id,
        from_session_id=context.from_session_id,
        hop_count=context.hop_count,
    )


class AgentBackend[InputT, OutputT](ABC):
    """Stateless backend with a typed workflow and a shared dispatch lifecycle.

    Factories return one instance per process. Request-scoped database sessions
    and identities must never be retained on the backend.
    """

    workflow: type[AgentWorkflow[InputT, OutputT]]
    name: ClassVar[str]
    default_harness: ClassVar[str]
    supported_harnesses: ClassVar[frozenset[str]]
    history: ClassVar[SessionHistoryAdapter | None] = None
    reference_capabilities: ClassVar[tuple[ReferenceCapabilities, ...]] = ()
    # Whether preset subagents may require manual approval. A backend that sets
    # this must hold their tool calls until a decision in the parent turn.
    subagent_approvals: ClassVar[bool] = False
    # Whether a running turn accepts steering messages. A backend that sets this
    # must implement `steer`.
    steering: ClassVar[bool] = False
    # Whether a running turn accepts messages queued to start the turns after
    # it. A backend that sets this must implement `enqueue`.
    enqueuing: ClassVar[bool] = False
    # Whether a running turn can take back pending user messages. A backend
    # that sets this must implement `withdraw`.
    withdrawing: ClassVar[bool] = False
    # Whether the backend can list the user's messages the model has not read.
    # A backend that sets this must implement `list_pending`.
    listing_pending: ClassVar[bool] = False
    # Whether a caller may run a turn's workflow as its own child workflow and
    # read the result. A backend that sets this must implement
    # `parse_turn_result`.
    caller_owned_turns: ClassVar[bool] = False
    task_queue: ClassVar[str]
    priority: ClassVar[Priority] = Priority()
    retry_policy: ClassVar[RetryPolicy] = RetryPolicy(maximum_attempts=1)

    def is_enabled(self) -> bool:
        """Whether this backend can execute new turns."""
        return True

    def workflow_id(self, run_id: UUID) -> str:
        """Build the stable workflow identity for a turn."""
        return f"agent/{run_id}"

    @abstractmethod
    async def prepare_fork(self, context: SessionForkContext) -> None:
        """Prepare the fork's native history and state from its parent.

        Every backend must support session forks. The service supplies a flushed,
        uncommitted session with its ID, backend, harness and parent identity set.
        Prepare any backend-specific state using the supplied transaction; do not commit
        or start execution. Reading or executing the fork must preserve the
        parent's history without mutating the parent.
        """

    async def prepare_delete(
        self, context: SessionDeleteContext
    ) -> SessionCleanup | None:
        """Prepare backend state for the session's deletion.

        The service calls this in the delete's transaction, before it deletes the
        session and its history, and commits afterwards. Take here any row locks
        the backend's own writers take, in their order, so the delete cannot
        deadlock with them, and read what a cleanup needs. Do not commit or call
        remote services.

        Return a callable to run once the delete has committed, for state outside
        the database. It must return promptly, such as by starting durable work
        elsewhere, and raise any failure it wants logged. The service bounds it,
        logs a failure and never fails the delete, and lets it finish even when
        the request is cancelled.
        """
        return None

    @abstractmethod
    async def register_stdio_mcp_server(
        self, server: StdioMCPServer, env: dict[str, str] | None
    ) -> StdioMCPProbeResult:
        """Make a saved stdio MCP server runnable on this backend and list its tools.

        Tracecat calls this on the agent executor when the integration is saved
        or re-verified, once for each enabled backend its organization may use.
        Every such backend must succeed for the verification to pass. Prepare
        here whatever this backend's turns need to start the server later, and
        start it once to list its tools.

        ``env`` is the server's resolved process environment, credentials
        included. It must only reach the server process.
        """

    async def call_stdio_mcp_tool(
        self,
        server: StdioMCPServer,
        env: dict[str, str] | None,
        tool: str,
        args: dict[str, Any],
    ) -> CallToolResult:
        """Start the server, call one tool, and stop it.

        The trusted MCP server calls this for a turn of this backend that
        routes its stdio MCP calls through Tracecat. A backend whose runtime
        starts stdio servers itself never routes a call here and keeps this
        default. ``env`` must only reach the server process.

        Raises:
            StdioMCPCallUnsupportedError: This backend does not run stdio MCP
                calls through Tracecat.
        """
        raise StdioMCPCallUnsupportedError(
            f"Stdio MCP server '{server.name}' can't be called through the "
            "Tracecat MCP server"
        )

    @abstractmethod
    async def build_workflow_args(self, context: SessionWorkflowContext) -> InputT:
        """Build workflow input without side effects from a data-only snapshot.

        Implementations must not write history or backend state, open write
        transactions, or dispatch work. Persist turn data in workflow activities
        after execution starts, idempotently across activity retries. The shared
        lifecycle alone commits session ownership before the start RPC.

        The returned input is recorded in Temporal history and, for workflow
        agent actions, shown to workspace members in the workflow run view.
        Never put credentials or other secrets in it.
        """

    async def start_turn(self, context: SessionTurnContext) -> None:
        """Reserve the session, commit ownership, and start its typed workflow."""
        client = await get_temporal_client()
        # Before the session lock: the first call in a process may probe Temporal.
        # Never raises; empty until the namespace has TracecatTriggerId.
        trigger_link = await trigger_id_pairs(client, context.trigger_id)
        locked_session = (
            select(AgentSession)
            .where(
                AgentSession.id == context.session.id,
                AgentSession.workspace_id == context.role.workspace_id,
            )
            # NO KEY UPDATE serializes admissions without blocking agent runtime
            # FK checks on history inserts; admission writes no key columns.
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        session = await context.db.scalar(locked_session)
        if session is None:
            raise TracecatConflictError("This chat already has an active turn")
        reissue = session.curr_run_id == context.run_id
        if reissue:
            # A retry of the same input found its own reservation. Re-issue the
            # start under the lock; Temporal rejects it if the first one landed.
            if session.active_stream_id is None:
                raise RuntimeError(f"Reserved turn {context.run_id} has no stream")
            context = replace(context, stream_id=session.active_stream_id)
        elif session.curr_run_id is not None:
            recovered = await self._release_terminal_turn(
                replace(context, session=session), client
            )
            if not recovered:
                raise SessionTurnActiveError(session.curr_run_id)
            # Recovery commits independently so a subsequent preparation failure
            # cannot restore stale ownership. Reacquire the lock before admission.
            session = await context.db.scalar(locked_session)
            if session is None:
                raise TracecatConflictError("This chat already has an active turn")
            if session.curr_run_id is not None:
                raise SessionTurnActiveError(session.curr_run_id)
        if context.steer_request_id is not None and not reissue:
            # Under the session row lock (and after any prior turn released it),
            # a steer already admitted by an earlier turn is guaranteed visible.
            delivered = (
                await context.db.execute(
                    select(
                        AgentSessionCommand.turn_id,
                        AgentSessionCommand.state,
                    ).where(
                        AgentSessionCommand.root_session_id == session.id,
                        AgentSessionCommand.session_id == session.id,
                        AgentSessionCommand.workspace_id == context.role.workspace_id,
                        AgentSessionCommand.request_id == context.steer_request_id,
                        AgentSessionCommand.type == CommandType.STEER,
                    )
                )
            ).one_or_none()
            if delivered is not None and delivered.turn_id is not None:
                await context.db.rollback()
                raise SteerAlreadyDeliveredError(
                    delivered.turn_id, CommandState(delivered.state)
                )
        # Once admitted, finish the ownership decision before releasing the
        # request's DB session. Cancellation must not interrupt a commit that
        # PostgreSQL may already have accepted, or skip dispatch/cleanup after it.
        await rejoin_future_on_cancel(
            asyncio.create_task(
                self._prepare_and_dispatch_turn(
                    replace(context, session=session),
                    client,
                    reissue=reissue,
                    trigger_link=trigger_link,
                )
            )
        )

    async def turn_start_state(self, run_id: UUID) -> TurnStartState:
        """Whether a turn's workflow ID is free, taken by the turn, or tombstoned.

        Closed workflows count until Temporal's retention removes them.
        """
        handle = await self.handle(run_id)
        try:
            description = await handle.describe(rpc_timeout=timedelta(seconds=5))
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return "missing"
            if e.status in _TRANSIENT_RPC_STATUSES:
                raise SessionDispatchUncertain("Temporal is unavailable") from e
            raise
        if description.workflow_type == _TOMBSTONE_WORKFLOW:
            return "tombstoned"
        return "started"

    async def retains_terminal_ownership(
        self, context: SessionTurnContext, run_id: UUID
    ) -> bool:
        """Whether a terminal turn must keep its session reservation.

        Called only after Temporal confirms that the workflow for ``run_id`` is
        terminal or can never start, and before the shared lifecycle releases
        that turn's ownership.
        ``context.session`` is the session row locked FOR NO KEY UPDATE in
        ``context.db``. Return True when the backend's durable records show that
        the turn ended with an uncertain outcome that must be reconciled before
        another turn; the session then stays owned and the new turn is rejected
        as a conflict. Implementations must be read-only: never write, flush,
        commit, or roll back ``context.db``.

        Args:
            context: The turn being admitted, holding the locked session row.
            run_id: The terminal turn that currently owns the session.

        Returns:
            True to keep the session owned by ``run_id``; False to release it.
        """
        return False

    async def _release_terminal_turn(
        self, context: SessionTurnContext, client: Client
    ) -> bool:
        """Recover a locked reservation only when Temporal proves it cannot run."""
        session = context.session
        run_id = session.curr_run_id
        if run_id is None:
            return False
        try:
            handle = await self.handle(run_id, client=client)
            description = await handle.describe(rpc_timeout=timedelta(seconds=5))
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                return False
            description = None
        except Exception:
            return False
        if description is None:
            # NOT_FOUND can race with the commit-to-start gap or a start whose
            # acknowledgement was lost. Only claiming the workflow ID proves
            # that the original dispatch can never start.
            if not await self._outlived_start_deadline(context):
                return False
            if not await self._claim_unstarted_turn(run_id, client):
                return False
            last_error = "Agent turn could not be started"
        elif description.status in {
            WorkflowExecutionStatus.COMPLETED,
            WorkflowExecutionStatus.FAILED,
            WorkflowExecutionStatus.CANCELED,
            WorkflowExecutionStatus.TERMINATED,
            WorkflowExecutionStatus.TIMED_OUT,
        }:
            last_error = "Previous agent turn ended before session cleanup completed"
        else:
            return False
        if await self.retains_terminal_ownership(context, run_id):
            return False
        released = await context.db.scalar(
            update(AgentSession)
            .where(
                AgentSession.id == session.id,
                AgentSession.workspace_id == context.role.workspace_id,
                AgentSession.curr_run_id == run_id,
                AgentSession.active_stream_id == session.active_stream_id,
            )
            .values(
                curr_run_id=None,
                active_stream_id=None,
                reserved_run_id=None,
                reserved_at=None,
                last_error=session.last_error or last_error,
            )
            .returning(AgentSession.id)
        )
        await context.db.commit()
        if released is None:
            return False
        await _publish_run_finished(context, run_id)
        return True

    @staticmethod
    async def _outlived_start_deadline(context: SessionTurnContext) -> bool:
        """Whether direct dispatch made the locked reservation, past its deadline.

        Only that start is bounded by ``_START_RPC_TIMEOUT``. Other writers, such
        as caller-owned child workflows or the agent runtime's queued successor,
        may start long after reserving, so their reservations are never
        tombstoned and conflict until their workflow is terminal.
        """
        outlived = await context.db.scalar(
            select(AgentSession.id).where(
                AgentSession.id == context.session.id,
                AgentSession.workspace_id == context.role.workspace_id,
                AgentSession.reserved_run_id == AgentSession.curr_run_id,
                AgentSession.reserved_at + _TOMBSTONE_MIN_AGE <= func.clock_timestamp(),
            )
        )
        return outlived is not None

    async def _claim_unstarted_turn(self, run_id: UUID, client: Client) -> bool:
        """Claim a missing turn's workflow ID so its original start can never run.

        Every turn starts with ``REJECT_DUPLICATE``, so once any execution holds
        the ID, a delayed start of the original turn is rejected and its prompt
        is never replayed. The tombstone needs no worker and is terminated at once.

        Returns:
            True only when the tombstone started. False when the original start
            already holds the ID, so its terminal status releases the turn later,
            or when the tombstone's own start outcome is unknown.
        """
        return await claim_unstarted_workflow_id(client, self.workflow_id(run_id))

    async def _prepare_and_dispatch_turn(
        self,
        context: SessionTurnContext,
        client: Client,
        *,
        reissue: bool,
        trigger_link: Sequence[SearchAttributePair[Any]] = (),
    ) -> None:
        """Settle preparation, dispatch, and cleanup while caller cancellation waits."""
        session = context.session
        session_id = session.id
        dispatch = TurnDispatchClient(client.service_client, context.db.commit)
        commit_reconciled = False
        failure: Exception | None = None
        try:
            args = await self.build_workflow_args(workflow_context(context))
            search_attributes = self._search_attributes(context, trigger_link)
            session.curr_run_id = context.run_id
            session.active_stream_id = context.stream_id
            session.last_error = None
            # Marks this reservation as one whose start is bounded by a deadline.
            # Flushed by the commit just before the start RPC, so this is when
            # that deadline begins. Recovery waits it out from here.
            session.reserved_run_id = context.run_id
            session.reserved_at = func.clock_timestamp()
            context.db.add(session)
            # Clone the public client configuration to retain codecs and tracing
            # without changing the process-wide client's service connection.
            # Plugin configuration has already been applied to this snapshot;
            # rerunning plugins could replace the request-scoped service client.
            dispatch_client = Client(
                **{**client.config(), "service_client": dispatch, "plugins": []}  # ty: ignore[invalid-argument-type]
            )
            await dispatch_client.start_workflow(
                self.workflow.run,
                args,
                id=self.workflow_id(context.run_id),
                task_queue=self.task_queue,
                retry_policy=self.retry_policy,
                # Recovery tombstones a lost start's ID. REJECT_DUPLICATE keeps a
                # delayed start from running after that tombstone has closed.
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                priority=org_priority(context.role.organization_id, self.priority),
                search_attributes=search_attributes,
                rpc_timeout=_START_RPC_TIMEOUT,
            )
        except asyncio.CancelledError:
            if not dispatch.committed:
                await context.db.rollback()
            raise
        except Exception as exc:
            failure = exc
            if not dispatch.committed:
                if dispatch.commit_attempted and not reissue:
                    commit_reconciled = await self._reconcile_failed_commit(
                        context, session_id, client
                    )
                else:
                    await context.db.rollback()
        else:
            await publish_session_event(
                workspace_id=context.session.workspace_id,
                session_id=session_id,
                type=SessionFeedEventType.RUN_STARTED,
                run_id=context.run_id,
                stream_id=context.stream_id,
            )
            return
        if not dispatch.committed:
            if dispatch.commit_attempted and not commit_reconciled:
                raise SessionDispatchUncertain("Dispatch requires reconciliation")
            if (
                isinstance(failure, TracecatValidationError)
                and not dispatch.commit_attempted
            ):
                # The backend refused the turn's input, such as peer text it won't
                # run, before anything was reserved: keep the refusal's type.
                raise failure
            raise RuntimeError("Agent workflow start failed before dispatch")
        if dispatch.already_started:
            # An earlier start of this run holds the ID, maybe a concurrent retry's,
            # and owns the reservation; or a tombstone, whose recovery releases it.
            raise TurnAlreadyStarted(f"Agent turn {context.run_id} already started")
        # A re-issued reservation may belong to the original start still in flight.
        if dispatch.rejected and not reissue:
            # Do this in the shared lifecycle so non-HTTP callers also release
            # rejected turns. Never clear a different turn's reservation.
            try:
                # A rejection proves only that this RPC did not start the run;
                # a duplicate's re-issued start may have, so claim the ID first.
                released = await self._claim_unstarted_turn(context.run_id, client)
                if released:
                    released = await self._release_reservation(
                        context.db, context, session_id
                    )
            except Exception:
                # Cleanup itself may have an uncertain outcome. Keep the router
                # from attempting a less restrictive second cleanup.
                pass
            else:
                if released:
                    await _publish_run_finished(context, context.run_id)
                    raise RuntimeError("Agent workflow start was rejected")
        # Raise outside the handler so SDK context cannot leak. Ownership stays
        # reserved because a lost acknowledgement cannot prove dispatch failed.
        raise SessionDispatchUncertain("Dispatch requires reconciliation")

    @staticmethod
    async def _release_reservation(
        db: AsyncSession, context: SessionTurnContext, session_id: UUID
    ) -> bool:
        """Clear this turn's reservation and commit; never another turn's."""
        released = await db.scalar(
            update(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == context.role.workspace_id,
                AgentSession.curr_run_id == context.run_id,
                AgentSession.active_stream_id == context.stream_id,
            )
            .values(
                curr_run_id=None,
                active_stream_id=None,
                reserved_run_id=None,
                reserved_at=None,
            )
            .returning(AgentSession.id)
        )
        await db.commit()
        return released is not None

    async def _reconcile_failed_commit(
        self, context: SessionTurnContext, session_id: UUID, client: Client
    ) -> bool:
        """Release only this reservation when commit raised before any start RPC.

        ``session_id`` is read before the rollback expires ``context.session``.
        """
        role_token = ctx_role.set(context.role)
        try:
            # A lost acknowledgement can leave the original session unusable.
            # Release its connection before checking ownership in a fresh session.
            try:
                await context.db.rollback()
            except Exception:
                await context.db.invalidate()
            # A duplicate may have re-issued this reservation's start; release only
            # once a claimed ID proves no start can ever run.
            if not await self._claim_unstarted_turn(context.run_id, client):
                return False
            async with get_async_session_context_manager() as db:
                released = await self._release_reservation(db, context, session_id)
        except Exception:
            return False
        else:
            # If ownership changed, suppress the router's less restrictive cleanup.
            if not released:
                return False
            await _publish_run_finished(context, context.run_id)
            return True
        finally:
            ctx_role.reset(role_token)

    @staticmethod
    def _search_attributes(
        context: SessionTurnContext,
        trigger_link: Sequence[SearchAttributePair[Any]] = (),
    ) -> TypedSearchAttributes:
        """Encode metadata for a direct session turn; child callers own theirs.

        ``trigger_link`` is the turn's ``TracecatTriggerId`` pair, if any.
        """
        pairs = [
            TriggerType.MANUAL.to_temporal_search_attr_pair(),
            ExecutionType.PUBLISHED.to_temporal_search_attr_pair(),
            TemporalSearchAttr.CORRELATION_ID.create_pair(
                build_agent_session_correlation_id(context.session.id)
            ),
        ]
        if context.role.user_id is not None:
            pairs.append(
                TemporalSearchAttr.TRIGGERED_BY_USER_ID.create_pair(
                    str(context.role.user_id)
                )
            )
        if context.role.workspace_id is not None:
            pairs.append(
                TemporalSearchAttr.WORKSPACE_ID.create_pair(
                    str(context.role.workspace_id)
                )
            )
        pairs.extend(trigger_link)
        return TypedSearchAttributes(search_attributes=pairs)

    async def handle(
        self, run_id: UUID, *, client: Client | None = None
    ) -> WorkflowHandle[AgentWorkflow[InputT, OutputT], OutputT]:
        """Resolve a typed handle, reusing a client for batched lookups if supplied."""
        if client is None:
            client = await get_temporal_client()
        return client.get_workflow_handle_for(
            self.workflow.run, self.workflow_id(run_id)
        )  # ty: ignore[invalid-explicit-return]

    async def _run_control[ResultT](
        self,
        run_id: UUID,
        operation: Callable[
            [WorkflowHandle[AgentWorkflow[InputT, OutputT], OutputT]],
            Awaitable[ResultT],
        ],
    ) -> ResultT:
        """Resolve once, then preserve uncertainty unless execution rejects the update."""
        started = False
        try:
            handle = await self.handle(run_id)
            started = True
            return await operation(handle)
        except WorkflowUpdateFailedError:
            # The server returned a failed update outcome, not a lost response.
            error = AgentControlRejected
        except Exception:
            # Even decoding a successful response can fail after the update has
            # applied. Only failures before handle acquisition are safe to undo.
            error = AgentControlUncertain if started else AgentControlRejected
        # Leave the handler before raising so SDK exception context cannot leak.
        # Task cancellation propagates unchanged: it never proves rejection.
        if error is AgentControlUncertain:
            raise AgentControlUncertain("Agent control outcome is uncertain")
        raise AgentControlRejected("Agent control operation failed")

    async def submit_approvals(
        self, run_id: UUID, submission: WorkflowApprovalSubmission
    ) -> bool:
        """Submit decisions idempotently; False means accepted but still waiting.

        Reuse the continuation stream identity after an uncertain outcome.
        Only a definitive rejection permits rolling back that attempt.
        """
        if submission.new_stream_id is None:
            raise AgentControlRejected(
                "Approval continuation requires a stream identity"
            )

        resumed = await self._run_control(
            run_id,
            lambda handle: handle.execute_update(
                self.workflow.set_approvals,  # ty: ignore[missing-attribute]
                submission,
                id=f"set-approvals:{submission.new_stream_id}",
            ),
        )
        return resumed is not False

    async def steer(
        self,
        run_id: UUID,
        message_id: UUID,
        text: str,
        *,
        author_id: UUID | None,
        origin: UserMessageOrigin,
        from_session_id: UUID | None = None,
        hop_count: int | None = None,
    ) -> bool:
        """Deliver a message to a running turn; False means the turn refused it.

        ``author_id`` and ``origin`` belong to this message, not the turn: record
        them on the message's own history row. ``from_session_id`` names the
        agent session that sent it and ``hop_count`` how many agent-to-agent hops
        led to it; both are None for a person's message.

        Idempotency is session-scoped: a ``message_id`` reaches at most one turn
        of the session. A retry returns the first outcome, even when a later
        turn of the same session is now running.
        Only backends that set ``steering`` implement this.
        """
        raise AgentControlRejected("This agent backend does not support steering")

    async def enqueue(
        self,
        run_id: UUID,
        message_id: UUID,
        text: str,
        *,
        author_id: UUID | None,
        origin: UserMessageOrigin,
        run_as_user_id: UUID | None,
        from_session_id: UUID | None = None,
        hop_count: int | None = None,
    ) -> bool:
        """Queue a message to start a turn once the running turn settles.

        Unlike ``steer``, the running turn never reads the message: it starts the
        next turn, with ``author_id``, ``origin``, ``from_session_id`` and
        ``hop_count`` as that turn's own and ``message_id`` as its run ID.
        ``run_as_user_id`` names the person that turn acts as: its role, scopes
        and agent config are resolved for them when it starts, through
        ``AgentSessionService.queued_turn_context``, and it is dropped if they
        may no longer act on the session. None, which every caller must state,
        runs it as the running turn's role and config. False
        means the message was definitely not queued, for example because the
        turn is already settling or its queue is full; the caller then starts a
        new turn instead. A retry with the same
        ``message_id`` returns the first outcome, or raises
        ``AgentControlUncertain`` when the turn can no longer tell.
        Only backends that set ``enqueuing`` implement this.
        """
        raise AgentControlRejected("This agent backend does not support enqueuing")

    async def withdraw(
        self, run_id: UUID, request_id: UUID, target_ids: Sequence[UUID] | None
    ) -> WithdrawResult:
        """Take back the user's pending messages that the model has not read.

        ``target_ids`` of None withdraws all of the session's pending steers and
        queued messages. A retry with the same ``request_id`` while a turn of the
        session runs must return the first result; with no running turn the API
        refuses the retry before it reaches the backend.
        Only backends that set ``withdrawing`` implement this.
        """
        raise AgentControlRejected("This agent backend does not support withdrawing")

    async def list_pending(self, session_id: UUID) -> Sequence[PendingMessage]:
        """List the session's user messages the model has not read, in send order.

        Covers steers waiting to join the running turn and messages queued for a
        later turn. Only backends that set ``listing_pending`` implement this.
        """
        raise AgentControlRejected(
            "This agent backend does not support listing pending messages"
        )

    def parse_turn_result(self, result: object) -> TurnResult:
        """Read a finished turn from its workflow's decoded result.

        A caller that runs the turn as its own child workflow starts it by
        workflow type name, so ``result`` is the decoded JSON of the workflow's
        output, not the backend's output type. A workflow that fails raises in
        the caller and never reaches this method. A turn that returns without a
        usable output (cancelled, failed without raising, or empty) must set
        ``TurnResult.error`` rather than raising: ``output=None`` with no error
        is not a valid result. Only backends that set ``caller_owned_turns``
        implement this.
        """
        raise NotImplementedError(
            "This agent backend does not support caller-owned turns"
        )

    async def get_turn_lifecycle(self, run_id: UUID) -> TurnLifecycle:
        """Resolve execution status for reconnect without exposing Temporal types."""

        handle = await self.handle(run_id)
        try:
            description = await handle.describe()
        except RPCError:
            # Preserve reconnect behavior when history is gone or lookup fails.
            logger.warning(
                "Failed to describe agent workflow for reconnect", run_id=str(run_id)
            )
            return TurnLifecycle.FAILED
        return _turn_lifecycle(description.status)

    async def get_turn_lifecycle_for_control(self, run_id: UUID) -> TurnLifecycle:
        """Resolve execution status for a control that acts on the answer.

        Raises:
            AgentControlUncertain: If Temporal is unavailable, so the turn may still run.
        """
        handle = await self.handle(run_id)
        try:
            description = await handle.describe()
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return TurnLifecycle.FAILED
            if e.status in _TRANSIENT_RPC_STATUSES:
                raise AgentControlUncertain("Temporal is unavailable") from e
            raise
        return _turn_lifecycle(description.status)

    async def cancel(self, run_id: UUID) -> None:
        """Interrupt the live executor and durably request workflow cancellation."""
        try:
            await signal_turn_cancel(str(run_id), reason="user_cancel")
        except Exception:
            # Redis is the fast path; failure must not prevent durable delivery.
            logger.warning("Failed to write turn cancel signal", run_id=str(run_id))

        await self._run_control(
            run_id,
            lambda handle: handle.execute_update(
                self.workflow.request_cancel,  # ty: ignore[missing-attribute]
                WorkflowCancelRequest(reason="user_cancel"),
                id=f"cancel:{run_id}",
            ),
        )


def _turn_lifecycle(status: WorkflowExecutionStatus | None) -> TurnLifecycle:
    match status:
        case WorkflowExecutionStatus.RUNNING | WorkflowExecutionStatus.CONTINUED_AS_NEW:
            return TurnLifecycle.RUNNING
        case WorkflowExecutionStatus.COMPLETED:
            return TurnLifecycle.COMPLETED
        case WorkflowExecutionStatus.CANCELED:
            return TurnLifecycle.CANCELLED
        case _:
            return TurnLifecycle.FAILED
