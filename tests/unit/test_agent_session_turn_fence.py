"""Postgres-backed tests for atomic agent session turn fencing (PR 5 / ENG-2878).

Covers Layers 1 and 2 (fenced ``curr_run_id`` writes and ``turn_claim_run_id``):
every session claimer and clearer, concurrent claims leaving a single winner
whose claim cannot be cleared by a loser, same-run ambiguous-commit retries,
``clear_turn_pointers`` fencing, mixed-version idle recovery, and the
best-effort tail / error boundary of ``create_session_activity``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment

from tests.database import TEST_DB_CONFIG
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.backends.types import SessionTurnContext
from tracecat.agent.session.activities import (
    CreateSessionInput,
    FinalizeTurnInput,
    create_session_activity,
    finalize_turn_activity,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.subagents import ResolvedAgentsConfig, ResolvedAttachedSubagentRef
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.db.models import AgentSession, Workspace
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.temporal.errors import extract_error_classification

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@dataclass(frozen=True, slots=True)
class SeededFence:
    sessions: async_sessionmaker[AsyncSession]
    role: Role
    workspace_id: uuid.UUID
    session_id: uuid.UUID


@pytest.fixture
async def seeded(
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SeededFence]:
    workspace_id = uuid.uuid4()
    role = svc_role.model_copy(
        update={"workspace_id": workspace_id, "user_id": None}, deep=True
    )
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _with_session(*, role: Role) -> AsyncIterator[AgentSessionService]:
        async with sessions() as db:
            yield AgentSessionService(db, role=role)

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        _with_session,
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.publish_session_event",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.service.publish_session_event",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "tracecat.agent.backends.base.publish_session_event",
        AsyncMock(),
    )
    stream = MagicMock()
    stream.clear_buffer = AsyncMock()
    stream.done = AsyncMock()
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        AsyncMock(return_value=stream),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.service.AgentStream.new",
        AsyncMock(return_value=stream),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.is_channel_linked",
        AsyncMock(return_value=False),
    )

    try:
        async with sessions() as seed:
            seed.add(
                Workspace(
                    id=workspace_id,
                    name="Session fence test",
                    organization_id=role.organization_id,
                )
            )
            await seed.flush()
            agent_session = AgentSession(
                workspace_id=workspace_id,
                title="Fence test chat",
                entity_type=AgentSessionEntity.WORKFLOW.value,
                entity_id=workspace_id,
                backend_id="oss",
                harness_type="claude_code",
            )
            seed.add(agent_session)
            await seed.commit()
        yield SeededFence(
            sessions=sessions,
            role=role,
            workspace_id=workspace_id,
            session_id=agent_session.id,
        )
    finally:
        async with sessions() as cleanup:
            await cleanup.execute(
                sa.delete(Workspace).where(Workspace.id == workspace_id)
            )
            await cleanup.commit()
        await engine.dispose()


async def _fetch_session(
    seeded: SeededFence,
    session_id: uuid.UUID,
) -> AgentSession:
    async with seeded.sessions() as db:
        row = await db.scalar(
            sa.select(AgentSession).where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == seeded.workspace_id,
            )
        )
        assert row is not None
        return row


def _activity_env(
    workflow_run_id: str,
    *,
    workflow_id: str = "agent/test-workflow-id",
) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
    )
    return env


def _create_input(
    seeded: SeededFence,
    *,
    session_id: uuid.UUID | None = None,
    curr_run_id: uuid.UUID | None = None,
    require_existing: bool = False,
    trigger_chain: list[uuid.UUID] | None = None,
    source_wf_exec_id: str | None = None,
) -> CreateSessionInput:
    return CreateSessionInput(
        role=seeded.role,
        session_id=session_id or seeded.session_id,
        require_existing=require_existing,
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=seeded.workspace_id,
        curr_run_id=curr_run_id or uuid.uuid4(),
        trigger_chain=trigger_chain or [],
        source_wf_exec_id=source_wf_exec_id,
    )


async def test_create_session_fresh_claims_atomically_and_rejects_missing_when_required(
    seeded: SeededFence,
) -> None:
    """Fresh session inserts with curr_run_id and turn_claim_run_id atomically;
    require_existing=True on a missing row rejects without inserting."""
    missing_id = uuid.uuid4()
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env("wf-missing-required").run(
            create_session_activity,
            _create_input(seeded, session_id=missing_id, require_existing=True),
        )
    assert exc_info.value.non_retryable is True
    async with seeded.sessions() as db:
        assert (
            await db.scalar(
                sa.select(AgentSession).where(AgentSession.id == missing_id)
            )
            is None
        )

    new_session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"

    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(
            seeded,
            session_id=new_session_id,
            curr_run_id=run_id,
        ),
    )

    assert result.success is True
    row = await _fetch_session(seeded, new_session_id)
    assert row.curr_run_id == run_id
    assert row.turn_claim_run_id == wf_run_id
    assert row.last_error is None


async def test_create_session_pre_claim_upgrade_from_prepare_new_turn(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_new_turn sets curr_run_id with turn_claim_run_id=NULL;
    create_session_activity upgrades it atomically and retry adoption preserves it."""
    monkeypatch.setattr(
        "tracecat.agent.session.service.require_backend_entitlement",
        AsyncMock(),
    )
    caller_run_id = uuid.uuid4()
    agent_cfg = AgentConfig(
        model_name="claude-sonnet-4-5-20250929",
        model_provider="anthropic",
        instructions="Test",
    )

    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        prepared = await service.prepare_new_turn(
            seeded.session_id,
            "investigate",
            config=agent_cfg,
            caller_run_id=caller_run_id,
        )

    pre_claimed = await _fetch_session(seeded, seeded.session_id)
    assert pre_claimed.curr_run_id == prepared.run_id == caller_run_id
    assert pre_claimed.turn_claim_run_id is None

    # Now create_session_activity upgrades the pre-claim atomically.
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    chain = [uuid.uuid4()]
    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=caller_run_id,
            trigger_chain=chain,
            source_wf_exec_id="exec-123",
        ),
    )

    assert result.success is True
    upgraded = await _fetch_session(seeded, seeded.session_id)
    assert upgraded.curr_run_id == caller_run_id
    assert upgraded.turn_claim_run_id == wf_run_id
    assert upgraded.trigger_chain == chain
    assert upgraded.source_wf_exec_id == "exec-123"

    # A retry of prepare_new_turn adopting the same caller_run_id must preserve turn_claim_run_id.
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.prepare_new_turn(
            seeded.session_id,
            "investigate",
            config=agent_cfg,
            caller_run_id=caller_run_id,
        )
    after_adopt = await _fetch_session(seeded, seeded.session_id)
    assert after_adopt.curr_run_id == caller_run_id
    assert after_adopt.turn_claim_run_id == wf_run_id


