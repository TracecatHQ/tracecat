"""List overrides: a person's direct changes that replaced an agent's or a workflow's.

A person's direct change line records the line it superseded
(``supersedes_change_id``, set when the line is written). It is an override
when that superseded line's change set is an agent's (MCP clients included)
or was made via a workflow. Case lines and table row lines are listed
together, newest first.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, aliased

from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope, require_scope
from tracecat.change_sets.enums import OverrideKind
from tracecat.change_sets.schemas import (
    ChangeSetRead,
    OverriddenChangeRead,
    OverrideListRead,
    OverrideRead,
)
from tracecat.change_sets.service import ChangeSetService, is_automated
from tracecat.db.models import CaseEventChange, ChangeSet, TableRowChange
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService

_SCOPES = {OverrideKind.CASE: "case:read", OverrideKind.TABLE_ROW: "table:read"}


@dataclass(frozen=True, slots=True)
class OverrideFilters:
    """Which overrides to list. Every filter is optional."""

    case_id: uuid.UUID | None = None
    """Only this case's. Excludes table rows."""
    table_id: uuid.UUID | None = None
    """Only this table's rows. Excludes cases."""
    row_id: uuid.UUID | None = None
    """Only this row; needs ``table_id``."""
    agent_preset_version_id: uuid.UUID | None = None
    """Only overrides of changes an agent made with this preset version."""
    since: datetime | None = None
    """Only people's changes made at or after this time."""
    until: datetime | None = None
    """Only people's changes made before this time."""


@dataclass(frozen=True, slots=True)
class _PageKey:
    kind: OverrideKind
    id: uuid.UUID


