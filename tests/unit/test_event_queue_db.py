"""Tests for the event queue Postgres database plumbing, migrations, RLS, and CAS."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, make_url, select, text, update
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command as alembic_command
from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.event_queue.engine import (
    EVENT_QUEUE_DB_URI_ATTRIBUTE,
    EventQueueDatabaseNotConfiguredError,
    EventQueueDatabaseNotReadyError,
    build_alembic_config,
    check_event_queue_db_ready,
    dispose_event_queue_async_engine,
    get_event_queue_async_engine,
    get_event_queue_session_context_manager,
    normalize_event_queue_db_uri,
    reset_event_queue_async_engine,
)
from tracecat.db.event_queue.migrate import migrate
from tracecat.db.event_queue.models import (
    EventQueueBase,
    EventReceiver,
    EventSegment,
    EventShardCursor,
)
from tracecat.db.models import Base as MainAppBase
from tracecat.db.rls import set_rls_context
from tracecat.db.roles import quote_ident, quote_literal
from tracecat.feature_flags.enums import FeatureFlag


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these DB tests."""
    yield


def _fresh_eq_db() -> Iterator[tuple[str, str]]:
    """Create and tear down an isolated Postgres database for one test."""
    sys_engine = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT"
    )
    db_name = f"test_eq_db_{uuid.uuid4().hex[:10]}"
    try:
        with sys_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        base = make_url(TEST_DB_CONFIG.sys_url_sync)
        sync_uri = base.set(
            drivername="postgresql+psycopg", database=db_name
        ).render_as_string(hide_password=False)
        async_uri = base.set(
            drivername="postgresql+asyncpg", database=db_name
        ).render_as_string(hide_password=False)
        yield sync_uri, async_uri
    finally:
        with sys_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        sys_engine.dispose()


@pytest.fixture
def eq_db() -> Iterator[tuple[str, str]]:
    """Provide a fresh, unmigrated event queue database (sync_uri, async_uri)."""
    yield from _fresh_eq_db()


@pytest.fixture
def migrated_eq_db(eq_db: tuple[str, str]) -> tuple[str, str]:
    """Provide a fresh event queue database migrated to head."""
    sync_uri, async_uri = eq_db
    assert migrate(db_uri=sync_uri) == 0
    return sync_uri, async_uri


def test_metadata_isolation_between_main_and_event_queue_bases() -> None:
    """Main Base and EventQueueBase share no tables and have distinct MetaData."""
    assert EventQueueBase.metadata is not MainAppBase.metadata

    eq_tables = set(EventQueueBase.metadata.tables.keys())
    main_tables = set(MainAppBase.metadata.tables.keys())

    assert eq_tables == {"event_receiver", "event_segment", "event_shard_cursor"}
    assert eq_tables.isdisjoint(main_tables)


