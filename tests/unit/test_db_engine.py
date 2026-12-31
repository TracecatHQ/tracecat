from __future__ import annotations

import asyncio
import base64
import contextlib
import uuid
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from asyncpg import (
    AdminShutdownError,
    ConnectionDoesNotExistError,
    ConnectionFailureError,
    InsufficientPrivilegeError,
    InternalClientError,
    InvalidPasswordError,
    OutdatedSchemaCacheError,
    ProtocolError,
    QueryCanceledError,
    TargetServerAttributeNotMatched,
)
from loguru import logger
from sqlalchemy import select
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InternalError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import QueuePool

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db import engine as db_engine
from tracecat.db.engine import (
    AuthSession,
    _get_db_uri,
    get_async_auth_engine,
    get_async_engine,
    get_async_session,
    get_async_session_auth,
    get_async_session_auth_context_manager,
    get_async_session_bypass_rls,
    get_async_session_bypass_rls_context_manager,
    get_async_session_context_manager,
    get_async_session_tenant_context_manager,
    get_serialized_session,
    reset_async_engine,
)
from tracecat.db.errors import is_connection_lost
from tracecat.db.exceptions import (
    AuthPoolExhaustedError,
    DatabasePoolAcquisitionOrderError,
)


class DummySecretsClient:
    def __init__(self, response: dict[str, object]) -> None:
        self._response = response

    def get_secret_value(self, *, SecretId: str) -> dict[str, object]:
        return self._response


class DummySession:
    def __init__(self, response: dict[str, object]) -> None:
        self._response = response

    def client(self, *, service_name: str) -> DummySecretsClient:
        assert service_name == "secretsmanager"
        return DummySecretsClient(self._response)


def test_get_db_uri_logs_decode_error(monkeypatch: pytest.MonkeyPatch) -> None:
    response: dict[str, object] = {"SecretBinary": base64.b64encode(b"\xff\xfe")}
    monkeypatch.setattr(config, "TRACECAT__DB_PASS__ARN", "arn:secret")
    monkeypatch.setattr(
        "tracecat.db.engine.boto3.session.Session",
        lambda: DummySession(response),
    )

    messages: list[str] = []
    sink_id = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="ERROR",
    )
    try:
        with pytest.raises(UnicodeDecodeError):
            _get_db_uri()
    finally:
        logger.remove(sink_id)

    assert any(
        "SecretBinary must be UTF-8 encoded text or JSON." in message
        for message in messages
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("session_factory", "rls_mode", "with_role", "expect_role_context"),
    [
        (get_async_session, config.RLSMode.ENFORCE, False, True),
        (get_async_session, config.RLSMode.OFF, False, False),
        (get_async_session, config.RLSMode.SHADOW, True, False),
        (get_async_session_bypass_rls, None, False, False),
    ],
    ids=[
        "enforce-applies-role-context",
        "off-sets-bypass",
        "shadow-sets-bypass-with-user-id",
        "explicit-bypass",
    ],
)
async def test_get_async_session_rls_context(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Any,
    rls_mode: config.RLSMode | None,
    with_role: bool,
    expect_role_context: bool,
) -> None:
    session = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    session_cm.__aexit__.return_value = None
    set_context = AsyncMock()
    set_from_role = AsyncMock()
    role = Role(
        type="user",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
    )

    monkeypatch.setattr(
        "tracecat.db.engine.AsyncSession", lambda *args, **kwargs: session_cm
    )
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", set_context)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context_from_role", set_from_role)
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: object())
    if rls_mode is not None:
        monkeypatch.setattr(config, "TRACECAT__RLS_MODE", rls_mode)

    token = ctx_role.set(role) if with_role else None
    try:
        generator = session_factory()
        yielded = await anext(generator)
        await generator.aclose()
    finally:
        if token is not None:
            ctx_role.reset(token)

    assert yielded is session
    if expect_role_context:
        set_from_role.assert_awaited_once_with(session)
    else:
        set_context.assert_awaited_once_with(
            session,
            org_id=None,
            workspace_id=None,
            user_id=role.user_id if with_role else None,
            bypass=True,
        )
        set_from_role.assert_not_awaited()


