import contextlib
import hashlib
import os
import uuid
from collections.abc import AsyncGenerator, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users import (
    BaseUserManager,
    FastAPIUsers,
    InvalidPasswordException,
    UUIDIDMixin,
    models,
    schemas,
)
from fastapi_users.authentication import (
    AuthenticationBackend,
    CookieTransport,
    Strategy,
)
from fastapi_users.authentication.strategy.db import (
    AccessTokenDatabase,
    DatabaseStrategy,
)
from fastapi_users.db import SQLAlchemyUserDatabase
from fastapi_users.exceptions import (
    FastAPIUsersException,
    InvalidID,
    UserAlreadyExists,
    UserNotExists,
)
from fastapi_users.openapi import OpenAPIResponseType
from fastapi_users_db_sqlalchemy.access_token import SQLAlchemyAccessTokenDatabase
from pydantic import EmailStr
from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from tracecat_ee.cases.views.ownership import delete_personal_case_views
from tracecat_ee.views.service import delete_personal_views

from tracecat import config
from tracecat.audit.service import AuditService
from tracecat.auth.domain_policy import is_domain_allowed_for_org, is_org_saml_enforced
from tracecat.auth.enums import AuthErrorCode, AuthType, CredentialChangeErrorCode
from tracecat.auth.ip_allowlist import IP_ALLOWLIST_DENIED_DETAIL
from tracecat.auth.ip_allowlist_enforcement import (
    IpAllowlistAuthMethod,
    current_client_ip,
    emit_ip_allowlist_denial_audit,
    is_ip_allowed_for_org,
)
from tracecat.auth.mfa.policy import get_session_mfa_state
from tracecat.auth.schemas import UserCreate, UserUpdate
from tracecat.auth.secrets import get_user_auth_secret
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.enums import ScimConnectionStatus
from tracecat.cases.user_removal import record_user_unassigned
from tracecat.contexts import ctx_request_audit, ctx_role
from tracecat.db.engine import (
    SupportsExecute,
    get_async_session,
    get_async_session_auth_context_manager,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.locks import lock_mcp_refresh_token_users
from tracecat.db.models import (
    AccessToken,
    ExternalUser,
    OAuthAccount,
    OrganizationDomain,
    OrganizationMembership,
    ScimConnection,
    User,
    WebAuthnCredential,
)
from tracecat.db.rls import set_rls_context
from tracecat.exceptions import TracecatAuthorizationError, TracecatNotFoundError
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.organization.domains import normalize_domain
from tracecat.organization.management import ensure_single_tenant_user_defaults
from tracecat.settings.service import get_setting_from_bypass_session


class InvalidEmailException(FastAPIUsersException):
    """Exception raised on registration with an invalid email.

    The message is deliberately generic and also covers duplicate accounts:
    revealing that an email is already registered would enable account
    enumeration.
    """

    def __init__(self) -> None:
        super().__init__(
            "Please enter a valid email address. "
            "If you already have an account, sign in instead."
        )


class PermissionsException(FastAPIUsersException):
    """Exception raised on permissions error."""


_CREDENTIAL_CHANGE_ERROR_MESSAGES: dict[CredentialChangeErrorCode, str] = {
    CredentialChangeErrorCode.PASSWORD_LOGIN_NOT_ALLOWED: (
        "Your account signs in through your organization's identity provider."
    ),
    CredentialChangeErrorCode.INVALID_CURRENT_PASSWORD: (
        "Current password is incorrect."
    ),
    # Deliberately generic: also covers an email already in use, so the
    # endpoint cannot be used to enumerate accounts.
    CredentialChangeErrorCode.INVALID_EMAIL: "This email address can't be used.",
    CredentialChangeErrorCode.MEMBER_OF_OTHER_ORGANIZATION: (
        "This user also belongs to another organization. "
        "Ask a platform admin to change their email."
    ),
}


class CredentialChangeError(FastAPIUsersException):
    """An email or password change was refused."""

    def __init__(self, code: CredentialChangeErrorCode) -> None:
        self.code = code
        super().__init__(_CREDENTIAL_CHANGE_ERROR_MESSAGES[code])


class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    def __init__(self, user_db: SQLAlchemyUserDatabase[User, uuid.UUID]) -> None:
        super().__init__(user_db)
        self._user_db = user_db
        user_auth_secret = get_user_auth_secret()
        self.reset_password_token_secret = user_auth_secret
        self.verification_token_secret = user_auth_secret
        self.logger = logger.bind(unit="UserManager")
        # Store invitation token between create() and on_after_register()
        self._pending_invitation_token: str | None = None

    async def update(
        self,
        user_update: schemas.BaseUserUpdate,
        user: User,
        safe: bool = False,
        request: Request | None = None,
    ) -> User:
        """Update a user with user privileges."""
        # NOTE(security): Prevent unprivileged users from changing role or is_superuser fields
        denylist = ("role", "is_superuser")
        set_fields = user_update.model_fields_set

        role = ctx_role.get()
        is_unprivileged = role is not None and not role.is_privileged
        if not role or (
            # Not privileged and trying to change role or is_superuser
            is_unprivileged and any(field in set_fields for field in denylist)
        ):
            raise PermissionsException("Operation not permitted")

        return await super().update(user_update, user, safe=True, request=request)

    async def admin_update(
        self,
        user_update: schemas.BaseUserUpdate,
        user: User,
        request: Request | None = None,
    ) -> User:
        """Update a user with admin privileges. This is only used to bootstrap the first user."""
        return await super().update(user_update, user, safe=False, request=request)

    async def validate_password(
        self, password: str, user: schemas.BaseUserCreate | User
    ) -> None:
        if len(password) < config.TRACECAT__AUTH_MIN_PASSWORD_LENGTH:
            raise InvalidPasswordException(
                f"Password must be at least {config.TRACECAT__AUTH_MIN_PASSWORD_LENGTH} characters long"
            )

    async def validate_email(
        self, email: str, *, organization_id: uuid.UUID | None = None
    ) -> None:
        # Check if this is attempting to be the first user (superadmin)
        async with get_async_session_auth_context_manager() as session:
            if not await users_exist(session=session):
                # Only allow registration if this is the designated superadmin email
                if not config.TRACECAT__AUTH_SUPERADMIN_EMAIL:
                    self.logger.error(
                        "No superadmin email configured, but attempting first user registration"
                    )
                    raise InvalidEmailException()
                if email != config.TRACECAT__AUTH_SUPERADMIN_EMAIL:
                    self.logger.error(
                        "First user registration attempted with non-superadmin email",
                        attempted_email=email,
                        expected_email=config.TRACECAT__AUTH_SUPERADMIN_EMAIL,
                    )
                    raise InvalidEmailException()
                self.logger.info(
                    "Allowing first user registration for superadmin email", email=email
                )
                return

        # Provisioning into an organization follows its domain policy, as SAML does.
        if organization_id is not None:
            async with get_async_session_auth_context_manager() as session:
                if not await self._saml_would_admit_email(
                    session, organization_id, email
                ):
                    raise InvalidEmailException()
            return

        # For non-first users, apply normal domain validation
        allowed_domains = list(config.TRACECAT__AUTH_ALLOWED_DOMAINS)
        self.logger.debug("Allowed domains", allowed_domains=allowed_domains)
        validate_email(email=email, allowed_domains=allowed_domains)

    async def can_change_password(self, user: User) -> bool:
        """Return whether the user may sign in with, and so change, a local password."""
        return await self._is_local_password_login_allowed(user)

    async def change_password(
        self,
        user: User,
        *,
        current_password: str,
        new_password: str,
        current_token: str,
    ) -> User:
        """Change the user's password and sign out their other sessions.

        Raises:
            CredentialChangeError: If local password login is not allowed or
                the current password is wrong.
            InvalidPasswordException: If the new password fails validation.
        """
        await self._verify_current_password(user, current_password)
        await self.validate_password(new_password, user)
        # user_db.update commits, so the session revocation lands atomically
        # with the new hash.
        await self._user_db.session.execute(
            delete(AccessToken).where(
                AccessToken.user_id == user.id,
                AccessToken.token != current_token,
            )
        )
        user = await self.user_db.update(
            user, {"hashed_password": self.password_helper.hash(new_password)}
        )
        self.logger.info("User changed their password", user_id=str(user.id))
        await self._emit_credential_change_audit(user=user, changed_field="password")
        return user

    async def set_email(
        self,
        user: User,
        *,
        new_email: str,
        organization_id: OrganizationID | None = None,
    ) -> User:
        """Change a user's sign-in email on an admin's behalf and sign them out.

        There is no mailbox verification, so this is not self-service. The new
        email must pass registration validation, sit on a verified domain of
        every member organization that has domains, and not sit on a domain
        claimed by an organization the user is not a member of.

        Args:
            user: The user whose email changes.
            new_email: The new sign-in email.
            organization_id: The acting admin's organization. When set, the
                user must belong to no other organization, so one tenant's
                admin can't change another tenant's login.

        Raises:
            CredentialChangeError: If the user belongs to another organization
                or the new email can't be used.
        """
        if organization_id is not None:
            org_ids = await self._list_user_org_ids(user.id)
            if org_ids - {organization_id}:
                raise CredentialChangeError(
                    CredentialChangeErrorCode.MEMBER_OF_OTHER_ORGANIZATION
                )
        if new_email == user.email:
            return user
        await self._validate_new_email(user, new_email)
        # user_db.update commits, so the session revocation lands atomically
        # with the new email.
        await self._user_db.session.execute(
            delete(AccessToken).where(AccessToken.user_id == user.id)
        )
        email_taken = False
        try:
            user = await self.user_db.update(
                user, {"email": new_email, "is_verified": False}
            )
        except IntegrityError:
            # Lost a race with another account claiming the same email.
            await self._user_db.session.rollback()
            email_taken = True
        # Raised outside the handler so the database error isn't chained on.
        if email_taken:
            raise CredentialChangeError(CredentialChangeErrorCode.INVALID_EMAIL)
        self.logger.info("User email changed by an admin", user_id=str(user.id))
        return user

    async def _verify_current_password(self, user: User, password: str) -> None:
        if not await self._is_local_password_login_allowed(user):
            raise CredentialChangeError(
                CredentialChangeErrorCode.PASSWORD_LOGIN_NOT_ALLOWED
            )
        verified, _ = self.password_helper.verify_and_update(
            password, user.hashed_password
        )
        if not verified:
            raise CredentialChangeError(
                CredentialChangeErrorCode.INVALID_CURRENT_PASSWORD
            )

    async def _validate_new_email(self, user: User, email: str) -> None:
        invalid = CredentialChangeError(CredentialChangeErrorCode.INVALID_EMAIL)
        # Registering with the superadmin email grants platform admin, so the
        # bootstrap account can't give it up and no one else can take it.
        if superadmin_email := config.TRACECAT__AUTH_SUPERADMIN_EMAIL:
            reserved = superadmin_email.lower()
            if reserved in (user.email.lower(), email.lower()):
                raise invalid
        try:
            await self.validate_email(email)
        except InvalidEmailException:
            raise invalid from None

        try:
            normalized_domain = normalize_domain(
                email.rpartition("@")[2]
            ).normalized_domain
        except ValueError:
            raise invalid from None

        # An organization that has verified domains keeps its members' emails
        # on them. Organizations without domains don't restrict basic-auth
        # emails, matching registration.
        org_ids = await self._list_user_org_ids(user.id)
        statement = select(
            OrganizationDomain.organization_id, OrganizationDomain.normalized_domain
        ).where(
            OrganizationDomain.organization_id.in_(org_ids),
            OrganizationDomain.is_active.is_(True),
        )
        async with get_async_session_auth_context_manager() as session:
            rows = (await session.execute(statement)).tuples().all()
        domains_by_org: dict[OrganizationID, set[str]] = {}
        for org_id, domain in rows:
            domains_by_org.setdefault(org_id, set()).add(domain)
        if any(normalized_domain not in d for d in domains_by_org.values()):
            raise invalid

        domain_org_id = await self._get_org_id_for_email_domain(email)
        if domain_org_id is not None and domain_org_id not in org_ids:
            raise invalid

        existing = await self.user_db.get_by_email(email)
        if existing is not None and existing.id != user.id:
            raise invalid

    async def _emit_credential_change_audit(
        self, *, user: User, changed_field: str
    ) -> None:
        """Emit a platform-scoped event for a self-service credential change."""
        audit_role = PlatformRole(
            type="user",
            user_id=user.id,
            service_id="tracecat-api",
        )
        try:
            async with AuditService.with_session(
                role=audit_role,
                audit_sink="platform",
            ) as audit_svc:
                await audit_svc.create_event(
                    resource_type="user",
                    action="update",
                    resource_id=user.id,
                    data={"changed_fields": [changed_field]},
                    include_actor_label=False,
                )
        except Exception as exc:
            self.logger.warning(
                "Failed to emit credential change audit event",
                user_id=str(user.id),
                changed_field=changed_field,
                audit_sink="platform",
                error=str(exc),
            )

    async def authenticate(self, credentials: OAuth2PasswordRequestForm) -> User | None:
        """Authenticate local email/password and enforce platform/org policy."""
        user = await super().authenticate(credentials)
        if user is None:
            return None
        if not await self._is_local_password_login_allowed(user):
            self.logger.info(
                "Blocked local email/password login by auth policy",
                user_id=str(user.id),
                email=user.email,
            )
            return None
        await self._enforce_login_ip_allowlist(user, auth_method="basic")
        return user

    async def _enforce_login_ip_allowlist(
        self,
        user: User,
        *,
        organization_id: OrganizationID | None = None,
        auth_method: IpAllowlistAuthMethod | None = None,
    ) -> None:
        """Reject a login whose client IP no member organization admits.

        With explicit org context (SAML) only that org's allowlist applies.
        Otherwise the login succeeds if at least one of the user's organizations
        admits the IP; requests scoped to a denying org are still rejected by
        the per-request check. Platform superusers bypass (break-glass).

        Raises:
            HTTPException(403): If every candidate organization denies the IP.
        """
        if user.is_superuser:
            return
        org_ids = (
            {organization_id}
            if organization_id is not None
            else await self._list_user_org_ids(user.id)
        )
        if not org_ids:
            return
        client_ip = current_client_ip()
        for org_id in org_ids:
            if await is_ip_allowed_for_org(org_id, client_ip):
                return
        self.logger.warning(
            "Blocked login by organization IP allowlist",
            user_id=str(user.id),
            client_ip=str(client_ip) if client_ip else None,
        )
        # Match on_after_login: only emit to an organization sink when the login
        # carries explicit org context (SAML). Unscoped logins (basic/OIDC) emit
        # to the platform sink only so client IP/User-Agent are never fanned out
        # to unrelated member organizations.
        if organization_id is not None:
            audit_role = Role(
                type="user",
                user_id=user.id,
                organization_id=organization_id,
                service_id="tracecat-api",
            )
            await emit_ip_allowlist_denial_audit(
                role=audit_role,
                organization_id=organization_id,
                operation="sign_in",
                auth_method=auth_method,
                audit_sink="organization",
            )
        else:
            platform_audit_role = PlatformRole(
                type="user",
                user_id=user.id,
                service_id="tracecat-api",
            )
            await emit_ip_allowlist_denial_audit(
                role=platform_audit_role,
                organization_id=None,
                operation="sign_in",
                auth_method=auth_method,
                audit_sink="platform",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=IP_ALLOWLIST_DENIED_DETAIL,
        )

    async def _is_local_password_login_allowed(self, user: User) -> bool:
        if AuthType.BASIC not in config.TRACECAT__AUTH_TYPES:
            return False

        # An IdP-provisioned user holds a generated password the IdP cannot
        # revoke. Require the org's SSO only when it would admit them.
        if await self._requires_external_login(user.id, user.email):
            return False

        org_ids = await self._list_user_org_ids(user.id)
        if not org_ids:
            return True

        target_org_id = await self._resolve_target_org_for_email(user.email, org_ids)
        if target_org_id is not None:
            # Even with a domain-matched org, block local auth if any membership
            # enforces SAML to avoid cross-org policy bypass.
            return not await self._any_org_saml_enforced(org_ids)

        if len(org_ids) == 1:
            return not await self._is_org_saml_enforced(next(iter(org_ids)))

        # If org is ambiguous (multi-org user with no matching domain), block if any
        # org membership enforces SAML to avoid bypassing org login policy.
        return not await self._any_org_saml_enforced(org_ids)

    async def _list_user_org_ids(self, user_id: uuid.UUID) -> set[OrganizationID]:
        # Presence already covers workspace-only paths, which bind the user to
        # that org's login policy.
        statement = select(OrganizationMembership.organization_id).where(
            OrganizationMembership.user_id == user_id
        )
        async with get_async_session_auth_context_manager() as session:
            result = await session.execute(statement)
            return set(result.scalars().all())

    async def _resolve_target_org_for_email(
        self, email: str, org_ids: set[OrganizationID]
    ) -> OrganizationID | None:
        organization_id = await self._get_org_id_for_email_domain(email)
        if organization_id is None or organization_id not in org_ids:
            return None
        return organization_id

    async def _get_org_id_for_email_domain(self, email: str) -> OrganizationID | None:
        _, _, email_domain = email.rpartition("@")
        if not email_domain:
            return None

        try:
            normalized_domain = normalize_domain(email_domain).normalized_domain
        except ValueError:
            return None

        statement = select(OrganizationDomain.organization_id).where(
            OrganizationDomain.normalized_domain == normalized_domain,
            OrganizationDomain.is_active.is_(True),
        )
        async with get_async_session_auth_context_manager() as session:
            result = await session.execute(statement)
            return result.scalar_one_or_none()

    async def _is_org_saml_enforced(self, org_id: OrganizationID) -> bool:
        async with get_async_session_auth_context_manager() as session:
            return await is_org_saml_enforced(session, org_id)

    async def _any_org_saml_enforced(self, org_ids: set[OrganizationID]) -> bool:
        for org_id in org_ids:
            if await self._is_org_saml_enforced(org_id):
                return True
        return False

    async def _requires_external_login(self, user_id: uuid.UUID, email: str) -> bool:
        """Require the org's SAML login for active, admitted SCIM users.

        Only for an organization whose SAML would actually admit them: the SAML
        callback rejects an email outside the organization's active domains, so
        forcing external login there would leave the account no way in. Platform
        OIDC does not count: it is not the organization's identity provider.
        """
        statement = (
            select(ExternalUser.organization_id)
            .join(
                ScimConnection,
                ScimConnection.organization_id == ExternalUser.organization_id,
            )
            .join(
                OrganizationMembership,
                (OrganizationMembership.organization_id == ExternalUser.organization_id)
                & (OrganizationMembership.user_id == ExternalUser.user_id),
            )
            .where(
                ExternalUser.user_id == user_id,
                ExternalUser.active.is_(True),
                ScimConnection.status == ScimConnectionStatus.ACTIVE,
            )
        )
        async with get_async_session_auth_context_manager() as session:
            result = await session.execute(statement)
            org_ids = result.scalars().all()
            if not org_ids:
                return False
            if AuthType.SAML in config.TRACECAT__AUTH_TYPES:
                for org_id in org_ids:
                    if not await get_setting_from_bypass_session(
                        "saml_enabled",
                        organization_id=org_id,
                        session=session,
                        default=True,
                    ):
                        continue
                    if await self._saml_would_admit_email(session, org_id, email):
                        return True
            return False

    async def _saml_would_admit_email(
        self, session: SupportsExecute, org_id: OrganizationID, email: str
    ) -> bool:
        """Apply the SAML callback's domain policy for one organization."""
        _, _, email_domain = email.rpartition("@")
        if not email_domain:
            return False
        try:
            normalized_domain = normalize_domain(email_domain).normalized_domain
        except ValueError:
            return False

        active_domains = set(
            (
                await session.execute(
                    select(OrganizationDomain.normalized_domain).where(
                        OrganizationDomain.organization_id == org_id,
                        OrganizationDomain.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        return is_domain_allowed_for_org(
            normalized_domain=normalized_domain, active_domains=active_domains
        )

    async def _is_saml_enforced_for_oauth(self, email: str) -> bool:
        """Check if SAML enforcement blocks OAuth for this email.

        Checks both the email-domain-mapped org *and* all orgs the user is a
        member of, matching the policy applied to local password logins.
        """
        if AuthType.SAML not in config.TRACECAT__AUTH_TYPES:
            return False

        # 1. Domain-based check: the org owning this email domain enforces SAML
        _, _, email_domain = email.rpartition("@")
        if email_domain:
            org_id = await self._get_org_id_for_email_domain(email)
            if org_id is not None and await self._is_org_saml_enforced(org_id):
                return True

        # 2. Membership-based check: the user belongs to any enforced org
        try:
            user = await self.get_by_email(email)
        except UserNotExists:
            return False
        org_ids = await self._list_user_org_ids(user.id)
        if not org_ids:
            return False
        return await self._any_org_saml_enforced(org_ids)

    async def oauth_callback(
        self,
        oauth_name: str,
        access_token: str,
        account_id: str,
        account_email: str,
        expires_at: int | None = None,
        refresh_token: str | None = None,
        request: Request | None = None,
        *,
        associate_by_email: bool = False,
        is_verified_by_default: bool = False,
    ) -> User:  # ty: ignore[incompatible-method-override]
        await self.validate_email(account_email)
        if await self._is_saml_enforced_for_oauth(account_email):
            self.logger.info(
                "Blocked OAuth login by SAML enforcement policy",
                email=account_email,
                oauth_name=oauth_name,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": AuthErrorCode.SAML_ENFORCED,
                    "message": "SAML authentication is enforced for this organization",
                },
            )
        user = await super().oauth_callback(
            oauth_name,
            access_token,
            account_id,
            account_email,
            expires_at,
            refresh_token,
            request,
            associate_by_email=associate_by_email,
            is_verified_by_default=is_verified_by_default,
        )  # ty: ignore[invalid-argument-type]
        await self._enforce_login_ip_allowlist(user, auth_method="oidc")
        return user

    async def create(
        self,
        user_create: schemas.BaseUserCreate,
        safe: bool = False,
        request: Request | None = None,
    ) -> User:
        await self.validate_email(user_create.email)

        # Extract and store invitation token for use in on_after_register()
        # This allows atomic invitation acceptance during registration
        if isinstance(user_create, UserCreate) and user_create.invitation_token:
            self._pending_invitation_token = user_create.invitation_token

        try:
            return await super().create(user_create, safe, request)
        except UserAlreadyExists:
            # NOTE(security): Bypass fastapi users exception handler
            raise InvalidEmailException() from None

    async def on_after_login(
        self,
        user: User,
        request: Request | None = None,
        response: Response | None = None,
        *,
        organization_id: OrganizationID | None = None,
    ) -> None:
        # Update last login info
        try:
            now = datetime.now(UTC)
            await self.user_db.update(user, update_dict={"last_login_at": now})
        except Exception as e:
            self.logger.warning(
                "Failed to update last login info",
                user_id=user.id,
                user=user.email,
                error=e,
            )
        # Only fan out to an organization sink when the login carries explicit
        # org context (e.g. SAML against a specific org). A context-less login
        # (basic/OIDC) has no org scope, so it is recorded in the platform sink
        # only and must not be attributed into org-controlled audit sinks.
        org_ids = {organization_id} if organization_id is not None else set()
        await self._emit_auth_success_audit(
            user=user,
            auth_method=self._auth_method_from_request(request),
            org_ids=org_ids,
        )

    async def on_after_register(
        self, user: User, request: Request | None = None
    ) -> None:
        self.logger.info("User registered", user_id=str(user.id), email=user.email)
        await self._emit_user_create_audit(user=user)

        # Promote to superuser if email matches configured superadmin email
        # No count/lock needed - email uniqueness ensures only one user can have this email
        superadmin_email = config.TRACECAT__AUTH_SUPERADMIN_EMAIL
        if superadmin_email and user.email == superadmin_email:
            update_params = UserUpdate(is_superuser=True)
            user = await self.admin_update(user_update=update_params, user=user)
            self.logger.info("User promoted to superadmin", email=user.email)

        # Accept invitation atomically if token was provided during registration
        # This eliminates race conditions in the invitation flow
        org_ids: set[OrganizationID] = set()
        if self._pending_invitation_token:
            if invitation_org_id := await self._accept_invitation_atomically(user):
                org_ids.add(invitation_org_id)

        if default_org_id := await ensure_single_tenant_user_defaults(
            user_id=user.id,
            is_superuser=user.is_superuser,
        ):
            org_ids.add(default_org_id)

    async def _accept_invitation_atomically(self, user: User) -> OrganizationID | None:
        """Accept an invitation during registration if a token was provided.

        Errors during invitation acceptance are logged but do NOT fail registration.
        This ensures users can still register even if the invitation is invalid/expired.
        """
        # Import here to avoid circular import (invitations.service imports from auth.users)
        from tracecat.invitations.service import accept_invitation_for_user

        token = self._pending_invitation_token
        self._pending_invitation_token = None  # Clear to prevent reuse

        if not token:
            return None

        try:
            async with get_async_session_bypass_rls_context_manager() as session:
                invitation = await accept_invitation_for_user(
                    session, user_id=user.id, token=token
                )
                self.logger.info(
                    "Invitation accepted during registration",
                    user_id=str(user.id),
                    email=user.email,
                    org_id=str(invitation.organization_id),
                )
                return invitation.organization_id
        except TracecatNotFoundError:
            self.logger.warning(
                "Invitation token not found during registration",
                user_id=str(user.id),
                email=user.email,
            )
        except TracecatAuthorizationError as e:
            self.logger.warning(
                "Invitation acceptance failed during registration",
                user_id=str(user.id),
                email=user.email,
                error=str(e),
            )
        return None

    async def _emit_user_create_audit(self, *, user: User) -> None:
        """Emit a platform-scoped lifecycle event for self-service registration."""
        audit_role = PlatformRole(
            type="user",
            user_id=user.id,
            service_id="tracecat-api",
        )
        try:
            async with AuditService.with_session(
                role=audit_role,
                audit_sink="platform",
            ) as audit_svc:
                await audit_svc.create_event(
                    resource_type="user",
                    action="create",
                    resource_id=user.id,
                )
        except Exception as exc:
            self.logger.warning(
                "Failed to emit user registration audit event",
                user_id=str(user.id),
                action="create",
                audit_sink="platform",
                error=str(exc),
            )

    def _auth_method_from_request(self, request: Request | None) -> str:
        """Return a coarse auth method label without user-provided data."""
        if request is None:
            return "unknown"
        path = request.url.path
        if path.startswith("/auth/saml"):
            return "saml"
        if path.startswith("/auth/oauth"):
            return "oidc"
        if path.startswith("/auth/register"):
            return "basic"
        if path.startswith("/auth/login"):
            return "basic"
        return "unknown"

    async def _emit_auth_success_audit(
        self,
        *,
        user: User,
        auth_method: str,
        org_ids: set[OrganizationID] | None = None,
    ) -> None:
        """Emit sanitized auth success events to the relevant audit sinks.

        ``org_ids`` is the set of organizations the login is explicitly scoped
        to. It is empty (or ``None``) for context-less logins (basic/OIDC),
        which are recorded in the platform sink only. Organization-scoped sinks
        receive a sign-in event only for orgs in ``org_ids`` -- we never fan out
        across all of a user's memberships for a login that carried no org
        context, since that would attribute a non-org-specific login (including
        platform-superuser sessions) into org-controlled audit sinks.
        """
        if user.is_superuser:
            audit_role = PlatformRole(
                type="user",
                user_id=user.id,
                service_id="tracecat-api",
            )
            try:
                async with AuditService.with_session(
                    role=audit_role,
                    audit_sink="platform",
                ) as audit_svc:
                    await audit_svc.create_event(
                        resource_type="auth",
                        action="sign_in",
                        resource_id=user.id,
                        data={"auth_method": auth_method},
                        include_actor_label=False,
                    )
            except Exception as exc:
                self.logger.warning(
                    "Failed to emit auth audit event",
                    user_id=str(user.id),
                    action="sign_in",
                    audit_sink="platform",
                    error=str(exc),
                )

        for org_id in org_ids or set():
            audit_role = Role(
                type="user",
                user_id=user.id,
                organization_id=org_id,
                service_id="tracecat-api",
            )
            for audit_sink in ("platform", "organization"):
                try:
                    async with AuditService.with_session(
                        role=audit_role,
                        audit_sink=audit_sink,
                    ) as audit_svc:
                        await audit_svc.create_event(
                            resource_type="auth",
                            action="sign_in",
                            resource_id=user.id,
                            data={"auth_method": auth_method},
                            include_actor_label=False,
                        )
                except Exception as exc:
                    self.logger.warning(
                        "Failed to emit auth audit event",
                        user_id=str(user.id),
                        organization_id=str(org_id),
                        action="sign_in",
                        audit_sink=audit_sink,
                        error=str(exc),
                    )

    async def forgot_password(self, user: User, request: Request | None = None) -> None:
        """Start a reset, unless auth policy forbids this user a local password."""
        # Mint no token at all: a reset the user could never use is a confusing
        # state, and the router returns 202 either way so nothing is leaked.
        if not await self._is_local_password_login_allowed(user):
            self.logger.info(
                "Blocked password reset request by auth policy",
                user_id=str(user.id),
            )
            return
        await super().forgot_password(user, request)

    async def on_after_forgot_password(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        self.logger.info(
            f"User {user.id} has forgot their password. Reset token: {token}"
        )

    async def on_after_request_verify(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        self.logger.info(
            f"Verification requested for user {user.id}. Verification token: {token}"
        )

    async def on_before_delete(
        self, user: User, request: Request | None = None
    ) -> None:
        # The user delete cascades to refresh tokens and memberships; lock
        # first so a concurrent MCP token rotation cannot deadlock with it.
        session = self._user_db.session
        await lock_mcp_refresh_token_users(session, [user.id])
        # Only a platform superuser reaches this route, and the cleanup below
        # spans every workspace. The route's session starts before its role
        # is known, so switch it to the platform bypass for this transaction.
        actor = ctx_role.get()
        actor_id = actor.user_id if actor is not None else None
        await set_rls_context(
            session, org_id=None, workspace_id=None, user_id=actor_id, bypass=True
        )
        await delete_personal_case_views(session, user.id)
        await delete_personal_views(session, user.id)
        await record_user_unassigned(session, user.id, actor_id=actor_id)

    async def saml_callback(
        self,
        *,
        email: str,
        organization_id: uuid.UUID | None = None,
        associate_by_email: bool = True,
        is_verified_by_default: bool = True,
        allow_auto_provisioning: bool = True,
    ) -> User:
        """
        Handle the callback after a successful SAML authentication.

        :param email: Email of the user from SAML response.
        :param associate_by_email: If True, associate existing user with the same email. Defaults to True.
        :param is_verified_by_default: If True, set is_verified flag for new users. Defaults to True.
        :param allow_auto_provisioning: If True, create new user accounts on first SAML login.
            When False, only existing users can authenticate.
        :return: A user.
        """
        user = await self.provision_user_by_email(
            email=email,
            organization_id=organization_id,
            associate_by_email=associate_by_email,
            is_verified_by_default=is_verified_by_default,
            allow_auto_provisioning=allow_auto_provisioning,
        )
        await self._enforce_login_ip_allowlist(
            user, organization_id=organization_id, auth_method="saml"
        )
        self.logger.info(f"User {user.id} authenticated via SAML.")
        return user

    async def provision_user_by_email(
        self,
        *,
        email: str,
        organization_id: uuid.UUID | None = None,
        associate_by_email: bool = True,
        is_verified_by_default: bool = True,
        allow_auto_provisioning: bool = True,
    ) -> User:
        """Create or link an account without authenticating a login request."""
        await self.validate_email(email, organization_id=organization_id)
        try:
            user = await self.get_by_email(email)
            if not associate_by_email:
                raise UserAlreadyExists()
        except UserNotExists as e:
            if not allow_auto_provisioning:
                self.logger.info(
                    "SAML login denied: auto-provisioning disabled and user does not exist",
                    email=email,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Authentication failed",
                ) from e
            # Create account
            password = self.password_helper.generate()
            user_dict = {
                "email": email,
                "hashed_password": self.password_helper.hash(password),
                "is_verified": is_verified_by_default,
            }
            user = await self.user_db.create(user_dict)
            await self.on_after_register(user)

        return user


@dataclass(frozen=True, slots=True)
class UserWithWebAuthnStatus:
    """User loaded together with whether they have an enrolled WebAuthn key."""

    user: User
    has_credentials: bool


class TracecatSQLAlchemyUserDatabase(SQLAlchemyUserDatabase[User, uuid.UUID]):
    """User database adapter that loads ``User.oauth_accounts`` only on OAuth paths.

    ``User.oauth_accounts`` uses ``lazy="select"`` so ordinary ``User`` lookups
    (cookie auth, case assignees, comments, member lists) do not issue an extra
    ``SELECT oauth_account.*`` query. OAuth login and account-linking paths
    explicitly load ``oauth_accounts`` here before accessing it.
    """

    async def get_with_webauthn_status(
        self, id: uuid.UUID
    ) -> UserWithWebAuthnStatus | None:
        """Load a user and whether they have any enrolled WebAuthn key in one query."""
        user_id_col = User.__table__.c.id
        statement = select(
            User,
            exists().where(WebAuthnCredential.user_id == user_id_col),
        ).where(user_id_col == id)
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            return None
        return UserWithWebAuthnStatus(user=row[0], has_credentials=bool(row[1]))

    async def get_by_oauth_account(self, oauth: str, account_id: str) -> User | None:
        if self.oauth_account_table is None:
            raise NotImplementedError()

        statement = (
            select(User)
            .options(selectinload(User.oauth_accounts))
            .join(OAuthAccount)
            .where(OAuthAccount.oauth_name == oauth)
            .where(OAuthAccount.account_id == account_id)
        )
        return await self._get_user(statement)

    async def add_oauth_account(self, user: User, create_dict: dict[str, Any]) -> User:
        if self.oauth_account_table is None:
            raise NotImplementedError()

        await self.session.refresh(user)
        await self.session.refresh(user, attribute_names=["oauth_accounts"])
        oauth_account = OAuthAccount(**create_dict)
        self.session.add(oauth_account)
        user.oauth_accounts.append(oauth_account)
        self.session.add(user)

        await self.session.commit()

        return user


async def get_user_db(session: AsyncSession = Depends(get_async_session)):
    yield TracecatSQLAlchemyUserDatabase(session, User, OAuthAccount)


async def get_access_token_db(
    session: AsyncSession = Depends(get_async_session),
) -> AsyncGenerator[SQLAlchemyAccessTokenDatabase[AccessToken], None]:
    yield SQLAlchemyAccessTokenDatabase(session, AccessToken)


def get_user_db_context(
    session: AsyncSession,
) -> contextlib.AbstractAsyncContextManager[SQLAlchemyUserDatabase[User, uuid.UUID]]:
    return contextlib.asynccontextmanager(get_user_db)(session=session)


async def get_user_manager(
    user_db: SQLAlchemyUserDatabase[User, uuid.UUID] = Depends(get_user_db),
) -> AsyncGenerator[UserManager, None]:
    yield UserManager(user_db)


def get_user_manager_context(
    user_db: SQLAlchemyUserDatabase[User, uuid.UUID],
) -> contextlib.AbstractAsyncContextManager[UserManager]:
    return contextlib.asynccontextmanager(get_user_manager)(user_db=user_db)


def _get_cookie_name() -> str:
    """Get the cookie name, respecting environment variable override or generating a stable one.

    Returns:
        Cookie name from environment variable if set, a stable generated name in development,
        or None to use the default cookie name.
    """
    # Allow explicit override via environment variable (for backward compatibility)
    if env_cookie_name := (
        os.environ.get("TRACECAT__DEV_COOKIE_NAME")
        or os.environ.get("TRACECAT__COOKIE_NAME")
    ):
        return env_cookie_name

    # Only generate stable cookie name in development mode
    if config.TRACECAT__APP_ENV == "development":
        """Generate a stable cookie name unique to this tracecat instance.

        Uses the Docker Compose project name (COMPOSE_PROJECT_NAME) if available,
        which provides a stable, instance-specific identifier. Falls back to a hash
        of stable configuration values if not in a Docker Compose environment.

        This ensures each instance gets a unique cookie name that remains consistent
        across restarts, preventing cookie conflicts when running multiple instances.

        Returns:
            A stable cookie name like 'tracecat_auth_<project_name>' or 'tracecat_auth_<hash>'.
        """
        # Prefer Docker Compose project name (most stable and human-readable)
        from slugify import slugify

        if compose_project_name := os.environ.get("COMPOSE_PROJECT_NAME"):
            return f"tracecat_auth_{slugify(compose_project_name)}"

        # Fallback: use hash of stable instance configuration
        # Use public app URL as primary source of uniqueness (unique per instance)
        # The DB URI and internal API URL are typically the same across Docker instances
        # since they use internal Docker network addresses
        stable_value = config.TRACECAT__PUBLIC_APP_URL

        # Generate a short hash (first 8 characters of SHA256)
        hash_obj = hashlib.sha256(stable_value.encode())
        hash_hex = hash_obj.hexdigest()[:8]

        return f"tracecat_auth_{hash_hex}"

    # In production/staging, use default cookie name (None)
    return "fastapiusersauth"


cookie_transport = CookieTransport(
    cookie_name=_get_cookie_name(),
    cookie_max_age=config.SESSION_EXPIRE_TIME_SECONDS,
    cookie_secure=config.TRACECAT__PUBLIC_API_URL.startswith("https"),
)


class SessionMetadataDatabaseStrategy(DatabaseStrategy[User, uuid.UUID, AccessToken]):
    """Database session strategy that records client metadata on the token.

    Captures the client IP and User-Agent when a session is created and
    refreshes ``last_seen_at`` on reads, throttled so an active session incurs
    at most one write per ``SESSION_LAST_SEEN_UPDATE_INTERVAL_SECONDS``.
    """

    def _create_access_token_dict(self, user: User) -> dict[str, Any]:
        token_dict = super()._create_access_token_dict(user)
        now = datetime.now(UTC)
        token_dict["last_seen_at"] = now
        if audit := ctx_request_audit.get():
            # AccessToken.ip_address is varchar(45) and user_agent is
            # varchar(512), while audit.raw_user_agent may hold up to
            # RAW_USER_AGENT_MAX_LENGTH (1024) characters.
            token_dict["ip_address"] = audit.client_ip[:45] if audit.client_ip else None
            token_dict["user_agent"] = (
                audit.raw_user_agent[:512] if audit.raw_user_agent else None
            )
        return token_dict

    async def read_token(
        self, token: str | None, user_manager: BaseUserManager[User, uuid.UUID]
    ) -> User | None:
        if token is None:
            return None

        max_age = None
        if self.lifetime_seconds:
            max_age = datetime.now(UTC) - timedelta(seconds=self.lifetime_seconds)

        access_token = await self.database.get_by_token(token, max_age)
        if access_token is None:
            return None

        has_credentials: bool | None = None
        try:
            parsed_user_id = user_manager.parse_id(access_token.user_id)
            if (
                access_token.mfa_verified_at is None
                and isinstance(self.database, SQLAlchemyAccessTokenDatabase)
                and isinstance(user_manager, UserManager)
                and isinstance(user_manager.user_db, TracecatSQLAlchemyUserDatabase)
                and type(user_manager).get is BaseUserManager.get
                and "get" not in vars(user_manager)
            ):
                # Fetch the user row and live WebAuthn enrollment flag in one
                # round-trip: avoids a separate query without process-local
                # caching, so first-key enrollment takes effect immediately
                # across all API workers.
                user_with_mfa = await user_manager.user_db.get_with_webauthn_status(
                    parsed_user_id
                )
                if user_with_mfa is None:
                    return None
                user = user_with_mfa.user
                has_credentials = user_with_mfa.has_credentials
            else:
                user = await user_manager.get(parsed_user_id)
        except (UserNotExists, InvalidID):
            return None

        # A session waiting on a security key challenge or enrollment is not
        # signed in. Only the /auth/mfa routes accept it.
        if isinstance(self.database, SQLAlchemyAccessTokenDatabase):
            mfa_state = await get_session_mfa_state(
                self.database.session,
                user,
                access_token,
                has_credentials=has_credentials,
            )
            if mfa_state.is_pending:
                return None

        await self._touch_last_seen(access_token)
        return user

    async def _touch_last_seen(self, access_token: AccessToken) -> None:
        now = datetime.now(UTC)
        stale_before = now - timedelta(
            seconds=config.SESSION_LAST_SEEN_UPDATE_INTERVAL_SECONDS
        )
        if (
            access_token.last_seen_at is not None
            and access_token.last_seen_at > stale_before
        ):
            return
        if not isinstance(self.database, SQLAlchemyAccessTokenDatabase):
            return
        # Conditional UPDATE so concurrent requests on the same session issue at
        # most one write per interval and never move the timestamp backwards.
        statement = (
            update(AccessToken)
            .where(
                AccessToken.id == access_token.id,
                or_(
                    AccessToken.last_seen_at.is_(None),
                    AccessToken.last_seen_at < stale_before,
                ),
            )
            .values(last_seen_at=now)
        )
        try:
            await self.database.session.execute(statement)
            await self.database.session.commit()
        except Exception as e:
            logger.warning(
                "Failed to update session last seen",
                session_id=access_token.id,
                error=e,
            )


def get_database_strategy(
    access_token_db: AccessTokenDatabase[AccessToken] = Depends(get_access_token_db),
) -> DatabaseStrategy[User, uuid.UUID, AccessToken]:
    strategy = SessionMetadataDatabaseStrategy(
        access_token_db,
        lifetime_seconds=config.SESSION_EXPIRE_TIME_SECONDS,
    )

    return strategy


auth_backend: AuthenticationBackend[User, uuid.UUID] = AuthenticationBackend(
    name="database",
    transport=cookie_transport,
    get_strategy=get_database_strategy,
)

AuthBackendStrategyDep = Annotated[
    Strategy[models.UP, models.ID], Depends(auth_backend.get_strategy)
]
UserManagerDep = Annotated[UserManager, Depends(get_user_manager)]


class FastAPIUserWithLogoutRouter(FastAPIUsers[models.UP, models.ID]):
    def get_logout_router(
        self,
        backend: AuthenticationBackend[models.UP, models.ID],
        requires_verification: bool = config.TRACECAT__AUTH_REQUIRE_EMAIL_VERIFICATION,
    ) -> APIRouter:
        """
        Provide a router for logout only for OAuth/OIDC Flows.
        This way the login router does not need to be included
        """
        router = APIRouter()
        get_current_user_token = self.authenticator.current_user_token(
            active=True, verified=requires_verification
        )
        logout_responses: OpenAPIResponseType = {
            **{
                status.HTTP_401_UNAUTHORIZED: {
                    "description": "Missing token or inactive user."
                }
            },
            **backend.transport.get_openapi_logout_responses_success(),
        }

        @router.post(
            "/logout", name=f"auth:{backend.name}.logout", responses=logout_responses
        )
        async def logout(
            user_token: tuple[models.UP, str] = Depends(get_current_user_token),
            strategy: Strategy[models.UP, models.ID] = Depends(backend.get_strategy),
        ) -> Response:
            user, token = user_token
            return await backend.logout(strategy, user, token)

        return router


fastapi_users = FastAPIUserWithLogoutRouter[User, uuid.UUID](
    get_user_manager, [auth_backend]
)

current_active_user = fastapi_users.current_user(active=True)
optional_current_active_user = fastapi_users.current_user(active=True, optional=True)


async def get_or_create_user(params: UserCreate, exist_ok: bool = True) -> User:
    async with get_async_session_bypass_rls_context_manager() as session:
        async with get_user_db_context(session) as user_db:
            async with get_user_manager_context(user_db) as user_manager:
                try:
                    user = await user_manager.create(params)
                    logger.info(f"User created {user}")
                    return user
                except UserAlreadyExists:
                    # Compares by email
                    logger.warning(f"User {params.email} already exists")
                    if not exist_ok:
                        raise
                    return await user_manager.get_by_email(params.email)


async def users_exist(*, session: SupportsExecute) -> bool:
    """Return whether at least one user exists without materializing user rows."""
    result = await session.execute(select(select(User).exists()))
    return bool(result.scalar_one())


async def search_users(
    *,
    session: AsyncSession,
    user_ids: Iterable[uuid.UUID] | None = None,
) -> Sequence[User]:
    statement = select(User)
    if user_ids:
        statement = statement.where(User.__table__.c.id.in_(user_ids))
    result = await session.execute(statement)
    return result.scalars().all()


def validate_email(
    email: EmailStr, *, allowed_domains: list[str] | None = None
) -> None:
    # Safety: This is already a validated email, so we can split on the first @
    _, domain = email.split("@", 1)
    if allowed_domains and domain not in allowed_domains:
        raise InvalidEmailException()
    logger.info("Validated email with domain", domain=domain)


async def lookup_user_by_email(*, session: AsyncSession, email: str) -> User | None:
    """Look up a user by their email address.

    Args:
        session: The database session.
        email: The email address to search for.

    Returns:
        User | None: The user object if found, None otherwise.
    """
    statement = select(User).where(User.email == email)  # ty: ignore[invalid-argument-type]
    result = await session.execute(statement)
    return result.scalars().first()
