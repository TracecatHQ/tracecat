"""Temporal payloads for the case triage run."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field

from tracecat.agent.backends.schemas import ChildAgentTurn
from tracecat.auth.types import Role

CASE_TRIAGE_WORKFLOW = "CaseTriageWorkflow"
REQUEST_TRIAGE_PASS_SIGNAL = "request_triage_pass"
PREPARE_TRIAGE_PASS_ACTIVITY = "prepare_triage_pass_activity"
COMPLETE_TRIAGE_PASS_ACTIVITY = "complete_triage_pass_activity"
FAIL_TRIAGE_PASS_ACTIVITY = "fail_triage_pass_activity"

TRIAGE_RUN_SCOPES: frozenset[str] = frozenset(
    {"agent:execute", "agent:read", "case:read", "case:update"}
)
"""Scopes the run adds to whoever triggered it.

The workspace picked the triage agent, so creating a case or adding a
hypothesis is enough to start it; the person need not be allowed to run
agents themselves.
"""


def case_triage_workflow_id(case_id: uuid.UUID) -> str:
    """The one Temporal workflow ID per case, so a case has one run at a time."""
    return f"case-triage/{case_id}"


class CaseTriageWorkflowInput(BaseModel):
    role: Role
    case_id: uuid.UUID


class CaseTriageWorkflowResult(BaseModel):
    passes: int
    """Agent runs this workflow execution made."""
    failed_passes: int


class PrepareTriagePassInput(BaseModel):
    role: Role
    case_id: uuid.UUID
    session_id: uuid.UUID
    """Agent session of this pass, chosen by the workflow so retries reuse it."""
    problems: list[str] | None = Field(default=None)
    """Set for the one correction turn: why the final answer was rejected."""


class PrepareTriagePassResult(BaseModel):
    turn: ChildAgentTurn | None = Field(default=None)
    """None when there is nothing to run: the case or its triage row is gone."""


class CompleteTriagePassInput(BaseModel):
    role: Role
    case_id: uuid.UUID
    session_id: uuid.UUID
    backend_id: str
    output: Any
    """The child workflow's decoded result, read by the turn's backend."""
    correctable: bool = Field(default=False)
    """Whether an invalid final answer may still be sent back for correction."""


class FailTriagePassInput(BaseModel):
    role: Role
    case_id: uuid.UUID
    session_id: uuid.UUID
    error: str
    prepared: bool
    """Whether the pass got as far as claiming the triage row."""


class FinishTriagePassResult(BaseModel):
    status: str | None = Field(default=None)
    """The triage status after the pass; None when the row is gone."""
    error: str | None = Field(default=None)
    problems: list[str] = Field(default_factory=list)
    """Why the final answer was rejected; set only while a correction is allowed."""


def triage_run_role(role: Role) -> Role:
    """The role a triage run executes as: the triggering role plus run scopes."""
    scopes = (role.scopes or frozenset()) | TRIAGE_RUN_SCOPES
    return role.model_copy(update={"scopes": scopes})