@pytest.mark.anyio
async def test_only_auth_session_binds_to_auth_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """General bypass work stays on main; only auth uses the bulkhead."""
    binds: list[AsyncEngine] = []

    def record_bind(bind: AsyncEngine, **kwargs: object) -> AsyncMock:
        binds.append(bind)
        session_cm = AsyncMock()
        session_cm.__aenter__.return_value = AsyncMock()
        session_cm.__aexit__.return_value = None
        return session_cm

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", record_bind)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", AsyncMock())
    monkeypatch.setattr("tracecat.db.engine.set_rls_context_from_role", AsyncMock())
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)

    request_generator = get_async_session()
    await anext(request_generator)
    await request_generator.aclose()

    bypass_generator = get_async_session_bypass_rls()
    await anext(bypass_generator)
    await bypass_generator.aclose()

    auth_generator = get_async_session_auth()
    await anext(auth_generator)
    await auth_generator.aclose()

    request_bind, bypass_bind, auth_bind = binds
    assert request_bind is get_async_engine()
    assert bypass_bind is get_async_engine()
    assert auth_bind is get_async_auth_engine()
    assert request_bind is not auth_bind
    assert request_bind.pool is not auth_bind.pool


@pytest.mark.anyio
async def test_auth_engine_pool_size_honors_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__DB_POOL_SIZE", 11)
    monkeypatch.setattr(config, "TRACECAT__DB_AUTH_POOL_SIZE", 3)
    monkeypatch.setattr(config, "TRACECAT__DB_AUTH_MAX_OVERFLOW", 4)
    reset_async_engine()

    engine = get_async_engine()
    auth_engine = get_async_auth_engine()
    try:
        pool = engine.pool
        auth_pool = auth_engine.pool
        assert isinstance(pool, QueuePool)
        assert isinstance(auth_pool, QueuePool)
        assert auth_pool.size() == 3
        assert pool.size() == 11
    finally:
        await engine.dispose()
        await auth_engine.dispose()
        reset_async_engine()


@pytest.mark.anyio
async def test_main_session_acquisition_while_auth_session_held_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = AsyncMock()
    session_cm.__aexit__.return_value = None

    monkeypatch.setattr(
        "tracecat.db.engine.AsyncSession", lambda *args, **kwargs: session_cm
    )
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", AsyncMock())
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: object())

    auth_generator = get_async_session_auth()
    await anext(auth_generator)
    try:
        main_generator = get_async_session()
        with pytest.raises(DatabasePoolAcquisitionOrderError):
            await anext(main_generator)
    finally:
        await auth_generator.aclose()


@pytest.mark.anyio
async def test_nested_auth_session_acquisition_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = AsyncMock()
    session_cm.__aexit__.return_value = None

    monkeypatch.setattr(
        "tracecat.db.engine.AsyncSession", lambda *args, **kwargs: session_cm
    )
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", AsyncMock())
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: object())

    outer_generator = get_async_session_auth()
    await anext(outer_generator)
    try:
        nested_generator = get_async_session_auth()
        with pytest.raises(DatabasePoolAcquisitionOrderError):
            await anext(nested_generator)
    finally:
        await outer_generator.aclose()


@pytest.mark.anyio
async def test_auth_pool_timeout_raises_typed_exhaustion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = AsyncMock()
    session_cm.__aexit__.return_value = None

    monkeypatch.setattr(
        "tracecat.db.engine.AsyncSession", lambda *args, **kwargs: session_cm
    )
    monkeypatch.setattr(
        "tracecat.db.engine.set_rls_context",
        AsyncMock(side_effect=SQLAlchemyTimeoutError()),
    )
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: object())

    generator = get_async_session_auth()
    with pytest.raises(AuthPoolExhaustedError):
        await anext(generator)