class OverridesService(BaseWorkspaceService):
    """List the workspace's overrides."""

    service_name = "overrides"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    @require_scope("case:read", "table:read", require_all=False)
    async def list_overrides(
        self, filters: OverrideFilters, page: PageParams
    ) -> OverrideListRead:
        """A page of overrides, newest first, each with both changes and their actors.

        Case overrides need ``case:read`` and table row overrides
        ``table:read``. Without one of them, that kind is left out, unless a
        filter asks for it (``case_id``, or ``table_id``), which raises.

        Raises:
            TracecatValidationError: Filters by both a case and a table, or by
                a row without its table.
            ScopeDeniedError: Filters by a case or table without its read scope.
        """
        kinds = self._kinds(filters)
        branches: list[sa.Select[Any]] = []
        if OverrideKind.CASE in kinds:
            branches.append(self._case_keys(filters))
        if OverrideKind.TABLE_ROW in kinds:
            branches.append(self._table_keys(filters))
        keys = sa.union_all(*branches).subquery("overrides")
        result = await paginate(
            self.session,
            sa.select(keys.c.kind, keys.c.id),
            page=page,
            order_by=(keys.c.created_at.desc(), keys.c.id.desc()),
            row_factory=_page_key,
        )
        by_id = {
            **await self._case_overrides(
                [key.id for key in result.items if key.kind == OverrideKind.CASE]
            ),
            **await self._table_overrides(
                [key.id for key in result.items if key.kind == OverrideKind.TABLE_ROW]
            ),
        }
        loaded = [by_id[key.id] for key in result.items if key.id in by_id]
        actors = await self.change_sets.named_actors(
            [
                change_set
                for item in loaded
                for change_set in (item.change_set, item.overridden_change_set)
                if change_set is not None
            ]
        )
        users = await self.change_sets.users_named(actors.values())
        return OverrideListRead(
            items=[item.read(actors) for item in loaded],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            users=users,
        )

    def _kinds(self, filters: OverrideFilters) -> set[OverrideKind]:
        """The kinds to list: the one a filter names, else those the caller may read."""
        if filters.case_id is not None and filters.table_id is not None:
            raise TracecatValidationError("Filter by a case or by a table, not both.")
        if filters.row_id is not None and filters.table_id is None:
            raise TracecatValidationError("Filtering by row_id needs table_id.")
        if filters.case_id is not None:
            check_scopes(self.role, _SCOPES[OverrideKind.CASE])
            return {OverrideKind.CASE}
        if filters.table_id is not None:
            check_scopes(self.role, _SCOPES[OverrideKind.TABLE_ROW])
            return {OverrideKind.TABLE_ROW}
        granted = self.role.scopes or frozenset()
        return {kind for kind, scope in _SCOPES.items() if has_scope(granted, scope)}

    def _case_keys(self, filters: OverrideFilters) -> sa.Select[Any]:
        overridden = aliased(CaseEventChange)
        overridden_change_set = aliased(ChangeSet)
        line = CaseEventChange
        statement = (
            sa.select(
                sa.literal(OverrideKind.CASE.value, sa.String).label("kind"),
                line.id.label("id"),
                line.created_at.label("created_at"),
            )
            .join(
                overridden,
                (overridden.id == line.supersedes_change_id)
                & (overridden.workspace_id == line.workspace_id),
            )
            .join(
                overridden_change_set,
                (overridden_change_set.id == overridden.change_set_id)
                & (overridden_change_set.workspace_id == overridden.workspace_id),
            )
            .where(
                line.workspace_id == self.workspace_id,
                line.supersedes_change_id.is_not(None),
                is_automated(overridden_change_set),
            )
        )
        if filters.case_id is not None:
            statement = statement.where(line.case_id == filters.case_id)
        return _common_filters(
            statement, filters, line.created_at, overridden_change_set
        )

    def _table_keys(self, filters: OverrideFilters) -> sa.Select[Any]:
        overridden = aliased(TableRowChange)
        overridden_change_set = aliased(ChangeSet)
        line = TableRowChange
        statement = (
            sa.select(
                sa.literal(OverrideKind.TABLE_ROW.value, sa.String).label("kind"),
                line.id.label("id"),
                line.created_at.label("created_at"),
            )
            .join(
                overridden,
                (overridden.id == line.supersedes_change_id)
                & (overridden.table_id == line.table_id),
            )
            .join(
                overridden_change_set,
                (overridden_change_set.id == overridden.change_set_id)
                & (overridden_change_set.workspace_id == overridden.workspace_id),
            )
            .where(
                line.workspace_id == self.workspace_id,
                line.supersedes_change_id.is_not(None),
                is_automated(overridden_change_set),
            )
        )
        if filters.table_id is not None:
            statement = statement.where(line.table_id == filters.table_id)
        if filters.row_id is not None:
            statement = statement.where(line.row_id == filters.row_id)
        return _common_filters(
            statement, filters, line.created_at, overridden_change_set
        )

    async def _case_overrides(
        self, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, _LoadedOverride]:
        if not ids:
            return {}
        overridden = aliased(CaseEventChange)
        change_set = aliased(ChangeSet)
        overridden_change_set = aliased(ChangeSet)
        rows = await self.session.execute(
            sa.select(CaseEventChange, change_set, overridden, overridden_change_set)
            .join(overridden, overridden.id == CaseEventChange.supersedes_change_id)
            .outerjoin(change_set, change_set.id == CaseEventChange.change_set_id)
            .outerjoin(
                overridden_change_set,
                overridden_change_set.id == overridden.change_set_id,
            )
            .where(
                CaseEventChange.workspace_id == self.workspace_id,
                CaseEventChange.id.in_(ids),
            )
        )
        return {
            line.id: _LoadedOverride(
                kind=OverrideKind.CASE,
                id=line.id,
                case_id=line.case_id,
                field_key=line.field_key,
                old=line.old_value,
                new=line.new_value,
                created_at=line.created_at,
                change_set=line_change_set,
                overridden_id=prior.id,
                overridden_value=prior.new_value,
                overridden_at=prior.created_at,
                overridden_change_set=prior_change_set,
            )
            for line, line_change_set, prior, prior_change_set in rows.tuples()
        }

    async def _table_overrides(
        self, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, _LoadedOverride]:
        if not ids:
            return {}
        overridden = aliased(TableRowChange)
        change_set = aliased(ChangeSet)
        overridden_change_set = aliased(ChangeSet)
        rows = await self.session.execute(
            sa.select(TableRowChange, change_set, overridden, overridden_change_set)
            .join(
                overridden,
                (overridden.id == TableRowChange.supersedes_change_id)
                & (overridden.table_id == TableRowChange.table_id),
            )
            .outerjoin(change_set, change_set.id == TableRowChange.change_set_id)
            .outerjoin(
                overridden_change_set,
                overridden_change_set.id == overridden.change_set_id,
            )
            .where(
                TableRowChange.workspace_id == self.workspace_id,
                TableRowChange.id.in_(ids),
            )
        )
        loaded: dict[uuid.UUID, _LoadedOverride] = {}
        for line, line_change_set, prior, prior_change_set in rows.tuples():
            columns = _overridden_columns(line, prior)
            prior_values = prior.new or {}
            loaded[line.id] = _LoadedOverride(
                kind=OverrideKind.TABLE_ROW,
                id=line.id,
                table_id=line.table_id,
                row_id=line.row_id,
                columns=columns,
                old=line.old,
                new=line.new,
                created_at=line.created_at,
                change_set=line_change_set,
                overridden_id=prior.id,
                overridden_value=(
                    {
                        name: prior_values[name]
                        for name in columns
                        if name in prior_values
                    }
                    if prior.new is not None
                    else None
                ),
                overridden_at=prior.created_at,
                overridden_change_set=prior_change_set,
            )
        return loaded


