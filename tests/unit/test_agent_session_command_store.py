"""Postgres-backed tests for ``PgSessionCommandStore``.

Every store call commits its own transaction, so these tests use their own
committed fixtures instead of the savepoint-scoped ``session`` fixture.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from pydantic import JsonValue
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.conftest import TEST_ORG_ID
from tests.database import TEST_DB_CONFIG
from tracecat.agent.control.enums import CommandState, CommandType
from tracecat.agent.control.payloads import (
    AbortPayload,
    CommandPayload,
    DecidePayload,
    SteerPayload,
    SubmitPayload,
)
from tracecat.agent.control.store import (
    PgSessionCommandStore,
    command_channel,
    payload_hash,
)
from tracecat.agent.control.types import (
    RootSessionNotFoundError,
    SessionCommand,
    SessionCommandConflictError,
    SessionCommandTypeMismatchError,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.db.models import AgentSession, Workspace

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def store(factory: async_sessionmaker[AsyncSession]) -> PgSessionCommandStore:
    return PgSessionCommandStore(factory)


@pytest.fixture
async def root(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AgentSession]:
    """A committed root session in its own workspace, deleted afterwards."""
    workspace = Workspace(
        id=uuid.uuid4(), name="command-store-test", organization_id=TEST_ORG_ID
    )
    agent_session = AgentSession(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        title="Test",
        entity_type=AgentSessionEntity.WORKSPACE_CHAT.value,
        entity_id=workspace.id,
    )
    async with factory() as session:
        session.add(workspace)
        await session.flush()
        session.add(agent_session)
        await session.commit()
    try:
        yield agent_session
    finally:
        async with factory() as session:
            # Cascades to the session and its commands.
            await session.execute(delete(Workspace).where(Workspace.id == workspace.id))
            await session.commit()


def _approve(override_args: dict[str, JsonValue]) -> DecidePayload:
    return DecidePayload(action="approve", override_args=override_args)


def _command(
    root: AgentSession,
    request_id: str,
    payload: CommandPayload | None = None,
    *,
    type: CommandType | None = None,
    state: CommandState = CommandState.ACCEPTED,
    generation: uuid.UUID | None = None,
) -> SessionCommand:
    assert state in (CommandState.QUEUED, CommandState.ACCEPTED)
    payload = payload if payload is not None else SteerPayload(text=request_id)
    return SessionCommand(
        root_session_id=root.id,
        session_id=root.id,
        request_id=request_id,
        type=type if type is not None else payload.type,
        payload=payload,
        state=state,
        turn_id=None if state == CommandState.QUEUED else uuid.uuid4(),
        generation=generation,
    )


async def test_seq_is_scoped_per_root(
    store: PgSessionCommandStore,
    root: AgentSession,
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Each root counts its own seq from 1."""
    other = AgentSession(
        id=uuid.uuid4(),
        workspace_id=root.workspace_id,
        title="Other",
        entity_type=AgentSessionEntity.WORKSPACE_CHAT.value,
        entity_id=root.workspace_id,
    )
    async with factory() as session:
        session.add(other)
        await session.commit()

    first = await store.admit(_command(root, "same-request"))
    second = await store.admit(_command(other, "same-request"))

    assert (first.row.seq, second.row.seq) == (1, 1)
    assert first.row.id != second.row.id


