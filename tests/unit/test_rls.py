"""Unit tests for RLS context management."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_engine
from tracecat.db.models import Workflow
from tracecat.db.rls import (
    _RLS_CONTEXT_INFO_KEY,
    RLS_BYPASS_OFF,
    RLS_BYPASS_ON,
    RLS_UNSET_VALUE,
    _RLSContext,
    require_rls_access,
    set_rls_context,
    set_rls_context_from_role,
    verify_rls_access,
)
from tracecat.exceptions import TracecatRLSViolationError


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for pure unit tests."""
    yield


def _assert_execute_params(
    session: AsyncMock,
    *,
    bypass: str,
    org_id: str,
    workspace_id: str,
    user_id: str,
) -> None:
    """Assert that RLS context is applied via one execute call with expected params."""
    session.execute.assert_called_once()
    params = session.execute.call_args[0][1]
    assert params["bypass"] == bypass
    assert params["org_id"] == org_id
    assert params["workspace_id"] == workspace_id
    assert params["user_id"] == user_id


@pytest.fixture
def mock_session() -> AsyncMock:
    """Create a mock async session."""
    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    return session


@pytest.fixture
def test_role() -> Role:
    """Create a test role with org and workspace."""
    return Role(
        type="user",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
    )


@pytest.fixture
def system_role() -> Role:
    """Create a system role without workspace."""
    return Role(
        type="service",
        workspace_id=None,
        organization_id=uuid.uuid4(),
        user_id=None,
        service_id="tracecat-api",
    )


@pytest.fixture
def superuser_role() -> Role:
    """Create a platform superuser role."""
    return Role(
        type="user",
        workspace_id=None,
        organization_id=None,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        is_platform_superuser=True,
    )


class TestSetRlsContext:
    """Tests for set_rls_context function."""

    @pytest.mark.anyio
    async def test_applies_context_when_mode_is_off(
        self, mock_session: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ):
        """set_rls_context should still apply GUCs when mode is off."""
        monkeypatch.setattr(
            "tracecat.db.rls.config.TRACECAT__RLS_MODE", config.RLSMode.OFF
        )

        org_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()

        await set_rls_context(
            mock_session,
            org_id=org_id,
            workspace_id=workspace_id,
            user_id=user_id,
        )

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_OFF,
            org_id=str(org_id),
            workspace_id=str(workspace_id),
            user_id=str(user_id),
        )

    @pytest.mark.anyio
    async def test_resets_tenant_context_for_none_values(self, mock_session: AsyncMock):
        """Test that None values reset tenant variables while bypass stays off."""
        await set_rls_context(
            mock_session,
            org_id=None,
            workspace_id=None,
            user_id=None,
        )

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_OFF,
            org_id=RLS_UNSET_VALUE,
            workspace_id=RLS_UNSET_VALUE,
            user_id=RLS_UNSET_VALUE,
        )

    @pytest.mark.anyio
    async def test_caches_context_even_when_apply_raises(
        self, mock_session: AsyncMock
    ) -> None:
        """Cached RLS context is restored in finally when execute raises."""
        org_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()
        mock_session.sync_session.info = {
            _RLS_CONTEXT_INFO_KEY: _RLSContext(
                org_id="stale", workspace_id=None, user_id=None, bypass=True
            )
        }
        mock_session.execute.side_effect = RuntimeError("db error")

        with pytest.raises(RuntimeError, match="db error"):
            await set_rls_context(
                mock_session,
                org_id=org_id,
                workspace_id=workspace_id,
                user_id=user_id,
                bypass=False,
            )

        assert mock_session.sync_session.info[_RLS_CONTEXT_INFO_KEY] == _RLSContext(
            org_id=str(org_id),
            workspace_id=str(workspace_id),
            user_id=str(user_id),
            bypass=False,
        )


