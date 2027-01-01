"""Records every tool call a triage run makes, as it happens.

The trusted MCP server is the one place every tool an agent calls passes
through: registry actions, user MCP tools, resource tools and internal
tools alike. ``record_tool_call`` wraps the call there, so the record is
made by Tracecat around the real execution and does not depend on the agent
harness, its transcript format or anything the model says.

A call is stored when it starts, so it has its place in the run's order and
shows while it runs, and completed with its result or error when it
returns. Recording never changes the call: a failure to record is logged
and the tool still runs.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from fastmcp.exceptions import ToolError

from tracecat.agent.mcp.executor import build_tracecat_mcp_role
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.contexts import ctx_role
from tracecat.db.models import CaseTriage, CaseTriageToolCall
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService
from tracecat.triage.constants import (
    MAX_TOOL_CALLS_PER_RUN,
    MAX_TOOL_ERROR_CHARS,
    MAX_TOOL_NAME_CHARS,
)
from tracecat.triage.enums import ToolCallStatus, ToolResultKind, TriageStatus
from tracecat.triage.tool_calls import (
    cap_arguments,
    cap_result,
    is_citable,
    tool_call_ref,
)

TRIAGE_TOOL_PREFIX = "internal.triage."
LIST_TOOL_CALLS_TOOL = f"{TRIAGE_TOOL_PREFIX}list_tool_calls"

UNRECORDED_TOOLS: frozenset[str] = frozenset({LIST_TOOL_CALLS_TOOL})
"""Tools that only read the record back, so are not part of it."""

_UNSET: Any = object()


@dataclass(slots=True)
class ToolCallCapture:
    """Lets a tool say what to store as its result instead of its returned text.

    The triage telemetry tools hand the model escaped, delimited text; the
    record keeps the rows themselves so analysts see a table.
    """

    result: Any = _UNSET


@dataclass(frozen=True, slots=True)
class StartedToolCall:
    id: uuid.UUID
    seq: int


def tool_call_tag(seq: int, tool_name: str) -> str:
    """The line appended to a call's result that gives the agent its id.

    The agent cites the call by this id in its final answer, so it never
    has to repeat the query or the result.
    """
    note = "" if is_citable(tool_name) else "; not citable"
    return f"[tool_call_id: {tool_call_ref(seq)}{note}]"


ctx_tool_call_capture: ContextVar[ToolCallCapture | None] = ContextVar(
    "ctx_tool_call_capture", default=None
)


def store_result(result: object) -> None:
    """Store ``result`` for the tool call in flight instead of its returned text."""
    if (capture := ctx_tool_call_capture.get()) is not None:
        capture.result = result


def is_triage_session(claims: MCPTokenClaims) -> bool:
    """Whether the token belongs to a triage run.

    Only the session of a running triage is granted the triage tools, and
    the grant is part of the signed token, so this needs no lookup.
    """
    return any(
        name.startswith(TRIAGE_TOOL_PREFIX) for name in claims.allowed_internal_tools
    )


class _ToolCallRecorder(BaseWorkspaceService):
    service_name = "case_triage_tool_calls"

    async def start(
        self, session_id: uuid.UUID, tool_name: str, arguments: Mapping[str, Any]
    ) -> StartedToolCall | None:
        """Store a starting call. None when the session has no run in flight."""
        # The row lock orders concurrent calls of one run.
        case_id = await self.session.scalar(
            sa.select(CaseTriage.case_id)
            .where(
                CaseTriage.workspace_id == self.workspace_id,
                CaseTriage.agent_session_id == session_id,
                CaseTriage.status == TriageStatus.RUNNING.value,
            )
            .with_for_update()
        )
        if case_id is None:
            return None
        last = await self.session.scalar(
            sa.select(sa.func.max(CaseTriageToolCall.seq)).where(
                CaseTriageToolCall.agent_session_id == session_id
            )
        )
        seq = (last or 0) + 1
        if seq > MAX_TOOL_CALLS_PER_RUN:
            return None
        capped = cap_arguments(arguments)
        call = CaseTriageToolCall(
            workspace_id=self.workspace_id,
            case_id=case_id,
            agent_session_id=session_id,
            seq=seq,
            tool_name=tool_name[:MAX_TOOL_NAME_CHARS],
            arguments=capped.value,
            arguments_truncated=capped.truncated,
            status=ToolCallStatus.RUNNING.value,
            result_kind=ToolResultKind.EMPTY.value,
            started_at=datetime.now(UTC),
        )
        self.session.add(call)
        await self.session.commit()
        return StartedToolCall(id=call.id, seq=seq)

    async def finish(
        self,
        call_id: uuid.UUID,
        *,
        output: object,
        error: str | None,
        duration_ms: int,
    ) -> None:
        values: dict[str, Any] = {
            "status": ToolCallStatus.COMPLETED.value,
            "completed_at": datetime.now(UTC),
            "duration_ms": duration_ms,
        }
        if error is not None:
            values["status"] = ToolCallStatus.FAILED.value
            values["error"] = error[:MAX_TOOL_ERROR_CHARS]
        else:
            capped = cap_result(output)
            values["result"] = capped.value
            values["result_kind"] = capped.kind.value
            values["result_truncated"] = capped.truncated
            values["result_size"] = capped.size
        await self.session.execute(
            sa.update(CaseTriageToolCall)
            .where(
                CaseTriageToolCall.id == call_id,
                CaseTriageToolCall.workspace_id == self.workspace_id,
            )
            .values(**values)
        )
        await self.session.commit()


async def _start(
    tool_name: str, arguments: Mapping[str, Any], claims: MCPTokenClaims
) -> StartedToolCall | None:
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        ctx_role.set(role)
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            return await recorder.start(claims.session_id, tool_name, arguments)
    except Exception as e:
        logger.warning(
            "Failed to record triage tool call",
            tool_name=tool_name,
            session_id=str(claims.session_id),
            error_type=type(e).__name__,
        )
        return None


async def _finish(
    call_id: uuid.UUID,
    claims: MCPTokenClaims,
    *,
    output: object,
    error: str | None,
    duration_ms: int,
) -> None:
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            await recorder.finish(
                call_id, output=output, error=error, duration_ms=duration_ms
            )
    except Exception as e:
        logger.warning(
            "Failed to record triage tool call result",
            tool_call_id=str(call_id),
            error_type=type(e).__name__,
        )


async def record_tool_call(
    tool_name: str,
    arguments: Mapping[str, Any],
    claims: MCPTokenClaims,
    call: Callable[[], Awaitable[str]],
) -> str:
    """Run a tool call of a triage session, storing it before and after.

    Args:
        tool_name: The tool's canonical name.
        arguments: The arguments the agent sent, without proxy metadata.
        claims: The verified token of the calling session.
        call: Runs the tool and returns its text result.

    Returns:
        What ``call`` returned, followed by a line naming the call's id.

    Raises:
        ToolError: What ``call`` raised, with the call's id, after the
            failure is stored.
    """
    if tool_name in UNRECORDED_TOOLS:
        return await call()
    started_call = await _start(tool_name, arguments, claims)
    if started_call is None:
        return await call()
    tag = tool_call_tag(started_call.seq, tool_name)
    capture = ToolCallCapture()
    token = ctx_tool_call_capture.set(capture)
    started = time.monotonic()
    error: str | None = None
    output: object = None
    try:
        output = await call()
        return f"{output}\n\n{tag}"
    except ToolError as e:
        error = str(e) or "Tool call failed"
        raise ToolError(f"{error}\n\n{tag}") from e
    except BaseException:
        # Cancelled or crashed: never store that as a completed, empty call.
        error = "Tool call did not finish"
        raise
    finally:
        ctx_tool_call_capture.reset(token)
        if capture.result is not _UNSET:
            output = capture.result
        await _finish(
            started_call.id,
            claims,
            output=output,
            error=error,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
