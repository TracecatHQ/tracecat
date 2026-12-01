"""Binding and approval rules of generated resource tools."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping

from tracecat.agent.resources.enums import ResourceAccess
from tracecat.agent.resources.kinds import RESOURCE_KINDS, granted_operation
from tracecat.agent.resources.names import (
    ResourceToolKey,
    resource_id_hash,
    resource_tool_key,
)
from tracecat.agent.resources.types import (
    ResourceBinding,
    ResourceToolGrant,
    merge_resource_bindings,
)
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes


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


def newly_granted(
    bindings: Iterable[ResourceBinding], previous: Iterable[ResourceBinding]
) -> list[ResourceBinding]:
    """``bindings`` that add a resource or upgrade it from read to write."""
    held = {
        (binding.kind, binding.resource_id): binding.access
        for binding in merge_resource_bindings(list(previous))
    }
    return [
        binding
        for binding in bindings
        if (access := held.get((binding.kind, binding.resource_id))) is None
        or (binding.access == ResourceAccess.WRITE and access != ResourceAccess.WRITE)
    ]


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


def without_stale_resource_rules(
    approvals: Mapping[str, bool], bindings: Collection[ResourceBinding]
) -> dict[str, bool]:
    """``approvals`` minus resource tool rules for tools ``bindings`` do not generate.

    Matched per operation, so a write-to-read downgrade drops write tool rules.
    """
    generated = {
        ResourceToolKey(
            kind=binding.kind,
            id_hash=resource_id_hash(binding.resource_id),
            operation=operation.name,
        )
        for binding in merge_resource_bindings(list(bindings))
        for operation in RESOURCE_KINDS[binding.kind].operations_for(binding.access)
    }
    return {
        name: rule
        for name, rule in approvals.items()
        if (key := resource_tool_key(name)) is None or key in generated
    }
