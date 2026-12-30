from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import (
    CompoundSelect,
    String,
    Uuid,
    cast,
    delete,
    exists,
    func,
    null,
    or_,
    select,
    type_coerce,
    union_all,
)
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from tracecat.auth.mfa.policy import users_with_credentials
from tracecat.auth.types import Role
from tracecat.authz.controls import ensure_can_grant_scopes, has_scope, require_scope
from tracecat.authz.membership import (
    lock_role_changes,
)
from tracecat.authz.scopes import (
    ORG_MEMBER_FLOOR_SCOPES,
    ORG_MEMBER_ROLE_SLUG,
    is_org_level_role,
)
from tracecat.contexts import ctx_role
from tracecat.db.engine import SupportsExecute
from tracecat.db.models import (
    Group,
    GroupRoleAssignment,
    Membership,
    OrganizationMembership,
    RoleScope,
    Scope,
    User,
    UserRoleAssignment,
    Workspace,
    _role_paths,
    effective_group_members,
)
from tracecat.db.models import Role as DBRole
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, UserID, WorkspaceID
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseService
from tracecat.workspaces.schemas import (
    WorkspaceAssignee,
    WorkspaceMember,
    WorkspaceMembershipCreate,
)

# Mirrors `_is_org_admin_via_rbac` in `tracecat/auth/credentials.py` and
# `AgentPresetApproverService._options` in `tracecat/agent/preset/approvers.py`.
_ORG_ADMIN_SCOPE = "org:member:invite"


def effective_role_ids(
    user_id: UserID,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
) -> CompoundSelect:
    """Select the ids of roles a user holds here, directly or through a group.

    Org-wide grants count everywhere; workspace grants only in ``workspace_id``.
    """
    user_workspace_condition = (
        or_(
            UserRoleAssignment.workspace_id.is_(None),
            UserRoleAssignment.workspace_id == workspace_id,
        )
        if workspace_id is not None
        else UserRoleAssignment.workspace_id.is_(None)
    )
    group_workspace_condition = (
        or_(
            GroupRoleAssignment.workspace_id.is_(None),
            GroupRoleAssignment.workspace_id == workspace_id,
        )
        if workspace_id is not None
        else GroupRoleAssignment.workspace_id.is_(None)
    )
    user_roles = select(UserRoleAssignment.role_id).where(
        UserRoleAssignment.user_id == user_id,
        UserRoleAssignment.organization_id == organization_id,
        user_workspace_condition,
    )
    # Manual and IdP members inherit the same group roles.
    group_roles = (
        select(GroupRoleAssignment.role_id)
        .join(
            effective_group_members,
            effective_group_members.c.group_id == GroupRoleAssignment.group_id,
        )
        .where(
            effective_group_members.c.user_id == user_id,
            GroupRoleAssignment.organization_id == organization_id,
            group_workspace_condition,
        )
    )
    return user_roles.union(group_roles)


async def query_effective_scopes(
    session: SupportsExecute,
    user_id: UserID,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
) -> frozenset[str]:
    """Read a user's effective scopes from live database state.

    Uncached. Use for authorization decisions that must not act on a stale
    snapshot, such as scope-ceiling checks on role grants.
    """
    role_scopes = (
        select(Scope.name)
        .join(RoleScope, RoleScope.scope_id == Scope.id)
        .where(
            RoleScope.role_id.in_(
                effective_role_ids(user_id, organization_id, workspace_id)
            )
        )
    )

    # Presence alone carries a scope floor; same statement as the role paths so
    # a concurrent removal is never read half-applied.
    floor_scopes = select(func.unnest(pg_array(sorted(ORG_MEMBER_FLOOR_SCOPES)))).where(
        exists().where(
            OrganizationMembership.user_id == user_id,
            OrganizationMembership.organization_id == organization_id,
        )
    )
    combined = role_scopes.union(floor_scopes)
    result = await session.execute(combined)
    return frozenset(result.scalars().all())


