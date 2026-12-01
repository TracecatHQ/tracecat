from __future__ import annotations

import uuid
from datetime import datetime
from ipaddress import ip_address, ip_network
from typing import Any, Literal, NotRequired, Self, TypedDict

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from tracecat.core.schemas import Schema
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import WorkflowExecutionID
from tracecat.runtime.errors import RuntimeErrorKind

# API Models

type WebhookStatus = Literal["online", "offline"]
type WebhookMethod = Literal["GET", "POST"]
NDJSON_CONTENT_TYPES = (
    "application/x-ndjson",
    "application/jsonlines",
    "application/jsonl",
)


type WebhookTargetRunStatus = Literal["started", "queued", "dropped"]


class WebhookTargetRun(TypedDict):
    """One target a request to a webhook with wait mode off started.

    ``status``: ``started`` (Temporal or the agent took it), ``queued`` (the
    start failed or ran out of time; the dispatcher retries it with the same
    run ID) or ``dropped`` (it can never start, such as an unpublished
    workflow or a deleted agent preset).
    """

    binding_id: str
    target_type: Literal["workflow", "agent"]
    status: WebhookTargetRunStatus
    wf_id: NotRequired[str]
    wf_exec_id: NotRequired[str]
    agent_preset_id: NotRequired[str]
    session_id: NotRequired[str]


class WebhookTargetsResponse(TypedDict):
    """The answer to a request to a webhook with wait mode off: one entry per
    started target, for each event (one per NDJSON line)."""

    message: str
    runs: list[WebhookTargetRun]
    payload: NotRequired[Any]
    trace_id: NotRequired[str]


class WebhookWaitFailureDetail(BaseModel):
    """Public metadata for a user-owned workflow failure."""

    code: RuntimeErrorKind
    wf_exec_id: WorkflowExecutionID
    message: str = Field(
        default="Workflow execution failed. Check the workflow run for details."
    )


class WebhookRequestValidationError(BaseModel):
    """Standard FastAPI request validation fields for the shared 422 response."""

    loc: list[str | int]
    msg: str
    type: str
    input: Any = Field(default=None)
    # Validator-specific context keys contain arbitrary JSON response values.
    ctx: dict[str, JsonValue] | None = Field(default=None)


class WebhookWaitErrorResponse(BaseModel):
    """Invalid request parameters or a classified user workflow failure."""

    detail: WebhookWaitFailureDetail | list[WebhookRequestValidationError]


class WebhookRead(Schema):
    id: uuid.UUID
    secret: str
    status: WebhookStatus
    entrypoint_ref: str | None = None
    allowlisted_cidrs: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    methods: list[WebhookMethod] = Field(
        default_factory=list, description="Methods to allow"
    )
    include_headers: bool = False
    awaitable: bool = Field(
        default=True,
        description="Wait mode. Off: the webhook starts every target of its"
        " trigger, and /wait and /draft answer 409.",
    )
    workflow_id: WorkflowID
    url: str
    api_key: WebhookApiKeyRead | None = None

    @field_validator("allowlisted_cidrs", "methods", mode="before")
    @classmethod
    def _coerce_none_to_empty_list(cls, v: Any) -> Any:
        """DB columns may store NULL; coerce to empty list for validation."""
        if v is None:
            return []
        return v

    @field_validator("filters", mode="before")
    @classmethod
    def _coerce_none_to_empty_dict(cls, v: Any) -> Any:
        """DB columns may store NULL; coerce to empty dict for validation."""
        if v is None:
            return {}
        return v

    @field_validator("include_headers", mode="before")
    @classmethod
    def _coerce_none_to_false(cls, v: Any) -> Any:
        """ORM attribute may be NULL before flush; coerce to False."""
        if v is None:
            return False
        return v

    @field_validator("awaitable", mode="before")
    @classmethod
    def _coerce_none_to_true(cls, v: Any) -> Any:
        """ORM attribute may be NULL before flush; the column defaults to on."""
        if v is None:
            return True
        return v


class WebhookCreate(BaseModel):
    status: WebhookStatus = "offline"
    methods: list[WebhookMethod] = Field(
        default_factory=lambda: ["POST"], description="Methods to allow"
    )
    entrypoint_ref: str | None = None
    allowlisted_cidrs: list[str] = Field(default_factory=list)
    include_headers: bool = False

    @field_validator("allowlisted_cidrs")
    @classmethod
    def validate_allowlisted_cidrs(cls, value: list[str]) -> list[str]:
        return normalize_cidrs(value)


class WebhookUpdate(BaseModel):
    status: WebhookStatus | None = None
    methods: list[WebhookMethod] | None = None
    entrypoint_ref: str | None = None
    allowlisted_cidrs: list[str] | None = None
    include_headers: bool | None = None

    @field_validator("status", "methods", "allowlisted_cidrs", "include_headers")
    @classmethod
    def reject_explicit_null[T](cls, value: T | None) -> T:
        # Omit the field to leave it unchanged; the columns are NOT NULL.
        if value is None:
            raise ValueError("must not be null")
        return value

    @field_validator("allowlisted_cidrs")
    @classmethod
    def validate_cidrs(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return normalize_cidrs(value)


class WebhookTriggerUpdate(WebhookUpdate):
    """A webhook update from the Triggers tab, which can also set wait mode.

    Wait mode is set only there, next to the targets it governs; the
    workflow page's webhook panel and the workflow actions cannot set it.
    """

    awaitable: bool | None = None

    @field_validator("awaitable")
    @classmethod
    def reject_null_awaitable(cls, value: bool | None) -> bool:
        # Omit the field to leave it unchanged; the column is NOT NULL.
        if value is None:
            raise ValueError("must not be null")
        return value


class WebhookApiKeyRead(BaseModel):
    preview: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    is_active: bool = False

    @model_validator(mode="after")
    def compute_is_active(self) -> Self:
        self.is_active = self.revoked_at is None
        return self


class WebhookApiKeyGenerateResponse(BaseModel):
    api_key: str
    preview: str
    created_at: datetime


def normalize_cidrs(cidrs: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for cidr in cidrs:
        network = None
        try:
            network = ip_network(cidr, strict=False)
        except ValueError:
            try:
                address = ip_address(cidr)
                if address.version != 4:
                    raise ValueError(f"Only IPv4 addresses are supported: {cidr}")
            except ValueError as second_error:
                raise ValueError(
                    f"Invalid IP allowlist entry: {cidr}"
                ) from second_error
            network = ip_network(f"{address}/{address.max_prefixlen}", strict=False)
        if network.version != 4:
            raise ValueError(f"Only IPv4 CIDR ranges are supported: {cidr}")
        stringified = str(network)
        if stringified not in seen:
            seen.add(stringified)
            normalized.append(stringified)
    return normalized
