"""Tests for local email/password auth policy enforcement."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users.password import PasswordHelper
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.membership import (
    grant_org_membership,
    grant_workspace_membership,
)
from tracecat import config
from tracecat.api.common import bootstrap_role
from tracecat.auth import users as users_mod
from tracecat.auth.enums import AuthErrorCode, AuthType, CredentialChangeErrorCode
from tracecat.auth.schemas import UserCreate
from tracecat.auth.users import TracecatSQLAlchemyUserDatabase, UserManager
from tracecat.authz.enums import ScimConnectionStatus
from tracecat.db.models import (
    AccessToken,
    ExternalUser,
    OAuthAccount,
    Organization,
    OrganizationDomain,
    OrganizationMembership,
    ScimConnection,
    User,
    Workspace,
)
from tracecat.organization.domains import normalize_domain
from tracecat.settings.schemas import SAMLSettingsUpdate
from tracecat.settings.service import SettingsService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
def user_manager(session: AsyncSession) -> UserManager:
    user_db = TracecatSQLAlchemyUserDatabase(session, User, OAuthAccount)
    return UserManager(user_db)


@pytest.fixture(autouse=True)
def patch_auth_session_context_manager(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    monkeypatch.setattr(
        config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )

    @asynccontextmanager
    async def _session_cm():
        yield session

    monkeypatch.setattr(
        "tracecat.auth.users.get_async_session_auth_context_manager",
        _session_cm,
    )


async def _create_user_with_org_membership(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    saml_enforced: bool,
) -> tuple[User, Organization]:
    organization = Organization(
        id=uuid.uuid4(),
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(organization)
    await session.flush()

    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=PasswordHelper().hash(password),
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    session.add(user)
    await session.flush()

    await grant_org_membership(
        session, user_id=user.id, organization_id=organization.id
    )

    normalized_domain = normalize_domain(email.rpartition("@")[2])
    session.add(
        OrganizationDomain(
            id=uuid.uuid4(),
            organization_id=organization.id,
            domain=normalized_domain.domain,
            normalized_domain=normalized_domain.normalized_domain,
            is_primary=True,
            is_active=True,
            verification_method="platform_admin",
        )
    )
    await session.commit()

    settings_service = SettingsService(session, role=bootstrap_role(organization.id))
    await settings_service.init_default_settings()
    await settings_service.update_saml_settings(
        SAMLSettingsUpdate(
            saml_enabled=True,
            saml_enforced=saml_enforced,
        )
    )
    await session.commit()
    return user, organization


async def _add_org_membership(
    session: AsyncSession,
    *,
    user: User,
    domain: str,
    saml_enforced: bool,
) -> Organization:
    organization = Organization(
        id=uuid.uuid4(),
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(organization)
    await session.flush()

    await grant_org_membership(
        session, user_id=user.id, organization_id=organization.id
    )

    normalized_domain = normalize_domain(domain)
    session.add(
        OrganizationDomain(
            id=uuid.uuid4(),
            organization_id=organization.id,
            domain=normalized_domain.domain,
            normalized_domain=normalized_domain.normalized_domain,
            is_primary=True,
            is_active=True,
            verification_method="platform_admin",
        )
    )
    await session.commit()

    settings_service = SettingsService(session, role=bootstrap_role(organization.id))
    await settings_service.init_default_settings()
    await settings_service.update_saml_settings(
        SAMLSettingsUpdate(
            saml_enabled=True,
            saml_enforced=saml_enforced,
        )
    )
    await session.commit()
    return organization


@pytest.mark.anyio
async def test_authenticate_rejects_password_when_platform_basic_disabled(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-basic-disabled.com",
        password="password-123456",
        saml_enforced=False,
    )
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.OIDC})

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is None


@pytest.mark.anyio
async def test_authenticate_rejects_password_for_saml_enforced_org(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-saml.com",
        password="password-123456",
        saml_enforced=True,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is None


@pytest.mark.anyio
async def test_oauth_callback_rejects_saml_enforced_org_with_error_code(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-saml-oauth.com",
        password="password-123456",
        saml_enforced=True,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.OIDC, AuthType.SAML},
    )
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", set())

    with pytest.raises(HTTPException) as exc_info:
        await user_manager.oauth_callback(
            "oidc",
            "synthetic-access-token",
            "synthetic-account-id",
            user.email,
        )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc_info.value.detail == {
        "code": AuthErrorCode.SAML_ENFORCED,
        "message": "SAML authentication is enforced for this organization",
    }


@pytest.mark.anyio
async def test_authenticate_allows_password_when_basic_enabled_and_not_saml_enforced(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-basic.com",
        password="password-123456",
        saml_enforced=False,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is not None
    assert authenticated_user.id == user.id


@pytest.mark.anyio
async def test_authenticate_rejects_password_when_any_membership_enforces_saml(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-basic.com",
        password="password-123456",
        saml_enforced=False,
    )
    await _add_org_membership(
        session,
        user=user,
        domain="secure-acme.com",
        saml_enforced=True,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is None


@pytest.mark.anyio
async def test_authenticate_rejects_password_for_workspace_only_saml_org(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace-scoped path alone binds the user to the org's login policy."""
    organization = Organization(
        id=uuid.uuid4(),
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(organization)
    await session.flush()

    email = "user@acme-workspace.com"
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=PasswordHelper().hash("password-123456"),
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    workspace = Workspace(
        id=uuid.uuid4(),
        name="Acme Workspace",
        organization_id=organization.id,
    )
    session.add_all([user, workspace])
    await session.flush()

    await grant_workspace_membership(
        session,
        user_id=user.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
    )

    normalized_domain = normalize_domain(email.rpartition("@")[2])
    session.add(
        OrganizationDomain(
            id=uuid.uuid4(),
            organization_id=organization.id,
            domain=normalized_domain.domain,
            normalized_domain=normalized_domain.normalized_domain,
            is_primary=True,
            is_active=True,
            verification_method="platform_admin",
        )
    )
    await session.commit()

    settings_service = SettingsService(session, role=bootstrap_role(organization.id))
    await settings_service.init_default_settings()
    await settings_service.update_saml_settings(
        SAMLSettingsUpdate(saml_enabled=True, saml_enforced=True)
    )
    await session.commit()

    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is None


async def _link_external_user(
    session: AsyncSession, *, user: User, organization: Organization
) -> ExternalUser:
    external_user = ExternalUser(
        id=uuid.uuid4(),
        organization_id=organization.id,
        user_id=user.id,
        external_id=uuid.uuid4().hex,
    )
    session.add(external_user)
    session.add(
        ScimConnection(
            organization_id=organization.id,
            key_id=uuid.uuid4().hex,
            hashed="x",
            salt="x",
            preview="scim_test",
            status=ScimConnectionStatus.ACTIVE,
        )
    )
    await session.commit()
    return external_user


@pytest.mark.anyio
async def test_authenticate_rejects_password_for_scim_provisioned_user(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, organization = await _create_user_with_org_membership(
        session,
        email="user@acme-scim.com",
        password="password-123456",
        saml_enforced=False,
    )
    await _link_external_user(session, user=user, organization=organization)
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is None


@pytest.mark.anyio
async def test_authenticate_allows_password_without_external_user_row(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-no-scim.com",
        password="password-123456",
        saml_enforced=False,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )

    authenticated_user = await user_manager.authenticate(
        OAuth2PasswordRequestForm(
            username=user.email,
            password="password-123456",
        )
    )

    assert authenticated_user is not None
    assert authenticated_user.id == user.id


@pytest.mark.anyio
async def test_forgot_password_blocked_for_scim_provisioned_user(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, organization = await _create_user_with_org_membership(
        session,
        email="user@acme-scim-reset.com",
        password="password-123456",
        saml_enforced=False,
    )
    await _link_external_user(session, user=user, organization=organization)
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )
    on_after = AsyncMock()
    monkeypatch.setattr(user_manager, "on_after_forgot_password", on_after)

    await user_manager.forgot_password(user)

    on_after.assert_not_awaited()


@pytest.mark.anyio
async def test_forgot_password_allowed_without_external_user_row(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="user@acme-no-scim-reset.com",
        password="password-123456",
        saml_enforced=False,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__AUTH_TYPES",
        {AuthType.BASIC, AuthType.SAML},
    )
    on_after = AsyncMock()
    monkeypatch.setattr(user_manager, "on_after_forgot_password", on_after)

    await user_manager.forgot_password(user)

    on_after.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["pending", "inactive", "unadmitted"])
async def test_historical_scim_link_does_not_block_password_or_reset(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    user, org = await _create_user_with_org_membership(
        session,
        email="historical@example.com",
        password="password-123456",
        saml_enforced=False,
    )
    external = await _link_external_user(session, user=user, organization=org)
    peer = Organization(
        id=uuid.uuid4(), name="Basic auth peer", slug=f"peer-{uuid.uuid4().hex}"
    )
    session.add(peer)
    await session.flush()
    await grant_org_membership(session, user_id=user.id, organization_id=peer.id)
    if state == "pending":
        connection = (
            await session.execute(
                select(ScimConnection).where(ScimConnection.organization_id == org.id)
            )
        ).scalar_one()
        connection.status = ScimConnectionStatus.PENDING
    elif state == "inactive":
        external.active = False
    else:
        await session.execute(
            delete(OrganizationMembership).where(
                OrganizationMembership.organization_id == org.id
            )
        )
    await session.commit()
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC, AuthType.SAML})
    assert (
        await user_manager.authenticate(
            OAuth2PasswordRequestForm(username=user.email, password="password-123456")
        )
        is not None
    )
    after_reset = AsyncMock()
    monkeypatch.setattr(user_manager, "on_after_forgot_password", after_reset)
    await user_manager.forgot_password(user)
    after_reset.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("auth_types", "saml_enabled", "allowed"),
    [
        ({AuthType.BASIC}, True, True),
        ({AuthType.BASIC, AuthType.SAML}, False, True),
        ({AuthType.BASIC, AuthType.SAML}, True, False),
        # Platform OIDC is not the org's IdP, so it never replaces the password.
        ({AuthType.BASIC, AuthType.OIDC}, False, True),
        ({AuthType.SAML}, False, False),
    ],
)
async def test_scim_password_policy_requires_available_external_login(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    auth_types: set[AuthType],
    saml_enabled: bool,
    allowed: bool,
) -> None:
    user, org = await _create_user_with_org_membership(
        session,
        email="scim-login@example.com",
        password="password-123456",
        saml_enforced=False,
    )
    await _link_external_user(session, user=user, organization=org)
    settings = SettingsService(session, role=bootstrap_role(org.id))
    await settings.update_saml_settings(SAMLSettingsUpdate(saml_enabled=saml_enabled))
    await session.commit()
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", auth_types)
    on_after = AsyncMock()
    monkeypatch.setattr(user_manager, "on_after_forgot_password", on_after)

    result = await user_manager.authenticate(
        OAuth2PasswordRequestForm(username=user.email, password="password-123456")
    )
    assert (result is not None) is allowed
    await user_manager.forgot_password(user)
    assert on_after.await_count == int(allowed)