def _common_filters(
    statement: sa.Select[Any],
    filters: OverrideFilters,
    created_at: QueryableAttribute[datetime],
    overridden_change_set: type[ChangeSet],
) -> sa.Select[Any]:
    """Apply the time and agent preset version filters both kinds share."""
    if filters.agent_preset_version_id is not None:
        statement = statement.where(
            overridden_change_set.agent_preset_version_id
            == filters.agent_preset_version_id
        )
    if filters.since is not None:
        statement = statement.where(created_at >= filters.since)
    if filters.until is not None:
        statement = statement.where(created_at < filters.until)
    return statement


def _overridden_columns(line: TableRowChange, prior: TableRowChange) -> list[str]:
    """The columns a person's row change overrode: ones both changes set.

    A delete removes every column, so it overrides every column the earlier
    change set (the whole row, if that was an insert). An update overrides
    the columns it changed that the earlier change also set.
    """
    touched = {*(prior.new or {}), *(prior.old or {})}
    if line.new is None:
        return sorted(touched)
    return sorted(name for name in line.new if name in touched)


def _page_key(values: tuple[object, ...]) -> _PageKey:
    kind, line_id = values
    assert isinstance(kind, str) and isinstance(line_id, uuid.UUID)
    return _PageKey(kind=OverrideKind(kind), id=line_id)


@dataclass(frozen=True, slots=True)
class _LoadedOverride:
    """One override as read, before actor names are looked up."""

    kind: OverrideKind
    id: uuid.UUID
    created_at: datetime
    old: Any
    new: Any
    change_set: ChangeSet | None
    overridden_id: uuid.UUID
    overridden_value: Any
    overridden_at: datetime
    overridden_change_set: ChangeSet | None
    case_id: uuid.UUID | None = None
    field_key: str | None = None
    table_id: uuid.UUID | None = None
    row_id: uuid.UUID | None = None
    columns: list[str] | None = None

    def read(self, actors: dict[uuid.UUID, ChangeSetRead]) -> OverrideRead:
        return OverrideRead(
            id=self.id,
            kind=self.kind,
            case_id=self.case_id,
            field_key=self.field_key,
            table_id=self.table_id,
            row_id=self.row_id,
            columns=self.columns,
            old=self.old,
            new=self.new,
            created_at=self.created_at,
            actor=_actor(self.change_set, actors),
            overridden=OverriddenChangeRead(
                id=self.overridden_id,
                value=self.overridden_value,
                created_at=self.overridden_at,
                actor=_actor(self.overridden_change_set, actors),
            ),
        )


def _actor(
    change_set: ChangeSet | None, actors: dict[uuid.UUID, ChangeSetRead]
) -> ChangeSetRead | None:
    return actors[change_set.id] if change_set is not None else None
