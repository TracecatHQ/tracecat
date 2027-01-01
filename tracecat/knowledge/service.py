"""Workspace knowledge: facts and patterns agents read as leads."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError

from tracecat.content_pack.constants import BUILTIN_NAME_PREFIX
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.db.models import Case, CaseHypothesis, KnowledgeEntry, User
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.knowledge.constants import (
    ATTACK_TECHNIQUE_ID_PATTERN,
    CVE_ID_PATTERN,
    MAX_SEARCH_ENTITIES,
    MAX_SEARCH_RESULTS,
    MAX_SEARCH_TERM_CHARS,
    MAX_SEARCH_TERMS,
)
from tracecat.knowledge.entities import (
    LEGACY_ENTITY_TYPES,
    EntityQuery,
    containing_networks,
    entity_query,
    ip_in_network,
)
from tracecat.knowledge.enums import (
    KnowledgeEntityType,
    KnowledgeKind,
    KnowledgeLevel,
    KnowledgeSignal,
    KnowledgeSource,
    KnowledgeStatus,
)
from tracecat.knowledge.schemas import (
    KnowledgeEntryCasePage,
    KnowledgeEntryCaseRead,
    KnowledgeEntryCreate,
    KnowledgeEntryPage,
    KnowledgeEntryRead,
    KnowledgeEntryUpdate,
)
from tracecat.managed_resources.guard import (
    bypass_active,
    hold_for_customer_write,
    refresh_for_customer_write,
)
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.triage.agent.sanitize import detect_injection
from tracecat.triage.enums import MitreTactic
from tracecat.triage.mitre import get_mitre_catalog, parent_technique_id

_NULLABLE_UPDATE_FIELDS = frozenset(
    {"log_source", "level", "valid_until", "reference", "icon", "icon_color"}
)
_ATTACK_ID_RE = re.compile(ATTACK_TECHNIQUE_ID_PATTERN)
_CVE_ID_RE = re.compile(CVE_ID_PATTERN)
_ROUTINE_WORDING = re.compile(
    r"\bno further (?:investigation|analysis|action)\b", re.IGNORECASE
)

# Both must stay textually equal to the indexed expressions on the table.
_ENTITY_VALUES = sa.func.jsonb_path_query_array(
    KnowledgeEntry.entities, sa.literal_column("'$[*].value'::jsonpath"), type_=JSONB
)
_ATTACK_PARENTS = sa.cast(
    sa.func.regexp_replace(
        sa.cast(
            sa.func.coalesce(
                KnowledgeEntry.classification.op("->")(sa.literal_column("'attack'")),
                sa.literal_column("'[]'::jsonb"),
            ),
            sa.Text,
        ),
        sa.literal_column(r"'\.\d{3}'"),
        sa.literal_column("''"),
        sa.literal_column("'g'"),
    ),
    JSONB,
)


@dataclass(frozen=True, slots=True)
class KnowledgeMatch:
    """An entry found for an agent and what it was found by."""

    entry: KnowledgeEntry
    matched_on: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Usage:
    count: int
    last_used_at: datetime | None


def attack_filter(technique_id: str) -> sa.ColumnElement[bool]:
    """Match a technique ID; a parent ID also matches its sub-techniques."""
    technique = technique_id.strip().upper()
    if "." in technique:
        return KnowledgeEntry.classification.contains({"attack": [technique]})
    return _ATTACK_PARENTS.contains([technique])


def _tactic_filter(tactic: MitreTactic) -> sa.ColumnElement[bool]:
    parents = [
        technique.id
        for technique in get_mitre_catalog().techniques.values()
        if tactic in technique.tactics
    ]
    return _ATTACK_PARENTS.has_any(sa.cast(parents, ARRAY(sa.Text)))


def derive_tactics(attack: Sequence[str]) -> list[MitreTactic]:
    """Tactics of the given techniques, in matrix order, from the bundled catalog."""
    catalog = get_mitre_catalog()
    found: set[MitreTactic] = set()
    for technique_id in attack:
        if technique := catalog.techniques.get(parent_technique_id(technique_id)):
            found.update(technique.tactics)
    return [tactic for tactic in catalog.tactics if tactic in found]


def injection_warnings(entry: KnowledgeEntry) -> list[str]:
    """Prompt-injection patterns in the text an agent would read.

    Saying that something needs no further action is what an entry about
    expected activity is for, so that wording alone is not a warning.
    """
    text = "\n".join([entry.title, entry.body, *(entry.alternatives or ())])
    return [
        signal.value for signal in detect_injection(_ROUTINE_WORDING.sub(" ", text))
    ]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _stored_entities(entry: KnowledgeEntry) -> list[dict[str, str]]:
    """An entry's entities, with a type name from before the OCSF set renamed."""
    return [
        {
            "type": LEGACY_ENTITY_TYPES.get(item["type"], item["type"]),
            "value": item["value"],
        }
        for item in entry.entities or ()
    ]