@pytest.mark.anyio
async def test_saml_would_not_admit_off_env_allowlist_domain(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-tenant with no org domains still honours the env allowlist."""
    organization = Organization(
        id=uuid.uuid4(),
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(organization)
    await session.commit()
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", {"acme.com"})

    admitted = await user_manager._saml_would_admit_email(
        session, organization.id, "user@other.com"
    )

    assert admitted is False


@pytest.mark.anyio
async def test_create_masks_case_variant_duplicate_email(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A case variant of an existing email is rejected with the generic
    invalid-email error rather than revealing the account exists."""
    await _create_user_with_org_membership(
        session,
        email="first.last@example.com",
        password="password-123456",
        saml_enforced=False,
    )
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", set())

    # Resolve via the module: other tests reload tracecat.auth.users, which
    # would leave a directly imported InvalidEmailException stale.
    with pytest.raises(users_mod.InvalidEmailException):
        await user_manager.create(
            UserCreate(
                email="First.Last@example.com",
                password="password-123456",
            )
        )


@pytest.fixture
def credential_audit(user_manager: UserManager) -> AsyncMock:
    audit = AsyncMock()
    user_manager._emit_credential_change_audit = audit
    return audit


async def _create_basic_user(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, email: str
) -> User:
    user, _ = await _create_user_with_org_membership(
        session, email=email, password="password-123456", saml_enforced=False
    )
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC})
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", set())
    return user


