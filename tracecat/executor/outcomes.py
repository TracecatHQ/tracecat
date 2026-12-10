"""Shared types for executor activity control outcomes.

Safe to import from Temporal workflow code: no Redis, database, or network
imports.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator

NOT_STARTED_TYPE: Final = "tracecat.executor.not_started"
"""Discriminator of the result an executor returns when a platform failure
happened before any action invocation started."""


class NotStarted(BaseModel):
    """Activity result for an attempt that failed before starting any invocation.

    Constructed only by executor host code when a retryable platform failure
    occurred with ``invocations_started == 0`` and the caller opted in. The
    workflow waits with exponential backoff and re-dispatches without spending
    user attempts.
    """

    type: Literal["tracecat.executor.not_started"] = Field(default=NOT_STARTED_TYPE)
    attempt: int = Field(
        ge=1,
        description="Temporal attempt number of the activity that did not start.",
    )

    @model_validator(mode="before")
    @classmethod
    def _always_tag(cls, data: Any) -> Any:
        """Mark ``type`` as set, so ``exclude_unset`` serialization keeps the tag."""
        if isinstance(data, dict) and "type" not in data:
            return {**data, "type": NOT_STARTED_TYPE}
        return data


_NotStartedValidator: TypeAdapter[NotStarted] = TypeAdapter(NotStarted)


def parse_not_started(result: Any) -> NotStarted | None:
    """Return the ``NotStarted`` result if an activity result is one, else ``None``.

    Activities dispatched by name return decoded JSON, so the result is a plain
    mapping here, not a model.
    """
    match result:
        case NotStarted():
            return result
        case {"type": "tracecat.executor.not_started"}:
            try:
                return _NotStartedValidator.validate_python(result)
            except ValidationError:
                return None
        case _:
            return None


PENDING_RESULT_PERSISTENCE_TYPE: Final = "tracecat.executor.pending_result_persistence"
"""Discriminator of an inline action result deferred for workflow-managed persistence."""


class PendingResultPersistence(BaseModel):
    """Inline action result returned when in-activity S3 persistence exhausted its budget.

    Returned only when the caller opted in via ``allow_inline_persist_fallback``
    and the masked, serialized result fits safely under Temporal's payload cap.
    The workflow persists it via a dedicated write-only activity retried without
    re-running the action.
    """

    type: Literal["tracecat.executor.pending_result_persistence"] = Field(
        default=PENDING_RESULT_PERSISTENCE_TYPE
    )
    key: str
    data: Any
    typename: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _always_tag(cls, data: Any) -> Any:
        if isinstance(data, dict) and "type" not in data:
            return {**data, "type": PENDING_RESULT_PERSISTENCE_TYPE}
        return data


class PersistActionResultInput(BaseModel):
    """Input for the write-only result persistence activity."""

    key: str
    data: Any
    typename: str | None = None


_PendingResultPersistenceValidator: TypeAdapter[PendingResultPersistence] = TypeAdapter(
    PendingResultPersistence
)


def parse_pending_result_persistence(result: Any) -> PendingResultPersistence | None:
    """Return ``PendingResultPersistence`` if an activity result is one, else ``None``."""
    match result:
        case PendingResultPersistence():
            return result
        case {"type": "tracecat.executor.pending_result_persistence"}:
            try:
                return _PendingResultPersistenceValidator.validate_python(result)
            except ValidationError:
                return None
        case _:
            return None