async def test_backend_prepare_and_dispatch_clears_claim_and_reissue_preserves_it(
    seeded: SeededFence,
    temporal_start_client: tuple[Client, AsyncMock],
) -> None:
    """Direct dispatch leaves turn_claim_run_id=NULL for upgrade; reissue preserves it."""
    client, _rpc = temporal_start_client
    backend = DefaultBackend()
    run_id = uuid.uuid4()
    stream_id = uuid.uuid4()
    agent_cfg = AgentConfig(
        model_name="claude-sonnet-4-5-20250929",
        model_provider="anthropic",
        instructions="Test",
    )

    async with seeded.sessions() as db:
        session = await db.scalar(
            sa.select(AgentSession).where(AgentSession.id == seeded.session_id)
        )
        assert session is not None
        context = SessionTurnContext(
            db=db,
            session=session,
            role=seeded.role,
            config=agent_cfg,
            prompt="hello",
            run_id=run_id,
            stream_id=stream_id,
        )
        await backend._prepare_and_dispatch_turn(
            context,
            client,
            reissue=False,
        )

    after_dispatch = await _fetch_session(seeded, seeded.session_id)
    assert after_dispatch.curr_run_id == run_id
    assert after_dispatch.turn_claim_run_id is None

    # Simulate workflow upgrading the claim, then an HTTP retry re-issuing the start RPC.
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=run_id),
    )
    upgraded = await _fetch_session(seeded, seeded.session_id)
    assert upgraded.turn_claim_run_id == wf_run_id

    async with seeded.sessions() as db:
        session = await db.scalar(
            sa.select(AgentSession).where(AgentSession.id == seeded.session_id)
        )
        assert session is not None
        context = SessionTurnContext(
            db=db,
            session=session,
            role=seeded.role,
            config=agent_cfg,
            prompt="hello",
            run_id=run_id,
            stream_id=stream_id,
        )
        await backend._prepare_and_dispatch_turn(
            context,
            client,
            reissue=True,
        )

    after_reissue = await _fetch_session(seeded, seeded.session_id)
    assert after_reissue.curr_run_id == run_id
    assert after_reissue.turn_claim_run_id == wf_run_id


@pytest.mark.parametrize(
    "fresh", [False, True], ids=["existing-session", "fresh-insert"]
)
async def test_create_session_same_run_retry_returns_recorded_success(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fresh: bool,
) -> None:
    """Ambiguous-commit retry by the same workflow_run_id returns recorded success idempotently."""
    monkeypatch.setattr(
        "tracecat.agent.session.activities.is_channel_linked",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.push_updates",
        AsyncMock(),
    )
    session_id = uuid.uuid4() if fresh else seeded.session_id
    run_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    inp = _create_input(seeded, session_id=session_id, curr_run_id=run_id)

    first = await _activity_env(wf_run_id).run(create_session_activity, inp)
    assert first.success is True
    assert first.channel_linked is True

    # Retry with the same workflow_run_id after an ambiguous commit.
    second = await _activity_env(wf_run_id).run(create_session_activity, inp)
    assert second.success is True
    assert second.channel_linked is True

    row = await _fetch_session(seeded, session_id)
    assert row.turn_claim_run_id == wf_run_id
    assert row.curr_run_id == run_id


