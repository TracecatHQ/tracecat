"""Tables and cases bound to agent preset versions and their skills."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy import select

from tracecat.agent.preset.schemas import (
    AgentPresetResourceBindingRead,
    AgentPresetResourceToolRead,
    AgentPresetSkillBindingRead,
    AgentPresetSkillResourceBindingRead,
)
from tracecat.agent.preset.tool_policy import PresetToolPolicyService
from tracecat.agent.resources.kinds import RESOURCE_KINDS, load_resources
from tracecat.agent.resources.names import resource_rule_names, resource_tool_names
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
        self,
        bindings: Sequence[ResourceBinding],
        tool_approvals: Mapping[str, bool] | None,
    ) -> list[AgentPresetResourceBindingRead]:
        """Attach current names and tools; deleted resources are dropped.

        ``tool_approvals`` are the preset's stored rules, matched to each tool.
        """
        found = await load_resources(
            self.session, self.workspace_id, [(b.kind, b.resource_id) for b in bindings]
        )
        tools = {
            binding: resource_tool_names(binding, resource)
            for binding in bindings
            if (resource := found.get((binding.kind, binding.resource_id))) is not None
        }
        approval_defaults = await PresetToolPolicyService(
            self.session, role=self.role
        ).registry_approval_defaults(
            op.action for operations in tools.values() for op in operations.values()
        )
        return [
            AgentPresetResourceBindingRead(
                **binding.model_dump(),
                name=RESOURCE_KINDS[binding.kind].name(
                    found[(binding.kind, binding.resource_id)]
                ),
                tools=[
                    AgentPresetResourceToolRead(
                        name=name,
                        operation=op.name,
                        access=op.access,
                        action=op.action,
                        requires_approval=op.action in approval_defaults,
                        rule_names=resource_rule_names(name, tool_approvals or {}),
                    )
                    for name, op in operations.items()
                ],
            )
            for binding, operations in tools.items()
        ]

    async def skill_reads(
        self,
        skills: Sequence[AgentPresetSkillBindingRead],
        tool_approvals: Mapping[str, bool] | None,
    ) -> list[AgentPresetSkillResourceBindingRead]:
        """Resolved resources each skill declares, in skill order."""
        declared, _ = await self._resolve_skill_references(
            [skill.skill_version_id for skill in skills]
        )
        by_version: dict[uuid.UUID, list[ResourceBinding]] = {}
        for version_id, binding in declared:
            by_version.setdefault(version_id, []).append(binding)
        per_skill = {
            version_id: merge_resource_bindings(bindings)
            for version_id, bindings in by_version.items()
        }
        unique = list(dict.fromkeys(b for bs in per_skill.values() for b in bs))
        reads = {
            (read.kind, read.resource_id, read.access): read
            for read in await self.reads(unique, tool_approvals)
        }
        return [
            AgentPresetSkillResourceBindingRead(
                **read.model_dump(),
                skill_id=skill.skill_id,
                skill_name=skill.skill_name,
            )
            for skill in skills
            for binding in per_skill.get(skill.skill_version_id, [])
            if (read := reads.get((binding.kind, binding.resource_id, binding.access)))
            is not None
        ]

    async def skill_bindings(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> tuple[list[ResourceBinding], dict[str, list[str]]]:
        """Resolve skill-declared resources to bindings in this workspace.

        Returns:
            The resolved bindings, and the unresolved resource names by kind.
        """
        declared, missing = await self._resolve_skill_references(skill_version_ids)
        return merge_resource_bindings([binding for _, binding in declared]), missing

    async def _resolve_skill_references(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> tuple[list[tuple[uuid.UUID, ResourceBinding]], dict[str, list[str]]]:
        """Resolve each skill version's declared resources, unmerged.

        Returns:
            (skill version ID, binding) pairs, and unresolved names by kind.
        """
        if not skill_version_ids:
            return [], {}
        declared = [
            (version_id, SkillResources.model_validate(resources))
            for version_id, resources in (
                await self.session.execute(
                    select(SkillVersion.id, SkillVersion.resources).where(
                        SkillVersion.workspace_id == self.workspace_id,
                        SkillVersion.id.in_(skill_version_ids),
                        SkillVersion.resources.is_not(None),
                    )
                )
            ).tuples()
            if resources is not None
        ]
        bindings: list[tuple[uuid.UUID, ResourceBinding]] = []
        missing: dict[str, list[str]] = {}
        for kind, spec in RESOURCE_KINDS.items():
            references = [
                (version_id, reference)
                for version_id, resources in declared
                for reference in spec.skill_references(resources)
            ]
            if not references:
                continue
            keys = {reference.key for _, reference in references}
            ids = await spec.resolve_skill_references(
                self.session, self.workspace_id, keys
            )
            bindings.extend(
                (
                    version_id,
                    ResourceBinding(
                        kind=kind,
                        resource_id=ids[reference.key],
                        access=reference.access,
                    ),
                )
                for version_id, reference in references
                if reference.key in ids
            )
            if unresolved := sorted(keys - ids.keys()):
                missing[kind] = unresolved
        return bindings, missing

    async def effective(
        self,
        bindings: Sequence[ResourceBinding],
        skill_version_ids: Sequence[uuid.UUID],
        *,
        model_provider: str,
        require_skill_resources: bool = False,
    ) -> list[ResourceBinding]:
        """Merge preset and skill bindings and check the Bedrock cap.

        Missing skill resources are dropped with a warning, or rejected with
        ``require_skill_resources`` (set when the skills just changed).

        Raises:
            TracecatValidationError: If the Bedrock cap is exceeded, or a
                required skill resource is missing.
        """
        skill_bindings, missing = await self.skill_bindings(skill_version_ids)
        if missing and require_skill_resources:
            raise TracecatValidationError(
                f"Attached skills use tables or cases that do not exist: {missing}",
                detail={"code": "skill_resources_unavailable", "missing": missing},
            )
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