async def test_concurrent_first_admits_of_one_request_create_one_row(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    """Racing first admits of one request ID: exactly one creates the row."""
    admissions = await asyncio.gather(
        *(store.admit(_command(root, "req", SteerPayload(text="hi"))) for _ in range(8))
    )

    assert sum(not admission.existing for admission in admissions) == 1
    assert {admission.row.id for admission in admissions} == {admissions[0].row.id}


@pytest.mark.parametrize("change", ["payload", "type", "session"])
async def test_readmit_of_another_command_conflicts(
    store: PgSessionCommandStore, root: AgentSession, change: str
) -> None:
    """A request ID reused for a different command is refused, not overwritten."""
    first = await store.admit(_command(root, "req", SteerPayload(text="hi")))
    retry = _command(root, "req", SteerPayload(text="hi"))
    match change:
        case "payload":
            retry = _command(root, "req", SteerPayload(text="bye"))
        case "type":
            retry = _command(root, "req", SubmitPayload(input="hi"))
        case _:
            retry = replace(retry, session_id=uuid.uuid4())

    with pytest.raises(SessionCommandConflictError):
        await store.admit(retry)

    (row,) = await store.pending(root.id)
    assert row == first.row


async def test_admit_refuses_a_type_that_disagrees_with_the_payload(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    with pytest.raises(SessionCommandTypeMismatchError):
        await store.admit(
            _command(root, "req", SteerPayload(text="hi"), type=CommandType.SUBMIT)
        )

    assert await store.get(root.id, "req") is None


async def test_admit_for_a_missing_root_raises(store: PgSessionCommandStore) -> None:
    missing = AgentSession(id=uuid.uuid4())

    with pytest.raises(RootSessionNotFoundError):
        await store.admit(_command(missing, "req"))


async def test_accepting_a_queued_command_binds_it_to_its_turn_once(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    """A queued follow-up joins the turn that takes it and never moves to another."""
    turn, generation = uuid.uuid4(), uuid.uuid4()
    await store.admit(_command(root, "follow-up", state=CommandState.QUEUED))

    accepted = await store.mark(
        root.id, "follow-up", CommandState.ACCEPTED, turn_id=turn, generation=generation
    )
    rebound = await store.mark(
        root.id,
        "follow-up",
        CommandState.APPLIED,
        turn_id=uuid.uuid4(),
        generation=uuid.uuid4(),
    )

    assert accepted is not None
    assert (accepted.turn_id, accepted.generation) == (turn, generation)
    assert rebound is not None and rebound.state == CommandState.APPLIED
    assert (rebound.turn_id, rebound.generation) == (turn, generation)
    rows = await store.rows(root.id, generation=generation)
    assert [row.request_id for row in rows] == ["follow-up"]


async def test_mark_of_a_missing_command_returns_none(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    assert await store.mark(root.id, "missing", CommandState.APPLIED) is None


async def test_pending_lists_only_active_commands_in_seq_order(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    states = [
        CommandState.QUEUED,
        CommandState.ACCEPTED,
        CommandState.APPLIED,
        CommandState.REJECTED,
        CommandState.WITHDRAWN,
        CommandState.SETTLED,
    ]
    for state in states:
        initial = (
            CommandState.QUEUED
            if state == CommandState.QUEUED
            else CommandState.ACCEPTED
        )
        await store.admit(_command(root, state.value, state=initial))
        await store.mark(root.id, state.value, state)

    pending = await store.pending(root.id)

    assert [row.request_id for row in pending] == ["queued", "accepted", "applied"]
    assert [row.seq for row in pending] == [1, 2, 3]


async def test_rows_lists_one_generation_in_every_state_in_seq_order(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    turn, other = uuid.uuid4(), uuid.uuid4()
    await store.admit(
        _command(root, "submit", SubmitPayload(input="go"), generation=turn)
    )
    await store.admit(_command(root, "other", generation=other))
    await store.admit(_command(root, "steer", generation=turn))
    await store.admit(_command(root, "abort", AbortPayload(), generation=turn))
    await store.admit(_command(root, "queued", state=CommandState.QUEUED))
    await store.mark(root.id, "submit", CommandState.SETTLED, {"done": True})
    await store.mark(root.id, "steer", CommandState.REJECTED)

    rows = await store.rows(root.id, generation=turn)

    assert [(row.request_id, row.state) for row in rows] == [
        ("submit", CommandState.SETTLED),
        ("steer", CommandState.REJECTED),
        ("abort", CommandState.ACCEPTED),
    ]
    assert rows[0].receipt == {"done": True}


async def test_retain_deletes_expired_terminal_rows_but_keeps_the_newest(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    """Retention never deletes the newest row, so seq keeps counting up."""
    for request_id in ("old-1", "old-2", "old-3", "active"):
        await store.admit(_command(root, request_id))
    for request_id in ("old-1", "old-2"):
        await store.mark(root.id, request_id, CommandState.SETTLED)
    await store.mark(root.id, "old-3", CommandState.REJECTED)
    await store.mark(root.id, "active", CommandState.SETTLED)

    # Nothing is old enough yet.
    assert await store.retain(root.id) == 0

    later = datetime.now(UTC) + timedelta(hours=25)
    assert await store.retain(root.id, now=later) == 3

    survivor = await store.mark(root.id, "active", CommandState.SETTLED)
    assert survivor is not None and survivor.seq == 4
    assert await store.mark(root.id, "old-1", CommandState.SETTLED) is None
    readmitted = await store.admit(_command(root, "next"))
    assert readmitted.row.seq == 5


async def test_retain_keeps_active_rows(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    await store.admit(_command(root, "queued", state=CommandState.QUEUED))
    await store.admit(_command(root, "newest"))

    later = datetime.now(UTC) + timedelta(hours=25)

    assert await store.retain(root.id, now=later) == 0
    assert [row.request_id for row in await store.pending(root.id)] == [
        "queued",
        "newest",
    ]


async def test_retain_keeps_a_generation_that_still_has_an_active_command(
    store: PgSessionCommandStore, root: AgentSession
) -> None:
    """A turn can outlive retention; its settled rows stay until it finishes."""
    running, finished = uuid.uuid4(), uuid.uuid4()
    await store.admit(_command(root, "running-submit", generation=running))
    await store.admit(_command(root, "finished-submit", generation=finished))
    await store.admit(_command(root, "running-steer", generation=running))
    await store.admit(_command(root, "newest"))
    for request_id in ("running-submit", "finished-submit", "newest"):
        await store.mark(root.id, request_id, CommandState.SETTLED)

    later = datetime.now(UTC) + timedelta(hours=25)

    assert await store.retain(root.id, now=later) == 1
    assert await store.get(root.id, "finished-submit") is None
    assert [
        row.request_id for row in await store.rows(root.id, generation=running)
    ] == [
        "running-submit",
        "running-steer",
    ]

    await store.mark(root.id, "running-steer", CommandState.SETTLED)
    assert await store.retain(root.id, now=later) == 2
    assert await store.rows(root.id, generation=running) == []


async def test_admit_stores_the_payload_it_hashed(
    factory: async_sessionmaker[AsyncSession], root: AgentSession
) -> None:
    """A caller mutating a nested value mid-admit cannot split payload from hash."""
    payload = _approve({"path": "original"})
    assert payload.override_args is not None
    override_args = payload.override_args

    def mutating_factory() -> AsyncSession:
        # Admission hashes before it opens a session, and inserts after. A
        # frozen model still holds a mutable dict.
        override_args["path"] = "mutated"
        return factory()

    store = PgSessionCommandStore(mutating_factory)
    admission = await store.admit(_command(root, "req", payload))

    original = _approve({"path": "original"})
    assert admission.row.payload == original
    assert admission.row.payload_hash == payload_hash(original)


class _SlowCommitSession(AsyncSession):
    """Holds each commit back so a test can look before it lands."""

    commit_started: asyncio.Event
    release_commit: asyncio.Event

    async def commit(self) -> None:
        self.commit_started.set()
        await self.release_commit.wait()
        await super().commit()


async def test_notify_is_delivered_only_after_admission_commits(
    engine: AsyncEngine, root: AgentSession
) -> None:
    """A listener wakes once per new row, and never before the row is visible."""
    notifications: list[tuple[str, str]] = []
    notified = asyncio.Event()
    commit_started = asyncio.Event()
    release_commit = asyncio.Event()
    _SlowCommitSession.commit_started = commit_started
    _SlowCommitSession.release_commit = release_commit
    store = PgSessionCommandStore(
        async_sessionmaker(engine, class_=_SlowCommitSession, expire_on_commit=False)
    )
    channel = command_channel(root.id)
    listener = await asyncpg.connect(TEST_DB_CONFIG.test_url.replace("+asyncpg", ""))

    def on_notify(_conn: object, _pid: int, name: str, payload: str) -> None:
        notifications.append((name, payload))
        notified.set()

    try:
        await listener.add_listener(channel, on_notify)

        admitting = asyncio.create_task(store.admit(_command(root, "req")))
        await commit_started.wait()
        await asyncio.sleep(0.05)
        assert notifications == []

        release_commit.set()
        admission = await admitting
        await asyncio.wait_for(notified.wait(), timeout=5)
        assert notifications == [(channel, str(admission.row.seq))]

        # A retry admits nothing new and sends no wake-up.
        assert (await store.admit(_command(root, "req"))).existing
        await asyncio.sleep(0.02)
        assert len(notifications) == 1
    finally:
        await listener.close()


async def test_admit_collapses_sql_to_two_statements_and_orders_concurrent_commands(
    engine: AsyncEngine, store: PgSessionCommandStore, root: AgentSession
) -> None:
    """Each admit executes lock + single CTE (2 statements) and keeps concurrent seq monotonic."""
    statements: list[str] = []

    def record_sql(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record_sql)
    try:
        first = await store.admit(_command(root, "req-1", SteerPayload(text="first")))
        first_count = len(statements)

        statements.clear()
        duplicate = await store.admit(
            _command(root, "req-1", SteerPayload(text="first"))
        )
        duplicate_count = len(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_sql)

    assert not first.existing and first.row.seq == 1
    assert duplicate.existing and duplicate.row == first.row
    assert first_count == 2
    assert duplicate_count == 2

    # Concurrent distinct admissions on the same root produce contiguous seqs 2..9.
    concurrent = await asyncio.gather(
        *(
            store.admit(_command(root, f"burst-{i}", SteerPayload(text=f"m{i}")))
            for i in range(8)
        )
    )
    assert all(not item.existing for item in concurrent)
    assert sorted(item.row.seq for item in concurrent) == list(range(2, 10))