async def test_create_session_active_claim_blocks_competitor_without_clobbering(
    seeded: SeededFence,
) -> None:
    """A competing turn with a different curr_run_id (e.g., DSL turn while a chat
    turn holds the session) fails non-retryably as AGENT_SESSION_BUSY without
    clobbering the active claim."""
    winner_run = uuid.uuid4()
    winner_wf_run = f"wf-winner-{uuid.uuid4()}"
    winner_chain = [uuid.uuid4()]
    await _activity_env(winner_wf_run).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=winner_run,
            trigger_chain=winner_chain,
            source_wf_exec_id="exec-winner",
        ),
    )

    loser_run = uuid.uuid4()
    loser_wf_run = f"wf-loser-{uuid.uuid4()}"
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(loser_wf_run).run(
            create_session_activity,
            _create_input(
                seeded,
                curr_run_id=loser_run,
                trigger_chain=[uuid.uuid4()],
                source_wf_exec_id="exec-loser",
            ),
        )

    assert exc_info.value.non_retryable is True
    assert exc_info.value.message == "Agent session already has an active turn"
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_BUSY
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE

    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == winner_run
    assert row.turn_claim_run_id == winner_wf_run
    assert row.trigger_chain == winner_chain
    assert row.source_wf_exec_id == "exec-winner"


async def test_dsl_turn_takes_over_after_dead_run_and_late_finalizer_cannot_clear_it(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSL turns continuing a session reuse the same workflow-id curr_run_id token.
    When an earlier run dies without finalizing, the live successor (Temporal status
    RUNNING) takes over turn_claim_run_id cleanly, and a late finalizer from the dead
    run cannot clear the new claim."""
    dsl_token = seeded.session_id
    workflow_id = f"agent/{dsl_token}"
    dead_wf_run = f"wf-dsl-r1-{uuid.uuid4()}"
    next_wf_run = f"wf-dsl-r2-{uuid.uuid4()}"
    next_chain = [uuid.uuid4()]

    described_calls: list[tuple[str, str | None]] = []

    def _fake_handle(wf_id: str, *, run_id: str | None = None) -> MagicMock:
        described_calls.append((wf_id, run_id))
        handle = MagicMock()
        status = (
            WorkflowExecutionStatus.RUNNING
            if run_id == next_wf_run
            else WorkflowExecutionStatus.TERMINATED
        )
        handle.describe = AsyncMock(return_value=MagicMock(status=status))
        return handle

    fake_client = MagicMock()
    fake_client.get_workflow_handle = MagicMock(side_effect=_fake_handle)
    monkeypatch.setattr(
        "tracecat.agent.session.activities.get_temporal_client",
        AsyncMock(return_value=fake_client),
    )

    # Run 1 claims the session (fast path: zero Temporal RPCs) and dies without finalizing.
    first = await _activity_env(dead_wf_run, workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=dsl_token,
            require_existing=True,
            trigger_chain=[uuid.uuid4()],
            source_wf_exec_id="exec-dead-r1",
        ),
    )
    assert first.success is True
    assert described_calls == []
    after_r1 = await _fetch_session(seeded, seeded.session_id)
    assert after_r1.curr_run_id == dsl_token
    assert after_r1.turn_claim_run_id == dead_wf_run

    # Live successor r2 carries the same curr_run_id token, verifies RUNNING, and takes over.
    second = await _activity_env(next_wf_run, workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=dsl_token,
            require_existing=True,
            trigger_chain=next_chain,
            source_wf_exec_id="exec-live-r2",
        ),
    )
    assert second.success is True
    assert described_calls == [(workflow_id, next_wf_run)]
    after_r2 = await _fetch_session(seeded, seeded.session_id)
    assert after_r2.curr_run_id == dsl_token
    assert after_r2.turn_claim_run_id == next_wf_run
    assert after_r2.trigger_chain == next_chain
    assert after_r2.source_wf_exec_id == "exec-live-r2"

    # A late finalizer from the dead run cannot clear r2's claim.
    await _activity_env(dead_wf_run, workflow_id=workflow_id).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=dsl_token,
            emit_terminal_done=True,
        ),
    )
    still_owned = await _fetch_session(seeded, seeded.session_id)
    assert still_owned.curr_run_id == dsl_token
    assert still_owned.turn_claim_run_id == next_wf_run

    # r2's own finalizer releases the session cleanly.
    await _activity_env(next_wf_run, workflow_id=workflow_id).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=dsl_token,
            emit_terminal_done=True,
        ),
    )
    released = await _fetch_session(seeded, seeded.session_id)
    assert released.curr_run_id is None
    assert released.turn_claim_run_id is None


@pytest.mark.parametrize(
    "describe_outcome",
    [
        WorkflowExecutionStatus.TERMINATED,
        RPCError("not found", RPCStatusCode.NOT_FOUND, b""),
    ],
    ids=["terminated", "not-found"],
)
async def test_delayed_predecessor_claim_cannot_overwrite_live_successor_on_same_dsl_token(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    describe_outcome: WorkflowExecutionStatus | RPCError,
) -> None:
    """A stalled create_session_activity from a closed predecessor (r1) resuming
    after live successor (r2) has claimed the same DSL curr_run_id token must be
    rejected without overwriting r2's claim or provenance."""
    dsl_token = seeded.session_id
    workflow_id = f"agent/{dsl_token}"
    dead_wf_run = f"wf-dsl-r1-{uuid.uuid4()}"
    live_wf_run = f"wf-dsl-r2-{uuid.uuid4()}"
    live_chain = [uuid.uuid4()]

    # Live successor r2 claims the session first.
    claimed = await _activity_env(live_wf_run, workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=dsl_token,
            require_existing=True,
            trigger_chain=live_chain,
            source_wf_exec_id="exec-live-r2",
        ),
    )
    assert claimed.success is True

    # Stalled predecessor r1 resumes after r1 was terminated/closed.
    handle = MagicMock()
    if isinstance(describe_outcome, RPCError):
        handle.describe = AsyncMock(side_effect=describe_outcome)
    else:
        handle.describe = AsyncMock(return_value=MagicMock(status=describe_outcome))
    fake_client = MagicMock()
    fake_client.get_workflow_handle = MagicMock(return_value=handle)
    monkeypatch.setattr(
        "tracecat.agent.session.activities.get_temporal_client",
        AsyncMock(return_value=fake_client),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(dead_wf_run, workflow_id=workflow_id).run(
            create_session_activity,
            _create_input(
                seeded,
                curr_run_id=dsl_token,
                require_existing=True,
                trigger_chain=[uuid.uuid4()],
                source_wf_exec_id="exec-zombie-r1",
            ),
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_BUSY
    fake_client.get_workflow_handle.assert_called_once_with(
        workflow_id, run_id=dead_wf_run
    )

    # r2's claim and provenance stay intact, and r2 can finalize cleanly.
    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == dsl_token
    assert row.turn_claim_run_id == live_wf_run
    assert row.trigger_chain == live_chain
    assert row.source_wf_exec_id == "exec-live-r2"

    await _activity_env(live_wf_run, workflow_id=workflow_id).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=dsl_token,
            emit_terminal_done=True,
        ),
    )
    released = await _fetch_session(seeded, seeded.session_id)
    assert released.curr_run_id is None
    assert released.turn_claim_run_id is None


