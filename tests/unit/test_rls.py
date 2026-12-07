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
from tracecat.db.rls import (
    _RLS_CONTEXT_INFO_KEY,  # pyright: ignore[reportPrivateUsage]
    RLS_BYPASS_OFF,
    RLS_BYPASS_ON,
    RLS_UNSET_VALUE,
    _RLSContext,  # pyright: ignore[reportPrivateUsage]
    set_rls_context,
    set_rls_context_from_role,
)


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
