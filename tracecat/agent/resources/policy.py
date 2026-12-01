"""Approval rules of generated resource tools."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from tracecat.agent.resources.kinds import granted_operation
from tracecat.agent.resources.names import resource_id_hash, resource_tool_key
from tracecat.agent.resources.types import ResourceBinding, ResourceToolGrant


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
