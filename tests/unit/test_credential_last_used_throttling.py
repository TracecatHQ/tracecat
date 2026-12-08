"""Unit tests for staleness-throttled, lock-skipping credential last_used_at writes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tracecat_ee.scim.credentials import authenticate_scim_connection

from tracecat import config
from tracecat.auth import credentials as auth_credentials
from tracecat.auth import last_used
from tracecat.auth.api_keys import (
    ORG_API_KEY_PREFIX,
    SCIM_API_KEY_PREFIX,
    generate_api_key,
    generate_managed_api_key,
)
from tracecat.auth.last_used import is_last_used_stale, touch_credential_last_used
from tracecat.db.engine import AuthSession
from tracecat.db.models import (
    MCPPersonalAccessToken,
    Organization,
    OrganizationMembership,
    ScimConnection,
    ServiceAccount,
    ServiceAccountApiKey,
    User,
    Webhook,
    WebhookApiKey,
    Workflow,
    Workspace,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.mcp.personal_access_tokens import service as mcp_pat_service
from tracecat.mcp.personal_access_tokens.constants import MCP_PAT_PREFIX
from tracecat.webhooks import dependencies as webhook_deps

pytestmark = pytest.mark.usefixtures("db")


class _UpdateCounter:
    def __init__(self, target: Any) -> None:
        self._target = target
        self.count = 0

    def _on_execute(
        self, _conn: Any, _cursor: Any, statement: str, *_args: Any
    ) -> None:
        if statement.lstrip().upper().startswith("UPDATE"):
            self.count += 1

    def __enter__(self) -> _UpdateCounter:
        event.listen(self._target, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, *_exc: Any) -> None:
        event.remove(self._target, "before_cursor_execute", self._on_execute)


def test_is_last_used_stale_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(last_used, "datetime", SimpleNamespace(now=lambda tz=None: now))
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 60)
    assert is_last_used_stale(None) is True
    assert is_last_used_stale(now - timedelta(seconds=59)) is False
    assert is_last_used_stale(now - timedelta(seconds=60)) is True
    # Naive UTC timestamp is normalized safely.
    naive_fresh = (now - timedelta(seconds=10)).replace(tzinfo=None)
    assert is_last_used_stale(naive_fresh) is False
    # Zero interval disables throttling.
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 0)
    assert is_last_used_stale(now) is True


@pytest.mark.anyio
async def test_webhook_api_key_last_used_at_throttled(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(config, "TRACECAT__SIGNING_SECRET", "test-signing-secret")

    workflow = Workflow(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        title="Webhook throttle test",
        description="d",
        status="online",
    )
    session.add(workflow)
    await session.flush()

    webhook = Webhook(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        workflow_id=workflow.id,
        status="online",
    )
    session.add(webhook)
    await session.flush()

    generated = generate_api_key()
    api_key = WebhookApiKey(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        webhook_id=webhook.id,
        hashed=generated.hashed,
        salt=generated.salt_b64,
        preview=generated.preview(),
        last_used_at=None,
    )
    session.add(api_key)
    await session.commit()

    @asynccontextmanager
    async def _session_cm() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        webhook_deps,
        "get_async_session_bypass_rls_context_manager",
        _session_cm,
    )

    def _req() -> MagicMock:
        req = MagicMock(spec=Request)
        req.method = "POST"
        req.headers = {webhook_deps.API_KEY_HEADER: generated.raw}
        req.client = None
        req.state = MagicMock()
        return req

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    wf_uuid = WorkflowUUID.new(workflow.id)

    # First use updates last_used_at.
    with _UpdateCounter(sync_conn) as counter:
        await webhook_deps.validate_incoming_webhook(wf_uuid, webhook.secret, _req())
    assert counter.count == 1
    await session.refresh(api_key)
    first_ts = api_key.last_used_at
    assert first_ts is not None

    # Immediate second use skips UPDATE while inside the throttle window.
    session.expunge_all()
    with _UpdateCounter(sync_conn) as counter:
        await webhook_deps.validate_incoming_webhook(wf_uuid, webhook.secret, _req())
    assert counter.count == 0

    # Once stale, the next request updates last_used_at again.
    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    await session.execute(
        update(WebhookApiKey)
        .where(WebhookApiKey.id == api_key.id)
        .values(last_used_at=stale_ts)
    )
    await session.commit()
    session.expunge_all()

    with _UpdateCounter(sync_conn) as counter:
        await webhook_deps.validate_incoming_webhook(wf_uuid, webhook.secret, _req())
    assert counter.count == 1
    refreshed = await session.scalar(
        select(WebhookApiKey).where(WebhookApiKey.id == api_key.id)
    )
    assert refreshed is not None
    assert refreshed.last_used_at is not None
    assert refreshed.last_used_at > stale_ts


@pytest.mark.anyio
async def test_service_account_api_key_last_used_at_throttled(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 60)

    service_account = ServiceAccount(
        id=uuid.uuid4(),
        organization_id=svc_workspace.organization_id,
        workspace_id=None,
        name="Throttle SA",
    )
    session.add(service_account)
    await session.flush()

    generated = generate_managed_api_key(prefix=ORG_API_KEY_PREFIX)
    key = ServiceAccountApiKey(
        id=uuid.uuid4(),
        service_account_id=service_account.id,
        name="Throttle key",
        key_id=generated.key_id,
        hashed=generated.hashed,
        salt=generated.salt_b64,
        preview=generated.preview(),
        last_used_at=None,
    )
    session.add(key)
    await session.commit()

    @asynccontextmanager
    async def _auth_cm() -> AsyncIterator[AuthSession]:
        yield AuthSession(session)

    auth_credentials._get_workspace_org_id_cached.cache_clear()
    monkeypatch.setattr(
        auth_credentials, "get_async_session_auth_context_manager", _auth_cm
    )
    monkeypatch.setattr(
        auth_credentials, "is_org_entitled", AsyncMock(return_value=True)
    )

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None

    with _UpdateCounter(sync_conn) as counter:
        await auth_credentials._authenticate_api_key(
            api_key=generated.raw, workspace_id=svc_workspace.id
        )
    assert counter.count == 1
    await session.refresh(key)
    assert key.last_used_at is not None

    session.expunge_all()
    with _UpdateCounter(sync_conn) as counter:
        await auth_credentials._authenticate_api_key(
            api_key=generated.raw, workspace_id=svc_workspace.id
        )
    assert counter.count == 0

    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    await session.execute(
        update(ServiceAccountApiKey)
        .where(ServiceAccountApiKey.id == key.id)
        .values(last_used_at=stale_ts)
    )
    await session.commit()
    session.expunge_all()

    with _UpdateCounter(sync_conn) as counter:
        await auth_credentials._authenticate_api_key(
            api_key=generated.raw, workspace_id=svc_workspace.id
        )
    assert counter.count == 1
    refreshed = await session.scalar(
        select(ServiceAccountApiKey).where(ServiceAccountApiKey.id == key.id)
    )
    assert refreshed is not None
    assert refreshed.last_used_at is not None
    assert refreshed.last_used_at > stale_ts


@pytest.mark.anyio
async def test_mcp_pat_last_used_at_throttled(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 60)

    user = User(
        id=uuid.uuid4(),
        email=f"pat-throttle-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="x",
        is_active=True,
        is_superuser=True,
    )
    session.add(user)
    await session.flush()
    session.add(
        OrganizationMembership(
            user_id=user.id, organization_id=svc_workspace.organization_id
        )
    )

    generated = generate_managed_api_key(prefix=MCP_PAT_PREFIX)
    pat = MCPPersonalAccessToken(
        id=uuid.uuid4(),
        user_id=user.id,
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        name="Throttle PAT",
        key_id=generated.key_id,
        hashed=generated.hashed,
        salt=generated.salt_b64,
        preview=generated.preview(),
        last_used_at=None,
    )
    session.add(pat)
    await session.commit()

    @asynccontextmanager
    async def _session_cm() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        mcp_pat_service,
        "get_async_session_bypass_rls_context_manager",
        _session_cm,
    )

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None

    with _UpdateCounter(sync_conn) as counter:
        identity = await mcp_pat_service.verify_mcp_personal_access_token(generated.raw)
    assert identity is not None
    assert counter.count == 1
    await session.refresh(pat)
    assert pat.last_used_at is not None

    session.expunge_all()
    with _UpdateCounter(sync_conn) as counter:
        identity = await mcp_pat_service.verify_mcp_personal_access_token(generated.raw)
    assert identity is not None
    assert counter.count == 0

    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    await session.execute(
        update(MCPPersonalAccessToken)
        .where(MCPPersonalAccessToken.id == pat.id)
        .values(last_used_at=stale_ts)
    )
    await session.commit()
    session.expunge_all()

    with _UpdateCounter(sync_conn) as counter:
        identity = await mcp_pat_service.verify_mcp_personal_access_token(generated.raw)
    assert identity is not None
    assert counter.count == 1
    refreshed = await session.scalar(
        select(MCPPersonalAccessToken).where(MCPPersonalAccessToken.id == pat.id)
    )
    assert refreshed is not None
    assert refreshed.last_used_at is not None
    assert refreshed.last_used_at > stale_ts


@pytest.mark.anyio
async def test_scim_connection_last_used_at_throttled_and_skips_second_session(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS", 60)

    org = Organization(
        id=uuid.uuid4(),
        name="SCIM Throttle Org",
        slug=f"scim-throttle-{uuid.uuid4().hex[:8]}",
    )
    session.add(org)
    await session.flush()

    generated = generate_managed_api_key(prefix=SCIM_API_KEY_PREFIX)
    conn = ScimConnection(
        id=uuid.uuid4(),
        organization_id=org.id,
        key_id=generated.key_id,
        hashed=generated.hashed,
        salt=generated.salt_b64,
        preview=generated.preview(),
        last_used_at=None,
    )
    session.add(conn)
    await session.commit()

    session_checkouts = 0

    @asynccontextmanager
    async def _auth_cm() -> AsyncIterator[AuthSession]:
        nonlocal session_checkouts
        session_checkouts += 1
        yield AuthSession(session)

    monkeypatch.setattr(
        "tracecat_ee.scim.credentials.get_async_session_auth_context_manager",
        _auth_cm,
    )
    monkeypatch.setattr(
        "tracecat_ee.scim.credentials.is_org_entitled",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "tracecat_ee.scim.credentials.enforce_org_ip_allowlist",
        AsyncMock(return_value=None),
    )

    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=generated.raw)
    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None

    # First use opens 2 auth sessions (lookup + throttled touch) and issues 1 UPDATE.
    with _UpdateCounter(sync_conn) as counter:
        role = await authenticate_scim_connection(creds)
    assert role.organization_id == org.id
    assert session_checkouts == 2
    assert counter.count == 1
    await session.refresh(conn)
    assert conn.last_used_at is not None

    # Second use within throttle window opens only 1 auth session and issues 0 UPDATEs.
    session_checkouts = 0
    session.expunge_all()
    with _UpdateCounter(sync_conn) as counter:
        role = await authenticate_scim_connection(creds)
    assert role.organization_id == org.id
    assert session_checkouts == 1
    assert counter.count == 0

    # Once stale, the next request opens the second session and updates last_used_at.
    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    await session.execute(
        update(ScimConnection)
        .where(ScimConnection.id == conn.id)
        .values(last_used_at=stale_ts)
    )
    await session.commit()
    session_checkouts = 0
    session.expunge_all()

    with _UpdateCounter(sync_conn) as counter:
        role = await authenticate_scim_connection(creds)
    assert role.organization_id == org.id
    assert session_checkouts == 2
    assert counter.count == 1
    refreshed = await session.scalar(
        select(ScimConnection).where(ScimConnection.id == conn.id)
    )
    assert refreshed is not None
    assert refreshed.last_used_at is not None
    assert refreshed.last_used_at > stale_ts


@pytest.mark.anyio
async def test_touch_credential_last_used_skips_locked_row_without_blocking(
    test_db_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(test_db_engine, expire_on_commit=False)

    # Seed in a genuinely committed transaction (bypassing the savepoint-wrapped
    # `session` fixture) so both independent connections see and can lock the row.
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    async with session_factory() as seeder:
        org = Organization(
            id=org_id,
            name="Lock Skip Org",
            slug=f"lock-skip-{org_id.hex[:8]}",
        )
        seeder.add(org)
        await seeder.flush()

        workspace = Workspace(
            id=workspace_id,
            organization_id=org.id,
            name="Lock Skip WS",
        )
        seeder.add(workspace)
        await seeder.flush()

        workflow = Workflow(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            title="Lock skip test",
            description="d",
            status="online",
        )
        seeder.add(workflow)
        await seeder.flush()

        webhook = Webhook(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            workflow_id=workflow.id,
            status="online",
        )
        seeder.add(webhook)
        await seeder.flush()

        generated = generate_api_key()
        api_key = WebhookApiKey(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            webhook_id=webhook.id,
            hashed=generated.hashed,
            salt=generated.salt_b64,
            preview=generated.preview(),
            last_used_at=None,
        )
        seeder.add(api_key)
        await seeder.commit()
        api_key_surrogate_id = api_key.surrogate_id
        api_key_id = api_key.id

    try:
        async with session_factory() as locker, session_factory() as contender:
            # Hold FOR NO KEY UPDATE on the committed row in transaction A, and
            # assert the row was actually found and locked.
            locked_id = await locker.scalar(
                select(WebhookApiKey.surrogate_id)
                .where(WebhookApiKey.surrogate_id == api_key_surrogate_id)
                .with_for_update(key_share=True)
            )
            assert locked_id == api_key_surrogate_id

            # Transaction B uses SKIP LOCKED so it must return immediately without
            # waiting for transaction A's lock (enforced with a tight lock_timeout).
            await contender.execute(text("SET LOCAL lock_timeout = '250ms'"))
            issued = await touch_credential_last_used(
                contender,
                WebhookApiKey,
                surrogate_id=api_key_surrogate_id,
                last_used_at=None,
            )
            assert issued is True

            await locker.rollback()

        # The skipped update must have left last_used_at NULL.
        async with session_factory() as verifier:
            last_used = await verifier.scalar(
                select(WebhookApiKey.last_used_at).where(WebhookApiKey.id == api_key_id)
            )
            assert last_used is None

            # Once unlocked, the same helper records last_used_at.
            issued_after = await touch_credential_last_used(
                verifier,
                WebhookApiKey,
                surrogate_id=api_key_surrogate_id,
                last_used_at=None,
            )
            assert issued_after is True
            updated_last_used = await verifier.scalar(
                select(WebhookApiKey.last_used_at).where(WebhookApiKey.id == api_key_id)
            )
            assert updated_last_used is not None
    finally:
        async with session_factory() as cleaner:
            await cleaner.execute(
                delete(WebhookApiKey).where(WebhookApiKey.workspace_id == workspace_id)
            )
            await cleaner.execute(
                delete(Webhook).where(Webhook.workspace_id == workspace_id)
            )
            await cleaner.execute(
                delete(Workflow).where(Workflow.workspace_id == workspace_id)
            )
            await cleaner.execute(delete(Workspace).where(Workspace.id == workspace_id))
            await cleaner.execute(delete(Organization).where(Organization.id == org_id))
            await cleaner.commit()
