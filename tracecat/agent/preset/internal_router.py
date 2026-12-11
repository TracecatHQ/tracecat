"""Internal router for agent preset operations (SDK/UDF use)."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, status
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.types import read_enable_thinking_as_reasoning_effort
from tracecat.agent.preset.schemas import (
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetReadMinimal,
    AgentPresetSkillBindingBase,
    AgentPresetUpdate,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.service import AgentManagementService
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.agent.types import OutputType
from tracecat.auth.dependencies import ExecutorWorkspaceRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)

router = APIRouter(
    prefix="/internal/agent/presets",
    tags=["internal-agent-presets"],
    include_in_schema=False,
)

PresetName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]
PresetSlug = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]
PresetModelField = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]


class PresetCreateRequest(BaseModel):
    """Request body for creating an agent preset."""

    name: PresetName
    inherit_default_model: bool = Field(
        default=False,
        description="Resolve the workspace/organization default model at run time.",
    )
    model_name: PresetModelField | None = Field(
        default=None,
        description=(
            "Deprecated legacy model name field retained for backward "
            "compatibility. Prefer catalog_id, which is the canonical model selector."
        ),
    )
    model_provider: PresetModelField | None = Field(
        default=None,
        description=(
            "Deprecated legacy model provider field retained for backward "
            "compatibility. Prefer catalog_id, which is the canonical model selector."
        ),
    )
    catalog_id: uuid.UUID | None = Field(
        default=None,
        description="Canonical model catalog row ID backing this preset.",
    )
    slug: PresetSlug | None = None
    description: str | None = Field(default=None, max_length=1000)
    instructions: str | None = Field(default=None)
    base_url: str | None = Field(default=None, max_length=500)
    output_type: OutputType | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    mcp_integrations: list[str] | None = Field(default=None)
    agents: AgentSubagentsConfig | None = Field(default=None)
    retries: int | None = Field(default=None, ge=0)
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_internet_access: bool = Field(default=False)
    skills: list[AgentPresetSkillBindingBase] | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: object) -> object:
        """Accept the deprecated ``enable_thinking`` flag from older registry callers."""
        return read_enable_thinking_as_reasoning_effort(data)


class PresetUpdateRequest(BaseModel):
    """Request body for updating an agent preset."""

    name: PresetName | None = None
    slug: PresetSlug | None = None
    description: str | None = Field(default=None, max_length=1000)
    instructions: str | None = Field(default=None)
    inherit_default_model: bool | None = Field(
        default=None,
        description="Resolve the workspace/organization default model at run time.",
    )
    model_name: PresetModelField | None = Field(
        default=None,
        description=(
            "Deprecated legacy model name field retained for backward "
            "compatibility. Prefer catalog_id, which is the canonical model selector."
        ),
    )
    model_provider: PresetModelField | None = Field(
        default=None,
        description=(
            "Deprecated legacy model provider field retained for backward "
            "compatibility. Prefer catalog_id, which is the canonical model selector."
        ),
    )
    catalog_id: uuid.UUID | None = Field(
        default=None,
        description="Canonical model catalog row ID backing this preset.",
    )
    base_url: str | None = Field(default=None, max_length=500)
    output_type: OutputType | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    mcp_integrations: list[str] | None = Field(default=None)
    agents: AgentSubagentsConfig | None = Field(default=None)
    retries: int | None = Field(default=None, ge=0)
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_thinking: bool | None = Field(
        default=None,
        description="Deprecated: forwarded so AgentPresetUpdate applies its rules.",
    )
    enable_internet_access: bool | None = Field(default=None)
    skills: list[AgentPresetSkillBindingBase] | None = Field(default=None)


async def _create_payload_with_default_model(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    params: PresetCreateRequest,
) -> dict[str, Any]:
    """Fill omitted legacy model fields from the canonical default catalog model."""
    payload = params.model_dump(exclude_unset=True)
    for defaulted_field in ("agents", "retries", "catalog_id"):
        if payload.get(defaulted_field) is None:
            payload.pop(defaulted_field, None)
    if payload.get("inherit_default_model"):
        return payload
    has_model_name = bool(payload.get("model_name"))
    has_model_provider = bool(payload.get("model_provider"))
    if has_model_name != has_model_provider:
        raise TracecatValidationError(
            "model_name and model_provider must be provided together"
        )
    if catalog_id := payload.get("catalog_id"):
        service = AgentPresetService(session, role=role)
        catalog_entry = await service._get_enabled_catalog_entry(catalog_id)
        payload.setdefault("model_name", catalog_entry.model_name)
        payload.setdefault("model_provider", catalog_entry.model_provider)
        return payload
    if has_model_name and has_model_provider:
        return payload

    default_model = await AgentManagementService(
        session,
        role=role,
    ).get_default_model_selection()
    if default_model is None:
        raise TracecatNotFoundError("No default model set")
    if not payload.get("model_name"):
        payload["model_name"] = default_model.model_name
    if not payload.get("model_provider"):
        payload["model_provider"] = default_model.model_provider
    # AgentPresetCreate still requires the legacy model fields. catalog_id is
    # canonical for new callers; model_name/provider are backfilled for compat.
    payload.setdefault("catalog_id", default_model.catalog_id)
    return payload


@router.get("", response_model=list[AgentPresetReadMinimal])
@require_scope("agent:read")
async def list_presets(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
) -> list[AgentPresetReadMinimal]:
    """List all agent presets for the workspace."""
    service = AgentPresetService(session, role=role)
    presets = await service.list_presets()
    return await service.build_preset_list_reads(presets)


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("agent:create")
async def create_preset(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    params: PresetCreateRequest,
) -> AgentPresetRead:
    """Create a new agent preset."""
    service = AgentPresetService(session, role=role)
    try:
        payload = await _create_payload_with_default_model(
            role=role,
            session=session,
            params=params,
        )
        preset = await service.create_preset(AgentPresetCreate(**payload))
        return await service.build_preset_read(preset)
    except (TracecatValidationError, ValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.get("/by-slug/{slug}")
@require_scope("agent:read")
async def get_preset_by_slug(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    slug: str,
) -> AgentPresetRead:
    """Get an agent preset by slug."""
    service = AgentPresetService(session, role=role)
    preset = await service.get_preset_by_slug(slug)
    if not preset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset with slug '{slug}' not found",
        )
    return await service.build_preset_read(preset)


@router.patch("/by-slug/{slug}")
@require_scope("agent:update")
async def update_preset_by_slug(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    slug: str,
    params: PresetUpdateRequest,
) -> AgentPresetRead:
    """Update an agent preset by slug."""
    service = AgentPresetService(session, role=role)
    preset = await service.get_preset_by_slug(slug)
    if not preset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset with slug '{slug}' not found",
        )
    try:
        updated_preset = await service.update_preset(
            preset, AgentPresetUpdate(**params.model_dump(exclude_unset=True))
        )
        return await service.build_preset_read(updated_preset)
    except (TracecatValidationError, ValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.delete("/by-slug/{slug}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:delete")
async def delete_preset_by_slug(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    slug: str,
) -> None:
    """Delete an agent preset by slug."""
    service = AgentPresetService(session, role=role)
    preset = await service.get_preset_by_slug(slug)
    if not preset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset with slug '{slug}' not found",
        )
    try:
        await service.delete_preset(preset)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
