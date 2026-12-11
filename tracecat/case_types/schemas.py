from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from tracecat.case_types.expressions import (
    CaseTypeExpressionError,
    ExpressionKind,
    parse_references,
)
from tracecat.cases.enums import CasePriority
from tracecat.cases.schemas import (
    CASE_TYPE_ICON_COLOR_DOC,
    CASE_TYPE_ICON_DOC,
    CASE_TYPE_NAME_MAX_LENGTH,
    DEFAULT_CASE_TYPE,
    CaseFieldReadMinimal,
    CaseTypeIcon,
    CaseTypeIconColor,
)
from tracecat.core.schemas import Schema
from tracecat.response_actions.refs import ResponseActionIdentifier

DEFAULT_CASE_TYPE_REF = DEFAULT_CASE_TYPE.ref
"""Ref reported for a case with no case type. No row is stored for it."""

MAX_FIELDS = 200
MAX_TABLES = 20
MAX_TASK_GROUPS = 50
MAX_TASKS = 100
"""Tasks in one case type, counted across its groups."""

_REF_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
_IDENTIFIER_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


def _check_text(text: str, *, allow_tables: bool) -> str:
    try:
        parse_references(text, allow_tables=allow_tables)
    except CaseTypeExpressionError as e:
        raise ValueError(str(e)) from e
    return text


class CaseTypeTask(Schema):
    """A task every case of the type is created with."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="May hold ${{ case.fields.<field> }} expressions.",
    )
    description: str | None = Field(
        default=None,
        max_length=1000,
        description=(
            "Markdown. May hold ${{ case.fields.<field> }} and "
            "${{ case.tables.<table> }} expressions."
        ),
    )
    priority: CasePriority = Field(default=CasePriority.UNKNOWN)
    response_action: ResponseActionIdentifier | None = Field(
        default=None,
        description=(
            "Ref or ID of the response action the task runs. A saved "
            "definition reads back with the ref."
        ),
    )
    args: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Static inputs for the response action. Expressions are not rendered here."
        ),
    )

    @field_validator("title")
    @classmethod
    def check_title(cls, value: str) -> str:
        return _check_text(value, allow_tables=False)

    @field_validator("description")
    @classmethod
    def check_description(cls, value: str | None) -> str | None:
        return None if value is None else _check_text(value, allow_tables=True)

    @model_validator(mode="after")
    def args_need_response_action(self) -> Self:
        if self.args and self.response_action is None:
            raise ValueError("args requires a response_action")
        return self


class CaseTypeTaskGroup(Schema):
    """A titled, ordered group of tasks."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="May hold ${{ case.fields.<field> }} expressions.",
    )
    tasks: list[CaseTypeTask] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def check_title(cls, value: str) -> str:
        return _check_text(value, allow_tables=False)


class CaseTypeDefinition(Schema):
    """What one version of a case type defines."""

    model_config = ConfigDict(extra="forbid")

    fields: list[str] = Field(
        default_factory=list,
        max_length=MAX_FIELDS,
        description="IDs of the custom fields a case of this type has.",
    )
    tables: list[str] = Field(
        default_factory=list,
        max_length=MAX_TABLES,
        description="Names of the tables always shown on the case, even with no rows.",
    )
    task_groups: list[CaseTypeTaskGroup] = Field(
        default_factory=list, max_length=MAX_TASK_GROUPS
    )
    tasks: list[CaseTypeTask] = Field(
        default_factory=list, description="Tasks outside any group, after the groups."
    )

    @field_validator("fields", "tables")
    @classmethod
    def unique_identifiers(cls, value: list[str]) -> list[str]:
        for name in value:
            if re.match(_IDENTIFIER_PATTERN, name) is None:
                raise ValueError(f"{name!r} is not a valid name")
        if len(set(value)) != len(value):
            raise ValueError("Names must be unique")
        return value

    @model_validator(mode="after")
    def check_references(self) -> Self:
        """Expressions may only name this type's own fields and tables."""
        if len(self.ordered_tasks()) > MAX_TASKS:
            raise ValueError(f"A case type has at most {MAX_TASKS} tasks")
        fields, tables = set(self.fields), set(self.tables)
        texts = [group.title for group in self.task_groups]
        for task in self.ordered_tasks():
            texts.append(task.title)
            if task.description is not None:
                texts.append(task.description)
        for text in texts:
            for reference in parse_references(text, allow_tables=True):
                known = fields if reference.kind is ExpressionKind.FIELD else tables
                if reference.name not in known:
                    raise ValueError(
                        f"'{reference.path}' is not in this case type's "
                        f"{reference.kind.value}"
                    )
        return self

    def ordered_tasks(self) -> list[CaseTypeTask]:
        """Every task in display order; a task's index here is its position."""
        grouped = [task for group in self.task_groups for task in group.tasks]
        return [*grouped, *self.tasks]

    def group_index_of(self, position: int) -> int | None:
        """Index of the group holding the task at ``position``, if grouped."""
        offset = 0
        for index, group in enumerate(self.task_groups):
            offset += len(group.tasks)
            if position < offset:
                return index
        return None

    def response_actions(self) -> set[uuid.UUID | str]:
        """Refs and IDs of the response actions the tasks name."""
        return {
            task.response_action
            for task in self.ordered_tasks()
            if task.response_action is not None
        }

    def response_action_ids(self) -> set[uuid.UUID]:
        """IDs the tasks name. A stored definition names every one by ID."""
        return {
            identifier
            for identifier in self.response_actions()
            if isinstance(identifier, uuid.UUID)
        }

    def with_response_actions(
        self, names: Mapping[uuid.UUID | str, uuid.UUID | str]
    ) -> CaseTypeDefinition:
        """Return a copy whose tasks name their response actions by ``names``.

        A response action missing from ``names`` keeps the name it has.
        """

        def rename(task: CaseTypeTask) -> CaseTypeTask:
            if task.response_action is None:
                return task
            name = names.get(task.response_action, task.response_action)
            return task.model_copy(update={"response_action": name})

        return self.model_copy(
            update={
                "task_groups": [
                    group.model_copy(
                        update={"tasks": [rename(task) for task in group.tasks]}
                    )
                    for group in self.task_groups
                ],
                "tasks": [rename(task) for task in self.tasks],
            }
        )


