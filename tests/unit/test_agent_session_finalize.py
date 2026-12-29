from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
)
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)
from tracecat_ee.agent.types import AgentWorkflowID
from tracecat_ee.agent.workflows.durable import (
    AgentWorkflowArgs,
    DurableAgentWorkflow,
    _CancelledBeforeDispatch,
)

from tracecat.agent.schemas import AgentOutput, RunAgentArgs
from tracecat.agent.session.activities import FinalizeTurnInput, FinalizeTurnResult
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.feed import SessionFeedEventType
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.config import REDIS_CHAT_TTL_SECONDS
from tracecat.redis.client import RedisClient


def _build_service(
    call_order: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AgentSessionService, SimpleNamespace, Role]:
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )

    async def scalar(_: object) -> uuid.UUID:
        call_order.append("update")
        return uuid.uuid4()

    async def commit() -> None:
        call_order.append("commit")

    async def publish(**kwargs: Any) -> None:
        assert kwargs["type"] == SessionFeedEventType.RUN_FINISHED
        call_order.append("publish")

    monkeypatch.setattr("tracecat.agent.session.service.publish_session_event", publish)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        commit=AsyncMock(side_effect=commit),
    )
    return AgentSessionService(cast(Any, session), role), session, role


@pytest.mark.anyio
async def test_finalize_turn_commits_pointers_before_emitting_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_order: list[str] = []
    service, _, role = _build_service(call_order, monkeypatch)
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    active_stream_id = uuid.uuid4()
    expected_session_id = session_id

    async def done() -> None:
        call_order.append("done")

    stream = SimpleNamespace(done=done)

    async def open_stream(
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        stream_id: uuid.UUID | None,
    ) -> SimpleNamespace:
        assert workspace_id == role.workspace_id
        assert session_id == expected_session_id
        assert stream_id == active_stream_id
        call_order.append("open_stream")
        return stream

    monkeypatch.setattr(
        "tracecat.agent.session.service.AgentStream.new",
        open_stream,
    )

    await service.finalize_turn(
        session_id,
        run_id,
        active_stream_id=active_stream_id,
    )

    assert call_order == ["update", "commit", "publish", "open_stream", "done"]