def test_feature_flag_and_uri_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Event queue flag exists and is off by default; URI normalization maps SSL."""
    assert FeatureFlag.EVENT_QUEUE == "event-queue"
    assert FeatureFlag.EVENT_QUEUE not in config.TRACECAT__FEATURE_FLAGS

    assert (
        normalize_event_queue_db_uri(
            "postgresql://user:pass@db:5432/event_queue?sslmode=require",
            driver="asyncpg",
        )
        == "postgresql+asyncpg://user:pass@db:5432/event_queue?ssl=require"
    )
    assert (
        normalize_event_queue_db_uri(
            "postgresql+asyncpg://user:pass@db:5432/event_queue?ssl=verify-full",
            driver="psycopg",
        )
        == "postgresql+psycopg://user:pass@db:5432/event_queue?sslmode=verify-full"
    )

    with pytest.raises(ValueError, match="must use PostgreSQL"):
        normalize_event_queue_db_uri("sqlite:///tmp/eq.db", driver="asyncpg")

    reset_event_queue_async_engine()
    monkeypatch.setattr(config, "TRACECAT__EVENT_QUEUE_DB_URI", None)
    try:
        with pytest.raises(EventQueueDatabaseNotConfiguredError):
            get_event_queue_async_engine()
    finally:
        reset_event_queue_async_engine()


def test_migrate_entrypoint_is_noop_when_uri_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both programmatic migrate() and ``python -m tracecat.db.event_queue migrate`` no-op."""
    monkeypatch.delenv("TRACECAT__EVENT_QUEUE_DB_URI", raising=False)
    monkeypatch.setattr(config, "TRACECAT__EVENT_QUEUE_DB_URI", None)
    assert migrate() == 0

    env = os.environ.copy()
    env.pop("TRACECAT__EVENT_QUEUE_DB_URI", None)
    proc = subprocess.run(
        [sys.executable, "-m", "tracecat.db.event_queue", "migrate"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "skipping event queue migrations" in (proc.stdout + proc.stderr).lower()


@pytest.mark.anyio
async def test_migrate_up_down_and_readiness_check(
    eq_db: tuple[str, str],
) -> None:
    """Fresh DB fails readiness, passes after migrate up, and cleanly downgrades."""
    sync_uri, async_uri = eq_db
    engine = create_async_engine(async_uri, poolclass=NullPool)
    try:
        with pytest.raises(EventQueueDatabaseNotReadyError):
            await check_event_queue_db_ready(engine)

        assert migrate(db_uri=sync_uri) == 0

        readiness = await check_event_queue_db_ready(engine)
        assert readiness.revision == "9c4e1f7b2a08"

        # Verify all three tables exist with ENABLE + FORCE RLS and policies.
        async with engine.connect() as conn:
            rls_rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' "
                            "AND c.relname IN ('event_receiver', 'event_segment', 'event_shard_cursor') "
                            "ORDER BY c.relname"
                        )
                    )
                )
                .tuples()
                .all()
            )
            assert rls_rows == [
                ("event_receiver", True, True),
                ("event_segment", True, True),
                ("event_shard_cursor", True, True),
            ]
            policies = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT policyname FROM pg_policies "
                            "WHERE schemaname = 'public'"
                        )
                    )
                )
                .tuples()
                .all()
            }
            assert policies == {
                "rls_policy_event_receiver",
                "rls_policy_event_segment",
                "rls_policy_event_shard_cursor",
            }

        # Downgrade removes everything cleanly; readiness fails again.
        cfg = build_alembic_config()
        cfg.attributes[EVENT_QUEUE_DB_URI_ATTRIBUTE] = sync_uri
        alembic_command.downgrade(cfg, "base")

        with pytest.raises(EventQueueDatabaseNotReadyError):
            await check_event_queue_db_ready(engine)
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_rls_isolates_workspaces_for_non_owner_and_allows_bypass(
    migrated_eq_db: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-owner role sees only its workspace's rows; app.rls_bypass sees all."""
    sync_uri, _ = migrated_eq_db
    role_name = f"eq_app_{uuid.uuid4().hex[:10]}"
    role_password = "eq_test_password_123"
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    rec_a = uuid.uuid4()
    rec_b = uuid.uuid4()
    now = datetime.now(UTC)

    admin_engine = create_engine(sync_uri, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    f"CREATE ROLE {quote_ident(role_name)} LOGIN "
                    f"PASSWORD {quote_literal(role_password)} "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                )
            )
            conn.execute(
                text(f"GRANT USAGE ON SCHEMA public TO {quote_ident(role_name)}")
            )
            conn.execute(
                text(
                    "GRANT SELECT, INSERT, UPDATE, DELETE "
                    f"ON ALL TABLES IN SCHEMA public TO {quote_ident(role_name)}"
                )
            )

        non_owner_uri = (
            make_url(sync_uri)
            .set(
                drivername="postgresql+asyncpg",
                username=role_name,
                password=role_password,
            )
            .render_as_string(hide_password=False)
        )

        reset_event_queue_async_engine()
        monkeypatch.setattr(config, "TRACECAT__EVENT_QUEUE_DB_URI", non_owner_uri)
        monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)

        # Seed rows for workspace A and workspace B through explicit workspace sessions.
        async with get_event_queue_session_context_manager(
            workspace_id=ws_a
        ) as session:
            session.add(EventReceiver(id=rec_a, workspace_id=ws_a, last_n=1))
            session.add(
                EventSegment(
                    workspace_id=ws_a,
                    receiver_id=rec_a,
                    n=1,
                    object_key=f"eq/{ws_a}/{rec_a}/1.seg",
                    byte_size=128,
                    slice_count=1,
                    slices=[{"shard": 0, "offset": 0, "length": 128, "event_count": 2}],
                    min_received_at=now,
                    max_received_at=now,
                )
            )
            session.add(
                EventShardCursor(shard=0, receiver_id=rec_a, workspace_id=ws_a, n=1)
            )
            await session.commit()

        async with get_event_queue_session_context_manager(
            workspace_id=ws_b
        ) as session:
            session.add(EventReceiver(id=rec_b, workspace_id=ws_b, last_n=1))
            session.add(
                EventSegment(
                    workspace_id=ws_b,
                    receiver_id=rec_b,
                    n=1,
                    object_key=f"eq/{ws_b}/{rec_b}/1.seg",
                    byte_size=64,
                    slice_count=1,
                    slices=[{"shard": 0, "offset": 0, "length": 64, "event_count": 1}],
                    min_received_at=now,
                    max_received_at=now,
                )
            )
            session.add(
                EventShardCursor(shard=0, receiver_id=rec_b, workspace_id=ws_b, n=1)
            )
            await session.commit()

        # Workspace A session sees only workspace A across all three tables.
        async with get_event_queue_session_context_manager(
            workspace_id=ws_a
        ) as session:
            receivers = (await session.scalars(select(EventReceiver.id))).all()
            segments = (await session.scalars(select(EventSegment.workspace_id))).all()
            cursors = (
                await session.scalars(select(EventShardCursor.workspace_id))
            ).all()
            assert receivers == [rec_a]
            assert segments == [ws_a]
            assert cursors == [ws_a]

        # Writing a workspace B row from a workspace A session is rejected by WITH CHECK.
        async with get_event_queue_session_context_manager(
            workspace_id=ws_a
        ) as session:
            session.add(EventReceiver(id=uuid.uuid4(), workspace_id=ws_b, last_n=0))
            with pytest.raises(ProgrammingError):
                await session.commit()
            await session.rollback()

        # Default session under RLSMode.ENFORCE with no ctx_role sees nothing (deny-default).
        token = ctx_role.set(None)
        try:
            async with get_event_queue_session_context_manager() as session:
                assert (await session.scalars(select(EventReceiver.id))).all() == []
        finally:
            ctx_role.reset(token)

        # Default session under RLSMode.ENFORCE with a workspace Role sees only that workspace.
        role_b = Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            workspace_id=ws_b,
        )
        token = ctx_role.set(role_b)
        try:
            async with get_event_queue_session_context_manager() as session:
                assert (await session.scalars(select(EventReceiver.id))).all() == [
                    rec_b
                ]
        finally:
            ctx_role.reset(token)

        # Explicit app.rls_bypass session sees both workspaces' rows.
        async with get_event_queue_session_context_manager(bypass_rls=True) as session:
            receivers = set((await session.scalars(select(EventReceiver.id))).all())
            assert receivers == {rec_a, rec_b}

        # Setting both workspace_id and bypass_rls is rejected.
        with pytest.raises(ValueError, match="Cannot set both"):
            async with get_event_queue_session_context_manager(
                workspace_id=ws_a, bypass_rls=True
            ):
                pass
    finally:
        await dispose_event_queue_async_engine()
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public "
                    f"FROM {quote_ident(role_name)}"
                )
            )
            conn.execute(
                text(f"REVOKE USAGE ON SCHEMA public FROM {quote_ident(role_name)}")
            )
            conn.execute(text(f"DROP ROLE IF EXISTS {quote_ident(role_name)}"))
        admin_engine.dispose()