async def test_same_token_takeover_temporal_rpc_outage_raises_retryable_platform_error(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient Temporal RPC failure during same-token takeover verification
    surfaces as a retryable platform error instead of falsely rejecting as busy."""
    dsl_token = seeded.session_id
    workflow_id = f"agent/{dsl_token}"
    await _activity_env(f"wf-r1-{uuid.uuid4()}", workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=dsl_token, require_existing=True),
    )

    handle = MagicMock()
    handle.describe = AsyncMock(
        side_effect=RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b"")
    )
    fake_client = MagicMock()
    fake_client.get_workflow_handle = MagicMock(return_value=handle)
    monkeypatch.setattr(
        "tracecat.agent.session.activities.get_temporal_client",
        AsyncMock(return_value=fake_client),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(f"wf-r2-{uuid.uuid4()}", workflow_id=workflow_id).run(
            create_session_activity,
            _create_input(seeded, curr_run_id=dsl_token, require_existing=True),
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_INITIALIZATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


async def test_live_successor_retries_after_delayed_predecessor_wins_takeover_cas(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a delayed predecessor (r1) commits r0 -> r1 between live successor r2's
    holder read and takeover CAS, r2 re-reads r1, re-verifies RUNNING, and takes
    over r1 -> r2 instead of falsely failing with AGENT_SESSION_BUSY."""
    dsl_token = seeded.session_id
    workflow_id = f"agent/{dsl_token}"
    r0_wf_run = f"wf-dsl-r0-{uuid.uuid4()}"
    r1_wf_run = f"wf-dsl-r1-{uuid.uuid4()}"
    r2_wf_run = f"wf-dsl-r2-{uuid.uuid4()}"
    r2_chain = [uuid.uuid4()]

    # Session retains dead execution r0's claim.
    await _activity_env(r0_wf_run, workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=dsl_token, require_existing=True),
    )

    describe_count = 0

    async def _describe_r2() -> MagicMock:
        nonlocal describe_count
        describe_count += 1
        if describe_count == 1:
            # While r2 is verifying RUNNING after observing r0, delayed r1 commits r0 -> r1.
            async with seeded.sessions() as db:
                await db.execute(
                    sa.update(AgentSession)
                    .where(
                        AgentSession.id == seeded.session_id,
                        AgentSession.turn_claim_run_id == r0_wf_run,
                    )
                    .values(turn_claim_run_id=r1_wf_run)
                )
                await db.commit()
        return MagicMock(status=WorkflowExecutionStatus.RUNNING)

    handle = MagicMock()
    handle.describe = AsyncMock(side_effect=_describe_r2)
    fake_client = MagicMock()
    fake_client.get_workflow_handle = MagicMock(return_value=handle)
    monkeypatch.setattr(
        "tracecat.agent.session.activities.get_temporal_client",
        AsyncMock(return_value=fake_client),
    )

    result = await _activity_env(r2_wf_run, workflow_id=workflow_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=dsl_token,
            require_existing=True,
            trigger_chain=r2_chain,
            source_wf_exec_id="exec-r2",
        ),
    )

    assert result.success is True
    assert describe_count == 2
    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == dsl_token
    assert row.turn_claim_run_id == r2_wf_run
    assert row.trigger_chain == r2_chain
    assert row.source_wf_exec_id == "exec-r2"


