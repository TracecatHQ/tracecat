from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Self

from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from tracecat.core.schemas import Schema
from tracecat.dsl.schemas import TriggerInputs
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowIDShort, WorkflowUUID
from tracecat.response_actions.enums import DefendTactic, ResponseActionKind
from tracecat.response_actions.refs import (
    ResponseActionRef,
    looks_like_uuid,
)

DEFEND_TECHNIQUE_ID_PATTERN = r"^D3-[A-Z0-9]+$"
DEFEND_TECHNIQUE_ID_MAX_LENGTH = 16
DEFEND_TECHNIQUES_MAX_ITEMS = 50

DefendTechniqueID = Annotated[
    str,
    StringConstraints(
        pattern=DEFEND_TECHNIQUE_ID_PATTERN,
        max_length=DEFEND_TECHNIQUE_ID_MAX_LENGTH,
    ),
]
"""A MITRE D3FEND technique ID such as `D3-NI`."""

_CLASSIFICATION_DESCRIPTION = (
    "Security framework IDs this response action maps to, one list per "
    'framework, for example `{"defend": ["D3-NI"]}`.'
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
_REF_DESCRIPTION = (
    "Slug that case types, case tasks and API calls name the response action "
    "by, for example `isolate_host`. Unique in the workspace."
)
_DESCRIPTION_DESCRIPTION = (
    "Description. Defaults to the description of the workflow or registry action."
)
_REVERT_DESCRIPTION = (
    "The workflow, registry action or agent that undoes a run of this "
    "response action, and the arguments or prompt it is called with. They "
    "may be expressions over the run being reverted: `TRIGGER` is what it "
    "was started with and `RUN.result` is what it returned, for example "
    "`${{ RUN.result.snapshot_id }}`. A run of an agent returns the agent's "
    "answer under `RUN.result.output`. A workflow with no arguments starts "
    "with the reverted run's inputs."
)
_CHECK_DESCRIPTION = (
    "The workflow, registry action or agent that checks a run of this "
    "response action, before it starts or after it finished, and the "
    "arguments or prompt it is called with. They may read the inputs of the "
    "run from `TRIGGER` and, when the check is started from a finished run, "
    "what it returned from `RUN.result`. `RUN.result` is empty before the "
    "run, so fall back to the inputs, for example "
    "`${{ RUN.result.snapshot_id || TRIGGER.snapshot_id }}`. A workflow "
    "with no arguments starts with the inputs of the run."
)
_AGENT_DESCRIPTION = (
    "Slug of the agent to run, for example `rds-operator`. The agent keeps "
    "its own instructions, skills, tools and tool approvals."
)
_PROMPT_DESCRIPTION = "What the agent is asked to do. Required with `agent`."

AgentSlug = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
ResponseActionPrompt = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)
]


def _check_target(
    workflow_id: AnyWorkflowID | None,
    action_name: str | None,
    agent: str | None,
    prompt: str | None,
    args: dict[str, Any] | None,
) -> None:
    targets = [workflow_id, action_name, agent]
    if sum(target is not None for target in targets) != 1:
        raise ValueError("Provide exactly one of workflow_id, action_name or agent")
    if agent is None and prompt is not None:
        raise ValueError("prompt applies to an agent only")
    if agent is not None:
        if prompt is None:
            raise ValueError("An agent needs a prompt")
        if args:
            raise ValueError("An agent takes a prompt, not args")


def _check_ref(value: str | None) -> str | None:
    # An identifier is read as an ID first, so such a ref could not be looked up
    if value is not None and looks_like_uuid(value):
        raise ValueError("ref must not be a UUID")
    return value


class DefendTechniqueRead(Schema):
    """A MITRE D3FEND technique, resolved from the bundled catalog."""

    id: str = Field(..., description="D3FEND technique ID, for example `D3-NI`.")
    name: str | None = Field(
        default=None,
        description="Technique name. Null when the ID is not in the bundled catalog.",
    )
    tactic: DefendTactic | None = Field(
        default=None,
        description="The D3FEND tactic the technique belongs to.",
    )
    parent_id: str | None = Field(
        default=None, description="ID of the parent technique, if any."
    )
    url: str | None = Field(default=None, description="D3FEND reference page.")


class DefendCatalogRead(Schema):
    """The MITRE D3FEND techniques bundled with Tracecat."""

    version: str = Field(..., description="D3FEND release, for example `1.6.0`.")
    techniques: list[DefendTechniqueRead] = Field(
        ..., description="Techniques in D3FEND matrix order."
    )


