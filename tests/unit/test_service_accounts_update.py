from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import tracecat.service_accounts.service as service_accounts_service
from tracecat.auth.types import Role
from tracecat.authz.enums import ScopeSource
from tracecat.authz.scopes import ADMIN_SCOPES, ORG_OWNER_SCOPES
from tracecat.db.models import Scope
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.service_accounts.service import (
    OrganizationServiceAccountService,
    WorkspaceServiceAccountService,
)
from tracecat.tiers import defaults as tier_defaults


@pytest.fixture(autouse=True)
def enable_service_accounts_entitlement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tier_defaults,
        "DEFAULT_ENTITLEMENTS",
        tier_defaults.DEFAULT_ENTITLEMENTS.model_copy(
            update={"service_accounts": True}
        ),
    )


class _NoopSession:
    def add(self, _obj: Any) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def refresh(self, _obj: Any, _attrs: list[str]) -> None:
        return None


@pytest.mark.anyio
async def test_update_service_account_can_clear_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_account = SimpleNamespace(
        id=uuid.uuid4(),
        name="Org automation",
        description="to be cleared",
        disabled_at=None,
        scopes=[],
    )
    service = OrganizationServiceAccountService(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            scopes=frozenset({"org:service_account:update"}),
        ),
    )
    monkeypatch.setattr(
        service, "get_service_account", AsyncMock(return_value=service_account)
    )

    updated = await service.update_service_account(
        service_account.id,
        name=None,
        description=None,
        description_provided=True,
        scope_ids=None,
    )

    assert updated.description is None


@pytest.mark.anyio
async def test_issue_api_key_locks_service_account_before_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_account_id = uuid.uuid4()
    active_key = SimpleNamespace(
        id=uuid.uuid4(),
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        revoked_at=None,
        revoked_by=None,
    )
    created_key = SimpleNamespace(id=uuid.uuid4())
    service_account = SimpleNamespace(
        id=service_account_id,
        disabled_at=None,
        api_keys=[active_key],
        scopes=[],
    )
    refreshed_service_account = SimpleNamespace(
        id=service_account_id,
        disabled_at=None,
        api_keys=[active_key, created_key],
    )
    service = OrganizationServiceAccountService(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            scopes=frozenset({"org:service_account:update"}),
        ),
    )
    get_service_account = AsyncMock(
        side_effect=[service_account, refreshed_service_account]
    )
    monkeypatch.setattr(service, "get_service_account", get_service_account)
    monkeypatch.setattr(
        service,
        "_create_api_key",
        AsyncMock(return_value=(created_key, "tcok_test_raw")),
    )

    result = await service._issue_api_key(service_account_id, name="Rotated")

    assert result.api_key is created_key
    assert active_key.revoked_at is not None
    assert active_key.revoked_by == service.role.user_id
    get_service_account.assert_any_await(service_account_id, for_update=True)


