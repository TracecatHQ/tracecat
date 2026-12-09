"""Postgres-backed tests for atomic agent session turn fencing (PR 5 / ENG-2878).

Covers every session claimer, clearer, atomic claim outcome, ``clear_turn_pointers``
fencing, ``load_session_metadata`` generation reporting, and the best-effort tail /
error boundary of ``create_session_activity``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from tests.database import TEST_DB_CONFIG
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.backends.types import SessionTurnContext
from tracecat.agent.session.activities import (
    CreateSessionInput,
    FinalizeTurnInput,
    create_session_activity,
    finalize_turn_activity,
    load_session_metadata,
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
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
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


def _activity_env(workflow_run_id: str) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_run_id=workflow_run_id)
    return env


def _create_input(
    seeded: SeededFence,
    *,
    session_id: uuid.UUID | None = None,
    curr_run_id: uuid.UUID | None = None,
    expected_turn_generation: int | None = 0,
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
        expected_turn_generation=expected_turn_generation,
        trigger_chain=trigger_chain or [],
        source_wf_exec_id=source_wf_exec_id,
    )


async def test_load_session_metadata_reports_zero_for_missing_and_stored_generation(
    seeded: SeededFence,
) -> None:
    """Missing rows report turn_generation=0; existing rows report their stored counter."""
    missing_id = uuid.uuid4()
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        missing = await load_session_metadata(service, missing_id)
        assert missing.found is False
        assert missing.turn_generation == 0

        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(turn_generation=7)
        )
        await db.commit()

        found = await load_session_metadata(service, seeded.session_id)
        assert found.found is True
        assert found.turn_generation == 7


async def test_create_session_fresh_zero_claims_and_bumps_generation(
    seeded: SeededFence,
) -> None:
    """Fresh session (expected_turn_generation=0) creates, bumps 0->1, and sets turn_claim_run_id."""
    new_session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"

    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(
            seeded,
            session_id=new_session_id,
            curr_run_id=run_id,
            expected_turn_generation=0,
        ),
    )

    assert result.success is True
    assert result.claim_run_id == wf_run_id
    row = await _fetch_session(seeded, new_session_id)
    assert row.curr_run_id == run_id
    assert row.turn_generation == 1
    assert row.turn_claim_run_id == wf_run_id
    assert row.last_error is None


async def test_create_session_pre_claim_upgrade_from_prepare_new_turn(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_new_turn bumps generation (turn_claim_run_id=NULL); create_session_activity upgrades it."""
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
    assert pre_claimed.turn_generation == 1
    assert pre_claimed.turn_claim_run_id is None

    # A retry of prepare_new_turn adopting the same caller_run_id must NOT bump again.
    async with seeded.sessions() as db:
        service = AgentSessionService(db, role=seeded.role)
        await service.prepare_new_turn(
            seeded.session_id,
            "investigate",
            config=agent_cfg,
            caller_run_id=caller_run_id,
        )
    still_pre_claimed = await _fetch_session(seeded, seeded.session_id)
    assert still_pre_claimed.turn_generation == 1
    assert still_pre_claimed.turn_claim_run_id is None

    # Now create_session_activity upgrades the pre-claim atomically.
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    chain = [uuid.uuid4()]
    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=caller_run_id,
            expected_turn_generation=1,
            trigger_chain=chain,
            source_wf_exec_id="exec-123",
        ),
    )

    assert result.success is True
    upgraded = await _fetch_session(seeded, seeded.session_id)
    assert upgraded.curr_run_id == caller_run_id
    assert upgraded.turn_generation == 2
    assert upgraded.turn_claim_run_id == wf_run_id
    assert upgraded.trigger_chain == chain
    assert upgraded.source_wf_exec_id == "exec-123"


async def test_backend_prepare_and_dispatch_bumps_generation_and_reissue_preserves_it(
    seeded: SeededFence,
    temporal_start_client: tuple[Client, AsyncMock],
) -> None:
    """Direct dispatch bumps turn_generation (leaving turn_claim_run_id=NULL); reissue does not."""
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
    assert after_dispatch.turn_generation == 1
    assert after_dispatch.turn_claim_run_id is None

    # Simulate workflow upgrading the claim, then an HTTP retry re-issuing the start RPC.
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=run_id, expected_turn_generation=1),
    )
    upgraded = await _fetch_session(seeded, seeded.session_id)
    assert upgraded.turn_generation == 2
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
    assert after_reissue.turn_generation == 2
    assert after_reissue.turn_claim_run_id == wf_run_id