async def test_concurrent_claims_leave_single_winner_and_loser_clear_cannot_clear_winner(
    seeded: SeededFence,
) -> None:
    """Two concurrent claims on the same session leave exactly one winner, and
    the loser's finalize/clear cannot clear the winner's claim."""
    run_a, run_b = uuid.uuid4(), uuid.uuid4()
    wf_a, wf_b = f"wf-concurrent-a-{uuid.uuid4()}", f"wf-concurrent-b-{uuid.uuid4()}"

    outcomes = await asyncio.gather(
        _activity_env(wf_a).run(
            create_session_activity,
            _create_input(seeded, curr_run_id=run_a),
        ),
        _activity_env(wf_b).run(
            create_session_activity,
            _create_input(seeded, curr_run_id=run_b),
        ),
        return_exceptions=True,
    )

    candidates = [(run_a, wf_a, outcomes[0]), (run_b, wf_b, outcomes[1])]
    winners = [c for c in candidates if not isinstance(c[2], BaseException)]
    losers = [c for c in candidates if isinstance(c[2], BaseException)]
    assert len(winners) == 1
    assert len(losers) == 1

    winner_run, winner_wf, winner_result = winners[0]
    loser_run, loser_wf, loser_exc = losers[0]
    assert not isinstance(winner_result, BaseException)
    assert winner_result.success is True
    assert isinstance(loser_exc, ApplicationError)
    assert loser_exc.non_retryable is True
    loser_classification = extract_error_classification(loser_exc)
    assert loser_classification is not None
    assert loser_classification.kind is RuntimeErrorKind.AGENT_SESSION_BUSY

    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == winner_run
    assert row.turn_claim_run_id == winner_wf

    # Loser's own finalize_turn_activity (different curr_run_id) cannot clear winner.
    await _activity_env(loser_wf).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=loser_run,
            emit_terminal_done=True,
        ),
    )
    # Even a clear carrying winner's curr_run_id under loser's workflow_run_id cannot clear winner.
    await _activity_env(loser_wf).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=winner_run,
            emit_terminal_done=True,
        ),
    )

    still_claimed = await _fetch_session(seeded, seeded.session_id)
    assert still_claimed.curr_run_id == winner_run
    assert still_claimed.turn_claim_run_id == winner_wf

    # Winner's finalize_turn_activity cleanly releases the session.
    await _activity_env(winner_wf).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=winner_run,
            emit_terminal_done=True,
        ),
    )
    released = await _fetch_session(seeded, seeded.session_id)
    assert released.curr_run_id is None
    assert released.turn_claim_run_id is None


_ALL_CLEARERS = (
    "clear_turn_pointers",
    "clear_active_turn",
    "prepare_new_turn_takeover",
    "release_terminal_turn",
    "release_reservation",
)


