"""Unit tests for the internal federated credential exchange route."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import orjson
import pytest
from fastapi import HTTPException, Request

from tests.unit.federation.conftest import (
    OPENAI_FEDERATED,
    ORG_ID,
    WORKSPACE_ID,
    decode_assertion,
    gateway_role,
)
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation import internal_router, keys
from tracecat.agent.federation.schemas import (
    FEDERATED_CREDENTIALS_PATH,
    FederatedCredentialsRequest,
    FederatedErrorDetail,
)
from tracecat.auth.types import Role
from tracecat.exceptions import AgentModelNotEnabledError, TracecatValidationError

pytestmark = pytest.mark.usefixtures("db")


def _internal_request(
    raw_path: bytes = FEDERATED_CREDENTIALS_PATH.encode(),
) -> Request:
    return Request({"type": "http", "method": "POST", "raw_path": raw_path})


def _patch_catalog(
    monkeypatch: pytest.MonkeyPatch,
    *,
    credentials: dict[str, str] | None = None,
    error: Exception | None = None,
    seen_providers: list[str | None] | None = None,
) -> None:
    class _CatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str] | None:
            if seen_providers is not None:
                seen_providers.append(expected_provider)
            if error is not None:
                raise error
            return dict(credentials) if credentials is not None else None

    @asynccontextmanager
    async def with_session(**_: object) -> AsyncIterator[_CatalogService]:
        yield _CatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", with_session
    )


@pytest.mark.anyio
async def test_internal_exchange_rejects_encoded_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog(monkeypatch, credentials=OPENAI_FEDERATED)

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(b"/api/%69nternal/llm-federation/credentials"),
            gateway_role(),
            FederatedCredentialsRequest(provider="openai", catalog_id=uuid.uuid4()),
        )
    assert exc_info.value.status_code == 404


@pytest.mark.anyio
async def test_internal_exchange_returns_token_fields_and_expires_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog(monkeypatch, credentials=OPENAI_FEDERATED)
    seen_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(orjson.loads(request.content))
        return httpx.Response(
            200, json={"access_token": "exchanged", "expires_in": 600}
        )

    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )

    response = await internal_router.exchange_federated_credentials(
        _internal_request(),
        gateway_role(),
        FederatedCredentialsRequest(provider="openai", catalog_id=uuid.uuid4()),
    )

    assert response.credentials == {"OPENAI_API_KEY": "exchanged"}
    assert response.expires_in == 600
    claims = await decode_assertion(
        seen_payloads[0]["subject_token"], exchange_module.OPENAI_AUDIENCE
    )
    assert claims["workspace_id"] == str(WORKSPACE_ID)
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("role", "credentials", "error", "status_code", "expected_kind"),
    [
        (gateway_role("tracecat-executor"), OPENAI_FEDERATED, None, 403, None),
        (gateway_role(), {"OPENAI_API_KEY": "sk-1"}, None, 400, "invalid_settings"),
        (
            gateway_role(),
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
            None,
            400,
            "invalid_settings",
        ),
        (gateway_role(), None, None, 404, "credentials_not_found"),
        (
            gateway_role(),
            None,
            AgentModelNotEnabledError("Catalog row is not enabled"),
            403,
            "model_not_enabled",
        ),
        (
            gateway_role(),
            None,
            TracecatValidationError("Catalog row is for azure_openai, not azure_ai"),
            400,
            "invalid_settings",
        ),
    ],
)
async def test_internal_exchange_maps_unified_error_details(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    credentials: dict[str, str] | None,
    error: Exception | None,
    status_code: int,
    expected_kind: str | None,
) -> None:
    seen_providers: list[str | None] = []
    _patch_catalog(
        monkeypatch,
        credentials=credentials,
        error=error,
        seen_providers=seen_providers,
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            role,
            FederatedCredentialsRequest(provider="openai", catalog_id=uuid.uuid4()),
        )
    assert exc_info.value.status_code == status_code
    if expected_kind is not None:
        detail = FederatedErrorDetail.model_validate(exc_info.value.detail)
        assert detail.kind == expected_kind
        assert seen_providers == ["openai"]


@pytest.mark.anyio
async def test_internal_exchange_reports_provider_failure_in_unified_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog(monkeypatch, credentials=OPENAI_FEDERATED)
    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    401, json={"error": "invalid_grant", "error_description": "bad"}
                )
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            gateway_role(),
            FederatedCredentialsRequest(provider="openai", catalog_id=uuid.uuid4()),
        )
    assert exc_info.value.status_code == 502
    detail = FederatedErrorDetail.model_validate(exc_info.value.detail)
    assert detail.kind == "provider_exchange_failed"
    assert detail.provider == "OpenAI"
    assert detail.retryable is False


@pytest.mark.anyio
async def test_internal_exchange_maps_signing_key_failure_to_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog(monkeypatch, credentials=OPENAI_FEDERATED)

    async def _broken_key() -> object:
        raise FederationSigningKeyError("corrupt key")

    monkeypatch.setattr(keys, "get_active_signing_key", _broken_key)
    monkeypatch.setattr(
        "tracecat.agent.federation.issuer.get_active_signing_key", _broken_key
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            gateway_role(),
            FederatedCredentialsRequest(provider="openai", catalog_id=uuid.uuid4()),
        )
    assert exc_info.value.status_code == 503
    detail = FederatedErrorDetail.model_validate(exc_info.value.detail)
    assert detail.kind == "signing_key_unavailable"
    assert "corrupt key" in detail.message
