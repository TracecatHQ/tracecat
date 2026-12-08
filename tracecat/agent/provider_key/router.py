"""Routes for named LLM provider keys and their bindings."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from tracecat.agent.exceptions import ProviderKeyCheckError
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyBindingRead,
    AgentProviderKeyCreate,
    AgentProviderKeyRead,
    AgentProviderKeyUpdate,
    AgentProviderKeyWorkspaceFallbackRead,
    AgentProviderKeyWorkspaceFallbackUpdate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import OrgUserRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatException,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import Page, PageParams

router = APIRouter(
    prefix="/organization",
    tags=["agent-provider-keys"],
    generate_unique_id_function=route_name_unique_id,
)

PageQuery = Annotated[PageParams, Depends()]


def _http_error(error: TracecatException) -> HTTPException:
    match error:
        case TracecatNotFoundError():
            return HTTPException(status.HTTP_404_NOT_FOUND, detail=str(error))
        case TracecatConflictError():
            return HTTPException(status.HTTP_409_CONFLICT, detail=str(error))
        case ProviderKeyCheckError():
            return HTTPException(status.HTTP_400_BAD_REQUEST, detail=error.detail)
        case _:
            return HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(error))


_DOMAIN_ERRORS = (
    TracecatNotFoundError,
    TracecatConflictError,
    TracecatValidationError,
)


@router.get("/agent-provider-keys")
@require_scope("agent:read")
async def list_agent_provider_keys(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    page: PageQuery,
    provider: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[AgentProviderKeyRead]:
    """List the organization's provider keys. Values are never returned."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.list_keys(page, provider=provider)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.post("/agent-provider-keys", status_code=status.HTTP_201_CREATED)
@require_scope("agent:update")
async def create_agent_provider_key(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentProviderKeyCreate,
) -> AgentProviderKeyRead:
    """Create a named provider key."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.create_key(params)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.patch("/agent-provider-keys/{key_id}")
@require_scope("agent:update")
async def update_agent_provider_key(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    key_id: UUID,
    params: AgentProviderKeyUpdate,
) -> AgentProviderKeyRead:
    """Rename a provider key or replace its values in place."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.update_key(key_id, params)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.delete("/agent-provider-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:update")
async def delete_agent_provider_key(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    key_id: UUID,
) -> None:
    """Delete a provider key and its bindings."""
    service = AgentProviderKeyService(session, role=role)
    try:
        await service.delete_key(key_id)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.get("/agent-provider-key-bindings")
@require_scope("agent:read")
async def list_agent_provider_key_bindings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    page: PageQuery,
    key_id: UUID | None = None,
    preset_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> Page[AgentProviderKeyBindingRead]:
    """List provider key bindings, optionally for one key, preset or workspace."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.list_bindings(
            page, key_id=key_id, preset_id=preset_id, workspace_id=workspace_id
        )
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.post("/agent-provider-key-bindings", status_code=status.HTTP_201_CREATED)
@require_scope("agent:update")
async def create_agent_provider_key_binding(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentProviderKeyBindingCreate,
) -> AgentProviderKeyBindingRead:
    """Bind a provider key to a workspace, or to one agent preset in it."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.create_binding(params)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.delete(
    "/agent-provider-key-bindings/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("agent:update")
async def delete_agent_provider_key_binding(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    binding_id: UUID,
) -> None:
    """Unbind a provider key from its workspace or agent preset."""
    service = AgentProviderKeyService(session, role=role)
    try:
        await service.delete_binding(binding_id)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.get("/agent-provider-key-workspace-fallbacks/{workspace_id}")
@require_scope("agent:read")
async def get_agent_provider_key_workspace_fallback(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    workspace_id: UUID,
) -> AgentProviderKeyWorkspaceFallbackRead:
    """Read whether a workspace may use the organization's default provider credentials."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.get_workspace_fallback(workspace_id)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e


@router.put("/agent-provider-key-workspace-fallbacks/{workspace_id}")
@require_scope("agent:update")
async def set_agent_provider_key_workspace_fallback(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    workspace_id: UUID,
    params: AgentProviderKeyWorkspaceFallbackUpdate,
) -> AgentProviderKeyWorkspaceFallbackRead:
    """Set whether a workspace may use the organization's default provider credentials."""
    service = AgentProviderKeyService(session, role=role)
    try:
        return await service.set_workspace_fallback(workspace_id, params)
    except _DOMAIN_ERRORS as e:
        raise _http_error(e) from e
