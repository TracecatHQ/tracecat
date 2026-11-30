"""Tables and cases bound to agent preset versions and their skills."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select

from tracecat.agent.preset.schemas import AgentPresetResourceBindingRead
from tracecat.agent.resources.kinds import RESOURCE_KINDS, load_resources
from tracecat.agent.resources.names import resource_tool_names
from tracecat.agent.resources.types import (
    ResourceAccess,
    ResourceBinding,
    merge_resource_bindings,
)
from tracecat.agent.skill.types import SkillResources
from tracecat.db.models import AgentPresetVersionResource, SkillVersion
from tracecat.exceptions import TracecatValidationError
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

BEDROCK_MAX_RESOURCE_BINDINGS = 8
"""Most bound resources a Bedrock agent can use.

Bedrock runs without tool search, so every generated tool definition is sent
on each request.
"""


class PresetResourceBindingService(BaseWorkspaceService):
    """Validate, snapshot and read the resources bound to preset versions."""

    service_name = "agent_preset_resources"

    async def validate(self, bindings: Sequence[ResourceBinding]) -> None:
        """Check bindings are unique and name resources in this workspace."""
        keys = [(binding.kind, binding.resource_id) for binding in bindings]
        if len(set(keys)) != len(keys):
            raise TracecatValidationError(
                "Each table or case can be bound once",
                detail={"code": "duplicate_resource_bindings"},
            )
        found = await load_resources(self.session, self.workspace_id, keys)
        if missing := sorted(str(key[1]) for key in keys if key not in found):
            raise TracecatValidationError(
                "Bound tables or cases were not found in this workspace",
                detail={"code": "resource_bindings_not_found", "resource_ids": missing},
            )

    async def for_version(self, version_id: uuid.UUID | None) -> list[ResourceBinding]:
        """Return a version's bindings in insertion order."""
        if version_id is None:
            return []
        specs = list(RESOURCE_KINDS.values())
        rows = await self.session.execute(
            select(
                AgentPresetVersionResource.access,
                *(spec.binding_column for spec in specs),
            )
            .where(
                AgentPresetVersionResource.workspace_id == self.workspace_id,
                AgentPresetVersionResource.preset_version_id == version_id,
            )
            .order_by(AgentPresetVersionResource.surrogate_id)
        )
        bindings: list[ResourceBinding] = []
        for access, *ids in rows.tuples():
            # The one_resource check constraint sets exactly one kind column.
            [(kind, resource_id)] = [
                (spec.kind, resource_id)
                for spec, resource_id in zip(specs, ids, strict=True)
                if resource_id is not None
            ]
            bindings.append(
                ResourceBinding(
                    kind=kind, resource_id=resource_id, access=ResourceAccess(access)
                )
            )
        return bindings

    def snapshot(
        self, version_id: uuid.UUID, bindings: Sequence[ResourceBinding]
    ) -> None:
        """Stage binding rows for a new immutable version."""
        for binding in bindings:
            column = RESOURCE_KINDS[binding.kind].binding_column.key
            self.session.add(
                AgentPresetVersionResource(
                    workspace_id=self.workspace_id,
                    preset_version_id=version_id,
                    access=binding.access,
                    **{column: binding.resource_id},
                )
            )

    async def reads(
        self, bindings: Sequence[ResourceBinding]
    ) -> list[AgentPresetResourceBindingRead]:
        """Attach current names and tool names; deleted resources are dropped."""
        found = await load_resources(
            self.session, self.workspace_id, [(b.kind, b.resource_id) for b in bindings]
        )
        return [
            AgentPresetResourceBindingRead(
                **binding.model_dump(),
                name=RESOURCE_KINDS[binding.kind].name(resource),
                tool_names=list(resource_tool_names(binding, resource)),
            )
            for binding in bindings
            if (resource := found.get((binding.kind, binding.resource_id))) is not None
        ]

    async def skill_bindings(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> tuple[list[ResourceBinding], dict[str, list[str]]]:
        """Resolve skill-declared resources to bindings in this workspace.

        Returns:
            The resolved bindings, and the unresolved resource names by kind.
        """
        if not skill_version_ids:
            return [], {}
        declared = [
            SkillResources.model_validate(resources)
            for resources in await self.session.scalars(
                select(SkillVersion.resources).where(
                    SkillVersion.workspace_id == self.workspace_id,
                    SkillVersion.id.in_(skill_version_ids),
                    SkillVersion.resources.is_not(None),
                )
            )
            if resources is not None
        ]
        bindings: list[ResourceBinding] = []
        missing: dict[str, list[str]] = {}
        for kind, spec in RESOURCE_KINDS.items():
            references = [
                reference
                for resources in declared
                for reference in spec.skill_references(resources)
            ]
            if not references:
                continue
            keys = {reference.key for reference in references}
            ids = await spec.resolve_skill_references(
                self.session, self.workspace_id, keys
            )
            bindings.extend(
                ResourceBinding(
                    kind=kind, resource_id=ids[reference.key], access=reference.access
                )
                for reference in references
                if reference.key in ids
            )
            if unresolved := sorted(keys - ids.keys()):
                missing[kind] = unresolved
        return merge_resource_bindings(bindings), missing

    async def require_skill_resources(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> None:
        """Check every table and case the skills declare exists.

        Raises:
            TracecatValidationError: If a declared table or case is missing.
        """
        _, missing = await self.skill_bindings(skill_version_ids)
        if missing:
            raise TracecatValidationError(
                f"Attached skills use tables or cases that do not exist: {missing}",
                detail={"code": "skill_resources_unavailable", "missing": missing},
            )

    async def effective(
        self,
        bindings: Sequence[ResourceBinding],
        skill_version_ids: Sequence[uuid.UUID],
        *,
        model_provider: str,
    ) -> list[ResourceBinding]:
        """Merge preset and skill bindings and check the Bedrock cap.

        Missing skill resources are dropped with a warning.

        Raises:
            TracecatValidationError: If the Bedrock cap is exceeded.
        """
        skill_bindings, missing = await self.skill_bindings(skill_version_ids)
        if missing:
            # Matches deleted directly-bound resources, which cascade away.
            logger.warning(
                "Dropping skill resources that do not exist",
                workspace_id=str(self.workspace_id),
                missing=missing,
            )
        merged = merge_resource_bindings(list(bindings), skill_bindings)
        if model_provider == "bedrock" and len(merged) > BEDROCK_MAX_RESOURCE_BINDINGS:
            raise TracecatValidationError(
                f"Bedrock agents can bind at most {BEDROCK_MAX_RESOURCE_BINDINGS} "
                f"tables and cases, including those from skills; this agent binds "
                f"{len(merged)}",
                detail={
                    "code": "bedrock_resource_binding_limit_exceeded",
                    "binding_count": len(merged),
                    "max_bindings": BEDROCK_MAX_RESOURCE_BINDINGS,
                },
            )
        return merged