@pytest.mark.anyio
async def test_receiver_gap_free_cas_and_segment_uniqueness(
    migrated_eq_db: tuple[str, str],
) -> None:
    """Gap-free CAS succeeds once for n and rejects duplicate or skipped n."""
    _, async_uri = migrated_eq_db
    ws = uuid.uuid4()
    receiver_id = uuid.uuid4()
    now = datetime.now(UTC)

    engine = create_async_engine(async_uri, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await set_rls_context(session, org_id=None, workspace_id=ws, bypass=False)
            session.add(EventReceiver(id=receiver_id, workspace_id=ws, last_n=0))
            await session.commit()

            async def cas_advance(n: int) -> int | None:
                stmt = (
                    update(EventReceiver)
                    .where(
                        EventReceiver.id == receiver_id,
                        EventReceiver.workspace_id == ws,
                        EventReceiver.last_n == n - 1,
                    )
                    .values(last_n=n)
                    .returning(EventReceiver.last_n)
                )
                return await session.scalar(stmt)

            # Skipping n=1 (attempting n=2 while last_n=0) fails with no row updated.
            assert await cas_advance(2) is None
            await session.commit()

            # Advancing n=1 succeeds once.
            assert await cas_advance(1) == 1
            session.add(
                EventSegment(
                    workspace_id=ws,
                    receiver_id=receiver_id,
                    n=1,
                    object_key=f"eq/{ws}/{receiver_id}/1.seg",
                    byte_size=42,
                    slice_count=1,
                    slices=[{"shard": 0, "offset": 0, "length": 42, "event_count": 1}],
                    min_received_at=now,
                    max_received_at=now,
                )
            )
            await session.commit()

            # Re-attempting n=1 fails CAS.
            assert await cas_advance(1) is None
            await session.commit()

            # Advancing n=2 succeeds once; skipping to n=4 fails.
            assert await cas_advance(2) == 2
            await session.commit()
            assert await cas_advance(4) is None
            await session.commit()

            # Duplicate (receiver_id, workspace_id, n) segment violates unique constraint.
            session.add(
                EventSegment(
                    workspace_id=ws,
                    receiver_id=receiver_id,
                    n=1,
                    object_key=f"eq/{ws}/{receiver_id}/1-dup.seg",
                    byte_size=42,
                    slice_count=1,
                    slices=[],
                    min_received_at=now,
                    max_received_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await engine.dispose()