async def _invoke_clearer(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    clearer: str,
    *,
    run_id: uuid.UUID,
    stream_id: uuid.UUID,
    wf_run_id: str,
) -> None:
    """Invoke one of the five session clearers against ``seeded.session_id``."""
    agent_cfg = AgentConfig(
        model_name="claude-sonnet-4-5-20250929",
        model_provider="anthropic",
        instructions="Test",
    )
    if clearer == "clear_turn_pointers":
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.clear_turn_pointers(
                seeded.session_id, run_id, claim_run_id=wf_run_id
            )
    elif clearer == "clear_active_turn":
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.clear_active_turn(
                seeded.session_id, expected_stream_id=stream_id
            )
    elif clearer == "prepare_new_turn_takeover":
        monkeypatch.setattr(
            "tracecat.agent.session.service.require_backend_entitlement",
            AsyncMock(),
        )
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.prepare_new_turn(
                seeded.session_id,
                "next turn",
                config=agent_cfg,
                caller_run_id=uuid.uuid4(),
                holder_ended=AsyncMock(return_value=True),
            )
    elif clearer == "release_terminal_turn":
        backend = DefaultBackend()
        fake_handle = AsyncMock()
        fake_handle.describe = AsyncMock(
            return_value=MagicMock(status=WorkflowExecutionStatus.FAILED)
        )
        monkeypatch.setattr(backend, "handle", AsyncMock(return_value=fake_handle))
        async with seeded.sessions() as db:
            session = await db.scalar(
                sa.select(AgentSession).where(AgentSession.id == seeded.session_id)
            )
            assert session is not None
            ctx = SessionTurnContext(
                db=db,
                session=session,
                role=seeded.role,
                config=agent_cfg,
                prompt="next",
                run_id=uuid.uuid4(),
                stream_id=uuid.uuid4(),
            )
            assert await backend._release_terminal_turn(ctx, MagicMock()) is True
    elif clearer == "release_reservation":
        backend = DefaultBackend()
        async with seeded.sessions() as db:
            session = await db.scalar(
                sa.select(AgentSession).where(AgentSession.id == seeded.session_id)
            )
            assert session is not None
            ctx = SessionTurnContext(
                db=db,
                session=session,
                role=seeded.role,
                config=agent_cfg,
                prompt="next",
                run_id=run_id,
                stream_id=stream_id,
            )
            assert (
                await backend._release_reservation(db, ctx, seeded.session_id) is True
            )


@pytest.mark.parametrize("clearer", _ALL_CLEARERS)
async def test_every_clearer_nulls_turn_claim_run_id_and_blocks_reclaim_once_taken(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    clearer: str,
) -> None:
    """Every clearer nulls turn_claim_run_id; once another turn holds the session,
    a delayed retry of the cleared run fails non-retryably."""
    run_id = uuid.uuid4()
    stream_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"

    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(
                active_stream_id=stream_id,
                reserved_run_id=run_id,
                reserved_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        await db.commit()

    claim_input = _create_input(seeded, curr_run_id=run_id)
    await _activity_env(wf_run_id).run(create_session_activity, claim_input)
    claimed = await _fetch_session(seeded, seeded.session_id)
    assert claimed.turn_claim_run_id == wf_run_id

    await _invoke_clearer(
        seeded,
        monkeypatch,
        clearer,
        run_id=run_id,
        stream_id=stream_id,
        wf_run_id=wf_run_id,
    )

    after_clear = await _fetch_session(seeded, seeded.session_id)
    assert after_clear.turn_claim_run_id is None

    if clearer != "prepare_new_turn_takeover":
        assert after_clear.curr_run_id is None
        # Another turn claims the idle session.
        next_run_id = uuid.uuid4()
        next_wf_run_id = f"wf-next-{uuid.uuid4()}"
        await _activity_env(next_wf_run_id).run(
            create_session_activity,
            _create_input(seeded, curr_run_id=next_run_id),
        )

    # Delayed retry of the cleared run cannot reclaim the session.
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(wf_run_id).run(create_session_activity, claim_input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_BUSY


async def test_clear_turn_pointers_fences_on_turn_claim_run_id_when_set(
    seeded: SeededFence,
) -> None:
    """clear_turn_pointers refuses a mismatched claim_run_id when turn_claim_run_id is set,
    and still clears when turn_claim_run_id is NULL (pre-claim / legacy turn)."""
    run_id = uuid.uuid4()
    owner_wf_run = f"wf-owner-{uuid.uuid4()}"
    stale_wf_run = f"wf-stale-{uuid.uuid4()}"

    await _activity_env(owner_wf_run).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=run_id),
    )

    # Mismatched claim_run_id must NOT clear the owner's pointers.
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.clear_turn_pointers(
            seeded.session_id, run_id, claim_run_id=stale_wf_run
        )

    still_owned = await _fetch_session(seeded, seeded.session_id)
    assert still_owned.curr_run_id == run_id
    assert still_owned.turn_claim_run_id == owner_wf_run

    # Matching claim_run_id clears both curr_run_id and turn_claim_run_id.
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.clear_turn_pointers(
            seeded.session_id, run_id, claim_run_id=owner_wf_run
        )

    cleared = await _fetch_session(seeded, seeded.session_id)
    assert cleared.curr_run_id is None
    assert cleared.turn_claim_run_id is None

    # Pre-claim / legacy row (turn_claim_run_id IS NULL) still clears when curr_run_id matches.
    pre_run_id = uuid.uuid4()
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(curr_run_id=pre_run_id, turn_claim_run_id=None)
        )
        await db.commit()

    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.clear_turn_pointers(
            seeded.session_id, pre_run_id, claim_run_id=stale_wf_run
        )

    cleared_legacy = await _fetch_session(seeded, seeded.session_id)
    assert cleared_legacy.curr_run_id is None
    assert cleared_legacy.turn_claim_run_id is None


