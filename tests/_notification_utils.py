"""Helpers for notification tests."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests._forms_utils import create_org_user
from tracecat.authz.membership import ensure_member
from tracecat.authz.seeding import seed_system_scopes
from tracecat.db.models import Role as DBRole
from tracecat.db.models import RoleScope, Scope, User, UserRoleAssignment, Workspace

READ_SCOPES = frozenset({"workspace:read", "case:read", "workflow:read", "agent:read"})
INTAKE_SCOPES = frozenset({"form:read", "form:submit"})


async def create_workspace_member(
    session: AsyncSession,
    workspace: Workspace,
    *,
    scopes: frozenset[str] = READ_SCOPES,
) -> User:
    """Create a user who is a member of ``workspace`` holding exactly ``scopes``."""
    user = await create_org_user(
        session,
        workspace.organization_id,
        email=f"notify-{uuid.uuid4().hex[:8]}@example.com",
    )
    role = DBRole(
        name=f"notify-{uuid.uuid4().hex[:8]}",
        slug=None,
        description=None,
        organization_id=workspace.organization_id,
    )
    session.add(role)
    await session.flush()
    await seed_system_scopes(session)
    for scope in await session.scalars(select(Scope).where(Scope.name.in_(scopes))):
        session.add(RoleScope(role_id=role.id, scope_id=scope.id))
    await ensure_member(session, workspace.organization_id, user.id)
    session.add(
        UserRoleAssignment(
            organization_id=workspace.organization_id,
            user_id=user.id,
            workspace_id=workspace.id,
            role_id=role.id,
        )
    )
    await session.flush()
    return user
