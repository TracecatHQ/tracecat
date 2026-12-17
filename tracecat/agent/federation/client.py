"""Gateway-side client for the API's federated credential exchange."""

from __future__ import annotations

import uuid
from collections.abc import Callable

import httpx
from pydantic import ValidationError

from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation.schemas import (
    FEDERATED_CREDENTIALS_PATH,
    FederatedCredentialsRequest,
    FederatedCredentialsResponse,
    FederatedErrorDetail,
    FederatedErrorKind,
)
from tracecat.auth.types import Role
from tracecat.clients import AuthenticatedAPIClient
from tracecat.exceptions import AgentModelNotEnabledError

_TIMEOUT_SECONDS = 20.0

_ERROR_MAP: dict[
    FederatedErrorKind, Callable[[FederatedErrorDetail, str], Exception]
] = {
    "model_not_enabled": lambda err, _: AgentModelNotEnabledError(err.message),
    "credentials_not_found": lambda _, __: ProviderFederationSettingsError(
        "Provider credentials are not configured.", field=""
    ),
    "invalid_settings": lambda err, _: ProviderFederationSettingsError(
        err.message, field=err.field
    ),
    "provider_exchange_failed": lambda err, provider: ProviderTokenExchangeError(
        err.provider or provider, err.message, retryable=err.retryable
    ),
    "signing_key_unavailable": lambda err, _: FederatedCredentialRouteError(
        err.message
    ),
}


async def fetch_federated_credentials(
    *,
    role: Role,
    provider: str,
    catalog_id: uuid.UUID | None,
    preset_id: uuid.UUID | None = None,
) -> FederatedCredentialsResponse:
    """Return exchanged token fields and lifetime to merge over stored credentials.

    Raises:
        ProviderFederationSettingsError: The stored settings are invalid.
        AgentModelNotEnabledError: The workspace cannot use this catalog row.
        ProviderTokenExchangeError: The provider refused or failed the exchange.
        FederatedCredentialRouteError: The Tracecat API hop itself failed.
    """
    try:
        async with AuthenticatedAPIClient(
            role=role, timeout=_TIMEOUT_SECONDS
        ) as client:
            response = await client.post(
                FEDERATED_CREDENTIALS_PATH,
                json=FederatedCredentialsRequest(
                    provider=provider, catalog_id=catalog_id, preset_id=preset_id
                ).model_dump(mode="json"),
            )
    except httpx.HTTPError as exc:
        raise FederatedCredentialRouteError(
            f"Tracecat API unreachable ({type(exc).__name__})"
        ) from exc
    try:
        if response.status_code == httpx.codes.OK:
            return FederatedCredentialsResponse.model_validate_json(response.content)
        error = FederatedErrorDetail.model_validate(_detail(response))
    except ValidationError as exc:
        raise FederatedCredentialRouteError(
            f"Tracecat API returned a malformed {response.status_code} response"
        ) from exc
    raise _ERROR_MAP[error.kind](error, provider)


def _detail(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None
