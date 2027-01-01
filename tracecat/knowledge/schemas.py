"""API models for workspace knowledge."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Self

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from tracecat.core.schemas import Schema
from tracecat.knowledge.constants import (
    ATTACK_TECHNIQUE_ID_PATTERN,
    CVE_ID_PATTERN,
    KNOWLEDGE_SLUG_PATTERN,
    MAX_ALTERNATIVE_CHARS,
    MAX_ALTERNATIVES,
    MAX_BODY_CHARS,
    MAX_CLASSIFICATION_IDS,
    MAX_ENTITIES,
    MAX_ENTITY_CHARS,
)
from tracecat.knowledge.entities import canonical_entity
from tracecat.knowledge.enums import (
    KnowledgeEntityType,
    KnowledgeKind,
    KnowledgeLevel,
    KnowledgeSignal,
    KnowledgeSource,
    KnowledgeStatus,
)
from tracecat.pagination import Page
from tracecat.response_actions.schemas import (
    DefendTechniqueID,
    ResponseActionIcon,
    ResponseActionIconColor,
)
from tracecat.triage.enums import MitreTactic

type KnowledgeSlug = Annotated[str, StringConstraints(pattern=KNOWLEDGE_SLUG_PATTERN)]
type AttackTechniqueID = Annotated[
    str, StringConstraints(pattern=ATTACK_TECHNIQUE_ID_PATTERN)
]
type CveID = Annotated[str, StringConstraints(pattern=CVE_ID_PATTERN)]
type Alternative = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_ALTERNATIVE_CHARS
    ),
]

_ICON_DESCRIPTION = (
    "`lucide:<icon name>` (for example `lucide:network`) or `logo:<icon key>` "
    "(for example `logo:tools.okta`)."
)
_ICON_COLOR_DESCRIPTION = "Hex color such as `#ef4444`. Applies to `lucide:` icons."
_VALID_UNTIL_DESCRIPTION = (
    "When the entry stops applying. It is compared with the time of the case "
    "being triaged, not with now: an agent is not shown an entry that had "
    "expired at the time of the case's event (its creation time when the payload has none)."
)


class KnowledgeEntity(Schema):
    """A value an entry is about, matched exactly in its canonical form.

    Types are named after OCSF observable types; `domain` is a Tracecat
    extension. An `ip_address` also matches a `subnet` of the same family that
    contains it, a `domain` or `hostname` also matches a stored `*.` wildcard
    above it (`*.example.com` matches `a.example.com`, not `example.com`), and
    a `resource_uid` also matches a stored prefix ending in `*` that names the
    account, subscription or project.
    """

    type: KnowledgeEntityType
    value: str = Field(min_length=1, max_length=MAX_ENTITY_CHARS)

    @model_validator(mode="after")
    def normalise(self) -> Self:
        """Store the canonical form and reject invalid or over-broad values."""
        self.value = canonical_entity(self.type, self.value)
        return self


class KnowledgeClassification(Schema):
    """Framework IDs an entry maps to, one list per framework."""

    model_config = ConfigDict(extra="forbid")

    attack: list[AttackTechniqueID] = Field(
        default_factory=list,
        max_length=MAX_CLASSIFICATION_IDS,
        description=(
            "MITRE ATT&CK technique IDs, sub-techniques included, for example "
            "`T1059.001`."
        ),
    )
    d3fend: list[DefendTechniqueID] = Field(
        default_factory=list,
        max_length=MAX_CLASSIFICATION_IDS,
        description="MITRE D3FEND technique IDs, for example `D3-NI`.",
    )
    cve: list[CveID] = Field(
        default_factory=list,
        max_length=MAX_CLASSIFICATION_IDS,
        description="CVE IDs, for example `CVE-2021-44228`.",
    )

    @field_validator("attack", "d3fend", "cve")
    @classmethod
    def normalize_ids(cls, value: list[str]) -> list[str]:
        """Sort and deduplicate so stored lists and YAML diffs stay stable."""
        return sorted(set(value))


def _dedupe_entities(entities: list[KnowledgeEntity]) -> list[KnowledgeEntity]:
    return list({(entity.type, entity.value): entity for entity in entities}.values())


def _check_icon_color(icon: str | None, icon_color: str | None) -> None:
    if icon_color is not None and not (icon or "").startswith("lucide:"):
        raise ValueError("icon_color applies to lucide icons only")


class KnowledgeEntryCreate(Schema):
    """Body for creating a custom knowledge entry."""

    slug: KnowledgeSlug
    title: str = Field(min_length=1, max_length=255)
    body: str = Field(
        default="",
        max_length=MAX_BODY_CHARS,
        description="Markdown. Use headings such as `## Description` and `## Guidance`.",
    )
    kind: KnowledgeKind = Field(default=KnowledgeKind.FACT)
    signal: KnowledgeSignal = Field(default=KnowledgeSignal.EXPECTED)
    entities: list[KnowledgeEntity] = Field(
        default_factory=list, max_length=MAX_ENTITIES
    )
    alternatives: list[Alternative] = Field(
        default_factory=list,
        max_length=MAX_ALTERNATIVES,
        description="Other explanations to rule out before relying on the entry.",
    )
    classification: KnowledgeClassification = Field(
        default_factory=KnowledgeClassification
    )
    log_source: str | None = Field(default=None, max_length=255)
    level: KnowledgeLevel | None = Field(default=None)
    valid_until: AwareDatetime | None = Field(
        default=None, description=_VALID_UNTIL_DESCRIPTION
    )
    reference: str | None = Field(default=None, max_length=2048)
    icon: ResponseActionIcon | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description=_ICON_COLOR_DESCRIPTION
    )

    @field_validator("entities")
    @classmethod
    def dedupe_entities(cls, value: list[KnowledgeEntity]) -> list[KnowledgeEntity]:
        return _dedupe_entities(value)

    @model_validator(mode="after")
    def check_icon_color(self) -> Self:
        _check_icon_color(self.icon, self.icon_color)
        return self


class KnowledgeEntryUpdate(Schema):
    """Fields to change on a custom knowledge entry. Built-in entries are read-only.

    `icon_color` is checked against the icon the entry ends up with.
    """

    title: str | None = Field(default=None, min_length=1, max_length=255)
    body: str | None = Field(default=None, max_length=MAX_BODY_CHARS)
    kind: KnowledgeKind | None = Field(default=None)
    signal: KnowledgeSignal | None = Field(default=None)
    entities: list[KnowledgeEntity] | None = Field(
        default=None, max_length=MAX_ENTITIES
    )
    alternatives: list[Alternative] | None = Field(
        default=None, max_length=MAX_ALTERNATIVES
    )
    classification: KnowledgeClassification | None = Field(default=None)
    log_source: str | None = Field(default=None, max_length=255)
    level: KnowledgeLevel | None = Field(default=None)
    valid_until: AwareDatetime | None = Field(
        default=None, description=_VALID_UNTIL_DESCRIPTION
    )
    status: KnowledgeStatus | None = Field(default=None)
    reference: str | None = Field(default=None, max_length=2048)
    icon: ResponseActionIcon | None = Field(default=None, description=_ICON_DESCRIPTION)
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description=_ICON_COLOR_DESCRIPTION
    )

    @field_validator("entities")
    @classmethod
    def dedupe_entities(
        cls, value: list[KnowledgeEntity] | None
    ) -> list[KnowledgeEntity] | None:
        return None if value is None else _dedupe_entities(value)


class KnowledgeEntryRead(Schema):
    """One knowledge entry of the workspace."""

    id: uuid.UUID
    slug: str
    title: str
    body: str
    kind: KnowledgeKind
    signal: KnowledgeSignal
    entities: list[KnowledgeEntity] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)
    classification: KnowledgeClassification = Field(
        default_factory=KnowledgeClassification
    )
    tactics: list[MitreTactic] = Field(
        default_factory=list,
        description=(
            "ATT&CK tactics of `classification.attack`, derived from the "
            "catalog bundled with Tracecat. Not stored."
        ),
    )
    log_source: str | None
    level: KnowledgeLevel | None
    valid_until: datetime | None
    expired: bool = Field(
        default=False, description="`valid_until` has passed as of this read."
    )
    source: KnowledgeSource
    status: KnowledgeStatus
    reference: str | None
    icon: str | None
    icon_color: str | None
    created_by: uuid.UUID | None
    usage_count: int = Field(
        default=0, description="Triage hypotheses that followed this entry."
    )
    last_used_at: datetime | None = Field(
        default=None, description="When a triage hypothesis last followed it."
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Prompt-injection patterns found in the entry's text. The entry is "
            "still saved and still shown to agents, inside an untrusted-data "
            "block; reword it if the match is unintended."
        ),
    )
    created_at: datetime
    updated_at: datetime


class KnowledgeEntryPage(Page[KnowledgeEntryRead]):
    """A page of knowledge entries with the number matching the filters."""

    total: int = Field(default=0)


class KnowledgeEntryCaseRead(Schema):
    """A case with a triage hypothesis that followed a knowledge entry."""

    id: uuid.UUID
    short_id: str
    summary: str
    created_at: datetime


class KnowledgeEntryCasePage(Page[KnowledgeEntryCaseRead]):
    """A page of the cases that used a knowledge entry, newest case first."""
