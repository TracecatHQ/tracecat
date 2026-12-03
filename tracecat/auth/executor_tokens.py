from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

import jwt
from jwt import PyJWTError
from pydantic import BaseModel, Field, ValidationError, model_validator

from tracecat import config
from tracecat.auth.secrets import get_service_key
from tracecat.identifiers import InternalServiceID, SessionID, UserID, WorkspaceID
from tracecat.triggers.chain import (
    TRIGGER_CHAIN_MAX_LENGTH,
    TriggerChain,
    TriggerChainTooLongError,
)

TOOL_CALL_ID_MAX_LENGTH = 256
"""Longest tool call ID a token carries. The sandboxed agent runtime reports
the ID, so mint trims it rather than letting it grow every token."""

ExecutionOrigin = Literal["agent", "workflow"]
"""Trusted entry point that initiated an executor action."""

EXECUTOR_TOKEN_ISSUER = "tracecat-executor"
EXECUTOR_TOKEN_AUDIENCE = "tracecat-api"
EXECUTOR_TOKEN_SUBJECT = "tracecat-executor"
REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "iat",
    "exp",
    "workspace_id",
    "wf_id",
    "wf_exec_id",
)


class ExecutorTokenPayload(BaseModel):
    """Payload extracted from a verified executor JWT."""

    workspace_id: WorkspaceID
    user_id: UserID | None = None
    service_id: InternalServiceID | None = None
    execution_origin: ExecutionOrigin | None = None
    root_action: str | None = None
    agent_session_id: SessionID | None = None
    tool_call_id: str | None = Field(
        default=None, min_length=1, max_length=TOOL_CALL_ID_MAX_LENGTH
    )
    """The model's tool call ID for an agent tool call; None otherwise."""
    wf_id: str
    wf_exec_id: str
    trigger_chain: TriggerChain = Field(default_factory=list)
    """The run's trigger chain (``tracecat.triggers.chain``). The claim is
    absent when the chain is empty; more than the maximum fails verification."""

    @model_validator(mode="after")
    def validate_agent_session_provenance(self) -> Self:
        """Require agent-session claims to originate from the trusted MCP service."""
        if self.agent_session_id is not None and (
            self.execution_origin != "agent" or self.service_id != "tracecat-mcp"
        ):
            raise ValueError(
                "agent_session_id requires the tracecat-mcp agent execution origin"
            )
        if self.tool_call_id is not None and self.agent_session_id is None:
            raise ValueError("tool_call_id requires agent_session_id")
        return self


def mint_executor_token(
    *,
    workspace_id: WorkspaceID,
    user_id: UserID | None,
    service_id: InternalServiceID = "tracecat-executor",
    execution_origin: ExecutionOrigin | None = None,
    root_action: str | None = None,
    agent_session_id: SessionID | None = None,
    tool_call_id: str | None = None,
    wf_id: str,
    wf_exec_id: str,
    ttl_seconds: int | None = None,
    trigger_chain: Sequence[uuid.UUID] = (),
) -> str:
    """Create a signed executor JWT scoped to a specific workflow execution.

    ``trigger_chain`` is the run's trigger chain, carried as a claim so the
    API handling the action's calls can read it; the token is signed, so the
    action cannot change it. ``tool_call_id`` names the agent tool call that
    runs the action, so a change it makes can be traced to that call.
    """
    if agent_session_id is not None and (
        execution_origin != "agent" or service_id != "tracecat-mcp"
    ):
        raise ValueError(
            "agent_session_id requires the tracecat-mcp agent execution origin"
        )
    tool_call_id = tool_call_id[:TOOL_CALL_ID_MAX_LENGTH] if tool_call_id else None
    if tool_call_id is not None and agent_session_id is None:
        raise ValueError("tool_call_id requires agent_session_id")
    if len(trigger_chain) > TRIGGER_CHAIN_MAX_LENGTH:
        raise TriggerChainTooLongError(
            f"A trigger chain holds at most {TRIGGER_CHAIN_MAX_LENGTH} triggers"
        )

    now = datetime.now(UTC)
    ttl = ttl_seconds or config.TRACECAT__EXECUTOR_TOKEN_TTL_SECONDS
    payload: dict[str, Any] = {
        "iss": EXECUTOR_TOKEN_ISSUER,
        "aud": EXECUTOR_TOKEN_AUDIENCE,
        "sub": EXECUTOR_TOKEN_SUBJECT,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "workspace_id": str(workspace_id),
        "user_id": str(user_id) if user_id else None,
        "service_id": service_id,
        "wf_id": wf_id,
        "wf_exec_id": wf_exec_id,
    }
    if execution_origin is not None:
        payload["execution_origin"] = execution_origin
    if root_action is not None:
        payload["root_action"] = root_action
    if agent_session_id is not None:
        payload["agent_session_id"] = str(agent_session_id)
    if tool_call_id is not None:
        payload["tool_call_id"] = tool_call_id
    if trigger_chain:
        payload["trigger_chain"] = [str(trigger_id) for trigger_id in trigger_chain]

    return jwt.encode(payload, get_service_key(), algorithm="HS256")


def verify_executor_token(token: str) -> ExecutorTokenPayload:
    """Verify executor JWT and return the token payload.

    Returns the ExecutorTokenPayload containing workspace_id, user_id, service_id,
    wf_id, and wf_exec_id.
    """
    try:
        payload = jwt.decode(
            token,
            get_service_key(),
            algorithms=["HS256"],
            audience=EXECUTOR_TOKEN_AUDIENCE,
            issuer=EXECUTOR_TOKEN_ISSUER,
            options={"require": list(REQUIRED_CLAIMS)},
        )
    except PyJWTError as exc:
        raise ValueError("Invalid executor token") from exc

    # PyJWT doesn't have a built-in subject parameter for validation,
    # so we must manually verify the sub claim value
    if payload.get("sub") != EXECUTOR_TOKEN_SUBJECT:
        raise ValueError("Invalid executor token subject")

    try:
        return ExecutorTokenPayload.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Executor token payload is invalid") from exc