class CaseTypeCreate(Schema):
    ref: str = Field(
        ...,
        pattern=_REF_PATTERN,
        description="Immutable slug used to create cases of this type.",
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=CASE_TYPE_NAME_MAX_LENGTH,
        description="Display name.",
    )
    description: str | None = Field(default=None, max_length=5000)
    icon: CaseTypeIcon | None = Field(default=None, description=CASE_TYPE_ICON_DOC)
    icon_color: CaseTypeIconColor | None = Field(
        default=None, description=CASE_TYPE_ICON_COLOR_DOC
    )
    definition: CaseTypeDefinition = Field(default_factory=CaseTypeDefinition)

    @field_validator("ref")
    @classmethod
    def not_reserved(cls, value: str) -> str:
        if value == DEFAULT_CASE_TYPE_REF:
            raise ValueError(f"{DEFAULT_CASE_TYPE_REF!r} is reserved")
        return value


class CaseTypeUpdate(Schema):
    name: str | None = Field(
        default=None, min_length=1, max_length=CASE_TYPE_NAME_MAX_LENGTH
    )
    description: str | None = Field(default=None, max_length=5000)
    icon: CaseTypeIcon | None = Field(
        default=None, description=CASE_TYPE_ICON_DOC + " Null clears it."
    )
    icon_color: CaseTypeIconColor | None = Field(
        default=None, description=CASE_TYPE_ICON_COLOR_DOC + " Null clears it."
    )
    definition: CaseTypeDefinition | None = Field(
        default=None,
        description=(
            "A definition that differs from the latest version creates a new "
            "version. Existing cases keep the version they were created with."
        ),
    )


class CaseTypeReadMinimal(Schema):
    id: uuid.UUID | None = Field(description="Null for the default type.")
    ref: str
    name: str
    description: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    version: int = Field(description="Latest version; new cases are created with it.")
    case_count: int | None = Field(
        default=None, description="Cases of this type, across its versions."
    )
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CaseTypeRead(CaseTypeReadMinimal):
    """One version of a case type with the field definitions it allows."""

    version: int = Field(description="The version this definition belongs to.")
    latest_version: int
    definition: CaseTypeDefinition
    eligible_fields: list[CaseFieldReadMinimal] = Field(
        description=(
            "Definitions of the custom fields a case of this type can set. The "
            "default type allows every field."
        )
    )


class CaseTypePreviewCreate(Schema):
    """Render a saved case type or an unsaved definition.

    Give exactly one of ``ref`` or ``definition``.
    """

    ref: str | None = Field(default=None, description="A saved case type to render.")
    version: int | None = Field(
        default=None, description="Version of the saved type. Defaults to the latest."
    )
    definition: CaseTypeDefinition | None = Field(
        default=None, description="An unsaved definition to render."
    )
    case_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Render with this case's field and linked table values. Without it, "
            "each expression renders as a {name} placeholder."
        ),
    )

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if (self.ref is None) == (self.definition is None):
            raise ValueError("Give exactly one of ref or definition")
        if self.version is not None and self.ref is None:
            raise ValueError("version requires ref")
        return self


class PreviewExpression(Schema):
    expression: str = Field(description="For example case.fields.sender_domain.")
    kind: ExpressionKind
    name: str
    resolved: bool = Field(
        description="False when no case was given or the case has no value for it."
    )


class PreviewText(Schema):
    raw: str
    rendered: str
    expressions: list[PreviewExpression]


class CaseTypeTaskPreview(Schema):
    position: int
    title: PreviewText
    description: PreviewText | None = None
    priority: CasePriority
    response_action: uuid.UUID | str | None = Field(
        default=None,
        description="Ref of the response action the task runs.",
    )
    response_action_id: uuid.UUID | None = Field(
        default=None,
        description="ID of that response action. Null when it does not exist.",
    )


class CaseTypeTaskGroupPreview(Schema):
    title: PreviewText
    tasks: list[CaseTypeTaskPreview]


class CaseTypeProblem(Schema):
    """A reference in a definition that does not exist in the workspace."""

    message: str
    path: list[str | int] = Field(
        description="Where it is in the definition, e.g. ['tasks', 0, 'response_action']."
    )


class CaseTypePreviewRead(Schema):
    case_id: uuid.UUID | None = None
    fields: list[str]
    tables: list[str]
    task_groups: list[CaseTypeTaskGroupPreview]
    tasks: list[CaseTypeTaskPreview]
    problems: list[CaseTypeProblem] = Field(
        description=(
            "References that do not exist in the workspace: unknown fields, "
            "tables or response actions. Empty when the type can be saved."
        )
    )