async def query_effective_scopes_by_workspace(
    session: SupportsExecute,
    user_id: UserID,
    organization_id: OrganizationID,
    workspace_ids: Sequence[WorkspaceID],
) -> dict[WorkspaceID, frozenset[str]]:
    """Read a user's effective scopes in each of several workspaces at once.

    One query, where calling ``query_effective_scopes`` per workspace runs
    one each. Each workspace gets what ``query_effective_scopes`` returns for
    it; keep the two in step. Uncached.
    """
    in_workspaces = [None, *workspace_ids]
    user_scopes = (
        select(UserRoleAssignment.workspace_id, Scope.name)
        .join(RoleScope, RoleScope.scope_id == Scope.id)
        .join(DBRole, DBRole.id == RoleScope.role_id)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == user_id,
            UserRoleAssignment.organization_id == organization_id,
            or_(
                UserRoleAssignment.workspace_id.is_(None),
                UserRoleAssignment.workspace_id.in_(workspace_ids),
            ),
        )
    )
    group_scopes = (
        select(GroupRoleAssignment.workspace_id, Scope.name)
        .join(RoleScope, RoleScope.scope_id == Scope.id)
        .join(DBRole, DBRole.id == RoleScope.role_id)
        .join(GroupRoleAssignment, GroupRoleAssignment.role_id == DBRole.id)
        .join(
            effective_group_members,
            effective_group_members.c.group_id == GroupRoleAssignment.group_id,
        )
        .where(
            effective_group_members.c.user_id == user_id,
            GroupRoleAssignment.organization_id == organization_id,
            or_(
                GroupRoleAssignment.workspace_id.is_(None),
                GroupRoleAssignment.workspace_id.in_(workspace_ids),
            ),
        )
    )
    # The membership floor applies in every workspace.
    floor_scopes = select(
        cast(null(), UserRoleAssignment.workspace_id.type),
        func.unnest(pg_array(sorted(ORG_MEMBER_FLOOR_SCOPES))),
    ).where(
        exists().where(
            OrganizationMembership.user_id == user_id,
            OrganizationMembership.organization_id == organization_id,
        )
    )
    result = await session.execute(user_scopes.union(group_scopes, floor_scopes))
    scopes: dict[WorkspaceID | None, set[str]] = {key: set() for key in in_workspaces}
    for workspace_id, name in result.tuples().all():
        scopes[workspace_id].add(name)
    org_wide = scopes[None]
    return {
        workspace_id: frozenset(org_wide | scopes[workspace_id])
        for workspace_id in workspace_ids
    }


async def query_effective_scopes_by_user(
    session: SupportsExecute,
    user_ids: Sequence[UserID],
    organization_id: OrganizationID,
    workspace_id: WorkspaceID,
) -> dict[UserID, frozenset[str]]:
    """Read several users' effective scopes in one workspace at once.

    One query, where calling ``query_effective_scopes`` per user runs one
    each. Each user gets what ``query_effective_scopes`` returns for them;
    keep the two in step. Uncached.
    """
    if not user_ids:
        return {}
    user_scopes = (
        select(UserRoleAssignment.user_id, Scope.name)
        .join(RoleScope, RoleScope.scope_id == Scope.id)
        .join(DBRole, DBRole.id == RoleScope.role_id)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id.in_(user_ids),
            UserRoleAssignment.organization_id == organization_id,
            or_(
                UserRoleAssignment.workspace_id.is_(None),
                UserRoleAssignment.workspace_id == workspace_id,
            ),
        )
    )
    group_scopes = (
        select(effective_group_members.c.user_id, Scope.name)
        .join(RoleScope, RoleScope.scope_id == Scope.id)
        .join(DBRole, DBRole.id == RoleScope.role_id)
        .join(GroupRoleAssignment, GroupRoleAssignment.role_id == DBRole.id)
        .join(
            effective_group_members,
            effective_group_members.c.group_id == GroupRoleAssignment.group_id,
        )
        .where(
            effective_group_members.c.user_id.in_(user_ids),
            GroupRoleAssignment.organization_id == organization_id,
            or_(
                GroupRoleAssignment.workspace_id.is_(None),
                GroupRoleAssignment.workspace_id == workspace_id,
            ),
        )
    )
    # The membership floor applies to every org member.
    floor_scopes = select(
        OrganizationMembership.user_id,
        func.unnest(pg_array(sorted(ORG_MEMBER_FLOOR_SCOPES))),
    ).where(
        OrganizationMembership.user_id.in_(user_ids),
        OrganizationMembership.organization_id == organization_id,
    )
    result = await session.execute(user_scopes.union(group_scopes, floor_scopes))
    scopes: dict[UserID, set[str]] = {user_id: set() for user_id in user_ids}
    for user_id, name in result.tuples().all():
        scopes.setdefault(user_id, set()).add(name)
    return {user_id: frozenset(names) for user_id, names in scopes.items()}


