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
