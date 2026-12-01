"""Tables and cases bound to agent preset versions and their skills."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select

from tracecat.agent.preset.schemas import (
    AgentPresetResourceBindingRead,
    AgentPresetResourceToolRead,
    AgentPresetSkillBindingRead,
    AgentPresetSkillResourceBindingRead,
)
from tracecat.agent.preset.tool_policy import PresetToolPolicyService
from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.kinds import (
    RESOURCE_KINDS,
    load_resources,
    resolve_skill_resources,
    resource_tool_count,
)
from tracecat.agent.resources.names import resource_tool_key, resource_tool_names
from tracecat.agent.resources.policy import (
    check_can_bind,
    newly_granted,
    resource_rule_names,
    stale_resource_rules,
)
from tracecat.agent.resources.types import ResourceBinding, merge_resource_bindings
from tracecat.agent.skill.types import SkillResources
from tracecat.authz.controls import has_scope
from tracecat.db.models import AgentPresetVersionResource, SkillVersion
from tracecat.exceptions import TracecatValidationError
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

BEDROCK_MAX_RESOURCE_BINDINGS = 8
"""Most bound resources a Bedrock agent can use.

Bedrock runs without tool search, so every generated tool definition is sent
on each request.
"""


@dataclass(frozen=True, slots=True)
class BoundResourceReads:
    """Resources bound to a preset or version, as clients read them."""

    bindings: list[AgentPresetResourceBindingRead]
    skill_bindings: list[AgentPresetSkillResourceBindingRead]
    tool_approvals: dict[str, bool] | None
    """Stored rules minus resource tool rules for resources no longer bound."""
    tool_count: int
    """Resource tools the merged bindings generate."""


class PresetResourceBindingService(BaseWorkspaceService):
    """Validate, snapshot and read the resources bound to preset versions."""

    service_name = "agent_preset_resources"

    async def validate(
        self,
        bindings: Sequence[ResourceBinding],
        *,
        current: Collection[ResourceBinding] = (),
    ) -> None:
        """Check bindings are unique, bindable by the caller and name resources
        in this workspace.

        Bindings already in ``current`` skip the scope check, so an unchanged
        list saves for any editor.

        Raises:
            ScopeDeniedError: If the caller may not bind a new binding.
            TracecatValidationError: If bindings repeat or are not found.
        """
        keys = [(binding.kind, binding.resource_id) for binding in bindings]
        if len(set(keys)) != len(keys):
            raise TracecatValidationError(
                "Each table or case can be bound once",
                detail={"code": "duplicate_resource_bindings"},
            )
        check_can_bind(self.role, newly_granted(bindings, current))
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
        A resource the caller cannot read keeps its row without its name or
        tools, whose names embed it.
        """
        found = await load_resources(
            self.session, self.workspace_id, [(b.kind, b.resource_id) for b in bindings]
        )
        scopes = self.role.scopes or frozenset()
        readable = {
            kind
            for kind, spec in RESOURCE_KINDS.items()
            if has_scope(scopes, spec.read_scope)
        }
        tools = {
            binding: (
                resource_tool_names(binding, resource)
                if binding.kind in readable
                else {}
            )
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
                name=(
                    found[(binding.kind, binding.resource_id)].name
                    if binding.kind in readable
                    else None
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

    async def read_bound_resources(
        self,
        version_id: uuid.UUID | None,
        skills: Sequence[AgentPresetSkillBindingRead],
        tool_approvals: dict[str, bool] | None,
    ) -> BoundResourceReads:
        """Read a version's bindings and its skills' resources, in skill order."""
        direct = await self.for_version(version_id)
        by_version = await self._skill_bindings_by_version(
            [skill.skill_version_id for skill in skills]
        )
        from_skills = [b for bs in by_version.values() for b in bs]
        reads = {
            (read.kind, read.resource_id, read.access): read
            for read in await self.reads(
                list(dict.fromkeys([*direct, *from_skills])), tool_approvals
            )
        }
        bindings = [
            read
            for binding in direct
            if (read := reads.get((binding.kind, binding.resource_id, binding.access)))
            is not None
        ]
        skill_bindings = [
            AgentPresetSkillResourceBindingRead(
                **read.model_dump(),
                skill_id=skill.skill_id,
                skill_name=skill.skill_name,
            )
            for skill in skills
            for binding in by_version.get(skill.skill_version_id, [])
            if (read := reads.get((binding.kind, binding.resource_id, binding.access)))
            is not None
        ]
        merged = merge_resource_bindings(bindings, skill_bindings)
        return BoundResourceReads(
            bindings=bindings,
            skill_bindings=skill_bindings,
            tool_approvals=(
                None
                if tool_approvals is None
                else await self.without_stale_rules(tool_approvals, merged)
            ),
            tool_count=resource_tool_count(merged),
        )

    async def without_stale_rules(
        self,
        approvals: Mapping[str, bool],
        bindings: Sequence[ResourceBinding],
        skill_version_ids: Sequence[uuid.UUID] = (),
    ) -> dict[str, bool]:
        """``approvals`` minus resource tool rules for tools that ``bindings``
        and the skills' resources do not generate.

        Saves drop them so a rule cannot revive when its tool comes back;
        reads drop them because they stay stored until the next save.
        """
        if not any(resource_tool_key(name) for name in approvals):
            return dict(approvals)
        if skill_version_ids:
            bindings = [*bindings, *await self.skill_bindings(skill_version_ids)]
        stale = stale_resource_rules(approvals, bindings)
        return {name: rule for name, rule in approvals.items() if name not in stale}

    async def skill_bindings(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> list[ResourceBinding]:
        """Resolve skill-declared resources to bindings; missing ones are omitted."""
        declared, _ = await self._resolve_skill_references(skill_version_ids)
        return merge_resource_bindings([binding for _, binding in declared])

    async def _skill_bindings_by_version(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[ResourceBinding]]:
        """Each skill version's resolved resources, merged per version."""
        declared, _ = await self._resolve_skill_references(skill_version_ids)
        by_version: dict[uuid.UUID, list[ResourceBinding]] = {}
        for version_id, binding in declared:
            by_version.setdefault(version_id, []).append(binding)
        return {
            version_id: merge_resource_bindings(bindings)
            for version_id, bindings in by_version.items()
        }

    async def _resolve_skill_references(
        self, skill_version_ids: Sequence[uuid.UUID]
    ) -> tuple[
        list[tuple[uuid.UUID, ResourceBinding]],
        list[tuple[uuid.UUID, ResourceKind, str]],
    ]:
        """Resolve each skill version's declared resources, unmerged.

        Returns:
            (skill version ID, binding) pairs, and (skill version ID, kind,
            reference key) for each unresolved reference.
        """
        if not skill_version_ids:
            return [], []
        rows = await self.session.execute(
            select(SkillVersion.id, SkillVersion.resources).where(
                SkillVersion.workspace_id == self.workspace_id,
                SkillVersion.id.in_(skill_version_ids),
                SkillVersion.resources.is_not(None),
            )
        )
        return await resolve_skill_resources(
            self.session,
            self.workspace_id,
            {
                version_id: SkillResources.model_validate(resources or {})
                for version_id, resources in rows.tuples()
            },
        )

    async def effective(
        self,
        bindings: Sequence[ResourceBinding],
        skill_version_ids: Sequence[uuid.UUID],
        *,
        model_provider: str,
        attached_skill_version_ids: Collection[uuid.UUID] = (),
    ) -> list[ResourceBinding]:
        """Merge preset and skill bindings and check the Bedrock cap.

        ``attached_skill_version_ids`` are skills new to the preset: their
        resources must exist and the caller must be able to bind them. Other
        skills' missing resources are dropped with a warning.

        Raises:
            ScopeDeniedError: If the caller may not bind an attached skill's
                resource.
            TracecatValidationError: If the Bedrock cap is exceeded, or an
                attached skill's resource is missing.
        """
        attached = set(attached_skill_version_ids)
        declared, unresolved = await self._resolve_skill_references(skill_version_ids)
        if missing := _keys_by_kind(
            (version_id, kind, key)
            for version_id, kind, key in unresolved
            if version_id in attached
        ):
            raise TracecatValidationError(
                f"Attached skills use tables or cases that do not exist: {missing}",
                detail={"code": "skill_resources_unavailable", "missing": missing},
            )
        if unresolved:
            # Matches deleted directly-bound resources, which cascade away.
            logger.warning(
                "Dropping skill resources that do not exist",
                workspace_id=str(self.workspace_id),
                missing=_keys_by_kind(unresolved),
            )
        check_can_bind(
            self.role,
            (binding for version_id, binding in declared if version_id in attached),
        )
        skill_bindings = merge_resource_bindings([binding for _, binding in declared])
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


def _keys_by_kind(
    references: Iterable[tuple[uuid.UUID, ResourceKind, str]],
) -> dict[str, list[str]]:
    """Unresolved reference keys by kind, sorted and deduplicated."""
    by_kind: dict[str, set[str]] = {}
    for _, kind, key in references:
        by_kind.setdefault(kind.value, set()).add(key)
    return {kind: sorted(keys) for kind, keys in by_kind.items()}
