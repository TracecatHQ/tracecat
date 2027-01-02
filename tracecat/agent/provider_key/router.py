"""Routes for named LLM provider keys and their bindings."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from tracecat.agent.exceptions import ProviderKeyCheckError
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyBindingRead,
    AgentProviderKeyBindingUpdate,
    AgentProviderKeyCreate,
    AgentProviderKeyRead,
    AgentProviderKeyUpdate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import OrgUserRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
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


@contextmanager
def _http_errors() -> Iterator[None]:
    """Map the service's domain errors to HTTP errors."""
    try:
        yield
    except TracecatNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ProviderKeyCheckError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=e.detail) from e
    except TracecatValidationError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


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
    with _http_errors():
        return await service.list_keys(page, provider=provider)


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
    with _http_errors():
        key = await service.create_key(params)
        await session.commit()
    return key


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
    with _http_errors():
        key = await service.update_key(key_id, params)
        await session.commit()
    return key


@router.delete("/agent-provider-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:update")
async def delete_agent_provider_key(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    key_id: UUID,
) -> None:
    """Delete a provider key; its bindings stay and block the default credentials."""
    service = AgentProviderKeyService(session, role=role)
    with _http_errors():
        await service.delete_key(key_id)
        await session.commit()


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
    with _http_errors():
        return await service.list_bindings(
            page, key_id=key_id, preset_id=preset_id, workspace_id=workspace_id
        )


@router.post("/agent-provider-key-bindings", status_code=status.HTTP_201_CREATED)
@require_scope("agent:update")
async def create_agent_provider_key_binding(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentProviderKeyBindingCreate,
) -> AgentProviderKeyBindingRead:
    """Bind a provider key to a workspace, or to one agent preset in it.

    Without a key, block the organization's default credentials for the provider there.
    """
    service = AgentProviderKeyService(session, role=role)
    with _http_errors():
        binding = await service.create_binding(params)
        await session.commit()
    return binding


@router.put("/agent-provider-key-bindings/{binding_id}")
@require_scope("agent:update")
async def replace_agent_provider_key_binding_key(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    binding_id: UUID,
    params: AgentProviderKeyBindingUpdate,
) -> AgentProviderKeyBindingRead:
    """Replace the key a workspace or agent preset uses for the binding's provider.

    A null key blocks the organization's default credentials there instead.
    """
    service = AgentProviderKeyService(session, role=role)
    with _http_errors():
        binding = await service.replace_binding_key(binding_id, params)
        await session.commit()
    return binding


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
    with _http_errors():
        await service.delete_binding(binding_id)
        await session.commit()
