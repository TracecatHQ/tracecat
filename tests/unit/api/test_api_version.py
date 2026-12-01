"""HTTP coverage for GET /version build metadata and authentication."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import get_type_hints
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient

from tracecat import __version__ as APP_VERSION
from tracecat import config as tracecat_config
from tracecat.api.app import AppInfo, get_app_version
from tracecat.auth import credentials, ip_allowlist_enforcement
from tracecat.auth.dependencies import AuthenticatedOrgActorRole
from tracecat.auth.ip_allowlist import OrgIPAllowlist
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session
from tracecat.db.models import User


@pytest.fixture
def version_app(monkeypatch: pytest.MonkeyPatch) -> Generator[FastAPI, None, None]:
    """Minimal FastAPI app mounting GET /version with real RoleACL auth wired."""
    app = FastAPI()
    app.add_api_route("/version", get_app_version, methods=["GET"], tags=["info"])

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


def test_get_app_version_uses_authenticated_org_actor_role() -> None:
    role_annotation = get_type_hints(get_app_version, include_extras=True)["role"]
    assert role_annotation == AuthenticatedOrgActorRole


def test_info_schema_does_not_expose_version() -> None:
    assert "version" not in AppInfo.model_fields


@pytest.mark.parametrize(
    "build_version",
    [
        "1.2.3",
        "1.2.0-alpha.3",
        "1.0.0+20261201171319.6c5c6a0",
    ],
)
def test_version_returns_build_stamped_metadata_for_user_session(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    build_version: str,
) -> None:
    user = User(id=uuid.uuid4(), email="user@example.com", is_active=True)
    user_role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=user.id,
        organization_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    version_app.dependency_overrides[credentials.optional_current_active_user] = (
        lambda: user
    )
    monkeypatch.setattr(
        credentials, "_authenticate_user", AsyncMock(return_value=user_role)
    )
    monkeypatch.setattr(
        credentials, "compute_effective_scopes", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", build_version)
    monkeypatch.setattr(
        tracecat_config,
        "TRACECAT__BUILD_COMMIT",
        "6c5c6a00a1234567890abcdef1234567890abcde",
    )
    monkeypatch.setattr(
        tracecat_config,
        "TRACECAT__BUILD_TIME",
        "2026-12-01T12:34:56Z",
    )

    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "version": build_version,
        "commit": "6c5c6a00a1234567890abcdef1234567890abcde",
        "built_at": "2026-12-01T12:34:56Z",
    }


@pytest.mark.parametrize(
    ("raw_version", "raw_commit", "raw_time"),
    [
        (None, None, None),
        ("", "", ""),
        ("   ", "not-a-sha", "not-a-timestamp"),
        ("bad version", "12345", "2026-99-99"),
        ("bad\nversion", "zzzzzzz", "yesterday"),
    ],
)
def test_version_falls_back_to_package_version_when_build_args_missing_or_invalid(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    raw_version: str | None,
    raw_commit: str | None,
    raw_time: str | None,
) -> None:
    user = User(id=uuid.uuid4(), email="user@example.com", is_active=True)
    user_role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=user.id,
        organization_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    version_app.dependency_overrides[credentials.optional_current_active_user] = (
        lambda: user
    )
    monkeypatch.setattr(
        credentials, "_authenticate_user", AsyncMock(return_value=user_role)
    )
    monkeypatch.setattr(
        credentials, "compute_effective_scopes", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", raw_version)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", raw_commit)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", raw_time)

    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "version": APP_VERSION,
        "commit": None,
        "built_at": None,
    }


def test_version_accepts_org_service_account_api_key(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=None,
        bound_workspace_id=None,
        service_account_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    authenticate_api_key = AsyncMock(return_value=org_role)
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", "1.1.0")
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", "abcdef1")
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", "2026-12-01T00:00:00Z")

    response = TestClient(version_app).get(
        "/version",
        headers={"Authorization": "Bearer tc_org_sk_keyid123456_secret"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "version": "1.1.0",
        "commit": "abcdef1",
        "built_at": "2026-12-01T00:00:00Z",
    }
    authenticate_api_key.assert_awaited_once_with(
        api_key="tc_org_sk_keyid123456_secret",
        workspace_id=None,
    )


def test_version_accepts_workspace_service_account_api_key(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    ws_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    authenticate_api_key = AsyncMock(return_value=ws_role)
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", "1.1.0")
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", None)

    response = TestClient(version_app).get(
        "/version",
        headers={"Authorization": "Bearer tc_ws_sk_keyid123456_secret"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "version": "1.1.0",
        "commit": None,
        "built_at": None,
    }
    authenticate_api_key.assert_awaited_once_with(
        api_key="tc_ws_sk_keyid123456_secret",
        workspace_id=None,
    )


def test_version_rejects_missing_credentials_with_401(
    version_app: FastAPI,
) -> None:
    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json() == {"detail": "Unauthorized"}


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer not-a-tracecat-key"},
        {"Authorization": "Bearer tc_scim_sk_scimtoken"},
        {"x-tracecat-api-key": "tc_ws_sk_legacyheader"},
        {"x-tracecat-service-key": "internal-service-secret"},
    ],
)
def test_version_rejects_unrecognized_or_disallowed_credentials_with_401(
    version_app: FastAPI,
    headers: dict[str, str],
) -> None:
    response = TestClient(version_app).get("/version", headers=headers)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_version_rejects_malformed_managed_api_key_with_401(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        credentials, "_authenticate_api_key", AsyncMock(return_value=None)
    )

    response = TestClient(version_app).get(
        "/version",
        headers={"Authorization": "Bearer tc_ws_sk_malformed"},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_version_rejects_invalid_or_revoked_managed_api_key_with_401(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        credentials,
        "_authenticate_api_key",
        AsyncMock(side_effect=credentials.UNAUTHORIZED_EXCEPTION),
    )

    response = TestClient(version_app).get(
        "/version",
        headers={"Authorization": "Bearer tc_org_sk_unknownkey_badsecret"},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_version_enforces_org_ip_allowlist(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        service_account_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    monkeypatch.setattr(
        credentials, "_authenticate_api_key", AsyncMock(return_value=org_role)
    )
    monkeypatch.setattr(
        credentials,
        "enforce_org_ip_allowlist",
        AsyncMock(
            side_effect=HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="IP address not allowed",
            )
        ),
    )

    response = TestClient(version_app).get(
        "/version",
        headers={"Authorization": "Bearer tc_org_sk_keyid123456_secret"},
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