@pytest.mark.anyio
async def test_auth_accessor_yields_capability_narrowed_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The auth accessor hands out AuthSession, never a raw AsyncSession."""
    underlying = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = underlying
    session_cm.__aexit__.return_value = None

    monkeypatch.setattr(
        "tracecat.db.engine.AsyncSession", lambda *args, **kwargs: session_cm
    )
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", AsyncMock())
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: object())

    async with get_async_session_auth_context_manager() as session:
        assert isinstance(session, AuthSession)
        assert not isinstance(session, AsyncSession)


def test_auth_session_withholds_transactional_surface() -> None:
    """Misuse of the auth pool for long-lived work is unexpressible."""
    handle = AuthSession(AsyncMock())

    for attr in ("add", "begin", "flush", "delete", "merge", "refresh", "get"):
        assert not hasattr(handle, attr), f"AuthSession must not expose {attr}"

    # Only the surface today's auth callsites need.
    assert hasattr(handle, "execute")
    assert hasattr(handle, "commit")


@pytest.mark.anyio
async def test_auth_session_delegates_to_wrapped_session() -> None:
    """The handle forwards its narrow surface to the underlying session."""
    underlying = AsyncMock()
    sentinel = object()
    underlying.execute.return_value = sentinel
    handle = AuthSession(underlying)

    statement = select(1)
    assert await handle.execute(statement) is sentinel
    underlying.execute.assert_awaited_once_with(statement)

    await handle.commit()
    underlying.commit.assert_awaited_once()


def _sqlalchemy_internal_client_error(exc: Exception) -> InternalError:
    """Mirror SQLAlchemy's asyncpg translation for InternalClientError."""
    try:
        try:
            raise exc
        except Exception as orig:
            raise AsyncAdapt_asyncpg_dbapi.InternalClientError(str(orig)) from orig
    except AsyncAdapt_asyncpg_dbapi.InternalClientError as translated:
        return InternalError("SELECT set_config(...)", {}, translated)


def _sqlalchemy_connection_does_not_exist() -> DBAPIError:
    """Mirror the production ConnectionResetError -> ConnectionDoesNotExistError -> DBAPIError chain."""
    try:
        try:
            raise ConnectionResetError("Connection reset by peer")
        except ConnectionResetError as reset:
            raise ConnectionDoesNotExistError(
                "connection was closed in the middle of operation"
            ) from reset
    except ConnectionDoesNotExistError as closed:
        return DBAPIError(
            "SELECT set_config(...)",
            {},
            closed,
            connection_invalidated=True,
        )


def _make_session_factory() -> tuple[list[AsyncMock], list[str], Any]:
    """Build a fake AsyncSession factory that records enter/invalidate/exit order."""
    sessions: list[AsyncMock] = []
    events: list[str] = []

    class _FakeSessionCM:
        def __init__(self, index: int, session: AsyncMock) -> None:
            self._index = index
            self._session = session

        async def __aenter__(self) -> AsyncMock:
            events.append(f"enter:{self._index}")
            return self._session

        async def __aexit__(self, *_exc: object) -> None:
            events.append(f"exit:{self._index}")

    def factory(*_args: object, **_kwargs: object) -> _FakeSessionCM:
        index = len(sessions)
        session = AsyncMock()

        async def _invalidate() -> None:
            events.append(f"invalidate:{index}")

        session.invalidate = AsyncMock(side_effect=_invalidate)
        sessions.append(session)
        return _FakeSessionCM(index, session)

    return sessions, events, factory


