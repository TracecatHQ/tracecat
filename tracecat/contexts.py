from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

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
    "ctx_request_user_id",
    "ctx_request_service_account_id",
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
    http_method: str | None = None
    """HTTP method of the incoming request."""
    request_path: str | None = None
    """Secret-redacted URL path of the incoming request, bounded in length."""


@dataclass(frozen=True, slots=True)
class ExecutorProvenance:
    """Verified claims of the executor token that authenticated this request.

    Set only after the token's signature is checked, so code can trust the
    workflow run it names. The tool call ID is only a label reported by the
    agent runtime (see ``tool_call_id``).
    """

    wf_id: str
    """Workflow of the run whose action made the request."""
    wf_exec_id: str
    """Execution of the run whose action made the request."""
    service_account_id: uuid.UUID | None
    """The service account the run acts as, if its API key started the run."""
    tool_call_id: str | None
    """The agent's tool call, for an agent's request (see ``ctx_agent_session_id``).

    The sandboxed agent runtime reports this ID, so it is trusted only as a
    label within the verified agent session, not as proof of anything.
    """


ctx_run: ContextVar[RunContext | None] = ContextVar("run", default=None)
ctx_role: ContextVar[Role | None] = ContextVar("role", default=None)
ctx_logger: ContextVar[loguru.Logger | None] = ContextVar("logger", default=None)
ctx_request_audit: ContextVar[RequestAuditContext | None] = ContextVar(
    "request-audit", default=None
)
ctx_request_user_id: ContextVar[uuid.UUID | None] = ContextVar(
    "request-user-id", default=None
)
"""User whose session authenticated the current request, set before membership
and scope checks so denied requests can still be attributed in logs."""
ctx_request_service_account_id: ContextVar[uuid.UUID | None] = ContextVar(
    "request-service-account-id", default=None
)
"""Service account whose API key verified for the current request, set before
entitlement, workspace, and IP allowlist checks so denied requests are attributed."""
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
