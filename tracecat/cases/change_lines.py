"""Turn each case event into the field-level change lines it records.

Every case event writes one ``case_event_change`` row per field it changed,
with the old and new value, in the same flush as the event. The field keys are
listed on ``tracecat.db.models.CaseEventChange``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, assert_never

from pydantic_core import to_jsonable_python

from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    AttachmentCreatedEvent,
    AttachmentDeletedEvent,
    CaseDeletedEvent,
    CaseEventVariant,
    CaseViewedEvent,
    ClosedEvent,
    CommentCreatedEvent,
    CommentDeletedEvent,
    CommentReplyCreatedEvent,
    CommentReplyDeletedEvent,
    CommentReplyUpdatedEvent,
    CommentUpdatedEvent,
    CreatedEvent,
    DescriptionChangedEvent,
    DropdownValueChangedEvent,
    DurationChangedEvent,
    FieldsChangedEvent,
    ParentChangedEvent,
    PayloadChangedEvent,
    PriorityChangedEvent,
    ReopenedEvent,
    SeverityChangedEvent,
    StatusChangedEvent,
    SubCasesAddedEvent,
    SubCasesRemovedEvent,
    TableRowLinkedEvent,
    TableRowUnlinkedEvent,
    TagAddedEvent,
    TagRemovedEvent,
    TaskAssigneeChangedEvent,
    TaskCreatedEvent,
    TaskDeletedEvent,
    TaskPriorityChangedEvent,
    TaskStatusChangedEvent,
    TaskUpdatedEvent,
    TaskWorkflowChangedEvent,
    UpdatedEvent,
    VerdictChangedEvent,
)
from tracecat.change_sets.values import cap_value


@dataclass(frozen=True, slots=True)
class ChangeLine:
    """One changed field: its key and its JSON-ready old and new values."""

    field_key: str
    old: Any
    new: Any


def change_lines(event: CaseEventVariant) -> list[ChangeLine]:
    """The change lines an event records; none for events that change nothing.

    Values are converted to JSON and capped with ``cap_value``.
    """
    return [
        ChangeLine(key, _json(old), _json(new)) for key, old, new in _changes(event)
    ]


def _json(value: Any) -> Any:
    try:
        jsonable = to_jsonable_python(value)
    except ValueError:
        # Pydantic stops at a nesting depth that JSON payloads can exceed.
        # The standard encoder goes deeper and still converts IDs and enums.
        jsonable = json.loads(json.dumps(value, default=to_jsonable_python))
    return cap_value(jsonable)


def _changes(event: CaseEventVariant) -> list[tuple[str, Any, Any]]:
    match event:
        case CreatedEvent(snapshot=snapshot):
            return [("case", None, snapshot)] if snapshot is not None else []
        case CaseDeletedEvent(snapshot=snapshot):
            return [("case", snapshot, None)]
        case (
            StatusChangedEvent(old=old, new=new)
            | ClosedEvent(old=old, new=new)
            | ReopenedEvent(old=old, new=new)
        ):
            return [("status", old, new)]
        case PriorityChangedEvent(old=old, new=new):
            return [("priority", old, new)]
        case SeverityChangedEvent(old=old, new=new):
            return [("severity", old, new)]
        case VerdictChangedEvent(old=old, new=new):
            return [("verdict", old, new)]
        case AssigneeChangedEvent(old=old, new=new):
            return [("assignee", old, new)]
        case UpdatedEvent(old=old, new=new):
            return [("summary", old, new)]
        case DescriptionChangedEvent(old=old, new=new):
            return [("description", old, new)]
        case PayloadChangedEvent(old=old, new=new):
            return [("payload", old, new)]
        case ParentChangedEvent(old=old, new=new):
            return [
                (
                    "parent",
                    old.id if old is not None else None,
                    new.id if new is not None else None,
                )
            ]
        case SubCasesAddedEvent(sub_cases=sub_cases):
            return [(f"sub_case:{ref.id}", False, True) for ref in sub_cases]
        case SubCasesRemovedEvent(sub_cases=sub_cases):
            return [(f"sub_case:{ref.id}", True, False) for ref in sub_cases]
        case FieldsChangedEvent(changes=changes):
            return [(f"field:{diff.field}", diff.old, diff.new) for diff in changes]
        case DropdownValueChangedEvent(
            definition_id=definition_id, old_option_id=old, new_option_id=new
        ):
            return [(f"dropdown:{definition_id}", old, new)]
        case TagAddedEvent(tag_id=tag_id):
            return [(f"tag:{tag_id}", False, True)]
        case TagRemovedEvent(tag_id=tag_id):
            return [(f"tag:{tag_id}", True, False)]
        case CommentCreatedEvent(comment_id=comment_id, content=content) | (
            CommentReplyCreatedEvent(comment_id=comment_id, content=content)
        ):
            return [(f"comment:{comment_id}", None, content)]
        case (
            CommentUpdatedEvent(comment_id=comment_id, old_content=old, new_content=new)
            | CommentReplyUpdatedEvent(
                comment_id=comment_id, old_content=old, new_content=new
            )
        ):
            return [(f"comment:{comment_id}", old, new)]
        case CommentDeletedEvent(comment_id=comment_id, content=content) | (
            CommentReplyDeletedEvent(comment_id=comment_id, content=content)
        ):
            return [(f"comment:{comment_id}", content, None)]
        case AttachmentCreatedEvent() as created:
            return [
                (
                    f"attachment:{created.attachment_id}",
                    None,
                    {
                        "file_name": created.file_name,
                        "content_type": created.content_type,
                        "size": created.size,
                    },
                )
            ]
        case AttachmentDeletedEvent() as deleted:
            return [
                (
                    f"attachment:{deleted.attachment_id}",
                    {
                        "file_name": deleted.file_name,
                        "content_type": deleted.content_type,
                        "size": deleted.size,
                    },
                    None,
                )
            ]
        case TableRowLinkedEvent(table_id=table_id, row_id=row_id):
            return [(f"row:{table_id}:{row_id}", False, True)]
        case TableRowUnlinkedEvent(table_id=table_id, row_id=row_id):
            return [(f"row:{table_id}:{row_id}", True, False)]
        case TaskCreatedEvent(task_id=task_id, title=title, task=task):
            return [(f"task:{task_id}", None, task or {"title": title})]
        case TaskDeletedEvent(task_id=task_id, title=title, task=task):
            return [(f"task:{task_id}", task or {"title": title}, None)]
        case TaskStatusChangedEvent(task_id=task_id, old=old, new=new):
            return [(f"task:{task_id}:status", old, new)]
        case TaskPriorityChangedEvent(task_id=task_id, old=old, new=new):
            return [(f"task:{task_id}:priority", old, new)]
        case TaskAssigneeChangedEvent(task_id=task_id, old=old, new=new):
            return [(f"task:{task_id}:assignee", old, new)]
        case TaskWorkflowChangedEvent(task_id=task_id, old=old, new=new):
            return [(f"task:{task_id}:workflow", old, new)]
        case TaskUpdatedEvent(task_id=task_id, changes=changes):
            return [
                (f"task:{task_id}:{diff.field}", diff.old, diff.new) for diff in changes
            ]
        case DurationChangedEvent(duration_id=duration_id, old=old, new=new):
            return [(f"duration:{duration_id}", old, new)]
        case CaseViewedEvent():
            return []
        case _:
            assert_never(event)
