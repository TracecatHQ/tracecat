"""Turn each case event into the field-level change lines it records.

Every case event writes one ``case_event_change`` row per field it changed,
with the old and new value, in the same flush as the event. The field keys are
listed on ``tracecat.db.models.CaseEventChange``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, TypedDict, assert_never

from tracecat.cases.enums import CasePriority, CaseSeverity
from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    AttachmentCreatedEvent,
    AttachmentDeletedEvent,
    CaseDeletedEvent,
    CaseEventVariant,
    CaseSnapshot,
    CaseTaskSnapshot,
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
    ResponseActivityEvent,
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
from tracecat.change_sets.values import cap_jsonable

CASE_KEY = "case"
"""The key of the whole-case snapshot line: ``new`` on create, ``old`` on delete."""

FIXED_FIELDS: dict[str, str] = {
    "status": "status",
    "priority": "priority",
    "severity": "severity",
    "verdict": "verdict",
    "assignee": "assignee_id",
    "summary": "summary",
    "description": "description",
    "payload": "payload",
    "parent": "parent_id",
}
"""Each fixed field's line key, and the ``CaseSnapshot`` key it holds."""

SNAPSHOT_PREFIXES = ("field:", "tag:", "dropdown:")
"""Prefixes of the line keys that hold a ``CaseSnapshot`` value per custom
field, tag or dropdown. With ``FIXED_FIELDS``, the lines ``apply_line`` sets."""


class CaseSnapshotTagDict(TypedDict):
    """JSON representation of a tag entry inside a stored case snapshot."""

    id: str
    ref: str


class CaseSnapshotDropdownDict(TypedDict):
    """JSON representation of a dropdown entry inside a stored case snapshot."""

    ref: str
    option_id: Any


class CaseSnapshotDict(TypedDict, total=False):
    """Mutable JSON snapshot dictionary replayed from change lines."""

    id: Any
    case_number: int | None
    status: Any
    priority: Any
    severity: Any
    verdict: Any
    assignee_id: Any
    parent_id: Any
    case_type_version_id: Any
    summary: Any
    description: Any
    payload: Any
    fields: dict[str, Any]
    tags: list[CaseSnapshotTagDict]
    dropdowns: dict[str, CaseSnapshotDropdownDict]


@dataclass(frozen=True, slots=True)
class ChangeLine:
    """One changed field: its key and its JSON-ready old and new values."""

    field_key: str
    old: Any
    new: Any


def change_lines(event: CaseEventVariant) -> list[ChangeLine]:
    """The change lines an event records; none for events that change nothing.

    Values are converted to JSON and capped with ``cap_jsonable``.
    """
    return [
        ChangeLine(key, _json(old), _json(new)) for key, old, new in _changes(event)
    ]


def created_lines(
    snapshot: CaseSnapshot, field_names: Iterable[str]
) -> list[ChangeLine]:
    """The values a new case's creator set, one line each, with ``old`` null.

    They go with the ``case_created`` event besides its ``case`` snapshot
    line, so a later change to one of these values finds the line it
    supersedes. A fixed field with no value gets no line: null or empty, and
    for priority and severity also ``unknown`` (what the create case action
    sets when they are omitted). Status gets none: moving a case along its
    workflow is progress, not a correction of its creator. The payload gets
    none either, and neither does a custom field the creator did not pass,
    even if it got a default.

    Args:
        snapshot: The case as created.
        field_names: The custom fields the creator passed.
    """
    fixed: dict[str, Any] = {
        "priority": snapshot.priority,
        "severity": snapshot.severity,
        "verdict": snapshot.verdict,
        "assignee": snapshot.assignee_id,
        "summary": snapshot.summary,
        "description": snapshot.description,
    }
    lines = [
        ChangeLine(key, None, _json(value))
        for key, value in fixed.items()
        if value not in (None, "")
        # The create-case action defaults an omitted priority or severity to
        # "unknown"; that is not a value the creator chose.
        and not (
            (key == "priority" and value == CasePriority.UNKNOWN)
            or (key == "severity" and value == CaseSeverity.UNKNOWN)
        )
    ]
    lines.extend(
        ChangeLine(f"field:{name}", None, _json(snapshot.fields[name]))
        for name in field_names
        if snapshot.fields.get(name) is not None
    )
    return lines


