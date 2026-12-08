"""Unified invitation service.

An invitation is anchored to an organization and carries a list of grants. Each
grant is one role at org scope (``workspace_id`` NULL) or on one workspace.
Accepting admits the user to the organization and inserts one
``user_role_assignment`` per grant.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService
from tracecat.auth.domain_policy import is_org_saml_enforced
from tracecat.auth.types import Role
from tracecat.authz.controls import ensure_can_grant_scopes, has_scope, require_scope
from tracecat.authz.enums import ScimConnectionStatus
from tracecat.authz.membership import ensure_member, lock_role_changes
from tracecat.authz.scopes import ORG_MEMBER_ROLE_SLUG
from tracecat.authz.service import ensure_role_fits_scope, resolve_granter_scopes
from tracecat.db.models import (
    ExternalGroupMapping,
    Group,
    GroupMember,
    GroupRoleAssignment,
    Invitation,
    InvitationGrant,
    InvitationGroup,
    OrganizationMembership,
    RoleScope,
    ScimConnection,
    Scope,
    User,
    UserRoleAssignment,
    Workspace,
)
from tracecat.db.models import Role as DBRole
from tracecat.email.transport import SMTPTransport
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, UserID
from tracecat.invitations.enums import InvitationStatus
from tracecat.invitations.schemas import InvitationCreate
from tracecat.logger import logger
from tracecat.organization.management import (
    invalidate_single_tenant_user_defaults_cache,
)
from tracecat.service import BaseOrgService
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement

INVITATION_TTL = timedelta(days=7)
# A manual resend clears the claim, so this bounds how often a user can
# re-enter a row into the outbox. Must exceed the SMTP send timeout: a claim
# younger than this may still be in flight, and resetting it would double-send.
RESEND_COOLDOWN: Final = timedelta(seconds=60)


def _generate_token() -> str:
    return secrets.token_urlsafe(48)[:64]


# --- Create


async def create_invitation_row(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    params: InvitationCreate,
    invited_by: UserID | None,
    created_by_platform_admin: bool,
) -> Invitation:
    """Insert an invitation and its grants. Roles must already be validated.

    Does not commit.

    Raises:
        TracecatValidationError: If the email is already an org member or a
            pending unexpired invitation already exists.
    """
    email = params.email
    existing_member = (
        await session.execute(
            select(OrganizationMembership)
            .join(User, OrganizationMembership.user_id == User.id)
            .where(
                OrganizationMembership.organization_id == organization_id,
                func.lower(User.email) == email.lower(),
            )
        )
    ).scalar_one_or_none()
    if existing_member is not None:
        raise TracecatValidationError(
            f"{email} is already a member of this organization"
        )

    # The partial unique index covers pending rows alone, so at most one exists;
    # settled rows are history the admin listing exposes and are left untouched.
    pending = (
        await session.execute(
            select(Invitation)
            .where(
                Invitation.organization_id == organization_id,
                func.lower(Invitation.email) == email.lower(),
                Invitation.status == InvitationStatus.PENDING,
            )
            .options(selectinload(Invitation.grants))
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if pending is not None:
        if pending.expires_at >= now and pending.grants:
            raise TracecatValidationError(
                f"An invitation already exists for {email} in this organization"
            )
        await session.delete(pending)
        await session.flush()

    invitation = Invitation(
        organization_id=organization_id,
        email=email,
        invited_by=invited_by,
        token=_generate_token(),
        expires_at=now + INVITATION_TTL,
        status=InvitationStatus.PENDING,
        created_by_platform_admin=created_by_platform_admin,
        grants=[
            InvitationGrant(
                organization_id=organization_id,
                workspace_id=grant.workspace_id,
                role_id=grant.role_id,
            )
            for grant in params.grants
        ],
        groups=[
            InvitationGroup(
                organization_id=organization_id,
                group_id=group_id,
            )
            for group_id in params.group_ids
        ],
    )
    session.add(invitation)
    await session.flush()
    return invitation


async def validate_grants(
    session: AsyncSession,
    role: Role,
    organization_id: OrganizationID,
    params: InvitationCreate,
) -> frozenset[str] | None:
    """Validate every grant's role and workspace."""
    grants = params.grants
    workspace_ids = {g.workspace_id for g in grants if g.workspace_id is not None}
    if workspace_ids:
        found = set(
            (
                await session.execute(
                    select(Workspace.id).where(
                        Workspace.id.in_(workspace_ids),
                        Workspace.organization_id == organization_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if missing := workspace_ids - found:
            raise TracecatValidationError(
                f"Workspace not found in this organization: {sorted(map(str, missing))}"
            )

    role_ids = {grant.role_id for grant in grants}
    granted_roles = (
        (
            await session.execute(
                select(DBRole)
                .where(
                    DBRole.organization_id == organization_id, DBRole.id.in_(role_ids)
                )
                .options(selectinload(DBRole.scopes))
            )
        )
        .scalars()
        .all()
    )
    if {granted_role.id for granted_role in granted_roles} != role_ids:
        raise TracecatValidationError("Invalid role ID for this organization")
    if any(granted_role.slug == ORG_MEMBER_ROLE_SLUG for granted_role in granted_roles):
        raise TracecatValidationError("organization-member is granted implicitly")
    roles_by_id = {granted_role.id: granted_role for granted_role in granted_roles}
    for grant in grants:
        ensure_role_fits_scope(roles_by_id[grant.role_id], grant.workspace_id)

    granter_scopes: frozenset[str] | None = None
    if not role.is_platform_superuser:
        # Read live permissions once for this batch, never the cached Role.scopes.
        granter_scopes = await resolve_granter_scopes(session, role)
        ensure_can_grant_scopes(
            granter_scopes,
            (
                scope.name
                for granted_role in granted_roles
                for scope in granted_role.scopes
            ),
        )
    return granter_scopes


async def validate_groups(
    session: AsyncSession,
    role: Role,
    organization_id: OrganizationID,
    group_ids: Sequence[uuid.UUID],
    granter_scopes: frozenset[str] | None,
) -> None:
    """Validate group memberships conferred by an invitation in batches."""
    if not group_ids:
        return

    caller_scopes = granter_scopes or frozenset()
    if not role.is_platform_superuser:
        if not has_scope(caller_scopes, "org:rbac:update"):
            raise TracecatAuthorizationError(
                "Inviting users to groups requires org:rbac:update"
            )

    if not await is_org_entitled(session, organization_id, Entitlement.RBAC_ADDONS):
        raise TracecatAuthorizationError(
            "Inviting users to groups requires the RBAC add-ons entitlement"
        )

    mapping_exists = (
        select(ExternalGroupMapping.id)
        .where(
            ExternalGroupMapping.group_id == Group.id,
            ExternalGroupMapping.organization_id == organization_id,
        )
        .exists()
    )
    group_rows = (
        (
            await session.execute(
                select(Group.id, mapping_exists).where(
                    Group.organization_id == organization_id,
                    Group.id.in_(group_ids),
                )
            )
        )
        .tuples()
        .all()
    )
    found_ids = {group_id for group_id, _mapped in group_rows}
    if found_ids != set(group_ids):
        raise TracecatValidationError("Invalid group ID for this organization")
    if any(mapped for _group_id, mapped in group_rows):
        raise TracecatValidationError(
            "Identity provider-managed groups cannot be assigned by invitation"
        )

    if not role.is_platform_superuser:
        scope_names = (
            await session.execute(
                select(Scope.name)
                .join(RoleScope, RoleScope.scope_id == Scope.id)
                .join(
                    GroupRoleAssignment,
                    GroupRoleAssignment.role_id == RoleScope.role_id,
                )
                .where(
                    GroupRoleAssignment.organization_id == organization_id,
                    GroupRoleAssignment.group_id.in_(group_ids),
                )
            )
        ).scalars()
        ensure_can_grant_scopes(caller_scopes, scope_names.all())


# --- Accept


async def _apply_grants(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    user_id: UserID,
    grants: Sequence[InvitationGrant],
    groups: Sequence[InvitationGroup],
) -> None:
    """Admit the user and insert assignments for explicit roles.

    Existing assignments are never overwritten: a grant the user already holds
    at that scope is skipped.
    """
    await lock_role_changes(session, organization_id)

    # The membership row is the aggregate root; assignments hang off it.
    await ensure_member(session, organization_id, user_id)

    group_ids = {group.group_id for group in groups}
    if group_ids:
        if not await is_org_entitled(session, organization_id, Entitlement.RBAC_ADDONS):
            logger.info(
                "Skipping invitation groups because RBAC add-ons are unavailable",
                group_ids=sorted(map(str, group_ids)),
            )
        else:
            mapped = (
                select(ExternalGroupMapping.id)
                .where(
                    ExternalGroupMapping.group_id == Group.id,
                    ExternalGroupMapping.organization_id == organization_id,
                )
                .exists()
            )
            rows = (
                (
                    await session.execute(
                        select(Group.id, mapped).where(
                            Group.organization_id == organization_id,
                            Group.id.in_(group_ids),
                        )
                    )
                )
                .tuples()
                .all()
            )
            existing_ids = {group_id for group_id, _mapped in rows}
            missing_ids = group_ids - existing_ids
            mapped_ids = {group_id for group_id, is_mapped in rows if is_mapped}
            if missing_ids:
                logger.info(
                    "Skipping unavailable invitation groups",
                    group_ids=sorted(map(str, missing_ids)),
                )
            if mapped_ids:
                logger.warning(
                    "Skipping identity provider-managed invitation groups",
                    group_ids=sorted(map(str, mapped_ids)),
                )
            assignable_ids = existing_ids - mapped_ids
            if assignable_ids:
                await session.execute(
                    pg_insert(GroupMember)
                    .values(
                        [
                            {
                                "organization_id": organization_id,
                                "user_id": user_id,
                                "group_id": group_id,
                            }
                            for group_id in assignable_ids
                        ]
                    )
                    .on_conflict_do_nothing(
                        index_elements=[GroupMember.user_id, GroupMember.group_id]
                    )
                )

    # The member invitation is admission-only; never persist the implicit role.
    member_role_id = await session.scalar(
        select(DBRole.id).where(
            DBRole.organization_id == organization_id,
            DBRole.slug == ORG_MEMBER_ROLE_SLUG,
        )
    )
    explicit = [
        grant
        for grant in grants
        if not (grant.workspace_id is None and grant.role_id == member_role_id)
    ]
    roles = (
        (
            await session.execute(
                select(DBRole)
                .where(
                    DBRole.organization_id == organization_id,
                    DBRole.id.in_({grant.role_id for grant in explicit}),
                )
                .options(selectinload(DBRole.scopes))
            )
        )
        .scalars()
        .all()
    )
    roles_by_id = {role.id: role for role in roles}
    # Grants made before roles were pinned to a level may no longer fit.
    for grant in explicit:
        if (granted_role := roles_by_id.get(grant.role_id)) is None:
            raise TracecatAuthorizationError("Invitation is no longer valid")
        try:
            ensure_role_fits_scope(granted_role, grant.workspace_id)
        except TracecatValidationError as e:
            raise TracecatAuthorizationError(
                f"Invitation is no longer valid: {e}"
            ) from e

    for grant in explicit:
        stmt = pg_insert(UserRoleAssignment).values(
            organization_id=organization_id,
            user_id=user_id,
            workspace_id=grant.workspace_id,
            role_id=grant.role_id,
        )
        if grant.workspace_id is None:
            stmt = stmt.on_conflict_do_nothing(
                index_elements=[
                    UserRoleAssignment.organization_id,
                    UserRoleAssignment.user_id,
                ],
                index_where=UserRoleAssignment.workspace_id.is_(None),
            )
        else:
            stmt = stmt.on_conflict_do_nothing(
                index_elements=[
                    UserRoleAssignment.user_id,
                    UserRoleAssignment.workspace_id,
                ]
            )
        await session.execute(stmt)


async def _claim_pending(session: AsyncSession, invitation: Invitation) -> None:
    """Atomically move pending to accepted, or raise why it is no longer valid."""
    now = datetime.now(UTC)
    update_result = await session.execute(
        update(Invitation)
        .where(
            Invitation.id == invitation.id,
            Invitation.status == InvitationStatus.PENDING,
        )
        .values(status=InvitationStatus.ACCEPTED, accepted_at=now)
    )
    if update_result.rowcount != 0:  # ty: ignore[missing-attribute]
        # The claim may have waited on a row lock past the initial expiry check.
        if invitation.expires_at < datetime.now(UTC):
            raise TracecatAuthorizationError("Invitation has expired")
        return

    # Status changed between fetch and update - re-fetch for an accurate error
    await session.refresh(invitation)
    if invitation.status == InvitationStatus.ACCEPTED:
        raise TracecatAuthorizationError("Invitation has already been accepted")
    if invitation.status == InvitationStatus.REVOKED:
        raise TracecatAuthorizationError("Invitation has been revoked")
    raise TracecatAuthorizationError("Invitation is no longer valid")


async def accept_invitation_for_user(
    session: AsyncSession,
    *,
    user_id: UserID,
    token: str,
    via_sso: bool = False,
) -> Invitation:
    """Accept an invitation and apply its grants.

    A standalone function because acceptance carries no organization context:
    the user may not belong to any organization yet.

    Args:
        session: Database session.
        user_id: The accepting user.
        token: The invitation token.
        via_sso: Whether the caller is the org's SSO callback. Under SAML
            enforcement, that is the only path that may accept.

    Raises:
        TracecatNotFoundError: If the invitation doesn't exist.
        TracecatAuthorizationError: If the invitation is expired, revoked, already
            accepted, the user's email doesn't match the invitation email, or the
            organization enforces SAML and the caller is not its SSO callback.
    """
    invitation = await find_invitation_by_token(session, token)
    if invitation is None:
        raise TracecatNotFoundError("Invitation not found")

    user = (
        await session.execute(select(User).where(User.id == user_id))  # ty: ignore[invalid-argument-type]
    ).scalar_one_or_none()
    if user is None:
        raise TracecatAuthorizationError("User not found")
    if user.email.lower() != invitation.email.lower():
        raise TracecatAuthorizationError(
            "This invitation was sent to a different email address"
        )
    if invitation.expires_at < datetime.now(UTC):
        raise TracecatAuthorizationError("Invitation has expired")
    # A grant whose workspace or role was deleted is gone by foreign key.
    if not invitation.grants:
        raise TracecatAuthorizationError("Invitation is no longer valid")
    if not via_sso and await is_org_saml_enforced(session, invitation.organization_id):
        raise TracecatAuthorizationError("Sign in with SSO to accept this invitation")

    audit_role = Role(
        type="user",
        user_id=user_id,
        organization_id=invitation.organization_id,
        service_id="tracecat-api",
    )
    async with AuditService.with_session(audit_role, session=session) as svc:
        await svc.create_event(
            resource_type="organization_invitation",
            action="accept",
            resource_id=invitation.id,
            status=AuditEventStatus.ATTEMPT,
        )

    try:
        # SCIM activation locks the organization before revoking invitations.
        # Match that order before claiming the invitation to avoid deadlocks.
        await lock_role_changes(session, invitation.organization_id)
        await _claim_pending(session, invitation)
        await _apply_grants(
            session,
            organization_id=invitation.organization_id,
            user_id=user_id,
            grants=invitation.grants,
            groups=invitation.groups,
        )
        await session.commit()
        invalidate_single_tenant_user_defaults_cache(user_id)
    except TracecatAuthorizationError:
        # Expected user errors are not audit failures.
        raise
    except Exception:
        async with AuditService.with_session(audit_role, session=session) as svc:
            await svc.create_event(
                resource_type="organization_invitation",
                action="accept",
                resource_id=invitation.id,
                status=AuditEventStatus.FAILURE,
            )
        raise

    async with AuditService.with_session(audit_role, session=session) as svc:
        await svc.create_event(
            resource_type="organization_invitation",
            action="accept",
            resource_id=invitation.id,
            status=AuditEventStatus.SUCCESS,
        )
    return invitation


# --- Revoke


async def revoke_invitation_row(session: AsyncSession, invitation: Invitation) -> None:
    """Mark a pending invitation revoked. Does not commit.

    Raises:
        TracecatAuthorizationError: If the invitation is not pending.
    """
    result = await session.execute(
        update(Invitation)
        .where(
            Invitation.id == invitation.id,
            Invitation.status == InvitationStatus.PENDING,
        )
        .values(status=InvitationStatus.REVOKED)
        .returning(Invitation.id)
        .execution_options(synchronize_session=False)
    )
    # The row may have changed while this update waited for acceptance's lock.
    await session.refresh(invitation)
    if result.scalar_one_or_none() is None:
        raise TracecatAuthorizationError(
            f"Cannot revoke invitation with status '{invitation.status}'"
        )


# --- Email resend


async def reset_invitation_email(session: AsyncSession, invitation: Invitation) -> None:
    """Re-enter a pending invitation into the email outbox.

    The UPDATE takes the row lock itself, so it waits behind the poller's
    delivery lock and re-evaluates its WHERE clause on the fresh row.

    Args:
        session: The session holding the loaded invitation.
        invitation: The scoped invitation to reset.

    Raises:
        NoResultFound: If the row no longer exists.
        TracecatValidationError: If the row is not pending, has expired, or
            email delivery is not configured.
        TracecatConflictError: If the row is inside the resend cooldown.
    """
    now = datetime.now(UTC)
    if invitation.status != InvitationStatus.PENDING:
        raise TracecatValidationError(
            f"Cannot resend invitation with status '{invitation.status}'"
        )
    if invitation.expires_at <= now:
        raise TracecatValidationError("Cannot resend an expired invitation")
    if SMTPTransport.from_config() is None:
        raise TracecatValidationError("Email delivery is not configured")

    cutoff = now - RESEND_COOLDOWN
    result = await session.execute(
        update(Invitation)
        .where(
            Invitation.id == invitation.id,
            Invitation.status == InvitationStatus.PENDING,
            Invitation.expires_at > now,
            or_(
                Invitation.email_claimed_at.is_(None),
                Invitation.email_claimed_at < cutoff,
            ),
            or_(
                Invitation.email_sent_at.is_(None),
                Invitation.email_sent_at < cutoff,
            ),
        )
        # Preserve the last successful delivery even if this attempt fails.
        .values(email_claimed_at=None, email_attempts=0)
    )
    if result.rowcount != 1:  # ty: ignore[missing-attribute]
        # The WHERE clause also fails when another request changed the row, so
        # re-read it before attributing the miss to the cooldown.
        fresh = await session.get(Invitation, invitation.id, populate_existing=True)
        if fresh is None:
            raise NoResultFound("Invitation not found")
        if fresh.status != InvitationStatus.PENDING:
            raise TracecatValidationError(
                f"Cannot resend invitation with status '{fresh.status}'"
            )
        if fresh.expires_at <= now:
            raise TracecatValidationError("Cannot resend an expired invitation")
        raise TracecatConflictError("Invitation email was sent less than a minute ago")


# --- Lookups


async def find_invitation_by_token(
    session: AsyncSession, token: str
) -> Invitation | None:
    """Resolve an invitation by token, with grants loaded.

    Unauthenticated callers use this for the accept page.
    """
    result = await session.execute(
        select(Invitation)
        .where(Invitation.token == token)
        .options(selectinload(Invitation.organization), selectinload(Invitation.grants))
        .options(selectinload(Invitation.groups))
    )
    return result.scalar_one_or_none()


async def get_pending_invitation_for_email(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    email: str,
) -> Invitation | None:
    """Return a pending, unexpired invitation for the email if one exists."""
    result = await session.execute(
        select(Invitation)
        .where(
            Invitation.organization_id == organization_id,
            func.lower(Invitation.email) == email.lower(),
            Invitation.status == InvitationStatus.PENDING,
            Invitation.expires_at > datetime.now(UTC),
            Invitation.grants.any(),
        )
        .order_by(Invitation.created_at.desc())
        .limit(1)
        .options(selectinload(Invitation.grants))
    )
    return result.scalar_one_or_none()


# --- Org-scoped service


class InvitationService(BaseOrgService):
    """Manage organization invitations and the grants they confer."""

    service_name = "invitation"

    @require_scope("org:member:invite")
    @audit_log(resource_type="organization_invitation", action="create")
    async def create_invitation(self, params: InvitationCreate) -> Invitation:
        """Create an invitation carrying one or more grants.

        Raises:
            TracecatAuthorizationError: If the caller is not an authenticated user.
            TracecatValidationError: If a grant is invalid, the email is already an
                org member, or a pending unexpired invitation already exists.
        """
        if self.role.user_id is None:
            raise TracecatAuthorizationError(
                "User must be authenticated to create invitation"
            )

        # SCIM activation revokes pending invitations under this lock, then
        # admits the directory. Take it before validating so an invitation
        # cannot commit into the window and outlive the sweep.
        await lock_role_changes(self.session, self.organization_id)
        granter_scopes = await validate_grants(
            self.session, self.role, self.organization_id, params
        )
        await validate_groups(
            self.session,
            self.role,
            self.organization_id,
            params.group_ids,
            granter_scopes,
        )
        invitation = await create_invitation_row(
            self.session,
            organization_id=self.organization_id,
            params=params,
            invited_by=self.role.user_id,
            # Only the control-plane create path is platform-created; its listing
            # serializes one org-wide grant and this path allows any grant shape.
            created_by_platform_admin=False,
        )
        await self.session.commit()
        return invitation

    async def is_scim_connected(self) -> bool:
        """Check whether an identity provider provisions this organization."""
        return bool(
            await self.session.scalar(
                select(
                    select(ScimConnection.id)
                    .where(
                        ScimConnection.organization_id == self.organization_id,
                        # A disconnected directory keeps its row but provisions nothing.
                        ScimConnection.status != ScimConnectionStatus.DISABLED,
                    )
                    .exists()
                )
            )
        )

    async def list_invitations(
        self, *, status: InvitationStatus | None = None
    ) -> Sequence[Invitation]:
        """List invitations for the organization, newest first."""
        # A pending row whose grants all cascaded away confers nothing; accepted
        # and revoked rows stay listed as history regardless.
        statement = select(Invitation).where(
            Invitation.organization_id == self.organization_id,
            or_(
                Invitation.status != InvitationStatus.PENDING,
                Invitation.grants.any(),
            ),
        )
        if status is not None:
            statement = statement.where(Invitation.status == status)
        statement = statement.order_by(Invitation.created_at.desc()).options(
            selectinload(Invitation.grants)
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_invitation(self, invitation_id: uuid.UUID) -> Invitation:
        """Get an invitation by ID; it must belong to this organization.

        Raises:
            NoResultFound: If the invitation doesn't exist or belongs to another org.
        """
        result = await self.session.execute(
            select(Invitation)
            .where(
                and_(
                    Invitation.id == invitation_id,
                    Invitation.organization_id == self.organization_id,
                )
            )
            .options(selectinload(Invitation.grants), selectinload(Invitation.groups))
        )
        return result.scalar_one()

    @require_scope("org:member:invite")
    @audit_log(
        resource_type="organization_invitation",
        action="revoke",
        resource_id_attr="invitation_id",
    )
    async def revoke_invitation(self, invitation_id: uuid.UUID) -> Invitation:
        """Revoke a pending invitation.

        Raises:
            NoResultFound: If the invitation doesn't exist or belongs to another org.
            TracecatAuthorizationError: If the invitation is not pending.
        """
        invitation = await self.get_invitation(invitation_id)
        await revoke_invitation_row(self.session, invitation)
        await self.session.commit()
        return invitation

    @require_scope("org:member:invite")
    @audit_log(
        resource_type="organization_invitation",
        action="resend",
        resource_id_attr="invitation_id",
    )
    async def resend_invitation(self, invitation_id: uuid.UUID) -> Invitation:
        """Re-enter a pending invitation into the email outbox.

        Raises:
            NoResultFound: If the invitation doesn't exist or belongs to another org.
            TracecatValidationError: If the invitation is not pending, has expired,
                or email delivery is not configured.
            TracecatConflictError: If the invitation was claimed within the cooldown.
        """
        invitation = await self.get_invitation(invitation_id)
        await reset_invitation_email(self.session, invitation)
        await self.session.commit()
        return invitation