async def test_create_session_same_run_retry_returns_recorded_success(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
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
    run_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"
    inp = _create_input(seeded, curr_run_id=run_id, expected_turn_generation=0)

    first = await _activity_env(wf_run_id).run(create_session_activity, inp)
    assert first.success is True
    assert first.channel_linked is True

    # Retry with the same frozen expected_turn_generation=0 and same workflow_run_id.
    second = await _activity_env(wf_run_id).run(create_session_activity, inp)
    assert second.success is True
    assert second.channel_linked is True

    row = await _fetch_session(seeded, seeded.session_id)
    assert row.turn_generation == 1
    assert row.turn_claim_run_id == wf_run_id
    assert row.curr_run_id == run_id


async def test_create_session_stale_generation_raises_non_retryable_without_clobbering(
    seeded: SeededFence,
) -> None:
    """A stale turn fails non-retryably and does not overwrite the newer turn's claim or chain."""
    winner_run = uuid.uuid4()
    winner_wf_run = f"wf-winner-{uuid.uuid4()}"
    winner_chain = [uuid.uuid4()]
    await _activity_env(winner_wf_run).run(
        create_session_activity,
        _create_input(
            seeded,
            curr_run_id=winner_run,
            expected_turn_generation=0,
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
                expected_turn_generation=0,
                trigger_chain=[uuid.uuid4()],
                source_wf_exec_id="exec-loser",
            ),
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE

    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == winner_run
    assert row.turn_generation == 1
    assert row.turn_claim_run_id == winner_wf_run
    assert row.trigger_chain == winner_chain
    assert row.source_wf_exec_id == "exec-winner"


@pytest.mark.parametrize(
    "clearer",
    [
        "clear_turn_pointers",
        "clear_active_turn",
        "prepare_new_turn_takeover",
        "release_terminal_turn",
        "release_reservation",
    ],
)
async def test_post_clear_retry_raises_non_retryable_for_every_clearer(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    clearer: str,
) -> None:
    """Every clearer nulls turn_claim_run_id so a delayed retry of the cleared run cannot reclaim."""
    run_id = uuid.uuid4()
    stream_id = uuid.uuid4()
    wf_run_id = f"wf-run-{uuid.uuid4()}"

    # Claim the session and stamp active_stream_id / reserved_run_id as direct dispatch would.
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

    claim_input = _create_input(
        seeded,
        curr_run_id=run_id,
        expected_turn_generation=0,
    )
    await _activity_env(wf_run_id).run(create_session_activity, claim_input)
    claimed = await _fetch_session(seeded, seeded.session_id)
    assert claimed.turn_generation == 1
    assert claimed.turn_claim_run_id == wf_run_id

    # Execute the clearer under test.
    if clearer == "clear_turn_pointers":
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.clear_turn_pointers(
                seeded.session_id,
                run_id,
                claim_run_id=wf_run_id,
            )
    elif clearer == "clear_active_turn":
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.clear_active_turn(
                seeded.session_id,
                expected_stream_id=stream_id,
            )
    elif clearer == "prepare_new_turn_takeover":
        monkeypatch.setattr(
            "tracecat.agent.session.service.require_backend_entitlement",
            AsyncMock(),
        )
        new_caller_run_id = uuid.uuid4()
        agent_cfg = AgentConfig(
            model_name="claude-sonnet-4-5-20250929",
            model_provider="anthropic",
            instructions="Test",
        )
        async with seeded.sessions() as db:
            service = AgentSessionService(db, role=seeded.role)
            await service.prepare_new_turn(
                seeded.session_id,
                "next turn",
                config=agent_cfg,
                caller_run_id=new_caller_run_id,
                holder_ended=AsyncMock(return_value=True),
            )
    elif clearer == "release_terminal_turn":
        backend = DefaultBackend()
        fake_handle = AsyncMock()
        fake_handle.describe = AsyncMock(
            return_value=MagicMock(status=WorkflowExecutionStatus.FAILED)
        )
        fake_client = MagicMock()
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
                config=AgentConfig(
                    model_name="claude-sonnet-4-5-20250929",
                    model_provider="anthropic",
                    instructions="Test",
                ),
                prompt="next",
                run_id=uuid.uuid4(),
                stream_id=uuid.uuid4(),
            )
            released = await backend._release_terminal_turn(ctx, fake_client)
            assert released is True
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
                config=AgentConfig(
                    model_name="claude-sonnet-4-5-20250929",
                    model_provider="anthropic",
                    instructions="Test",
                ),
                prompt="next",
                run_id=run_id,
                stream_id=stream_id,
            )
            released = await backend._release_reservation(db, ctx, seeded.session_id)
            assert released is True

    after_clear = await _fetch_session(seeded, seeded.session_id)
    assert after_clear.turn_claim_run_id is None
    assert after_clear.turn_generation >= 1

    # Delayed retry of the cleared workflow run MUST fail non-retryably.
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(wf_run_id).run(create_session_activity, claim_input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID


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
        _create_input(seeded, curr_run_id=run_id, expected_turn_generation=0),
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


async def test_create_session_legacy_none_generation_keeps_unconditional_write(
    seeded: SeededFence,
) -> None:
    """Pre-patch replay (expected_turn_generation=None) preserves the legacy write path."""
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(turn_generation=5, turn_claim_run_id="older-run")
        )
        await db.commit()

    run_id = uuid.uuid4()
    result = await create_session_activity(
        _create_input(
            seeded,
            curr_run_id=run_id,
            expected_turn_generation=None,
        )
    )

    assert result.success is True
    row = await _fetch_session(seeded, seeded.session_id)
    assert row.curr_run_id == run_id
    assert row.turn_generation == 6
    assert row.turn_claim_run_id is None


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
            _create_input(seeded, expected_turn_generation=0),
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
            _create_input(seeded, expected_turn_generation=0),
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
                expected_turn_generation=0,
                initial_user_prompt="Investigate alert",
            ),
        )

    assert result.success is True
    assert result.channel_linked is True
    row = await _fetch_session(seeded, new_session_id)
    assert row.turn_generation == 1
    assert row.turn_claim_run_id == wf_run_id


