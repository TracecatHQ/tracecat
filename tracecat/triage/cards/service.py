"""Hypothesis cards: reusable investigation guidance for case triage."""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tracecat.content_pack.constants import BUILTIN_NAME_PREFIX
from tracecat.content_pack.flag import content_pack_enabled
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
from tracecat.triage.constants import MAX_HYPOTHESIS_CARDS_SEARCH
from tracecat.triage.enums import (
    HypothesisCardLevel,
    HypothesisCardSource,
    HypothesisKind,
    MitreTactic,
)
from tracecat.triage.mitre import validate_mitre
from tracecat.triage.schemas import (
    HypothesisCardCreate,
    HypothesisCardPage,
    HypothesisCardRead,
    HypothesisCardUpdate,
)

_NULLABLE_UPDATE_FIELDS = frozenset(
    {"mitre_tactic", "mitre_technique", "log_source", "reference"}
)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_ip(
    value: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _parse_network(
    value: str,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    if "/" not in value:
        return None
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None


def _entity_matches(query: str, card_entity: str) -> bool:
    """Return True when ``query`` matches a card's entity (IP/CIDR, host, domain, process)."""
    q = query.strip()
    c = card_entity.strip()
    if not q or not c:
        return False
    q_fold = q.casefold()
    c_fold = c.casefold()
    if q_fold == c_fold:
        return True
    # Wildcard domain suffix (e.g. *.corp.example)
    if c_fold.startswith("*.") and (
        q_fold == c_fold[2:] or q_fold.endswith(c_fold[1:])
    ):
        return True
    # IP address in CIDR range (e.g. 203.0.113.42 in 203.0.113.0/24)
    if (card_net := _parse_network(c)) is not None:
        if (query_ip := _parse_ip(q)) is not None:
            return query_ip.version == card_net.version and query_ip in card_net
        if (query_net := _parse_network(q)) is not None:
            if isinstance(query_net, ipaddress.IPv4Network) and isinstance(
                card_net, ipaddress.IPv4Network
            ):
                return query_net.subnet_of(card_net)
            if isinstance(query_net, ipaddress.IPv6Network) and isinstance(
                card_net, ipaddress.IPv6Network
            ):
                return query_net.subnet_of(card_net)
            return False
    # Substring match for hostnames, domains, process names/paths
    return c_fold in q_fold or q_fold in c_fold


class HypothesisCardService(BaseWorkspaceService):
    """Manage the workspace's hypothesis cards."""

    service_name = "hypothesis_cards"

    async def list_cards(
        self,
        *,
        page: PageParams,
        search: str | None = None,
        mitre_tactic: MitreTactic | None = None,
        mitre_technique: str | None = None,
        kind: HypothesisKind | None = None,
        level: HypothesisCardLevel | None = None,
        source: HypothesisCardSource | None = None,
    ) -> HypothesisCardPage:
        """List the workspace's cards by slug, one page at a time.

        ``search`` is a full-text search over the title, description and
        guidance; every word must match. ``total`` counts every card matching
        the filters.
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
        if kind is not None:
            statement = statement.where(HypothesisCard.kind == kind.value)
        if level is not None:
            statement = statement.where(HypothesisCard.level == level.value)
        if source is not None:
            statement = statement.where(HypothesisCard.source == source.value)
        if search and (term := search.strip()):
            entities_text = sa.cast(HypothesisCard.entities, sa.Text)
            pattern = f"%{_escape_like(term)}%"
            statement = statement.where(
                sa.or_(
                    HypothesisCard.search_tsv.op("@@")(
                        sa.func.plainto_tsquery("pg_catalog.simple", term)
                    ),
                    entities_text.ilike(pattern, escape="\\"),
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

    async def existing_card_ids(self, card_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Return the subset of ``card_ids`` that exist in this workspace."""
        unique = list(dict.fromkeys(card_ids))
        if not unique:
            return set()
        rows = await self.session.scalars(
            select(HypothesisCard.id).where(
                HypothesisCard.workspace_id == self.workspace_id,
                HypothesisCard.id.in_(unique),
            )
        )
        return set(rows.all())

    async def search_for_triage(
        self,
        *,
        terms: Sequence[str] = (),
        entities: Sequence[str] = (),
        mitre_tactic: MitreTactic | None = None,
        mitre_technique: str | None = None,
        kind: HypothesisKind | None = None,
        limit: int = 5,
    ) -> list[tuple[HypothesisCard, tuple[str, ...]]]:
        """Search workspace cards for the triage agent, best matches first.

        Matches on both keywords (title, description, guidance, false positives,
        MITRE tags) and entity values (IP/CIDR, hostname, domain, process).
        Entity matches rank ahead of keyword-only matches so known-benign
        workspace patterns surface first.
        """
        cleaned_terms = list(
            dict.fromkeys(term.strip() for term in terms if term.strip())
        )
        cleaned_entities = list(
            dict.fromkeys(entity.strip() for entity in entities if entity.strip())
        )
        # Also test terms as candidate entity values (e.g. an IP passed in terms).
        entity_queries = list(dict.fromkeys([*cleaned_entities, *cleaned_terms]))
        statement = select(HypothesisCard).where(
            HypothesisCard.workspace_id == self.workspace_id
        )
        if mitre_tactic is not None:
            statement = statement.where(
                HypothesisCard.mitre_tactic == mitre_tactic.value
            )
        if mitre_technique is not None:
            statement = statement.where(
                HypothesisCard.mitre_technique == mitre_technique.strip().upper()
            )
        if kind is not None:
            statement = statement.where(HypothesisCard.kind == kind.value)

        capped_limit = max(1, min(limit, MAX_HYPOTHESIS_CARDS_SEARCH))
        if not cleaned_terms and not cleaned_entities:
            rows = (
                await self.session.scalars(
                    statement.order_by(HypothesisCard.slug.asc()).limit(capped_limit)
                )
            ).all()
            return [(card, ()) for card in rows]

        term_exprs: list[sa.ColumnElement[bool]] = []
        fp_text = sa.cast(HypothesisCard.false_positives, sa.Text)
        entities_text = sa.cast(HypothesisCard.entities, sa.Text)
        for token in entity_queries:
            pattern = f"%{_escape_like(token)}%"
            term_exprs.append(
                sa.or_(
                    HypothesisCard.slug.ilike(pattern, escape="\\"),
                    HypothesisCard.title.ilike(pattern, escape="\\"),
                    HypothesisCard.description.ilike(pattern, escape="\\"),
                    HypothesisCard.guidance.ilike(pattern, escape="\\"),
                    HypothesisCard.log_source.ilike(pattern, escape="\\"),
                    HypothesisCard.mitre_tactic.ilike(pattern, escape="\\"),
                    HypothesisCard.mitre_technique.ilike(pattern, escape="\\"),
                    fp_text.ilike(pattern, escape="\\"),
                    entities_text.ilike(pattern, escape="\\"),
                )
            )

        # Include cards with configured entities so IP-in-CIDR and wildcard
        # domain matches are evaluated even when literal substring ILIKE misses.
        has_entities_expr = sa.func.jsonb_array_length(HypothesisCard.entities) > 0
        candidates = (
            await self.session.scalars(
                statement.where(sa.or_(*term_exprs, has_entities_expr))
            )
        ).all()

        scored: list[tuple[int, str, HypothesisCard, tuple[str, ...]]] = []
        for card in candidates:
            card_entities = card.entities or ()
            matched_entities = [
                query
                for query in entity_queries
                if any(_entity_matches(query, ce) for ce in card_entities)
            ]
            haystack = "\n".join(
                part
                for part in (
                    card.slug,
                    card.title,
                    card.description,
                    card.guidance,
                    card.log_source or "",
                    card.mitre_tactic or "",
                    card.mitre_technique or "",
                    " ".join(card.false_positives or ()),
                    " ".join(card_entities),
                )
                if part
            ).casefold()
            matched_terms = [
                term for term in cleaned_terms if term.casefold() in haystack
            ]
            matched_all = tuple(dict.fromkeys([*matched_entities, *matched_terms]))
            if not matched_all:
                continue
            score = len(matched_entities) * 3 + len(matched_terms)
            scored.append((score, card.slug, card, matched_all))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(card, matched) for _, _, card, matched in scored[:capped_limit]]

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
            guidance=params.guidance,
            kind=params.kind.value,
            mitre_tactic=params.mitre_tactic.value if params.mitre_tactic else None,
            mitre_technique=params.mitre_technique,
            log_source=params.log_source,
            false_positives=list(params.false_positives),
            entities=list(params.entities),
            level=params.level.value,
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
        """Update a custom card. Built-in cards are read-only.

        Raises:
            TracecatNotFoundError: No such card in this workspace.
            TracecatConflictError: The card is built-in.
            TracecatValidationError: A required field is set to null, or the
                resulting MITRE technique is unknown or not in the tactic.
        """
        card = await self.get_card(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, card)
        if card.source == HypothesisCardSource.BUILTIN.value:
            raise TracecatConflictError(
                "Built-in hypothesis cards are read-only and cannot be modified",
                detail={"code": "hypothesis_card_builtin"},
            )
        updates = params.model_dump(exclude_unset=True, mode="json")
        if nulled := sorted(
            name
            for name, value in updates.items()
            if value is None and name not in _NULLABLE_UPDATE_FIELDS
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
        """Delete a custom card. Built-in cards are read-only.

        Raises:
            TracecatNotFoundError: No such card in this workspace.
            TracecatConflictError: The card is built-in.
        """
        card = await self.get_card(identifier)
        await refresh_for_customer_write(self.session, self.workspace_id, card)
        if card.source == HypothesisCardSource.BUILTIN.value:
            raise TracecatConflictError(
                "Built-in hypothesis cards are read-only and cannot be deleted",
                detail={"code": "hypothesis_card_builtin"},
            )
        await self.session.delete(card)
        await self.session.commit()
