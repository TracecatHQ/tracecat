from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Self

from pydantic import Field, StringConstraints, field_validator, model_validator

from tracecat.core.schemas import Schema
from tracecat.dsl.schemas import TriggerInputs
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowIDShort, WorkflowUUID
from tracecat.response_actions.enums import D3FENDTactic, ResponseActionKind

D3FEND_TECHNIQUE_ID_PATTERN = r"^D3-[A-Z0-9]+$"
D3FEND_TECHNIQUE_ID_MAX_LENGTH = 16
D3FEND_TECHNIQUES_MAX_ITEMS = 50

D3FENDTechniqueID = Annotated[
    str,
    StringConstraints(
        pattern=D3FEND_TECHNIQUE_ID_PATTERN,
        max_length=D3FEND_TECHNIQUE_ID_MAX_LENGTH,
    ),
]
"""A MITRE D3FEND technique ID such as `D3-NI`."""

_D3FEND_TECHNIQUES_DESCRIPTION = (
    "MITRE D3FEND technique IDs this response action implements, for example "
    "`D3-NI` (Network Isolation). IDs must be in the bundled D3FEND catalog."
)

ResponseActionIcon = Annotated[
    str,
    StringConstraints(
        max_length=255, pattern=r"^(lucide:[a-z0-9-]+|logo:[a-z0-9_.]+)$"
    ),
]
"""`lucide:<icon name>`, or `logo:<icon key>` such as `logo:tools.slack`."""

ResponseActionIconColor = Annotated[
    str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")
]

_ICON_DESCRIPTION = (
    "Custom icon for a workflow: `lucide:<icon name>` (for example "
    "`lucide:shield-check`) or `logo:<icon key>` (for example `logo:tools.slack`)."
)
_ICON_COLOR_DESCRIPTION = "Hex color such as `#ef4444`. Applies to `lucide:` icons."


LUCIDE_ICON_PREFIX = "lucide:"

ResponseActionTitle = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
ResponseActionDescription = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=2000)
]
_TITLE_DESCRIPTION = (
    "Display title. Defaults to the title of the workflow or registry action."
)
_DESCRIPTION_DESCRIPTION = (
    "Description. Defaults to the description of the workflow or registry action."
)


class D3FENDTechniqueRead(Schema):
    """A MITRE D3FEND technique, resolved from the bundled catalog."""

    id: str = Field(..., description="D3FEND technique ID, for example `D3-NI`.")
    name: str | None = Field(
        default=None,
        description="Technique name. Null when the ID is not in the bundled catalog.",
    )
    tactic: D3FENDTactic | None = Field(
        default=None,
        description="The D3FEND tactic the technique belongs to.",
    )
    parent_id: str | None = Field(
        default=None, description="ID of the parent technique, if any."
    )
    url: str | None = Field(default=None, description="D3FEND reference page.")


class D3FENDCatalogRead(Schema):
    """The MITRE D3FEND techniques bundled with Tracecat."""

    version: str = Field(..., description="D3FEND release, for example `1.6.0`.")
    techniques: list[D3FENDTechniqueRead] = Field(
        ..., description="Techniques in D3FEND matrix order."
    )


class ResponseActionRead(Schema):
    """A workflow or registry action that case tasks and comment commands may run."""

    id: uuid.UUID
    kind: ResponseActionKind
    title: str
    description: str | None = None
    workflow_id: WorkflowIDShort | None = None
    workflow_alias: str | None = None
    workflow_published: bool | None = Field(
        default=None,
        description="Whether the workflow has a published version. Null for actions.",
    )
    action_name: str | None = None
    action_type: str | None = Field(
        default=None, description="`udf` or `template`. Null for workflows."
    )
    action_group: str | None = None
    available: bool = Field(
        default=True,
        description="False when the action is no longer in the registry.",
    )
    args: dict[str, Any] | None = None
    icon: str | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: str | None = Field(default=None, description=_ICON_COLOR_DESCRIPTION)
    d3fend_techniques: list[D3FENDTechniqueRead] = Field(
        default_factory=list,
        description="MITRE D3FEND techniques this response action implements.",
    )
    task_count: int = Field(default=0, description="Case tasks that use it.")
    created_at: datetime
    updated_at: datetime

    @field_validator("workflow_id", mode="before")
    @classmethod
    def convert_workflow_id(cls, v: AnyWorkflowID | None) -> WorkflowIDShort | None:
        if v is None:
            return None
        return WorkflowUUID.new(v).short()


class ResponseActionCreate(Schema):
    """Add a workflow or a registry action to the workspace's response actions."""

    workflow_id: AnyWorkflowID | None = Field(default=None)
    action_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Registry action name, for example `tools.slack.post_message`.",
    )
    args: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Inputs the response action runs with. For an action they are its "
            "arguments, and values may be expressions over `TRIGGER`, the "
            "inputs the task or comment runs it with. For a workflow they are "
            "the base of its trigger payload."
        ),
    )
    title: ResponseActionTitle | None = Field(
        default=None, description=_TITLE_DESCRIPTION
    )
    description: ResponseActionDescription | None = Field(
        default=None, description=_DESCRIPTION_DESCRIPTION
    )
    icon: ResponseActionIcon | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description=_ICON_COLOR_DESCRIPTION
    )
    d3fend_techniques: list[D3FENDTechniqueID] | None = Field(
        default=None,
        max_length=D3FEND_TECHNIQUES_MAX_ITEMS,
        description=_D3FEND_TECHNIQUES_DESCRIPTION,
    )

    @model_validator(mode="after")
    def exactly_one_target(self) -> Self:
        if (self.workflow_id is None) == (self.action_name is None):
            raise ValueError("Provide exactly one of workflow_id or action_name")
        if self.icon is not None and self.workflow_id is None:
            raise ValueError("A custom icon applies to workflows only")
        if self.icon_color is not None and not (self.icon or "").startswith(
            LUCIDE_ICON_PREFIX
        ):
            raise ValueError("icon_color applies to lucide icons only")
        return self


class ResponseActionUpdate(Schema):
    """Fields left out of the request keep their current value."""

    title: ResponseActionTitle | None = Field(
        default=None,
        description=_TITLE_DESCRIPTION + " Null restores the default.",
    )
    description: ResponseActionDescription | None = Field(
        default=None,
        description=_DESCRIPTION_DESCRIPTION + " Null restores the default.",
    )
    args: dict[str, Any] | None = Field(default=None)
    icon: ResponseActionIcon | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description=_ICON_COLOR_DESCRIPTION
    )
    d3fend_techniques: list[D3FENDTechniqueID] | None = Field(
        default=None,
        max_length=D3FEND_TECHNIQUES_MAX_ITEMS,
        description=_D3FEND_TECHNIQUES_DESCRIPTION
        + " Replaces the current list; null or an empty list clears it.",
    )


class ResponseActionRunCreate(Schema):
    inputs: TriggerInputs | None = Field(default=None)
    case_task_id: uuid.UUID | None = Field(
        default=None,
        description="Case task that started this run; the run is listed under it.",
    )
