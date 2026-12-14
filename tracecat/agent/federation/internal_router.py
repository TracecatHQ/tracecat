"""Internal route the LLM gateway calls to exchange federated credentials.

When ``TRACECAT__LLM_FEDERATION_KEYRING`` is set, only the API can decrypt or
authenticate federation signing keys; the gateway delegates exchanges here via
``TRACECAT__SERVICE_KEY``. While live, a compromised gateway can still trigger
online exchanges with ``TRACECAT__SERVICE_KEY`` and delete, corrupt, or replay
previously saved key rows via its shared ``app`` database login.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from tracecat.agent.exceptions import (
    FederationSigningKeyError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation.credentials import require_federated_provider
from tracecat.agent.federation.schemas import (
    FEDERATED_CREDENTIALS_PATH,
    FederatedCredentialsRequest,
    FederatedCredentialsResponse,
    FederatedErrorDetail,
)
from tracecat.agent.service import AgentManagementService
from tracecat.auth.dependencies import ServiceRole
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    TracecatAuthorizationError,
    TracecatValidationError,
)

router = APIRouter(tags=["internal-llm-federation"], include_in_schema=False)


def _error_response(exc: Exception) -> tuple[int, FederatedErrorDetail]:
    """Map a typed federation exception to its HTTP status and unified detail."""
    match exc:
        case AgentModelNotEnabledError():
            return status.HTTP_403_FORBIDDEN, FederatedErrorDetail(
                kind="model_not_enabled", message=str(exc)
            )
        case ProviderFederationSettingsError():
            return status.HTTP_400_BAD_REQUEST, FederatedErrorDetail(
                kind="invalid_settings", message=str(exc), field=exc.field
            )
        case TracecatValidationError():
            return status.HTTP_400_BAD_REQUEST, FederatedErrorDetail(
                kind="invalid_settings", message=str(exc)
            )
        case ProviderTokenExchangeError():
            return status.HTTP_502_BAD_GATEWAY, FederatedErrorDetail(
                kind="provider_exchange_failed",
                message=exc.reason,
                provider=exc.provider,
                retryable=exc.retryable,
            )
        case FederationSigningKeyError():
            return status.HTTP_503_SERVICE_UNAVAILABLE, FederatedErrorDetail(
                kind="signing_key_unavailable", message=str(exc)
            )
        case _:
            raise exc


@router.post(FEDERATED_CREDENTIALS_PATH)
async def exchange_federated_credentials(
    request: Request, role: ServiceRole, params: FederatedCredentialsRequest
) -> FederatedCredentialsResponse:
    """Exchange a catalog row's org credentials for a short-lived provider token."""
    # Ingress blocks the literal path; an encoded path would slip past it.
    if b"%" in request.scope.get("raw_path", b""):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    if (
        role.service_id != "tracecat-llm-gateway"
        or role.workspace_id is None
        or role.organization_id is None
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    try:
        async with AgentManagementService.with_session(role=role) as service:
            credentials = await service.get_catalog_credentials(
                params.catalog_id, expected_provider=params.provider
            )
        if credentials is None:
            detail = FederatedErrorDetail(
                kind="credentials_not_found", message="No provider credentials"
            )
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail.model_dump())
        return await require_federated_provider(params.provider).resolve(
            params.provider,
            credentials,
            organization_id=role.organization_id,
            workspace_id=role.workspace_id,
        )
    except (
        AgentModelNotEnabledError,
        ProviderFederationSettingsError,
        TracecatValidationError,
        ProviderTokenExchangeError,
        FederationSigningKeyError,
    ) as exc:
        code, detail = _error_response(exc)
        raise HTTPException(code, detail.model_dump()) from exc
    except TracecatAuthorizationError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
