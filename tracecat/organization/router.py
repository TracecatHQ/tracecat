from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError, NoResultFound

from tracecat.auth.credentials import AuthenticatedUserOnly
from tracecat.auth.dependencies import OrgActorRole, OrgUserRole
from tracecat.auth.enums import CredentialChangeErrorCode
from tracecat.auth.mfa.policy import users_with_credentials
from tracecat.auth.schemas import SessionRead, UserUpdate
from tracecat.auth.users import CredentialChangeError
from tracecat.authz.controls import has_scope, require_scope
from tracecat.db.dependencies import AsyncDBSession, AsyncDBSessionBypass
from tracecat.db.models import (
    Organization,
    OrganizationDomain,
    OrganizationMembership,
    User,
    UserRoleAssignment,
)
from tracecat.db.models import (
    Role as DBRole,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import SessionID, UserID
from tracecat.invitations.enums import InvitationStatus
from tracecat.invitations.schemas import InvitationGrant
from tracecat.invitations.service import InvitationService
from tracecat.organization.schemas import (
    MemberAccessTrace,
    OrgDomainRead,
    OrgMemberAccess,
    OrgMemberDetail,
    OrgMemberEmailUpdate,
    OrgMemberRead,
    OrgMemberStatus,
    OrgMemberUpdate,
    OrgRead,
)
from tracecat.organization.service import OrgService
from tracecat.tiers.schemas import EffectiveEntitlements, OrganizationLimitsRead
from tracecat.tiers.service import OrgLimitsService, TierService

router = APIRouter(prefix="/organization", tags=["organization"])


@router.get("", response_model=OrgRead)
@require_scope("org:read")
async def get_organization(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> OrgRead:
    """Get the current organization.

    Returns basic information about the organization the authenticated user belongs to.
    """
    if role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    result = await session.execute(
        select(Organization).where(Organization.id == role.organization_id)
    )
    org = result.scalar_one_or_none()

    if org is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )

    return OrgRead(id=org.id, name=org.name)


@router.get("/memberships", response_model=list[OrgRead])
async def list_current_user_organization_memberships(
    *,
    role: AuthenticatedUserOnly,
    session: AsyncDBSessionBypass,
) -> list[OrgRead]:
    """List active organizations the current user belongs to."""
    # No org context exists yet when switching orgs, so this uses the
    # RLS-bypass session like the invitation endpoints below. The user_id
    # filter is the tenant-isolation control — keep it in any refactor.
    # user_id is guaranteed to be set by AuthenticatedUserOnly
    assert role.user_id is not None

    stmt = (
        select(Organization.id, Organization.name)
        .join(
            OrganizationMembership,
            OrganizationMembership.organization_id == Organization.id,
        )
        .where(
            OrganizationMembership.user_id == role.user_id,
            Organization.is_active.is_(True),
        )
        .order_by(Organization.name.asc(), Organization.id.asc())
    )
    result = await session.execute(stmt)

    return [OrgRead(id=org_id, name=name) for org_id, name in result.all()]


@router.get("/domains", response_model=list[OrgDomainRead])
@require_scope("org:read")
async def list_organization_domains(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> list[OrgDomainRead]:
    """List domains assigned to the current organization."""
    if role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    stmt = (
        select(OrganizationDomain)
        .where(OrganizationDomain.organization_id == role.organization_id)
        .order_by(
            OrganizationDomain.is_primary.desc(),
            OrganizationDomain.created_at.asc(),
            OrganizationDomain.id.asc(),
        )
    )
    result = await session.execute(stmt)
    domains = result.scalars().all()

    return [
        OrgDomainRead(
            id=domain.id,
            organization_id=domain.organization_id,
            domain=domain.domain,
            normalized_domain=domain.normalized_domain,
            is_primary=domain.is_primary,
            is_active=domain.is_active,
            verified_at=domain.verified_at,
            verification_method=domain.verification_method,
            created_at=domain.created_at,
            updated_at=domain.updated_at,
        )
        for domain in domains
    ]


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:delete")
async def delete_organization(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    confirm: str | None = Query(
        default=None,
        description="Must exactly match the organization name.",
    ),
) -> None:
    """Delete the current organization.

    Restricted to organization owners/admins through tenant RBAC.
    """
    service = OrgService(session, role=role)
    try:
        await service.delete_organization(confirmation=confirm)
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e


@router.get("/entitlements", response_model=EffectiveEntitlements)
@require_scope("org:read")
async def get_organization_entitlements(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> EffectiveEntitlements:
    """Get the effective entitlements for the current organization."""
    if role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    tier_service = TierService(session)
    return await tier_service.get_effective_entitlements(role.organization_id)


@router.get("/limits", response_model=OrganizationLimitsRead)
@require_scope("org:read")
async def get_organization_limits(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> OrganizationLimitsRead:
    """Get the current organization's concurrency limits and observed usage."""
    if role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    return await OrgLimitsService(session, role=role).get_limits()


@router.get("/members/me", response_model=OrgMemberDetail)
@require_scope("org:member:read")
async def get_current_org_member(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> OrgMemberDetail:
    """Get the current user's organization membership.

    Returns the organization membership details for the authenticated user,
    including their org role (member, admin, or owner).

    This endpoint doesn't require admin access - any authenticated org member
    can view their own membership details.
    """
    if role.user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )
    if role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    # Query user and membership directly (no admin access required)
    statement = (
        select(User)
        .join(
            OrganizationMembership,
            OrganizationMembership.user_id == User.id,
        )
        .where(
            and_(
                User.id == role.user_id,  # ty: ignore[invalid-argument-type]
                OrganizationMembership.organization_id == role.organization_id,
            )
        )
    )
    result = await session.execute(statement)
    user = result.scalar_one_or_none()

    if user is None and role.is_platform_superuser:
        # Superusers have implicit owner access to all organizations
        user_result = await session.execute(select(User).where(User.id == role.user_id))  # ty: ignore[invalid-argument-type]
        user = user_result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User is not a member of this organization",
        )

    # Get role name from RBAC assignment
    rbac_stmt = (
        select(DBRole.name)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.organization_id == role.organization_id,
            UserRoleAssignment.workspace_id.is_(None),
        )
    )
    rbac_result = await session.execute(rbac_stmt)
    role_name = rbac_result.scalar_one_or_none()

    # Superusers always show as Owner
    if role_name is None and role.is_platform_superuser:
        role_name = "Organization Owner"

    return OrgMemberDetail(
        user_id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        role=role_name or "Member",
        is_active=user.is_active,
        is_verified=user.is_verified,
        last_login_at=user.last_login_at,
    )


@router.get("/members", response_model=list[OrgMemberRead])
@require_scope("org:member:read")
async def list_org_members(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> list[OrgMemberRead]:
    service = OrgService(session, role=role)
    members = await service.list_members()
    member_access = await service.list_member_access()
    can_view_mfa = role.is_platform_superuser or has_scope(
        role.scopes or frozenset(), "org:member:update"
    )
    enrolled_user_ids = (
        await users_with_credentials(session, [user.id for user in members])
        if can_view_mfa
        else set()
    )
    now = datetime.now(UTC)

    result: list[OrgMemberRead] = []
    for user in members:
        access = member_access.get(user.id, OrgMemberAccess())
        result.append(
            OrgMemberRead(
                user_id=user.id,
                email=user.email,
                role_name=access.role_name,
                role_slug=access.role_slug,
                roles=access.roles,
                workspaces=access.workspaces,
                groups=access.groups,
                status=OrgMemberStatus.ACTIVE
                if user.is_active
                else OrgMemberStatus.INACTIVE,
                first_name=user.first_name,
                last_name=user.last_name,
                last_login_at=user.last_login_at,
                mfa_enabled=user.id in enrolled_user_ids if can_view_mfa else None,
            )
        )

    # Add pending, non-expired invitations as "invited" members
    invitation_service = InvitationService(session, role=role)
    invitations = await invitation_service.list_invitations(
        status=InvitationStatus.PENDING
    )
    invitations = [inv for inv in invitations if inv.expires_at > now and inv.grants]
    invitation_access = await service.list_invitation_access(invitations)
    for inv in invitations:
        access = invitation_access[inv.id]
        result.append(
            OrgMemberRead(
                invitation_id=inv.id,
                email=inv.email,
                role_name=access.role_name,
                role_slug=access.role_slug,
                grants=[InvitationGrant.model_validate(g) for g in inv.grants],
                roles=access.roles,
                workspaces=access.workspaces,
                groups=access.groups,
                status=OrgMemberStatus.INVITED,
                expires_at=inv.expires_at,
                created_at=inv.created_at,
            )
        )

    return result


@router.get("/members/{user_id}/access", response_model=MemberAccessTrace)
@require_scope("org:member:read", "org:rbac:read")
async def trace_org_member_access(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    user_id: UserID,
) -> MemberAccessTrace:
    """Trace a member's roles to their direct and group sources."""
    try:
        return await OrgService(session, role=role).trace_member_access(user_id)
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        ) from e


@router.delete(
    "/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_409_CONFLICT: {
            "description": "The member is managed by the identity provider."
        }
    },
)
@require_scope("org:member:remove")
async def delete_org_member(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    user_id: UserID,
) -> None:
    service = OrgService(session, role=role)
    try:
        await service.delete_member(user_id)
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        ) from e
    except IntegrityError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Action cannot be performed because related records still reference this member.",
        ) from e
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e