async def resolve_granter_scopes(
    session: AsyncSession, granter: Role
) -> frozenset[str]:
    """Read the granter's scopes from live state for a grant decision.

    ``Role.scopes`` is a per-request snapshot backed by a TTL cache, so a
    just-demoted user can still carry privileged scopes there. Grant ceilings
    must not be decided from that snapshot.
    """
    if granter.user_id is None or granter.organization_id is None:
        return granter.scopes or frozenset()
    return await query_effective_scopes(
        session, granter.user_id, granter.organization_id, granter.workspace_id
    )


async def workspace_membership_exists(
    session: SupportsExecute,
    *,
    user_id: UserID,
    workspace_id: WorkspaceID,
) -> bool:
    """Check whether a user holds any role path into a workspace.

    Reads the role-path union directly, so arms added to ``_role_paths`` are
    covered without changing this helper.

    Args:
        session: Session used to run the existence query.
        user_id: User whose presence is being checked.
        workspace_id: Workspace the user must hold a role path into.

    Returns:
        True if at least one role path grants the user presence there.
    """
    stmt = select(
        exists(
            select(1)
            .select_from(_role_paths)
            .where(
                _role_paths.c.user_id == user_id,
                _role_paths.c.workspace_id == workspace_id,
            )
        )
    )
    return bool((await session.execute(stmt)).scalar_one())


def _assignable_user_ids_query(
    workspace_id: WorkspaceID, *, user_id: UserID | None = None
) -> CompoundSelect:
    """Select user IDs assignable to work in ``workspace_id``.

    Covers workspace members (via ``_role_paths``) plus users holding an
    org-wide role carrying ``org:member:invite`` in the workspace's
    organization (directly or through a group, matching ``effective_role_ids``
    and ``_is_org_admin_via_rbac``).
    """
    org_admin_roles = (
        select(RoleScope.role_id)
        .join(Scope, Scope.id == RoleScope.scope_id)
        .where(
            Scope.organization_id.is_(None),
            Scope.name == _ORG_ADMIN_SCOPE,
        )
    )
    workspace_members = select(
        type_coerce(_role_paths.c.user_id, Uuid).label("user_id")
    ).where(_role_paths.c.workspace_id == workspace_id)
    direct_org_admins = (
        select(type_coerce(UserRoleAssignment.user_id, Uuid).label("user_id"))
        .join(
            Workspace,
            Workspace.organization_id == UserRoleAssignment.organization_id,
        )
        .where(
            Workspace.id == workspace_id,
            UserRoleAssignment.workspace_id.is_(None),
            UserRoleAssignment.role_id.in_(org_admin_roles),
        )
    )
    group_org_admins = (
        select(type_coerce(effective_group_members.c.user_id, Uuid).label("user_id"))
        .join(
            GroupRoleAssignment,
            GroupRoleAssignment.group_id == effective_group_members.c.group_id,
        )
        .join(
            Workspace,
            Workspace.organization_id == GroupRoleAssignment.organization_id,
        )
        .where(
            Workspace.id == workspace_id,
            GroupRoleAssignment.workspace_id.is_(None),
            GroupRoleAssignment.role_id.in_(org_admin_roles),
        )
    )
    if user_id is not None:
        workspace_members = workspace_members.where(_role_paths.c.user_id == user_id)
        direct_org_admins = direct_org_admins.where(
            UserRoleAssignment.user_id == user_id
        )
        group_org_admins = group_org_admins.where(
            effective_group_members.c.user_id == user_id
        )
    return union_all(workspace_members, direct_org_admins, group_org_admins)


