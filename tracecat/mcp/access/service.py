"""Service layer for reviewing MCP access: credentials and client connections."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from tracecat.authz.controls import has_scope, require_scope
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import (
    GroupRoleAssignment,
    MCPClientConnection,
    MCPPersonalAccessToken,
    Membership,
    OrganizationMembership,
    RoleScope,
    Scope,
    User,
    UserRoleAssignment,
    effective_group_members,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.mcp.access.schemas import (
    MCPAccessUserRead,
    MCPClientConnectionRead,
    MCPOAuthClientRead,
)
from tracecat.mcp.access.types import (
    MAX_CONNECTIONS_PER_USER,
    MCP_ACCESS_ADMIN_SCOPE,
    OAUTH_CONNECTION_ACTIVE_SECONDS,
    MCPAccessStatus,
    MCPCredentialType,
)
from tracecat.mcp.personal_access_tokens.constants import MCP_PAT_CLIENT_ID_PREFIX
from tracecat.mcp.personal_access_tokens.schemas import MCPPersonalAccessTokenRead
from tracecat.pagination import (
    BaseCursorPaginator,
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.service import BaseWorkspaceService

_INVALID_CURSOR = "Invalid cursor for MCP access"

# fastapi-users types these columns as plain values, not SQLAlchemy columns.
_ORG_WORKSPACE_READ_SCOPE = "org:workspace:read"
_USER_ID = cast(Any, User.id)
_USER_EMAIL = cast(Any, User.email)


class MCPAccessService(BaseWorkspaceService):
    service_name = "mcp_access"

    @property
    def can_manage_all_users(self) -> bool:
        return has_scope(self.role.scopes or frozenset(), MCP_ACCESS_ADMIN_SCOPE)

    def _token_filters(
        self, *, status: MCPAccessStatus | None, now: datetime
    ) -> list[sa.ColumnElement[bool]]:
        filters: list[sa.ColumnElement[bool]] = [
            MCPPersonalAccessToken.organization_id == self.organization_id,
            MCPPersonalAccessToken.workspace_id == self.workspace_id,
        ]
        if not self.can_manage_all_users:
            filters.append(MCPPersonalAccessToken.user_id == self.role.user_id)
        is_active = sa.and_(
            MCPPersonalAccessToken.revoked_at.is_(None),
            sa.or_(
                MCPPersonalAccessToken.expires_at.is_(None),
                MCPPersonalAccessToken.expires_at > now,
            ),
        )
        match status:
            case MCPAccessStatus.ACTIVE:
                filters.append(is_active)
            case MCPAccessStatus.INACTIVE:
                filters.append(sa.not_(is_active))
            case None:
                pass
        return filters

    def _oauth_filters(
        self, *, status: MCPAccessStatus | None, now: datetime
    ) -> list[sa.ColumnElement[bool]]:
        # OAuth connections are organization-wide, so they appear in every
        # workspace the user can access.
        is_workspace_member = (
            select(1)
            .where(
                Membership.user_id == MCPClientConnection.user_id,
                Membership.workspace_id == self.workspace_id,
            )
            .exists()
        )
        # Organization admins and owners reach every workspace without a
        # workspace membership, the same way `resolve_role` admits them.
        reads_all_workspaces = sa.or_(
            select(1)
            .select_from(UserRoleAssignment)
            .join(RoleScope, RoleScope.role_id == UserRoleAssignment.role_id)
            .join(Scope, Scope.id == RoleScope.scope_id)
            .where(
                UserRoleAssignment.user_id == MCPClientConnection.user_id,
                UserRoleAssignment.organization_id == self.organization_id,
                UserRoleAssignment.workspace_id.is_(None),
                Scope.name == _ORG_WORKSPACE_READ_SCOPE,
            )
            .exists(),
            select(1)
            .select_from(GroupRoleAssignment)
            .join(
                effective_group_members,
                effective_group_members.c.group_id == GroupRoleAssignment.group_id,
            )
            .join(RoleScope, RoleScope.role_id == GroupRoleAssignment.role_id)
            .join(Scope, Scope.id == RoleScope.scope_id)
            .where(
                effective_group_members.c.user_id == MCPClientConnection.user_id,
                GroupRoleAssignment.organization_id == self.organization_id,
                GroupRoleAssignment.workspace_id.is_(None),
                Scope.name == _ORG_WORKSPACE_READ_SCOPE,
            )
            .exists(),
        )
        filters: list[sa.ColumnElement[bool]] = [
            MCPClientConnection.organization_id == self.organization_id,
            MCPClientConnection.credential_type == MCPCredentialType.OAUTH_CLIENT,
            MCPClientConnection.workspace_id.is_(None),
            sa.or_(is_workspace_member, reads_all_workspaces),
        ]
        if not self.can_manage_all_users:
            filters.append(MCPClientConnection.user_id == self.role.user_id)
        cutoff = now - timedelta(seconds=OAUTH_CONNECTION_ACTIVE_SECONDS)
        # Activity is per OAuth client, not per row: a client that reconnects
        # from a new IP stays active on all of its rows.
        same_client = aliased(MCPClientConnection)
        is_active = (
            select(1)
            .where(
                same_client.organization_id == MCPClientConnection.organization_id,
                same_client.user_id == MCPClientConnection.user_id,
                same_client.credential_type == MCPClientConnection.credential_type,
                same_client.credential_id == MCPClientConnection.credential_id,
                same_client.workspace_id.is_(None),
                same_client.last_seen_at > cutoff,
            )
            .exists()
        )
        match status:
            case MCPAccessStatus.ACTIVE:
                filters.append(is_active)
            case MCPAccessStatus.INACTIVE:
                filters.append(sa.not_(is_active))
            case None:
                pass
        return filters

    @require_scope("workspace:read")
    async def list_users(
        self,
        params: CursorPaginationParams,
        *,
        status: MCPAccessStatus | None = None,
        credential_type: MCPCredentialType | None = None,
    ) -> CursorPaginatedResponse[MCPAccessUserRead]:
        """List users with MCP credentials in this workspace.

        Callers without the admin scope only see themselves. The status and
        credential type filters apply to credentials; a user is listed when at
        least one of their credentials matches.
        """
        now = datetime.now(UTC)
        include_tokens = credential_type in (None, MCPCredentialType.MCP_TOKEN)
        include_oauth = credential_type in (None, MCPCredentialType.OAUTH_CLIENT)
        token_filters = self._token_filters(status=status, now=now)
        oauth_filters = self._oauth_filters(status=status, now=now)

        has_credential: list[sa.ColumnElement[bool]] = []
        if include_tokens:
            has_credential.append(
                select(1)
                .where(MCPPersonalAccessToken.user_id == _USER_ID, *token_filters)
                .exists()
            )
        if include_oauth:
            has_credential.append(
                select(1)
                .where(MCPClientConnection.user_id == _USER_ID, *oauth_filters)
                .exists()
            )
        user_filter = sa.or_(*has_credential)
        if not self.can_manage_all_users:
            user_filter = sa.and_(_USER_ID == self.role.user_id, user_filter)

        stmt = select(_USER_ID, _USER_EMAIL).where(user_filter)
        if params.cursor:
            try:
                cursor_data = BaseCursorPaginator.decode_cursor(params.cursor)
                cursor_id = uuid.UUID(cursor_data.id)
            except ValueError as exc:
                raise TracecatValidationError(_INVALID_CURSOR) from exc
            cursor_email = cursor_data.sort_value
            if not isinstance(cursor_email, str):
                raise TracecatValidationError(_INVALID_CURSOR)
            position = sa.tuple_(_USER_EMAIL, _USER_ID)
            cursor_position = sa.tuple_(sa.literal(cursor_email), sa.literal(cursor_id))
            stmt = stmt.where(
                position < cursor_position
                if params.reverse
                else position > cursor_position
            )
        if params.reverse:
            stmt = stmt.order_by(_USER_EMAIL.desc(), _USER_ID.desc())
        else:
            stmt = stmt.order_by(_USER_EMAIL.asc(), _USER_ID.asc())

        result = await self.session.execute(stmt.limit(params.limit + 1))
        rows = list(result.tuples().all())
        has_extra = len(rows) > params.limit
        rows = rows[: params.limit]
        if params.reverse:
            rows.reverse()
            has_more, has_previous = params.cursor is not None, has_extra
        else:
            has_more, has_previous = has_extra, params.cursor is not None

        def encode(row: tuple[uuid.UUID, str]) -> str:
            return BaseCursorPaginator.encode_cursor(
                row[0], sort_column="email", sort_value=row[1]
            )

        user_ids = [user_id for user_id, _ in rows]
        tokens_by_user: dict[uuid.UUID, list[MCPPersonalAccessTokenRead]] = {}
        oauth_by_user: dict[uuid.UUID, list[MCPOAuthClientRead]] = {}
        connections_by_user: dict[uuid.UUID, list[MCPClientConnectionRead]] = {}
        if user_ids:
            if include_tokens:
                tokens_by_user = await self._list_tokens(user_ids, token_filters)
            if include_oauth:
                oauth_by_user = await self._list_oauth_clients(
                    user_ids, oauth_filters, now=now
                )
            connections_by_user = await self._list_connections(
                user_ids,
                token_filters=token_filters if include_tokens else None,
                oauth_filters=oauth_filters if include_oauth else None,
            )

        items: list[MCPAccessUserRead] = []
        for user_id, email in rows:
            tokens = tokens_by_user.get(user_id, [])
            oauth_clients = oauth_by_user.get(user_id, [])
            connections = connections_by_user.get(user_id, [])
            seen = [
                *(t.last_used_at for t in tokens if t.last_used_at is not None),
                *(c.last_seen_at for c in oauth_clients),
                *(c.last_seen_at for c in connections),
            ]
            items.append(
                MCPAccessUserRead(
                    user_id=user_id,
                    email=email,
                    is_active=any(_token_is_active(t, now) for t in tokens)
                    or any(c.is_active for c in oauth_clients),
                    last_connected_at=max(seen, default=None),
                    tokens=tokens,
                    oauth_clients=oauth_clients,
                    connections=connections,
                )
            )

        return CursorPaginatedResponse(
            items=items,
            next_cursor=encode(rows[-1]) if rows and has_more else None,
            prev_cursor=encode(rows[0]) if rows and has_previous else None,
            has_more=has_more,
            has_previous=has_previous,
        )

    async def _list_tokens(
        self,
        user_ids: list[uuid.UUID],
        token_filters: list[sa.ColumnElement[bool]],
    ) -> dict[uuid.UUID, list[MCPPersonalAccessTokenRead]]:
        result = await self.session.execute(
            select(MCPPersonalAccessToken)
            .where(MCPPersonalAccessToken.user_id.in_(user_ids), *token_filters)
            .order_by(
                MCPPersonalAccessToken.created_at.desc(),
                MCPPersonalAccessToken.id.desc(),
            )
        )
        grouped: dict[uuid.UUID, list[MCPPersonalAccessTokenRead]] = {}
        for token in result.scalars().all():
            grouped.setdefault(token.user_id, []).append(
                MCPPersonalAccessTokenRead.model_validate(token, from_attributes=True)
            )
        return grouped

    async def _list_oauth_clients(
        self,
        user_ids: list[uuid.UUID],
        oauth_filters: list[sa.ColumnElement[bool]],
        *,
        now: datetime,
    ) -> dict[uuid.UUID, list[MCPOAuthClientRead]]:
        last_seen_at = func.max(MCPClientConnection.last_seen_at)
        result = await self.session.execute(
            select(
                MCPClientConnection.user_id,
                MCPClientConnection.credential_id,
                func.max(MCPClientConnection.credential_name),
                func.min(MCPClientConnection.first_seen_at),
                last_seen_at,
            )
            .where(MCPClientConnection.user_id.in_(user_ids), *oauth_filters)
            .group_by(MCPClientConnection.user_id, MCPClientConnection.credential_id)
            .order_by(last_seen_at.desc(), MCPClientConnection.credential_id)
        )
        cutoff = now - timedelta(seconds=OAUTH_CONNECTION_ACTIVE_SECONDS)
        grouped: dict[uuid.UUID, list[MCPOAuthClientRead]] = {}
        for (
            user_id,
            client_id,
            client_name,
            first_seen,
            last_seen,
        ) in result.tuples().all():
            grouped.setdefault(user_id, []).append(
                MCPOAuthClientRead(
                    client_id=client_id,
                    client_name=client_name,
                    first_seen_at=first_seen,
                    last_seen_at=last_seen,
                    is_active=last_seen > cutoff,
                )
            )
        return grouped

    async def _list_connections(
        self,
        user_ids: list[uuid.UUID],
        *,
        token_filters: list[sa.ColumnElement[bool]] | None,
        oauth_filters: list[sa.ColumnElement[bool]] | None,
    ) -> dict[uuid.UUID, list[MCPClientConnectionRead]]:
        credential_filters: list[sa.ColumnElement[bool]] = []
        if token_filters is not None:
            credential_filters.append(
                sa.and_(
                    MCPClientConnection.organization_id == self.organization_id,
                    MCPClientConnection.credential_type == MCPCredentialType.MCP_TOKEN,
                    MCPClientConnection.credential_id.in_(
                        select(MCPPersonalAccessToken.key_id).where(*token_filters)
                    ),
                )
            )
        if oauth_filters is not None:
            credential_filters.append(sa.and_(*oauth_filters))

        rank = (
            func.row_number()
            .over(
                partition_by=MCPClientConnection.user_id,
                order_by=(
                    MCPClientConnection.last_seen_at.desc(),
                    MCPClientConnection.id,
                ),
            )
            .label("rank")
        )
        ranked = (
            select(MCPClientConnection.id, rank)
            .where(
                MCPClientConnection.user_id.in_(user_ids),
                sa.or_(*credential_filters),
            )
            .subquery()
        )
        result = await self.session.execute(
            select(MCPClientConnection)
            .join(ranked, ranked.c.id == MCPClientConnection.id)
            .where(ranked.c.rank <= MAX_CONNECTIONS_PER_USER)
            .order_by(MCPClientConnection.last_seen_at.desc(), MCPClientConnection.id)
        )
        grouped: dict[uuid.UUID, list[MCPClientConnectionRead]] = {}
        for row in result.scalars().all():
            grouped.setdefault(row.user_id, []).append(
                MCPClientConnectionRead(
                    id=row.id,
                    credential_type=MCPCredentialType(row.credential_type),
                    credential_id=row.credential_id,
                    credential_name=row.credential_name,
                    client_name=row.client_name or None,
                    client_version=row.client_version,
                    ip_address=row.ip_address or None,
                    first_seen_at=row.first_seen_at,
                    last_seen_at=row.last_seen_at,
                )
            )
        return grouped


def _token_is_active(token: MCPPersonalAccessTokenRead, now: datetime) -> bool:
    if token.revoked_at is not None:
        return False
    return token.expires_at is None or token.expires_at > now


def _truncate(value: str | None, length: int) -> str | None:
    if value is None:
        return None
    return value.strip()[:length] or None


async def _resolve_connection_targets(
    session: AsyncSession,
    *,
    client_id: str,
    email: str | None,
    claimed_org_ids: frozenset[uuid.UUID],
) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID | None, MCPCredentialType, str]]:
    """Resolve (user, organization, workspace, credential type, credential ID)."""
    if client_id.startswith(MCP_PAT_CLIENT_ID_PREFIX):
        key_id = client_id.removeprefix(MCP_PAT_CLIENT_ID_PREFIX)
        result = await session.execute(
            select(
                MCPPersonalAccessToken.user_id,
                MCPPersonalAccessToken.organization_id,
                MCPPersonalAccessToken.workspace_id,
            ).where(MCPPersonalAccessToken.key_id == key_id)
        )
        if (row := result.tuples().one_or_none()) is None:
            return []
        user_id, organization_id, workspace_id = row
        return [
            (
                user_id,
                organization_id,
                workspace_id,
                MCPCredentialType.MCP_TOKEN,
                key_id,
            )
        ]

    if not email or not client_id:
        return []
    stmt = (
        select(OrganizationMembership.user_id, OrganizationMembership.organization_id)
        .join(User, _USER_ID == OrganizationMembership.user_id)
        .where(func.lower(_USER_EMAIL) == email.lower())
    )
    if claimed_org_ids:
        stmt = stmt.where(OrganizationMembership.organization_id.in_(claimed_org_ids))
    result = await session.execute(stmt)
    return [
        (user_id, organization_id, None, MCPCredentialType.OAUTH_CLIENT, client_id)
        for user_id, organization_id in result.tuples().all()
    ]


async def record_mcp_client_connection(
    *,
    client_id: str,
    email: str | None,
    claimed_org_ids: frozenset[uuid.UUID],
    oauth_client_name: str | None,
    client_name: str | None,
    client_version: str | None,
    user_agent: str | None,
    ip_address: str | None,
) -> None:
    """Upsert the connection row for an MCP ``initialize`` request.

    ``client_id`` is the authenticated credential: ``mcp_pat:<key_id>`` for an
    MCP token, otherwise the OAuth client ID.
    """
    now = datetime.now(UTC)
    async with get_async_session_bypass_rls_context_manager() as session:
        targets = await _resolve_connection_targets(
            session,
            client_id=client_id,
            email=email,
            claimed_org_ids=claimed_org_ids,
        )
        if not targets:
            return
        values = [
            {
                "id": uuid.uuid4(),
                "user_id": user_id,
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "credential_type": credential_type.value,
                "credential_id": credential_id[:255],
                "credential_name": _truncate(oauth_client_name, 255)
                if credential_type is MCPCredentialType.OAUTH_CLIENT
                else None,
                "client_name": _truncate(client_name, 255) or "",
                "client_version": _truncate(client_version, 64),
                "user_agent": _truncate(user_agent, 512),
                "ip_address": _truncate(ip_address, 64) or "",
                "first_seen_at": now,
                "last_seen_at": now,
            }
            for user_id, organization_id, workspace_id, credential_type, credential_id in targets
        ]
        stmt = pg_insert(MCPClientConnection).values(values)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_mcp_client_connection_identity",
            set_={
                "last_seen_at": stmt.excluded.last_seen_at,
                "credential_name": stmt.excluded.credential_name,
                "client_version": stmt.excluded.client_version,
                "user_agent": stmt.excluded.user_agent,
                "updated_at": stmt.excluded.last_seen_at,
            },
        )
        await session.execute(stmt)
        await session.commit()