class TestSetRlsContextFromRole:
    """Tests for set_rls_context_from_role function."""

    @pytest.mark.anyio
    async def test_applies_context_when_mode_is_off(
        self,
        mock_session: AsyncMock,
        test_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """set_rls_context_from_role should still apply GUCs when mode is off."""
        monkeypatch.setattr(
            "tracecat.db.rls.config.TRACECAT__RLS_MODE", config.RLSMode.OFF
        )

        await set_rls_context_from_role(mock_session, test_role)

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_OFF,
            org_id=str(test_role.organization_id),
            workspace_id=str(test_role.workspace_id),
            user_id=str(test_role.user_id),
        )

    @pytest.mark.anyio
    async def test_uses_provided_role(
        self,
        mock_session: AsyncMock,
        test_role: Role,
    ):
        """Test that provided role is used to set context."""
        await set_rls_context_from_role(mock_session, test_role)

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_OFF,
            org_id=str(test_role.organization_id),
            workspace_id=str(test_role.workspace_id),
            user_id=str(test_role.user_id),
        )

    @pytest.mark.anyio
    async def test_reads_from_ctx_role_when_no_role_provided(
        self,
        mock_session: AsyncMock,
        test_role: Role,
    ):
        """Test that ctx_role is used when no role is provided."""
        # Set ctx_role
        ctx_role.set(test_role)

        try:
            await set_rls_context_from_role(mock_session)

            _assert_execute_params(
                mock_session,
                bypass=RLS_BYPASS_OFF,
                org_id=str(test_role.organization_id),
                workspace_id=str(test_role.workspace_id),
                user_id=str(test_role.user_id),
            )
        finally:
            ctx_role.set(None)

    @pytest.mark.anyio
    async def test_sets_deny_default_when_no_role_available(
        self,
        mock_session: AsyncMock,
    ):
        """Test that no-role context sets bypass off and resets tenant IDs."""
        # Ensure ctx_role is None
        ctx_role.set(None)

        await set_rls_context_from_role(mock_session)

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_OFF,
            org_id=RLS_UNSET_VALUE,
            workspace_id=RLS_UNSET_VALUE,
            user_id=RLS_UNSET_VALUE,
        )

    @pytest.mark.anyio
    async def test_sets_bypass_for_platform_superuser(
        self,
        mock_session: AsyncMock,
        superuser_role: Role,
    ):
        """Test that platform superusers get explicit bypass context."""
        await set_rls_context_from_role(mock_session, superuser_role)

        _assert_execute_params(
            mock_session,
            bypass=RLS_BYPASS_ON,
            org_id=RLS_UNSET_VALUE,
            workspace_id=RLS_UNSET_VALUE,
            user_id=str(superuser_role.user_id),
        )


@pytest.mark.anyio
async def test_set_rls_context_executes_once_on_fresh_session(db: Any) -> None:
    """Initial set_rls_context must not fire set_config twice via after_begin."""
    _ = db
    engine = get_async_engine()
    set_config_calls: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "set_config(" in statement:
            set_config_calls.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _on_execute)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await set_rls_context(
                session,
                org_id=uuid.uuid4(),
                workspace_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
            )
            assert len(set_config_calls) == 1

            # Subsequent transactions after commit still reapply RLS once via after_begin.
            await session.commit()
            await session.execute(text("SELECT 1"))
            assert len(set_config_calls) == 2
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _on_execute)


async def _read_pg_rls_settings(
    session: AsyncSession,
) -> tuple[str, str, str, str]:
    row = (
        await session.execute(
            text(
                "SELECT "
                "current_setting('app.rls_bypass', true), "
                "current_setting('app.current_org_id', true), "
                "current_setting('app.current_workspace_id', true), "
                "current_setting('app.current_user_id', true)"
            )
        )
    ).one()
    return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""), str(row[3] or ""))