@router.patch("/members/{user_id}", response_model=OrgMemberDetail)
@require_scope("org:member:update")
async def update_org_member(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    user_id: UserID,
    params: OrgMemberUpdate,
) -> OrgMemberDetail:
    service = OrgService(session, role=role)
    try:
        user = await service.update_member(
            user_id, UserUpdate(**params.model_dump(exclude_unset=True))
        )
        # Get role name from RBAC assignment
        rbac_stmt = (
            select(DBRole.name)
            .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
            .where(
                UserRoleAssignment.user_id == user.id,
                UserRoleAssignment.organization_id == role.organization_id,
                UserRoleAssignment.workspace_id.is_(None),
            )
        )
        rbac_result = await session.execute(rbac_stmt)
        role_name = rbac_result.scalar_one_or_none() or "Member"
        return OrgMemberDetail(
            user_id=user.id,
            first_name=user.first_name,
            last_name=user.last_name,
            email=user.email,
            role=role_name,
            is_active=user.is_active,
            is_verified=user.is_verified,
            last_login_at=user.last_login_at,
        )
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        ) from e
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e


@router.patch(
    "/members/{user_id}/email",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "The email can't be used."},
        status.HTTP_403_FORBIDDEN: {
            "description": (
                "The member is a superuser or belongs to another organization."
            )
        },
    },
)
@require_scope("org:member:update")
async def change_org_member_email(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    user_id: UserID,
    params: OrgMemberEmailUpdate,
) -> None:
    """Change a member's sign-in email and sign them out of every session."""
    service = OrgService(session, role=role)
    try:
        await service.change_member_email(user_id, str(params.email))
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        ) from e
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    except CredentialChangeError as e:
        status_code = (
            status.HTTP_403_FORBIDDEN
            if e.code is CredentialChangeErrorCode.MEMBER_OF_OTHER_ORGANIZATION
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(
            status_code=status_code, detail={"code": e.code, "message": str(e)}
        ) from e


@router.get("/sessions", response_model=list[SessionRead])
@require_scope("org:member:read")
async def list_sessions(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> list[SessionRead]:
    service = OrgService(session, role=role)
    return await service.list_sessions()


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:member:remove")
async def delete_session(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    session_id: SessionID,
) -> None:
    service = OrgService(session, role=role)
    try:
        await service.delete_session(session_id)
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        ) from e
