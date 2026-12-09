"""Async engine, RLS-aware session factory, and readiness checks for the event queue DB."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Literal

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from tracecat import config
from tracecat.contexts import ctx_role
from tracecat.db.event_queue.types import EventQueueDbReadiness
from tracecat.db.rls import set_rls_context, set_rls_context_from_role
from tracecat.logger import logger

_event_queue_async_engine: AsyncEngine | None = None

ALEMBIC_EVENT_QUEUE_INI_NAME = "alembic_event_queue.ini"
ALEMBIC_EVENT_QUEUE_DIR_NAME = "alembic_event_queue"
EVENT_QUEUE_DB_URI_ATTRIBUTE = "event_queue_db_uri"


class EventQueueDatabaseNotConfiguredError(RuntimeError):
    """Raised when event queue DB access is attempted without a configured URI."""


class EventQueueDatabaseNotReadyError(RuntimeError):
    """Raised when the event queue DB is unreachable or not at the expected head revision."""


def normalize_event_queue_db_uri(
    raw_uri: str,
    *,
    driver: Literal["asyncpg", "psycopg"],
) -> str:
    """Normalize a Postgres URI for the requested SQLAlchemy driver and SSL param."""
    stripped = raw_uri.strip()
    if not stripped:
        raise EventQueueDatabaseNotConfiguredError(
            "TRACECAT__EVENT_QUEUE_DB_URI is not set"
        )
    url = make_url(stripped)
    if url.get_backend_name() not in {"postgresql", "postgres"}:
        raise ValueError(
            f"Event queue database URI must use PostgreSQL (got {url.drivername!r})"
        )

    query = dict(url.query)
    if driver == "asyncpg":
        sslmode = query.pop("sslmode", None)
        if sslmode is not None and "ssl" not in query:
            query["ssl"] = sslmode
    else:
        ssl_val = query.pop("ssl", None)
        if ssl_val is not None and "sslmode" not in query:
            query["sslmode"] = ssl_val

    return url.set(
        drivername=f"postgresql+{driver}",
        query=query,
    ).render_as_string(hide_password=False)


def resolve_alembic_config_path() -> Path:
    """Locate ``alembic_event_queue.ini`` from the current directory or repo root."""
    cwd_path = Path(ALEMBIC_EVENT_QUEUE_INI_NAME)
    if cwd_path.is_file():
        return cwd_path
    repo_path = Path(__file__).resolve().parents[3] / ALEMBIC_EVENT_QUEUE_INI_NAME
    if repo_path.is_file():
        return repo_path
    return cwd_path


def build_alembic_config(config_path: Path | None = None) -> AlembicConfig:
    """Load the event queue Alembic config with a resolved ``script_location``."""
    ini_path = config_path or resolve_alembic_config_path()
    cfg = AlembicConfig(str(ini_path))
    script_loc = cfg.get_main_option("script_location")
    if script_loc and not Path(script_loc).is_absolute():
        candidate = ini_path.resolve().parent / script_loc
        if candidate.is_dir():
            cfg.set_main_option("script_location", str(candidate))
    return cfg


def _get_event_queue_db_uri(driver: Literal["asyncpg", "psycopg"]) -> str:
    raw_uri = config.TRACECAT__EVENT_QUEUE_DB_URI
    if not raw_uri:
        raise EventQueueDatabaseNotConfiguredError(
            "TRACECAT__EVENT_QUEUE_DB_URI is not set"
        )
    return normalize_event_queue_db_uri(raw_uri, driver=driver)


def _create_event_queue_async_engine() -> AsyncEngine:
    uri = _get_event_queue_db_uri(driver="asyncpg")
    return create_async_engine(
        uri,
        max_overflow=config.TRACECAT__DB_MAX_OVERFLOW,
        pool_recycle=config.TRACECAT__DB_POOL_RECYCLE,
        pool_size=config.TRACECAT__DB_POOL_SIZE,
        pool_timeout=config.TRACECAT__DB_POOL_TIMEOUT,
        pool_pre_ping=True,
        pool_use_lifo=True,
        connect_args={
            "server_settings": {
                "application_name": f"{config.TRACECAT__SERVICE_NAME}-event-queue"
            }
        },
    )


def get_event_queue_async_engine() -> AsyncEngine:
    """Get the process-wide async engine pool for the event queue database."""
    global _event_queue_async_engine
    if _event_queue_async_engine is None:
        _event_queue_async_engine = _create_event_queue_async_engine()
    return _event_queue_async_engine


def reset_event_queue_async_engine() -> None:
    """Reset the cached event queue async engine (for test isolation)."""
    global _event_queue_async_engine
    _event_queue_async_engine = None


async def dispose_event_queue_async_engine() -> None:
    """Dispose and clear the cached event queue async engine, if initialized."""
    global _event_queue_async_engine
    if _event_queue_async_engine is not None:
        engine = _event_queue_async_engine
        _event_queue_async_engine = None
        await engine.dispose()


async def _initialize_event_queue_rls_context(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    bypass_rls: bool,
) -> None:
    """Apply PostgreSQL RLS GUCs on an event queue session using ``tracecat.db.rls``."""
    if bypass_rls:
        await set_rls_context(
            session,
            org_id=None,
            workspace_id=None,
            user_id=None,
            bypass=True,
        )
        return

    if workspace_id is not None:
        await set_rls_context(
            session,
            org_id=None,
            workspace_id=workspace_id,
            user_id=None,
            bypass=False,
        )
        return

    rls_mode = config.TRACECAT__RLS_MODE
    if rls_mode == config.RLSMode.ENFORCE:
        await set_rls_context_from_role(session)
        return

    role = ctx_role.get()
    user_id = role.user_id if role is not None else None
    if rls_mode == config.RLSMode.SHADOW:
        logger.trace(
            "Event queue RLS shadow mode active (bypass context)",
            has_role=role is not None,
            has_workspace_context=bool(role and role.workspace_id),
        )
    await set_rls_context(
        session,
        org_id=None,
        workspace_id=None,
        user_id=user_id,
        bypass=True,
    )


async def get_event_queue_session(
    *,
    workspace_id: uuid.UUID | None = None,
    bypass_rls: bool = False,
) -> AsyncGenerator[AsyncSession, None]:
    """Yield an async SQLAlchemy session against the event queue DB with RLS context."""
    if workspace_id is not None and bypass_rls:
        raise ValueError("Cannot set both workspace_id and bypass_rls")
    async with AsyncSession(
        get_event_queue_async_engine(), expire_on_commit=False
    ) as session:
        await _initialize_event_queue_rls_context(
            session,
            workspace_id=workspace_id,
            bypass_rls=bypass_rls,
        )
        yield session


def get_event_queue_session_context_manager(
    *,
    workspace_id: uuid.UUID | None = None,
    bypass_rls: bool = False,
) -> contextlib.AbstractAsyncContextManager[AsyncSession]:
    """Return an async context manager for an event queue DB session with RLS context."""
    return contextlib.asynccontextmanager(get_event_queue_session)(
        workspace_id=workspace_id,
        bypass_rls=bypass_rls,
    )


async def check_event_queue_db_ready(
    engine: AsyncEngine | None = None,
    *,
    alembic_config_path: Path | None = None,
) -> EventQueueDbReadiness:
    """Verify event queue DB connectivity (``SELECT 1``) and head Alembic revision.

    Raises:
        EventQueueDatabaseNotConfiguredError: No engine was provided and
            ``TRACECAT__EVENT_QUEUE_DB_URI`` is unset.
        EventQueueDatabaseNotReadyError: The database is unreachable, unmigrated,
            or its ``alembic_version`` does not match the sole expected head.
    """
    script = ScriptDirectory.from_config(build_alembic_config(alembic_config_path))
    heads = script.get_heads()
    if len(heads) != 1:
        raise EventQueueDatabaseNotReadyError(
            f"Expected exactly one event queue migration head; found {heads}"
        )
    expected_head = heads[0]
    target_engine = engine if engine is not None else get_event_queue_async_engine()

    try:
        async with target_engine.connect() as conn:
            probe = await conn.scalar(text("SELECT 1"))
            if probe != 1:
                raise EventQueueDatabaseNotReadyError(
                    f"Event queue database probe returned unexpected result: {probe!r}"
                )
            rows = await conn.execute(
                text("SELECT version_num FROM public.alembic_version")
            )
            current_revisions = [row[0] for row in rows.tuples().all()]
    except EventQueueDatabaseNotReadyError:
        raise
    except SQLAlchemyError as exc:
        raise EventQueueDatabaseNotReadyError(
            "Event queue database connectivity or revision check failed"
        ) from exc

    if current_revisions != [expected_head]:
        raise EventQueueDatabaseNotReadyError(
            f"Event queue database revision mismatch: expected [{expected_head}], "
            f"found {current_revisions}"
        )

    return EventQueueDbReadiness(revision=expected_head)
