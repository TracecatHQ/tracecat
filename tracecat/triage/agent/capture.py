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

import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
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
from tracecat.sanitization import redact_sensitive_text
from tracecat.service import BaseWorkspaceService
from tracecat.triage.agent.case_guard import (
    case_call,
    check_case_call,
    record_case_writes,
)
from tracecat.triage.agent.sanitize import (
    InjectionSignal,
    UntrustedTag,
    detect_injection,
    detect_injection_in_wrapped,
    drop_nulls,
    neutralise_call_tags,
    to_text,
    wrap_untrusted,
)
from tracecat.triage.constants import (
    MAX_MODEL_RESULT_CHARS,
    MAX_MODEL_RESULT_ROWS,
    MAX_TOOL_CALLS_PER_RUN,
    MAX_TOOL_ERROR_CHARS,
    MAX_TOOL_NAME_CHARS,
    SUBAGENT_BUILTIN_TOOLS,
    TRIAGE_TOOL_PREFIX,
)
from tracecat.triage.enums import ToolCallStatus, ToolResultKind, TriageStatus
from tracecat.triage.tool_calls import (
    cap_arguments,
    cap_result,
    is_citable,
    parse_tool_output,
    result_columns,
    tool_call_ref,
)

RECORD_BUILTIN_CALL_TOOL = f"{TRIAGE_TOOL_PREFIX}record_builtin_call"

UNRECORDED_TOOLS: frozenset[str] = frozenset({RECORD_BUILTIN_CALL_TOOL})
"""Tools that write the record themselves, so are not calls in it."""
MAX_TAG_FIELDS = 12
MCP_TOOL_PREFIX = "mcp__"

_UNSET: Any = object()


@dataclass(slots=True)
class ToolCallCapture:
    """Lets a tool say what to store as its result instead of its returned text.

    The triage telemetry tools hand the model escaped, delimited text; the
    record keeps the rows themselves so analysts see a table.
    """

    result: Any = _UNSET
    show: bool = False
    """Show the agent the stored result, rendered like any other tool's,
    instead of the text the tool returned."""
    shown_untrusted: str = ""
    """Wrapped untrusted text the agent was shown that the stored result
    leaves out. It is checked for injection with the stored result."""


@dataclass(frozen=True, slots=True)
class StartedToolCall:
    id: uuid.UUID
    seq: int


class ToolCallLimitError(Exception):
    """The run has made as many tool calls as one run may."""


def is_triage_tool(tool_name: str) -> bool:
    """Whether the tool is one of triage's own."""
    return tool_name.startswith(TRIAGE_TOOL_PREFIX)


