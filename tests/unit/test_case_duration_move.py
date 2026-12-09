"""The one-off move of stored duration definitions to change anchors."""

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from temporalio.client import Client

from tests.database import TEST_DB_CONFIG
from tracecat.auth.types import Role
from tracecat.cases.durations import move as move_module
from tracecat.cases.durations.conversion import (
    MOVE_DONE_SETTING_KEY,
    MOVE_LOCK_KEY,
    move_is_done,
    record_move_done,
    writes_convert_anchors,
)
from tracecat.cases.durations.move import start_move_unless_done
from tracecat.cases.durations.move_activities import move_definitions
from tracecat.cases.durations.schemas import (
    CaseDurationChangeAnchor,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    to_computed_definition,
)
from tracecat.cases.durations.storage import StoredAnchor, anchor_columns
from tracecat.cases.enums import CaseEventType
from tracecat.db.locks import pg_advisory_xact_lock
from tracecat.db.models import CaseDurationDefinition, PlatformSetting
from tracecat.db.session_events import AfterCommitQueue

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def stub_case_duration_entitlements() -> Iterator[None]:
    with patch.object(
        CaseDurationDefinitionService,
        "has_entitlement",
        new=AsyncMock(return_value=True),
    ):
        yield


@pytest.fixture(autouse=True)
async def clear_move_marker(session: AsyncSession) -> None:
    await session.execute(
        delete(PlatformSetting).where(PlatformSetting.key == MOVE_DONE_SETTING_KEY)
    )
    await session.commit()


async def _store_event_definition(
    session: AsyncSession,
    role: Role,
    name: str,
    start: CaseDurationEventAnchor,
    end: CaseDurationEventAnchor,
) -> CaseDurationDefinition:
    """Store a definition as it was stored before the move."""
    CaseDurationDefinitionService(session=session, role=role)
    assert role.workspace_id is not None
    entity = CaseDurationDefinition(
        workspace_id=role.workspace_id,
        name=name,
        **anchor_columns(StoredAnchor(start), "start"),
        **anchor_columns(StoredAnchor(end), "end"),
    )
    session.add(entity)
    await session.commit()
    return entity


@pytest.mark.anyio
async def test_move_converts_value_anchors_and_records_done(
    session: AsyncSession, svc_role: Role
) -> None:
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    closed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
    to_high = CaseDurationEventAnchor(
        event_type=CaseEventType.PRIORITY_CHANGED,
        filters=CaseDurationEventFilters(new_values=["high"]),
    )
    viewed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_VIEWED)
    time_to_close = await _store_event_definition(
        session, svc_role, "Time to close", created, closed
    )
    time_to_view = await _store_event_definition(
        session, svc_role, "Time to view", to_high, viewed
    )
    assert not await move_is_done(session)

    report = await move_definitions(session)

    assert report.definitions_moved == 2
    assert report.definitions_seen >= 2
    # The move records that it's done in the same transaction.
    assert await move_is_done(session)
    await session.refresh(time_to_close)
    await session.refresh(time_to_view)
    close = to_computed_definition(time_to_close)
    view = to_computed_definition(time_to_view)
    # Occurrences stay event anchors; value changes are computed as change
    # anchors.
    assert close.start_anchor == created
    assert close.end_anchor == CaseDurationChangeAnchor(
        field="status", to_values=["closed"]
    )
    assert view.start_anchor == CaseDurationChangeAnchor(
        field="priority", to_values=["high"], ignore_creation=True
    )
    assert view.end_anchor == viewed
    # Definitions still show the event anchors they were written as.
    service = CaseDurationDefinitionService(session=session, role=svc_role)
    shown = await service.get_definition(time_to_close.id)
    assert shown.end_anchor.model_dump() == closed.model_dump()

    # The move is additive: the event anchors stay in their columns.
    await session.refresh(time_to_close)
    await session.refresh(time_to_view)
    assert time_to_close.end_event_type is CaseEventType.CASE_CLOSED
    assert time_to_close.end_anchor is not None
    assert time_to_view.start_event_type is CaseEventType.PRIORITY_CHANGED
    assert time_to_view.start_field_filters == {"new_values": ["high"]}

    # A second run changes nothing.
    again = await move_definitions(session)
    assert again.definitions_moved == 0


