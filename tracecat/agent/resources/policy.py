"""Binding and approval rules of generated resource tools."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.enums import ResourceAccess
from tracecat.agent.resources.kinds import RESOURCE_KINDS, granted_operation
from tracecat.agent.resources.names import resource_id_hash, resource_tool_key
from tracecat.agent.resources.types import ResourceBinding, ResourceToolGrant
from tracecat.agent.skill.types import SkillResources
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.identifiers import WorkspaceID


def check_can_bind(role: Role, bindings: Iterable[ResourceBinding]) -> None:
    """Check ``role`` can read each resource, and update it for write access.

    The agent uses a bound resource for every user who runs it.

    Raises:
        ScopeDeniedError: If the role lacks a binding's scope.
    """
    for binding in bindings:
        spec = RESOURCE_KINDS[binding.kind]
        scopes = [spec.read_scope]
        if binding.access == ResourceAccess.WRITE:
            scopes.append(spec.update_scope)
        check_scopes(role, *scopes)


async def check_can_declare(
    session: AsyncSession,
    role: Role,
    workspace_id: WorkspaceID,
    resources: SkillResources,
    previous: SkillResources,
) -> None:
    """Check ``role`` can bind what a skill version declares beyond ``previous``.

    Presets follow skill heads, so a new declaration or read-to-write upgrade
    binds for every preset using the skill. Unresolved references bind
    nothing and are not checked.

    Raises:
        ScopeDeniedError: If the role may not bind a resolved declaration.
    """
    for kind, spec in RESOURCE_KINDS.items():
        before = spec.skill_references(previous)
        declared = {ref.key for ref in before}
        writable = {ref.key for ref in before if ref.access == ResourceAccess.WRITE}
        added = [
            ref
            for ref in spec.skill_references(resources)
            if ref.key not in declared
            or (ref.access == ResourceAccess.WRITE and ref.key not in writable)
        ]
        if not added:
            continue
        ids = await spec.resolve_skill_references(
            session, workspace_id, {ref.key for ref in added}
        )
        check_can_bind(
            role,
            (
                ResourceBinding(kind=kind, resource_id=ids[ref.key], access=ref.access)
                for ref in added
                if ref.key in ids
            ),
        )


def resource_rule_names(name: str, approvals: Mapping[str, bool]) -> list[str]:
    """``approvals`` keys that govern a resource tool, highest precedence first.

    The tool's own name, then rules stored under older names of the same tool
    (the resource was renamed), asking ones first so any that asks wins.
    """
    if (key := resource_tool_key(name)) is None:
        return [name]
    older = [
        stored
        for stored in approvals
        if stored != name and resource_tool_key(stored) == key
    ]
    return [name, *sorted(older, key=lambda stored: (not approvals[stored], stored))]


def resource_tool_approvals(
    grants: Mapping[str, ResourceToolGrant],
    approvals: Mapping[str, bool],
    approval_defaults: Collection[str],
) -> dict[str, bool]:
    """Approval rules for resource tools.

    The first rule in ``resource_rule_names`` wins, then the action's rule,
    then the action's registry default (``approval_defaults`` lists actions
    that require approval).
    """
    rules: dict[str, bool] = {}
    for name, grant in grants.items():
        action = granted_operation(grant).action
        governing = [
            approvals[rule]
            for rule in resource_rule_names(name, approvals)
            if rule in approvals
        ]
        if governing:
            rules[name] = governing[0]
        elif action in approvals:
            rules[name] = approvals[action]
        elif action in approval_defaults:
            rules[name] = True
    return rules


def stale_resource_rules(
    approvals: Mapping[str, bool], bindings: Collection[ResourceBinding]
) -> set[str]:
    """Resource tool rules whose resource no bound table or case matches."""
    bound = {(b.kind, resource_id_hash(b.resource_id)) for b in bindings}
    return {
        name
        for name in approvals
        if (key := resource_tool_key(name)) is not None
        and (key.kind, key.id_hash) not in bound
    }