def _capture_warnings() -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    sink_id = logger.add(
        lambda message: records.append(
            {
                "message": message.record["message"],
                "extra": dict(message.record["extra"]),
            }
        ),
        level="WARNING",
    )
    return records, sink_id


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            _sqlalchemy_connection_does_not_exist(),
            id="connection-reset-to-does-not-exist",
        ),
        pytest.param(
            ConnectionDoesNotExistError("connection was closed"),
            id="unwrapped-connection-does-not-exist",
        ),
        pytest.param(
            ConnectionFailureError("connection dropped"),
            id="unwrapped-connection-failure",
        ),
        pytest.param(
            AdminShutdownError("terminating connection"),
            id="unwrapped-admin-shutdown",
        ),
        pytest.param(
            DBAPIError(
                "SELECT 1", {}, Exception("closed"), connection_invalidated=True
            ),
            id="dbapi-connection-invalidated",
        ),
        pytest.param(
            _sqlalchemy_internal_client_error(
                InternalClientError("got result for unknown protocol state 42")
            ),
            id="sqlalchemy-wrapped-internal-client-error",
        ),
        pytest.param(
            InternalClientError("got result for unknown protocol state 42"),
            id="bare-internal-client-error",
        ),
    ],
)
def test_is_connection_lost_matches_dropped_connections(error: BaseException) -> None:
    assert is_connection_lost(error)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            _sqlalchemy_internal_client_error(
                OutdatedSchemaCacheError("schema changed")
            ),
            id="wrapped-outdated-schema-cache",
        ),
        pytest.param(
            _sqlalchemy_internal_client_error(ProtocolError("array length overflow")),
            id="wrapped-protocol-error",
        ),
        pytest.param(
            _sqlalchemy_internal_client_error(
                TargetServerAttributeNotMatched("wrong server role")
            ),
            id="wrapped-target-server-mismatch",
        ),
        pytest.param(
            OutdatedSchemaCacheError("schema changed"),
            id="bare-outdated-schema-cache",
        ),
        pytest.param(ProtocolError("wire error"), id="bare-protocol-error"),
        pytest.param(
            TargetServerAttributeNotMatched("wrong role"),
            id="bare-target-server-mismatch",
        ),
        pytest.param(
            DBAPIError("SELECT 1", {}, QueryCanceledError("statement timeout")),
            id="statement-timeout",
        ),
        pytest.param(
            DBAPIError("SELECT 1", {}, InsufficientPrivilegeError("permission denied")),
            id="rls-or-permission-denial",
        ),
        pytest.param(InvalidPasswordError("auth failed"), id="auth-error"),
        pytest.param(SQLAlchemyTimeoutError("pool timeout"), id="pool-timeout"),
        pytest.param(AuthPoolExhaustedError("exhausted"), id="auth-pool-exhausted"),
        pytest.param(
            IntegrityError("INSERT", {}, Exception("duplicate")),
            id="integrity-error",
        ),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
