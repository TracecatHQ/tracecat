import asyncio

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import TypeAdapter
from tracecat_registry import RegistrySecret

from tracecat.auth.credentials import RoleACL
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.registry.actions.schemas import (
    RegistryActionRead,
    RegistryActionReadMinimal,
)
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.actions.types import IndexEntry
from tracecat.registry.constants import REGISTRY_ACTIONS_PATH

router = APIRouter(prefix=REGISTRY_ACTIONS_PATH, tags=["registry-actions"])

_MINIMAL_ACTIONS_ADAPTER = TypeAdapter(list[RegistryActionReadMinimal])


def _serialize_minimal_actions_json(
    index_entries: list[tuple[IndexEntry, str]],
) -> bytes:
    """Build minimal action read models and serialize them to JSON bytes."""
    models = [
        RegistryActionReadMinimal.from_index(entry, origin)
        for entry, origin in index_entries
    ]
    return _MINIMAL_ACTIONS_ADAPTER.dump_json(models)


@router.get("", response_model=list[RegistryActionReadMinimal])
@require_scope("org:registry:read")
async def list_registry_actions(
    *,
    role: Role = RoleACL(
        allow_user=True,
        allow_service=False,
        require_workspace="no",
    ),
    session: AsyncDBSession,
    include_locked: bool = Query(
        default=False,
        description="Include actions locked by missing entitlements",
    ),
) -> Response:
    """List all actions from registry index."""
    service = RegistryActionsService(session, role)
    index_entries = await service.list_actions_from_index(include_locked=include_locked)
    payload = await asyncio.to_thread(_serialize_minimal_actions_json, index_entries)
    return Response(content=payload, media_type="application/json")


@router.get(
    "/{action_name}",
    response_model=RegistryActionRead,
    response_model_exclude_unset=True,
)
@require_scope("org:registry:read")
async def get_registry_action(
    *,
    role: Role = RoleACL(
        allow_user=True,
        allow_service=False,
        require_workspace="no",
    ),
    session: AsyncDBSession,
    action_name: str,
) -> RegistryActionRead:
    """Get a specific registry action."""
    service = RegistryActionsService(session, role)
    result = await service.get_action_from_index(action_name)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Action {action_name} not found",
        )

    manifest_action = result.manifest.actions.get(action_name)
    if not manifest_action:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Action {action_name} not found in manifest",
        )

    # Aggregate secrets from template steps (if any)
    extra_secrets = RegistryActionsService.aggregate_secrets_from_manifest(
        result.manifest, action_name
    )
    # Remove direct secrets (already in manifest_action) to avoid duplicates
    # The from_index_and_manifest method will merge them properly
    if manifest_action.secrets:
        direct_secret_keys = {
            s.name if isinstance(s, RegistrySecret) else s.provider_id
            for s in manifest_action.secrets
        }
        extra_secrets = [
            s
            for s in extra_secrets
            if (s.name if isinstance(s, RegistrySecret) else s.provider_id)
            not in direct_secret_keys
        ]

    return RegistryActionRead.from_index_and_manifest(
        result.index_entry,
        manifest_action,
        result.origin,
        result.repository_id,
        extra_secrets=extra_secrets,
    )
