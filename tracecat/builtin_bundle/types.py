"""Domain types for the builtin bundle manifest."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.skill.schemas import SkillName
from tracecat.tables.enums import SqlType

BUILTIN_SLUG_PREFIX = "tc-"
"""Reserved prefix for builtin skill and agent slugs."""

BUILTIN_NAME_PREFIX = "tc_"
"""Reserved prefix for builtin table names and workflow aliases."""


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


class BundleSkill(_Model):
    """A builtin skill. Its tools come from the SKILL.md frontmatter."""

    slug: SkillName
    path: str
    connection: str

    @property
    def category(self) -> str:
        return self.path.split("/", 1)[0]


class AgentSlot(_Model):
    """A skill category an agent uses; required slots gate availability."""

    category: str
    required: bool


class BundleAgent(_Model):
    """A builtin agent preset."""

    slug: str
    name: str
    description: str
    instructions: str
    slots: list[AgentSlot] = Field(min_length=1)


class BundleWorkflow(_Model):
    """A builtin workflow and the connections it requires (all of them)."""

    alias: str
    title: str
    requires: list[str]
    writes_tables: list[str] = Field(default_factory=list)


class BundleTableColumn(_Model):
    name: str
    type: SqlType


class BundleTable(_Model):
    """A builtin table. Tables are static: always present, no dependencies."""

    name: str
    description: str
    columns: list[BundleTableColumn] = Field(min_length=1)


class BundleManifest(_Model):
    """The builtin bundle: a dependency graph rooted at connections."""

    version: str
    categories: list[Category]
    connections: list[Connection]
    skills: list[BundleSkill]
    agents: list[BundleAgent]
    workflows: list[BundleWorkflow]
    tables: list[BundleTable]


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


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    """What the workspace has saved, read once per status computation."""

    populated_secret_keys: Mapping[str, frozenset[str]]
    """Secret name to the keys that hold a non-empty value (``default`` env)."""
    connected_oauth_providers: frozenset[str]
    """OAuth providers with a connected integration in the workspace."""
    set_variable_keys: Mapping[str, frozenset[str]]
    """Variable name to the keys that hold a non-empty value (``default`` env)."""