async def _can_log_in(user_manager: UserManager, email: str, password: str) -> bool:
    form = OAuth2PasswordRequestForm(username=email, password=password)
    return await user_manager.authenticate(form) is not None


@pytest.mark.anyio
async def test_change_password_rejects_wrong_current_password(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="pw@acme-pw1.com")

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.change_password(
            user,
            current_password="wrong-password",
            new_password="new-password-123456",
            current_token="current",
        )

    assert exc_info.value.code is CredentialChangeErrorCode.INVALID_CURRENT_PASSWORD
    assert await _can_log_in(user_manager, user.email, "password-123456")
    credential_audit.assert_not_awaited()


@pytest.mark.anyio
async def test_change_password_replaces_old_password(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="pw@acme-pw2.com")

    await user_manager.change_password(
        user,
        current_password="password-123456",
        new_password="new-password-123456",
        current_token="current",
    )

    assert not await _can_log_in(user_manager, user.email, "password-123456")
    assert await _can_log_in(user_manager, user.email, "new-password-123456")
    credential_audit.assert_awaited_once_with(user=user, changed_field="password")


@pytest.mark.anyio
async def test_change_password_revokes_other_sessions_only(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="pw@acme-pw3.com")
    session.add_all(
        [
            AccessToken(token="current", user_id=user.id),
            AccessToken(token="other", user_id=user.id),
        ]
    )
    await session.commit()

    await user_manager.change_password(
        user,
        current_password="password-123456",
        new_password="new-password-123456",
        current_token="current",
    )

    remaining = (
        await session.execute(
            select(AccessToken).where(cast(Any, AccessToken.user_id) == user.id)
        )
    ).scalars()
    assert {token.token for token in remaining} == {"current"}


