"""Provider token-exchange transport calls for workload identity federation."""

from __future__ import annotations

import asyncio
import math
import time

import httpx

from tracecat.agent.diagnostics import parse_bounded_error_body
from tracecat.agent.exceptions import ProviderTokenExchangeError
from tracecat.agent.federation.types import (
    AnthropicFederation,
    AzureFederation,
    ExchangedToken,
    OpenAIFederation,
    OpenRouterFederation,
)
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
OPENAI_AUDIENCE = "https://api.openai.com/v1"
ANTHROPIC_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
ANTHROPIC_AUDIENCE = "https://api.anthropic.com"
OPENROUTER_TOKEN_URL = "https://openrouter.ai/api/v1/oauth/token"
OPENROUTER_AUDIENCE = "https://openrouter.ai"
AZURE_AUDIENCE = "api://AzureADTokenExchange"
_AZURE_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_EXCHANGE_TIMEOUT_SECONDS = 10.0


async def exchange_openai(settings: OpenAIFederation, assertion: str) -> ExchangedToken:
    """Exchange an assertion for an OpenAI access token (RFC 8693)."""
    return await _post_exchange(
        provider="OpenAI",
        url=OPENAI_TOKEN_URL,
        payload={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": assertion,
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "identity_provider_id": settings.identity_provider_id,
            "service_account_id": settings.service_account_id,
        },
    )


async def exchange_anthropic(
    settings: AnthropicFederation, assertion: str
) -> ExchangedToken:
    """Exchange an assertion for an Anthropic access token (RFC 7523)."""
    payload = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
        "federation_rule_id": settings.federation_rule_id,
        "organization_id": settings.organization_id,
        "service_account_id": settings.service_account_id,
    }
    if settings.workspace_id:
        payload["workspace_id"] = settings.workspace_id
    return await _post_exchange(
        provider="Anthropic", url=ANTHROPIC_TOKEN_URL, payload=payload
    )


async def exchange_openrouter(
    settings: OpenRouterFederation, assertion: str
) -> ExchangedToken:
    """Exchange an assertion for an OpenRouter inference token (RFC 8693)."""
    return await _post_exchange(
        provider="OpenRouter",
        url=OPENROUTER_TOKEN_URL,
        payload={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": assertion,
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "federation_policy_id": settings.federation_policy_id,
            # A policy acting as a management key fails here, not on inference.
            "scope": "inference",
        },
        form_encoded=True,
    )


async def exchange_azure(settings: AzureFederation, assertion: str) -> ExchangedToken:
    """Exchange an assertion for an Entra token via a federated app credential."""
    # Lazy: keeps azure.identity.aio (~59 MiB) out of workers that never use Azure federation.
    from azure.core.exceptions import (
        AzureError,
        HttpResponseError,
        ServiceRequestError,
    )
    from azure.identity.aio import ClientAssertionCredential

    try:
        async with (
            asyncio.timeout(_EXCHANGE_TIMEOUT_SECONDS),
            ClientAssertionCredential(
                tenant_id=settings.tenant_id,
                client_id=settings.client_id,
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
    expires_in = max(0, int(token.expires_on - time.time()))
    return ExchangedToken(token=token.token, expires_in=expires_in)


def _parse_expires_in(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float) and math.isfinite(raw) and raw >= 0:
        return int(raw)
    return None


async def _post_exchange(
    *, provider: str, url: str, payload: dict[str, str], form_encoded: bool = False
) -> ExchangedToken:
    try:
        async with create_outbound_http_client(
            origin_url=url, timeout=_EXCHANGE_TIMEOUT_SECONDS
        ) as client:
            response = await (
                client.post(url, data=payload)
                if form_encoded
                else client.post(url, json=payload)
            )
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
            return ExchangedToken(
                token=token, expires_in=_parse_expires_in(body.get("expires_in"))
            )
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