@pytest.mark.anyio
async def test_create_service_account_rejects_scopes_not_held_by_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = OrganizationServiceAccountService(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            scopes=frozenset({"org:service_account:create"}),
        ),
    )
    monkeypatch.setattr(
        service,
        "_resolve_scopes",
        AsyncMock(
            return_value=[
                Scope(
                    id=uuid.uuid4(),
                    name="workspace:delete",
                    resource="workspace",
                    action="delete",
                    source=ScopeSource.PLATFORM,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        service_accounts_service,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({"org:service_account:create"})),
    )

    with pytest.raises(
        TracecatAuthorizationError,
        match=(
            "Cannot assign service account scopes not held by the caller: "
            "workspace:delete"
        ),
    ):
        await service.create_service_account(
            name="Org automation",
            description=None,
            scope_ids=[uuid.uuid4()],
            initial_key_name="Primary",
        )


@pytest.mark.anyio
async def test_update_service_account_rejects_scopes_not_held_by_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_account = SimpleNamespace(
        id=uuid.uuid4(),
        name="Org automation",
        description=None,
        disabled_at=None,
        scopes=[],
    )
    service = OrganizationServiceAccountService(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            scopes=frozenset({"org:service_account:update"}),
        ),
    )
    monkeypatch.setattr(
        service, "get_service_account", AsyncMock(return_value=service_account)
    )
    monkeypatch.setattr(
        service,
        "_resolve_scopes",
        AsyncMock(
            return_value=[
                Scope(
                    id=uuid.uuid4(),
                    name="workspace:delete",
                    resource="workspace",
                    action="delete",
                    source=ScopeSource.PLATFORM,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        service_accounts_service,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({"org:service_account:update"})),
    )

    with pytest.raises(
        TracecatAuthorizationError,
        match=(
            "Cannot assign service account scopes not held by the caller: "
            "workspace:delete"
        ),
    ):
        await service.update_service_account(
            service_account.id,
            name=None,
            description=None,
            description_provided=False,
            scope_ids=[uuid.uuid4()],
        )


@pytest.mark.anyio
async def test_service_account_ceiling_needs_both_sync_replacements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Re-saving a migrated service account resubmits its deprecated sync
    # scopes, which preset admins no longer hold but which they replace.
    effective_scopes = AsyncMock(
        return_value=frozenset({"workspace_sync:push", "workspace_sync:pull"})
    )
    monkeypatch.setattr(
        service_accounts_service, "compute_effective_scopes", effective_scopes
    )
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
    )

    def scope(name: str) -> Scope:
        resource, action = name.split(":")
        return Scope(
            id=uuid.uuid4(),
            name=name,
            resource=resource,
            action=action,
            source=ScopeSource.PLATFORM,
        )

    await service_accounts_service._ensure_role_can_assign_scopes(
        role, [scope("workflow:sync"), scope("workspace_sync:sync")]
    )

    # Old app pods still honor the deprecated names: a caller without pull
    # must not be able to grant them.
    effective_scopes.return_value = frozenset({"workspace_sync:push"})
    with pytest.raises(
        TracecatAuthorizationError,
        match="not held by the caller: workspace_sync:sync",
    ):
        await service_accounts_service._ensure_role_can_assign_scopes(
            role, [scope("workspace_sync:sync"), scope("workspace_sync:push")]
        )


def _scope(name: str) -> Scope:
    resource, action = name.rsplit(":", 1)
    return Scope(
        id=uuid.uuid4(),
        name=name,
        resource=resource,
        action=action,
        source=ScopeSource.PLATFORM,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service_cls", "update_scope"),
    [
        (OrganizationServiceAccountService, "org:service_account:update"),
        (WorkspaceServiceAccountService, "workspace:service_account:update"),
    ],
)
async def test_issue_api_key_requires_caller_to_hold_service_account_scopes(
    monkeypatch: pytest.MonkeyPatch,
    service_cls: type[OrganizationServiceAccountService]
    | type[WorkspaceServiceAccountService],
    update_scope: str,
) -> None:
    active_key = SimpleNamespace(
        id=uuid.uuid4(),
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        revoked_at=None,
        revoked_by=None,
    )
    service_account = SimpleNamespace(
        id=uuid.uuid4(),
        disabled_at=None,
        api_keys=[active_key],
        scopes=[_scope("case:read"), _scope("secret:read")],
    )
    service = service_cls(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            scopes=frozenset({update_scope}),
        ),
    )
    monkeypatch.setattr(
        service, "get_service_account", AsyncMock(return_value=service_account)
    )
    create_api_key = AsyncMock(side_effect=AssertionError("no key may be created"))
    monkeypatch.setattr(service, "_create_api_key", create_api_key)
    monkeypatch.setattr(
        service_accounts_service,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({update_scope, "case:read"})),
    )

    with pytest.raises(
        TracecatAuthorizationError,
        match="Cannot assign service account scopes not held by the caller: secret:read",
    ):
        await service.issue_api_key(service_account.id, name="Rotated")

    assert active_key.revoked_at is None
    create_api_key.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service_cls", "disable_scope"),
    [
        (OrganizationServiceAccountService, "org:service_account:disable"),
        (WorkspaceServiceAccountService, "workspace:service_account:disable"),
    ],
)
async def test_enable_service_account_requires_caller_to_hold_its_scopes(
    monkeypatch: pytest.MonkeyPatch,
    service_cls: type[OrganizationServiceAccountService]
    | type[WorkspaceServiceAccountService],
    disable_scope: str,
) -> None:
    disabled_at = datetime(2024, 1, 1, tzinfo=UTC)
    service_account = SimpleNamespace(
        id=uuid.uuid4(),
        disabled_at=disabled_at,
        scopes=[_scope("secret:read")],
    )
    service = service_cls(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            scopes=frozenset({disable_scope}),
        ),
    )
    monkeypatch.setattr(
        service, "get_service_account", AsyncMock(return_value=service_account)
    )
    monkeypatch.setattr(
        service_accounts_service,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({disable_scope})),
    )

    with pytest.raises(
        TracecatAuthorizationError,
        match="Cannot assign service account scopes not held by the caller: secret:read",
    ):
        await service.enable_service_account(service_account.id)

    assert service_account.disabled_at == disabled_at


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("caller_scopes", "allowed"),
    [(ORG_OWNER_SCOPES, True), (ADMIN_SCOPES, False)],
)
async def test_issue_api_key_for_account_with_workspace_member_invite(
    monkeypatch: pytest.MonkeyPatch,
    caller_scopes: frozenset[str],
    allowed: bool,
) -> None:
    created_key = SimpleNamespace(id=uuid.uuid4())
    scopes = [_scope("workspace:member:invite"), _scope("case:read")]
    service_account = SimpleNamespace(
        id=uuid.uuid4(), disabled_at=None, api_keys=[], scopes=scopes
    )
    refreshed_service_account = SimpleNamespace(
        id=service_account.id, disabled_at=None, api_keys=[created_key], scopes=scopes
    )
    service = WorkspaceServiceAccountService(
        cast(AsyncSession, _NoopSession()),
        role=Role(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            scopes=caller_scopes,
        ),
    )
    monkeypatch.setattr(
        service,
        "get_service_account",
        AsyncMock(side_effect=[service_account, refreshed_service_account]),
    )
    create_api_key = AsyncMock(return_value=(created_key, "tc_ws_sk_raw"))
    monkeypatch.setattr(service, "_create_api_key", create_api_key)
    monkeypatch.setattr(
        service_accounts_service,
        "compute_effective_scopes",
        AsyncMock(return_value=caller_scopes),
    )

    if allowed:
        result = await service.issue_api_key(service_account.id, name="Rotated")
        assert result.raw_key == "tc_ws_sk_raw"
        return
    with pytest.raises(
        TracecatAuthorizationError,
        match="not held by the caller: workspace:member:invite",
    ):
        await service.issue_api_key(service_account.id, name="Rotated")
    create_api_key.assert_not_awaited()