def test_is_connection_lost_rejects_non_disconnect_errors(error: BaseException) -> None:
    assert not is_connection_lost(error)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "lost_error_factory",
    [
        pytest.param(_sqlalchemy_connection_does_not_exist, id="connection-reset"),
        pytest.param(
            lambda: _sqlalchemy_internal_client_error(
                InternalClientError("got result for unknown protocol state")
            ),
            id="internal-client-error",
        ),
    ],
)
@pytest.mark.parametrize(
    ("opener_kind", "rls_mode"),
    [
        pytest.param("request", config.RLSMode.OFF, id="request-off"),
        pytest.param("request", config.RLSMode.SHADOW, id="request-shadow"),
        pytest.param("request", config.RLSMode.ENFORCE, id="request-enforce"),
        pytest.param("bypass", config.RLSMode.ENFORCE, id="bypass"),
        pytest.param("auth", config.RLSMode.ENFORCE, id="auth"),
        pytest.param("tenant-org", config.RLSMode.OFF, id="tenant-org-off"),
        pytest.param("tenant-org", config.RLSMode.SHADOW, id="tenant-org-shadow"),
        pytest.param("tenant-org", config.RLSMode.ENFORCE, id="tenant-org-enforce"),
        pytest.param("serialized", config.RLSMode.ENFORCE, id="serialized-enforce"),
    ],
)
async def test_session_openers_retry_once_on_lost_connection(
    monkeypatch: pytest.MonkeyPatch,
    lost_error_factory: Any,
    opener_kind: str,
    rls_mode: config.RLSMode,
) -> None:
    sessions, events, factory = _make_session_factory()
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=org_id,
        user_id=user_id,
        service_id="tracecat-api",
    )

    fail_once = True
    set_rls_calls: list[tuple[AsyncMock, dict[str, Any]]] = []
    set_role_calls: list[AsyncMock] = []
    lock_guard_sessions: list[AsyncMock] = []

    async def fake_set_rls_context(session: AsyncMock, **kwargs: Any) -> None:
        nonlocal fail_once
        set_rls_calls.append((session, kwargs))
        if fail_once:
            fail_once = False
            raise lost_error_factory()

    async def fake_set_rls_context_from_role(session: AsyncMock) -> None:
        nonlocal fail_once
        set_role_calls.append(session)
        if fail_once:
            fail_once = False
            raise lost_error_factory()

    fake_engine = Mock()
    fake_engine.execution_options.return_value = fake_engine

    @contextlib.asynccontextmanager
    async def fake_hold_lock(
        _engine: object, _lock_key: int
    ) -> AsyncGenerator[object, None]:
        yield object()

    def fake_require_lock_holder(
        session: AsyncMock, _holder: object, _lock_key: int
    ) -> None:
        lock_guard_sessions.append(session)

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", factory)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", fake_set_rls_context)
    monkeypatch.setattr(
        "tracecat.db.engine.set_rls_context_from_role", fake_set_rls_context_from_role
    )
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: fake_engine)
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: fake_engine)
    monkeypatch.setattr("tracecat.db.engine.hold_pg_advisory_xact_lock", fake_hold_lock)
    monkeypatch.setattr(
        "tracecat.db.engine.require_lock_holder_on_commit", fake_require_lock_holder
    )
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", rls_mode)

    warnings, sink_id = _capture_warnings()
    token = ctx_role.set(role)
    try:
        if opener_kind == "request":
            cm: Any = get_async_session_context_manager()
        elif opener_kind == "bypass":
            cm = get_async_session_bypass_rls_context_manager()
        elif opener_kind == "auth":
            cm = get_async_session_auth_context_manager()
        elif opener_kind == "tenant-org":
            cm = get_async_session_tenant_context_manager(organization_id=org_id)
        else:
            cm = get_serialized_session(42)

        async with cm as yielded:
            assert len(sessions) == 2
            if opener_kind == "auth":
                assert isinstance(yielded, AuthSession)
                assert db_engine._ctx_auth_pool_session.get() is sessions[1]
                with pytest.raises(DatabasePoolAcquisitionOrderError):
                    await anext(get_async_session())
            else:
                assert yielded is sessions[1]
    finally:
        ctx_role.reset(token)
        logger.remove(sink_id)

    assert db_engine._ctx_auth_pool_session.get() is None
    assert events == [
        "enter:0",
        "invalidate:0",
        "exit:0",
        "enter:1",
        "exit:1",
    ]
    sessions[0].invalidate.assert_awaited_once()
    sessions[1].invalidate.assert_not_awaited()

    assert len(warnings) == 1
    rendered_warning = repr(warnings[0])
    assert str(org_id) not in rendered_warning
    assert str(workspace_id) not in rendered_warning
    assert str(user_id) not in rendered_warning
    assert "postgresql://" not in rendered_warning

    if opener_kind in ("request", "serialized") and rls_mode == config.RLSMode.ENFORCE:
        assert set_role_calls == [sessions[0], sessions[1]]
        if opener_kind == "serialized":
            assert lock_guard_sessions == [sessions[0], sessions[1]]
    elif opener_kind == "tenant-org" and rls_mode == config.RLSMode.ENFORCE:
        assert set_rls_calls[-1] == (
            sessions[1],
            {"org_id": org_id, "workspace_id": None},
        )
    elif opener_kind in ("bypass", "auth"):
        assert set_rls_calls[-1] == (
            sessions[1],
            {"org_id": None, "workspace_id": None, "user_id": None, "bypass": True},
        )
    else:
        assert set_rls_calls[-1] == (
            sessions[1],
            {
                "org_id": None,
                "workspace_id": None,
                "user_id": user_id,
                "bypass": True,
            },
        )


