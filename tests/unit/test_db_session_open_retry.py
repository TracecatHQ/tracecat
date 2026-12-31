"""Real-Postgres tests for retrying once when a new DB session loses its connection."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool, QueuePool
from sqlalchemy.util import await_only

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db import engine as db_engine
from tracecat.db.engine import (
    SupportsExecute,
    get_async_auth_engine,
    get_async_engine,
    get_async_session_auth_context_manager,
    get_async_session_bypass_rls_context_manager,
    get_async_session_context_manager,
    get_async_session_tenant_context_manager,
    get_serialized_session,
)
from tracecat.db.rls import (
    RLS_BYPASS_OFF,
    RLS_BYPASS_ON,
    RLS_VAR_BYPASS,
    RLS_VAR_ORG_ID,
    RLS_VAR_USER_ID,
    RLS_VAR_WORKSPACE_ID,
)

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


async def _terminate_backend_and_wait(pid: int) -> None:
    """Terminate a PostgreSQL backend and wait until it leaves pg_stat_activity."""
    admin = create_async_engine(TEST_DB_CONFIG.sys_url, poolclass=NullPool)
    try:
        async with admin.connect() as conn:
            await conn.execute(
                text("SELECT pg_terminate_backend(:pid)"),
                {"pid": pid},
            )
            for _ in range(100):
                still_alive = await conn.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = :pid)"
                    ),
                    {"pid": pid},
                )
                if not still_alive:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(
                f"Backend {pid} did not exit after pg_terminate_backend"
            )
    finally:
        await admin.dispose()


async def _warm_and_get_backend_pid(engine: AsyncEngine) -> int:
    """Ensure a single idle pooled connection exists and return its backend PID."""
    await engine.dispose()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0
    assert pool.checkedin() >= 1
    return pid


@contextmanager
def _kill_backend_once_after_checkout(
    engine: AsyncEngine, target_pid: int
) -> Iterator[list[int]]:
    """Kill the checked-out backend after pool_pre_ping passes and before BEGIN.

    SQLAlchemy runs ``pool_pre_ping`` before firing the ``checkout`` event, so
    terminating the backend inside this listener reproduces the exact window
    between pre-ping and the session's first RLS statement.
    """
    killed: list[int] = []

    def _on_checkout(
        _dbapi_conn: object, _conn_record: object, _conn_proxy: object
    ) -> None:
        if killed:
            return
        killed.append(target_pid)
        await_only(_terminate_backend_and_wait(target_pid))

    event.listen(engine.sync_engine, "checkout", _on_checkout)
    try:
        yield killed
    finally:
        event.remove(engine.sync_engine, "checkout", _on_checkout)


async def _read_rls_gucs(session: SupportsExecute) -> dict[str, str]:
    result = await session.execute(
        select(
            func.current_setting(RLS_VAR_BYPASS, True),
            func.current_setting(RLS_VAR_ORG_ID, True),
            func.current_setting(RLS_VAR_WORKSPACE_ID, True),
            func.current_setting(RLS_VAR_USER_ID, True),
        )
    )
    bypass, org_id, workspace_id, user_id = result.one()
    return {
        "bypass": bypass or "",
        "org_id": org_id or "",
        "workspace_id": workspace_id or "",
        "user_id": user_id or "",
    }


@pytest.mark.parametrize(
    ("rls_mode", "expected_bypass"),
    [
        (config.RLSMode.OFF, RLS_BYPASS_ON),
        (config.RLSMode.SHADOW, RLS_BYPASS_ON),
        (config.RLSMode.ENFORCE, RLS_BYPASS_OFF),
    ],
)
async def test_request_session_recovers_after_backend_terminated_post_checkout(
    monkeypatch: pytest.MonkeyPatch,
    rls_mode: config.RLSMode,
    expected_bypass: str,
) -> None:
    engine = get_async_engine()
    dead_pid = await _warm_and_get_backend_pid(engine)
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = Role(
        type="user",
        organization_id=org_id,
        workspace_id=workspace_id,
        user_id=user_id,
        service_id="tracecat-api",
    )
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", rls_mode)
    token = ctx_role.set(role)
    try:
        with _kill_backend_once_after_checkout(engine, dead_pid) as killed:
            async with get_async_session_context_manager() as session:
                new_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                gucs = await _read_rls_gucs(session)
    finally:
        ctx_role.reset(token)

    assert killed == [dead_pid]
    assert isinstance(new_pid, int) and new_pid != dead_pid
    assert gucs["bypass"] == expected_bypass
    assert gucs["user_id"] == str(user_id)
    if rls_mode == config.RLSMode.ENFORCE:
        assert gucs["org_id"] == str(org_id)
        assert gucs["workspace_id"] == str(workspace_id)
    else:
        assert gucs["org_id"] == ""
        assert gucs["workspace_id"] == ""
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0


async def test_bypass_session_recovers_after_backend_terminated_post_checkout() -> None:
    engine = get_async_engine()
    dead_pid = await _warm_and_get_backend_pid(engine)

    with _kill_backend_once_after_checkout(engine, dead_pid) as killed:
        async with get_async_session_bypass_rls_context_manager() as session:
            new_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            gucs = await _read_rls_gucs(session)

    assert killed == [dead_pid]
    assert isinstance(new_pid, int) and new_pid != dead_pid
    assert gucs == {
        "bypass": RLS_BYPASS_ON,
        "org_id": "",
        "workspace_id": "",
        "user_id": "",
    }
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0


async def test_auth_session_recovers_after_backend_terminated_post_checkout() -> None:
    auth_engine = get_async_auth_engine()
    dead_pid = await _warm_and_get_backend_pid(auth_engine)

    with _kill_backend_once_after_checkout(auth_engine, dead_pid) as killed:
        async with get_async_session_auth_context_manager() as session:
            new_pid = (
                await session.execute(select(func.pg_backend_pid()))
            ).scalar_one()
            gucs = await _read_rls_gucs(session)
            assert db_engine._ctx_auth_pool_session.get() is not None

    assert killed == [dead_pid]
    assert isinstance(new_pid, int) and new_pid != dead_pid
    assert gucs == {
        "bypass": RLS_BYPASS_ON,
        "org_id": "",
        "workspace_id": "",
        "user_id": "",
    }
    assert db_engine._ctx_auth_pool_session.get() is None
    pool = auth_engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0


async def test_tenant_session_recovers_after_backend_terminated_post_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = get_async_engine()
    dead_pid = await _warm_and_get_backend_pid(engine)
    org_id = uuid.uuid4()
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)

    with _kill_backend_once_after_checkout(engine, dead_pid) as killed:
        async with get_async_session_tenant_context_manager(
            organization_id=org_id
        ) as session:
            new_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            gucs = await _read_rls_gucs(session)

    assert killed == [dead_pid]
    assert isinstance(new_pid, int) and new_pid != dead_pid
    assert gucs == {
        "bypass": RLS_BYPASS_OFF,
        "org_id": str(org_id),
        "workspace_id": "",
        "user_id": "",
    }
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0


async def test_serialized_session_recovers_after_backend_terminated_post_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = get_async_engine()
    await engine.dispose()
    # Warm two idle connections so both the lock holder and snapshot checkout
    # come from the pool; kill the second checkout (the snapshot session).
    async with (
        AsyncSession(engine, expire_on_commit=False) as s1,
        AsyncSession(engine, expire_on_commit=False) as s2,
    ):
        await s1.scalar(text("SELECT 1"))
        await s2.scalar(text("SELECT 1"))

    checkouts = 0
    killed_pids: list[int] = []

    def _kill_second_checkout(
        dbapi_conn: Any, _conn_record: object, _conn_proxy: object
    ) -> None:
        nonlocal checkouts
        checkouts += 1
        if checkouts == 2:
            pid = dbapi_conn._connection.get_server_pid()
            killed_pids.append(pid)
            await_only(_terminate_backend_and_wait(pid))

    lock_key = uuid.uuid4().int % (2**63)
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)
    event.listen(engine.sync_engine, "checkout", _kill_second_checkout)
    try:
        async with get_serialized_session(lock_key) as session:
            isolation = await session.scalar(text("SHOW transaction_isolation"))
            new_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            gucs = await _read_rls_gucs(session)
    finally:
        event.remove(engine.sync_engine, "checkout", _kill_second_checkout)

    assert len(killed_pids) == 1
    assert isinstance(new_pid, int) and new_pid != killed_pids[0]
    assert isolation == "serializable"
    assert gucs["bypass"] == RLS_BYPASS_ON
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0


async def test_caller_body_terminated_backend_does_not_retry() -> None:
    engine = get_async_engine()
    await engine.dispose()
    body_runs = 0

    with pytest.raises(DBAPIError):
        async with get_async_session_bypass_rls_context_manager() as session:
            body_runs += 1
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            await _terminate_backend_and_wait(pid)
            await session.scalar(text("SELECT 1"))

    assert body_runs == 1
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedout() == 0
