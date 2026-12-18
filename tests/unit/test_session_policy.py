"""Unit tests for the per-organization maximum sign-in session age."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from sqlalchemy import delete

from tracecat import config
from tracecat.auth import session_policy
from tracecat.auth.session_policy import ORG_SESSION_MAX_AGE_KEY
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import (
    Organization,
    OrganizationMembership,
    OrganizationSetting,
    User,
)

PLATFORM_MAX_AGE = 7 * 86400


@pytest.fixture(autouse=True)
def _platform_max_age(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "SESSION_EXPIRE_TIME_SECONDS", PLATFORM_MAX_AGE)
    session_policy.clear_session_policy_cache()


@pytest.fixture
async def member(db: None) -> AsyncIterator[tuple[uuid.UUID, list[uuid.UUID]]]:
    """A user who belongs to three organizations."""
    user_id = uuid.uuid4()
    org_ids = [uuid.uuid4() for _ in range(3)]
    async with get_async_session_bypass_rls_context_manager() as session:
        session.add(
            User(
                id=user_id,
                email=f"session-policy-{uuid.uuid4().hex[:8]}@example.com",
                hashed_password="x",
                is_active=True,
                is_superuser=False,
                is_verified=True,
            )
        )
        for org_id in org_ids:
            session.add(
                Organization(
                    id=org_id,
                    name="Session policy org",
                    slug=f"session-policy-{org_id.hex[:8]}",
                    is_active=True,
                )
            )
        await session.flush()
        for org_id in org_ids:
            session.add(OrganizationMembership(organization_id=org_id, user_id=user_id))
        await session.commit()
    try:
        yield user_id, org_ids
    finally:
        session_policy.clear_session_policy_cache()
        async with get_async_session_bypass_rls_context_manager() as session:
            await session.execute(
                delete(Organization).where(Organization.id.in_(org_ids))
            )
            await session.execute(delete(User).where(cast(Any, User.id) == user_id))
            await session.commit()


async def _set_max_age(org_id: uuid.UUID, value: object) -> None:
    async with get_async_session_bypass_rls_context_manager() as session:
        session.add(
            OrganizationSetting(
                organization_id=org_id,
                key=ORG_SESSION_MAX_AGE_KEY,
                value=orjson.dumps(value),
                value_type="json",
                is_encrypted=False,
            )
        )
        await session.commit()
    session_policy.clear_session_policy_cache()


@pytest.mark.anyio
async def test_no_org_setting_uses_platform_max_age(
    member: tuple[uuid.UUID, list[uuid.UUID]],
) -> None:
    user_id, _ = member
    assert (
        await session_policy.effective_session_max_age_seconds(user_id)
        == PLATFORM_MAX_AGE
    )


@pytest.mark.anyio
async def test_strictest_org_wins_and_bad_values_are_ignored(
    member: tuple[uuid.UUID, list[uuid.UUID]],
) -> None:
    user_id, (org_a, org_b, org_c) = member
    await _set_max_age(org_a, 8 * 3600)
    await _set_max_age(org_b, 3600)
    # Null (limit removed), and anything below the minimum, never applies.
    await _set_max_age(org_c, None)
    assert await session_policy.effective_session_max_age_seconds(user_id) == 3600

    other_user = uuid.uuid4()
    assert (
        await session_policy.effective_session_max_age_seconds(other_user)
        == PLATFORM_MAX_AGE
    )


@pytest.mark.anyio
@pytest.mark.parametrize("stored", [True, "3600", 10, 0, -5, 3600.5])
async def test_malformed_org_values_are_ignored(
    member: tuple[uuid.UUID, list[uuid.UUID]], stored: object
) -> None:
    user_id, (org_a, _, _) = member
    await _set_max_age(org_a, stored)
    assert (
        await session_policy.effective_session_max_age_seconds(user_id)
        == PLATFORM_MAX_AGE
    )


@pytest.mark.anyio
async def test_org_value_cannot_extend_platform_max_age(
    member: tuple[uuid.UUID, list[uuid.UUID]],
) -> None:
    user_id, (org_a, _, _) = member
    await _set_max_age(org_a, PLATFORM_MAX_AGE * 10)
    assert (
        await session_policy.effective_session_max_age_seconds(user_id)
        == PLATFORM_MAX_AGE
    )


@pytest.mark.anyio
async def test_lookup_failure_does_not_fall_back_to_platform_max_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        session_policy,
        "_org_session_max_age_seconds",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    with pytest.raises(RuntimeError):
        await session_policy.effective_session_max_age_seconds(uuid.uuid4())


@pytest.mark.anyio
async def test_session_exceeds_org_max_age(
    member: tuple[uuid.UUID, list[uuid.UUID]],
) -> None:
    user_id, (org_a, _, _) = member
    await _set_max_age(org_a, 3600)
    now = datetime.now(UTC)
    young = MagicMock(user_id=user_id, created_at=now - timedelta(minutes=59))
    old = MagicMock(user_id=user_id, created_at=now - timedelta(minutes=61))
    assert await session_policy.session_exceeds_org_max_age(young) is False
    assert await session_policy.session_exceeds_org_max_age(old) is True


@pytest.mark.anyio
async def test_stale_cached_limit_does_not_reject_a_session(
    member: tuple[uuid.UUID, list[uuid.UUID]],
) -> None:
    user_id, (org_a, _, _) = member
    await _set_max_age(org_a, 3600)
    old = MagicMock(user_id=user_id, created_at=datetime.now(UTC) - timedelta(hours=2))
    assert await session_policy.session_exceeds_org_max_age(old) is True

    # Another process removes the limit; this one still has it cached.
    async with get_async_session_bypass_rls_context_manager() as session:
        await session.execute(
            delete(OrganizationSetting).where(
                OrganizationSetting.organization_id == org_a,
                OrganizationSetting.key == ORG_SESSION_MAX_AGE_KEY,
            )
        )
        await session.commit()
    assert await session_policy.effective_session_max_age_seconds(user_id) == 3600
    assert await session_policy.session_exceeds_org_max_age(old) is False
