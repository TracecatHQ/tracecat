"""Pure unit tests for the Zoom Server-to-Server OAuth provider."""

from typing import Any

import pytest

from tracecat.integrations.enums import OAuthGrantType
from tracecat.integrations.providers import PROVIDER_REGISTRY
from tracecat.integrations.providers.zoom import ZoomServerToServerOAuthProvider
from tracecat.integrations.schemas import ProviderKey

TOKEN_ENDPOINT = "https://zoom.us/oauth/token?account_id=synthetic-account"


def test_zoom_registers_only_client_credentials() -> None:
    """Zoom registers a single service grant under a consistent id."""
    registered = [key for key in PROVIDER_REGISTRY if key.id == "zoom"]
    assert registered == [
        ProviderKey(id="zoom", grant_type=OAuthGrantType.CLIENT_CREDENTIALS)
    ]
    cls = PROVIDER_REGISTRY[registered[0]]
    assert cls is ZoomServerToServerOAuthProvider
    assert cls.id == cls.metadata.id == "zoom"
    assert cls.scopes.default == []


@pytest.mark.anyio
async def test_zoom_requests_account_credentials_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zoom tokens use the account_credentials grant, not client_credentials."""
    provider = ZoomServerToServerOAuthProvider(
        client_id="client-id",
        client_secret="client-secret",
        authorization_endpoint=TOKEN_ENDPOINT,
        token_endpoint=TOKEN_ENDPOINT,
    )
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_fetch_token(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((url, kwargs))
        return {"access_token": "token", "token_type": "bearer", "expires_in": 3600}

    monkeypatch.setattr(provider.client, "fetch_token", fake_fetch_token)

    token = await provider.get_client_credentials_token()

    assert calls == [(TOKEN_ENDPOINT, {"grant_type": "account_credentials"})]
    assert token.access_token.get_secret_value() == "token"
    assert provider.client.token_endpoint_auth_method == "client_secret_basic"