def _redact(value: object) -> object:
    if isinstance(value, str):
        return redact_sensitive_text(value, keep_url_parameters=True)
    if isinstance(value, Mapping):
        return {str(key): _redact(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redact(item) for item in value]
    return value


def redact_stored(value: object) -> object:
    """A copy of a value to store, with recognisable credentials masked.

    Bearer tokens, authorization and cookie headers, JWTs, PEM blocks, URL
    credentials and ``password=``-style pairs are replaced. Data that
    merely looks sensitive, such as an email address or a URL's query, is
    evidence and is kept.
    """
    return _redact(value)


def redact_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Tool arguments with recognisable credentials masked."""
    return {str(key): _redact(item) for key, item in arguments.items()}


def render_result(value: object) -> str:
    """A tool result as the agent is shown it: compact, untrusted, and cut.

    The rows of a list are numbered from 0, the index a path into the
    stored result uses, and a cut list says which rows it shows out of how
    many the tool returned, so a cut is never silent.
    """
    if not isinstance(value, list) or len(value) < 2:
        rendered = wrap_untrusted(
            UntrustedTag.TOOL_RESULT, value, max_chars=MAX_MODEL_RESULT_CHARS
        )
        return rendered.xml
    lines: list[str] = []
    used = 0
    for index, row in enumerate(value[:MAX_MODEL_RESULT_ROWS]):
        line = f"[{index}] {to_text(row)}"
        # The first row is always shown, cut if it has to be.
        if lines and used + len(line) + 1 > MAX_MODEL_RESULT_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
    note = "Each row starts with its index."
    if len(lines) < len(value):
        note = (
            f"Rows [0]-[{len(lines) - 1}] of the {len(value)} returned are "
            f"shown. {note} Narrow the query to see the others."
        )
    rendered = wrap_untrusted(
        UntrustedTag.TOOL_RESULT, "\n".join(lines), max_chars=MAX_MODEL_RESULT_CHARS
    )
    return f"{note}\n{rendered.xml}"


def tool_call_tag(seq: int, tool_name: str) -> str:
    """The line appended to a call's result that gives the agent its id.

    The agent cites the call by this id in its final answer, so it never
    has to repeat the query or the result.
    """
    note = "" if is_citable(tool_name) else "; not citable"
    return f"[tool_call_id: {tool_call_ref(seq)}{note}]"


def builtin_call_tag(seq: int, tool_name: str, result: object) -> str:
    """The id line for a built-in tool's call, naming its result's fields.

    The agent reads a built-in's output as plain text, so the line says
    which fields the stored result has for a highlight to point at.
    """
    if not is_citable(tool_name):
        return tool_call_tag(seq, tool_name)
    fields = ""
    if isinstance(result, Mapping) and result:
        names = ", ".join(str(key) for key in list(result)[:MAX_TAG_FIELDS])
        fields = f"; result fields: {names}"
    return f"[tool_call_id: {tool_call_ref(seq)}{fields}]"


@dataclass(frozen=True, slots=True)
class Subagent:
    """The subagent that made a call, as the harness names it."""

    id: str
    type: str | None


ctx_tool_call_capture: ContextVar[ToolCallCapture | None] = ContextVar(
    "ctx_tool_call_capture", default=None
)


def store_result(
    result: object, *, show: bool = False, shown_untrusted: str = ""
) -> None:
    """Store ``result`` for the tool call in flight instead of its returned text.

    Args:
        result: What to store.
        show: Also show the agent this result in place of the returned text.
        shown_untrusted: Wrapped untrusted text the agent is shown that
            ``result`` leaves out, checked for injection with it.
    """
    if (capture := ctx_tool_call_capture.get()) is not None:
        capture.result = result
        capture.show = show
        capture.shown_untrusted = shown_untrusted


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
        self,
        session_id: uuid.UUID,
        tool_name: str,
        arguments: Mapping[str, Any],
        subagent: Subagent | None = None,
    ) -> StartedToolCall | None:
        """Store a starting call. None when the session has no run in flight.

        Raises:
            ToolCallLimitError: The run has made its limit of calls.
        """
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
            raise ToolCallLimitError
        capped = cap_arguments(redact_arguments(arguments))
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
            subagent_id=subagent.id if subagent else None,
            subagent_type=subagent.type if subagent else None,
        )
        self.session.add(call)
        await self.session.commit()
        return StartedToolCall(id=call.id, seq=seq)

    async def attribute(
        self, session_id: uuid.UUID, seq: int, subagent: Subagent
    ) -> None:
        """Mark an already stored call as made by ``subagent``."""
        await self.session.execute(
            sa.update(CaseTriageToolCall)
            .where(
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.agent_session_id == session_id,
                CaseTriageToolCall.seq == seq,
                CaseTriageToolCall.subagent_id.is_(None),
            )
            .values(subagent_id=subagent.id, subagent_type=subagent.type)
        )
        await self.session.commit()

    async def link_subagent(
        self,
        session_id: uuid.UUID,
        parent_seq: int,
        *,
        subagent_id: str | None,
        subagent_type: str | None,
    ) -> None:
        """Point a subagent's calls at the call that started it.

        The harness names the subagent in the starting call's result. When
        it does not, the calls are linked only if exactly one subagent of
        the run, of the requested type, is still without a parent.
        """
        unlinked = (
            CaseTriageToolCall.workspace_id == self.workspace_id,
            CaseTriageToolCall.agent_session_id == session_id,
            CaseTriageToolCall.subagent_id.is_not(None),
            CaseTriageToolCall.parent_seq.is_(None),
            CaseTriageToolCall.seq < parent_seq,
        )
        if subagent_id is None:
            candidates = sa.select(CaseTriageToolCall.subagent_id).where(*unlinked)
            if subagent_type:
                candidates = candidates.where(
                    CaseTriageToolCall.subagent_type == subagent_type
                )
            found = (await self.session.scalars(candidates.distinct().limit(2))).all()
            if len(found) != 1:
                return
            subagent_id = found[0]
        await self.session.execute(
            sa.update(CaseTriageToolCall)
            .where(*unlinked, CaseTriageToolCall.subagent_id == subagent_id)
            .values(parent_seq=parent_seq)
        )
        await self.session.commit()

    async def finish(
        self,
        call_id: uuid.UUID,
        *,
        output: object,
        error: str | None,
        duration_ms: int,
        signals: Sequence[str] = (),
    ) -> None:
        values: dict[str, Any] = {
            "injection_signals": list(signals),
            "status": ToolCallStatus.COMPLETED.value,
            "completed_at": datetime.now(UTC),
            "duration_ms": duration_ms,
        }
        if error is not None:
            values["status"] = ToolCallStatus.FAILED.value
            values["error"] = redact_sensitive_text(error, keep_url_parameters=True)[
                :MAX_TOOL_ERROR_CHARS
            ]
        else:
            capped = cap_result(output)
            values["result"] = capped.value
            values["result_columns"] = result_columns(capped.kind, capped.value)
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
    tool_name: str,
    arguments: Mapping[str, Any],
    claims: MCPTokenClaims,
    subagent: Subagent | None = None,
) -> StartedToolCall | None:
    """Store a starting call. None when the session has no run in flight.

    Raises:
        ToolError: The run is at its call limit, or the call could not be
            stored. Either way the tool must not run: a triage run never
            makes a call that is not on record.
    """
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        ctx_role.set(role)
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            return await recorder.start(
                claims.session_id, tool_name, arguments, subagent
            )
    except ToolCallLimitError:
        raise ToolError(
            f"This run has made its limit of {MAX_TOOL_CALLS_PER_RUN} tool "
            "calls. Give your final answer now."
        ) from None
    except Exception as e:
        logger.warning(
            "Failed to record triage tool call",
            tool_name=tool_name,
            session_id=str(claims.session_id),
            error_type=type(e).__name__,
        )
        raise ToolError(
            "The tool call could not be recorded, so it was not run. Try again."
        ) from None


async def _finish(
    call_id: uuid.UUID,
    claims: MCPTokenClaims,
    *,
    output: object,
    error: str | None,
    duration_ms: int,
    signals: Sequence[str] = (),
) -> None:
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            await recorder.finish(
                call_id,
                output=output,
                error=error,
                duration_ms=duration_ms,
                signals=signals,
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
    # A pinned case tool is stored with the id of the case it acts on.
    change = case_call(tool_name, arguments, claims)
    started_call = await _start(tool_name, change.arguments, claims)
    if started_call is None:
        return await call()
    tag = tool_call_tag(started_call.seq, tool_name)
    capture = ToolCallCapture()
    token = ctx_tool_call_capture.set(capture)
    started = time.monotonic()
    error: str | None = None
    stored: object = None
    wrapped = False
    try:
        change = await check_case_call(tool_name, change, claims)
        output = await call()
        await record_case_writes(change, claims)
        # The agent is shown the same value that is stored, so a path it
        # gives into a result resolves in the record.
        if capture.result is not _UNSET:
            stored = redact_stored(drop_nulls(capture.result))
            shown = render_result(stored) if capture.show else output
        else:
            stored = redact_stored(drop_nulls(parse_tool_output(output)))
            # Triage's own tools wrap the untrusted parts of their output.
            wrapped = is_triage_tool(tool_name)
            shown = output if wrapped else render_result(stored)
        return f"{neutralise_call_tags(shown)}\n\n{tag}"
    except ToolError as e:
        error = str(e) or "Tool call failed"
        raise ToolError(f"{neutralise_call_tags(error)}\n\n{tag}") from e
    except BaseException:
        # Cancelled or crashed: never store that as a completed, empty call.
        error = "Tool call did not finish"
        raise
    finally:
        ctx_tool_call_capture.reset(token)
        await _finish(
            started_call.id,
            claims,
            output=stored,
            error=error,
            duration_ms=int((time.monotonic() - started) * 1000),
            signals=_call_signals(
                to_text(error or stored or ""),
                wrapped=wrapped,
                shown_untrusted=capture.shown_untrusted,
            ),
        )


def _call_signals(text: str, *, wrapped: bool, shown_untrusted: str) -> list[str]:
    """Injection patterns in a call's stored text and in what else it showed."""
    found = set((detect_injection_in_wrapped if wrapped else detect_injection)(text))
    if shown_untrusted:
        found |= set(detect_injection_in_wrapped(shown_untrusted))
    return [signal.value for signal in InjectionSignal if signal in found]


async def record_builtin_call(
    claims: MCPTokenClaims,
    *,
    tool_name: str,
    arguments: Mapping[str, Any],
    result: object,
    error: str | None,
    duration_ms: int | None,
    subagent: Subagent | None = None,
) -> str:
    """Store a finished call of a harness built-in tool and return its id line.

    Built-ins run in the agent's sandbox, so the runtime reports each one
    here once it has finished. It takes the next number of the run's one
    sequence under the same lock as every other call: ids stay unique and
    ordered however the two kinds interleave. A built-in is numbered when
    it finishes, any other call when it starts.

    A subagent's calls carry the subagent's id. Its MCP calls are already
    on record, stored by the trusted server, which cannot tell who made
    them: the runtime reports those again and they are only marked. The
    ``Agent`` call that started a subagent is reported after the subagent
    has finished, and links the subagent's calls to itself.

    Raises:
        ToolError: The run is at its call limit or the call was not stored.
    """
    if tool_name.startswith(MCP_TOOL_PREFIX):
        if subagent is not None:
            # A failed call carries its id line in the error.
            await _attribute(claims, _last_call_seq(result or error), subagent)
        return ""
    started = await _start(tool_name, arguments, claims, subagent)
    if started is None:
        raise ToolError("This session has no case triage run in flight")
    stored = redact_stored(drop_nulls(parse_tool_output(result)))
    await _finish(
        started.id,
        claims,
        output=stored,
        error=error,
        duration_ms=duration_ms or 0,
        signals=[
            signal.value for signal in detect_injection(to_text(error or stored or ""))
        ],
    )
    if tool_name in SUBAGENT_BUILTIN_TOOLS:
        await _link_subagent(claims, started.seq, arguments, result)
    return builtin_call_tag(started.seq, tool_name, stored)


_CALL_TAG = re.compile(r"\[tool_call_id: c(\d+)")


def _last_call_seq(result: object) -> int | None:
    """The call number in the id line the trusted server put after ``result``.

    The server neutralises id lines inside a result and appends its own
    last, so the last one is the real one.
    """
    found = _CALL_TAG.findall(to_text(result or ""))
    return int(found[-1]) if found else None


def _spawned_subagent_id(result: object) -> str | None:
    match result:
        case {"agentId": str(agent_id)} | {"agent_id": str(agent_id)} if agent_id:
            return agent_id[:MAX_TOOL_NAME_CHARS]
        case _:
            return None


async def _attribute(
    claims: MCPTokenClaims, seq: int | None, subagent: Subagent
) -> None:
    if seq is None:
        return
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            await recorder.attribute(claims.session_id, seq, subagent)
    except Exception as e:
        logger.warning(
            "Failed to attribute triage tool call to its subagent",
            session_id=str(claims.session_id),
            error_type=type(e).__name__,
        )


async def _link_subagent(
    claims: MCPTokenClaims,
    parent_seq: int,
    arguments: Mapping[str, Any],
    result: object,
) -> None:
    requested = arguments.get("subagent_type")
    try:
        role = build_tracecat_mcp_role(
            workspace_id=claims.workspace_id,
            organization_id=claims.organization_id,
            user_id=claims.user_id,
        )
        async with _ToolCallRecorder.with_session(role=role) as recorder:
            await recorder.link_subagent(
                claims.session_id,
                parent_seq,
                subagent_id=_spawned_subagent_id(result),
                subagent_type=requested if isinstance(requested, str) else None,
            )
    except Exception as e:
        logger.warning(
            "Failed to link subagent tool calls to their parent call",
            session_id=str(claims.session_id),
            error_type=type(e).__name__,
        )
