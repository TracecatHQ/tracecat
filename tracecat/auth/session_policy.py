"""How long a sign-in session lasts for a user.

The deployment sets the upper bound (``SESSION_EXPIRE_TIME_SECONDS``). An
organization can only shorten it for its members. Sessions belong to users,
not organizations, so a user in several organizations gets the shortest limit
any of them sets.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Final

import orjson
from async_lru import alru_cache
from sqlalchemy import select

from tracecat import config
from tracecat.db.engine import get_async_session_auth_context_manager
from tracecat.db.models import (
    AccessToken,
    OrganizationMembership,
    OrganizationSetting,
)

ORG_SESSION_MAX_AGE_KEY: Final = "session_max_age_seconds"
"""Organization setting: maximum sign-in session age for members, in seconds."""

SESSION_MAX_AGE_MIN_SECONDS: Final = 300
SESSION_POLICY_CACHE_TTL_SECONDS: Final = 30


def _stored_max_age(setting: OrganizationSetting) -> int | None:
    """Decode a stored session age, ignoring unset or malformed values."""
    if setting.is_encrypted:
        return None
    try:
        value = orjson.loads(setting.value)
    except orjson.JSONDecodeError:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < SESSION_MAX_AGE_MIN_SECONDS:
        return None
    return value


@alru_cache(ttl=SESSION_POLICY_CACHE_TTL_SECONDS, maxsize=4096)
async def _org_session_max_age_seconds(user_id: uuid.UUID) -> int | None:
    """The shortest session age set by any organization ``user_id`` belongs to."""
    statement = (
        select(OrganizationSetting)
        .join(
            OrganizationMembership,
            OrganizationMembership.organization_id
            == OrganizationSetting.organization_id,
        )
        .where(
            OrganizationMembership.user_id == user_id,
            OrganizationSetting.key == ORG_SESSION_MAX_AGE_KEY,
        )
    )
    async with get_async_session_auth_context_manager() as session:
        result = await session.execute(statement)
        values = [
            max_age
            for row in result.scalars().all()
            if (max_age := _stored_max_age(row)) is not None
        ]
    return min(values, default=None)


def clear_session_policy_cache() -> None:
    """Make a committed session policy change visible to the next request."""
    _org_session_max_age_seconds.cache_clear()


async def effective_session_max_age_seconds(user_id: uuid.UUID) -> int:
    """The session age limit that applies to ``user_id``."""
    platform_max_age = config.SESSION_EXPIRE_TIME_SECONDS
    org_max_age = await _org_session_max_age_seconds(user_id)
    if org_max_age is None:
        return platform_max_age
    return min(platform_max_age, org_max_age)


def _is_older_than(access_token: AccessToken, max_age_seconds: int) -> bool:
    return access_token.created_at < datetime.now(UTC) - timedelta(
        seconds=max_age_seconds
    )


async def session_exceeds_org_max_age(access_token: AccessToken) -> bool:
    """Whether the session is older than its user's organizations allow.

    Callers revoke a session that is over the limit, so a cached limit is
    re-read before it rejects one: another process may have raised it.
    """
    user_id = access_token.user_id
    if not _is_older_than(
        access_token, await effective_session_max_age_seconds(user_id)
    ):
        return False
    _org_session_max_age_seconds.cache_invalidate(user_id)
    return _is_older_than(
        access_token, await effective_session_max_age_seconds(user_id)
    )