def apply_line(
    snapshot: CaseSnapshotDict, field_key: str, value: Any, ref: str | None
) -> None:
    """Set a line's new value on a ``CaseSnapshot`` (as JSON), in place.

    The inverse of how ``change_lines`` writes each key:

    - a fixed field sets its snapshot key (see ``FIXED_FIELDS``);
    - ``field:<ref>`` sets ``fields[ref]``, or leaves it out when null, as
      snapshots leave out empty fields;
    - ``dropdown:<definition_id>`` sets ``dropdowns[definition_id]`` to the
      option ID and the definition's ref;
    - ``tag:<tag_id>`` adds the tag to ``tags`` when true and removes it when
      false, keeping them sorted by ref.

    Tags and dropdowns are matched by ID, so a rename never splits one in two.
    Their ref is ``ref``, the one the line's event recorded; without it, the
    ref the snapshot already had, else the ID. Other keys are ignored.

    Args:
        snapshot: The snapshot to change.
        field_key: The line's key.
        value: The line's new value.
        ref: For a tag or dropdown line, the ref its event recorded.
    """
    match field_key:
        case "status":
            snapshot["status"] = value
            return
        case "priority":
            snapshot["priority"] = value
            return
        case "severity":
            snapshot["severity"] = value
            return
        case "verdict":
            snapshot["verdict"] = value
            return
        case "assignee":
            snapshot["assignee_id"] = value
            return
        case "summary":
            snapshot["summary"] = value
            return
        case "description":
            snapshot["description"] = value
            return
        case "payload":
            snapshot["payload"] = value
            return
        case "parent":
            snapshot["parent_id"] = value
            return
        case _:
            pass
    prefix, _, key = field_key.partition(":")
    match prefix:
        case "field":
            fields = snapshot.setdefault("fields", {})
            if value is None:
                fields.pop(key, None)
            else:
                fields[key] = value
        case "dropdown":
            dropdowns = snapshot.setdefault("dropdowns", {})
            existing = dropdowns.get(key)
            known = existing["ref"] if existing is not None else None
            if value is None:
                # Cleared or its definition deleted: snapshots leave it out.
                dropdowns.pop(key, None)
            else:
                dropdowns[key] = {"ref": ref or known or key, "option_id": value}
        case "tag":
            tags = snapshot.get("tags", [])
            known = next((tag["ref"] for tag in tags if tag["id"] == key), None)
            tags = [tag for tag in tags if tag["id"] != key]
            if value is True:
                tags.append({"id": key, "ref": ref or known or key})
            snapshot["tags"] = sorted(tags, key=lambda tag: tag["ref"])
        case _:
            pass


def _json(value: Any) -> Any:
    return cap_jsonable(value)


def _changes(event: CaseEventVariant) -> list[tuple[str, Any, Any]]:
    match event:
        case CreatedEvent(snapshot=snapshot):
            return [(CASE_KEY, None, snapshot)] if snapshot is not None else []
        case CaseDeletedEvent(snapshot=snapshot):
            return [(CASE_KEY, snapshot, None)]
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
            return [
                (f"task:{task_id}", None, task or {"title": title}),
                *_task_created_fields(task_id, task),
            ]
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
        case CaseViewedEvent() | ResponseActivityEvent():
            return []
        case _:
            assert_never(event)


def _task_created_fields(
    task_id: uuid.UUID, task: CaseTaskSnapshot | None
) -> list[tuple[str, Any, Any]]:
    """The values a new task was created with, one line each, with ``old`` null.

    Later edits use the same keys, so a person's first correction of a task
    an agent created finds the line it replaces. Status is left out (task
    progress isn't a correction) and so is the workflow (its changes are
    recorded as workflow IDs, not the snapshot's UUID); empty values get no
    line.
    """
    if task is None:
        return []
    values: dict[str, Any] = {
        "title": task.title,
        "description": task.description,
        "priority": task.priority,
        "assignee": task.assignee_id,
        "response_action_id": task.response_action_id,
        "default_trigger_values": task.default_trigger_values,
    }
    return [
        (f"task:{task_id}:{name}", None, value)
        for name, value in values.items()
        if value not in (None, "", {})
        # The create task default, like the case's: not a value it chose.
        and not (name == "priority" and value == CasePriority.UNKNOWN)
    ]