@pytest.mark.anyio
@pytest.mark.parametrize("fail_step", [1, 2, 3], ids=["step-1", "step-2", "step-3"])
async def test_tenant_workspace_session_retries_failure_on_any_setup_statement(
    monkeypatch: pytest.MonkeyPatch,
    fail_step: int,
) -> None:
    sessions, events, factory = _make_session_factory()
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    rls_calls_per_session: dict[int, list[dict[str, Any]]] = {0: [], 1: []}
    scalar_calls_per_session: dict[int, int] = {0: 0, 1: 0}
    step_counter = 0

    def session_index(session: AsyncMock) -> int:
        return sessions.index(session)

    async def fake_set_rls_context(session: AsyncMock, **kwargs: Any) -> None:
        nonlocal step_counter
        idx = session_index(session)
        rls_calls_per_session[idx].append(kwargs)
        step_counter += 1
        if idx == 0 and step_counter == fail_step:
            raise _sqlalchemy_internal_client_error(
                InternalClientError("got result for unknown protocol state")
            )

    def factory_with_scalar(*args: object, **kwargs: object) -> AsyncMock:
        session_cm = factory(*args, **kwargs)
        idx = len(sessions) - 1
        session = sessions[idx]

        async def fake_scalar(_stmt: object, params: dict[str, Any]) -> uuid.UUID:
            nonlocal step_counter
            assert params == {"workspace_id": workspace_id}
            scalar_calls_per_session[idx] += 1
            step_counter += 1
            if idx == 0 and step_counter == fail_step:
                raise _sqlalchemy_connection_does_not_exist()
            return org_id

        session.scalar = AsyncMock(side_effect=fake_scalar)
        return session_cm

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", factory_with_scalar)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", fake_set_rls_context)
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: object())
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)

    warnings, sink_id = _capture_warnings()
    try:
        async with get_async_session_tenant_context_manager(
            workspace_id=workspace_id
        ) as session:
            assert session is sessions[1]
    finally:
        logger.remove(sink_id)

    assert events == ["enter:0", "invalidate:0", "exit:0", "enter:1", "exit:1"]
    assert scalar_calls_per_session[1] == 1
    assert rls_calls_per_session[1] == [
        {"org_id": None, "workspace_id": workspace_id},
        {"org_id": org_id, "workspace_id": workspace_id},
    ]
    assert len(warnings) == 1
    assert str(org_id) not in repr(warnings[0])
    assert str(workspace_id) not in repr(warnings[0])


@pytest.mark.anyio
async def test_session_setup_failing_twice_raises_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, events, factory = _make_session_factory()
    first_error = _sqlalchemy_connection_does_not_exist()
    second_error = _sqlalchemy_internal_client_error(
        InternalClientError("got result for unknown protocol state")
    )
    set_context = AsyncMock(side_effect=[first_error, second_error])

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", factory)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", set_context)
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: object())
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: object())
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)

    warnings, sink_id = _capture_warnings()
    try:
        with pytest.raises(InternalError) as exc_info:
            async with get_async_session_context_manager():
                pytest.fail("Session should not yield after two setup failures")
    finally:
        logger.remove(sink_id)

    assert exc_info.value is second_error
    assert len(sessions) == 2
    assert events == [
        "enter:0",
        "invalidate:0",
        "exit:0",
        "enter:1",
        "invalidate:1",
        "exit:1",
    ]
    assert len(warnings) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            DBAPIError("SELECT 1", {}, InsufficientPrivilegeError("rls denied")),
            id="rls-denial",
        ),
        pytest.param(
            DBAPIError("SELECT 1", {}, QueryCanceledError("statement timeout")),
            id="statement-timeout",
        ),
        pytest.param(SQLAlchemyTimeoutError("pool timeout"), id="pool-timeout"),
        pytest.param(InvalidPasswordError("bad password"), id="auth-error"),
        pytest.param(
            _sqlalchemy_internal_client_error(
                OutdatedSchemaCacheError("schema changed")
            ),
            id="outdated-schema-cache",
        ),
        pytest.param(
            IntegrityError("INSERT", {}, Exception("duplicate")),
            id="integrity-error",
        ),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
