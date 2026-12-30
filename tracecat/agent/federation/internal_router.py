"""Internal route the LLM gateway calls to exchange federated credentials."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from tracecat.agent.exceptions import (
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
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.agent.service import AgentManagementService
from tracecat.auth.dependencies import ServiceRole
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    TracecatAuthorizationError,
    TracecatValidationError,
)

router = APIRouter(tags=["internal-workload-identity"], include_in_schema=False)


def _error_response(exc: Exception) -> tuple[int, dict[str, object] | str] | None:
    """Map a typed federation exception to its HTTP status and response detail."""
    match exc:
        case AgentModelNotEnabledError():
            return status.HTTP_403_FORBIDDEN, FederatedErrorDetail(
                kind="model_not_enabled", message=str(exc)
            ).model_dump()
        case AgentProviderCredentialsNotFoundError():
            return status.HTTP_404_NOT_FOUND, FederatedErrorDetail(
                kind="credentials_not_found", message=str(exc)
            ).model_dump()
        case TracecatAuthorizationError():
            return status.HTTP_403_FORBIDDEN, str(exc)
        case ProviderFederationSettingsError():
            return status.HTTP_400_BAD_REQUEST, FederatedErrorDetail(
                kind="invalid_settings", message=str(exc), field=exc.field
            ).model_dump()
        case TracecatValidationError():
            return status.HTTP_400_BAD_REQUEST, FederatedErrorDetail(
                kind="invalid_settings", message=str(exc)
            ).model_dump()
        case ProviderTokenExchangeError():
            return status.HTTP_502_BAD_GATEWAY, FederatedErrorDetail(
                kind="provider_exchange_failed",
                message=exc.reason,
                provider=exc.provider,
                retryable=exc.retryable,
            ).model_dump()
        case _:
            return None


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
            resolved = await resolution.resolve_provider_credentials(
                service.session,
                role=role,
                provider=params.provider,
                preset_id=params.preset_id,
                catalog_id=params.catalog_id,
                checks=CredentialChecks(),
            )
        if resolved.provider != params.provider:
            raise TracecatValidationError(
                f"The run's credentials are for {resolved.provider}, not {params.provider}."
            )
        return await require_federated_provider(params.provider).resolve(
            params.provider,
            resolved.values,
            organization_id=role.organization_id,
        )
    except Exception as exc:
        if (mapped := _error_response(exc)) is None:
            raise
        code, detail = mapped
        raise HTTPException(code, detail) from exc
