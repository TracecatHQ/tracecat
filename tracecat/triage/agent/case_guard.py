"""Limits on what a triage run's case tools may change.

A run may edit its case and related cases, and group cases as sub-cases. It
may not close a case: that happens only through the workspace's auto-close
rules, after the run's final answer is validated. On its own case it may not
replace a description, severity or priority a person set.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from fastmcp.exceptions import ToolError

from tracecat.agent.mcp.executor import build_tracecat_mcp_role
from tracecat.agent.resources.enums import ResourceKind
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.cases.enums import CaseStatus
from tracecat.contexts import ctx_role
from tracecat.db.models import Case, CaseTriage
from tracecat.triage.constants import UPDATE_CASE_ACTION
from tracecat.triage.enums import CaseWriteField, TriageStatus
from tracecat.triage.service import CaseTriageService, person_held_fields

CASE_ACTION_PREFIX = "core.cases."
CASE_ID_ARGUMENT = "case_id"
_CLOSING_STATUSES = frozenset({CaseStatus.CLOSED.value, CaseStatus.RESOLVED.value})
_UPDATE_OPERATION = "update"


@dataclass(frozen=True, slots=True)
class CaseCall:
    """What a tool call of a triage run does to a case."""

    arguments: Mapping[str, Any]
    """The call's arguments, naming the case a pinned case tool acts on."""
    updates_case: bool = False
    writes: Mapping[CaseWriteField, str] = field(default_factory=dict)
    """Fields of the run's own case the call sets."""


def case_call(
    tool_name: str, arguments: Mapping[str, Any], claims: MCPTokenClaims
) -> CaseCall:
    """Read a tool call as a case change, adding a pinned case's id."""
    grant = claims.resource_grants.get(tool_name)
    if grant is not None and grant.kind is ResourceKind.CASE:
        return CaseCall(
            arguments={**arguments, CASE_ID_ARGUMENT: str(grant.resource_id)},
            updates_case=grant.operation == _UPDATE_OPERATION,
        )
    return CaseCall(arguments=arguments, updates_case=tool_name == UPDATE_CASE_ACTION)


async def check_case_call(
    tool_name: str, call: CaseCall, claims: MCPTokenClaims
) -> CaseCall:
    """Refuse a case change a triage run may not make.

    Returns:
        The call, with the fields of the run's own case it is about to set.

    Raises:
        ToolError: The call closes or resolves a case, or replaces a value a
            person set on the run's own case.
    """
    in_case_namespace = tool_name.startswith(CASE_ACTION_PREFIX) or call.updates_case
    status = call.arguments.get("status")
    if (
        in_case_namespace
        and isinstance(status, str)
        and status.lower() in _CLOSING_STATUSES
    ):
        raise ToolError(
            "A triage run cannot close or resolve a case. Give your verdict in "
            "the final answer; the workspace's auto-close rules decide whether "
            "the case closes."
        )
    if not call.updates_case:
        return call
    proposed = {
        name: str(value).lower() if name is not CaseWriteField.DESCRIPTION else value
        for name in CaseWriteField
        if isinstance(value := call.arguments.get(name.value), str) and value
    }
    if not proposed:
        return call
    role = build_tracecat_mcp_role(
        workspace_id=claims.workspace_id,
        organization_id=claims.organization_id,
        user_id=claims.user_id,
    )
    ctx_role.set(role)
    async with CaseTriageService.with_session(role=role) as service:
        row = (
            await service.session.execute(
                sa.select(Case, CaseTriage.case_writes)
                .join(CaseTriage, CaseTriage.case_id == Case.id)
                .where(
                    CaseTriage.workspace_id == service.workspace_id,
                    CaseTriage.agent_session_id == claims.session_id,
                    CaseTriage.status == TriageStatus.RUNNING.value,
                )
            )
        ).first()
    if row is None:
        return call
    case, written = row.tuple()
    if str(case.id) != str(call.arguments.get(CASE_ID_ARGUMENT)):
        return call
    held = sorted(
        name.value for name in person_held_fields(case, written) if name in proposed
    )
    if held:
        raise ToolError(
            f"A person set this case's {', '.join(held)}. Leave "
            f"{'it' if len(held) == 1 else 'them'} out of the update; say what "
            "you would change in the final answer instead."
        )
    return CaseCall(arguments=call.arguments, updates_case=True, writes=proposed)


async def record_case_writes(call: CaseCall, claims: MCPTokenClaims) -> None:
    """Note the fields a run set on its own case, so they stay triage's own."""
    if not call.writes:
        return
    role = build_tracecat_mcp_role(
        workspace_id=claims.workspace_id,
        organization_id=claims.organization_id,
        user_id=claims.user_id,
    )
    async with CaseTriageService.with_session(role=role) as service:
        await service.record_agent_case_writes(claims.session_id, call.writes)