class ResponseActionClassification(Schema):
    """Security framework IDs a response action maps to, one list per framework.

    Only IDs are stored. Names and groupings come from the catalogs bundled
    with Tracecat.
    """

    model_config = ConfigDict(extra="forbid")

    defend: list[DefendTechniqueID] | None = Field(
        default=None,
        max_length=DEFEND_TECHNIQUES_MAX_ITEMS,
        description=(
            "MITRE D3FEND technique IDs it implements, for example `D3-NI` "
            "(Network Isolation)."
        ),
    )

    @field_validator("defend")
    @classmethod
    def normalize_ids(cls, value: list[str] | None) -> list[str] | None:
        """Sort and deduplicate so stored lists and YAML diffs stay stable."""
        return sorted(set(value)) if value else None


class ResponseActionClassificationRead(Schema):
    """A response action's framework mappings, resolved from the bundled catalogs."""

    defend: list[DefendTechniqueRead] = Field(
        default_factory=list,
        description="MITRE D3FEND techniques this response action implements.",
    )


class ResponseActionCall(Schema):
    """A workflow, registry action or agent to call, and what to call it with."""

    workflow_id: AnyWorkflowID | None = Field(
        default=None, description="Workflow to run."
    )
    action_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Registry action to run, for example `core.http_request`.",
    )
    agent: AgentSlug | None = Field(default=None, description=_AGENT_DESCRIPTION)
    prompt: ResponseActionPrompt | None = Field(
        default=None, description=_PROMPT_DESCRIPTION
    )
    args: dict[str, Any] | None = Field(
        default=None,
        description="An action's arguments, or a workflow's trigger inputs.",
    )

    @model_validator(mode="after")
    def exactly_one_target(self) -> Self:
        _check_target(
            self.workflow_id, self.action_name, self.agent, self.prompt, self.args
        )
        return self


class ResponseActionCallRead(Schema):
    workflow_id: WorkflowIDShort | None = None
    workflow_alias: str | None = None
    workflow_title: str | None = None
    action_name: str | None = None
    agent: str | None = Field(
        default=None,
        description="Slug of the agent. Null when the agent was deleted.",
    )
    agent_preset_id: uuid.UUID | None = None
    agent_name: str | None = None
    prompt: str | None = None
    args: dict[str, Any] | None = None

    @field_validator("workflow_id", mode="before")
    @classmethod
    def convert_workflow_id(cls, v: AnyWorkflowID | None) -> WorkflowIDShort | None:
        if v is None:
            return None
        return WorkflowUUID.new(v).short()


