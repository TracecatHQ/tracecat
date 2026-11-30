"""Tests for the MCP access review service and connection recording."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import tracecat.mcp.access.service as mcp_access_service
from tests.support.membership import grant_org_membership, grant_workspace_membership
from tracecat.auth.api_keys import generate_managed_api_key
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.db.models import (
    MCPClientConnection,
    MCPPersonalAccessToken,
    Organization,
    User,
    Workspace,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.mcp.access.service import MCPAccessService, record_mcp_client_connection
from tracecat.mcp.access.types import MCPAccessStatus, MCPCredentialType
from tracecat.mcp.personal_access_tokens.constants import (
    MCP_PAT_CLIENT_ID_PREFIX,
    MCP_PAT_PREFIX,
)
from tracecat.mcp.personal_access_tokens.service import MCPPersonalAccessTokenService
from tracecat.pagination import CursorPaginationParams

pytestmark = pytest.mark.anyio

MEMBER_SCOPES = frozenset({"workspace:read"})
ADMIN_SCOPES = frozenset({"workspace:read", "workspace:update"})


async def _create_org_workspace(
    session: AsyncSession,
) -> tuple[Organization, Workspace]:
    test_id = uuid.uuid4().hex
    organization = Organization(
        id=uuid.uuid4(),
        name=f"MCP access test {test_id}",
        slug=f"mcp-access-test-{test_id}",
        is_active=True,
    )
    workspace = Workspace(
        id=uuid.uuid4(),
        organization_id=organization.id,
        name=f"MCP access workspace {test_id}",
    )
    session.add_all([organization, workspace])
    await session.commit()
    return organization, workspace


async def _create_member(
    session: AsyncSession,
    organization: Organization,
    workspace: Workspace,
    *,
    name: str,
    org_wide_role: bool = True,
) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex}@example.com",
        hashed_password="not-used",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.flush()
    if org_wide_role:
        await grant_org_membership(
            session, user_id=user.id, organization_id=organization.id
        )
    await grant_workspace_membership(
        session,
        user_id=user.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    await session.commit()
    return user


async def _store_token(
    session: AsyncSession,
    *,
    user: User,
    workspace: Workspace,
    revoked: bool = False,
) -> MCPPersonalAccessToken:
    generated = generate_managed_api_key(prefix=MCP_PAT_PREFIX)
    token = MCPPersonalAccessToken(
        id=uuid.uuid4(),
        user_id=user.id,
        organization_id=workspace.organization_id,
        workspace_id=workspace.id,
        name="Laptop",
        key_id=generated.key_id,
        hashed=generated.hashed,
        salt=generated.salt_b64,
        preview=generated.preview(),
        revoked_at=datetime.now(UTC) if revoked else None,
        created_by=user.id,
    )
    session.add(token)
    await session.commit()
    return token


def _role(user: User, workspace: Workspace, scopes: frozenset[str]) -> Role:
    return Role(
        type="user",
        user_id=user.id,
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        service_id="tracecat-api",
        scopes=scopes,
    )


@pytest.fixture
def record_in_test_session(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    @asynccontextmanager
    async def same_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        mcp_access_service,
        "get_async_session_bypass_rls_context_manager",
        same_session,
    )


async def _record(
    *,
    client_id: str,
    email: str | None = None,
    organization: Organization | None = None,
    client_name: str | None = "codex-mcp-client",
    ip_address: str | None = "203.0.113.7",
    oauth_client_name: str | None = None,
) -> None:
    await record_mcp_client_connection(
        client_id=client_id,
        email=email,
        claimed_org_ids=frozenset({organization.id}) if organization else frozenset(),
        oauth_client_name=oauth_client_name,
        client_name=client_name,
        client_version="1.0.0",
        user_agent="codex/1.0.0",
        ip_address=ip_address,
    )


@pytest.mark.usefixtures("record_in_test_session")
async def test_record_connection_upserts_one_row_per_client_and_ip(
    session: AsyncSession,
) -> None:
    organization, workspace = await _create_org_workspace(session)
    user = await _create_member(session, organization, workspace, name="alice")
    token = await _store_token(session, user=user, workspace=workspace)
    client_id = f"{MCP_PAT_CLIENT_ID_PREFIX}{token.key_id}"

    await _record(client_id=client_id)
    await _record(client_id=client_id)
    await _record(client_id=client_id, ip_address="203.0.113.8")
    await _record(client_id=client_id, client_name=None, ip_address=None)

    rows = (
        (
            await session.execute(
                select(MCPClientConnection).where(
                    MCPClientConnection.user_id == user.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted((row.client_name, row.ip_address) for row in rows) == [
        ("", ""),
        ("codex-mcp-client", "203.0.113.7"),
        ("codex-mcp-client", "203.0.113.8"),
    ]
    repeated = next(row for row in rows if row.ip_address == "203.0.113.7")
    assert repeated.last_seen_at > repeated.first_seen_at
    assert {row.workspace_id for row in rows} == {workspace.id}
    assert {row.credential_type for row in rows} == {MCPCredentialType.MCP_TOKEN}


@pytest.mark.usefixtures("record_in_test_session")
async def test_record_connection_ignores_unknown_credentials(
    session: AsyncSession,
) -> None:
    organization, _ = await _create_org_workspace(session)
    outsider = User(
        id=uuid.uuid4(),
        email=f"outsider-{uuid.uuid4().hex}@example.com",
        hashed_password="not-used",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(outsider)
    await session.commit()

    await _record(client_id=f"{MCP_PAT_CLIENT_ID_PREFIX}missing")
    await _record(
        client_id="oauth-client", email=outsider.email, organization=organization
    )
    await _record(client_id="oauth-client", email=None, organization=organization)

    assert (
        await session.scalar(
            select(MCPClientConnection).where(
                MCPClientConnection.organization_id == organization.id
            )
        )
    ) is None


@pytest.mark.usefixtures("record_in_test_session")
async def test_list_users_scopes_members_to_their_own_access(
    session: AsyncSession,
) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    bob = await _create_member(session, organization, workspace, name="bob")
    alice_token = await _store_token(session, user=alice, workspace=workspace)
    await _store_token(session, user=bob, workspace=workspace, revoked=True)
    await _record(client_id=f"{MCP_PAT_CLIENT_ID_PREFIX}{alice_token.key_id}")
    await _record(
        client_id="oauth-client-1",
        email=bob.email,
        organization=organization,
        client_name="claude-code",
        oauth_client_name="Claude Code",
    )
    params = CursorPaginationParams(limit=10)

    admin = MCPAccessService(session, role=_role(alice, workspace, ADMIN_SCOPES))
    page = await admin.list_users(params)
    assert [item.email for item in page.items] == [alice.email, bob.email]
    alice_item, bob_item = page.items
    assert [c.client_name for c in alice_item.connections] == ["codex-mcp-client"]
    assert alice_item.connections[0].ip_address == "203.0.113.7"
    assert alice_item.is_active
    assert alice_item.last_connected_at is not None
    assert len(bob_item.tokens) == 1
    assert [c.client_name for c in bob_item.oauth_clients] == ["Claude Code"]
    assert bob_item.oauth_clients[0].is_active

    member = MCPAccessService(session, role=_role(bob, workspace, MEMBER_SCOPES))
    page = await member.list_users(params)
    assert [item.user_id for item in page.items] == [bob.id]


@pytest.mark.usefixtures("record_in_test_session")
async def test_list_users_filters_by_status_and_credential_type(
    session: AsyncSession,
) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    bob = await _create_member(session, organization, workspace, name="bob")
    carol = await _create_member(session, organization, workspace, name="carol")
    await _store_token(session, user=alice, workspace=workspace)
    await _store_token(session, user=alice, workspace=workspace, revoked=True)
    await _store_token(session, user=bob, workspace=workspace, revoked=True)
    await _record(client_id="oauth-new", email=bob.email, organization=organization)
    await _record(client_id="oauth-old", email=carol.email, organization=organization)
    stale = await session.scalar(
        select(MCPClientConnection).where(MCPClientConnection.user_id == carol.id)
    )
    assert stale is not None
    stale.last_seen_at = datetime.now(UTC) - timedelta(days=90)
    await session.commit()

    service = MCPAccessService(session, role=_role(alice, workspace, ADMIN_SCOPES))
    params = CursorPaginationParams(limit=10)

    async def emails(**filters: object) -> list[str]:
        page = await service.list_users(params, **filters)  # pyright: ignore[reportArgumentType]
        return [item.email for item in page.items]

    assert await emails() == [alice.email, bob.email, carol.email]
    assert await emails(status=MCPAccessStatus.ACTIVE) == [alice.email, bob.email]
    assert await emails(status=MCPAccessStatus.INACTIVE) == [
        alice.email,
        bob.email,
        carol.email,
    ]
    assert await emails(
        status=MCPAccessStatus.ACTIVE, credential_type=MCPCredentialType.MCP_TOKEN
    ) == [alice.email]
    assert await emails(credential_type=MCPCredentialType.OAUTH_CLIENT) == [
        bob.email,
        carol.email,
    ]

    active = await service.list_users(params, status=MCPAccessStatus.ACTIVE)
    assert [len(item.tokens) for item in active.items] == [1, 0]
    assert all(item.is_active for item in active.items)


async def test_list_users_paginates_by_email(session: AsyncSession) -> None:
    organization, workspace = await _create_org_workspace(session)
    users = [
        await _create_member(session, organization, workspace, name=name)
        for name in ("alice", "bob", "carol")
    ]
    for user in users:
        await _store_token(session, user=user, workspace=workspace)
    service = MCPAccessService(session, role=_role(users[0], workspace, ADMIN_SCOPES))

    first = await service.list_users(CursorPaginationParams(limit=2))
    assert [item.email for item in first.items] == [users[0].email, users[1].email]
    assert first.has_more and first.next_cursor is not None

    second = await service.list_users(
        CursorPaginationParams(limit=2, cursor=first.next_cursor)
    )
    assert [item.email for item in second.items] == [users[2].email]
    assert not second.has_more and second.has_previous


async def test_oauth_connections_hidden_from_other_workspaces(
    session: AsyncSession, record_in_test_session: None
) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    other_workspace = Workspace(
        id=uuid.uuid4(), organization_id=organization.id, name="Other workspace"
    )
    session.add(other_workspace)
    await session.commit()
    # An org-wide role would make bob a member of every workspace.
    bob = await _create_member(
        session, organization, other_workspace, name="bob", org_wide_role=False
    )
    await _record(client_id="oauth-client", email=bob.email, organization=organization)

    params = CursorPaginationParams(limit=10)
    service = MCPAccessService(session, role=_role(alice, workspace, ADMIN_SCOPES))
    assert (await service.list_users(params)).items == []

    other = MCPAccessService(session, role=_role(bob, other_workspace, MEMBER_SCOPES))
    assert [item.user_id for item in (await other.list_users(params)).items] == [bob.id]


async def test_only_admins_revoke_other_users_tokens(session: AsyncSession) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    bob = await _create_member(session, organization, workspace, name="bob")
    token = await _store_token(session, user=bob, workspace=workspace)

    member = MCPPersonalAccessTokenService(
        session, role=_role(alice, workspace, MEMBER_SCOPES)
    )
    with pytest.raises(TracecatNotFoundError):
        await member.revoke_token(token.id)

    admin = MCPPersonalAccessTokenService(
        session, role=_role(alice, workspace, ADMIN_SCOPES)
    )
    await admin.revoke_token(token.id)
    await session.refresh(token)
    assert token.revoked_at is not None
    assert token.revoked_by == alice.id


@pytest.mark.usefixtures("record_in_test_session")
async def test_oauth_client_with_recent_connection_is_not_inactive(
    session: AsyncSession,
) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    for ip_address in ("203.0.113.7", "203.0.113.8"):
        await _record(
            client_id="oauth-client",
            email=alice.email,
            organization=organization,
            ip_address=ip_address,
        )
    stale = await session.scalar(
        select(MCPClientConnection).where(
            MCPClientConnection.ip_address == "203.0.113.7"
        )
    )
    assert stale is not None
    stale.last_seen_at = datetime.now(UTC) - timedelta(days=90)
    await session.commit()

    service = MCPAccessService(session, role=_role(alice, workspace, ADMIN_SCOPES))
    params = CursorPaginationParams(limit=10)

    inactive = await service.list_users(params, status=MCPAccessStatus.INACTIVE)
    assert inactive.items == []
    active = await service.list_users(params, status=MCPAccessStatus.ACTIVE)
    assert len(active.items) == 1
    assert len(active.items[0].connections) == 2


@pytest.mark.usefixtures("record_in_test_session")
async def test_oauth_connections_listed_for_org_admin_without_workspace_role(
    session: AsyncSession,
) -> None:
    organization, workspace = await _create_org_workspace(session)
    alice = await _create_member(session, organization, workspace, name="alice")
    org_admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex}@example.com",
        hashed_password="not-used",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(org_admin)
    await session.flush()
    await grant_org_membership(
        session,
        user_id=org_admin.id,
        organization_id=organization.id,
        slug="organization-admin",
    )
    await session.commit()
    await _record(
        client_id="oauth-client", email=org_admin.email, organization=organization
    )

    service = MCPAccessService(session, role=_role(alice, workspace, ADMIN_SCOPES))
    page = await service.list_users(CursorPaginationParams(limit=10))

    assert [item.email for item in page.items] == [org_admin.email]
    assert len(page.items[0].connections) == 1
