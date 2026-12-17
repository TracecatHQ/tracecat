"""Who must use a security key, and whether a session has satisfied it.

Policy is evaluated per session rather than per login route, so password,
OIDC, and SAML sign-ins are all covered: every interactive session is read
through ``SessionMetadataDatabaseStrategy.read_token``.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import orjson
from async_lru import alru_cache
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.mfa.constants import (
    MFA_POLICY_CACHE_TTL_SECONDS,
    ORG_MFA_REQUIRED_KEY,
    PLATFORM_ADMIN_MFA_REQUIRED_KEY,
)
from tracecat.db.engine import SupportsExecute, get_async_session_auth_context_manager
from tracecat.db.models import (
    AccessToken,
    PlatformSetting,
    User,
    WebAuthnCredential,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.logger import logger
from tracecat.settings.service import any_user_org_setting_true


class SessionMfaState(StrEnum):
    NOT_REQUIRED = "not_required"
    """No security key is enrolled and no policy requires one."""
    VERIFIED = "verified"
    """The session completed a security key or recovery code challenge."""
    CHALLENGE_REQUIRED = "challenge_required"
    """The user has a security key and must use it before continuing."""
    ENROLLMENT_REQUIRED = "enrollment_required"
    """A policy requires a security key and the user has none yet."""

    @property
    def is_pending(self) -> bool:
        return self in (
            SessionMfaState.CHALLENGE_REQUIRED,
            SessionMfaState.ENROLLMENT_REQUIRED,
        )


@alru_cache(ttl=MFA_POLICY_CACHE_TTL_SECONDS)
async def platform_admin_requires_mfa() -> bool:
    async with get_async_session_auth_context_manager() as session:
        result = await session.execute(
            select(PlatformSetting.value).where(
                PlatformSetting.key == PLATFORM_ADMIN_MFA_REQUIRED_KEY
            )
        )
        raw = result.scalar_one_or_none()
    if raw is None:
        return False
    try:
        return orjson.loads(raw) is True
    except orjson.JSONDecodeError:
        logger.warning("Ignoring malformed platform admin MFA setting")
        return False


@alru_cache(ttl=MFA_POLICY_CACHE_TTL_SECONDS, maxsize=4096)
async def _org_policy_requires_mfa(user_id: uuid.UUID) -> bool:
    """Whether any organization ``user_id`` belongs to requires a security key."""
    async with get_async_session_auth_context_manager() as session:
        return await any_user_org_setting_true(
            ORG_MFA_REQUIRED_KEY,
            user_id=user_id,
            session=session,
        )


def clear_mfa_policy_cache() -> None:
    """Make committed policy or membership changes visible to the next request."""
    platform_admin_requires_mfa.cache_clear()
    _org_policy_requires_mfa.cache_clear()


async def mfa_required_by_policy(user: User) -> bool:
    """Whether any policy applying to ``user`` requires a security key.

    A user in several organizations must use a security key at sign-in if any
    one of them requires it.
    """
    if user.is_superuser and await platform_admin_requires_mfa():
        return True
    return await _org_policy_requires_mfa(user.id)


def platform_admin_mfa_bypassed(user: User) -> bool:
    return user.is_superuser and config.TRACECAT__PLATFORM_ADMIN_MFA_BYPASS


async def user_has_credentials(session: SupportsExecute, user_id: uuid.UUID) -> bool:
    """Whether ``user_id`` has at least one enrolled WebAuthn security key.

    Always reads committed database state directly (never process-locally cached)
    so enrolling a first key on one API worker enforces MFA immediately on every
    other worker, including step-up and recovery-code endpoints.
    """
    result = await session.execute(
        select(exists().where(WebAuthnCredential.user_id == user_id))
    )
    return bool(result.scalar())


async def users_with_credentials(
    session: SupportsExecute, user_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Return user IDs with an enrolled WebAuthn security key.

    Args:
        session: Database session used to query WebAuthn credentials.
        user_ids: User IDs to check.

    Returns:
        The subset of ``user_ids`` with at least one enrolled credential.
    """
    if not user_ids:
        return set()
    result = await session.execute(
        select(WebAuthnCredential.user_id)
        .where(WebAuthnCredential.user_id.in_(user_ids))
        .distinct()
    )
    return set(result.scalars().all())


async def get_session_mfa_state(
    session: AsyncSession,
    user: User,
    access_token: AccessToken,
    *,
    has_credentials: bool | None = None,
) -> SessionMfaState:
    if access_token.mfa_verified_at is not None:
        return SessionMfaState.VERIFIED
    # Break-glass covers platform admin MFA only: a superuser whose
    # organization requires a security key still has to use one.
    if platform_admin_mfa_bypassed(user) and not await _org_policy_requires_mfa(
        user.id
    ):
        return SessionMfaState.NOT_REQUIRED
    enrolled = (
        has_credentials
        if has_credentials is not None
        else await user_has_credentials(session, user.id)
    )
    if enrolled:
        return SessionMfaState.CHALLENGE_REQUIRED
    if await mfa_required_by_policy(user):
        return SessionMfaState.ENROLLMENT_REQUIRED
    return SessionMfaState.NOT_REQUIRED


def is_recent(
    verified_at: datetime | None, *, max_age_seconds: int, now: datetime | None = None
) -> bool:
    if verified_at is None:
        return False
    now = now or datetime.now(UTC)
    return now - verified_at <= timedelta(seconds=max_age_seconds)


def has_recent_mfa(access_token: AccessToken) -> bool:
    """Whether the session verified a security key or recovery code within the step-up window."""
    max_age = config.TRACECAT__MFA_STEP_UP_MAX_AGE_SECONDS
    return is_recent(
        access_token.mfa_verified_at, max_age_seconds=max_age
    ) or is_recent(access_token.step_up_verified_at, max_age_seconds=max_age)


async def ensure_can_enable_mfa_policy(
    session: AsyncSession, user_id: uuid.UUID
) -> None:
    """Reject enabling an MFA policy the caller could not satisfy themselves.

    Raises:
        TracecatValidationError: WebAuthn is unavailable on this deployment or
            the caller has no security key.
    """
    from tracecat.auth.mfa.webauthn import webauthn_unavailable_reason

    if reason := webauthn_unavailable_reason():
        raise TracecatValidationError(reason)
    if not await user_has_credentials(session, user_id):
        raise TracecatValidationError(
            "Register a security key in Settings > Security before requiring one."
        )
