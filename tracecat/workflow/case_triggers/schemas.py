from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from tracecat.cases.enums import CaseEventType
from tracecat.core.schemas import Schema
from tracecat.identifiers import WorkflowID

CaseTriggerStatus = Literal["online", "offline"]

CASE_TRIGGER_EVENT_TYPES = tuple(
    event_type
    for event_type in CaseEventType
    if event_type
    not in {
        CaseEventType.RESPONSE_ACTION_RUN,
        CaseEventType.RESPONSE_ACTION_PRE_CHECK,
        CaseEventType.RESPONSE_ACTION_POST_CHECK,
        CaseEventType.RESPONSE_ACTION_REVERT,
    }
)


def _dedupe_items[T](items: list[T]) -> list[T]:
    seen: set[T] = set()
    deduped: list[T] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped


def normalize_event_types(value: list[CaseEventType]) -> list[CaseEventType]:
    """Validate subscribable event types and remove repeats in their first order."""
    if any(event_type not in CASE_TRIGGER_EVENT_TYPES for event_type in value):
        raise ValueError("Response activity events cannot start case triggers")
    return _dedupe_items(value)


def normalize_tag_filters(value: list[str]) -> list[str]:
    """Tag refs stripped, without blanks or repeats, in their first order."""
    return _dedupe_items([ref.strip() for ref in value if ref and ref.strip()])


def is_case_trigger_configured(
    *,
    status: str | None,
    event_types: Sequence[CaseEventType | str] | None,
    tag_filters: Sequence[str] | None,
) -> bool:
    if status == "online":
        return True
    if event_types:
        return True
    return any(ref.strip() for ref in tag_filters or [])


class CaseTriggerConfig(BaseModel):
    status: CaseTriggerStatus = "offline"
    event_types: list[CaseEventType] = Field(default_factory=list)
    tag_filters: list[str] = Field(default_factory=list)

    @field_validator("event_types")
    @classmethod
    def dedupe_event_types(cls, value: list[CaseEventType]) -> list[CaseEventType]:
        return normalize_event_types(value)

    @field_validator("tag_filters")
    @classmethod
    def normalize_tag_filters(cls, value: list[str]) -> list[str]:
        return normalize_tag_filters(value)

    @model_validator(mode="after")
    def validate_online_has_events(self) -> CaseTriggerConfig:
        if self.status == "online" and not self.event_types:
            raise ValueError("event_types must be non-empty when status is online")
        return self

    def is_configured(self) -> bool:
        return is_case_trigger_configured(
            status=self.status,
            event_types=self.event_types,
            tag_filters=self.tag_filters,
        )


class CaseTriggerCreate(CaseTriggerConfig):
    pass


class CaseTriggerUpdate(BaseModel):
    status: CaseTriggerStatus | None = None
    event_types: list[CaseEventType] | None = None
    tag_filters: list[str] | None = None

    @field_validator("event_types")
    @classmethod
    def dedupe_event_types(
        cls, value: list[CaseEventType] | None
    ) -> list[CaseEventType] | None:
        if value is None:
            return None
        return normalize_event_types(value)

    @field_validator("tag_filters")
    @classmethod
    def normalize_tag_filters(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return normalize_tag_filters(value)


class CaseTriggerRead(Schema):
    id: uuid.UUID
    workflow_id: WorkflowID
    status: CaseTriggerStatus
    event_types: list[CaseEventType]
    tag_filters: list[str]
