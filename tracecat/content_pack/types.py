"""Domain types for the content pack manifest."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.skill.schemas import SkillName
from tracecat.content_pack.constants import (
    BUILTIN_NAME_PREFIX as BUILTIN_NAME_PREFIX,
)
from tracecat.content_pack.constants import (
    CONTENT_PACK_SOURCE_ID_PREFIX,
)
from tracecat.integrations.enums import IntegrationStatus
from tracecat.response_actions.refs import ResponseActionRef
from tracecat.tables.enums import SqlType

BUILTIN_SLUG_PREFIX = "tc-"
"""Reserved prefix for builtin skill and agent slugs."""


def content_pack_source_id(identity: str) -> str:
    """Return the prefixed ``managed_resource.source_id`` for a pack identity."""
    return f"{CONTENT_PACK_SOURCE_ID_PREFIX}{identity}"


def content_pack_identity_from_source_id(source_id: str) -> str | None:
    """Strip the content-pack prefix from ``source_id``, or return None."""
    if not source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX):
        return None
    identity = source_id.removeprefix(CONTENT_PACK_SOURCE_ID_PREFIX)
    return identity or None


_PACK_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

type PackVersion = tuple[int, int, int]


def parse_pack_version(version: str) -> PackVersion:
    """Parse an ``X.Y.Z`` content-pack version into an integer tuple.

    Raises:
        ValueError: When ``version`` is not ``X.Y.Z`` with integer parts.
    """
    match = _PACK_VERSION_RE.match(version)
    if match is None:
        raise ValueError(f"Invalid content pack version (want X.Y.Z): {version!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True iff ``candidate`` is strictly greater than ``current``."""
    return parse_pack_version(candidate) > parse_pack_version(current)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Category(_Model):
    """A skill category, which is also an agent slot."""

    id: str
    name: str


class SecretAuth(_Model):
    """Auth alternative satisfied by a workspace secret with every key populated."""

    id: str
    name: str
    kind: Literal["secret"]
    secret: str
    keys: list[str] = Field(min_length=1)


class OAuthAuth(_Model):
    """Auth alternative satisfied by a connected OAuth integration."""

    id: str
    name: str
    kind: Literal["oauth"]
    provider_id: str


type AuthAlternative = Annotated[SecretAuth | OAuthAuth, Field(discriminator="kind")]


class SettingKey(_Model):
    """One key of a connection's workspace variable."""

    key: str
    name: str
    required: bool = Field(default=True)
    placeholder: str | None = Field(default=None)


class ConnectionSettings(_Model):
    """Tool-specific settings, stored as ``VARS.<variable>.<key>``."""

    variable: str
    keys: list[SettingKey] = Field(min_length=1)


class Connection(_Model):
    """One vendor: its auth alternatives plus its required settings."""

    id: str
    name: str
    category: str
    namespace: str
    """Registry namespace of the vendor's actions, e.g. ``tools.okta``."""
    auth: list[AuthAlternative] = Field(min_length=1)
    settings: ConnectionSettings | None = Field(default=None)


class ContentPackSkill(_Model):
    """A builtin skill from the bundled skill library."""

    slug: SkillName
    title: str | None = Field(default=None)
    """Display name on pack surfaces; the skill itself keeps its slug."""
    category: str
    connection: str


class AgentSlot(_Model):
    """A skill category an agent uses; required slots gate availability."""

    category: str
    required: bool


class ContentPackAgent(_Model):
    """A builtin agent preset."""

    slug: str
    name: str
    description: str
    instructions: str
    starter_prompt: str = Field(min_length=1)
    slots: list[AgentSlot] = Field(min_length=1)


class WaivedConnectionRequirement(_Model):
    """A derived workflow connection explicitly waived with a documented reason."""

    connection: str
    reason: str = Field(min_length=1)


class ContentPackWorkflow(_Model):
    """A builtin workflow and the connections it requires (all of them)."""

    alias: str
    title: str
    description: str = ""
    requires: list[str]
    writes_tables: list[str] = Field(default_factory=list)
    waived_requires: list[WaivedConnectionRequirement] = Field(default_factory=list)
    extra_requires: list[str] = Field(default_factory=list)
    optional_branch_overrides: list[str] = Field(default_factory=list)
    dynamic_child_overrides: list[str] = Field(default_factory=list)


class ContentPackResponseAction(_Model):
    """A builtin response action backed by packaged workflow aliases."""

    ref: ResponseActionRef


class ContentPackHypothesisCard(_Model):
    """A builtin known-hypothesis card for case triage. Cards are static."""

    slug: str


class ContentPackTableColumn(_Model):
    name: str
    type: SqlType
    unique: bool = False


class ContentPackTable(_Model):
    """A builtin table. Tables are static: always present, no dependencies."""

    name: str
    description: str
    columns: list[ContentPackTableColumn] = Field(min_length=1)


class ContentPackManifest(_Model):
    """The content pack: a dependency graph rooted at connections."""

    version: str
    categories: list[Category]
    connections: list[Connection]
    skills: list[ContentPackSkill]
    agents: list[ContentPackAgent]
    workflows: list[ContentPackWorkflow]
    response_actions: list[ContentPackResponseAction] = Field(default_factory=list)
    hypothesis_cards: list[ContentPackHypothesisCard] = Field(default_factory=list)
    tables: list[ContentPackTable]


