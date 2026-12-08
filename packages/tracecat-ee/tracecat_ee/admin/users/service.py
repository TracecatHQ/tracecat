from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped

from tracecat.audit.logger import audit_log
from tracecat.auth.mfa.policy import invalidate_user_credentials_cache
from tracecat.auth.schemas import UserCreate, UserRole
from tracecat.auth.users import get_user_db_context, get_user_manager_context
from tracecat.cases.user_removal import record_user_unassigned
from tracecat.db.errors import is_unique_violation
from tracecat.db.locks import lock_mcp_refresh_token_users
from tracecat.db.models import (
    AccessToken,
    Approval,
    LegacyMembership,
    User,
    UserRoleAssignment,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.organization.management import (
    ensure_single_tenant_user_defaults_for_session,
    invalidate_single_tenant_user_defaults_cache,
)
from tracecat.service import BasePlatformService
from tracecat_ee.cases.views.ownership import delete_personal_case_views
from tracecat_ee.views.service import delete_personal_views

from .schemas import AdminUserCreate, AdminUserRead


class AdminUserService(BasePlatformService):
    """Platform-level user management."""

    service_name = "admin_user"

    @audit_log(resource_type="user", action="create")
    async def create_user(self, params: AdminUserCreate) -> AdminUserRead:
        """Create a platform-level user."""
        async with get_user_db_context(self.session) as user_db:
            async with get_user_manager_context(user_db) as user_manager:
                user_create = UserCreate(email=params.email, password=params.password)
                await user_manager.validate_password(params.password, user_create)
                hashed_password = user_manager.password_helper.hash(params.password)

        user = User(
            email=params.email,
            hashed_password=hashed_password,
            is_active=True,
            is_superuser=params.is_superuser,
            is_verified=True,
            first_name=params.first_name,
            last_name=params.last_name,
            role=UserRole.BASIC,
        )
        self.session.add(user)
        try:
            await self.session.flush()
            await ensure_single_tenant_user_defaults_for_session(
                session=self.session,
                user_id=user.id,
                is_superuser=user.is_superuser,
                allow_new_members=True,
            )
            await self.session.commit()
            invalidate_single_tenant_user_defaults_cache(user.id)
        except IntegrityError as e:
            await self.session.rollback()
            if not is_unique_violation(e, "ix_user_email", "ix_user_email_lower"):
                raise
            raise ValueError(f"User with email {params.email} already exists") from e

        await self.session.refresh(user)

        return AdminUserRead.model_validate(user)

    async def list_users(self) -> Sequence[AdminUserRead]:
        """List all users."""
        stmt = select(User).order_by(cast(Mapped[str], User.email).asc())
        result = await self.session.execute(stmt)
        return AdminUserRead.list_adapter().validate_python(result.scalars().all())

    async def get_user(self, user_id: uuid.UUID) -> AdminUserRead:
        """Get user by ID."""
        stmt = select(User).where(cast(Mapped[uuid.UUID], User.id) == user_id)
        result = await self.session.execute(stmt)
        user = result.scalar_one_or_none()
        if not user:
            raise ValueError(f"User {user_id} not found")
        return AdminUserRead.model_validate(user)

    @audit_log(resource_type="user", action="promote", resource_id_attr="user_id")
    async def promote_superuser(self, user_id: uuid.UUID) -> AdminUserRead:
        """Promote a user to superuser."""
        stmt = select(User).where(cast(Mapped[uuid.UUID], User.id) == user_id)
        result = await self.session.execute(stmt)
        user = result.scalar_one_or_none()
        if not user:
            raise ValueError(f"User {user_id} not found")

        if user.is_superuser:
            raise ValueError(f"User {user_id} is already a superuser")

        user.is_superuser = True
        await ensure_single_tenant_user_defaults_for_session(
            session=self.session,
            user_id=user.id,
            is_superuser=user.is_superuser,
            allow_new_members=True,
        )
        await self.session.commit()
        invalidate_single_tenant_user_defaults_cache(user.id)
        await self.session.refresh(user)
        return AdminUserRead.model_validate(user)

    @audit_log(resource_type="user", action="demote", resource_id_attr="user_id")
    async def demote_superuser(
        self, user_id: uuid.UUID, current_user_id: uuid.UUID
    ) -> AdminUserRead:
        """Remove superuser status from a user."""
        # Safety: cannot demote yourself
        if user_id == current_user_id:
            raise ValueError("Cannot demote yourself")

        stmt = select(User).where(cast(Mapped[uuid.UUID], User.id) == user_id)
        result = await self.session.execute(stmt)
        user = result.scalar_one_or_none()
        if not user:
            raise ValueError(f"User {user_id} not found")

        if not user.is_superuser:
            raise ValueError(f"User {user_id} is not a superuser")

        # Safety: cannot demote last superuser
        count_stmt = (
            select(func.count())
            .select_from(User)
            .where(cast(Mapped[bool], User.is_superuser) == True)  # noqa: E712
        )
        count_result = await self.session.execute(count_stmt)
        superuser_count = count_result.scalar_one()

        if superuser_count <= 1:
            raise ValueError("Cannot demote the last superuser")

        user.is_superuser = False
        await self.session.commit()
        invalidate_single_tenant_user_defaults_cache(user.id)
        await self.session.refresh(user)
        return AdminUserRead.model_validate(user)

    @audit_log(resource_type="user", action="delete", resource_id_attr="user_id")
    async def delete_user(self, user_id: uuid.UUID, current_user_id: uuid.UUID) -> None:
        """Delete a global platform user and clear blocking dependencies.

        This is intentionally a platform/global delete, unlike org member removal.
        It revokes app sessions, removes workspace memberships that do not cascade
        at the DB layer, clears nullable user references that lack ON DELETE SET
        NULL, and then deletes the User row so DB cascades handle the rest.
        """
        if user_id == current_user_id:
            raise ValueError("Cannot delete yourself")

        stmt = select(User).where(cast(Mapped[uuid.UUID], User.id) == user_id)
        result = await self.session.execute(stmt)
        user = result.scalar_one_or_none()
        if not user:
            raise TracecatNotFoundError(f"User {user_id} not found")

        if user.is_superuser:
            count_stmt = (
                select(func.count())
                .select_from(User)
                .where(cast(Mapped[bool], User.is_superuser) == True)  # noqa: E712
            )
            count_result = await self.session.execute(count_stmt)
            superuser_count = count_result.scalar_one()
            if superuser_count <= 1:
                raise ValueError("Cannot delete the last superuser")

        # The user delete cascades to refresh tokens and memberships. Take the
        # MCP token lock before any write so it precedes every row lock, as
        # member removal and token rotation do.
        await lock_mcp_refresh_token_users(self.session, [user_id])
        await self.session.execute(
            delete(AccessToken).where(
                cast(Mapped[uuid.UUID], AccessToken.user_id) == user_id
            )
        )
        # Membership is derived, so removing the assignments delists the user.
        # Rows left in the legacy table would block the user delete (FK).
        await self.session.execute(
            delete(LegacyMembership).where(LegacyMembership.user_id == user_id)
        )
        await self.session.execute(
            delete(UserRoleAssignment).where(UserRoleAssignment.user_id == user_id)
        )
        await self.session.execute(
            update(Approval)
            .where(Approval.approved_by == user_id)
            .values(approved_by=None)
        )
        await delete_personal_case_views(self.session, user_id)
        await delete_personal_views(self.session, user_id)
        await record_user_unassigned(self.session, user_id, actor_id=current_user_id)

        await self.session.delete(user)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            raise ValueError(
                "Cannot delete user because related records still reference them"
            ) from e
        invalidate_user_credentials_cache(user_id)
        invalidate_single_tenant_user_defaults_cache(user_id)
