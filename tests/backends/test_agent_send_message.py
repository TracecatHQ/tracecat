"""send_message admission: one run per request ID across crashes and retries.

Real PostgreSQL with Temporal replaced by an in-memory model of workflow IDs:
starts reject a taken ID, describe reports type and status, terminate closes.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from google.protobuf.message import Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from temporalio.api.common.v1 import WorkflowType
from temporalio.api.enums.v1 import WorkflowExecutionStatus as Status
from temporalio.api.workflow.v1 import WorkflowExecutionInfo
from temporalio.api.workflowservice.v1 import (
    DescribeWorkflowExecutionRequest,
    DescribeWorkflowExecutionResponse,
    StartWorkflowExecutionRequest,
    StartWorkflowExecutionResponse,
    TerminateWorkflowExecutionRequest,
    TerminateWorkflowExecutionResponse,
)
from temporalio.service import RPCError, RPCStatusCode, ServiceClient

from tests.backends.test_agent_dispatch_transaction import (
    age_reservation,
    already_started,
    assert_reserved_by,
    make_context,
    not_found,
    temporal_client,
    unavailable,
)
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.backends.dispatch import TurnDispatchClient
from tracecat.agent.backends.schemas import AgentWorkflowArgs
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    SessionDispatchUncertain,
    SessionTurnActiveError,
    SessionTurnContext,
    WithdrawResult,
)
from tracecat.agent.control.enums import CommandState, CommandType
from tracecat.agent.control.payloads import SteerPayload
from tracecat.agent.control.schemas import (
    AgentCancelControl,
    AgentControlReceipt,
    AgentSteerControl,
    AgentWithdrawControl,
)
from tracecat.agent.control.store import PgSessionCommandStore
from tracecat.agent.control.types import SessionCommand
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.results import (
    MessageResult,
    RunAlreadyFinished,
    RunBusy,
    RunStarted,
    RunSteered,
    RunStopping,
    RunSuperseded,
)
from tracecat.agent.session.service import (
    AgentSessionService,
    SessionAwaitingApprovalsError,
    SubagentSessionReadOnlyError,
    message_run_id,
)
from tracecat.agent.session.types import TurnLifecycle, TurnLifecycleResult
from tracecat.agent.types import AgentConfig
from tracecat.chat.schemas import ChatPageContext
from tracecat.db.models import AgentSession
from tracecat.dsl._converter import get_data_converter
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatConflictError,
    TracecatValidationError,
)
from tracecat.tiers.enums import Entitlement
from tracecat.workspaces.prompts import form_page_context

pytestmark = [pytest.mark.anyio, pytest.mark.dbtest]

AGENT_WORKFLOW = "DurableAgentWorkflow"
TOMBSTONE_WORKFLOW = "AgentTurnStartTombstone"


@dataclass
class FakeTemporal:
    """Workflow executions by ID; `fault` breaks the next start once."""

    executions: dict[str, tuple[str, Status.ValueType]] = field(default_factory=dict)
    starts: list[str] = field(default_factory=list)
    # lost: never reaches Temporal. ack_lost: starts, but the answer is lost.
    # rejected: refused before the ID is checked, as an auth failure is.
    fault: Literal["lost", "ack_lost", "rejected"] | None = None
    # Runs as a start arrives, before Temporal handles it.
    on_start: Callable[[StartWorkflowExecutionRequest], Awaitable[None]] | None = None
    # Whether `db` had a transaction open at each describe.
    db: AsyncSession | None = None
    in_transaction_at_describe: list[bool] = field(default_factory=list)

    async def rpc(self, rpc: str, req: Message, *_args, **_kwargs) -> Message:
        match req:
            case StartWorkflowExecutionRequest():
                if self.on_start is not None:
                    await self.on_start(req)
                self.starts.append(req.workflow_id)
                fault, self.fault = self.fault, None
                if fault == "lost":
                    raise unavailable()
                if fault == "rejected":
                    raise RPCError("denied", RPCStatusCode.UNAUTHENTICATED, b"")
                if req.workflow_id in self.executions:
                    raise already_started()
                self.executions[req.workflow_id] = (
                    req.workflow_type.name,
                    Status.WORKFLOW_EXECUTION_STATUS_RUNNING,
                )
                if fault == "ack_lost":
                    raise unavailable()
                return StartWorkflowExecutionResponse(run_id=f"run-{len(self.starts)}")
            case DescribeWorkflowExecutionRequest():
                if self.db is not None:
                    self.in_transaction_at_describe.append(self.db.in_transaction())
                if (found := self.executions.get(req.execution.workflow_id)) is None:
                    raise not_found()
                workflow_type, status = found
                return DescribeWorkflowExecutionResponse(
                    workflow_execution_info=WorkflowExecutionInfo(
                        type=WorkflowType(name=workflow_type), status=status
                    )
                )
            case TerminateWorkflowExecutionRequest():
                workflow_id = req.workflow_execution.workflow_id
                self.executions[workflow_id] = (
                    self.executions[workflow_id][0],
                    Status.WORKFLOW_EXECUTION_STATUS_TERMINATED,
                )
                return TerminateWorkflowExecutionResponse()
        raise AssertionError(f"Unexpected Temporal call: {rpc}")

    def agent_runs(self) -> list[str]:
        return [
            workflow_id
            for workflow_id, (workflow_type, _) in self.executions.items()
            if workflow_type == AGENT_WORKFLOW
        ]

    def complete(self, run_id: UUID) -> None:
        self.executions[f"agent/{run_id}"] = (
            AGENT_WORKFLOW,
            Status.WORKFLOW_EXECUTION_STATUS_COMPLETED,
        )


def message(
    session_id: UUID, request_id: str = "slack:Ev1", **extra: Any
) -> dict[str, Any]:
    """Keyword arguments for the send, start and steer message verbs."""
    return {
        "session_id": session_id,
        "request_id": request_id,
        "text": "Investigate this alert",
        **extra,
    }


@contextmanager
def temporal(fake: FakeTemporal) -> Iterator[None]:
    with patch(
        "tracecat.agent.backends.base.get_temporal_client",
        return_value=temporal_client(AsyncMock(side_effect=fake.rpc)),
    ):
        yield


@contextmanager
def steering(steer: AsyncMock) -> Iterator[None]:
    """Let the default backend steer, through ``steer``."""
    with (
        patch.object(DefaultBackend, "steering", True),
        patch.object(DefaultBackend, "steer", steer),
    ):
        yield


@asynccontextmanager
async def channel_service(
    db: AsyncSession, context: SessionTurnContext
) -> AsyncIterator[AgentSessionService]:
    """The real admission path; config, entitlement and approvals are stubbed."""
    service = AgentSessionService(db, context.role)

    @asynccontextmanager
    async def agent_config(_session: AgentSession) -> AsyncIterator[AgentConfig]:
        yield context.config

    with (
        patch(
            "tracecat.agent.session.service.missing_backend_entitlement",
            AsyncMock(return_value=None),
        ),
        patch.object(service, "has_pending_approvals", AsyncMock(return_value=False)),
        patch.object(service, "_build_agent_config", agent_config),
        patch.object(
            service, "is_first_prompt_for_session", AsyncMock(return_value=False)
        ),
    ):
        yield service


async def release(db: AsyncSession, session_id: UUID) -> None:
    """Clear the turn pointers, as the finished run's finalize does."""
    session = await db.scalar(select(AgentSession).where(AgentSession.id == session_id))
    assert session is not None
    session.curr_run_id = None
    session.active_stream_id = None
    session.reserved_run_id = None
    session.reserved_at = None
    await db.commit()


