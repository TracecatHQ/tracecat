"""Domain types for the content pack manifest."""

from __future__ import annotations

import re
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

CONTENT_PACK_SOURCE_ID_PREFIX = "content_pack:"
"""Prefix on every ``managed_resource.source_id`` owned by the content pack."""


def content_pack_source_id(identity: str) -> str:
    """Return the prefixed ``managed_resource.source_id`` for a pack identity."""
    return f"{CONTENT_PACK_SOURCE_ID_PREFIX}{identity}"


def content_pack_identity_from_source_id(source_id: str) -> str | None:
    """Strip the content-pack prefix from ``source_id``, or return None."""
    if not source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX):
        return None
    identity = source_id.removeprefix(CONTENT_PACK_SOURCE_ID_PREFIX)
    return identity or None


_SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


@dataclass(frozen=True, slots=True)
class SemVer:
    """Parsed SemVer 2.0 version with spec-compliant precedence ordering."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[tuple[int, int | str], ...] | None = None

    def _order_key(self) -> tuple[int, int, int, int]:
        return (self.major, self.minor, self.patch, 1 if self.prerelease is None else 0)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        left_key, right_key = self._order_key(), other._order_key()
        if left_key != right_key:
            return left_key < right_key
        if self.prerelease is None or other.prerelease is None:
            return False
        for left_id, right_id in zip(self.prerelease, other.prerelease, strict=False):
            if left_id != right_id:
                return left_id < right_id
        return len(self.prerelease) < len(other.prerelease)

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self == other or self < other

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return other < self

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self == other or other < self


def parse_pack_version(version: str) -> SemVer:
    """Parse a SemVer 2.0 content-pack version string.

    Raises:
        ValueError: When ``version`` is not valid SemVer 2.0.
    """
    match = _SEMVER_RE.match(version.strip())
    if match is None:
        raise ValueError(f"Invalid content pack SemVer version: {version!r}")
    prerelease_raw = match.group("prerelease")
    prerelease: tuple[tuple[int, int | str], ...] | None = None
    if prerelease_raw is not None:
        parts: list[tuple[int, int | str]] = []
        for ident in prerelease_raw.split("."):
            if ident.isdigit():
                if len(ident) > 1 and ident.startswith("0"):
                    raise ValueError(
                        f"Numeric prerelease identifier cannot have leading zeros: {version!r}"
                    )
                parts.append((0, int(ident)))
            else:
                parts.append((1, ident))
        prerelease = tuple(parts)
    return SemVer(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        prerelease=prerelease,
    )


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True iff SemVer ``candidate`` is strictly greater than ``current``."""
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
    tables: list[ContentPackTable]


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
