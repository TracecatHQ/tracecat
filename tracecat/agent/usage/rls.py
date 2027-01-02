"""Savepoint-scoped RLS helper for org-level reads of workspace-scoped tables."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.tenant_rls import RLS_BYPASS_ON, RLS_BYPASS_VAR


@asynccontextmanager
async def org_rls_read_scope(session: AsyncSession, role: Role) -> AsyncIterator[None]:
    """Run one tenant-validated org read under savepoint-scoped RLS bypass.

    Workspace-scoped tables such as ``agent_preset`` and ``agent_session`` hide
    all rows when an organization-level caller has no ``app.current_workspace_id``.
    Enabling ``app.rls_bypass`` inside a savepoint and rolling that savepoint
    back on exit makes Postgres undo the GUC atomically without opening a second
    pool connection or leaking bypass to subsequent statements. Callers must
    enforce org-level RBAC before entering and filter every query by
    ``organization_id``.
    """
    if role.workspace_id is not None:
        yield
        return
    savepoint = await session.begin_nested()
    try:
        await session.execute(
            sa.text("SELECT set_config(:name, :value, true)"),
            {"name": RLS_BYPASS_VAR, "value": RLS_BYPASS_ON},
        )
        yield
    finally:
        await savepoint.rollback()
