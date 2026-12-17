"""Unit tests for the gateway-side federated credential API client."""

from __future__ import annotations

import uuid
from collections.abc import Callable

import httpx
import orjson
import pytest

from tests.unit.federation.conftest import gateway_role
from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation import client as client_module
from tracecat.agent.federation.schemas import FEDERATED_CREDENTIALS_PATH
from tracecat.exceptions import AgentModelNotEnabledError


def _patch_api(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        client_module,
        "AuthenticatedAPIClient",
        lambda **_: httpx.AsyncClient(
            transport=httpx.MockTransport(record), base_url="http://api:8000"
        ),
    )
    return requests


@pytest.mark.anyio
async def test_gateway_client_returns_exchanged_fields_and_expires_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_id = uuid.uuid4()
    requests = _patch_api(
        monkeypatch,
        lambda _: httpx.Response(
            200,
            json={"credentials": {"OPENAI_API_KEY": "exchanged"}, "expires_in": 600},
        ),
    )

    exchanged = await client_module.fetch_federated_credentials(
        role=gateway_role(), provider="openai", catalog_id=catalog_id
    )

    assert exchanged.credentials == {"OPENAI_API_KEY": "exchanged"}
    assert exchanged.expires_in == 600
    [request] = requests
    assert request.url.path == FEDERATED_CREDENTIALS_PATH
    assert orjson.loads(request.content) == {
        "provider": "openai",
        "catalog_id": str(catalog_id),
        "preset_id": None,
    }


def _refuse(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "error", "retryable"),
    [
        (
            lambda _: httpx.Response(
                502,
                json={
                    "detail": {
                        "kind": "provider_exchange_failed",
                        "provider": "OpenAI",
                        "message": "rule mismatch",
                        "retryable": False,
                    }
                },
            ),
            ProviderTokenExchangeError,
            False,
        ),
        (
            lambda _: httpx.Response(
                400,
                json={
                    "detail": {
                        "kind": "invalid_settings",
                        "message": "bad",
                        "field": "OPENAI_API_KEY",
                    }
                },
            ),
            ProviderFederationSettingsError,
            None,
        ),
        (
            lambda _: httpx.Response(
                404,
                json={
                    "detail": {
                        "kind": "credentials_not_found",
                        "message": "No provider credentials",
                    }
                },
            ),
            ProviderFederationSettingsError,
            None,
        ),
        (
            lambda _: httpx.Response(
                403,
                json={"detail": {"kind": "model_not_enabled", "message": "off"}},
            ),
            AgentModelNotEnabledError,
            None,
        ),
        (
            lambda _: httpx.Response(
                503,
                json={
                    "detail": {
                        "kind": "signing_key_unavailable",
                        "message": "Failed to decrypt workload identity signing key.",
                    }
                },
            ),
            FederatedCredentialRouteError,
            None,
        ),
        # Untyped / malformed responses map to retryable route errors (e.g. rolling deploy 404).
        (
            lambda _: httpx.Response(404, json={"detail": "Not Found"}),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(403, json={"detail": "Not allowed"}),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(502, json={"detail": "Bad Gateway"}),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(200, json={"credentials": None}),
            FederatedCredentialRouteError,
            None,
        ),
        (_refuse, FederatedCredentialRouteError, None),
    ],
)
async def test_gateway_client_maps_unified_and_malformed_errors(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    error: type[Exception],
    retryable: bool | None,
) -> None:
    _patch_api(monkeypatch, handler)

    with pytest.raises(error) as exc_info:
        await client_module.fetch_federated_credentials(
            role=gateway_role(), provider="openai", catalog_id=uuid.uuid4()
        )
    if retryable is not None:
        assert isinstance(exc_info.value, ProviderTokenExchangeError)
        assert exc_info.value.retryable is retryable