class WorkflowScheduleStatus(StrEnum):
    """Online state of a schedule attached to a built-in workflow."""

    ONLINE = "online"
    OFFLINE = "offline"


class ConnectionStatus(StrEnum):
    """Computed state of a connection."""

    CONNECTED = "connected"
    """One auth alternative is complete and required settings are set."""
    INCOMPLETE = "incomplete"
    """Something is saved, but not enough to connect."""
    NOT_CONNECTED = "not_connected"
    """Nothing is saved."""


class ModelUnavailableReason(StrEnum):
    """Why builtin agents can't use the default model."""

    NO_DEFAULT = "no_default"
    NOT_ENABLED = "not_enabled"
    NO_CREDENTIALS = "no_credentials"


class ContentPackErrorCode(StrEnum):
    """Machine-readable error codes raised by content-pack services."""

    DISABLED = "content_pack_disabled"
    MANAGED_WORKSPACE_CONFLICT = "content_pack_managed_workspace_conflict"
    NAME_COLLISION = "content_pack_name_collision"
    BUILTIN_AGENT_UNAVAILABLE = "builtin_agent_unavailable"


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    """What the workspace has saved, read once per status computation."""

    populated_secret_keys: Mapping[str, frozenset[str]]
    """Secret name to the keys that hold a non-empty value (``default`` env)."""
    connected_oauth_providers: frozenset[str]
    """OAuth providers with a connected integration in the workspace."""
    set_variable_keys: Mapping[str, frozenset[str]]
    """Variable name to the keys that hold a non-empty value (``default`` env)."""


@dataclass(frozen=True, slots=True)
class SavedCredentials:
    """Saved credentials and settings loaded for a content-pack connection test."""

    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)
    settings: Mapping[str, str] = field(default_factory=dict)
    oauth_token: str | None = field(default=None, repr=False)
    has_external_secret: bool = False


@dataclass(frozen=True, slots=True)
class OAuthIntegrationFingerprint:
    """Digest inputs for one persisted OAuth integration row."""

    integration_id: str
    status: IntegrationStatus
    expires_at: datetime | None
    access_token_digest: bytes


class WorkflowDependencyErrorCode(StrEnum):
    """Machine-readable categories for content-pack workflow dependency diagnostics."""

    UNKNOWN_ACTION = "unknown_action"
    UNOWNED_SECRET = "unowned_secret"
    AMBIGUOUS_SECRET = "ambiguous_secret"
    INVALID_DEPENDS_ON = "invalid_depends_on"
    DEPENDS_ON_CYCLE = "depends_on_cycle"
    INVALID_EXPRESSION = "invalid_expression"
    NON_UPSTREAM_REF = "non_upstream_ref"
    MISSING_WORKFLOW_SPEC = "missing_workflow_spec"
    FORBIDDEN_ENVIRONMENT = "forbidden_environment"
    DYNAMIC_CHILD_OVERRIDE_REQUIRED = "dynamic_child_override_required"
    CHILD_WORKFLOW_CYCLE = "child_workflow_cycle"
    MISSING_CHILD_WORKFLOW = "missing_child_workflow"
    CONDITIONAL_ONLY_CONNECTION = "conditional_only_connection"
    STALE_WAIVER = "stale_waiver"
    REDUNDANT_EXTRA = "redundant_extra"
    UNDECLARED_EXTRA = "undeclared_extra"
    INVALID_OPTIONAL_OVERRIDE = "invalid_optional_override"
    UNDECLARED_CONNECTION = "undeclared_connection"
    NOT_DERIVED_CONNECTION = "not_derived_connection"
    REQUIRES_DRIFT = "requires_drift"


@dataclass(frozen=True, slots=True)
class WorkflowDependencyDiagnostic:
    """One structured workflow dependency diagnostic."""

    code: WorkflowDependencyErrorCode
    message: str


@dataclass(frozen=True, slots=True)
class RegistryTemplateSummary:
    """Dependency-relevant fields extracted from one registry YAML template."""

    secrets: frozenset[str] = frozenset()
    oauth_provider_ids: frozenset[str] = frozenset()
    step_actions: tuple[str, ...] = ()


class TemplateDefinitionSpec(BaseModel):
    """Subset of a registry YAML template definition inspected for dependencies."""

    model_config = ConfigDict(extra="ignore")

    namespace: str
    name: str
    secrets: list[object] | None = Field(default=None)
    steps: list[object] | None = Field(default=None)
    returns: object = Field(default=None)


class TemplateFileSpec(BaseModel):
    """Top-level wrapper for a registry YAML template file."""

    model_config = ConfigDict(extra="ignore")

    definition: TemplateDefinitionSpec


@runtime_checkable
class PackageModule(Protocol):
    """Structural protocol for Python package modules exposing ``__path__``."""

    __path__: Iterable[str]


@runtime_checkable
class NamedSecret(Protocol):
    """Structural protocol for secret declarations exposing a ``name`` attribute."""

    name: object


@dataclass(frozen=True, slots=True)
class UdfMetadata:
    """Dependency-relevant metadata read from a Python registry UDF."""

    action_key: str
    secret_names: frozenset[str]