@pytest.mark.anyio
async def test_set_rls_context_deduplicates_identical_calls_in_same_transaction(
    db: Any,
) -> None:
    """Identical set_rls_context calls in one open transaction execute once."""
    _ = db
    engine = get_async_engine()
    set_config_calls: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "set_config(" in statement:
            set_config_calls.append(statement)

    org_a = uuid.uuid4()
    ws_a = uuid.uuid4()
    user_a = uuid.uuid4()
    org_b = uuid.uuid4()

    event.listen(engine.sync_engine, "before_cursor_execute", _on_execute)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            # First call opens transaction and applies context.
            await set_rls_context(
                session, org_id=org_a, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 1

            # Identical call in the same open transaction is skipped.
            await set_rls_context(
                session, org_id=org_a, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 1
            assert await _read_pg_rls_settings(session) == (
                RLS_BYPASS_OFF,
                str(org_a),
                str(ws_a),
                str(user_a),
            )

            # Changing any field executes set_config immediately.
            await set_rls_context(
                session, org_id=org_b, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 2
            assert await _read_pg_rls_settings(session) == (
                RLS_BYPASS_OFF,
                str(org_b),
                str(ws_a),
                str(user_a),
            )

            # After commit, a new transaction MUST apply set_config again.
            await session.commit()
            await set_rls_context(
                session, org_id=org_b, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 3

            # After rollback, a new transaction MUST apply set_config again.
            await session.rollback()
            await set_rls_context(
                session, org_id=org_b, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 4

            # After commit + after_begin reapply via a query, identical call dedups.
            await session.commit()
            await session.execute(text("SELECT 1"))
            assert len(set_config_calls) == 5
            await set_rls_context(
                session, org_id=org_b, workspace_id=ws_a, user_id=user_a, bypass=False
            )
            assert len(set_config_calls) == 5
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _on_execute)


@pytest.mark.anyio
async def test_set_rls_context_reapplies_after_savepoint_rollback(db: Any) -> None:
    """Savepoint rollback reverts PostgreSQL set_config; dedup must never skip reapply."""
    _ = db
    engine = get_async_engine()
    org_a = uuid.uuid4()
    ws_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_b = uuid.uuid4()
    user_id = uuid.uuid4()

    async with AsyncSession(engine, expire_on_commit=False) as session:
        # Direction 1 (security-critical): outer bypass=True -> savepoint tenant
        # scope (bypass=False) -> savepoint rollback reverts PG to bypass=True ->
        # subsequent tenant scope call MUST NOT be skipped!
        await set_rls_context(
            session, org_id=None, workspace_id=None, user_id=user_id, bypass=True
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_ON,
            "",
            "",
            str(user_id),
        )

        with pytest.raises(RuntimeError, match="abort savepoint"):
            async with session.begin_nested():
                await set_rls_context(
                    session,
                    org_id=org_a,
                    workspace_id=ws_a,
                    user_id=user_id,
                    bypass=False,
                )
                assert await _read_pg_rls_settings(session) == (
                    RLS_BYPASS_OFF,
                    str(org_a),
                    str(ws_a),
                    str(user_id),
                )
                raise RuntimeError("abort savepoint")

        # PostgreSQL reverted set_config(..., true) back to outer bypass=True.
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_ON,
            "",
            "",
            str(user_id),
        )

        # Calling the same tenant-scoped context again MUST execute and enforce RLS.
        await set_rls_context(
            session, org_id=org_a, workspace_id=ws_a, user_id=user_id, bypass=False
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_a),
            str(ws_a),
            str(user_id),
        )

        # Direction 2: outer tenant A -> savepoint tenant B -> savepoint rollback ->
        # calling tenant B again MUST execute and switch PostgreSQL to tenant B.
        with pytest.raises(RuntimeError, match="abort savepoint 2"):
            async with session.begin_nested():
                await set_rls_context(
                    session,
                    org_id=org_b,
                    workspace_id=ws_b,
                    user_id=user_id,
                    bypass=False,
                )
                raise RuntimeError("abort savepoint 2")

        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_a),
            str(ws_a),
            str(user_id),
        )
        await set_rls_context(
            session, org_id=org_b, workspace_id=ws_b, user_id=user_id, bypass=False
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_b),
            str(ws_b),
            str(user_id),
        )

        # Direction 3: raw savepoint-scoped bypass (managed_sns / managed_resources
        # pattern) clears the applied marker on savepoint exit so subsequent
        # set_rls_context calls execute cleanly.
        savepoint = await session.begin_nested()
        try:
            await session.execute(
                text(f"SELECT set_config('app.rls_bypass', '{RLS_BYPASS_ON}', true)")
            )
            assert (await _read_pg_rls_settings(session))[0] == RLS_BYPASS_ON
        finally:
            await savepoint.rollback()
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_b),
            str(ws_b),
            str(user_id),
        )
        await set_rls_context(
            session, org_id=org_b, workspace_id=ws_b, user_id=user_id, bypass=False
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_b),
            str(ws_b),
            str(user_id),
        )

        # Direction 4: even a top-level raw set_config (literal or parameterized)
        # invalidates the applied-context marker via do_orm_execute so a subsequent
        # identical set_rls_context re-executes and restores bypass=off in Postgres.
        await session.execute(
            text(f"SELECT set_config('app.rls_bypass', '{RLS_BYPASS_ON}', true)")
        )
        assert (await _read_pg_rls_settings(session))[0] == RLS_BYPASS_ON
        await set_rls_context(
            session, org_id=org_b, workspace_id=ws_b, user_id=user_id, bypass=False
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_b),
            str(ws_b),
            str(user_id),
        )

        await session.execute(
            text("SELECT set_config(:name, :value, true)"),
            {"name": "app.rls_bypass", "value": RLS_BYPASS_ON},
        )
        assert (await _read_pg_rls_settings(session))[0] == RLS_BYPASS_ON
        await set_rls_context(
            session, org_id=org_b, workspace_id=ws_b, user_id=user_id, bypass=False
        )
        assert await _read_pg_rls_settings(session) == (
            RLS_BYPASS_OFF,
            str(org_b),
            str(ws_b),
            str(user_id),
        )

        # Direction 5: raw set_config as the FIRST statement after commit/rollback
        # triggers autobegin -> after_begin (which sets the applied marker) before
        # running the raw write. The do_orm_execute finally hook must clear the
        # marker AFTER execution so subsequent set_rls_context restores bypass=off.
        for end_txn in (session.commit, session.rollback):
            for stmt, params in (
                (
                    text(
                        f"SELECT set_config('app.rls_bypass', '{RLS_BYPASS_ON}', true)"
                    ),
                    None,
                ),
                (
                    text("SELECT set_config(:name, :value, true)"),
                    {"name": "app.rls_bypass", "value": RLS_BYPASS_ON},
                ),
            ):
                await end_txn()
                await session.execute(stmt, params)
                assert (await _read_pg_rls_settings(session))[0] == RLS_BYPASS_ON
                await set_rls_context(
                    session,
                    org_id=org_b,
                    workspace_id=ws_b,
                    user_id=user_id,
                    bypass=False,
                )
                assert await _read_pg_rls_settings(session) == (
                    RLS_BYPASS_OFF,
                    str(org_b),
                    str(ws_b),
                    str(user_id),
                )


class TestVerifyAndRequireRlsAccess:
    """Verify _RlsModel protocol compatibility and runtime behavior."""

    @pytest.mark.anyio
    async def test_verify_rls_access_accepts_model_class(self) -> None:
        mock_session = AsyncMock(spec=AsyncSession)
        result = MagicMock()
        result.scalar_one_or_none.return_value = object()
        mock_session.execute.return_value = result

        assert await verify_rls_access(mock_session, Workflow, uuid.uuid4()) is True
        mock_session.execute.assert_awaited_once()

    @pytest.mark.anyio
    async def test_require_rls_access_raises_on_missing_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)
        mock_session = AsyncMock(spec=AsyncSession)
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = result

        with pytest.raises(TracecatRLSViolationError) as exc_info:
            await require_rls_access(
                mock_session, Workflow, uuid.uuid4(), operation="read"
            )
        assert exc_info.value.table == Workflow.__tablename__
