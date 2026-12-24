"""Organization management service for admin control plane."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm import selectinload

from tracecat import config
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService
from tracecat.audit.types import AuditAction
from tracecat.auth.types import Role
from tracecat.authz.membership import lock_role_changes
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    Invitation,
    Organization,
    OrganizationDomain,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.db.models import Role as DBRole
from tracecat.exceptions import TracecatValidationError
from tracecat.invitations.enums import InvitationStatus
from tracecat.invitations.schemas import InvitationCreate, InvitationGrant
from tracecat.invitations.service import (
    create_invitation_row,
    reset_invitation_email,
    revoke_invitation_row,
)
from tracecat.organization.domains import normalize_domain
from tracecat.organization.management import (
    can_view_org_workspace_delete_details,
    create_organization_with_defaults,
    delete_organization_with_cleanup,
    validate_organization_delete_confirmation,
)
from tracecat.pagination import (
    BaseCursorPaginator,
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.service import BasePlatformService
from tracecat.tiers.access import invalidate_org_entitlement_cache
from tracecat_ee.admin.organizations.schemas import (
    AdminOrgInvitationCreate,
    AdminOrgInvitationCreateResponse,
    AdminOrgInvitationRead,
    AdminOrgInvitationTokenRead,
    OrgCreate,
    OrgDomainCreate,
    OrgDomainRead,
    OrgDomainUpdate,
    OrgRead,
    OrgRegistryRepositoryRead,
    OrgRegistrySyncResponse,
    OrgRegistryVersionPromoteResponse,
    OrgRegistryVersionRead,
    OrgUpdate,
    PlatformOrgInvitationRoleSlug,
)

PLATFORM_ORG_INVITATION_ROLE_SLUGS: frozenset[PlatformOrgInvitationRoleSlug] = (
    frozenset(
        {
            "organization-owner",
            "organization-admin",
            "organization-member",
        }
    )
)


class AdminOrgService(BasePlatformService):
    """Platform-level organization management."""

    service_name = "admin_org"

    async def list_organizations(self) -> Sequence[OrgRead]:
        """List all organizations."""
        stmt = select(Organization).order_by(Organization.created_at.desc())
        result = await self.session.execute(stmt)
        return OrgRead.list_adapter().validate_python(result.scalars().all())

    @audit_log(resource_type="organization", action="create", resource_id_attr="id")
    async def create_organization(self, params: OrgCreate) -> OrgRead:
        """Create a new organization with default settings and workspace."""
        org = await create_organization_with_defaults(
            self.session,
            name=params.name,
            slug=params.slug,
        )
        return OrgRead.model_validate(org)

    async def get_organization(self, org_id: uuid.UUID) -> OrgRead:
        """Get organization by ID."""
        stmt = select(Organization).where(Organization.id == org_id)
        result = await self.session.execute(stmt)
        org = result.scalar_one_or_none()
        if not org:
            raise ValueError(f"Organization {org_id} not found")
        return OrgRead.model_validate(org)

    async def _require_organization(
        self, org_id: uuid.UUID, *, for_update: bool = False
    ) -> None:
        """Ensure an organization exists."""
        stmt = select(Organization.id).where(Organization.id == org_id)
        if for_update:
            stmt = stmt.with_for_update()
        if await self.session.scalar(stmt) is None:
            raise ValueError(f"Organization {org_id} not found")

    @audit_log(resource_type="organization", action="update")
    async def update_organization(
        self, org_id: uuid.UUID, params: OrgUpdate
    ) -> OrgRead:
        """Update organization."""
        stmt = select(Organization).where(Organization.id == org_id)
        result = await self.session.execute(stmt)
        org = result.scalar_one_or_none()
        if not org:
            raise ValueError(f"Organization {org_id} not found")

        for field, value in params.model_dump(exclude_unset=True).items():
            setattr(org, field, value)

        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            if not is_unique_violation(e, "ix_organization_slug"):
                raise
            raise ValueError(f"Organization slug '{org.slug}' already exists") from e
        await self.session.refresh(org)
        return OrgRead.model_validate(org)

    @audit_log(resource_type="organization", action="delete")
    async def delete_organization(
        self,
        org_id: uuid.UUID,
        *,
        confirmation: str | None,
    ) -> None:
        """Delete organization."""
        stmt = select(Organization).where(Organization.id == org_id)
        result = await self.session.execute(stmt)
        org = result.scalar_one_or_none()
        if not org:
            raise ValueError(f"Organization {org_id} not found")

        validate_organization_delete_confirmation(org, confirmation=confirmation)
        await delete_organization_with_cleanup(
            self.session,
            organization=org,
            operator_user_id=self.role.user_id,
            include_workspace_details=can_view_org_workspace_delete_details(self.role),
        )
        await self.session.commit()
        invalidate_org_entitlement_cache(org_id)

    # Org Invitation Methods

    @audit_log(
        resource_type="organization_invitation",
        action="create",
        resource_id_attr="id",
    )
    async def create_organization_invitation(
        self,
        org_id: uuid.UUID,
        params: AdminOrgInvitationCreate,
    ) -> AdminOrgInvitationCreateResponse:
        """Create a platform-scoped invitation for an organization."""
        await self._require_organization(org_id)
        role_obj = await self._get_org_invitation_role(org_id, params.role_slug)
        # SCIM activation sweeps invitations under this lock; don't land mid-sweep.
        await lock_role_changes(self.session, org_id)

        invitation = await create_invitation_row(
            self.session,
            organization_id=org_id,
            params=InvitationCreate(
                email=params.email,
                grants=[InvitationGrant(workspace_id=None, role_id=role_obj.id)],
            ),
            invited_by=self.role.user_id,
            created_by_platform_admin=True,
        )
        await self.session.commit()

        result = await self.session.execute(
            select(Invitation)
            .where(Invitation.id == invitation.id)
            .options(selectinload(Invitation.grants))
        )
        invitation = result.scalar_one()
        return self._serialize_invitation_create(
            invitation, (role_obj.id, role_obj.name, role_obj.slug)
        )

    async def list_organization_invitations(
        self,
        org_id: uuid.UUID,
        *,
        status: InvitationStatus | None = None,
        pagination: CursorPaginationParams,
    ) -> CursorPaginatedResponse[AdminOrgInvitationRead]:
        """List platform-created invitations for an organization with pagination."""
        await self._require_organization(org_id)
        paginator = BaseCursorPaginator(self.session)
        stmt = (
            select(Invitation)
            .where(
                Invitation.organization_id == org_id,
                Invitation.created_by_platform_admin.is_(True),
            )
            .options(selectinload(Invitation.grants))
        )
        if status is not None:
            stmt = stmt.where(Invitation.status == status)
        if pagination.cursor:
            try:
                cursor_data = paginator.decode_cursor(pagination.cursor)
                cursor_id = uuid.UUID(cursor_data.id)
            except ValueError as e:
                raise TracecatValidationError(
                    "Invalid cursor for organization invitations"
                ) from e

            cursor_created_at = cursor_data.sort_value
            if not isinstance(cursor_created_at, datetime):
                raise TracecatValidationError(
                    "Invalid cursor for organization invitations"
                )

            cursor_predicate = sa.or_(
                Invitation.created_at > cursor_created_at,
                sa.and_(
                    Invitation.created_at == cursor_created_at,
                    Invitation.id > cursor_id,
                ),
            )
            if not pagination.reverse:
                cursor_predicate = sa.or_(
                    Invitation.created_at < cursor_created_at,
                    sa.and_(
                        Invitation.created_at == cursor_created_at,
                        Invitation.id < cursor_id,
                    ),
                )
            stmt = stmt.where(cursor_predicate)

        if pagination.reverse:
            stmt = stmt.order_by(
                Invitation.created_at.asc(),
                Invitation.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                Invitation.created_at.desc(),
                Invitation.id.desc(),
            )
        stmt = stmt.limit(pagination.limit + 1)

        result = await self.session.execute(stmt)
        invitations = result.scalars().all()
        has_more = len(invitations) > pagination.limit
        items = invitations[: pagination.limit]
        has_previous = pagination.cursor is not None

        next_cursor = None
        if has_more and items:
            last_invitation = items[-1]
            next_cursor = paginator.encode_cursor(
                last_invitation.id,
                sort_column="created_at",
                sort_value=last_invitation.created_at,
            )

        prev_cursor = None
        if pagination.cursor and items:
            first_invitation = items[0]
            prev_cursor = paginator.encode_cursor(
                first_invitation.id,
                sort_column="created_at",
                sort_value=first_invitation.created_at,
            )

        if pagination.reverse:
            items = list(reversed(items))
            next_cursor, prev_cursor = prev_cursor, next_cursor
            has_more, has_previous = has_previous, has_more

        roles = await self._invitation_roles(items)
        return CursorPaginatedResponse(
            items=[
                self._serialize_invitation(
                    invitation, self._resolved_role(invitation, roles)
                )
                for invitation in items
            ],
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=has_previous,
        )

    async def get_organization_invitation_token(
        self,
        org_id: uuid.UUID,
        invitation_id: uuid.UUID,
    ) -> AdminOrgInvitationTokenRead:
        """Get the raw token for a platform-created organization invitation."""
        invitation = await self._get_platform_invitation(org_id, invitation_id)
        return AdminOrgInvitationTokenRead(token=invitation.token)

    @audit_log(
        resource_type="organization_invitation",
        action="revoke",
        resource_id_attr="invitation_id",
    )
    async def revoke_organization_invitation(
        self,
        org_id: uuid.UUID,
        invitation_id: uuid.UUID,
    ) -> None:
        """Revoke a pending platform-created organization invitation."""
        invitation = await self._get_platform_invitation(org_id, invitation_id)
        if invitation.status != InvitationStatus.PENDING:
            raise TracecatValidationError(
                f"Cannot revoke invitation with status '{invitation.status}'"
            )
        await revoke_invitation_row(self.session, invitation)
        await self.session.commit()

    @audit_log(
        resource_type="organization_invitation",
        action="resend",
        resource_id_attr="invitation_id",
    )
    async def resend_organization_invitation(
        self,
        org_id: uuid.UUID,
        invitation_id: uuid.UUID,
    ) -> AdminOrgInvitationRead:
        """Re-enter a pending platform-created invitation into the email outbox."""
        invitation = await self._get_platform_invitation(org_id, invitation_id)
        await reset_invitation_email(self.session, invitation)
        await self.session.commit()
        roles = await self._invitation_roles([invitation])
        return self._serialize_invitation(
            invitation, self._resolved_role(invitation, roles)
        )

    async def _get_org_invitation_role(
        self,
        org_id: uuid.UUID,
        role_slug: PlatformOrgInvitationRoleSlug,
    ) -> DBRole:
        """Get an allowed preset organization role for platform invitations."""
        if role_slug not in PLATFORM_ORG_INVITATION_ROLE_SLUGS:
            raise TracecatValidationError("Invalid organization invitation role")

        stmt = select(DBRole).where(
            DBRole.organization_id == org_id,
            DBRole.slug == role_slug,
        )
        role_obj = await self.session.scalar(stmt)
        if role_obj is None:
            raise TracecatValidationError(
                f"Role {role_slug!r} not found for organization"
            )
        return role_obj

    async def _get_platform_invitation(
        self,
        org_id: uuid.UUID,
        invitation_id: uuid.UUID,
    ) -> Invitation:
        """Get a platform-created invitation by ID and organization."""
        await self._require_organization(org_id)
        stmt = (
            select(Invitation)
            .where(
                Invitation.id == invitation_id,
                Invitation.organization_id == org_id,
                Invitation.created_by_platform_admin.is_(True),
            )
            .options(selectinload(Invitation.grants))
        )
        invitation = await self.session.scalar(stmt)
        if invitation is None:
            raise NoResultFound
        return invitation

    @staticmethod
    def _first_grant_role_id(invitation: Invitation) -> uuid.UUID | None:
        """The role id of an invitation's first grant, if it has one."""
        # Platform-created invitations carry exactly one org-wide grant (see
        # create_organization_invitation); a grants list here would need the
        # listing to serialize all of them.
        if not invitation.grants:
            return None
        return invitation.grants[0].role_id

    async def _invitation_roles(
        self, invitations: Sequence[Invitation]
    ) -> dict[uuid.UUID, tuple[str, str | None]]:
        """Resolve each invitation's first-grant role name and slug in one query."""
        role_ids = {
            role_id
            for invitation in invitations
            if (role_id := self._first_grant_role_id(invitation)) is not None
        }
        if not role_ids:
            return {}
        rows = (
            await self.session.execute(
                select(DBRole.id, DBRole.name, DBRole.slug).where(
                    DBRole.id.in_(role_ids)
                )
            )
        ).tuples()
        return {row[0]: (row[1], row[2]) for row in rows}

    def _resolved_role(
        self,
        invitation: Invitation,
        roles: dict[uuid.UUID, tuple[str, str | None]],
    ) -> tuple[uuid.UUID, str, str | None]:
        """Pair an invitation's first-grant role id with its resolved name and slug."""
        role_id = self._first_grant_role_id(invitation)
        if role_id is None:
            raise NoResultFound("Invitation has no grants")
        name, slug = roles[role_id]
        return role_id, name, slug

    def _serialize_invitation(
        self,
        invitation: Invitation,
        role: tuple[uuid.UUID, str, str | None],
    ) -> AdminOrgInvitationRead:
        """Serialize an organization invitation for platform admin APIs."""
        return AdminOrgInvitationRead(
            id=invitation.id,
            organization_id=invitation.organization_id,
            email=invitation.email,
            role_id=role[0],
            role_name=role[1],
            role_slug=role[2],
            status=invitation.status,
            invited_by=invitation.invited_by,
            expires_at=invitation.expires_at,
            created_at=invitation.created_at,
            accepted_at=invitation.accepted_at,
            created_by_platform_admin=invitation.created_by_platform_admin,
            last_emailed_at=invitation.email_sent_at,
        )

    def _serialize_invitation_create(
        self,
        invitation: Invitation,
        role: tuple[uuid.UUID, str, str | None],
    ) -> AdminOrgInvitationCreateResponse:
        """Serialize a newly created platform admin invitation with its token."""
        return AdminOrgInvitationCreateResponse(
            **self._serialize_invitation(invitation, role).model_dump(),
            token=invitation.token,
        )

    # Org Domain Methods

    async def list_org_domains(self, org_id: uuid.UUID) -> Sequence[OrgDomainRead]:
        """List assigned domains for an organization."""
        await self._require_organization(org_id)
        stmt = (
            select(OrganizationDomain)
            .where(OrganizationDomain.organization_id == org_id)
            .order_by(
                OrganizationDomain.is_primary.desc(),
                OrganizationDomain.created_at.asc(),
                OrganizationDomain.id.asc(),
            )
        )
        result = await self.session.execute(stmt)
        return OrgDomainRead.list_adapter().validate_python(result.scalars().all())

    async def create_org_domain(
        self, org_id: uuid.UUID, params: OrgDomainCreate
    ) -> OrgDomainRead:
        """Create and assign a domain to an organization."""
        await self._require_organization(org_id, for_update=True)
        normalized = normalize_domain(params.domain)
        await self._audit_domain_event(action="create", status=AuditEventStatus.ATTEMPT)

        stmt = select(OrganizationDomain).where(
            OrganizationDomain.organization_id == org_id,
            OrganizationDomain.is_active.is_(True),
        )
        result = await self.session.execute(stmt)
        active_domains = list(result.scalars().all())
        is_primary = params.is_primary or len(active_domains) == 0

        if is_primary:
            await self._demote_active_primaries(org_id=org_id)

        domain = OrganizationDomain(
            organization_id=org_id,
            domain=normalized.domain,
            normalized_domain=normalized.normalized_domain,
            is_primary=is_primary,
            is_active=True,
            verification_method="platform_admin",
            verified_at=None,
        )
        self.session.add(domain)

        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            await self._audit_domain_event(
                action="create",
                status=AuditEventStatus.FAILURE,
            )
            if conflict := self._domain_integrity_error(
                exc, normalized.normalized_domain
            ):
                raise conflict from exc
            raise

        await self._audit_domain_event(
            action="create",
            resource_id=domain.id,
            status=AuditEventStatus.SUCCESS,
        )
        await self.session.refresh(domain)
        return OrgDomainRead.model_validate(domain)

    async def update_org_domain(
        self, org_id: uuid.UUID, domain_id: uuid.UUID, params: OrgDomainUpdate
    ) -> OrgDomainRead:
        """Update primary/active state for an organization domain."""
        await self._require_organization(org_id, for_update=True)
        domain = await self._get_org_domain(org_id=org_id, domain_id=domain_id)
        previous_primary = domain.is_primary
        previous_active = domain.is_active
        await self._audit_domain_event(
            action="update",
            resource_id=domain.id,
            status=AuditEventStatus.ATTEMPT,
        )

        if params.is_primary is True and params.is_active is False:
            await self._audit_domain_event(
                action="update",
                resource_id=domain.id,
                status=AuditEventStatus.FAILURE,
            )
            raise ValueError("Primary domain must be active")

        next_active = (
            params.is_active if params.is_active is not None else domain.is_active
        )
        next_primary = (
            params.is_primary if params.is_primary is not None else domain.is_primary
        )
        if not next_active:
            next_primary = False

        normalized_domain = domain.normalized_domain
        try:
            # Demote first: autoflush would otherwise write two active primaries.
            if next_primary:
                await self._demote_active_primaries(
                    org_id=org_id, keep_domain_id=domain.id
                )
            domain.is_active = next_active
            domain.is_primary = next_primary
            self.session.add(domain)
            await self._ensure_primary_invariant(org_id=org_id)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            await self._audit_domain_event(
                action="update",
                resource_id=domain_id,
                status=AuditEventStatus.FAILURE,
            )
            if conflict := self._domain_integrity_error(exc, normalized_domain):
                raise conflict from exc
            raise

        await self.session.refresh(domain)

        if previous_primary != domain.is_primary or previous_active != domain.is_active:
            self.logger.info(
                "Organization domain updated",
                organization_id=str(org_id),
                domain_id=str(domain.id),
                is_primary=domain.is_primary,
                is_active=domain.is_active,
            )

        await self._audit_domain_event(
            action="update",
            resource_id=domain.id,
            status=AuditEventStatus.SUCCESS,
        )

        return OrgDomainRead.model_validate(domain)

    async def delete_org_domain(self, org_id: uuid.UUID, domain_id: uuid.UUID) -> None:
        """Delete an assigned organization domain."""
        await self._require_organization(org_id, for_update=True)
        domain = await self._get_org_domain(org_id=org_id, domain_id=domain_id)
        await self._audit_domain_event(
            action="delete",
            resource_id=domain.id,
            status=AuditEventStatus.ATTEMPT,
        )

        try:
            await self.session.delete(domain)
            await self.session.flush()
            await self._ensure_primary_invariant(org_id=org_id)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            await self._audit_domain_event(
                action="delete",
                resource_id=domain_id,
                status=AuditEventStatus.FAILURE,
            )
            raise ValueError("Failed to delete organization domain") from exc

        await self._audit_domain_event(
            action="delete",
            resource_id=domain.id,
            status=AuditEventStatus.SUCCESS,
        )

    async def _audit_domain_event(
        self,
        *,
        action: AuditAction,
        status: AuditEventStatus,
        resource_id: uuid.UUID | None = None,
    ) -> None:
        """Emit audit events for organization domain operations."""
        async with AuditService.with_session(self.role, session=self.session) as svc:
            await svc.create_event(
                resource_type="organization_domain",
                action=action,
                resource_id=resource_id,
                status=status,
            )

    async def _demote_active_primaries(
        self, *, org_id: uuid.UUID, keep_domain_id: uuid.UUID | None = None
    ) -> None:
        """Demote existing active primary domains for an organization."""
        stmt = select(OrganizationDomain).where(
            OrganizationDomain.organization_id == org_id,
            OrganizationDomain.is_active.is_(True),
            OrganizationDomain.is_primary.is_(True),
        )
        if keep_domain_id is not None:
            stmt = stmt.where(OrganizationDomain.id != keep_domain_id)

        result = await self.session.execute(stmt)
        for existing_primary in result.scalars().all():
            existing_primary.is_primary = False
            self.session.add(existing_primary)
        await self.session.flush()

    async def _ensure_primary_invariant(self, *, org_id: uuid.UUID) -> None:
        """Ensure at most one active primary and deterministic fallback promotion."""
        stmt = (
            select(OrganizationDomain)
            .where(
                OrganizationDomain.organization_id == org_id,
                OrganizationDomain.is_active.is_(True),
            )
            .order_by(
                OrganizationDomain.created_at.asc(),
                OrganizationDomain.normalized_domain.asc(),
                OrganizationDomain.id.asc(),
            )
        )
        result = await self.session.execute(stmt)
        active_domains = list(result.scalars().all())

        if not active_domains:
            return

        active_primary_domains = [
            domain for domain in active_domains if domain.is_primary
        ]
        selected_primary = (
            active_primary_domains[0] if active_primary_domains else active_domains[0]
        )

        for active_domain in active_domains:
            should_be_primary = active_domain.id == selected_primary.id
            if active_domain.is_primary != should_be_primary:
                active_domain.is_primary = should_be_primary
                self.session.add(active_domain)

    async def _get_org_domain(
        self, *, org_id: uuid.UUID, domain_id: uuid.UUID
    ) -> OrganizationDomain:
        """Get a domain by ID and organization."""
        stmt = select(OrganizationDomain).where(
            OrganizationDomain.id == domain_id,
            OrganizationDomain.organization_id == org_id,
        )
        result = await self.session.execute(stmt)
        domain = result.scalar_one_or_none()
        if domain is None:
            raise ValueError(f"Domain {domain_id} not found in organization {org_id}")
        return domain

    def _domain_integrity_error(
        self, error: IntegrityError, normalized_domain: str
    ) -> ValueError | None:
        """Translate domain-related integrity errors into user-facing messages."""
        if is_unique_violation(error, "ix_org_domain_normalized_domain_active_unique"):
            return ValueError(
                f"Domain {normalized_domain!r} is already assigned to another organization"
            )
        if is_unique_violation(error, "ix_org_domain_org_primary_active_unique"):
            return ValueError("Organization already has an active primary domain")
        return None

    # Org Registry Methods

    async def list_org_repositories(
        self, org_id: uuid.UUID
    ) -> Sequence[OrgRegistryRepositoryRead]:
        """List registry repositories for an organization."""
        # Verify org exists
        await self._require_organization(org_id)

        stmt = select(RegistryRepository).where(
            RegistryRepository.organization_id == org_id
        )
        result = await self.session.execute(stmt)
        return [
            OrgRegistryRepositoryRead.model_validate(r) for r in result.scalars().all()
        ]

    async def list_org_repository_versions(
        self, org_id: uuid.UUID, repository_id: uuid.UUID
    ) -> Sequence[OrgRegistryVersionRead]:
        """List versions for a specific repository in an organization."""
        # Verify org exists
        await self._require_organization(org_id)

        # Verify repository exists and belongs to org
        repo_stmt = select(RegistryRepository).where(
            RegistryRepository.id == repository_id,
            RegistryRepository.organization_id == org_id,
        )
        repo_result = await self.session.execute(repo_stmt)
        repo = repo_result.scalar_one_or_none()
        if not repo:
            raise ValueError(
                f"Repository {repository_id} not found in organization {org_id}"
            )

        stmt = (
            select(RegistryVersion)
            .where(
                RegistryVersion.repository_id == repository_id,
                RegistryVersion.organization_id == org_id,
            )
            .order_by(RegistryVersion.created_at.desc())
        )
        result = await self.session.execute(stmt)
        return [
            OrgRegistryVersionRead.model_validate(v) for v in result.scalars().all()
        ]

    @audit_log(
        resource_type="platform_registry_repository",
        action="sync",
        resource_id_attr="repository_id",
    )
    async def sync_org_repository(
        self, org_id: uuid.UUID, repository_id: uuid.UUID, force: bool = False
    ) -> OrgRegistrySyncResponse:
        """Sync a registry repository for an organization."""
        from tracecat.git.utils import parse_git_url
        from tracecat.registry.actions.service import RegistryActionsService
        from tracecat.registry.repositories.schemas import RegistryRepositoryUpdate
        from tracecat.registry.repositories.service import RegistryReposService
        from tracecat.registry.versions.service import RegistryVersionsService
        from tracecat.settings.service import get_setting
        from tracecat.ssh import ssh_context

        # Verify org exists
        await self._require_organization(org_id)

        # Create a role for the org
        org_role = Role(
            type="service",
            service_id="tracecat-service",
            organization_id=org_id,
            scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
        )

        # Get repository
        repos_service = RegistryReposService(self.session, org_role)
        stmt = select(RegistryRepository).where(
            RegistryRepository.id == repository_id,
            RegistryRepository.organization_id == org_id,
        )
        result = await self.session.execute(stmt)
        repo = result.scalar_one_or_none()
        if not repo:
            raise ValueError(
                f"Repository {repository_id} not found in organization {org_id}"
            )

        # Check if version already exists
        versions_service = RegistryVersionsService(self.session, org_role)
        if repo.current_version_id is not None:
            current_version = await versions_service.get_version(
                repo.current_version_id
            )
            if current_version and not force:
                # Skip sync - version already exists
                self.logger.info(
                    "Skipping sync: version already exists",
                    org_id=str(org_id),
                    repository_id=str(repository_id),
                    version=current_version.version,
                )
                # Get action count
                stmt = (
                    select(RegistryRepository)
                    .options(selectinload(RegistryRepository.actions))
                    .where(RegistryRepository.id == repository_id)
                )
                result = await self.session.execute(stmt)
                refreshed_repo = result.scalar_one()
                actions_count = len(refreshed_repo.actions)

                return OrgRegistrySyncResponse(
                    success=True,
                    repository_id=repo.id,
                    origin=repo.origin,
                    version=current_version.version,
                    commit_sha=current_version.commit_sha,
                    actions_count=actions_count,
                    forced=False,
                    skipped=True,
                    message=f"Version {current_version.version} already exists. Use --force to re-sync.",
                )
            elif current_version and force:
                # Force sync: delete current version
                self.logger.info(
                    "Force sync: deleting current version",
                    org_id=str(org_id),
                    repository_id=str(repository_id),
                    version_id=str(current_version.id),
                    version=current_version.version,
                )
                await versions_service.delete_version(current_version, commit=False)
                await self.session.flush()

        actions_service = RegistryActionsService(self.session, org_role)
        last_synced_at = datetime.now(UTC)

        is_git_ssh = repo.origin.startswith("git+ssh://")

        if is_git_ssh:
            git_repo_package_name = await get_setting(
                "git_repo_package_name", role=org_role
            )
            allowed_domains_setting = await get_setting(
                "git_allowed_domains", role=org_role
            )
            allowed_domains = allowed_domains_setting or {"github.com"}
            git_url = parse_git_url(repo.origin, allowed_domains=allowed_domains)

            if config.TRACECAT__REGISTRY_SYNC_SANDBOX_ENABLED:
                sync_outcome = await actions_service.sync_actions_from_repository(
                    repo,
                    git_repo_package_name=git_repo_package_name,
                )
            else:
                async with ssh_context(
                    role=org_role, git_url=git_url, session=self.session
                ) as ssh_env:
                    sync_outcome = await actions_service.sync_actions_from_repository(
                        repo,
                        git_repo_package_name=git_repo_package_name,
                        ssh_env=ssh_env,
                    )
        else:
            sync_outcome = await actions_service.sync_actions_from_repository(repo)

        # Update repository
        self.session.expire(repo)
        await repos_service.update_repository(
            repo,
            RegistryRepositoryUpdate(
                last_synced_at=last_synced_at, commit_sha=sync_outcome.commit_sha
            ),
        )

        # Get action count
        stmt = (
            select(RegistryRepository)
            .options(selectinload(RegistryRepository.actions))
            .where(RegistryRepository.id == repository_id)
        )
        result = await self.session.execute(stmt)
        refreshed_repo = result.scalar_one()
        actions_count = len(refreshed_repo.actions)

        return OrgRegistrySyncResponse(
            success=True,
            repository_id=repo.id,
            origin=repo.origin,
            version=sync_outcome.version,
            commit_sha=sync_outcome.commit_sha,
            actions_count=actions_count,
            forced=force,
        )

    @audit_log(
        resource_type="platform_registry_version",
        action="promote",
        resource_id_attr="version_id",
    )
    async def promote_org_repository_version(
        self, org_id: uuid.UUID, repository_id: uuid.UUID, version_id: uuid.UUID
    ) -> OrgRegistryVersionPromoteResponse:
        """Promote a registry version to be the current version for an org repository."""
        # Verify org exists
        await self._require_organization(org_id)

        # Verify repository exists and belongs to org
        repo_stmt = select(RegistryRepository).where(
            RegistryRepository.id == repository_id,
            RegistryRepository.organization_id == org_id,
        )
        repo_result = await self.session.execute(repo_stmt)
        repo = repo_result.scalar_one_or_none()
        if not repo:
            raise ValueError(
                f"Repository {repository_id} not found in organization {org_id}"
            )

        # Verify version exists and belongs to repository
        version_stmt = select(RegistryVersion).where(
            RegistryVersion.id == version_id,
            RegistryVersion.repository_id == repository_id,
            RegistryVersion.organization_id == org_id,
        )
        version_result = await self.session.execute(version_stmt)
        version = version_result.scalar_one_or_none()
        if not version:
            raise ValueError(
                f"Version {version_id} not found for repository {repository_id}"
            )

        # Validate version has tarball_uri
        if not version.tarball_uri:
            raise ValueError(f"Version {version_id} does not have a tarball")

        # Store previous version info
        previous_version_id = repo.current_version_id
        previous_version_str: str | None = None
        if previous_version_id:
            prev_version_stmt = select(RegistryVersion).where(
                RegistryVersion.id == previous_version_id
            )
            prev_version_result = await self.session.execute(prev_version_stmt)
            prev_version = prev_version_result.scalar_one_or_none()
            if prev_version:
                previous_version_str = prev_version.version

        # Update repository's current version
        repo.current_version_id = version_id
        self.session.add(repo)
        await self.session.commit()
        await self.session.refresh(repo)

        return OrgRegistryVersionPromoteResponse(
            repository_id=repository_id,
            origin=repo.origin,
            previous_version_id=previous_version_id,
            previous_version=previous_version_str,
            current_version_id=version_id,
            current_version=version.version,
        )