def tombstone(fake: FakeTemporal, run_id: UUID) -> None:
    """Close ``run_id``'s workflow ID as recovery does for a lost start."""
    fake.executions[f"agent/{run_id}"] = (
        TOMBSTONE_WORKFLOW,
        Status.WORKFLOW_EXECUTION_STATUS_COMPLETED,
    )


@contextmanager
def first_commit_ack_lost(
    connection: AsyncConnection,
    meanwhile: Callable[[], Awaitable[None]] | None = None,
) -> Iterator[None]:
    """The first dispatch's commit lands, ``meanwhile`` runs, then its ack is lost."""
    fired = False

    def dispatch(
        service_client: ServiceClient, commit: Callable[[], Awaitable[None]]
    ) -> TurnDispatchClient:
        nonlocal fired
        if fired:
            return TurnDispatchClient(service_client, commit)
        fired = True

        async def commit_then_lose_ack() -> None:
            await commit()
            if meanwhile is not None:
                await meanwhile()
            raise ConnectionError("lost commit acknowledgement")

        return TurnDispatchClient(service_client, commit_then_lose_ack)

    with (
        patch("tracecat.agent.backends.base.TurnDispatchClient", dispatch),
        patch(
            "tracecat.agent.backends.base.get_async_session_context_manager",
            side_effect=lambda: AsyncSession(connection),
        ),
    ):
        yield


@pytest.mark.parametrize("fault", ["lost", "ack_lost"])
async def test_crash_before_the_start_then_retry_runs_one_turn(
    connection: AsyncConnection,
    fault: Literal["lost", "ack_lost"],
) -> None:
    fake = FakeTemporal(fault=fault)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        run_id = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with channel_service(db, context) as service:
                with pytest.raises(SessionDispatchUncertain):
                    await service.send_message(**message(session_id))
                reserved = await assert_reserved_by(connection, session_id, run_id)
                # Slack retries the unacknowledged event.
                retried = await service.send_message(**message(session_id))

    assert retried == RunStarted(run_id=run_id)
    assert fake.agent_runs() == [f"agent/{run_id}"]
    # A lost start is re-issued on the reservation's own stream; a landed one is not.
    expected_starts = 2 if fault == "lost" else 1
    assert fake.starts == [f"agent/{run_id}"] * expected_starts
    saved = await assert_reserved_by(connection, session_id, run_id)
    assert saved.active_stream_id == reserved.active_stream_id


