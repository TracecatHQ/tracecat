"""Gateway-side client for the API's federated credential exchange."""

from __future__ import annotations

import uuid

import httpx
from pydantic import ValidationError

from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation.schemas import (
    FEDERATED_CREDENTIALS_PATH,
    FederatedCredentialsNotFoundDetail,
    FederatedCredentialsRequest,
    FederatedCredentialsResponse,
    FederatedExchangeErrorDetail,
    FederatedModelAccessErrorDetail,
    FederatedSettingsErrorDetail,
)
from tracecat.auth.types import Role
from tracecat.clients import AuthenticatedAPIClient
from tracecat.exceptions import AgentModelNotEnabledError

_TIMEOUT_SECONDS = 20.0


async def fetch_federated_credentials(
    *, role: Role, provider: str, catalog_id: uuid.UUID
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
                    provider=provider, catalog_id=catalog_id
                ).model_dump(mode="json"),
            )
    except httpx.HTTPError as exc:
        raise FederatedCredentialRouteError(
            f"Tracecat API unreachable ({type(exc).__name__})"
        ) from exc
    detail = _detail(response)
    try:
        match response.status_code:
            case httpx.codes.OK:
                return FederatedCredentialsResponse.model_validate_json(
                    response.content
                )
            case httpx.codes.BAD_GATEWAY:
                exchange = FederatedExchangeErrorDetail.model_validate(detail)
                raise ProviderTokenExchangeError(
                    exchange.provider, exchange.reason, retryable=exchange.retryable
                )
            case httpx.codes.BAD_REQUEST:
                settings = FederatedSettingsErrorDetail.model_validate(detail)
                raise ProviderFederationSettingsError(
                    settings.message, field=settings.field
                )
            case httpx.codes.FORBIDDEN:
                denied = FederatedModelAccessErrorDetail.model_validate(detail)
                raise AgentModelNotEnabledError(denied.message)
            case httpx.codes.NOT_FOUND:
                FederatedCredentialsNotFoundDetail.model_validate(detail)
                raise ProviderFederationSettingsError(
                    "Provider credentials are not configured.", field=""
                )
            case status_code:
                raise FederatedCredentialRouteError(
                    f"Tracecat API returned {status_code}"
                )
    except ValidationError as exc:
        raise FederatedCredentialRouteError(
            f"Tracecat API returned a malformed {response.status_code} response"
        ) from exc


def _detail(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None
