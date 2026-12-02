from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

import loguru
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.dsl.schemas import ROOT_STREAM, RunContext, StreamID

if TYPE_CHECKING:
    from tracecat.secrets.masking import SecretMaskCollector


ctx_secret_masks: ContextVar[SecretMaskCollector | None] = ContextVar(
    "secret-masks", default=None
)
"""Observed secret-derived values, isolated to one executor invocation."""


__all__ = [
    "ctx_run",
    "ctx_role",
    "ctx_logger",
    "ctx_stream_id",
    "ctx_session",
    "ctx_request_audit",
    "ctx_agent_session_id",
    "ctx_executor_provenance",
    "ctx_trigger_chain",
    "ctx_logical_time",
    "get_env",
    "RequestAuditContext",
]


@dataclass(frozen=True, slots=True)
class RequestAuditContext:
    """Client attribution captured by request middleware for audit events."""

    client_ip: str | None
    user_agent: str | None
    """Normalized client family/version, safe to forward to audit sinks."""
    raw_user_agent: str | None = None
    """Verbatim User-Agent header, bounded in length."""


@dataclass(frozen=True, slots=True)
class ExecutorProvenance:
    """Verified claims of the executor token that authenticated this request.

    Set only after the token's signature is checked, so code can trust it to
    say which workflow run or agent tool call made the request.
    """

    wf_id: str
    """Workflow of the run whose action made the request."""
    wf_exec_id: str
    """Execution of the run whose action made the request."""
    execution_origin: Literal["agent", "workflow"] | None
    """``agent`` for an agent's tool call, ``workflow`` for a workflow action."""
    agent_session_id: uuid.UUID | None
    """Agent session of the tool call; set only for ``agent`` origin."""
    tool_call_id: str | None
    """The model's tool call ID; set only for ``agent`` origin."""


ctx_run: ContextVar[RunContext | None] = ContextVar("run", default=None)
ctx_role: ContextVar[Role | None] = ContextVar("role", default=None)
ctx_logger: ContextVar[loguru.Logger | None] = ContextVar("logger", default=None)
ctx_request_audit: ContextVar[RequestAuditContext | None] = ContextVar(
    "request-audit", default=None
)
ctx_stream_id: ContextVar[StreamID] = ContextVar("stream-id", default=ROOT_STREAM)
ctx_env: ContextVar[dict[str, str] | None] = ContextVar("env", default=None)
ctx_session: ContextVar[AsyncSession | None] = ContextVar("session", default=None)
ctx_session_id: ContextVar[uuid.UUID | None] = ContextVar("session-id", default=None)
"""ID for a streamable session, if any."""

ctx_agent_session_id: ContextVar[uuid.UUID | None] = ContextVar(
    "agent-session-id", default=None
)
"""Verified agent session associated with the current request, if any."""

ctx_executor_provenance: ContextVar[ExecutorProvenance | None] = ContextVar(
    "executor-provenance", default=None
)
"""Verified executor-token claims of the current request, if any."""

ctx_trigger_chain: ContextVar[tuple[uuid.UUID, ...]] = ContextVar(
    "trigger-chain", default=()
)
"""Trigger chain from the current request's verified executor token, if any.

Read it through ``tracecat.triggers.chain_context.current_trigger_chain``."""

ctx_logical_time: ContextVar[datetime | None] = ContextVar("logical-time", default=None)
"""Current logical time = time_anchor + elapsed workflow time. Used by FN.now()."""


@asynccontextmanager
async def with_session(session: AsyncSession):
    """Set the session in the context."""
    token = ctx_session.set(session)
    try:
        yield
    finally:
        ctx_session.reset(token)


def get_env() -> dict[str, str]:
    return ctx_env.get() or {}
