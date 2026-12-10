from __future__ import annotations

import uuid
from collections.abc import Generator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tracecat.auth import credentials, ip_allowlist_enforcement
from tracecat.auth.api_keys import generate_managed_api_key
from tracecat.auth.credentials import RoleACL, _authenticate_api_key
from tracecat.auth.ip_allowlist import OrgIPAllowlist
from tracecat.auth.types import Role
from tracecat.contexts import (
    ctx_request_service_account_id,
    ctx_request_user_id,
    ctx_role,
)
from tracecat.db.engine import get_async_session
from tracecat.db.models import User


@pytest.fixture
def role_acl_app(monkeypatch: pytest.MonkeyPatch) -> Generator[FastAPI, None, None]:
    app = FastAPI()
    session = AsyncMock()

    async def override_get_async_session() -> AsyncMock:
        return session

    async def override_optional_current_active_user() -> None:
        return None

    app.dependency_overrides[get_async_session] = override_get_async_session
    app.dependency_overrides[credentials.optional_current_active_user] = (
        override_optional_current_active_user
    )
    monkeypatch.setattr(credentials, "set_rls_context", AsyncMock())
    monkeypatch.setattr(credentials, "set_rls_context_from_role", AsyncMock())
    # Keep allowlist enforcement active without sharing DB connections across
    # the separate event loops created by TestClient requests.
    monkeypatch.setattr(
        ip_allowlist_enforcement,
        "get_org_ip_allowlist",
        AsyncMock(return_value=OrgIPAllowlist(enabled=False, networks=())),
    )

    token = ctx_role.set(None)
    try:
        yield app
    finally:
        ctx_role.reset(token)
        app.dependency_overrides.clear()