async def test_mixed_rollout_idle_row_with_stale_turn_claim_run_id_is_claimable(
    seeded: SeededFence,
) -> None:
    """During a rolling deploy, an older worker may clear curr_run_id without
    nulling turn_claim_run_id. The next turn still claims the idle row cleanly."""
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(curr_run_id=None, turn_claim_run_id="wf-older-worker")
        )
        await db.commit()

    run_id = uuid.uuid4()
    wf_run_id = f"wf-new-{uuid.uuid4()}"
    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=run_id),
    )

    assert result.success is True
    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == run_id
    assert row.turn_claim_run_id == wf_run_id


@pytest.mark.parametrize(
    "db_error",
    [
        OperationalError("UPDATE agent_session", {}, Exception("connection reset")),
        ProgrammingError("UPDATE agent_session", {}, Exception("column missing")),
    ],
    ids=["operational-error", "programming-error"],
)
async def test_create_session_db_failure_raises_retryable_platform_error(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    """Raw DB errors raise retryable AGENT_SESSION_INITIALIZATION_FAILED via activity_error_boundary."""
    failing_service = AsyncMock()
    failing_service.get_or_create_session.side_effect = db_error

    @asynccontextmanager
    async def _failing_with_session(*, role: Role) -> AsyncIterator[AsyncMock]:
        del role
        yield failing_service

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        _failing_with_session,
    )

    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env("wf-db-fail").run(
            create_session_activity,
            _create_input(seeded),
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_INITIALIZATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


async def test_create_session_is_channel_linked_stays_inside_retried_block(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception from is_channel_linked is caught by activity_error_boundary as retryable."""
    monkeypatch.setattr(
        "tracecat.agent.session.activities.is_channel_linked",
        AsyncMock(side_effect=RuntimeError("channel db blip")),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env("wf-link-fail").run(
            create_session_activity,
            _create_input(seeded),
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.kind is RuntimeErrorKind.AGENT_SESSION_INITIALIZATION_FAILED


async def test_create_session_best_effort_tail_logs_and_continues(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failures in auto-title, clear_buffer, RUN_STARTED, and push_updates do not fail the activity."""
    new_session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    wf_run_id = f"wf-tail-{uuid.uuid4()}"

    monkeypatch.setattr(
        "tracecat.agent.session.activities.is_channel_linked",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.complete_auto_title",
        AsyncMock(side_effect=RuntimeError("llm title failed")),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        AsyncMock(side_effect=RuntimeError("redis down")),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.publish_session_event",
        AsyncMock(side_effect=RuntimeError("pubsub down")),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.push_updates",
        AsyncMock(side_effect=RuntimeError("slack down")),
    )

    with patch.object(
        AgentSessionService,
        "prepare_auto_title",
        AsyncMock(return_value=MagicMock()),
    ):
        result = await _activity_env(wf_run_id).run(
            create_session_activity,
            CreateSessionInput(
                role=seeded.role,
                session_id=new_session_id,
                entity_type=AgentSessionEntity.CASE,
                entity_id=seeded.workspace_id,
                curr_run_id=run_id,
                initial_user_prompt="Investigate alert",
            ),
        )

    assert result.success is True
    assert result.channel_linked is True
    row = await _fetch_session(seeded, new_session_id)
    assert row.curr_run_id == run_id
    assert row.turn_claim_run_id == wf_run_id


async def test_stale_claim_does_not_commit_agents_binding_backfill(
    seeded: SeededFence,
) -> None:
    """A rejected claim while another run holds the session must not commit
    agents_binding backfill before the fence check."""
    holder_run_id = uuid.uuid4()
    holder_wf_run = "wf-holder"
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(
                curr_run_id=holder_run_id,
                turn_claim_run_id=holder_wf_run,
                agents_binding=None,
            )
        )
        await db.commit()

    stale_binding = ResolvedAgentsConfig(
        subagents=[
            ResolvedAttachedSubagentRef(
                preset="stale-analyst",
                preset_id=uuid.uuid4(),
                preset_version_id=uuid.uuid4(),
            )
        ]
    )
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env("wf-stale-binding").run(
            create_session_activity,
            CreateSessionInput(
                role=seeded.role,
                session_id=seeded.session_id,
                entity_type=AgentSessionEntity.WORKFLOW,
                entity_id=seeded.workspace_id,
                curr_run_id=uuid.uuid4(),
                agents_binding=stale_binding,
                enforce_session_agents_binding=True,
            ),
        )

    assert exc_info.value.non_retryable is True
    stale_classification = extract_error_classification(exc_info.value)
    assert stale_classification is not None
    assert stale_classification.kind is RuntimeErrorKind.AGENT_SESSION_BUSY
    after_stale = await _fetch_session(seeded, seeded.session_id)
    assert after_stale.agents_binding is None
    assert after_stale.curr_run_id == holder_run_id
    assert after_stale.turn_claim_run_id == holder_wf_run

    # Once the holder releases the session, the live claim commits agents_binding atomically.
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.clear_turn_pointers(
            seeded.session_id, holder_run_id, claim_run_id=holder_wf_run
        )

    live_binding = ResolvedAgentsConfig(
        subagents=[
            ResolvedAttachedSubagentRef(
                preset="live-analyst",
                preset_id=uuid.uuid4(),
                preset_version_id=uuid.uuid4(),
            )
        ]
    )
    result = await _activity_env("wf-live-binding").run(
        create_session_activity,
        CreateSessionInput(
            role=seeded.role,
            session_id=seeded.session_id,
            entity_type=AgentSessionEntity.WORKFLOW,
            entity_id=seeded.workspace_id,
            curr_run_id=uuid.uuid4(),
            agents_binding=live_binding,
            enforce_session_agents_binding=True,
        ),
    )
    assert result.success is True
    after_live = await _fetch_session(seeded, seeded.session_id)
    assert after_live.agents_binding == live_binding.model_dump(mode="json")
    assert after_live.turn_claim_run_id == "wf-live-binding"


async def test_create_session_integrity_error_raises_non_retryable_or_recovers_own_insert(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent INSERT IntegrityError (cross-workspace collision or deleted FK user)
    fails non-retryably, while a same-run overlapping INSERT race recovers idempotently."""
    other_workspace_id = uuid.uuid4()
    other_role = seeded.role.model_copy(
        update={"workspace_id": other_workspace_id}, deep=True
    )
    try:
        async with seeded.sessions() as db:
            db.add(
                Workspace(
                    id=other_workspace_id,
                    name="Other workspace",
                    organization_id=seeded.role.organization_id,
                )
            )
            await db.commit()

        # seeded.session_id already exists in seeded.workspace_id, so inserting
        # the same ID under other_workspace_id triggers a unique IntegrityError.
        with pytest.raises(ApplicationError) as exc_info:
            await _activity_env("wf-cross-ws-collision").run(
                create_session_activity,
                CreateSessionInput(
                    role=other_role,
                    session_id=seeded.session_id,
                    entity_type=AgentSessionEntity.WORKFLOW,
                    entity_id=other_workspace_id,
                    curr_run_id=uuid.uuid4(),
                ),
            )
        assert exc_info.value.non_retryable is True
        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE

        # Deleted user FK (created_by) also raises non-retryable IntegrityError.
        missing_user_role = seeded.role.model_copy(
            update={"user_id": uuid.uuid4()}, deep=True
        )
        with pytest.raises(ApplicationError) as fk_exc_info:
            await _activity_env("wf-deleted-user-fk").run(
                create_session_activity,
                CreateSessionInput(
                    role=missing_user_role,
                    session_id=uuid.uuid4(),
                    entity_type=AgentSessionEntity.WORKFLOW,
                    entity_id=seeded.workspace_id,
                    curr_run_id=uuid.uuid4(),
                ),
            )
        assert fk_exc_info.value.non_retryable is True
        fk_classification = extract_error_classification(fk_exc_info.value)
        assert fk_classification is not None
        assert fk_classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID

        # Overlapping same-run INSERT race: attempt 1 committed while attempt 2
        # already saw get_session() == None and hit PK IntegrityError -> recovers.
        race_session_id = uuid.uuid4()
        race_run_id = uuid.uuid4()
        race_wf_run_id = f"wf-insert-race-{uuid.uuid4()}"
        await _activity_env(race_wf_run_id).run(
            create_session_activity,
            _create_input(seeded, session_id=race_session_id, curr_run_id=race_run_id),
        )
        original_get_or_create = AgentSessionService.get_or_create_session

        async def _raise_pk_collision(
            self: AgentSessionService, *args: object, **kwargs: object
        ) -> tuple[AgentSession, bool]:
            del self, args, kwargs
            raise IntegrityError("INSERT INTO agent_session", {}, Exception("pk"))

        monkeypatch.setattr(
            AgentSessionService, "get_or_create_session", _raise_pk_collision
        )
        recovered = await _activity_env(race_wf_run_id).run(
            create_session_activity,
            _create_input(seeded, session_id=race_session_id, curr_run_id=race_run_id),
        )
        monkeypatch.setattr(
            AgentSessionService, "get_or_create_session", original_get_or_create
        )
        assert recovered.success is True
    finally:
        async with seeded.sessions() as cleanup:
            await cleanup.execute(
                sa.delete(Workspace).where(Workspace.id == other_workspace_id)
            )
            await cleanup.commit()