@pytest.mark.anyio
async def test_move_leaves_types_with_unparsed_events_as_event_anchors(
    session: AsyncSession, svc_role: Role
) -> None:
    """The backfill skipped some priority_changed events it couldn't parse:
    they have no change lines, so definitions on that type stay event
    anchors and keep matching them. Other types still move."""
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    to_high = CaseDurationEventAnchor(
        event_type=CaseEventType.PRIORITY_CHANGED,
        filters=CaseDurationEventFilters(new_values=["high"]),
    )
    closed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
    from_high = await _store_event_definition(
        session, svc_role, "Time from high to close", to_high, closed
    )
    to_close = await _store_event_definition(
        session, svc_role, "Time to close", created, closed
    )

    report = await move_definitions(
        session, skip_event_types=[CaseEventType.PRIORITY_CHANGED]
    )

    assert report.definitions_moved == 1
    assert await move_is_done(session)
    await session.refresh(from_high)
    await session.refresh(to_close)
    # Neither side moves, not even the case_closed one.
    assert from_high.start_anchor is None
    assert from_high.end_anchor is None
    assert to_computed_definition(from_high).end_anchor.model_dump() == (
        closed.model_dump()
    )
    assert to_close.end_anchor is not None


@pytest.mark.anyio
async def test_start_skips_once_the_move_is_done(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def test_session():
        yield session

    monkeypatch.setattr(
        move_module, "get_async_session_bypass_rls_context_manager", test_session
    )
    client = AsyncMock()

    assert await start_move_unless_done(client, "background") is True
    assert client.start_workflow.await_count == 1
    assert client.start_workflow.await_args.kwargs["id"] == move_module.MOVE_WORKFLOW_ID

    await move_definitions(session)
    client.start_workflow.reset_mock()

    assert await start_move_unless_done(client, "background") is False
    client.start_workflow.assert_not_awaited()
    assert (
        await session.scalar(
            select(PlatformSetting.value).where(
                PlatformSetting.key == MOVE_DONE_SETTING_KEY
            )
        )
        == b"true"
    )


@pytest.mark.anyio
async def test_move_keeps_a_legacy_paired_definition_whole(
    session: AsyncSession, svc_role: Role
) -> None:
    """A legacy anchor is matched by a Python scan, which can't evaluate a
    change anchor, so its partner stays an event anchor too."""
    assert svc_role.workspace_id is not None
    legacy_start = CaseDurationEventAnchor.from_stored(
        CaseEventType.STATUS_CHANGED,
        timestamp_path="data.resolved_at",
        field_filters={"new_values": ["in_progress"]},
    )
    closed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
    definition = await _store_event_definition(
        session, svc_role, "Legacy time to close", legacy_start, closed
    )

    await move_definitions(session)

    service = CaseDurationDefinitionService(session=session, role=svc_role)
    stored = await service.get_definition(definition.id)
    assert isinstance(stored.start_anchor, CaseDurationEventAnchor)
    assert isinstance(stored.end_anchor, CaseDurationEventAnchor)
    assert stored.end_anchor.event_type is CaseEventType.CASE_CLOSED


@pytest.mark.anyio
async def test_move_and_resends_do_not_backfill_stored_durations(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A converted anchor computes the durations its event anchor did, so the
    stored durations an older API version reads stay current without a
    backfill, through the move and through writes that keep the conversion.
    """
    after_commit = Mock()
    monkeypatch.setattr(AfterCommitQueue, "add", after_commit)
    backfills: list[str] = []
    monkeypatch.setattr(
        "tracecat.cases.durations.service.enqueue_case_duration_sync_after_commit",
        lambda *args, **kwargs: backfills.append(kwargs["reason"]),
    )
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    closed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
    definition = await _store_event_definition(
        session, svc_role, "Time to close", created, closed
    )

    report = await move_definitions(session)

    assert report.definitions_moved >= 1
    after_commit.assert_not_called()
    await session.refresh(definition)
    assert isinstance(
        to_computed_definition(definition).end_anchor, CaseDurationChangeAnchor
    )

    service = CaseDurationDefinitionService(session=session, role=svc_role)
    # Sent back as it reads, with a new name: the conversion is kept.
    await service.update_definition(
        definition.id,
        CaseDurationDefinitionUpdate(
            name="Time to close (renamed)", start_anchor=created, end_anchor=closed
        ),
    )
    assert backfills == []

    reopened = CaseDurationEventAnchor(event_type=CaseEventType.CASE_REOPENED)
    await service.update_definition(
        definition.id, CaseDurationDefinitionUpdate(end_anchor=reopened)
    )
    assert backfills == ["duration_definition_updated"]


@pytest.mark.anyio
async def test_move_skips_a_definition_it_cannot_read(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    broken = CaseDurationDefinition(
        workspace_id=svc_role.workspace_id,
        name="Broken",
        start_event_type=None,
        start_anchor={"version": 99},
        end_event_type=CaseEventType.CASE_CLOSED,
    )
    session.add(broken)
    await session.commit()
    created = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
    closed = CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
    await _store_event_definition(session, svc_role, "Time to close", created, closed)

    report = await move_definitions(session)

    assert report.definitions_failed == 1
    assert report.definitions_moved == 1


@pytest.mark.anyio
async def test_worker_keeps_checking_until_the_move_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that failed is started again on the next check, not only at the
    next worker start."""
    start = AsyncMock(side_effect=[True, RuntimeError("temporal down"), True, False])
    monkeypatch.setattr(move_module, "start_move_unless_done", start)
    monkeypatch.setattr(move_module, "_CHECK_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(move_module, "_START_RETRY_SECONDS", 0)

    await move_module._keep_move_going(Mock(spec=Client), "background")

    assert start.await_count == 4


@pytest.mark.anyio
async def test_a_serializable_write_sees_a_move_that_committed_while_it_waited() -> (
    None
):
    """A SERIALIZABLE transaction (as Git sync uses) keeps the snapshot it
    took before waiting, so the setting must be read again on a fresh
    session after the lock, or the write would store an unconverted anchor."""
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    serializable = create_async_engine(
        TEST_DB_CONFIG.test_url, poolclass=NullPool, isolation_level="SERIALIZABLE"
    )
    try:
        async with (
            AsyncSession(engine) as mover,
            AsyncSession(serializable) as writer,
        ):
            # The first statement fixes the writer's snapshot: no move yet.
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            await pg_advisory_xact_lock(mover, MOVE_LOCK_KEY)
            write = asyncio.create_task(writes_convert_anchors(writer))
            waiting = text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND pid = :pid"
            ).bindparams(pid=writer_pid)
            async with asyncio.timeout(10):
                while not await mover.scalar(waiting):
                    await asyncio.sleep(0.05)

            await record_move_done(mover)
            await mover.commit()

            assert await asyncio.wait_for(write, 10) is True
            await writer.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(PlatformSetting).where(
                    PlatformSetting.key == MOVE_DONE_SETTING_KEY
                )
            )
            await cleanup.commit()
        await engine.dispose()
        await serializable.dispose()


@pytest.mark.anyio
async def test_a_write_waits_for_a_running_move() -> None:
    """A write that reads the move as not done waits for a running move to
    commit, then reads it again, so it converts instead of storing an event
    anchor the move would have converted."""
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as mover, AsyncSession(engine) as writer:
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            await pg_advisory_xact_lock(mover, MOVE_LOCK_KEY)
            write = asyncio.create_task(writes_convert_anchors(writer))
            # Commit only once the writer is waiting on the lock, so the test
            # can't pass by the writer reading after the commit.
            waiting = text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND pid = :pid"
            ).bindparams(pid=writer_pid)
            async with asyncio.timeout(10):
                while not await mover.scalar(waiting):
                    await asyncio.sleep(0.05)
            assert not write.done()

            await record_move_done(mover)
            await mover.commit()

            assert await asyncio.wait_for(write, 10) is True
            await writer.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(PlatformSetting).where(
                    PlatformSetting.key == MOVE_DONE_SETTING_KEY
                )
            )
            await cleanup.commit()
        await engine.dispose()
