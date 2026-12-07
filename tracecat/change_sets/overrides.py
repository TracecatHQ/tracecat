"""List overrides: a person's direct changes that replaced an agent's or a workflow's.

A person's direct change line records the line it superseded
(``supersedes_change_id``) and, when that line's change set is an agent's
(MCP clients included) or was made via a workflow, ``is_override``. Both are
set when the line is written. Case lines and table row lines are listed
together, newest first.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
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
from tracecat.change_sets.service import ChangeSetService
from tracecat.change_sets.values import stub_unserializable_cells
from tracecat.db.models import CaseEventChange, ChangeSet, TableRowChange
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService

_SCOPES = {OverrideKind.CASE: "case:read", OverrideKind.TABLE_ROW: "table:read"}


def select_overrides(
    workspace_id: uuid.UUID,
    line: type[CaseEventChange] | type[TableRowChange],
    overridden: type[CaseEventChange] | type[TableRowChange],
    *columns: QueryableAttribute[Any] | sa.ColumnElement[Any],
) -> sa.Select[Any]:
    """Select ``columns`` from a workspace's override lines, each joined to the line it overrode.

    Every read of overrides starts here: the overrides list, and the marks on
    the case feed and on a row's history.

    Args:
        workspace_id: The workspace.
        line: ``CaseEventChange`` or ``TableRowChange``: the override lines.
        overridden: An alias of the same model: the lines they overrode.
        columns: What to select.
    """
    return (
        sa.select(*columns)
        .select_from(line)
        .join(
            overridden,
            (overridden.id == line.supersedes_change_id)
            & (overridden.workspace_id == line.workspace_id),
        )
        .where(line.workspace_id == workspace_id, line.is_override)
    )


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
            branches.append(self._case_overrides(filters))
        if OverrideKind.TABLE_ROW in kinds:
            branches.append(self._table_overrides(filters))
        overrides = sa.union_all(*branches).subquery("overrides")
        result = await paginate(
            self.session,
            sa.select(*overrides.c),
            page=page,
            order_by=(overrides.c.created_at.desc(), overrides.c.id.desc()),
            row_factory=_Row.from_values,
        )
        actors = await self.change_sets.named_actors_by_id(
            change_set_id
            for row in result.items
            for change_set_id in (row.change_set_id, row.overridden_change_set_id)
        )
        users = await self.change_sets.users_named(actors.values())
        return OverrideListRead(
            items=[row.read(actors) for row in result.items],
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

    def _case_overrides(self, filters: OverrideFilters) -> sa.Select[Any]:
        line = CaseEventChange
        overridden = aliased(CaseEventChange)
        statement = select_overrides(
            self.workspace_id,
            line,
            overridden,
            sa.literal(OverrideKind.CASE.value, sa.String).label("kind"),
            line.id.label("id"),
            line.case_id.label("case_id"),
            line.field_key.label("field_key"),
            sa.cast(sa.null(), sa.UUID).label("table_id"),
            sa.cast(sa.null(), sa.UUID).label("row_id"),
            sa.cast(sa.null(), ARRAY(sa.Text)).label("columns"),
            line.old_value.label("old"),
            line.new_value.label("new"),
            line.created_at.label("created_at"),
            line.change_set_id.label("change_set_id"),
            overridden.id.label("overridden_id"),
            overridden.new_value.label("overridden_value"),
            overridden.created_at.label("overridden_at"),
            overridden.change_set_id.label("overridden_change_set_id"),
        )
        if filters.case_id is not None:
            statement = statement.where(line.case_id == filters.case_id)
        return self._filtered(statement, filters, line, overridden)

    def _table_overrides(self, filters: OverrideFilters) -> sa.Select[Any]:
        line = TableRowChange
        overridden = aliased(TableRowChange)
        statement = select_overrides(
            self.workspace_id,
            line,
            overridden,
            sa.literal(OverrideKind.TABLE_ROW.value, sa.String).label("kind"),
            line.id.label("id"),
            sa.cast(sa.null(), sa.UUID).label("case_id"),
            sa.cast(sa.null(), sa.Text).label("field_key"),
            line.table_id.label("table_id"),
            line.row_id.label("row_id"),
            _overridden_columns(line, overridden).label("columns"),
            line.old.label("old"),
            line.new.label("new"),
            line.created_at.label("created_at"),
            line.change_set_id.label("change_set_id"),
            overridden.id.label("overridden_id"),
            # Narrowed to the overridden columns when read.
            overridden.new.label("overridden_value"),
            overridden.created_at.label("overridden_at"),
            overridden.change_set_id.label("overridden_change_set_id"),
        )
        if filters.table_id is not None:
            statement = statement.where(line.table_id == filters.table_id)
        if filters.row_id is not None:
            statement = statement.where(line.row_id == filters.row_id)
        return self._filtered(statement, filters, line, overridden)

    def _filtered(
        self,
        statement: sa.Select[Any],
        filters: OverrideFilters,
        line: type[CaseEventChange] | type[TableRowChange],
        overridden: type[CaseEventChange] | type[TableRowChange],
    ) -> sa.Select[Any]:
        """Join both changes' change sets, and apply the filters both kinds share.

        Inner joins: an override always has both actors.
        """
        change_set = aliased(ChangeSet)
        overridden_change_set = aliased(ChangeSet)
        statement = statement.join(
            change_set,
            (change_set.id == line.change_set_id)
            & (change_set.workspace_id == line.workspace_id),
        ).join(
            overridden_change_set,
            (overridden_change_set.id == overridden.change_set_id)
            & (overridden_change_set.workspace_id == overridden.workspace_id),
        )
        if filters.agent_preset_version_id is not None:
            statement = statement.where(
                overridden_change_set.agent_preset_version_id
                == filters.agent_preset_version_id
            )
        if filters.since is not None:
            statement = statement.where(line.created_at >= filters.since)
        if filters.until is not None:
            statement = statement.where(line.created_at < filters.until)
        return statement


def _overridden_columns(
    line: type[TableRowChange], overridden: type[TableRowChange]
) -> sa.ColumnElement[Any]:
    """The columns a person's row change overrode, sorted.

    Those it touched (the changed columns of an update, every column of a
    delete) whose predecessor is the overridden line: the overridden line
    touched the column, and no line between the two from another change set
    did. That is the rule ``tracecat.tables.row_changes`` used to pick the
    overridden line.
    """
    key = (
        sa.func.jsonb_object_keys(sa.func.coalesce(line.new, line.old))
        .table_valued("key")
        .render_derived(name="override_keys")
    )
    between = aliased(TableRowChange, name="between_lines")
    touched_since = (
        sa.select(between.id)
        .where(
            between.workspace_id == line.workspace_id,
            between.table_id == line.table_id,
            between.row_id == line.row_id,
            between.change_set_id.is_distinct_from(line.change_set_id),
            sa.tuple_(between.created_at, between.id)
            > sa.tuple_(overridden.created_at, overridden.id),
            between.created_at < line.created_at,
            sa.or_(between.new.has_key(key.c.key), between.old.has_key(key.c.key)),
        )
        # Two levels down from the lines, so not correlated automatically.
        .correlate(line, overridden, key)
        .exists()
    )
    return sa.func.array(
        sa.select(key.c.key)
        .where(
            sa.or_(
                overridden.new.has_key(key.c.key), overridden.old.has_key(key.c.key)
            ),
            ~touched_since,
        )
        .order_by(key.c.key)
        .scalar_subquery(),
        type_=ARRAY(sa.Text),
    )


@dataclass(frozen=True, slots=True)
class _Row:
    """One override as the union selects it, before actors are looked up."""

    kind: OverrideKind
    id: uuid.UUID
    case_id: uuid.UUID | None
    field_key: str | None
    table_id: uuid.UUID | None
    row_id: uuid.UUID | None
    columns: list[str] | None
    old: Any
    new: Any
    created_at: datetime
    change_set_id: uuid.UUID
    overridden_id: uuid.UUID
    overridden_value: Any
    overridden_at: datetime
    overridden_change_set_id: uuid.UUID

    @classmethod
    def from_values(cls, values: tuple[object, ...]) -> _Row:
        (
            kind,
            id,
            case_id,
            field_key,
            table_id,
            row_id,
            columns,
            old,
            new,
            created_at,
            change_set_id,
            overridden_id,
            overridden_value,
            overridden_at,
            overridden_change_set_id,
        ) = values
        assert isinstance(kind, str)
        assert isinstance(id, uuid.UUID)
        assert case_id is None or isinstance(case_id, uuid.UUID)
        assert field_key is None or isinstance(field_key, str)
        assert table_id is None or isinstance(table_id, uuid.UUID)
        assert row_id is None or isinstance(row_id, uuid.UUID)
        assert columns is None or isinstance(columns, list)
        assert isinstance(created_at, datetime)
        assert isinstance(change_set_id, uuid.UUID)
        assert isinstance(overridden_id, uuid.UUID)
        assert isinstance(overridden_at, datetime)
        assert isinstance(overridden_change_set_id, uuid.UUID)
        if columns is not None and isinstance(overridden_value, dict):
            # A table row's overridden value: only the columns overridden.
            overridden_value = {
                name: overridden_value[name]
                for name in columns
                if name in overridden_value
            }
        if columns is not None:
            # Table lines are capped in SQL by size only, so a cell nested too
            # deeply to serialize is stubbed here, as row history does.
            if isinstance(old, dict):
                old = stub_unserializable_cells(old)
            if isinstance(new, dict):
                new = stub_unserializable_cells(new)
            if isinstance(overridden_value, dict):
                overridden_value = stub_unserializable_cells(overridden_value)
        return cls(
            kind=OverrideKind(kind),
            id=id,
            case_id=case_id,
            field_key=field_key,
            table_id=table_id,
            row_id=row_id,
            columns=[str(name) for name in columns] if columns is not None else None,
            old=old,
            new=new,
            created_at=created_at,
            change_set_id=change_set_id,
            overridden_id=overridden_id,
            overridden_value=overridden_value,
            overridden_at=overridden_at,
            overridden_change_set_id=overridden_change_set_id,
        )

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
            actor=actors[self.change_set_id],
            overridden=OverriddenChangeRead(
                id=self.overridden_id,
                value=self.overridden_value,
                created_at=self.overridden_at,
                actor=actors[self.overridden_change_set_id],
            ),
        )
