"""Typed activity outcomes for executor action execution."""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator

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
    typename: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _always_tag(cls, data: object) -> object:
        """Mark ``type`` as set so ``exclude_unset`` serialization keeps the tag."""
        if isinstance(data, dict) and "type" not in data:
            return {**data, "type": PENDING_RESULT_PERSISTENCE_TYPE}
        return data


class PersistActionResultInput(BaseModel):
    """Input for the write-only result persistence activity."""

    key: str
    data: Any
    typename: str | None = Field(default=None)
    task_ref: str | None = Field(default=None)
    wf_id: str | None = Field(default=None)
    wf_exec_id: str | None = Field(default=None)
    stream_id: str | None = Field(default=None)


_PendingResultPersistenceValidator: TypeAdapter[PendingResultPersistence] = TypeAdapter(
    PendingResultPersistence
)


def parse_pending_result_persistence(
    result: object,
) -> PendingResultPersistence | None:
    """Return ``PendingResultPersistence`` if an activity result is one, else ``None``.

    Activities dispatched by name return decoded JSON, so the result is a plain
    mapping in workflow/history readers rather than a Pydantic model instance.
    """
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