@pytest.mark.parametrize(
    "clearer",
    [
        "clear_turn_pointers",
        "clear_active_turn",
        "prepare_new_turn_takeover",
        "release_terminal_turn",
        "release_reservation",
    ],
)
async def test_pre_claim_cleared_before_create_blocks_timed_out_resurrection(
    seeded: SeededFence,
    monkeypatch: pytest.MonkeyPatch,
    clearer: str,
) -> None:
    """Cleanup after a pre-claim (before create_session_activity runs its UPDATE)
    advances turn_generation so a timed-out attempt cannot resurrect the ended run."""
    run_id = uuid.uuid4()
    stream_id = uuid.uuid4()
    wf_run_id = f"wf-zombie-{uuid.uuid4()}"

    # Simulate pre-workflow reservation (generation=1, turn_claim_run_id=NULL)
    # and prep freezing expected_turn_generation=1.
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(
                curr_run_id=run_id,
                active_stream_id=stream_id,
                reserved_run_id=run_id,
                reserved_at=datetime.now(UTC) - timedelta(minutes=5),
                turn_generation=1,
                turn_claim_run_id=None,
            )
        )
        await db.commit()

    # Cleanup runs BEFORE the timed-out create_session_activity executes its UPDATE.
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
                config=AgentConfig(
                    model_name="claude-sonnet-4-5-20250929",
                    model_provider="anthropic",
                    instructions="Test",
                ),
                caller_run_id=uuid.uuid4(),
                holder_ended=AsyncMock(return_value=True),
            )
    elif clearer == "release_terminal_turn":
        backend = DefaultBackend()
        fake_handle = AsyncMock()
        fake_handle.describe = AsyncMock(
            return_value=MagicMock(status=WorkflowExecutionStatus.TIMED_OUT)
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
                config=AgentConfig(
                    model_name="claude-sonnet-4-5-20250929",
                    model_provider="anthropic",
                    instructions="Test",
                ),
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
                config=AgentConfig(
                    model_name="claude-sonnet-4-5-20250929",
                    model_provider="anthropic",
                    instructions="Test",
                ),
                prompt="next",
                run_id=run_id,
                stream_id=stream_id,
            )
            assert (
                await backend._release_reservation(db, ctx, seeded.session_id) is True
            )

    after_clear = await _fetch_session(seeded, seeded.session_id)
    assert after_clear.turn_generation == 2
    assert after_clear.turn_claim_run_id is None
    if clearer != "prepare_new_turn_takeover":
        assert after_clear.curr_run_id is None

    # The timed-out create_session_activity wakes up with frozen generation=1.
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env(wf_run_id).run(
            create_session_activity,
            _create_input(seeded, curr_run_id=run_id, expected_turn_generation=1),
        )

    assert exc_info.value.non_retryable is True
    after_zombie = await _fetch_session(seeded, seeded.session_id)
    assert after_zombie.turn_generation == 2
    assert after_zombie.turn_claim_run_id is None
    if clearer != "prepare_new_turn_takeover":
        assert after_zombie.curr_run_id is None