def to_read(
    entry: KnowledgeEntry, *, usage: _Usage | None = None, now: datetime | None = None
) -> KnowledgeEntryRead:
    """Build the API model, with the derived fields filled in."""
    moment = now or datetime.now(UTC)
    attack = (entry.classification or {}).get("attack", [])
    return KnowledgeEntryRead(
        id=entry.id,
        slug=entry.slug,
        title=entry.title,
        body=entry.body,
        kind=KnowledgeKind(entry.kind),
        signal=KnowledgeSignal(entry.signal),
        entities=_stored_entities(entry),
        alternatives=entry.alternatives or [],
        classification=entry.classification or {},
        tactics=derive_tactics(attack),
        log_source=entry.log_source,
        level=KnowledgeLevel(entry.level) if entry.level else None,
        valid_until=entry.valid_until,
        expired=entry.valid_until is not None and _aware(entry.valid_until) <= moment,
        source=KnowledgeSource(entry.source),
        status=KnowledgeStatus(entry.status),
        reference=entry.reference,
        icon=entry.icon,
        icon_color=entry.icon_color,
        created_by=entry.created_by,
        usage_count=usage.count if usage else 0,
        last_used_at=usage.last_used_at if usage else None,
        warnings=injection_warnings(entry),
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def _matched_entities(
    entry: KnowledgeEntry, queries: Sequence[EntityQuery]
) -> list[str]:
    stored = {(item["type"], item["value"]) for item in _stored_entities(entry)}
    networks = [
        value for kind, value in stored if kind == KnowledgeEntityType.SUBNET.value
    ]
    matched: list[str] = []
    for query in queries:
        exact = any((kind.value, value) in stored for kind, value in query.exact)
        ip = query.ip
        in_network = ip is not None and any(
            ip_in_network(ip, network) for network in networks
        )
        if exact or in_network:
            matched.append(query.raw)
    return matched


class KnowledgeService(BaseWorkspaceService):
    """Manage the workspace's knowledge entries."""

    service_name = "knowledge"

    async def _usage(self, entry_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, _Usage]:
        if not entry_ids:
            return {}
        rows = await self.session.execute(
            select(
                CaseHypothesis.knowledge_entry_id,
                sa.func.count(),
                sa.func.max(CaseHypothesis.created_at),
            )
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.knowledge_entry_id.in_(entry_ids),
            )
            .group_by(CaseHypothesis.knowledge_entry_id)
        )
        return {
            entry_id: _Usage(count=count, last_used_at=last_used_at)
            for entry_id, count, last_used_at in rows.tuples().all()
            if entry_id is not None
        }

    async def read_entry(self, entry: KnowledgeEntry) -> KnowledgeEntryRead:
        """Build the API model of one entry, with its usage."""
        usage = await self._usage([entry.id])
        return to_read(entry, usage=usage.get(entry.id))

    async def list_entries(
        self,
        *,
        page: PageParams,
        search: str | None = None,
        technique: str | None = None,
        tactic: MitreTactic | None = None,
        kind: KnowledgeKind | None = None,
        signal: KnowledgeSignal | None = None,
        level: KnowledgeLevel | None = None,
        source: KnowledgeSource | None = None,
        status: KnowledgeStatus | None = None,
    ) -> KnowledgeEntryPage:
        """List the workspace's entries by slug, one page at a time.

        ``search`` finds entries whose title, body or alternatives hold every
        word, or that hold the text as an entity value. ``technique`` and
        ``tactic`` read ``classification.attack``; a parent technique matches
        its sub-techniques. ``total`` counts every entry matching the filters.
        """
        statement = select(KnowledgeEntry).where(
            KnowledgeEntry.workspace_id == self.workspace_id
        )
        if technique is not None:
            statement = statement.where(attack_filter(technique))
        if tactic is not None:
            statement = statement.where(_tactic_filter(tactic))
        if kind is not None:
            statement = statement.where(KnowledgeEntry.kind == kind.value)
        if signal is not None:
            statement = statement.where(KnowledgeEntry.signal == signal.value)
        if level is not None:
            statement = statement.where(KnowledgeEntry.level == level.value)
        if source is not None:
            statement = statement.where(KnowledgeEntry.source == source.value)
        if status is not None:
            statement = statement.where(KnowledgeEntry.status == status.value)
        if search and (term := search.strip()):
            conditions: list[sa.ColumnElement[bool]] = [
                KnowledgeEntry.search_tsv.op("@@")(
                    sa.func.plainto_tsquery("pg_catalog.simple", term)
                )
            ]
            if (query := entity_query(term)) is not None:
                conditions.append(self._entity_condition([query]))
            statement = statement.where(sa.or_(*conditions))
        total = await self.session.scalar(
            select(sa.func.count()).select_from(statement.subquery())
        )
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(KnowledgeEntry.slug.asc(), KnowledgeEntry.id.asc()),
        )
        usage = await self._usage([entry.id for entry in rows.items])
        now = datetime.now(UTC)
        return KnowledgeEntryPage(
            items=[
                to_read(entry, usage=usage.get(entry.id), now=now)
                for entry in rows.items
            ],
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
            total=total or 0,
        )

    async def get_entry(self, identifier: uuid.UUID | str) -> KnowledgeEntry:
        """Get an entry by ID or slug.

        Raises:
            TracecatNotFoundError: No such entry in this workspace.
        """
        statement = select(KnowledgeEntry).where(
            KnowledgeEntry.workspace_id == self.workspace_id
        )
        if isinstance(identifier, uuid.UUID):
            statement = statement.where(KnowledgeEntry.id == identifier)
        else:
            statement = statement.where(KnowledgeEntry.slug == identifier)
        entry = await self.session.scalar(statement)
        if entry is None:
            raise TracecatNotFoundError(f"Knowledge entry {identifier} not found")
        return entry

    async def list_entry_cases(
        self, identifier: uuid.UUID | str, *, page: PageParams
    ) -> KnowledgeEntryCasePage:
        """List the cases whose triage followed an entry, newest case first.

        Raises:
            TracecatNotFoundError: No such entry in this workspace.
        """
        entry = await self.get_entry(identifier)
        followed = select(CaseHypothesis.case_id).where(
            CaseHypothesis.workspace_id == self.workspace_id,
            CaseHypothesis.knowledge_entry_id == entry.id,
        )
        rows = await paginate(
            self.session,
            select(Case).where(
                Case.workspace_id == self.workspace_id, Case.id.in_(followed)
            ),
            page=page,
            order_by=(Case.created_at.desc(), Case.id.desc()),
        )
        return KnowledgeEntryCasePage(
            items=[
                KnowledgeEntryCaseRead(
                    id=case.id,
                    short_id=case.short_id,
                    summary=case.summary,
                    created_at=case.created_at,
                )
                for case in rows.items
            ],
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
        )

    @staticmethod
    def _entity_condition(queries: Sequence[EntityQuery]) -> sa.ColumnElement[bool]:
        """One indexed test: the entry holds any value a query can match.

        The type is checked afterwards, on the few rows found.
        """
        values: dict[str, None] = {}
        for query in queries:
            for _, value in query.exact:
                values[value] = None
            if query.ip is not None:
                for network in containing_networks(query.ip):
                    values[network] = None
        return _ENTITY_VALUES.has_any(sa.cast(list(values), ARRAY(sa.Text)))

    async def search_for_agent(
        self,
        *,
        terms: Sequence[str] = (),
        entities: Sequence[str] = (),
        technique: str | None = None,
        kind: KnowledgeKind | None = None,
        signal: KnowledgeSignal | None = None,
        as_of: datetime,
        limit: int = 5,
    ) -> list[KnowledgeMatch]:
        """Find active entries for an agent, best matches first.

        ``entities`` are matched exactly in canonical form, with an IP also
        matching a network that contains it and a name matching a ``*.``
        wildcard above it. ``terms`` are words found in the title, body or
        alternatives, or a framework ID; a term is never matched as an entity.
        With neither, nothing is returned. Entries whose ``valid_until`` is at
        or before ``as_of`` (the time of the case) are left out. Entity
        matches rank ahead of term matches.
        """
        cleaned_terms = list(
            dict.fromkeys(
                term.strip()[:MAX_SEARCH_TERM_CHARS] for term in terms if term.strip()
            )
        )[:MAX_SEARCH_TERMS]
        queries = [
            query
            for value in list(dict.fromkeys(entities))[:MAX_SEARCH_ENTITIES]
            if (query := entity_query(value)) is not None
        ]
        if not cleaned_terms and not queries:
            return []

        term_conditions = [self._term_condition(term) for term in cleaned_terms]
        term_hits = [
            sa.case((condition, 1), else_=0).label(f"term_{index}")
            for index, condition in enumerate(term_conditions)
        ]
        entity_hit = (
            sa.case((self._entity_condition(queries), 1), else_=0)
            if queries
            else sa.literal(0)
        ).label("entity_hit")

        candidates = (
            select(KnowledgeEntry.id.label("entry_id"), entity_hit, *term_hits)
            .where(
                KnowledgeEntry.workspace_id == self.workspace_id,
                KnowledgeEntry.status == KnowledgeStatus.ACTIVE.value,
                sa.or_(
                    KnowledgeEntry.valid_until.is_(None),
                    KnowledgeEntry.valid_until > as_of,
                ),
                sa.or_(
                    *term_conditions,
                    *([self._entity_condition(queries)] if queries else []),
                ),
            )
            .subquery()
        )
        statement = select(KnowledgeEntry, candidates).join(
            candidates, candidates.c.entry_id == KnowledgeEntry.id
        )
        if technique is not None:
            statement = statement.where(attack_filter(technique))
        if kind is not None:
            statement = statement.where(KnowledgeEntry.kind == kind.value)
        if signal is not None:
            statement = statement.where(KnowledgeEntry.signal == signal.value)
        score: sa.ColumnElement[Any] = sa.literal(0)
        for hit in term_hits:
            score = score + candidates.c[hit.name]
        capped_limit = max(1, min(limit, MAX_SEARCH_RESULTS))
        # A value hit can still be the wrong type, so read a few spare rows.
        rows = await self.session.execute(
            statement.order_by(
                candidates.c.entity_hit.desc(), score.desc(), KnowledgeEntry.slug.asc()
            ).limit(capped_limit * 3)
        )
        ranked: list[tuple[int, int, str, KnowledgeMatch]] = []
        for row in rows.tuples().all():
            entry: KnowledgeEntry = row[0]
            matched_entities = _matched_entities(entry, queries)
            matched_terms = [
                term for term, hit in zip(cleaned_terms, row[3:], strict=True) if hit
            ]
            matched = tuple(dict.fromkeys([*matched_entities, *matched_terms]))
            if not matched:
                continue
            ranked.append(
                (
                    -len(matched_entities),
                    -len(matched_terms),
                    entry.slug,
                    KnowledgeMatch(entry=entry, matched_on=matched),
                )
            )
        ranked.sort(key=lambda item: item[:3])
        return [item[3] for item in ranked[:capped_limit]]

    @staticmethod
    def _term_condition(term: str) -> sa.ColumnElement[bool]:
        upper = term.upper()
        if _ATTACK_ID_RE.match(upper):
            return attack_filter(upper)
        if _CVE_ID_RE.match(upper):
            return KnowledgeEntry.classification.contains({"cve": [upper]})
        return KnowledgeEntry.search_tsv.op("@@")(
            sa.func.plainto_tsquery("pg_catalog.simple", term)
        )

    async def create_entry(self, params: KnowledgeEntryCreate) -> KnowledgeEntry:
        """Create a custom entry.

        Raises:
            TracecatValidationError: The slug uses the prefix reserved for
                built-in entries.
            TracecatConflictError: The slug is already used in this workspace.
        """
        if (
            params.slug.startswith(BUILTIN_NAME_PREFIX)
            and content_pack_enabled()
            and not bypass_active()
        ):
            raise TracecatValidationError(
                f"Knowledge entry slug '{params.slug}' uses the reserved "
                f"'{BUILTIN_NAME_PREFIX}' prefix for built-in resources",
                detail={
                    "code": "reserved_builtin_prefix",
                    "prefix": BUILTIN_NAME_PREFIX,
                },
            )
        await hold_for_customer_write(self.session, self.workspace_id)
        # A service account or internal caller has no user row to credit.
        author = (
            await self.session.get(User, self.role.user_id)
            if self.role.user_id is not None
            else None
        )
        author_id = author.id if author is not None else None
        entry = KnowledgeEntry(
            workspace_id=self.workspace_id,
            slug=params.slug,
            title=params.title,
            body=params.body,
            kind=params.kind.value,
            signal=params.signal.value,
            entities=[entity.model_dump(mode="json") for entity in params.entities],
            alternatives=list(params.alternatives),
            classification=params.classification.model_dump(mode="json"),
            log_source=params.log_source,
            level=params.level.value if params.level else None,
            valid_until=params.valid_until,
            source=KnowledgeSource.CUSTOM.value,
            status=KnowledgeStatus.ACTIVE.value,
            reference=params.reference,
            icon=params.icon,
            icon_color=params.icon_color,
            created_by=author_id,
        )
        self.session.add(entry)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            raise TracecatConflictError(
                f"A knowledge entry with slug '{params.slug}' already exists",
                detail={"code": "knowledge_entry_slug_taken", "slug": params.slug},
            ) from e
        await self.session.refresh(entry)
        return entry

    async def update_entry(
        self, identifier: uuid.UUID | str, params: KnowledgeEntryUpdate
    ) -> KnowledgeEntry:
        """Update a custom entry. Built-in entries are read-only.

        Raises:
            TracecatNotFoundError: No such entry in this workspace.
            TracecatConflictError: The entry is built-in.
            TracecatValidationError: A required field is set to null, or the
                entry would have an icon colour without a Lucide icon.
        """
        entry = await self.get_entry(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, entry)
        if entry.source == KnowledgeSource.BUILTIN.value:
            raise TracecatConflictError(
                "Built-in knowledge entries are read-only and cannot be modified",
                detail={"code": "knowledge_entry_builtin"},
            )
        fields = params.model_fields_set
        if nulled := sorted(
            name
            for name in fields
            if params.__dict__[name] is None and name not in _NULLABLE_UPDATE_FIELDS
        ):
            raise TracecatValidationError(
                f"Cannot set to null: {', '.join(nulled)}",
                detail={"code": "knowledge_entry_null_field", "fields": nulled},
            )
        updates = params.model_dump(include=fields, mode="json")
        if "valid_until" in fields:
            updates["valid_until"] = params.valid_until
        icon = updates.get("icon", entry.icon)
        if "icon" in fields and not (icon or "").startswith("lucide:"):
            updates.setdefault("icon_color", None)
        icon_color = updates.get("icon_color", entry.icon_color)
        if icon_color is not None and not (icon or "").startswith("lucide:"):
            raise TracecatValidationError(
                "icon_color applies to lucide icons only",
                detail={"code": "knowledge_entry_icon_color"},
            )
        for name, value in updates.items():
            setattr(entry, name, value)
        await self.session.commit()
        await self.session.refresh(entry)
        return entry

    async def delete_entry(self, identifier: uuid.UUID | str) -> None:
        """Delete a custom entry. Built-in entries are read-only.

        Raises:
            TracecatNotFoundError: No such entry in this workspace.
            TracecatConflictError: The entry is built-in.
        """
        entry = await self.get_entry(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, entry)
        if entry.source == KnowledgeSource.BUILTIN.value:
            raise TracecatConflictError(
                "Built-in knowledge entries are read-only and cannot be deleted",
                detail={"code": "knowledge_entry_builtin"},
            )
        await self.session.delete(entry)
        await self.session.commit()
