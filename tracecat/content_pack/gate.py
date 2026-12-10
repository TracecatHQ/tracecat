"""Run-time gate: hide inactive builtin skills, refuse unavailable builtin agents."""

from __future__ import annotations

import uuid
from collections.abc import Collection

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.auth.types import Role
from tracecat.content_pack.evaluate import (
    builtin_agent,
    builtin_skill_slugs,
    connected_ids,
    evaluate_agent,
    inactive_skill_slugs,
    missing_slot_connections,
)
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.types import (
    CONTENT_PACK_SOURCE_ID_PREFIX,
    ContentPackErrorCode,
    content_pack_identity_from_source_id,
)
from tracecat.db.models import ManagedResource
from tracecat.exceptions import TracecatValidationError
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.workspace_sync.enums import SyncResourceType


class BuiltinAgentUnavailableError(TracecatValidationError):
    """A builtin agent has a required slot with no active skill."""


async def _managed_content_pack_identities(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    preset_id: uuid.UUID | None,
    skill_ids: Collection[uuid.UUID],
) -> tuple[str | None, dict[uuid.UUID, str]]:
    """Return ``(preset_identity, {skill_id: skill_identity})`` for pack-owned rows."""
    filters: list[sa.ColumnElement[bool]] = []
    if preset_id is not None:
        filters.append(
            sa.and_(
                ManagedResource.resource_type == SyncResourceType.AGENT_PRESET.value,
                ManagedResource.local_id == preset_id,
            )
        )
    if skill_ids:
        filters.append(
            sa.and_(
                ManagedResource.resource_type == SyncResourceType.SKILL.value,
                ManagedResource.local_id.in_(list(skill_ids)),
            )
        )
    if not filters:
        return None, {}
    rows = (
        (
            await session.execute(
                select(
                    ManagedResource.resource_type,
                    ManagedResource.local_id,
                    ManagedResource.source_id,
                ).where(
                    ManagedResource.workspace_id == workspace_id,
                    ManagedResource.source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX),
                    sa.or_(*filters),
                )
            )
        )
        .tuples()
        .all()
    )
    preset_identity: str | None = None
    skill_identities: dict[uuid.UUID, str] = {}
    for resource_type, local_id, source_id in rows:
        identity = content_pack_identity_from_source_id(source_id)
        if identity is None:
            continue
        if (
            resource_type == SyncResourceType.AGENT_PRESET.value
            and local_id == preset_id
        ):
            preset_identity = identity
        elif resource_type == SyncResourceType.SKILL.value:
            skill_identities[local_id] = identity
    return preset_identity, skill_identities


async def gate_resolved_skills(
    session: AsyncSession,
    role: Role,
    *,
    preset_id: uuid.UUID | None = None,
    resolved_skills: list[ResolvedSkillRef],
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> list[ResolvedSkillRef]:
    """Filter a preset's workspace skills through the managed content pack.

    Identifies built-in presets and skills strictly by
    content-pack ``managed_resource`` rows (never by slug alone):
    - A custom agent that binds a managed built-in skill loses that skill while
      its connection is inactive, without refusing the custom agent.
    - A detached copy of a built-in skill or agent has no ``managed_resource``
      row and behaves as an ordinary custom resource (fail-loud checks).
    - Only managed built-in agents are refused when a required slot is empty.

    Raises:
        BuiltinAgentUnavailableError: When a managed builtin agent has an empty
            required slot.
    """
    # Flag off: the pack files may not ship (package installs), so never read them.
    if not content_pack_enabled() or role.workspace_id is None:
        return list(resolved_skills)
    manifest = load_manifest()
    builtin_skills = builtin_skill_slugs(manifest)
    preset_identity, managed_skills = await _managed_content_pack_identities(
        session,
        role.workspace_id,
        preset_id=preset_id,
        skill_ids={ref.skill_id for ref in resolved_skills},
    )
    agent = builtin_agent(manifest, preset_identity) if preset_identity else None
    managed_builtin_skills = {
        skill_id: slug
        for skill_id, slug in managed_skills.items()
        if slug in builtin_skills
    }
    if agent is None and not managed_builtin_skills:
        return list(resolved_skills)

    facts = await ContentPackFactsService(session, role=role).connection_facts(
        environment=environment
    )
    hidden = inactive_skill_slugs(manifest, connected_ids(manifest, facts))
    visible_resolved = [
        ref
        for ref in resolved_skills
        if managed_builtin_skills.get(ref.skill_id) not in hidden
    ]
    if agent is None:
        return visible_resolved

    active = {
        managed_builtin_skills[ref.skill_id]
        for ref in visible_resolved
        if ref.skill_id in managed_builtin_skills
    }
    # The default-model check runs in the status view and model resolution; here
    # we check only the skill slots.
    status = evaluate_agent(manifest, agent, active, model_ready=True)
    if status.ready:
        return visible_resolved
    missing = missing_slot_connections(status)
    # The API error handler returns only the message, so it names the tools.
    needs = " and ".join(" or ".join(names) for names in missing.values())
    raise BuiltinAgentUnavailableError(
        f"{agent.name} is unavailable: connect {needs} to use it",
        detail={
            "code": ContentPackErrorCode.BUILTIN_AGENT_UNAVAILABLE.value,
            "agent": agent.slug,
            "missing_slots": missing,
        },
    )