@pytest.mark.parametrize("when", ["during", "after"])
async def test_retry_during_or_after_the_run_starts_no_second_turn(
    connection: AsyncConnection,
    when: Literal["during", "after"],
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                assert isinstance(first, RunStarted)
                if when == "after":
                    fake.complete(first.run_id)
                    await release(db, session_id)
                retried = await service.send_message(**message(session_id))

    # Accepted, not busy, and never started twice.
    assert retried == first
    assert fake.starts == [f"agent/{first.run_id}"]


async def test_a_slow_first_start_keeps_the_reservation_of_the_retry_that_won(
    connection: AsyncConnection,
) -> None:
    """The retry re-issues while the first start is in flight and lands first."""
    fake = FakeTemporal()
    retried: list[MessageResult] = []
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as retry_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        run_id = message_run_id(session_id, "slack:Ev1", 0)
        async with (
            channel_service(db, context) as service,
            channel_service(retry_db, context) as retry_service,
        ):

            async def retry_mid_start(_req: StartWorkflowExecutionRequest) -> None:
                fake.on_start = None
                retried.append(await retry_service.send_message(**message(session_id)))

            fake.on_start = retry_mid_start
            with temporal(fake):
                first = await service.send_message(**message(session_id))
                reserved = await assert_reserved_by(connection, session_id, run_id)

    assert retried == [RunStarted(run_id=run_id)]
    assert first == RunStarted(run_id=run_id)
    assert fake.agent_runs() == [f"agent/{run_id}"]
    # The running turn still owns the session, on the stream it writes to.
    assert reserved.active_stream_id is not None


async def test_duplicate_start_after_a_racing_check_is_already_accepted(
    connection: AsyncConnection,
) -> None:
    """Temporal's duplicate rejection settles a retry that read the ID as free."""
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        run_id = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with channel_service(db, context) as service:
                await service.send_message(**message(session_id))
                fake.complete(run_id)
                await release(db, session_id)
                # Hide the run from the first check only, as a race would.
                taken = fake.executions.pop(f"agent/{run_id}")

                async def reveal(req: StartWorkflowExecutionRequest) -> None:
                    fake.on_start = None
                    fake.executions[req.workflow_id] = taken

                fake.on_start = reveal
                retried = await service.send_message(**message(session_id))
                # The retry's reservation names the closed run until the next
                # message's recovery releases it.
                await assert_reserved_by(connection, session_id, run_id)
                following = await service.send_message(
                    **message(session_id, "slack:Ev2")
                )

    assert retried == RunStarted(run_id=run_id)
    next_run_id = message_run_id(session_id, "slack:Ev2", 0)
    assert following == RunStarted(run_id=next_run_id)
    assert fake.agent_runs() == [f"agent/{run_id}", f"agent/{next_run_id}"]


async def test_tombstoned_run_is_replaced_by_the_next_attempt(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal(fault="lost")
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        lost = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with channel_service(db, context) as service:
                with pytest.raises(SessionDispatchUncertain):
                    await service.send_message(**message(session_id))
                await age_reservation(db, session_id, timedelta(minutes=1))
                # Another message recovers the session: it tombstones the lost run.
                other = await service.send_message(**message(session_id, "slack:Ev2"))
                assert isinstance(other, RunStarted)
                fake.complete(other.run_id)
                await release(db, session_id)
                retried = await service.send_message(**message(session_id))

    replacement = message_run_id(session_id, "slack:Ev1", 1)
    assert retried == RunStarted(run_id=replacement)
    assert fake.executions[f"agent/{lost}"][0] == TOMBSTONE_WORKFLOW
    assert sorted(fake.agent_runs()) == sorted(
        [f"agent/{other.run_id}", f"agent/{replacement}"]
    )


async def test_a_lost_commit_ack_keeps_the_reservation_a_duplicate_reissued(
    connection: AsyncConnection,
) -> None:
    """Delivery A's commit lands but its ack is lost; duplicate B re-issues and
    starts the run before A's cleanup, which must not release B's turn."""
    fake = FakeTemporal()
    duplicate: list[RunStarted] = []
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        own = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with (
                channel_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):

                async def duplicate_reissues() -> None:
                    duplicate.append(
                        await other_service.start_message(**message(session_id))
                    )

                with (
                    first_commit_ack_lost(connection, duplicate_reissues),
                    pytest.raises(SessionDispatchUncertain),
                ):
                    await service.start_message(**message(session_id))
                await assert_reserved_by(connection, session_id, own)
                following = await other_service.send_message(
                    **message(session_id, "slack:Ev2")
                )

    assert duplicate == [RunStarted(run_id=own)]
    assert following == RunBusy(run_id=own)
    assert fake.agent_runs() == [f"agent/{own}"]


async def test_a_lost_commit_ack_with_no_duplicate_tombstones_and_releases(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        lost = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with channel_service(db, context) as service:
                with (
                    first_commit_ack_lost(connection),
                    pytest.raises(RuntimeError, match="before dispatch"),
                ):
                    await service.start_message(**message(session_id))
                await assert_reserved_by(connection, session_id, None)
                retried = await service.send_message(**message(session_id))

    replacement = message_run_id(session_id, "slack:Ev1", 1)
    assert retried == RunStarted(run_id=replacement)
    assert fake.executions[f"agent/{lost}"] == (
        TOMBSTONE_WORKFLOW,
        Status.WORKFLOW_EXECUTION_STATUS_TERMINATED,
    )
    assert fake.agent_runs() == [f"agent/{replacement}"]


async def test_a_rejected_start_keeps_the_reservation_a_duplicate_reissued(
    connection: AsyncConnection,
) -> None:
    """Duplicate B re-issues and starts the run while A's start is in flight;
    Temporal then refuses A's start, whose cleanup must not release B's turn."""
    fake = FakeTemporal()
    duplicate: list[RunStarted] = []
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        own = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake):
            async with (
                channel_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):

                async def duplicate_reissues(
                    _req: StartWorkflowExecutionRequest,
                ) -> None:
                    fake.on_start = None
                    duplicate.append(
                        await other_service.start_message(**message(session_id))
                    )
                    fake.fault = "rejected"

                fake.on_start = duplicate_reissues
                with pytest.raises(SessionDispatchUncertain):
                    await service.start_message(**message(session_id))
                await assert_reserved_by(connection, session_id, own)
                following = await other_service.send_message(
                    **message(session_id, "slack:Ev2")
                )

    assert duplicate == [RunStarted(run_id=own)]
    assert following == RunBusy(run_id=own)
    assert fake.agent_runs() == [f"agent/{own}"]


async def test_a_rejected_start_with_no_duplicate_tombstones_and_releases(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal(fault="rejected")
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        rejected = message_run_id(session_id, "slack:Ev1", 0)
        with (
            temporal(fake),
            patch(
                "tracecat.agent.backends.base._publish_run_finished",
                new_callable=AsyncMock,
            ) as run_finished,
        ):
            async with channel_service(db, context) as service:
                with pytest.raises(RuntimeError, match="start was rejected"):
                    await service.start_message(**message(session_id))
                await assert_reserved_by(connection, session_id, None)
                retried = await service.send_message(**message(session_id))

    run_finished.assert_awaited_once()
    assert run_finished.await_args is not None
    assert run_finished.await_args.args[1] == rejected
    replacement = message_run_id(session_id, "slack:Ev1", 1)
    assert retried == RunStarted(run_id=replacement)
    assert fake.executions[f"agent/{rejected}"] == (
        TOMBSTONE_WORKFLOW,
        Status.WORKFLOW_EXECUTION_STATUS_TERMINATED,
    )
    assert fake.agent_runs() == [f"agent/{replacement}"]


async def test_instructions_reach_every_start_of_the_turn(
    connection: AsyncConnection,
) -> None:
    """A lost start's re-issue carries the same instructions; the text stays clean."""
    starts: list[StartWorkflowExecutionRequest] = []

    async def record(req: StartWorkflowExecutionRequest) -> None:
        starts.append(req)

    fake = FakeTemporal(fault="lost", on_start=record)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        assert not context.config.instructions
        sent = message(
            context.session.id,
            instructions="This message came from Slack, from Dana.",
        )
        with temporal(fake):
            async with channel_service(db, context) as service:
                with pytest.raises(SessionDispatchUncertain):
                    await service.send_message(**sent)
                assert isinstance(await service.send_message(**sent), RunStarted)

    assert len(starts) == 2
    for req in starts:
        (args,) = await get_data_converter().decode(
            list(req.input.payloads), [AgentWorkflowArgs]
        )
        assert args.agent_args.config.instructions == sent["instructions"]
        assert args.agent_args.user_prompt == "Investigate this alert"
        # Only channel ingress starts turns here; the prompt row records it.
        assert args.agent_args.origin is UserMessageOrigin.CHANNEL


@pytest.mark.parametrize("author_id", [uuid4(), None], ids=["linked", "unlinked"])
async def test_a_channel_message_credits_its_linked_sender(
    connection: AsyncConnection, author_id: UUID | None
) -> None:
    """A linked sender becomes the prompt's author; an unlinked one stays NULL."""
    starts: list[StartWorkflowExecutionRequest] = []

    async def record(req: StartWorkflowExecutionRequest) -> None:
        starts.append(req)

    fake = FakeTemporal(on_start=record)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        with temporal(fake):
            async with channel_service(db, context) as service:
                sent = message(context.session.id, author_id=author_id)
                assert isinstance(await service.send_message(**sent), RunStarted)

    [req] = starts
    (args,) = await get_data_converter().decode(
        list(req.input.payloads), [AgentWorkflowArgs]
    )
    assert args.role.type == "service"
    assert args.agent_args.author_id == author_id


async def test_a_steer_from_a_linked_sender_credits_them(
    connection: AsyncConnection,
) -> None:
    steer = AsyncMock(return_value=True)
    author_id = uuid4()
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                steered = await service.send_message(
                    **message(session_id, "slack:Ev2", author_id=author_id)
                )

    assert steered == RunSteered(run_id=first.run_id)
    steer.assert_awaited_once_with(
        first.run_id,
        message_run_id(session_id, "slack:Ev2", 0),
        "Investigate this alert",
        author_id=author_id,
        origin=UserMessageOrigin.CHANNEL,
    )


async def test_message_while_another_run_is_going_is_busy_on_claude(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                assert isinstance(first, RunStarted)
                busy = await service.send_message(**message(session_id, "slack:Ev2"))

    assert busy == RunBusy(run_id=first.run_id)
    assert fake.starts == [f"agent/{first.run_id}"]
    await assert_reserved_by(connection, session_id, first.run_id)


async def test_a_message_holds_no_transaction_while_temporal_answers(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                assert isinstance(first, RunStarted)
                fake.db, fake.in_transaction_at_describe = db, []
                busy = await service.send_message(**message(session_id, "slack:Ev2"))

    assert busy == RunBusy(run_id=first.run_id)
    # Start then steer: each reads the message's run, then the running one.
    assert fake.in_transaction_at_describe
    assert not any(fake.in_transaction_at_describe)


@pytest.mark.parametrize("verb", ["start_message", "steer_message"])
@pytest.mark.parametrize(
    "refusal", [SessionAwaitingApprovalsError, EntitlementRequired]
)
async def test_a_refusal_stops_new_messages_but_not_accepted_retries(
    connection: AsyncConnection,
    verb: str,
    refusal: type[SessionAwaitingApprovalsError | EntitlementRequired],
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                fake.db, fake.in_transaction_at_describe = db, []
                refusing = (
                    patch.object(
                        service, "has_pending_approvals", AsyncMock(return_value=True)
                    )
                    if refusal is SessionAwaitingApprovalsError
                    else patch(
                        "tracecat.agent.session.service.missing_backend_entitlement",
                        AsyncMock(return_value=Entitlement.AGENT_RUNTIME_PREVIEW),
                    )
                )
                with refusing:
                    retried = await getattr(service, verb)(**message(session_id))
                    with pytest.raises(refusal):
                        await getattr(service, verb)(**message(session_id, "slack:Ev2"))

    assert retried == first
    assert fake.in_transaction_at_describe
    assert not any(fake.in_transaction_at_describe)


async def test_stop_targets_only_the_expected_run(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()

    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with (
            temporal(fake),
            patch.object(DefaultBackend, "cancel", AsyncMock()) as cancel,
        ):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                assert isinstance(first, RunStarted)
                stale_run_id = uuid4()
                stale = await service.stop_run(session_id, run_id=stale_run_id)
                stopping = await service.stop_run(session_id, run_id=first.run_id)
                fake.complete(first.run_id)
                finished = await service.stop_run(session_id, run_id=first.run_id)

    assert stale == RunSuperseded(current_run_id=first.run_id)
    assert stopping == RunStopping(run_id=first.run_id)
    assert finished == RunAlreadyFinished(run_id=first.run_id)
    cancel.assert_awaited_once_with(first.run_id)


def test_run_ids_are_stable_per_request_and_attempt() -> None:
    session_id = uuid4()
    ids = {
        message_run_id(session_id, request_id, attempt)
        for request_id in ("slack:Ev1", "slack:Ev2")
        for attempt in range(3)
    }
    assert len(ids) == 6
    assert message_run_id(session_id, "slack:Ev1", 0) == message_run_id(
        session_id, "slack:Ev1", 0
    )
    assert message_run_id(uuid4(), "slack:Ev1", 0) != message_run_id(
        session_id, "slack:Ev1", 0
    )


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (unavailable(), SessionDispatchUncertain),
        (RPCError("cancelled", RPCStatusCode.CANCELLED, b""), SessionDispatchUncertain),
        (RPCError("denied", RPCStatusCode.PERMISSION_DENIED, b""), RPCError),
    ],
    ids=["transient", "cancelled", "permanent"],
)
async def test_only_a_transient_describe_failure_is_retryable(
    error: RPCError, raised: type[Exception]
) -> None:
    client = temporal_client(AsyncMock(side_effect=error))
    with patch("tracecat.agent.backends.base.get_temporal_client", return_value=client):
        with pytest.raises(raised) as caught:
            await DefaultBackend().turn_start_state(uuid4())
    assert type(caught.value) is raised


@pytest.mark.parametrize(
    ("steer", "result"),
    [
        (AsyncMock(return_value=True), RunSteered),
        (AsyncMock(return_value=False), RunBusy),
        (AsyncMock(side_effect=AgentControlRejected("refused")), RunBusy),
        (None, RunBusy),
    ],
    ids=["steered", "declined", "refused", "cannot-steer"],
)
async def test_a_message_to_a_running_turn_steers_or_is_busy(
    connection: AsyncConnection, steer: AsyncMock | None, result: type[MessageResult]
) -> None:
    """The message's run id is the steer id; a backend that cannot steer is busy."""
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer) if steer else nullcontext():
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                outcome = await service.steer_message(
                    **message(session_id, "slack:Ev2")
                )

    assert outcome == result(run_id=first.run_id)
    assert fake.starts == [f"agent/{first.run_id}"]
    if steer is not None:
        steer.assert_awaited_once_with(
            first.run_id,
            message_run_id(session_id, "slack:Ev2", 0),
            "Investigate this alert",
            author_id=None,
            origin=UserMessageOrigin.CHANNEL,
        )


@pytest.mark.parametrize("request_id", ["", "  "])
async def test_a_blank_request_id_is_refused(
    connection: AsyncConnection, request_id: str
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        with temporal(fake), pytest.raises(TracecatValidationError, match="blank"):
            async with channel_service(db, context) as service:
                await service.send_message(
                    **message(context.session.id, request_id=request_id)
                )
    assert fake.starts == []


async def test_start_reports_the_active_run_and_steers_nothing(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                with pytest.raises(SessionTurnActiveError) as active:
                    await service.start_message(**message(session_id, "slack:Ev2"))

    assert active.value.run_id == first.run_id
    assert fake.starts == [f"agent/{first.run_id}"]
    steer.assert_not_awaited()


async def test_steer_of_a_started_message_returns_its_run_and_steers_nothing(
    connection: AsyncConnection,
) -> None:
    """A retry through the other verb gets the first verb's outcome."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                fake.complete(first.run_id)
                await release(db, session_id)
                newer = await service.start_message(**message(session_id, "slack:Ev2"))
                retried = await service.steer_message(**message(session_id))

    assert retried == first
    steer.assert_not_awaited()
    assert fake.starts == [f"agent/{first.run_id}", f"agent/{newer.run_id}"]


@pytest.mark.parametrize("seen_by", ["pre-check", "lock"])
async def test_a_duplicate_whose_run_ran_meanwhile_is_never_steered(
    connection: AsyncConnection, seen_by: Literal["pre-check", "lock"]
) -> None:
    """The duplicate read its run as free; the original then ran and finished,
    and a newer message's run holds the session when the duplicate starts."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                fake.complete(first.run_id)
                await release(db, session_id)
                newer = await service.send_message(**message(session_id, "slack:Ev2"))
                assert isinstance(newer, RunStarted)
                # On the lock path the newer run took the session after the pre-check.
                pre_check_misses = (
                    patch.object(
                        service,
                        "get_turn_lifecycle",
                        AsyncMock(
                            return_value=TurnLifecycleResult(TurnLifecycle.NONE, None)
                        ),
                    )
                    if seen_by == "lock"
                    else nullcontext()
                )
                with (
                    pre_check_misses,
                    patch.object(
                        DefaultBackend,
                        "turn_start_state",
                        AsyncMock(side_effect=["missing", "started"]),
                    ),
                ):
                    duplicate = await service.send_message(**message(session_id))

    assert duplicate == first
    steer.assert_not_awaited()
    assert fake.starts == [f"agent/{first.run_id}", f"agent/{newer.run_id}"]


async def test_a_start_raced_after_a_tombstone_settles_on_the_replacement(
    connection: AsyncConnection,
) -> None:
    """Attempt 0 is tombstoned; attempt 1 read as free is taken before its start."""
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        tombstone(fake, message_run_id(session_id, "slack:Ev1", 0))
        replacement = message_run_id(session_id, "slack:Ev1", 1)

        async def taken_meanwhile(req: StartWorkflowExecutionRequest) -> None:
            fake.on_start = None
            fake.executions[req.workflow_id] = (
                AGENT_WORKFLOW,
                Status.WORKFLOW_EXECUTION_STATUS_RUNNING,
            )

        fake.on_start = taken_meanwhile
        with temporal(fake):
            async with channel_service(db, context) as service:
                started = await service.start_message(**message(session_id))

    assert started == RunStarted(run_id=replacement)
    assert fake.starts == [f"agent/{replacement}"]


async def test_a_steer_after_a_lost_start_uses_the_replacement_run_as_steer_id(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        tombstone(fake, message_run_id(session_id, "slack:Ev2", 0))
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                steered = await service.steer_message(
                    **message(session_id, "slack:Ev2")
                )

    assert steered == RunSteered(run_id=first.run_id)
    steer.assert_awaited_once_with(
        first.run_id,
        message_run_id(session_id, "slack:Ev2", 1),
        "Investigate this alert",
        author_id=None,
        origin=UserMessageOrigin.CHANNEL,
    )


@pytest.mark.parametrize(
    ("released", "lifecycle"),
    [(True, TurnLifecycle.NONE), (False, TurnLifecycle.COMPLETED)],
    ids=["released", "finished"],
)
async def test_steer_with_no_running_turn_is_the_control_conflict(
    connection: AsyncConnection, released: bool, lifecycle: TurnLifecycle
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                fake.complete(first.run_id)
                if released:
                    await release(db, session_id)
                with pytest.raises(
                    TracecatConflictError, match="does not have an active turn"
                ) as conflict:
                    await service.steer_message(**message(session_id, "slack:Ev2"))

    assert conflict.value.detail == {"lifecycle": lifecycle.value}
    steer.assert_not_awaited()


async def test_steer_never_reaches_a_run_that_released_the_session(
    connection: AsyncConnection,
) -> None:
    """The loaded row still names a run that released the session while its
    workflow closes; a newer run, started elsewhere, now holds the session."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake), steering(steer):
            async with (
                channel_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):
                await service.start_message(**message(session_id))
                await release(other_db, session_id)
                newer = await other_service.start_message(
                    **message(session_id, "slack:Ev2")
                )
                steered = await service.steer_message(
                    **message(session_id, "slack:Ev3")
                )

    assert steered == RunSteered(run_id=newer.run_id)
    steer.assert_awaited_once_with(
        newer.run_id,
        message_run_id(session_id, "slack:Ev3", 0),
        "Investigate this alert",
        author_id=None,
        origin=UserMessageOrigin.CHANNEL,
    )


async def test_send_is_busy_when_the_holder_finishes_before_the_steer(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        with temporal(fake):
            async with channel_service(db, context) as service:
                first = await service.send_message(**message(session_id))
                assert isinstance(first, RunStarted)
                start = service.start_message

                async def holder_finishes_after_refusing(
                    session_id: UUID, **kwargs: Any
                ) -> RunStarted:
                    try:
                        return await start(session_id, **kwargs)
                    except SessionTurnActiveError as e:
                        fake.complete(e.run_id)
                        await release(db, session_id)
                        raise

                with patch.object(
                    service, "start_message", holder_finishes_after_refusing
                ):
                    sent = await service.send_message(
                        **message(session_id, "slack:Ev2")
                    )

    assert sent == RunBusy(run_id=first.run_id)
    assert fake.starts == [f"agent/{first.run_id}"]


async def test_a_message_never_steers_its_own_run(
    connection: AsyncConnection,
) -> None:
    """The holder refuses delivery A, then finishes; A reads its own run as free,
    and delivery B starts that run before A re-reads the session's current run."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        own = message_run_id(session_id, "slack:Ev2", 0)
        with temporal(fake), steering(steer):
            async with (
                channel_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):
                holder = await service.send_message(**message(session_id))
                assert isinstance(holder, RunStarted)
                start, reload = service.start_message, service._reload_current_run
                refused = False

                async def holder_finishes_after_refusing(
                    session_id: UUID, **kwargs: Any
                ) -> RunStarted:
                    nonlocal refused
                    try:
                        return await start(session_id, **kwargs)
                    except SessionTurnActiveError as e:
                        refused = True
                        fake.complete(e.run_id)
                        await release(db, session_id)
                        raise

                # Runs between A's run lookup and its re-read.
                async def duplicate_starts_after_lookup(
                    agent_session: AgentSession,
                ) -> None:
                    if refused:
                        await other_service.start_message(
                            **message(session_id, "slack:Ev2")
                        )
                    await reload(agent_session)

                with (
                    patch.object(
                        service, "start_message", holder_finishes_after_refusing
                    ),
                    patch.object(
                        service, "_reload_current_run", duplicate_starts_after_lookup
                    ),
                ):
                    sent = await service.send_message(
                        **message(session_id, "slack:Ev2")
                    )

    assert sent == RunStarted(run_id=own)
    steer.assert_not_awaited()
    assert fake.starts == [f"agent/{holder.run_id}", f"agent/{own}"]


async def test_a_message_whose_own_run_start_was_lost_is_not_reported_started(
    connection: AsyncConnection,
) -> None:
    """As above, but duplicate B's start is lost: the session names A's run,
    which never started, so A must not read as accepted."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    duplicate: list[str] = []
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        own = message_run_id(session_id, "slack:Ev2", 0)
        with temporal(fake), steering(steer):
            async with (
                channel_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):
                holder = await service.send_message(**message(session_id))
                assert isinstance(holder, RunStarted)
                start, reload = service.start_message, service._reload_current_run
                refused = False

                async def holder_finishes_after_refusing(
                    session_id: UUID, **kwargs: Any
                ) -> RunStarted:
                    nonlocal refused
                    try:
                        return await start(session_id, **kwargs)
                    except SessionTurnActiveError as e:
                        refused = True
                        fake.complete(e.run_id)
                        await release(db, session_id)
                        raise

                async def duplicate_reserves_but_its_start_is_lost(
                    agent_session: AgentSession,
                ) -> None:
                    if refused and not duplicate:
                        fake.fault = "lost"
                        try:
                            await other_service.start_message(
                                **message(session_id, "slack:Ev2")
                            )
                        except SessionDispatchUncertain:
                            duplicate.append("uncertain")
                    await reload(agent_session)

                with (
                    patch.object(
                        service, "start_message", holder_finishes_after_refusing
                    ),
                    patch.object(
                        service,
                        "_reload_current_run",
                        duplicate_reserves_but_its_start_is_lost,
                    ),
                    pytest.raises(SessionDispatchUncertain),
                ):
                    await service.send_message(**message(session_id, "slack:Ev2"))
                assert fake.agent_runs() == [f"agent/{holder.run_id}"]
                retried = await service.send_message(**message(session_id, "slack:Ev2"))

    assert duplicate == ["uncertain"]
    assert retried == RunStarted(run_id=own)
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{holder.run_id}", f"agent/{own}"]


async def test_a_steer_retry_after_a_lost_start_is_uncertain_and_steers_nothing(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal(fault="lost")
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        own = message_run_id(session_id, "slack:Ev1", 0)
        with temporal(fake), steering(steer):
            async with channel_service(db, context) as service:
                with pytest.raises(SessionDispatchUncertain):
                    await service.start_message(**message(session_id))
                with pytest.raises(SessionDispatchUncertain, match="unconfirmed"):
                    await service.steer_message(**message(session_id))
                assert fake.agent_runs() == []
                retried = await service.send_message(**message(session_id))

    assert retried == RunStarted(run_id=own)
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{own}"]


@asynccontextmanager
async def control_service(
    db: AsyncSession, context: SessionTurnContext, *, forms_enabled: bool = False
) -> AsyncIterator[AgentSessionService]:
    """The real control/steer-or-start admission path against PostgreSQL."""
    async with channel_service(db, context) as service:
        with (
            patch.object(service, "require_entitlement", AsyncMock(return_value=None)),
            patch.object(
                service, "_forms_enabled", AsyncMock(return_value=forms_enabled)
            ),
        ):
            yield service


@pytest.mark.parametrize(
    "released",
    [True, False],
    ids=["released", "finished"],
)
async def test_steer_control_starts_a_turn_when_no_turn_is_running(
    connection: AsyncConnection, released: bool
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                fake.complete(first.run_id)
                if released:
                    await release(db, session_id)
                fake.db, fake.in_transaction_at_describe = db, []
                receipt = await service.control(session_id, req)

    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{first.run_id}", f"agent/{expected_run_id}"]
    assert fake.in_transaction_at_describe
    # Every pre-lock describe runs outside a DB transaction; when recovering a
    # finished run, only `_release_terminal_turn` describes under its row lock.
    pre_lock = (
        fake.in_transaction_at_describe
        if released
        else fake.in_transaction_at_describe[:-1]
    )
    assert pre_lock
    assert not any(pre_lock)


@pytest.mark.parametrize(
    "state",
    ["running", "completed", "newer_running"],
)
async def test_steer_control_retry_with_same_id_returns_same_run(
    connection: AsyncConnection,
    state: Literal["running", "completed", "newer_running"],
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.control(session_id, req)
                if state in ("completed", "newer_running"):
                    fake.complete(expected_run_id)
                    await release(db, session_id)
                if state == "newer_running":
                    await service.start_message(**message(session_id, "other:1"))
                retried = await service.control(session_id, req)

    assert first == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    assert retried == first
    steer.assert_not_awaited()
    expected_starts = [f"agent/{expected_run_id}"]
    if state == "newer_running":
        expected_starts.append(f"agent/{message_run_id(session_id, 'other:1', 0)}")
    assert fake.agent_runs() == expected_starts


async def test_steer_control_into_running_turn_returns_accepted_and_ignores_page_context(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(
            type="steer",
            id=uuid4(),
            text="Focus on the critical alert",
            page_context=ChatPageContext(kind="form", id=uuid4()),
        )
        with temporal(fake), steering(steer):
            async with control_service(db, context, forms_enabled=True) as service:
                running = await service.start_message(**message(session_id))
                receipt = await service.control(session_id, req)

    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=running.run_id, status="accepted"
    )
    steer.assert_awaited_once_with(
        running.run_id,
        req.id,
        req.text,
        author_id=None,
        origin=UserMessageOrigin.TRACECAT,
    )
    assert fake.agent_runs() == [f"agent/{running.run_id}"]


@pytest.mark.parametrize("refusal", ["declined", "rejected"])
@pytest.mark.parametrize("released", [True, False], ids=["released", "completed"])
async def test_steer_control_falls_back_to_start_when_closing_turn_refuses(
    connection: AsyncConnection,
    refusal: Literal["declined", "rejected"],
    released: bool,
) -> None:
    fake = FakeTemporal()
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as worker_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)

        async def closing_steer(run_id: UUID, *_args: Any, **_kwargs: Any) -> bool:
            fake.complete(run_id)
            if released:
                await release(worker_db, session_id)
            if refusal == "rejected":
                raise AgentControlRejected("turn is closing")
            return False

        steer = AsyncMock(side_effect=closing_steer)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                receipt = await service.control(session_id, req)
                retried = await service.control(session_id, req)

    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    assert retried == receipt
    steer.assert_awaited_once()
    assert fake.agent_runs() == [f"agent/{first.run_id}", f"agent/{expected_run_id}"]


@pytest.mark.parametrize("refusal", ["declined", "rejected"])
async def test_steer_control_raises_uncertain_when_turn_stays_held_past_wait(
    connection: AsyncConnection, refusal: Literal["declined", "rejected"]
) -> None:
    """When a refusing turn still holds curr_run_id past the settle wait,
    steer raises AgentControlUncertain (503 retryable) instead of 409."""
    fake = FakeTemporal()
    steer = (
        AsyncMock(return_value=False)
        if refusal == "declined"
        else AsyncMock(side_effect=AgentControlRejected("refused"))
    )
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        with (
            temporal(fake),
            steering(steer),
            patch("tracecat.agent.session.service._STEER_SETTLE_BACKOFF_SECONDS", 0),
        ):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                with pytest.raises(AgentControlUncertain):
                    await service.control(session_id, req)

    assert fake.agent_runs() == [f"agent/{first.run_id}"]


@pytest.mark.parametrize("refusal", ["declined", "rejected"])
async def test_steer_control_waits_out_closing_turn_that_releases_after_rejection(
    connection: AsyncConnection, refusal: Literal["declined", "rejected"]
) -> None:
    """Reproduces Mist's closing/cancelled window: validate_steer raises
    AgentControlRejected (or steer returns False without a command row) while
    the turn is still RUNNING in Temporal and still holds curr_run_id until
    finish() commits."""
    fake = FakeTemporal()
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as worker_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)
        steer = (
            AsyncMock(return_value=False)
            if refusal == "declined"
            else AsyncMock(side_effect=AgentControlRejected("Turn is settling"))
        )
        with (
            temporal(fake),
            steering(steer),
            patch("tracecat.agent.session.service._STEER_SETTLE_BACKOFF_SECONDS", 0),
        ):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                orig_start = service.start_message
                attempts = 0

                async def finish_after_first_conflict(
                    sid: UUID, **kwargs: Any
                ) -> RunStarted:
                    nonlocal attempts
                    attempts += 1
                    try:
                        return await orig_start(sid, **kwargs)
                    except SessionTurnActiveError:
                        if attempts == 1:
                            fake.complete(first.run_id)
                            await release(worker_db, session_id)
                        raise

                with patch.object(
                    service, "start_message", finish_after_first_conflict
                ):
                    receipt = await service.control(session_id, req)

    assert attempts == 2
    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    steer.assert_awaited_once()
    assert fake.agent_runs() == [f"agent/{first.run_id}", f"agent/{expected_run_id}"]


@pytest.mark.parametrize(
    ("final_state", "expected_status"),
    [
        (CommandState.SETTLED, "accepted"),
        (CommandState.WITHDRAWN, "withdrawn"),
        (CommandState.REJECTED, "rejected"),
    ],
)
@pytest.mark.parametrize("session_state", ["idle", "newer_running"])
async def test_steer_control_retry_after_delivered_steer_never_starts_second_turn(
    connection: AsyncConnection,
    final_state: CommandState,
    expected_status: Literal["accepted", "withdrawn", "rejected"],
    session_state: Literal["idle", "newer_running"],
) -> None:
    """A steer accepted by turn A whose response was lost must never start a
    new turn when retried after A finishes (even if a newer turn now runs)."""
    fake = FakeTemporal()
    store = PgSessionCommandStore(
        lambda: AsyncSession(connection, expire_on_commit=False)
    )
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Run once only")

        async def record_and_accept(
            run_id: UUID,
            message_id: UUID,
            text: str,
            *,
            author_id: UUID | None,
            origin: UserMessageOrigin,
        ) -> bool:
            await store.admit(
                SessionCommand(
                    root_session_id=session_id,
                    session_id=session_id,
                    request_id=str(message_id),
                    type=CommandType.STEER,
                    turn_id=run_id,
                    generation=run_id,
                    payload=SteerPayload(text=text, author_id=author_id, origin=origin),
                    state=CommandState.ACCEPTED,
                )
            )
            return True

        steer = AsyncMock(side_effect=record_and_accept)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                accepted = await service.control(session_id, req)
                assert accepted == AgentControlReceipt(
                    id=req.id, type="steer", run_id=first.run_id, status="accepted"
                )
                await store.mark(session_id, str(req.id), final_state)
                fake.complete(first.run_id)
                await release(db, session_id)
                if session_state == "newer_running":
                    await service.start_message(**message(session_id, "other:2"))
                retried = await service.control(session_id, req)

    assert retried == AgentControlReceipt(
        id=req.id, type="steer", run_id=first.run_id, status=expected_status
    )
    steer.assert_awaited_once()
    expected_runs = [f"agent/{first.run_id}"]
    if session_state == "newer_running":
        expected_runs.append(f"agent/{message_run_id(session_id, 'other:2', 0)}")
    assert fake.agent_runs() == expected_runs


async def test_steer_control_concurrent_retry_caught_under_session_lock(
    connection: AsyncConnection,
) -> None:
    """Two concurrent requests with the same steer ID both pass the initial
    `_delivered_steer` read; request 1 delivers to turn A which then finishes
    and releases the session before request 2 reaches `start_turn`. The
    lock-scoped command check inside `start_turn` catches the prior delivery
    and never starts turn B."""
    fake = FakeTemporal()
    store = PgSessionCommandStore(
        lambda: AsyncSession(connection, expire_on_commit=False)
    )
    async with (
        AsyncSession(connection, expire_on_commit=False) as db1,
        AsyncSession(connection, expire_on_commit=False) as db2,
    ):
        context = await make_context(db1)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Execute once")

        async def record_and_accept(
            run_id: UUID,
            message_id: UUID,
            text: str,
            *,
            author_id: UUID | None,
            origin: UserMessageOrigin,
        ) -> bool:
            await store.admit(
                SessionCommand(
                    root_session_id=session_id,
                    session_id=session_id,
                    request_id=str(message_id),
                    type=CommandType.STEER,
                    turn_id=run_id,
                    generation=run_id,
                    payload=SteerPayload(text=text, author_id=author_id, origin=origin),
                    state=CommandState.ACCEPTED,
                )
            )
            return True

        steer = AsyncMock(side_effect=record_and_accept)
        with temporal(fake), steering(steer):
            async with (
                control_service(db1, context) as svc1,
                control_service(db2, context) as svc2,
            ):
                first = await svc1.start_message(**message(session_id))
                orig_reload = svc2._reload_current_run
                interleaved = False

                async def deliver_and_finish_mid_flight(
                    agent_session: AgentSession,
                ) -> None:
                    nonlocal interleaved
                    if not interleaved:
                        interleaved = True
                        # Request 1 delivers into turn A, which finishes and releases.
                        first_receipt = await svc1.control(session_id, req)
                        assert first_receipt == AgentControlReceipt(
                            id=req.id,
                            type="steer",
                            run_id=first.run_id,
                            status="accepted",
                        )
                        await store.mark(session_id, str(req.id), CommandState.SETTLED)
                        fake.complete(first.run_id)
                        await release(db1, session_id)
                    await orig_reload(agent_session)

                # Request 2 already passed its initial `_delivered_steer` read
                # before `deliver_and_finish_mid_flight` runs; it sees an idle
                # session and falls through to `start_message` -> `start_turn`.
                with patch.object(
                    svc2, "_reload_current_run", deliver_and_finish_mid_flight
                ):
                    second_receipt = await svc2.control(session_id, req)

    assert second_receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=first.run_id, status="accepted"
    )
    steer.assert_awaited_once()
    assert fake.agent_runs() == [f"agent/{first.run_id}"]


async def test_steer_control_concurrent_retry_never_steers_later_turn_after_fallback(
    connection: AsyncConnection,
) -> None:
    """Two concurrent requests share steer ID S while idle. Request 2 pauses
    after its initial `_delivered_steer` read while Request 1 starts fallback
    turn A, A finishes, and another message starts turn B. Because Request 2
    observes `curr_run_id = B` before `_message_run`, it sees A is already
    started and returns `started(A)` without steering B."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with (
        AsyncSession(connection, expire_on_commit=False) as db1,
        AsyncSession(connection, expire_on_commit=False) as db2,
    ):
        context = await make_context(db1)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Run once")
        fallback_run_id = message_run_id(session_id, str(req.id), 0)
        with temporal(fake), steering(steer):
            async with (
                control_service(db1, context) as svc1,
                control_service(db2, context) as svc2,
            ):
                orig_reload = svc2._reload_current_run
                interleaved = False
                later_run_id: UUID | None = None

                async def fallback_runs_and_later_turn_starts(
                    agent_session: AgentSession,
                ) -> None:
                    nonlocal interleaved, later_run_id
                    if not interleaved:
                        interleaved = True
                        first_receipt = await svc1.control(session_id, req)
                        assert first_receipt == AgentControlReceipt(
                            id=req.id,
                            type="steer",
                            run_id=fallback_run_id,
                            status="started",
                        )
                        fake.complete(fallback_run_id)
                        await release(db1, session_id)
                        later = await svc1.start_message(**message(session_id, "later"))
                        later_run_id = later.run_id
                    await orig_reload(agent_session)

                with patch.object(
                    svc2, "_reload_current_run", fallback_runs_and_later_turn_starts
                ):
                    second_receipt = await svc2.control(session_id, req)

    assert later_run_id is not None
    assert second_receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=fallback_run_id, status="started"
    )
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{fallback_run_id}", f"agent/{later_run_id}"]


async def test_steer_control_still_steers_running_turn_parked_on_approvals(
    connection: AsyncConnection,
) -> None:
    """An approval-paused turn is still RUNNING and stays steerable."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Clarify while paused")
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                running = await service.start_message(**message(session_id))
                with patch.object(
                    service, "has_pending_approvals", AsyncMock(return_value=True)
                ):
                    receipt = await service.control(session_id, req)

    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=running.run_id, status="accepted"
    )
    steer.assert_awaited_once()
    assert fake.agent_runs() == [f"agent/{running.run_id}"]


async def test_steer_control_into_running_subagent_works_but_idle_subagent_refuses(
    connection: AsyncConnection,
) -> None:
    """Steering a running subagent preserves main behavior; idle fallback refuses."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        running_req = AgentSteerControl(type="steer", id=uuid4(), text="Keep going")
        idle_req = AgentSteerControl(type="steer", id=uuid4(), text="Start new")
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                context.session.spawned_by_session_id = uuid4()
                await db.commit()
                receipt = await service.control(session_id, running_req)
                assert receipt == AgentControlReceipt(
                    id=running_req.id,
                    type="steer",
                    run_id=first.run_id,
                    status="accepted",
                )
                fake.complete(first.run_id)
                await release(db, session_id)
                with pytest.raises(SubagentSessionReadOnlyError):
                    await service.control(session_id, idle_req)

    steer.assert_awaited_once()
    assert fake.agent_runs() == [f"agent/{first.run_id}"]


async def test_steer_control_ignores_child_session_command_with_same_id(
    connection: AsyncConnection,
) -> None:
    """A steer recorded for a spawned child session must not swallow a root steer."""
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    store = PgSessionCommandStore(
        lambda: AsyncSession(connection, expire_on_commit=False)
    )
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Root follow-up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)
        await store.admit(
            SessionCommand(
                root_session_id=session_id,
                session_id=uuid4(),
                request_id=str(req.id),
                type=CommandType.STEER,
                turn_id=uuid4(),
                generation=uuid4(),
                payload=SteerPayload(
                    text="Child steer", origin=UserMessageOrigin.TRACECAT
                ),
                state=CommandState.ACCEPTED,
            )
        )
        await store.mark(session_id, str(req.id), CommandState.SETTLED)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                receipt = await service.control(session_id, req)

    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    assert fake.agent_runs() == [f"agent/{expected_run_id}"]


async def test_steer_control_steers_concurrent_turn_started_while_idle(
    connection: AsyncConnection,
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with (
        AsyncSession(connection, expire_on_commit=False) as db,
        AsyncSession(connection, expire_on_commit=False) as other_db,
    ):
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Steer me in")
        with temporal(fake), steering(steer):
            async with (
                control_service(db, context) as service,
                channel_service(other_db, context) as other_service,
            ):
                orig_start = service.start_message
                raced = False
                other_run_id: UUID | None = None

                async def start_races_with_other(
                    sid: UUID, **kwargs: Any
                ) -> RunStarted:
                    nonlocal raced, other_run_id
                    if not raced:
                        raced = True
                        other = await other_service.start_message(
                            **message(sid, "concurrent:1")
                        )
                        other_run_id = other.run_id
                    return await orig_start(sid, **kwargs)

                with patch.object(service, "start_message", start_races_with_other):
                    receipt = await service.control(session_id, req)

    assert other_run_id is not None
    assert receipt == AgentControlReceipt(
        id=req.id, type="steer", run_id=other_run_id, status="accepted"
    )
    steer.assert_awaited_once_with(
        other_run_id,
        req.id,
        req.text,
        author_id=None,
        origin=UserMessageOrigin.TRACECAT,
    )
    assert fake.agent_runs() == [f"agent/{other_run_id}"]


@pytest.mark.parametrize("control", ["cancel", "withdraw"])
@pytest.mark.parametrize("released", [True, False], ids=["released", "finished"])
async def test_cancel_and_withdraw_with_no_turn_still_conflict(
    connection: AsyncConnection,
    control: Literal["cancel", "withdraw"],
    released: bool,
) -> None:
    fake = FakeTemporal()
    withdraw = AsyncMock(return_value=WithdrawResult())
    cancel = AsyncMock()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        request = (
            AgentCancelControl(type="cancel", id=uuid4())
            if control == "cancel"
            else AgentWithdrawControl(type="withdraw", id=uuid4())
        )
        with (
            temporal(fake),
            patch.object(DefaultBackend, "withdrawing", True),
            patch.object(DefaultBackend, "withdraw", withdraw),
            patch.object(DefaultBackend, "cancel", cancel),
        ):
            async with control_service(db, context) as service:
                first = await service.start_message(**message(session_id))
                fake.complete(first.run_id)
                if released:
                    await release(db, session_id)
                with pytest.raises(
                    TracecatConflictError, match="does not have an active turn"
                ):
                    await service.control(session_id, request)

    withdraw.assert_not_awaited()
    cancel.assert_not_awaited()


async def test_steer_control_carries_page_context_and_compact_into_started_turn(
    connection: AsyncConnection,
) -> None:
    starts: list[StartWorkflowExecutionRequest] = []

    async def record(req: StartWorkflowExecutionRequest) -> None:
        starts.append(req)

    fake = FakeTemporal(on_start=record)
    steer = AsyncMock(return_value=True)
    form_id = uuid4()
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(
            type="steer",
            id=uuid4(),
            text="/compact focus on the form",
            page_context=ChatPageContext(kind="form", id=form_id),
        )
        with temporal(fake), steering(steer):
            async with control_service(db, context, forms_enabled=True) as service:
                receipt = await service.control(session_id, req)

    assert receipt.status == "started"
    assert len(starts) == 1
    (args,) = await get_data_converter().decode(
        list(starts[0].input.payloads), [AgentWorkflowArgs]
    )
    assert args.agent_args.user_prompt == "/compact focus on the form"
    assert form_page_context(form_id) in args.agent_args.config.instructions
    assert args.agent_args.origin is UserMessageOrigin.TRACECAT


@pytest.mark.parametrize("fault", ["lost", "ack_lost"])
async def test_steer_control_reissues_lost_start_without_steering_own_run(
    connection: AsyncConnection, fault: Literal["lost", "ack_lost"]
) -> None:
    fake = FakeTemporal(fault=fault)
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        req = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
        expected_run_id = message_run_id(session_id, str(req.id), 0)
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                with pytest.raises(SessionDispatchUncertain):
                    await service.control(session_id, req)
                retried = await service.control(session_id, req)

    assert retried == AgentControlReceipt(
        id=req.id, type="steer", run_id=expected_run_id, status="started"
    )
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{expected_run_id}"]


@pytest.mark.parametrize(
    "refusal", [SessionAwaitingApprovalsError, EntitlementRequired]
)
async def test_steer_control_enforces_admission_but_allows_accepted_retry(
    connection: AsyncConnection,
    refusal: type[SessionAwaitingApprovalsError | EntitlementRequired],
) -> None:
    fake = FakeTemporal()
    steer = AsyncMock(return_value=True)
    async with AsyncSession(connection, expire_on_commit=False) as db:
        context = await make_context(db)
        session_id = context.session.id
        first_req = AgentSteerControl(type="steer", id=uuid4(), text="First")
        second_req = AgentSteerControl(type="steer", id=uuid4(), text="Second")
        with temporal(fake), steering(steer):
            async with control_service(db, context) as service:
                first = await service.control(session_id, first_req)
                fake.complete(first.run_id)
                await release(db, session_id)
                refusing = (
                    patch.object(
                        service, "has_pending_approvals", AsyncMock(return_value=True)
                    )
                    if refusal is SessionAwaitingApprovalsError
                    else patch(
                        "tracecat.agent.session.service.missing_backend_entitlement",
                        AsyncMock(return_value=Entitlement.AGENT_RUNTIME_PREVIEW),
                    )
                )
                with refusing:
                    retried = await service.control(session_id, first_req)
                    with pytest.raises(refusal):
                        await service.control(session_id, second_req)

    assert retried == first
    steer.assert_not_awaited()
    assert fake.agent_runs() == [f"agent/{first.run_id}"]