async def is_assignable_to_workspace(
    session: SupportsExecute,
    *,
    user_id: UserID,
    workspace_id: WorkspaceID,
) -> bool:
    """Check whether an active user may be assigned to cases or tasks here.

    Returns True when the user is active and either holds a workspace role
    path (``workspace_membership_exists``) or holds an org-wide role with
    ``org:member:invite`` in the workspace's organization, directly or via a
    group.

    Args:
        session: Session used to run the existence query.
        user_id: Candidate assignee user ID.
        workspace_id: Workspace where the case or task lives.

    Returns:
        True if the user is active and assignable in ``workspace_id``.
    """
    users = User.__table__.c
    assignable = _assignable_user_ids_query(workspace_id, user_id=user_id).subquery(
        "assignable_user_ids"
    )
    stmt = select(
        exists(
            select(1)
            .select_from(User.__table__)
            .where(
                users.id == user_id,
                users.is_active.is_(True),
                exists(select(1).select_from(assignable)),
            )
        )
    )
    return bool((await session.execute(stmt)).scalar_one())


async def resolve_grantable_role(
    session: AsyncSession,
    granter: Role,
    organization_id: OrganizationID,
    role_id: UUID,
) -> DBRole:
    """Resolve a role for a durable grant, enforcing the scope ceiling.

    The single entry point for role grants. Validates existence and
    organization ownership, loads the role's scopes, and rejects grants
    exceeding the granter's own scopes.

    Raises:
        TracecatNotFoundError: If the role is missing or owned by another org.
        TracecatAuthorizationError: If the role carries scopes the granter lacks.
    """
    return await _resolve_grantable(
        session, granter, organization_id, DBRole.id == role_id, "Role not found"
    )


def ensure_role_fits_scope(role: DBRole, workspace_id: WorkspaceID | None) -> None:
    """Reject an organization role granted on a single workspace.

    A workspace role granted org-wide applies in every workspace.

    Args:
        role: Role with ``scopes`` loaded.
        workspace_id: Target workspace, or None for an org-wide grant.

    Raises:
        TracecatValidationError: If an org-level role targets a workspace.
    """
    if workspace_id is not None and is_org_level_role(
        scope.name for scope in role.scopes
    ):
        raise TracecatValidationError(
            f"{role.name} is an organization role and can only be assigned organization-wide"
        )


async def resolve_grantable_role_by_slug(
    session: AsyncSession,
    granter: Role,
    organization_id: OrganizationID,
    slug: str,
) -> DBRole:
    """Resolve a preset role by slug for a durable grant, enforcing the ceiling."""
    return await _resolve_grantable(
        session,
        granter,
        organization_id,
        DBRole.slug == slug,
        f"Role not found: {slug}",
    )


async def _resolve_grantable(
    session: AsyncSession,
    granter: Role,
    organization_id: OrganizationID,
    selector: ColumnElement[bool],
    not_found_message: str,
) -> DBRole:
    """Load a role with its scopes in one query, then apply the ceiling."""
    stmt = (
        select(DBRole)
        .where(DBRole.organization_id == organization_id, selector)
        .options(selectinload(DBRole.scopes))
    )
    role = (await session.execute(stmt)).scalar_one_or_none()
    if role is None:
        raise TracecatNotFoundError(not_found_message)
    if role.slug == ORG_MEMBER_ROLE_SLUG:
        raise TracecatValidationError("organization-member is granted implicitly")

    if not granter.is_platform_superuser:
        granter_scopes = await resolve_granter_scopes(session, granter)
        ensure_can_grant_scopes(granter_scopes, [scope.name for scope in role.scopes])
    return role