def test_role_acl_extracts_internal_service_key_for_service_only_route(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(credentials.config, "TRACECAT__SERVICE_KEY", "service-secret")
    monkeypatch.setattr(
        credentials.config,
        "TRACECAT__SERVICE_ROLES_WHITELIST",
        ["tracecat-service"],
    )

    @role_acl_app.get("/service")
    async def service_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_service=True,
            require_workspace="no",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type, "service_id": role.service_id}

    response = TestClient(role_acl_app).get(
        "/service",
        headers={
            "x-tracecat-service-key": "service-secret",
            "x-tracecat-role-service-id": "tracecat-service",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "role_type": "service",
        "service_id": "tracecat-service",
    }


def test_role_acl_threads_tracecat_api_key_and_workspace_query(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    service_account_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"workflow:read"}),
    )
    authenticate_api_key = AsyncMock(return_value=service_account_role)
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/api-key")
    async def api_key_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="yes",
        ),
    ) -> dict[str, str]:
        assert role.workspace_id is not None
        return {
            "role_type": role.type,
            "workspace_id": str(role.workspace_id),
        }

    response = TestClient(role_acl_app).get(
        "/api-key",
        params={"workspace_id": str(workspace_id)},
        headers={"Authorization": "Bearer tc_ws_sk_managed-api-key_secret"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "role_type": "service_account",
        "workspace_id": str(workspace_id),
    }
    authenticate_api_key.assert_awaited_once_with(
        api_key="tc_ws_sk_managed-api-key_secret",
        workspace_id=workspace_id,
    )


def test_role_acl_rejects_legacy_tracecat_api_key_header(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authenticate_api_key = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/api-key-legacy")
    async def api_key_legacy_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="no",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    response = TestClient(role_acl_app).get(
        "/api-key-legacy",
        headers={"x-tracecat-api-key": "tc_ws_sk_managed-api-key_secret"},
    )

    assert response.status_code == 403
    authenticate_api_key.assert_not_awaited()


def test_role_acl_auto_workspace_uses_path_context(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    service_account_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"workflow:read"}),
    )
    authenticate_api_key = AsyncMock(return_value=service_account_role)
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/workspaces/{workspace_id}/api-key")
    async def api_key_path_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="yes",
            workspace_id_in_path="auto",
        ),
    ) -> dict[str, str]:
        assert role.workspace_id is not None
        return {
            "role_type": role.type,
            "workspace_id": str(role.workspace_id),
        }

    response = TestClient(role_acl_app).get(
        f"/workspaces/{workspace_id}/api-key",
        headers={"Authorization": "Bearer tc_ws_sk_managed-api-key_secret"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "role_type": "service_account",
        "workspace_id": str(workspace_id),
    }
    authenticate_api_key.assert_awaited_once_with(
        api_key="tc_ws_sk_managed-api-key_secret",
        workspace_id=workspace_id,
    )


def test_role_acl_auto_workspace_rejects_path_query_conflict(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path_workspace_id = uuid.uuid4()
    query_workspace_id = uuid.uuid4()
    authenticate_api_key = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/workspaces/{workspace_id}/api-key-conflict")
    async def api_key_conflict_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="yes",
            workspace_id_in_path="auto",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    response = TestClient(role_acl_app).get(
        f"/workspaces/{path_workspace_id}/api-key-conflict",
        params={"workspace_id": str(query_workspace_id)},
        headers={"Authorization": "Bearer tc_ws_sk_managed-api-key_secret"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Path and query workspace_id values must match"
    authenticate_api_key.assert_not_awaited()


def test_role_acl_auto_workspace_requires_workspace_context(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authenticate_api_key = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/api-key-missing-workspace")
    async def api_key_missing_workspace_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="yes",
            workspace_id_in_path="auto",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    response = TestClient(role_acl_app).get(
        "/api-key-missing-workspace",
        headers={"Authorization": "Bearer tc_ws_sk_managed-api-key_secret"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "workspace_id is required"
    authenticate_api_key.assert_not_awaited()


def test_role_acl_combined_service_and_api_key_route_uses_service_key_fallback(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_role = Role(
        type="service",
        service_id="tracecat-service",
        scopes=frozenset({"workflow:read"}),
    )
    authenticate_service = AsyncMock(return_value=service_role)
    authenticate_api_key = AsyncMock(return_value=None)
    monkeypatch.setattr(credentials, "_authenticate_service", authenticate_service)
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    @role_acl_app.get("/either")
    async def either_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_service=True,
            allow_api_key=True,
            require_workspace="no",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type, "service_id": role.service_id}

    response = TestClient(role_acl_app).get(
        "/either",
        headers={
            "x-tracecat-service-key": "service-secret",
            "x-tracecat-role-service-id": "tracecat-service",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "role_type": "service",
        "service_id": "tracecat-service",
    }
    authenticate_api_key.assert_not_awaited()
    authenticate_service.assert_awaited_once_with(ANY, "service-secret")


def test_role_acl_prefers_tracecat_api_key_when_both_headers_are_present(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_account_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"org:read"}),
    )
    authenticate_api_key = AsyncMock(return_value=service_account_role)
    authenticate_service = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)
    monkeypatch.setattr(credentials, "_authenticate_service", authenticate_service)

    @role_acl_app.get("/either-priority")
    async def either_priority_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_service=True,
            allow_api_key=True,
            require_workspace="no",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type, "service_id": role.service_id}

    response = TestClient(role_acl_app).get(
        "/either-priority",
        headers={
            "Authorization": "Bearer tc_org_sk_managed-api-key_secret",
            "x-tracecat-service-key": "service-secret",
            "x-tracecat-role-service-id": "tracecat-service",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "role_type": "service_account",
        "service_id": "tracecat-api",
    }
    authenticate_api_key.assert_awaited_once_with(
        api_key="tc_org_sk_managed-api-key_secret",
        workspace_id=None,
    )
    authenticate_service.assert_not_awaited()


def test_role_acl_attributes_denied_session_user_to_request_context(
    role_acl_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), is_superuser=False)

    async def override_user() -> User:
        return user

    role_acl_app.dependency_overrides[credentials.optional_current_active_user] = (
        override_user
    )
    monkeypatch.setattr(
        credentials,
        "_authenticate_user",
        AsyncMock(
            side_effect=HTTPException(status_code=404, detail="Workspace not found")
        ),
    )
    seen_user_ids: list[uuid.UUID | None] = []

    @role_acl_app.exception_handler(HTTPException)
    async def capture_http_exc(_request, exc: HTTPException):
        seen_user_ids.append(ctx_request_user_id.get())
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @role_acl_app.get("/workspaces/{workspace_id}/items")
    async def workspace_route(
        role: Role = RoleACL(
            allow_user=True,
            require_workspace="yes",
            workspace_id_in_path="auto",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    @role_acl_app.get("/service-only")
    async def service_only_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_service=True,
            allow_api_key=True,
            require_workspace="no",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    @role_acl_app.get("/service-only/{workspace_id}/items")
    async def service_only_workspace_route(
        role: Role = RoleACL(
            allow_user=False,
            allow_api_key=True,
            require_workspace="yes",
            workspace_id_in_path="auto",
        ),
    ) -> dict[str, str]:
        return {"role_type": role.type}

    client = TestClient(role_acl_app)
    ws_id_a = uuid.uuid4()
    ws_id_b = uuid.uuid4()
    ws_response = client.get(f"/workspaces/{ws_id_a}/items")
    invalid_ws_response = client.get("/workspaces/not-a-uuid/items")
    conflict_ws_response = client.get(
        f"/workspaces/{ws_id_a}/items?workspace_id={ws_id_b}"
    )
    svc_response = client.get("/service-only")
    svc_invalid_ws_response = client.get("/service-only/not-a-uuid/items")

    assert ws_response.status_code == 404
    assert invalid_ws_response.status_code == 422
    assert conflict_ws_response.status_code == 400
    assert svc_response.status_code == 403
    assert svc_invalid_ws_response.status_code == 422
    # allow_user=True routes attribute even early 422/400 workspace denials;
    # allow_user=False routes do not attribute an unrelated session cookie.
    assert seen_user_ids == [user.id, user.id, user.id, None, None]


@pytest.mark.anyio
async def test_authenticate_api_key_attributes_verified_service_account_before_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = generate_managed_api_key(prefix="tc_org_sk_")
    service_account_id = uuid.uuid4()
    record = SimpleNamespace(
        revoked_at=None,
        salt=generated.salt_b64,
        hashed=generated.hashed,
        service_account=SimpleNamespace(
            id=service_account_id,
            disabled_at="2026-01-01T00:00:00Z",
            organization_id=uuid.uuid4(),
        ),
    )
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.scalar_one_or_none.return_value = record
    session.execute.return_value = execute_result

    @asynccontextmanager
    async def fake_auth_session():
        yield session

    monkeypatch.setattr(
        credentials, "get_async_session_auth_context_manager", fake_auth_session
    )

    # Wrong secret must not attribute to the service account.
    token = ctx_request_service_account_id.set(None)
    try:
        wrong_key = f"tc_org_sk_{generated.key_id}_wrongsecretvalue"
        with pytest.raises(HTTPException) as bad_exc:
            await _authenticate_api_key(api_key=wrong_key, workspace_id=None)
        assert bad_exc.value.status_code == 401
        assert ctx_request_service_account_id.get() is None

        # Valid secret denied by disabled_at must attribute to service_account_id.
        with pytest.raises(HTTPException) as disabled_exc:
            await _authenticate_api_key(api_key=generated.raw, workspace_id=None)
        assert disabled_exc.value.status_code == 401
        assert ctx_request_service_account_id.get() == service_account_id
    finally:
        ctx_request_service_account_id.reset(token)