@pytest.mark.anyio
async def test_finalize_turn_propagates_stream_failure_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_order: list[str] = []
    service, session, _ = _build_service(call_order, monkeypatch)

    async def done() -> None:
        call_order.append("done")
        raise RuntimeError("redis unavailable")

    async def open_stream(**_: object) -> SimpleNamespace:
        call_order.append("open_stream")
        return SimpleNamespace(done=done)

    monkeypatch.setattr(
        "tracecat.agent.session.service.AgentStream.new",
        open_stream,
    )

    with pytest.raises(RuntimeError, match="redis unavailable"):
        await service.finalize_turn(
            uuid.uuid4(),
            uuid.uuid4(),
            active_stream_id=uuid.uuid4(),
        )

    session.commit.assert_awaited_once()
    assert call_order == ["update", "commit", "publish", "open_stream", "done"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("outcome", "expected_exception"),
    [
        ("completed", None),
        ("failed", ApplicationError),
        ("timed_out", ApplicationError),
        ("worker_lost", ApplicationError),
        ("cancelled", None),
    ],
)
async def test_durable_agent_workflow_end_states_cap_stream_ttl(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected_exception: type[Exception] | None,
) -> None:
    """Completed, failed, timed-out, worker-lost, and cancelled runs all cap stream TTL."""
    call_order: list[str] = []
    service, _, role = _build_service(call_order, monkeypatch)
    workspace_id = role.workspace_id
    assert workspace_id is not None
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    active_stream_id = uuid.uuid4()

    ttls: dict[str, int | None] = {}
    expire_calls: list[tuple[str, int, bool]] = []

    class _RawRedis:
        async def xadd(
            self, name: str, fields: dict[str, str], **_kwargs: object
        ) -> str:
            del fields
            ttls.setdefault(str(name), None)
            return "1-0"

        async def expire(self, name: str, time: int, *, lt: bool = False) -> int:
            key = str(name)
            expire_calls.append((key, time, lt))
            current = ttls.get(key)
            if lt and current is not None and time >= current:
                return 0
            ttls[key] = time
            return 1

    redis_client = object.__new__(RedisClient)
    redis_client._get_client = AsyncMock(return_value=_RawRedis())  # type: ignore[method-assign] -- test double avoids real Redis pool

    stream = AgentStream(
        client=redis_client,
        workspace_id=workspace_id,
        session_id=session_id,
        stream_id=active_stream_id,
    )
    await stream.append({"type": "text_delta", "text": "in-flight"})
    stream_key = str(stream._stream_key)
    assert ttls[stream_key] == REDIS_CHAT_TTL_SECONDS

    async def open_stream(
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        stream_id: uuid.UUID | None,
    ) -> AgentStream:
        return AgentStream(
            client=redis_client,
            workspace_id=workspace_id,
            session_id=session_id,
            stream_id=stream_id,
        )

    monkeypatch.setattr("tracecat.agent.session.service.AgentStream.new", open_stream)

    agent_config_ctor = cast(Any, AgentConfig)
    wf_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=session_id,
            active_stream_id=active_stream_id,
            user_prompt="hello",
            config=agent_config_ctor(
                model_name="gpt-4o-mini",
                model_provider="openai",
                actions=[],
            ),
        ),
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        entity_id=uuid.uuid4(),
    )
    wf = DurableAgentWorkflow(wf_args)

    async def fake_execute_activity(activity_fn: Any, arg: Any, **_: Any) -> Any:
        if isinstance(arg, FinalizeTurnInput):
            assert arg.emit_terminal_done is True
            assert arg.active_stream_id == active_stream_id
            await service.finalize_turn(
                arg.session_id,
                arg.run_id,
                active_stream_id=arg.active_stream_id,
            )
            return FinalizeTurnResult(terminal_done_emitted=True)
        return None

    async def fake_run_executor(*_args: Any, **_kwargs: Any) -> AgentOutput:
        if outcome == "completed":
            return AgentOutput(
                output="done",
                message_history=None,
                duration=1.0,
                session_id=session_id,
            )
        if outcome == "failed":
            raise ApplicationError("runtime failed", type="AgentRuntimeExecutionError")
        if outcome == "timed_out":
            raise ActivityError(
                "activity timed out",
                scheduled_event_id=1,
                started_event_id=2,
                identity="worker-1",
                activity_type="run_agent_activity",
                activity_id="act-1",
                retry_state=None,
            ) from TemporalTimeoutError(
                "start to close timeout", type=None, last_heartbeat_details=()
            )
        if outcome == "worker_lost":
            raise ActivityError(
                "worker heartbeat timeout",
                scheduled_event_id=1,
                started_event_id=2,
                identity="dead-worker",
                activity_type="run_agent_activity",
                activity_id="act-2",
                retry_state=None,
            ) from TemporalTimeoutError(
                "heartbeat timeout", type=None, last_heartbeat_details=()
            )
        raise _CancelledBeforeDispatch()

    wf_info = SimpleNamespace(
        workflow_id=str(AgentWorkflowID(session_id=run_id)),
        start_time=datetime.now(UTC),
        parent=None,
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            return_value=True,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=wf_info,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime.now(UTC),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch.object(wf, "_upsert_tracecat_search_attributes"),
        patch.object(
            wf,
            "_prepare_agent_run",
            AsyncMock(return_value=(wf_args.agent_args.config, SimpleNamespace())),
        ),
        patch.object(
            wf,
            "_run_with_agent_executor",
            AsyncMock(side_effect=fake_run_executor),
        ),
        patch.object(wf, "_finalize_session_error", AsyncMock()),
        patch.object(wf, "_emit_session_cancelled", AsyncMock()),
        patch.object(
            wf,
            "_load_terminal_message_history",
            AsyncMock(return_value=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(side_effect=fake_execute_activity),
        ),
    ):
        if expected_exception is not None:
            with pytest.raises(expected_exception):
                await wf.run(wf_args)
        else:
            await wf.run(wf_args)

    assert ttls[stream_key] == AgentStream.FINISHED_STREAM_TTL_SECONDS
    assert expire_calls[-1] == (
        stream_key,
        AgentStream.FINISHED_STREAM_TTL_SECONDS,
        True,
    )