async def test_session_setup_non_connection_lost_errors_do_not_retry(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    sessions, events, factory = _make_session_factory()
    set_context = AsyncMock(side_effect=error)

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", factory)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", set_context)
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: object())
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)

    warnings, sink_id = _capture_warnings()
    try:
        with pytest.raises(type(error)) as exc_info:
            async with get_async_session_context_manager():
                pytest.fail("Session should not yield on setup error")
    finally:
        logger.remove(sink_id)

    assert exc_info.value is error
    assert len(sessions) == 1
    assert events == ["enter:0", "exit:0"]
    sessions[0].invalidate.assert_not_awaited()
    assert warnings == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "opener_kind",
    ["request", "bypass", "auth", "tenant", "serialized"],
)
@pytest.mark.parametrize(
    "body_error_factory",
    [
        pytest.param(_sqlalchemy_connection_does_not_exist, id="lost-connection"),
        pytest.param(lambda: RuntimeError("caller failure"), id="runtime-error"),
    ],
)
async def test_caller_body_exception_never_triggers_retry(
    monkeypatch: pytest.MonkeyPatch,
    opener_kind: str,
    body_error_factory: Any,
) -> None:
    sessions, events, factory = _make_session_factory()
    set_context = AsyncMock()
    set_from_role = AsyncMock()
    fake_engine = Mock()
    fake_engine.execution_options.return_value = fake_engine

    @contextlib.asynccontextmanager
    async def fake_hold_lock(
        _engine: object, _lock_key: int
    ) -> AsyncGenerator[object, None]:
        yield object()

    monkeypatch.setattr("tracecat.db.engine.AsyncSession", factory)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context", set_context)
    monkeypatch.setattr("tracecat.db.engine.set_rls_context_from_role", set_from_role)
    monkeypatch.setattr("tracecat.db.engine.get_async_engine", lambda: fake_engine)
    monkeypatch.setattr("tracecat.db.engine.get_async_auth_engine", lambda: fake_engine)
    monkeypatch.setattr("tracecat.db.engine.hold_pg_advisory_xact_lock", fake_hold_lock)
    monkeypatch.setattr("tracecat.db.engine.require_lock_holder_on_commit", Mock())
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)

    body_error = body_error_factory()
    warnings, sink_id = _capture_warnings()
    try:
        if opener_kind == "request":
            cm: Any = get_async_session_context_manager()
        elif opener_kind == "bypass":
            cm = get_async_session_bypass_rls_context_manager()
        elif opener_kind == "auth":
            cm = get_async_session_auth_context_manager()
        elif opener_kind == "tenant":
            cm = get_async_session_tenant_context_manager(organization_id=uuid.uuid4())
        else:
            cm = get_serialized_session(42)

        with pytest.raises(type(body_error)) as exc_info:
            async with cm:
                raise body_error
    finally:
        logger.remove(sink_id)

    assert exc_info.value is body_error
    assert len(sessions) == 1
    assert events == ["enter:0", "exit:0"]
    assert warnings == []
    assert db_engine._ctx_auth_pool_session.get() is None
