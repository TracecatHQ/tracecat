"""Shared setup for change history tests: a person as an actor.

Plain helpers, not fixtures, so each test module declares the fixtures it
needs with these bodies.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import User, Workspace


async def create_user(session: AsyncSession, name: str) -> User:
    """A committed basic user with a unique email."""
    user = User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


def user_role(workspace: Workspace, user: User) -> Role:
    """The user's API role in the workspace, with every scope."""
    return Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=user.id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )
