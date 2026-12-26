"""Organization management utilities."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any
from typing import cast as type_cast

from pydantic import UUID4
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.controls import has_scope
from tracecat.authz.membership import ensure_member
from tracecat.authz.seeding import seed_system_roles_for_org
from tracecat.cases.service import CaseFieldsService
from tracecat.db.engine import (
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.errors import is_unique_violation
from tracecat.db.locks import lock_mcp_refresh_token_users
from tracecat.db.models import (
    AccessToken,
    MCPRefreshToken,
    Organization,
    OrganizationMembership,
    OrganizationSecret,
    OrganizationSecretStore,
    Ownership,
    RegistryAction,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
    UserRoleAssignment,
    Workspace,
)
from tracecat.db.models import Role as DBRole
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
from tracecat.settings.service import SettingsService
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError
from tracecat.tiers.service import TierService
from tracecat.triggers.managed_sns.service import has_managed_sns_sources
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workspaces.delete_hooks import (
    check_workspace_delete_hooks,
    run_workspace_delete_hooks,
)
from tracecat.workspaces.service import WorkspaceService
from tracecat.workspaces.types import WorkspaceDeleteRefusal


@dataclass(frozen=True)
class SingleTenantUserDefaultsResult:
    """Result of ensuring single-tenant user organization defaults."""

    organization_id: OrganizationID | None
    changed: bool


async def _check_single_tenant_steady_state(
    *,
    session: AsyncSession,
    user_id: uuid.UUID,
    is_superuser: bool,
) -> tuple[OrganizationID | None, bool]:
    """Read live single-tenant default-org membership (and owner role) in one query.

    Returns ``(default_org_id, is_steady_state)``:
    - ``(None, False)`` when no organization exists yet (caller must bootstrap).
    - ``(default_org_id, True)`` when membership (and superuser owner role) is
      already satisfied with no repair needed.
    - ``(default_org_id, False)`` when the user is not a member or is a
      superuser missing the ``organization-owner`` assignment.

    Runs live against PostgreSQL inside the caller's session rather than a
    process-local cache so membership removals take effect immediately across
    all API workers.
    """
    default_org_subq = (
        select(Organization.id)
        .order_by(Organization.created_at.asc())
        .limit(1)
        .subquery()
    )
    has_membership = (
        select(1)
        .select_from(OrganizationMembership)
        .where(
            OrganizationMembership.user_id == user_id,
            OrganizationMembership.organization_id == default_org_subq.c.id,
        )
        .exists()
    )
    if not is_superuser:
        row = (
            await session.execute(select(default_org_subq.c.id, has_membership))
        ).one_or_none()
        if row is None:
            return None, False
        return row[0], bool(row[1])

    has_owner_role = (
        select(1)
        .select_from(UserRoleAssignment)
        .join(DBRole, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == user_id,
            UserRoleAssignment.organization_id == default_org_subq.c.id,
            UserRoleAssignment.workspace_id.is_(None),
            DBRole.slug == "organization-owner",
        )
        .exists()
    )
    row = (
        await session.execute(
            select(default_org_subq.c.id, has_membership, has_owner_role)
        )
    ).one_or_none()
    if row is None:
        return None, False
    return row[0], bool(row[1]) and bool(row[2])


async def ensure_organization_defaults(
    session: AsyncSession,
    org_id: OrganizationID,
) -> None:
    """Ensure an organization has default settings, workspace, and tier.

    This is idempotent - safe to call multiple times on the same org.

    Args:
        session: Database session.
        org_id: Organization ID to ensure defaults for.
    """
    org_role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=org_id,
        is_platform_superuser=True,
        scopes=frozenset({"*"}),
    )

    # Ensure settings exist (idempotent)
    settings_service = SettingsService(session, role=org_role)
    await settings_service.init_default_settings()

    # Serialize bootstrap with regular creation so concurrent initializers
    # cannot create a second workspace or fail the single-workspace limit.
    workspace_service = WorkspaceService(session, role=org_role)
    await workspace_service.ensure_default_workspace()

    # Ensure system roles exist for this org (idempotent)
    await seed_system_roles_for_org(session, org_id)
    await session.commit()

    # Ensure org tier exists (assigns default tier if configured)
    tier_service = TierService(session)
    try:
        await tier_service.get_or_create_org_tier(org_id)
    except DefaultTierNotConfiguredError:
        # No default tier configured - skip tier assignment
        logger.debug(
            "No default tier configured, skipping tier assignment",
            organization_id=str(org_id),
        )


async def create_organization(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    org_id: UUID4 | None = None,
) -> Organization:
    """Create an organization record.

    Args:
        session: Database session.
        name: Organization name.
        slug: Organization slug (must be unique).
        org_id: Optional UUID for the organization.

    Returns:
        The created Organization.

    Raises:
        ValueError: If an organization with the given slug already exists.
    """
    org = Organization(
        id=org_id or uuid.uuid4(),
        name=name,
        slug=slug,
        is_active=True,
    )
    session.add(org)

    try:
        await session.flush()
    except IntegrityError as e:
        await session.rollback()
        if not is_unique_violation(e, "ix_organization_slug"):
            raise
        raise ValueError(f"Organization with slug '{slug}' already exists") from e

    return org


async def create_organization_with_defaults(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    org_id: UUID4 | None = None,
) -> Organization:
    """Create a new organization with default settings and workspace.

    This is the canonical way to create an organization.

    Args:
        session: Database session.
        name: Organization name.
        slug: Organization slug (must be unique).
        org_id: Optional UUID for the organization.

    Returns:
        The created Organization.

    Raises:
        ValueError: If an organization with the given slug already exists.
    """
    org = await create_organization(session, name=name, slug=slug, org_id=org_id)
    await ensure_organization_defaults(session, org.id)
    await session.refresh(org)
    return org


def validate_organization_delete_confirmation(
    organization: Organization,
    *,
    confirmation: str | None,
) -> None:
    """Validate the operator confirmation text for destructive org deletion."""
    if confirmation is None or confirmation.strip() != organization.name:
        raise TracecatValidationError(
            "Confirmation text must exactly match the organization name."
        )


def can_view_org_workspace_delete_details(role: Role | PlatformRole) -> bool:
    """Return whether ``role`` may see workspace names, IDs, and refusal reasons."""
    if role.is_platform_superuser:
        return True
    return (
        isinstance(role, Role)
        and role.scopes is not None
        and has_scope(role.scopes, "org:workspace:read")
    )


async def delete_organization_with_cleanup(
    session: AsyncSession,
    *,
    organization: Organization,
    operator_user_id: uuid.UUID | None,
    include_workspace_details: bool = False,
) -> None:
    """Delete an organization after cleaning up dependent resources.

    This handles explicit cleanup for resources guarded by RESTRICT organization FKs
    and runs workspace teardown logic that isn't represented by FK cascades.

    Global user rows are intentionally preserved. Because app sessions are not
    organization-scoped today, sessions for users linked to the deleted
    organization are revoked before the org membership rows are removed.
    """
    result = await session.execute(
        select(Workspace)
        .where(Workspace.organization_id == organization.id)
        .order_by(Workspace.id.asc())
    )
    workspaces = list(result.scalars().all())
    workspace_ids = [workspace.id for workspace in workspaces]
    if await has_managed_sns_sources(session, workspace_ids):
        raise TracecatValidationError(
            "Cannot delete this organization while managed SNS event"
            " sources still exist or are tearing down. Delete them and"
            " wait for teardown to finish first."
        )

    blocked: list[tuple[Workspace, list[WorkspaceDeleteRefusal]]] = []
    for workspace in workspaces:
        ws_refusals = await check_workspace_delete_hooks(session, workspace.id)
        if ws_refusals:
            blocked.append((workspace, ws_refusals))
    if blocked:
        logger.warning(
            "Organization deletion refused by workspace delete hooks",
            organization_id=str(organization.id),
            blocked_workspaces=[
                {
                    "workspace_id": str(workspace.id),
                    "hooks": [refusal.hook_name for refusal in ws_refusals],
                }
                for workspace, ws_refusals in blocked
            ],
        )
        if include_workspace_details:
            refusals = [
                f"{f'{workspace.name} ({workspace.id})' if workspace.name else str(workspace.id)}: "
                + ", ".join(dict.fromkeys(refusal.reason for refusal in ws_refusals))
                for workspace, ws_refusals in blocked
            ]
            raise TracecatValidationError(
                "Cannot delete this organization because some workspaces cannot be"
                " deleted yet: " + "; ".join(refusals)
            )
        count = len(blocked)
        noun = "workspace" if count == 1 else "workspaces"
        raise TracecatValidationError(
            f"{count} {noun} can't be deleted yet."
            " Ask someone who can see all workspaces."
        )

    org_member_user_ids = select(OrganizationMembership.user_id).where(
        OrganizationMembership.organization_id == organization.id
    )
    # The membership cascade fires the MCP token-revocation trigger, which
    # locks each member. Take every lock this cleanup needs, in one sorted
    # pass, before locking any membership or token row.
    locked_user_ids = await session.scalars(
        org_member_user_ids.union(
            select(MCPRefreshToken.user_id).where(
                MCPRefreshToken.organization_id == organization.id
            )
        )
    )
    await lock_mcp_refresh_token_users(session, locked_user_ids)
    await session.execute(
        delete(AccessToken).where(
            type_cast(Any, AccessToken.user_id).in_(org_member_user_ids)
        )
    )

    for workspace in workspaces:
        bootstrap_role = Role(
            type="service",
            user_id=operator_user_id,
            service_id="tracecat-service",
            organization_id=organization.id,
            workspace_id=workspace.id,
        )
        schedule_service = WorkflowSchedulesService(
            session=session, role=bootstrap_role
        )
        for schedule in await schedule_service.list_schedules():
            # The workspace's workflow history goes with it, so record nothing.
            async with schedule_service.events.recording_update(
                WorkflowUUID.new(schedule.workflow_id), frozenset()
            ):
                await schedule_service.delete_schedule(schedule.id, commit=False)

        case_fields_service = CaseFieldsService(session=session, role=bootstrap_role)
        await case_fields_service.drop_workspace_schema()

        await session.delete(workspace)

    if workspace_ids:
        workspace_resource_ids = [str(workspace_id) for workspace_id in workspace_ids]
        await session.execute(
            delete(Ownership).where(Ownership.resource_id.in_(workspace_resource_ids))
        )

    await session.execute(
        delete(Ownership).where(Ownership.owner_id == organization.id)
    )
    await session.execute(
        delete(OrganizationSecret).where(
            OrganizationSecret.organization_id == organization.id
        )
    )
    await session.execute(
        delete(OrganizationSecretStore).where(
            OrganizationSecretStore.organization_id == organization.id
        )
    )
    await session.execute(
        delete(RegistryIndex).where(RegistryIndex.organization_id == organization.id)
    )
    await session.execute(
        delete(RegistryVersion).where(
            RegistryVersion.organization_id == organization.id
        )
    )
    await session.execute(
        delete(RegistryAction).where(RegistryAction.organization_id == organization.id)
    )
    await session.execute(
        delete(RegistryRepository).where(
            RegistryRepository.organization_id == organization.id
        )
    )
    await session.execute(
        delete(MCPRefreshToken).where(
            MCPRefreshToken.organization_id == organization.id
        )
    )

    await session.delete(organization)
    await session.flush()

    # Run extension delete hooks last inside the transaction, right before the
    # caller commits, so earlier teardown or flush errors leave external
    # extension state untouched.
    for workspace_id in workspace_ids:
        await run_workspace_delete_hooks(session, workspace_id)
    await session.flush()


async def get_default_organization_id(session: AsyncSession) -> OrganizationID:
    """Get the ID of the first/default organization.

    Args:
        session: Database session.

    Returns:
        OrganizationID: The ID of the first organization.

    Raises:
        NoResultFound: If no organization exists.
    """
    result = await session.execute(
        select(Organization.id).order_by(Organization.created_at.asc()).limit(1)
    )
    return result.scalar_one()


async def ensure_default_organization() -> OrganizationID:
    """Ensure a default organization exists with settings and workspace.

    Returns:
        OrganizationID: The ID of the default (or first) organization.
    """
    async with get_async_session_bypass_rls_context_manager() as session:
        # Check if any organization exists
        count_result = await session.execute(
            select(func.count()).select_from(Organization)
        )

        if count_result.scalar_one() == 0:
            org = await create_organization_with_defaults(
                session,
                name="Default Organization",
                slug="default",
            )
            logger.info(
                "Created default organization",
                organization_id=str(org.id),
                name=org.name,
            )
            return org.id

        # Get existing org and ensure it has defaults
        result = await session.execute(
            select(Organization).order_by(Organization.created_at.asc()).limit(1)
        )
        org = result.scalar_one()
        logger.debug(
            "Using existing organization",
            organization_id=str(org.id),
            name=org.name,
        )
        await ensure_organization_defaults(session, org.id)
        return org.id


async def ensure_single_tenant_user_defaults(
    *,
    user_id: uuid.UUID,
    is_superuser: bool,
    allow_new_members: bool = False,
) -> OrganizationID | None:
    """Ensure single-tenant users are real members of the default organization.

    In multi-tenant deployments this is a no-op. In single-tenant deployments,
    superusers receive the organization-owner role; regular users receive the
    membership row alone, which carries their scope floor.

    Admission is opt-in: pass ``allow_new_members=True`` from provisioning
    paths. Self-service callers keep the default, so registration leaves
    membership to provisioning or invitation acceptance.
    """
    if config.TRACECAT__EE_MULTI_TENANT:
        return None

    organization_id = await ensure_default_organization()
    async with get_async_session_bypass_rls_context_manager() as session:
        result = await ensure_single_tenant_user_defaults_for_session(
            session=session,
            user_id=user_id,
            organization_id=organization_id,
            is_superuser=is_superuser,
            allow_new_members=allow_new_members,
        )
        await session.commit()
    return result.organization_id


async def ensure_single_tenant_user_defaults_for_session(
    *,
    session: AsyncSession,
    user_id: uuid.UUID,
    is_superuser: bool,
    organization_id: OrganizationID | None = None,
    allow_new_members: bool = False,
) -> SingleTenantUserDefaultsResult:
    """Ensure single-tenant user defaults in a caller-owned session.

    This checks tenant mode, resolves or creates the default organization, and
    applies membership/RBAC without committing the caller's session.

    Admission is opt-in: pass ``allow_new_members=True`` from provisioning
    paths. Under the default, existing members are repaired without granting
    new memberships.
    """
    if config.TRACECAT__EE_MULTI_TENANT:
        return SingleTenantUserDefaultsResult(organization_id=None, changed=False)

    if organization_id is None and not allow_new_members:
        default_org_id, is_steady_state = await _check_single_tenant_steady_state(
            session=session,
            user_id=user_id,
            is_superuser=is_superuser,
        )
        if default_org_id is not None:
            if is_steady_state:
                return SingleTenantUserDefaultsResult(
                    organization_id=default_org_id,
                    changed=False,
                )
            if not is_superuser:
                # Regular user with allow_new_members=False and no membership
                # in the default org: nothing to admit or repair.
                return SingleTenantUserDefaultsResult(
                    organization_id=None,
                    changed=False,
                )
            # Superuser needs membership/owner repair; reuse the fetched org ID.
            organization_id = default_org_id

    if organization_id is None:
        try:
            organization_id = await get_default_organization_id(session)
        except NoResultFound:
            organization_id = await ensure_default_organization()

    enrolled = await ensure_single_tenant_user_defaults_in_session(
        session=session,
        user_id=user_id,
        organization_id=organization_id,
        is_superuser=is_superuser,
        allow_new_members=allow_new_members,
    )
    if enrolled is None:
        return SingleTenantUserDefaultsResult(organization_id=None, changed=False)
    return SingleTenantUserDefaultsResult(
        organization_id=organization_id,
        changed=enrolled,
    )


async def ensure_single_tenant_user_defaults_in_session(
    *,
    session: AsyncSession,
    user_id: uuid.UUID,
    organization_id: OrganizationID,
    is_superuser: bool,
    allow_new_members: bool = False,
) -> bool | None:
    """Ensure single-tenant org membership and org-wide RBAC in a session.

    Returns whether anything changed, or ``None`` when ``allow_new_members`` is
    False and the user holds no membership to repair.
    """
    # Fast path: if the user already has default-org membership and an
    # acceptable org-wide role, there is nothing to repair.
    membership_result = await session.execute(
        select(OrganizationMembership).where(
            OrganizationMembership.user_id == user_id,
            OrganizationMembership.organization_id == organization_id,
        )
    )
    membership = membership_result.scalar_one_or_none()

    # Self-service paths repair existing members but never admit new ones.
    if membership is None and not allow_new_members and not is_superuser:
        return None

    # Regular members never receive a forced org-wide role assignment (any
    # assignment comes from explicit RBAC or a group grant), so presence of the
    # membership row alone satisfies steady state without querying roles.
    if membership is not None and not is_superuser:
        return False

    assignment_result = await session.execute(
        select(UserRoleAssignment, DBRole.slug)
        .join(DBRole, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == user_id,
            UserRoleAssignment.organization_id == organization_id,
            UserRoleAssignment.workspace_id.is_(None),
        )
    )
    assignment_row = assignment_result.tuples().one_or_none()
    if membership is not None and assignment_row is not None:
        _, current_role_slug = assignment_row
        if not is_superuser or current_role_slug == "organization-owner":
            return False

    # Membership without a direct org-wide assignment comes from a group grant.
    # Inserting a direct assignment here would make that group access permanent.
    if membership is not None and assignment_row is None and not is_superuser:
        return False

    # Role lookup below depends on the preset roles existing. This is idempotent
    # and only runs after the fast path determines a repair may be needed.
    await seed_system_roles_for_org(session, organization_id)

    # Only a missing membership or a superuser owner upgrade reaches here, so the
    # assignment insert below is the repair.
    changed = False
    if membership is None:
        await ensure_member(session, organization_id, user_id)
        # Admission is the change; presence needs no accompanying role.
        changed = True

    # Presence is the membership row, so a regular user needs no org-wide role;
    # superusers still get default-org owner permissions.
    if not is_superuser:
        return changed

    role_result = await session.execute(
        select(DBRole).where(
            DBRole.organization_id == organization_id,
            DBRole.slug == "organization-owner",
        )
    )
    role = role_result.scalar_one()

    assignment = assignment_row[0] if assignment_row is not None else None
    if assignment is None:
        # There can only be one org-wide assignment per user per organization.
        # A conflict means another request created the same-org assignment, so
        # upgrade it to owner.
        assignment_insert = (
            pg_insert(UserRoleAssignment)
            .values(
                organization_id=organization_id,
                user_id=user_id,
                workspace_id=None,
                role_id=role.id,
            )
            .on_conflict_do_update(
                index_elements=[
                    UserRoleAssignment.organization_id,
                    UserRoleAssignment.user_id,
                ],
                index_where=UserRoleAssignment.workspace_id.is_(None),
                set_={"role_id": role.id},
            )
        )
        assignment_result = await session.execute(assignment_insert)
        changed = changed or (assignment_result.rowcount or 0) > 0  # ty: ignore[missing-attribute]
        return changed

    # A superuser still holding a non-owner org-wide role is repaired here.
    if assignment.role_id != role.id:
        assignment.role_id = role.id
        changed = True
    return changed