async def test_stale_claim_does_not_commit_agents_binding_backfill(
    seeded: SeededFence,
) -> None:
    """A rejected stale claim must not commit agents_binding backfill before the fence check."""
    # Advance the session to generation 2 with NULL agents_binding and no SDK history.
    async with seeded.sessions() as db:
        await db.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == seeded.session_id)
            .values(turn_generation=2, agents_binding=None)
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
                expected_turn_generation=1,
                agents_binding=stale_binding,
                enforce_session_agents_binding=True,
            ),
        )

    assert exc_info.value.non_retryable is True
    after_stale = await _fetch_session(seeded, seeded.session_id)
    assert after_stale.agents_binding is None
    assert after_stale.turn_generation == 2

    # Valid claim at generation 2 atomically backfills agents_binding together with the claim.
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
            expected_turn_generation=2,
            agents_binding=live_binding,
            enforce_session_agents_binding=True,
        ),
    )
    assert result.success is True
    after_live = await _fetch_session(seeded, seeded.session_id)
    assert after_live.agents_binding == live_binding.model_dump(mode="json")
    assert after_live.turn_generation == 3
    assert after_live.turn_claim_run_id == "wf-live-binding"


async def test_reset_workflow_finalizer_releases_session_using_recorded_claim_run_id(
    seeded: SeededFence,
) -> None:
    """After a Temporal reset past create_session_activity, the reset execution (run B)
    passes the recorded claim_run_id (run A) to finalize_turn_activity and cleanly
    releases the session."""
    run_id = uuid.uuid4()
    original_wf_run = f"wf-orig-{uuid.uuid4()}"
    reset_wf_run = f"wf-reset-{uuid.uuid4()}"

    created = await _activity_env(original_wf_run).run(
        create_session_activity,
        _create_input(seeded, curr_run_id=run_id, expected_turn_generation=0),
    )
    assert created.success is True
    assert created.claim_run_id == original_wf_run

    # Simulate reset execution B running finalize_turn_activity with B's activity
    # workflow_run_id while supplying the replayed claim_run_id from execution A.
    finalized = await _activity_env(reset_wf_run).run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=seeded.role,
            session_id=seeded.session_id,
            run_id=run_id,
            emit_terminal_done=False,
            claim_run_id=created.claim_run_id,
        ),
    )
    assert finalized is None

    released = await _fetch_session(seeded, seeded.session_id)
    assert released.curr_run_id is None
    assert released.turn_claim_run_id is None
    assert released.turn_generation == 2


async def test_fresh_session_insert_claims_atomically_and_missing_nonzero_generation_rejects(
    seeded: SeededFence,
) -> None:
    """Fresh session creation commits curr_run_id, turn_generation=1, and
    turn_claim_run_id in one INSERT (no split-commit window), and a non-zero
    expected_turn_generation for a missing session rejects without inserting."""
    missing_id = uuid.uuid4()
    with pytest.raises(ApplicationError) as exc_info:
        await _activity_env("wf-missing-nonzero").run(
            create_session_activity,
            _create_input(
                seeded,
                session_id=missing_id,
                expected_turn_generation=2,
            ),
        )
    assert exc_info.value.non_retryable is True
    async with seeded.sessions() as db:
        orphan = await db.scalar(
            sa.select(AgentSession).where(AgentSession.id == missing_id)
        )
        assert orphan is None

    # Fresh session creation commits claimed state in a single INSERT so
    # finalize_turn can immediately release it without a split-commit gap.
    fresh_id = uuid.uuid4()
    run_id = uuid.uuid4()
    wf_run_id = f"wf-fresh-atomic-{uuid.uuid4()}"
    result = await _activity_env(wf_run_id).run(
        create_session_activity,
        _create_input(
            seeded,
            session_id=fresh_id,
            curr_run_id=run_id,
            expected_turn_generation=0,
        ),
    )
    assert result.success is True
    assert result.claim_run_id == wf_run_id
    row = await _fetch_session(seeded, fresh_id)
    assert row.curr_run_id == run_id
    assert row.turn_generation == 1
    assert row.turn_claim_run_id == wf_run_id
