"""Exchange Tracecat-issued assertions for short-lived provider credentials."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx
from azure.core.exceptions import AzureError, HttpResponseError, ServiceRequestError
from azure.identity.aio import ClientAssertionCredential

from tracecat.agent.diagnostics import parse_bounded_error_body
from tracecat.agent.exceptions import ProviderTokenExchangeError
from tracecat.agent.federation.credentials import validate_federation_settings
from tracecat.agent.federation.issuer import mint_assertion
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
OPENAI_AUDIENCE = "https://api.openai.com/v1"
ANTHROPIC_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
ANTHROPIC_AUDIENCE = "https://api.anthropic.com"
AZURE_AUDIENCE = "api://AzureADTokenExchange"
_AZURE_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_EXCHANGE_TIMEOUT_SECONDS = 10.0

type _Exchange = Callable[[dict[str, str], str], Awaitable[dict[str, str]]]


async def exchange_openai(
    credentials: dict[str, str], assertion: str
) -> dict[str, str]:
    """Exchange an assertion for an OpenAI access token (RFC 8693)."""
    token = await _post_exchange(
        provider="OpenAI",
        url=OPENAI_TOKEN_URL,
        payload={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": assertion,
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "identity_provider_id": credentials["OPENAI_IDENTITY_PROVIDER_ID"],
            "service_account_id": credentials["OPENAI_SERVICE_ACCOUNT_ID"],
        },
    )
    return {"OPENAI_API_KEY": token}


async def exchange_anthropic(
    credentials: dict[str, str], assertion: str
) -> dict[str, str]:
    """Exchange an assertion for an Anthropic access token (RFC 7523)."""
    payload = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
        "federation_rule_id": credentials["ANTHROPIC_FEDERATION_RULE_ID"],
        "organization_id": credentials["ANTHROPIC_ORGANIZATION_ID"],
        "service_account_id": credentials["ANTHROPIC_SERVICE_ACCOUNT_ID"],
    }
    if workspace_id := credentials.get("ANTHROPIC_WORKSPACE_ID"):
        payload["workspace_id"] = workspace_id
    token = await _post_exchange(
        provider="Anthropic", url=ANTHROPIC_TOKEN_URL, payload=payload
    )
    return {"ANTHROPIC_API_KEY": token}


async def exchange_azure(credentials: dict[str, str], assertion: str) -> dict[str, str]:
    """Exchange an assertion for an Entra token via a federated app credential."""
    try:
        async with (
            asyncio.timeout(_EXCHANGE_TIMEOUT_SECONDS),
            ClientAssertionCredential(
                tenant_id=credentials["AZURE_TENANT_ID"],
                client_id=credentials["AZURE_CLIENT_ID"],
                func=lambda: assertion,
            ) as credential,
        ):
            token = await credential.get_token(_AZURE_COGNITIVE_SCOPE)
    except TimeoutError as exc:
        raise ProviderTokenExchangeError(
            "Azure", "Entra token request timed out", retryable=True
        ) from exc
    except AzureError as exc:
        status = exc.status_code if isinstance(exc, HttpResponseError) else None
        raise ProviderTokenExchangeError(
            "Azure",
            f"Entra token request failed ({type(exc).__name__})",
            retryable=isinstance(exc, ServiceRequestError)
            or (status is not None and (status == 429 or status >= 500)),
        ) from exc
    return {"AZURE_AD_TOKEN": token.token}


_EXCHANGES: dict[str, tuple[str, _Exchange]] = {
    "openai": (OPENAI_AUDIENCE, exchange_openai),
    "anthropic": (ANTHROPIC_AUDIENCE, exchange_anthropic),
    "azure_openai": (AZURE_AUDIENCE, exchange_azure),
    "azure_ai": (AZURE_AUDIENCE, exchange_azure),
}


def get_federation_audience(provider: str) -> str:
    """Return the ``aud`` a federating provider's trust rule expects."""
    return _EXCHANGES[provider][0]


async def resolve_federated_credentials(
    provider: str,
    credentials: dict[str, str],
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
) -> dict[str, str]:
    """Return the exchanged token fields to merge over the org credentials.

    Raises:
        ProviderFederationSettingsError: Settings are missing, incomplete, or conflicting.
        ProviderTokenExchangeError: The provider refused the exchange.
    """
    validate_federation_settings(provider, credentials)
    audience, exchange = _EXCHANGES[provider]
    assertion = mint_assertion(
        organization_id=organization_id,
        workspace_id=workspace_id,
        audience=audience,
    )
    return await exchange(credentials, assertion)


async def _post_exchange(*, provider: str, url: str, payload: dict[str, str]) -> str:
    try:
        async with create_outbound_http_client(
            origin_url=url, timeout=_EXCHANGE_TIMEOUT_SECONDS
        ) as client:
            response = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise ProviderTokenExchangeError(
            provider,
            f"token endpoint unreachable ({type(exc).__name__})",
            retryable=True,
        ) from exc
    except DisallowedUrlError as exc:
        raise ProviderTokenExchangeError(
            provider, "token endpoint blocked by egress policy", retryable=False
        ) from exc
    body = parse_bounded_error_body(response.content)
    if response.status_code != 200:
        status = response.status_code
        raise ProviderTokenExchangeError(
            provider,
            f"token endpoint returned {status}: {_error_summary(body)}",
            retryable=status == 429 or status >= 500,
        )
    match body:
        case {"access_token": str(token)} if token:
            return token
        case _:
            raise ProviderTokenExchangeError(
                provider, "token endpoint response has no access_token", retryable=False
            )


def _error_summary(body: object | None) -> str:
    """Return the OAuth error code and description, never the raw body."""
    match body:
        case {"error": str(code), "error_description": str(description)}:
            summary = f"{code}: {description}"
        case {"error": str(code)}:
            summary = code
        case {"error": {"type": str(code), "message": str(message)}}:
            summary = f"{code}: {message}"
        case _:
            summary = "no error details"
    return summary[:300]
