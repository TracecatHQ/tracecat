"""Known-hypothesis cards: the workspace's library of hypotheses for triage."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tracecat.content_pack.constants import BUILTIN_NAME_PREFIX
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.manifest import shipped_hypothesis_card_level
from tracecat.db.models import HypothesisCard
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.managed_resources.guard import (
    bypass_active,
    hold_for_customer_write,
    refresh_for_customer_write,
)
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.triage.enums import (
    EvidenceLevel,
    HypothesisCardSource,
    MitreTactic,
)
from tracecat.triage.mitre import get_mitre_catalog, validate_mitre
from tracecat.triage.schemas import (
    HypothesisCardCreate,
    HypothesisCardPage,
    HypothesisCardRead,
    HypothesisCardUpdate,
)

BUILTIN_CARD_EDITABLE_FIELDS = frozenset({"enabled"})
"""The fields a caller may always change on a built-in card.

``level`` may also change, but only to or from ``decisive``: a person decides
which cards are decisive, and the content pack owns the other levels.
"""

MAX_CARD_SEARCH_WORDS = 12
MAX_CARD_SEARCH_RESULTS = 25
_SEARCH_WORD_RE = re.compile(r"[^\W_]+")
_SEARCH_STOPWORDS = frozenset(
    {"a", "an", "and", "by", "for", "from", "in", "of", "on", "or", "the", "to"}
    | {"via", "with"}
)
_TACTIC_ALIASES: dict[str, MitreTactic] = {
    "c2": MitreTactic.COMMAND_AND_CONTROL,
    "cnc": MitreTactic.COMMAND_AND_CONTROL,
}
_MIN_TECHNIQUE_NAME_WORD_CHARS = 4


def card_search_words(query: str | None) -> list[str]:
    """The distinct words of a card search, lowercased, without filler words.

    Only letters and digits survive, so a word is safe inside a ``tsquery``.
    """
    if not query:
        return []
    words = dict.fromkeys(_SEARCH_WORD_RE.findall(query.lower()))
    kept = [w for w in words if len(w) > 1 and w not in _SEARCH_STOPWORDS]
    return kept[:MAX_CARD_SEARCH_WORDS]


def _techniques_named(word: str) -> list[str]:
    """IDs of the MITRE techniques whose name has a word starting with ``word``."""
    if len(word) < _MIN_TECHNIQUE_NAME_WORD_CHARS:
        return []
    return [
        technique.id
        for technique in get_mitre_catalog().techniques.values()
        if any(
            part.startswith(word)
            for part in _SEARCH_WORD_RE.findall(technique.name.lower())
        )
    ]


class HypothesisCardService(BaseWorkspaceService):
    """Manage the workspace's known-hypothesis cards."""

    service_name = "hypothesis_cards"

    async def list_cards(
        self,
        *,
        page: PageParams,
        search: str | None = None,
        mitre_tactic: MitreTactic | None = None,
        mitre_technique: str | None = None,
        level: EvidenceLevel | None = None,
        enabled: bool | None = None,
        source: HypothesisCardSource | None = None,
    ) -> HypothesisCardPage:
        """List the workspace's cards by slug, one page at a time.

        ``search`` is a full-text search over the title and description; every
        word must match. ``total`` counts every card matching the filters.
        """
        statement = select(HypothesisCard).where(
            HypothesisCard.workspace_id == self.workspace_id
        )
        if mitre_tactic is not None:
            statement = statement.where(
                HypothesisCard.mitre_tactic == mitre_tactic.value
            )
        if mitre_technique is not None:
            statement = statement.where(
                HypothesisCard.mitre_technique == mitre_technique
            )
        if level is not None:
            statement = statement.where(HypothesisCard.level == level.value)
        if enabled is not None:
            statement = statement.where(HypothesisCard.enabled.is_(enabled))
        if source is not None:
            statement = statement.where(HypothesisCard.source == source.value)
        if search and (term := search.strip()):
            statement = statement.where(
                HypothesisCard.search_tsv.op("@@")(
                    sa.func.plainto_tsquery("pg_catalog.simple", term)
                )
            )
        total = await self.session.scalar(
            select(sa.func.count()).select_from(statement.subquery())
        )
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(HypothesisCard.slug.asc(), HypothesisCard.id.asc()),
        )
        return HypothesisCardPage(
            items=[HypothesisCardRead.model_validate(card) for card in rows.items],
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
            total=total or 0,
        )

    async def search_cards(
        self,
        *,
        query: str | None = None,
        mitre_tactic: MitreTactic | None = None,
        mitre_technique: str | None = None,
        limit: int = 10,
    ) -> list[HypothesisCardRead]:
        """Find enabled cards for the triage agent, best match first.

        A card matches when any word of ``query`` starts a word of its title,
        description, slug or MITRE tactic, or of its technique's name. Cards
        matching more of the words come first. Unlike ``list_cards``, the text
        is split on every punctuation mark, so "port" finds "IP/Port Scanner"
        and "net" finds "Net.EXE". ``mitre_tactic`` and ``mitre_technique``
        narrow the result. Without usable words the cards come back by slug.
        """
        statement = select(HypothesisCard).where(
            HypothesisCard.workspace_id == self.workspace_id,
            HypothesisCard.enabled.is_(True),
        )
        if mitre_tactic is not None:
            statement = statement.where(
                HypothesisCard.mitre_tactic == mitre_tactic.value
            )
        if mitre_technique is not None:
            statement = statement.where(
                HypothesisCard.mitre_technique == mitre_technique
            )
        order_by: list[sa.ColumnElement[object]] = []
        if words := card_search_words(query):
            config = sa.literal_column("'pg_catalog.simple'::regconfig")
            text = sa.func.concat_ws(
                " ",
                HypothesisCard.title,
                HypothesisCard.description,
                HypothesisCard.slug,
                HypothesisCard.mitre_tactic,
            )
            document = sa.func.to_tsvector(
                config, sa.func.regexp_replace(text, "[^[:alnum:]]+", " ", "g")
            )
            hits: list[sa.ColumnElement[bool]] = []
            for word in words:
                hit = document.op("@@")(sa.func.to_tsquery(config, f"{word}:*"))
                if techniques := _techniques_named(word):
                    hit = sa.or_(hit, HypothesisCard.mitre_technique.in_(techniques))
                if tactic := _TACTIC_ALIASES.get(word):
                    hit = sa.or_(hit, HypothesisCard.mitre_tactic == tactic.value)
                hits.append(hit)
            words_matched = sa.func.coalesce(
                sum((sa.case((hit, 1), else_=0) for hit in hits), sa.literal(0)), 0
            )
            any_word = sa.func.to_tsquery(
                config, " | ".join(f"{word}:*" for word in words)
            )
            statement = statement.where(sa.or_(*hits))
            order_by = [
                words_matched.desc(),
                sa.func.ts_rank(document, any_word).desc(),
            ]
        statement = statement.order_by(
            *order_by, HypothesisCard.slug.asc(), HypothesisCard.id.asc()
        ).limit(max(1, min(limit, MAX_CARD_SEARCH_RESULTS)))
        cards = (await self.session.scalars(statement)).all()
        return [HypothesisCardRead.model_validate(card) for card in cards]

    async def get_card(self, identifier: uuid.UUID | str) -> HypothesisCard:
        """Get a card by ID or slug.

        Raises:
            TracecatNotFoundError: No such card in this workspace.
        """
        statement = select(HypothesisCard).where(
            HypothesisCard.workspace_id == self.workspace_id
        )
        if isinstance(identifier, uuid.UUID):
            statement = statement.where(HypothesisCard.id == identifier)
        else:
            statement = statement.where(HypothesisCard.slug == identifier)
        card = await self.session.scalar(statement)
        if card is None:
            raise TracecatNotFoundError(f"Hypothesis card {identifier} not found")
        return card

    async def get_cards_by_slug(self, slugs: Sequence[str]) -> list[HypothesisCard]:
        """Get the cards with these slugs. Unknown slugs are left out."""
        if not slugs:
            return []
        rows = await self.session.scalars(
            select(HypothesisCard).where(
                HypothesisCard.workspace_id == self.workspace_id,
                HypothesisCard.slug.in_(list(slugs)),
            )
        )
        return list(rows.all())

    async def create_card(self, params: HypothesisCardCreate) -> HypothesisCard:
        """Create a custom card.

        Raises:
            TracecatValidationError: The slug uses the prefix reserved for
                built-in cards, or the MITRE technique is unknown or not in
                the tactic.
            TracecatConflictError: The slug is already used in this workspace.
        """
        if (
            params.slug.startswith(BUILTIN_NAME_PREFIX)
            and content_pack_enabled()
            and not bypass_active()
        ):
            raise TracecatValidationError(
                f"Hypothesis card slug '{params.slug}' uses the reserved "
                f"'{BUILTIN_NAME_PREFIX}' prefix for built-in resources",
                detail={
                    "code": "reserved_builtin_prefix",
                    "prefix": BUILTIN_NAME_PREFIX,
                },
            )
        validate_mitre(params.mitre_tactic, params.mitre_technique)
        await hold_for_customer_write(self.session, self.workspace_id)
        card = HypothesisCard(
            workspace_id=self.workspace_id,
            slug=params.slug,
            title=params.title,
            description=params.description,
            kind=params.kind.value,
            mitre_tactic=params.mitre_tactic.value if params.mitre_tactic else None,
            mitre_technique=params.mitre_technique,
            log_source=params.log_source,
            false_positives=list(params.false_positives),
            level=params.level.value,
            enabled=params.enabled,
            source=HypothesisCardSource.CUSTOM.value,
            reference=params.reference,
        )
        self.session.add(card)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            raise TracecatConflictError(
                f"A hypothesis card with slug '{params.slug}' already exists",
                detail={"code": "hypothesis_card_slug_taken", "slug": params.slug},
            ) from e
        await self.session.refresh(card)
        return card

    async def update_card(
        self, identifier: uuid.UUID | str, params: HypothesisCardUpdate
    ) -> HypothesisCard:
        """Update a card.

        A built-in card can only be enabled or disabled, or have its level
        moved to or from decisive. Moving it from decisive restores the level
        the content pack ships, whatever level the update names.

        Raises:
            TracecatNotFoundError: No such card in this workspace.
            TracecatConflictError: The card is built-in and the update changes
                more than ``enabled``.
            TracecatValidationError: A required field is set to null, or the
                resulting MITRE technique is unknown or not in the tactic.
        """
        card = await self.get_card(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, card)
        updates = params.model_dump(exclude_unset=True, mode="json")
        editable = set(BUILTIN_CARD_EDITABLE_FIELDS)
        decisive = EvidenceLevel.DECISIVE.value
        if decisive in (card.level, updates.get("level")):
            editable.add("level")
        if card.source == HypothesisCardSource.BUILTIN.value and (
            locked := sorted(updates.keys() - editable)
        ):
            raise TracecatConflictError(
                "Built-in hypothesis cards can only be enabled or disabled, or "
                "have their level set to or from decisive",
                detail={"code": "hypothesis_card_builtin", "fields": locked},
            )
        if (
            card.source == HypothesisCardSource.BUILTIN.value
            and card.level == decisive
            and updates.get("level", decisive) != decisive
            and (shipped := shipped_hypothesis_card_level(card.slug)) is not None
        ):
            # Leaving decisive puts a built-in card back on the pack's level.
            updates["level"] = shipped.value
        nullable = {"mitre_tactic", "mitre_technique", "log_source", "reference"}
        if nulled := sorted(
            name
            for name, value in updates.items()
            if value is None and name not in nullable
        ):
            raise TracecatValidationError(
                f"Cannot set to null: {', '.join(nulled)}",
                detail={"code": "hypothesis_card_null_field", "fields": nulled},
            )
        if "mitre_tactic" in updates or "mitre_technique" in updates:
            validate_mitre(
                updates.get("mitre_tactic", card.mitre_tactic),
                updates.get("mitre_technique", card.mitre_technique),
            )
        for name, value in updates.items():
            setattr(card, name, value)
        await self.session.commit()
        await self.session.refresh(card)
        return card

    async def delete_card(self, identifier: uuid.UUID | str) -> None:
        """Delete a custom card.

        Raises:
            TracecatNotFoundError: No such card in this workspace.
            TracecatConflictError: The card is built-in.
        """
        card = await self.get_card(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, card)
        if card.source == HypothesisCardSource.BUILTIN.value:
            raise TracecatConflictError(
                "Built-in hypothesis cards cannot be deleted; disable the card instead",
                detail={"code": "hypothesis_card_builtin"},
            )
        await self.session.delete(card)
        await self.session.commit()