class MembershipService(BaseService):
    """Manage workspace memberships.

    This service optionally accepts a role for authorization-controlled methods
    (like add/update/delete membership). Methods used during the auth flow
    (like get_membership) don't require a role.
    """

    service_name = "membership"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session)
        self.role = role or ctx_role.get()

    async def list_memberships(self, workspace_id: WorkspaceID) -> Sequence[Membership]:
        """List all workspace memberships."""
        statement = select(Membership).where(Membership.workspace_id == workspace_id)
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def list_workspace_members(
        self, workspace_id: WorkspaceID
    ) -> list[WorkspaceMember]:
        """List workspace members with the role each holds there."""
        paths = _role_paths
        # One row per member; a workspace grant wins over an org-wide one, and a
        # direct grant over a group one.
        statement = (
            select(User, DBRole.name, paths.c.via_group)
            .select_from(paths)
            .join(User, User.id == paths.c.user_id)  # ty: ignore[invalid-argument-type]
            .join(DBRole, DBRole.id == paths.c.role_id)
            .where(paths.c.workspace_id == workspace_id)
            .distinct(paths.c.user_id)
            .order_by(paths.c.user_id, paths.c.org_wide, paths.c.via_group, DBRole.name)
        )
        rows = (await self.session.execute(statement)).tuples().all()
        role = self.role
        can_view_mfa = role is not None and (
            role.is_platform_superuser
            or has_scope(role.scopes or frozenset(), "workspace:member:remove")
        )
        enrolled_user_ids = (
            await users_with_credentials(self.session, [user.id for user, _, _ in rows])
            if can_view_mfa
            else set()
        )
        return [
            WorkspaceMember(
                user_id=user.id,
                first_name=user.first_name,
                last_name=user.last_name,
                email=user.email,
                role_name=role_name,
                via_group=via_group,
                mfa_enabled=user.id in enrolled_user_ids if can_view_mfa else None,
            )
            for user, role_name, via_group in rows
        ]

    async def list_workspace_assignees(
        self,
        workspace_id: WorkspaceID,
        page: PageParams | None = None,
        *,
        search: str | None = None,
    ) -> CursorPaginatedResponse[WorkspaceAssignee]:
        """Page through active users assignable to cases or tasks in a workspace.

        Includes workspace members and organization owners/admins of the
        workspace's organization (direct or via group). Inactive users are
        excluded.

        Raises:
            PaginationError: If the cursor is invalid.
        """
        users = User.__table__.c
        assignable = _assignable_user_ids_query(workspace_id).subquery(
            "assignable_user_ids"
        )
        email_lower = func.lower(users.email, type_=String)
        statement = select(
            users.id,
            users.first_name,
            users.last_name,
            users.email,
        ).where(
            users.is_active.is_(True),
            users.id.in_(select(assignable.c.user_id)),
        )
        if needle := (search.strip() if search else ""):
            statement = statement.where(
                or_(
                    users.email.icontains(needle, autoescape=True),
                    users.first_name.icontains(needle, autoescape=True),
                    users.last_name.icontains(needle, autoescape=True),
                    func.concat(
                        func.coalesce(users.first_name, ""),
                        " ",
                        func.coalesce(users.last_name, ""),
                    ).icontains(needle, autoescape=True),
                )
            )
        result = await paginate(
            self.session,
            statement,
            page=page or PageParams(),
            order_by=(email_lower.asc(), type_coerce(users.id, Uuid).asc()),
            row_factory=lambda values: WorkspaceAssignee.model_validate(
                {
                    "user_id": values[0],
                    "first_name": values[1],
                    "last_name": values[2],
                    "email": values[3],
                }
            ),
        )
        return CursorPaginatedResponse(
            items=result.items,
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )

    async def get_membership(
        self, workspace_id: WorkspaceID, user_id: UserID
    ) -> Membership | None:
        """Get a workspace membership."""
        statement = select(Membership).where(
            Membership.user_id == user_id,
            Membership.workspace_id == workspace_id,
        )
        return (await self.session.execute(statement)).scalars().first()

    @require_scope("workspace:member:invite", "org:member:invite", require_all=False)
    async def create_membership(
        self,
        workspace_id: WorkspaceID,
        params: WorkspaceMembershipCreate,
    ) -> None:
        """Create a workspace membership."""
        org_stmt = select(Workspace.organization_id).where(Workspace.id == workspace_id)
        organization_id = (await self.session.execute(org_stmt)).scalar_one_or_none()
        if organization_id is None:
            raise TracecatValidationError("Workspace or default role not found")

        # Membership grants the editor role, so it is a role grant: apply the
        # same scope ceiling as invitations rather than assigning unconditionally.
        if self.role is None:
            raise TracecatAuthorizationError(
                "Operator context is required to grant workspace membership"
            )
        await lock_role_changes(self.session, organization_id)
        try:
            granted_role = await resolve_grantable_role_by_slug(
                self.session, self.role, organization_id, "workspace-editor"
            )
        except TracecatNotFoundError as e:
            raise TracecatValidationError("Workspace or default role not found") from e
        role_id = granted_role.id

        existing_member_stmt = select(Membership.user_id).where(
            Membership.workspace_id == workspace_id,
            Membership.user_id == params.user_id,
        )
        if (
            await self.session.execute(existing_member_stmt)
        ).scalar_one_or_none() is not None:
            raise TracecatConflictError("User is already a member of workspace.")

        # Workspace add must not admit outsiders: org membership is a
        # precondition, not a side effect.
        org_member_stmt = select(OrganizationMembership.user_id).where(
            OrganizationMembership.user_id == params.user_id,
            OrganizationMembership.organization_id == organization_id,
        )
        if (await self.session.execute(org_member_stmt)).scalar_one_or_none() is None:
            raise TracecatNotFoundError("User not found in organization")

        self.session.add(
            UserRoleAssignment(
                organization_id=organization_id,
                user_id=params.user_id,
                workspace_id=workspace_id,
                role_id=role_id,
                assigned_by=self.role.user_id if self.role else None,
            )
        )
        await self.session.commit()

    @require_scope("workspace:member:remove")
    async def delete_membership(
        self, workspace_id: WorkspaceID, user_id: UserID
    ) -> None:
        """Delete a workspace membership.

        Raises:
            TracecatConflictError: If a group grant or an org-wide workspace role
                would keep the user in the workspace after the direct assignment
                is gone.
        """
        if self.role is None:
            raise TracecatAuthorizationError("Operator context is required")
        organization_id = (
            await self.session.execute(
                select(Workspace.organization_id).where(Workspace.id == workspace_id)
            )
        ).scalar_one()
        await lock_role_changes(self.session, organization_id)
        paths = _role_paths
        retained = (
            await self.session.execute(
                select(paths.c.org_wide, Group.name, DBRole.name)
                .select_from(paths)
                .join(DBRole, DBRole.id == paths.c.role_id)
                .outerjoin(Group, Group.id == paths.c.group_id)
                .where(
                    paths.c.user_id == user_id,
                    paths.c.workspace_id == workspace_id,
                    or_(paths.c.via_group, paths.c.org_wide),
                )
                # Report an org-wide grant first: removing a workspace group
                # alone would still leave it in place.
                .order_by(paths.c.org_wide.desc(), paths.c.via_group)
                .limit(1)
            )
        ).first()
        if retained is not None:
            org_wide, group_name, role_name = retained
            if group_name is not None and not org_wide:
                raise TracecatConflictError(
                    f"User remains a member through group '{group_name}'. "
                    "Remove them from the group first."
                )
            if group_name is not None:
                raise TracecatConflictError(
                    f"User has {role_name} in every workspace through group "
                    f"'{group_name}'. Change the group in organization settings."
                )
            raise TracecatConflictError(
                f"User has {role_name} in every workspace. "
                "Change their organization-wide role in organization settings."
            )

        await self.session.execute(
            delete(UserRoleAssignment).where(
                UserRoleAssignment.workspace_id == workspace_id,
                UserRoleAssignment.user_id == user_id,
            )
        )
        await self.session.commit()