@pytest.mark.anyio
async def test_change_password_rejects_short_new_password(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="pw@acme-pw4.com")

    with pytest.raises(users_mod.InvalidPasswordException):
        await user_manager.change_password(
            user,
            current_password="password-123456",
            new_password="short",
            current_token="current",
        )

    assert await _can_log_in(user_manager, user.email, "password-123456")


@pytest.mark.anyio
async def test_change_password_rejected_when_saml_enforced(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user, _ = await _create_user_with_org_membership(
        session,
        email="pw@acme-pw5.com",
        password="password-123456",
        saml_enforced=True,
    )
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC, AuthType.SAML})

    assert not await user_manager.can_change_password(user)
    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.change_password(
            user,
            current_password="password-123456",
            new_password="new-password-123456",
            current_token="current",
        )

    assert exc_info.value.code is CredentialChangeErrorCode.PASSWORD_LOGIN_NOT_ALLOWED


@pytest.mark.anyio
async def test_set_email_lets_user_log_in_with_new_email(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em1.com")

    updated = await user_manager.set_email(user, new_email="new@acme-em1.com")

    assert updated.email == "new@acme-em1.com"
    assert updated.is_verified is False
    assert not await _can_log_in(user_manager, "old@acme-em1.com", "password-123456")
    assert await _can_log_in(user_manager, "new@acme-em1.com", "password-123456")


@pytest.mark.anyio
async def test_set_email_rejects_domain_outside_org_policy(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em3.com")

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.set_email(user, new_email="new@elsewhere.com")

    assert exc_info.value.code is CredentialChangeErrorCode.INVALID_EMAIL


@pytest.mark.anyio
async def test_set_email_allowed_when_org_has_no_domains(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em6.com")
    await session.execute(
        delete(OrganizationDomain).where(
            OrganizationDomain.normalized_domain == "acme-em6.com"
        )
    )
    await session.commit()
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)

    updated = await user_manager.set_email(user, new_email="new@elsewhere-em6.com")

    assert updated.email == "new@elsewhere-em6.com"


@pytest.mark.anyio
async def test_set_email_rejects_env_disallowed_domain(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em4.com")
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", {"other.com"})

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.set_email(user, new_email="new@acme-em4.com")

    assert exc_info.value.code is CredentialChangeErrorCode.INVALID_EMAIL


@pytest.mark.anyio
async def test_set_email_rejects_email_in_use(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em5.com")
    session.add(
        User(
            id=uuid.uuid4(),
            email="taken@acme-em5.com",
            hashed_password=PasswordHelper().hash("password-123456"),
            is_active=True,
            is_verified=True,
            is_superuser=False,
        )
    )
    await session.commit()

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.set_email(user, new_email="Taken@acme-em5.com")

    assert exc_info.value.code is CredentialChangeErrorCode.INVALID_EMAIL


@pytest.mark.anyio
async def test_set_email_keeps_superadmin_email_reserved(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
    credential_audit: AsyncMock,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="admin@acme-em7.com")
    monkeypatch.setattr(config, "TRACECAT__AUTH_SUPERADMIN_EMAIL", user.email)

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.set_email(user, new_email="new@acme-em7.com")

    assert exc_info.value.code is CredentialChangeErrorCode.INVALID_EMAIL


@pytest.mark.anyio
async def test_set_email_revokes_all_sessions(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em8.com")
    session.add_all(
        [
            AccessToken(token="first-em8", user_id=user.id),
            AccessToken(token="second-em8", user_id=user.id),
        ]
    )
    await session.commit()

    await user_manager.set_email(user, new_email="new@acme-em8.com")

    remaining = (
        await session.execute(
            select(AccessToken).where(cast(Any, AccessToken.user_id) == user.id)
        )
    ).scalars()
    assert list(remaining) == []


async def _add_second_org_membership(session: AsyncSession, user: User) -> None:
    other_org = Organization(
        id=uuid.uuid4(),
        name="Other",
        slug=f"other-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(other_org)
    await session.flush()
    await grant_org_membership(session, user_id=user.id, organization_id=other_org.id)
    await session.commit()


@pytest.mark.anyio
async def test_set_email_rejects_member_of_another_org(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em9.com")
    [org_id] = await user_manager._list_user_org_ids(user.id)
    await _add_second_org_membership(session, user)

    with pytest.raises(users_mod.CredentialChangeError) as exc_info:
        await user_manager.set_email(
            user, new_email="new@acme-em9.com", organization_id=org_id
        )

    assert exc_info.value.code is CredentialChangeErrorCode.MEMBER_OF_OTHER_ORGANIZATION


@pytest.mark.anyio
async def test_set_email_without_org_scope_allows_multi_org_member(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_basic_user(session, monkeypatch, email="old@acme-em10.com")
    await _add_second_org_membership(session, user)

    updated = await user_manager.set_email(user, new_email="new@acme-em10.com")

    assert updated.email == "new@acme-em10.com"


@pytest.mark.anyio
async def test_user_lookup_does_not_query_oauth_accounts(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regular User lookups must not emit a selectin query against oauth_account."""
    from sqlalchemy import event

    user = await _create_basic_user(session, monkeypatch, email="no-oauth@acme-oa1.com")
    session.expunge_all()

    statements: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        statements.append(statement)

    sync_conn = await session.connection()
    assert sync_conn.sync_connection is not None
    sync_engine = sync_conn.sync_connection.engine
    event.listen(sync_engine, "before_cursor_execute", _on_execute)
    try:
        loaded_by_id = await user_manager.get(user.id)
        assert loaded_by_id.id == user.id
        session.expunge_all()
        loaded_by_email = await user_manager.get_by_email(user.email)
        assert loaded_by_email.id == user.id
    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_execute)

    assert not any("oauth_account" in stmt for stmt in statements), statements


@pytest.mark.anyio
async def test_oauth_callback_creates_associates_updates_and_deletes_with_lazy_select(
    session: AsyncSession,
    user_manager: UserManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OAuth create, associate-by-email, repeat login update, and user delete all work."""
    monkeypatch.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", ["acme-oa2.com"])
    monkeypatch.setattr(
        config, "TRACECAT__AUTH_SUPERADMIN_EMAIL", "new-oauth@acme-oa2.com"
    )
    monkeypatch.setattr(user_manager, "on_after_register", AsyncMock())
    monkeypatch.setattr(user_manager, "_enforce_login_ip_allowlist", AsyncMock())

    # 1. Create brand-new user + OAuthAccount (exercises add_oauth_account).
    created = await user_manager.oauth_callback(
        oauth_name="google",
        access_token="tok-initial",
        account_id="acct-create-1",
        account_email="new-oauth@acme-oa2.com",
        associate_by_email=True,
        is_verified_by_default=True,
    )
    assert created.email == "new-oauth@acme-oa2.com"

    # 2. Repeat OAuth login updates existing OAuthAccount even when user is
    # already in the session identity map from get_by_email (SAML policy check).
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", [AuthType.SAML, AuthType.OIDC])
    updated = await user_manager.oauth_callback(
        oauth_name="google",
        access_token="tok-refreshed",
        account_id="acct-create-1",
        account_email="new-oauth@acme-oa2.com",
        associate_by_email=True,
        is_verified_by_default=True,
    )
    assert updated.id == created.id

    stored = (
        await session.execute(
            select(OAuthAccount).where(
                cast(Any, OAuthAccount.account_id) == "acct-create-1",
                cast(Any, OAuthAccount.oauth_name) == "google",
            )
        )
    ).scalar_one()
    assert stored.access_token == "tok-refreshed"

    # 3. Associate a second OAuth provider with the same existing user.
    associated = await user_manager.oauth_callback(
        oauth_name="github",
        access_token="tok-gh-1",
        account_id="gh-acct-1",
        account_email="new-oauth@acme-oa2.com",
        associate_by_email=True,
        is_verified_by_default=True,
    )
    assert associated.id == created.id
    all_accounts = (
        (
            await session.execute(
                select(OAuthAccount).where(
                    cast(Any, OAuthAccount.user_id) == created.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert {acct.oauth_name for acct in all_accounts} == {"google", "github"}

    # 4. Deleting the user succeeds without lazy-loading oauth_accounts (passive_deletes).
    session.expunge_all()
    reloaded = await user_manager.get(created.id)
    delete_statements: list[str] = []

    def _on_delete_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        delete_statements.append(statement)

    sync_conn = await session.connection()
    assert sync_conn.sync_connection is not None
    sync_engine = sync_conn.sync_connection.engine
    event.listen(sync_engine, "before_cursor_execute", _on_delete_execute)
    try:
        await session.delete(reloaded)
        await session.commit()
    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_delete_execute)
    assert not any("oauth_account" in stmt for stmt in delete_statements)
    remaining = (
        (
            await session.execute(
                select(OAuthAccount).where(
                    cast(Any, OAuthAccount.user_id) == created.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert remaining == []