class ResponseActionRead(Schema):
    """A workflow, registry action or agent that case tasks and comment commands may run."""

    id: uuid.UUID
    ref: str = Field(..., description=_REF_DESCRIPTION)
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
        description=(
            "False when the action is no longer in the registry, or the agent "
            "was deleted."
        ),
    )
    agent: str | None = Field(
        default=None, description="Slug of the agent. Null unless it runs an agent."
    )
    agent_preset_id: uuid.UUID | None = None
    agent_name: str | None = None
    prompt: str | None = Field(
        default=None, description="What the agent is asked to do."
    )
    args: dict[str, Any] | None = None
    icon: str | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: str | None = Field(default=None, description=_ICON_COLOR_DESCRIPTION)
    classification: ResponseActionClassificationRead = Field(
        default_factory=ResponseActionClassificationRead,
        description="Security framework mappings, resolved to names.",
    )
    revert: ResponseActionCallRead | None = Field(
        default=None, description=_REVERT_DESCRIPTION + " Null when it has none."
    )
    check: ResponseActionCallRead | None = Field(
        default=None, description=_CHECK_DESCRIPTION + " Null when it has none."
    )
    revertible: bool = Field(
        default=False,
        description="Whether it has a revert workflow, action or agent.",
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
    """Add a workflow, a registry action or an agent to the workspace's response actions."""

    workflow_id: AnyWorkflowID | None = Field(default=None)
    action_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Registry action name, for example `tools.slack.post_message`.",
    )
    agent: AgentSlug | None = Field(default=None, description=_AGENT_DESCRIPTION)
    prompt: ResponseActionPrompt | None = Field(
        default=None,
        description=_PROMPT_DESCRIPTION
        + " It may read the inputs the task or comment runs it with from "
        "`TRIGGER`, for example `${{ TRIGGER.host }}`.",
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
    ref: ResponseActionRef | None = Field(
        default=None,
        description=_REF_DESCRIPTION
        + " Defaults to one built from the workflow's alias or the title.",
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
    classification: ResponseActionClassification | None = Field(
        default=None,
        description=_CLASSIFICATION_DESCRIPTION
        + " D3FEND IDs must be in the bundled catalog.",
    )
    revert: ResponseActionCall | None = Field(
        default=None, description=_REVERT_DESCRIPTION
    )
    check: ResponseActionCall | None = Field(
        default=None, description=_CHECK_DESCRIPTION
    )

    @field_validator("ref")
    @classmethod
    def ref_is_not_an_id(cls, value: str | None) -> str | None:
        return _check_ref(value)

    @model_validator(mode="after")
    def exactly_one_target(self) -> Self:
        _check_target(
            self.workflow_id, self.action_name, self.agent, self.prompt, self.args
        )
        if self.icon is not None and self.workflow_id is None:
            raise ValueError("A custom icon applies to workflows only")
        if self.icon_color is not None and not (self.icon or "").startswith(
            LUCIDE_ICON_PREFIX
        ):
            raise ValueError("icon_color applies to lucide icons only")
        return self


class ResponseActionUpdate(Schema):
    """Fields left out of the request keep their current value."""

    ref: ResponseActionRef | None = Field(
        default=None,
        description=_REF_DESCRIPTION
        + " Changing it fails with 409 while a case type or case task uses "
        "the response action.",
    )
    title: ResponseActionTitle | None = Field(
        default=None,
        description=_TITLE_DESCRIPTION + " Null restores the default.",
    )
    description: ResponseActionDescription | None = Field(
        default=None,
        description=_DESCRIPTION_DESCRIPTION + " Null restores the default.",
    )
    args: dict[str, Any] | None = Field(default=None)
    agent: AgentSlug | None = Field(
        default=None,
        description=_AGENT_DESCRIPTION + " Applies to a response action that "
        "runs an agent.",
    )
    prompt: ResponseActionPrompt | None = Field(
        default=None,
        description=_PROMPT_DESCRIPTION.removesuffix(" Required with `agent`.")
        + " Applies to a response action that runs an agent.",
    )
    icon: ResponseActionIcon | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description=_ICON_COLOR_DESCRIPTION
    )
    classification: ResponseActionClassification | None = Field(
        default=None,
        description=_CLASSIFICATION_DESCRIPTION
        + " Each framework that is set replaces its current list, and null or "
        "an empty list clears it. Frameworks left out keep their value. Null "
        "clears every framework.",
    )
    revert: ResponseActionCall | None = Field(
        default=None,
        description=_REVERT_DESCRIPTION
        + " Replaces the current one as a whole. Null removes it.",
    )
    check: ResponseActionCall | None = Field(
        default=None,
        description=_CHECK_DESCRIPTION
        + " Replaces the current one as a whole. Null removes it.",
    )

    @field_validator("ref")
    @classmethod
    def ref_is_not_an_id(cls, value: str | None) -> str | None:
        return _check_ref(value)


class ResponseActionRevertRunCreate(Schema):
    wf_exec_id: str = Field(
        ...,
        description=(
            "Completed run to revert. It must be a run of a response action "
            "that has a revert."
        ),
    )


class ResponseActionRunCreate(Schema):
    inputs: TriggerInputs | None = Field(default=None)
    case_task_id: uuid.UUID | None = Field(
        default=None,
        description="Case task that started this run; the run is listed under it.",
    )


class ResponseActionCheckRunCreate(ResponseActionRunCreate):
    wf_exec_id: str | None = Field(
        default=None,
        description=(
            "Completed run of this response action to check. The check reads "
            "its inputs from `TRIGGER` and what it returned from `RUN.result`, "
            "and is listed under the case task the run was started from. "
            "Leave out to check a run before it starts, with `inputs`."
        ),
    )

    @model_validator(mode="after")
    def run_or_inputs(self) -> Self:
        if self.wf_exec_id is not None and (
            self.inputs is not None or self.case_task_id is not None
        ):
            raise ValueError(
                "wf_exec_id cannot be combined with inputs or case_task_id: "
                "the check reads the inputs and the case task of that run"
            )
        return self
