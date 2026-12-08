"""Unit tests for MFA policy evaluation query efficiency and caching."""

from __future__ import annotations

import uuid
from typing import Any, cast

import orjson
import pytest
from sqlalchemy import delete, event

from tracecat.auth.mfa import policy as mfa_policy
from tracecat.auth.mfa.constants import ORG_MFA_REQUIRED_KEY
from tracecat.auth.mfa.policy import SessionMfaState, get_session_mfa_state
from tracecat.db.engine import (
    get_async_auth_engine,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.models import (
    AccessToken,
    Organization,
    OrganizationMembership,
    OrganizationSetting,
    User,
    WebAuthnCredential,
)
from tracecat.settings import service as settings_service

pytestmark = pytest.mark.usefixtures("db")


@pytest.mark.anyio
async def test_org_policy_requires_mfa_uses_single_query_for_multi_org_user() -> None:
    """Checking org MFA policy across many orgs runs one query in one auth session."""
    user_id = uuid.uuid4()
    org_ids: list[uuid.UUID] = []

    async with get_async_session_bypass_rls_context_manager() as db:
        user = User(
            id=user_id,
            email=f"mfa-multi-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        db.add(user)
        await db.flush()

        for i in range(10):
            org = Organization(
                id=uuid.uuid4(),
                name=f"MFA Org {i}",
                slug=f"mfa-org-{i}-{uuid.uuid4().hex[:8]}",
                is_active=True,
            )
            db.add(org)
            org_ids.append(org.id)
        await db.flush()

        for org_id in org_ids:
            db.add(OrganizationMembership(organization_id=org_id, user_id=user_id))
        await db.commit()

    auth_engine = get_async_auth_engine()
    queries: list[str] = []
    checkouts: list[int] = []

    def _on_checkout(_dbapi_conn: Any, _rec: Any, _proxy: Any) -> None:
        checkouts.append(1)

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "set_config(" not in statement:
            queries.append(statement)

    event.listen(auth_engine.sync_engine, "checkout", _on_checkout)
    event.listen(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
    mfa_policy.clear_mfa_policy_cache()
    try:
        # None of the 10 orgs require MFA: must execute 1 query in 1 auth checkout.
        assert await mfa_policy._org_policy_requires_mfa(user_id) is False
        assert len(checkouts) == 1
        assert len(queries) == 1

        # Cached hit runs zero additional queries.
        assert await mfa_policy._org_policy_requires_mfa(user_id) is False
        assert len(checkouts) == 1
        assert len(queries) == 1

        # Enable MFA on one org and clear cache: returns True in 1 query.
        async with get_async_session_bypass_rls_context_manager() as db:
            db.add(
                OrganizationSetting(
                    organization_id=org_ids[-1],
                    key=ORG_MFA_REQUIRED_KEY,
                    value=orjson.dumps(True),
                    value_type="bool",
                    is_encrypted=False,
                )
            )
            await db.commit()

        mfa_policy.clear_mfa_policy_cache()
        queries.clear()
        checkouts.clear()

        assert await mfa_policy._org_policy_requires_mfa(user_id) is True
        assert len(checkouts) == 1
        assert len(queries) == 1
    finally:
        event.remove(auth_engine.sync_engine, "checkout", _on_checkout)
        event.remove(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
        mfa_policy.clear_mfa_policy_cache()
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(delete(Organization).where(Organization.id.in_(org_ids)))
            await db.execute(delete(User).where(cast(Any, User.id) == user_id))
            await db.commit()


@pytest.mark.anyio
async def test_org_policy_requires_mfa_handles_edge_cases_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers no-membership users, non-bool values, injected override values, and superuser bypass."""
    member_user_id = uuid.uuid4()
    orphan_user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    org_id_2 = uuid.uuid4()

    async with get_async_session_bypass_rls_context_manager() as db:
        member_user = User(
            id=member_user_id,
            email=f"mfa-edge-member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",
            is_active=True,
            is_superuser=True,
            is_verified=True,
        )
        orphan_user = User(
            id=orphan_user_id,
            email=f"mfa-edge-orphan-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        org1 = Organization(
            id=org_id,
            name="MFA Edge Org 1",
            slug=f"mfa-edge-1-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        org2 = Organization(
            id=org_id_2,
            name="MFA Edge Org 2",
            slug=f"mfa-edge-2-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        db.add_all([member_user, orphan_user, org1, org2])
        await db.flush()
        db.add_all(
            [
                OrganizationMembership(organization_id=org_id, user_id=member_user_id),
                OrganizationMembership(
                    organization_id=org_id_2, user_id=member_user_id
                ),
                # Non-true stored values must not enable org MFA.
                OrganizationSetting(
                    organization_id=org_id,
                    key=ORG_MFA_REQUIRED_KEY,
                    value=orjson.dumps("true"),
                    value_type="str",
                    is_encrypted=False,
                ),
                OrganizationSetting(
                    organization_id=org_id_2,
                    key=ORG_MFA_REQUIRED_KEY,
                    value=orjson.dumps(False),
                    value_type="bool",
                    is_encrypted=False,
                ),
            ]
        )
        await db.commit()

    mfa_policy.clear_mfa_policy_cache()
    try:
        # 1. User with no memberships returns False.
        assert await mfa_policy._org_policy_requires_mfa(orphan_user_id) is False

        # 2. Stored string "true" and bool False both evaluate to False (strict `is True`).
        assert await mfa_policy._org_policy_requires_mfa(member_user_id) is False

        # 3. Superuser break-glass bypasses admin MFA when no org requires MFA.
        monkeypatch.setattr(
            mfa_policy.config, "TRACECAT__PLATFORM_ADMIN_MFA_BYPASS", True
        )
        unverified_token = AccessToken(
            token=f"tok-{uuid.uuid4().hex}",
            user_id=member_user_id,
            mfa_verified_at=None,
        )
        async with get_async_session_bypass_rls_context_manager() as db:
            assert (
                await get_session_mfa_state(db, member_user, unverified_token)
                is SessionMfaState.NOT_REQUIRED
            )

        # 4. Injected get_setting_override = "true" (mfa_required is not allow-listed
        # as an env var, so this exercises the override short-circuit helper branch):
        # True for user with memberships, False for user with none.
        monkeypatch.setattr(
            settings_service,
            "get_setting_override",
            lambda key: "true" if key == ORG_MFA_REQUIRED_KEY else None,
        )
        mfa_policy.clear_mfa_policy_cache()
        assert await mfa_policy._org_policy_requires_mfa(member_user_id) is True
        assert await mfa_policy._org_policy_requires_mfa(orphan_user_id) is False

        # Superuser break-glass still enforces org MFA when an org requires it.
        async with get_async_session_bypass_rls_context_manager() as db:
            assert (
                await get_session_mfa_state(db, member_user, unverified_token)
                is SessionMfaState.ENROLLMENT_REQUIRED
            )

        # 5. Injected get_setting_override = "false" overrides a DB row set to True.
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(
                delete(OrganizationSetting).where(
                    OrganizationSetting.organization_id == org_id,
                    OrganizationSetting.key == ORG_MFA_REQUIRED_KEY,
                )
            )
            db.add(
                OrganizationSetting(
                    organization_id=org_id,
                    key=ORG_MFA_REQUIRED_KEY,
                    value=orjson.dumps(True),
                    value_type="bool",
                    is_encrypted=False,
                )
            )
            await db.commit()

        monkeypatch.setattr(
            settings_service,
            "get_setting_override",
            lambda key: "false" if key == ORG_MFA_REQUIRED_KEY else None,
        )
        mfa_policy.clear_mfa_policy_cache()
        assert await mfa_policy._org_policy_requires_mfa(member_user_id) is False
    finally:
        mfa_policy.clear_mfa_policy_cache()
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(
                delete(Organization).where(Organization.id.in_([org_id, org_id_2]))
            )
            await db.execute(
                delete(User).where(
                    cast(Any, User.id).in_([member_user_id, orphan_user_id])
                )
            )
            await db.commit()


@pytest.mark.anyio
async def test_user_has_credentials_caches_and_invalidates_per_user() -> None:
    """user_has_credentials caches per user_id via auth pool and invalidates cleanly."""
    user_a_id = uuid.uuid4()
    user_b_id = uuid.uuid4()

    async with get_async_session_bypass_rls_context_manager() as db:
        db.add_all(
            [
                User(
                    id=user_a_id,
                    email=f"mfa-cred-a-{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=False,
                    is_verified=True,
                ),
                User(
                    id=user_b_id,
                    email=f"mfa-cred-b-{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=False,
                    is_verified=True,
                ),
            ]
        )
        await db.commit()

    auth_engine = get_async_auth_engine()
    queries: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "webauthn_credential" in statement:
            queries.append(statement)

    event.listen(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
    mfa_policy.clear_mfa_policy_cache()
    try:
        # Cold misses: 1 query per distinct user.
        assert await mfa_policy.user_has_credentials(user_a_id) is False
        assert await mfa_policy.user_has_credentials(user_b_id) is False
        assert len(queries) == 2

        # Warm hits: 0 additional queries.
        assert await mfa_policy.user_has_credentials(user_a_id) is False
        assert await mfa_policy.user_has_credentials(user_b_id) is False
        assert len(queries) == 2

        # Enroll a credential for user A only and invalidate user A.
        async with get_async_session_bypass_rls_context_manager() as db:
            db.add(
                WebAuthnCredential(
                    user_id=user_a_id,
                    credential_id=uuid.uuid4().bytes,
                    public_key=b"pk",
                    sign_count=0,
                    aaguid=uuid.UUID(int=0),
                    name="Key A",
                )
            )
            await db.commit()

        mfa_policy.invalidate_user_credentials_cache(user_a_id)
        queries.clear()

        # User A re-queries and returns True; user B stays cached (0 queries) and False.
        assert await mfa_policy.user_has_credentials(user_a_id) is True
        assert len(queries) == 1
        assert await mfa_policy.user_has_credentials(user_b_id) is False
        assert len(queries) == 1

        # Remove credential for user A and invalidate -> flips back to False.
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(
                delete(WebAuthnCredential).where(
                    WebAuthnCredential.user_id == user_a_id
                )
            )
            await db.commit()

        mfa_policy.invalidate_user_credentials_cache(user_a_id)
        assert await mfa_policy.user_has_credentials(user_a_id) is False
        assert len(queries) == 2
    finally:
        event.remove(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
        mfa_policy.clear_mfa_policy_cache()
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(
                delete(User).where(cast(Any, User.id).in_([user_a_id, user_b_id]))
            )
            await db.commit()
