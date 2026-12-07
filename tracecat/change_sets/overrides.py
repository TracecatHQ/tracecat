"""List and export overrides: a person's direct changes that replaced an agent's or a workflow's.

A person's direct change line records the line it superseded
(``supersedes_change_id``) and, when that line's change set is an agent's
(MCP clients included) or was made via a workflow, ``is_override``. Both are
set when the line is written. Case lines and table row lines are listed
together, newest first.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, aliased

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope, require_scope
from tracecat.change_sets.enums import ChangeActorType, OverrideKind
from tracecat.change_sets.schemas import (
    ChangeSetRead,
    OverriddenChangeRead,
    OverrideListRead,
    OverrideRead,
    OverrideRecord,
)
from tracecat.change_sets.service import ChangeSetService
from tracecat.change_sets.types import OverrideFilters
from tracecat.change_sets.values import stub_unserializable_cells
from tracecat.db.models import CaseEventChange, ChangeSet, TableRowChange
from tracecat.exceptions import TracecatValidationError
from tracecat.logger import logger
from tracecat.pagination import Page, PageParams, paginate
from tracecat.service import BaseWorkspaceService

_SCOPES = {OverrideKind.CASE: "case:read", OverrideKind.TABLE_ROW: "table:read"}

EXPORT_MAX_RECORDS = 50_000
"""Most records one export returns. The rest are read by resuming from the
cursor the export ends with."""

_EXPORT_PAGE_SIZE = config.TRACECAT__LIMIT_CURSOR_MAX
"""Overrides an export reads per query."""


@dataclass(frozen=True, slots=True)
class OverrideExportCutOff:
    """An export stopped before its last record: resume it from ``next_cursor``."""

    next_cursor: str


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
        result = await self._rows(filters, page)
        actors = await self.change_sets.named_actors_by_id(
            _change_set_ids(result.items)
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

    async def export_records(
        self,
        filters: OverrideFilters,
        cursor: str | None = None,
        max_records: int = EXPORT_MAX_RECORDS,
    ) -> AsyncIterator[OverrideRecord | OverrideExportCutOff]:
        """Overrides as dataset records, newest first, read a page at a time.

        Each page is read in its own short database session, so a slow reader
        holds no connection between pages. Same filters, scopes and errors as
        ``list_overrides``.

        Stops after ``max_records`` records, so a stream's memory and run time
        stay bounded however many overrides match. When records are left, or
        a page fails after the first, the last item is an
        ``OverrideExportCutOff`` with the cursor to resume from. An error
        reading the first page is raised.

        Args:
            filters: Which overrides.
            cursor: Resume from this cursor, from an earlier cut-off.
            max_records: Most records to return.
        """
        count = 0
        while True:
            page = PageParams(
                limit=min(_EXPORT_PAGE_SIZE, max_records - count), cursor=cursor
            )
            try:
                async with OverridesService.with_session(role=self.role) as service:
                    records, next_cursor = await service._records(filters, page)
            except Exception:
                if count == 0:
                    raise
                assert cursor is not None
                logger.exception("Override export stopped early", next_cursor=cursor)
                yield OverrideExportCutOff(next_cursor=cursor)
                return
            for record in records:
                yield record
            count += len(records)
            if next_cursor is None:
                return
            cursor = next_cursor
            if count >= max_records:
                yield OverrideExportCutOff(next_cursor=cursor)
                return

    @require_scope("case:read", "table:read", require_all=False)
    async def _records(
        self, filters: OverrideFilters, page: PageParams
    ) -> tuple[list[OverrideRecord], str | None]:
        """A page of records and the next page's cursor.

        Reads the change sets behind them, but not the actors' names or the
        people they name, which records leave out.
        """
        result = await self._rows(filters, page)
        actors = {
            change_set.id: ChangeSetRead.model_validate(change_set)
            for change_set in await self.change_sets.by_id(
                _change_set_ids(result.items)
            )
        }
        records = [
            _override_record(row.read(actors), self.workspace_id)
            for row in result.items
        ]
        return records, result.next_cursor

    async def _rows(self, filters: OverrideFilters, page: PageParams) -> Page[_Row]:
        """A page of overrides, both kinds in one union, before actors are read."""
        kinds = self._kinds(filters)
        branches: list[sa.Select[Any]] = []
        if OverrideKind.CASE in kinds:
            branches.append(self._case_overrides(filters))
        if OverrideKind.TABLE_ROW in kinds:
            branches.append(self._table_overrides(filters))
        overrides = sa.union_all(*branches).subquery("overrides")
        return await paginate(
            self.session,
            sa.select(*overrides.c),
            page=page,
            order_by=(overrides.c.created_at.desc(), overrides.c.id.desc()),
            row_factory=_Row.from_values,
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
            overridden.old_value.label("overridden_old"),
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
            overridden.old.label("overridden_old"),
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


def _change_set_ids(rows: Sequence[_Row]) -> set[uuid.UUID]:
    """The change sets of both changes of each override."""
    return {
        change_set_id
        for row in rows
        for change_set_id in (row.change_set_id, row.overridden_change_set_id)
    }


def _override_record(item: OverrideRead, workspace_id: uuid.UUID) -> OverrideRecord:
    """An override as a dataset record: the value before, the agent's, and the person's."""
    agent = item.overridden.actor
    session_id = agent.actor_id if agent.actor_type == ChangeActorType.AGENT else None
    human = item.actor
    return OverrideRecord(
        kind=item.kind,
        override_id=item.id,
        overridden_id=item.overridden.id,
        case_id=item.case_id,
        field_key=item.field_key,
        table_id=item.table_id,
        row_id=item.row_id,
        columns=item.columns,
        before_value=item.overridden.old,
        agent_value=item.overridden.value,
        human_value=(
            _pick_columns(item.new, item.columns)
            if item.columns is not None
            else item.new
        ),
        agent_changed_at=item.overridden.created_at,
        human_changed_at=item.created_at,
        agent_actor_type=agent.actor_type,
        agent_via=agent.via,
        agent_preset_id=agent.agent_preset_id,
        agent_preset_version_id=agent.agent_preset_version_id,
        agent_session_id=session_id,
        tool_call_id=agent.tool_call_id,
        wf_exec_id=agent.wf_exec_id,
        transcript_url=(
            _agent_session_url(workspace_id, session_id, agent.agent_preset_id)
            if session_id is not None
            else None
        ),
        human_user_id=(
            human.actor_id if human.actor_type == ChangeActorType.USER else None
        ),
    )


def _agent_session_url(
    workspace_id: uuid.UUID, session_id: uuid.UUID, agent_preset_id: uuid.UUID | None
) -> str:
    """App-relative link to an agent session's transcript, as the app routes to it.

    A preset agent's session opens in the preset's live chat tab. A session
    without a preset opens as a workspace chat.
    """
    # Mirrors the frontend routes: the trigger runs list's link in
    # frontend/src/components/triggers/trigger-runs.tsx, and
    # frontend/src/app/workspaces/[workspaceId]/chat/[chatId]. Change both
    # together.
    if agent_preset_id is not None:
        return (
            f"/workspaces/{workspace_id}/agents/{agent_preset_id}"
            f"?tab=live-chat&session={session_id}"
        )
    return f"/workspaces/{workspace_id}/chat/{session_id}"


def _pick_columns(
    values: dict[str, Any] | None, columns: Sequence[str]
) -> dict[str, Any] | None:
    """The given columns of a row line's values; null when the line has none."""
    if values is None:
        return None
    return {name: values[name] for name in columns if name in values}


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
    overridden_old: Any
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
            overridden_old,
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
        if columns is not None:
            # A table row's overridden values: only the columns overridden.
            columns = [str(name) for name in columns]
            assert overridden_old is None or isinstance(overridden_old, dict)
            assert overridden_value is None or isinstance(overridden_value, dict)
            overridden_old = _pick_columns(overridden_old, columns)
            overridden_value = _pick_columns(overridden_value, columns)
            # Table lines are capped in SQL by size only, so a cell nested too
            # deeply to serialize is stubbed here, as row history does.
            if isinstance(old, dict):
                old = stub_unserializable_cells(old)
            if isinstance(new, dict):
                new = stub_unserializable_cells(new)
            overridden_old = stub_unserializable_cells(overridden_old)
            overridden_value = stub_unserializable_cells(overridden_value)
        return cls(
            kind=OverrideKind(kind),
            id=id,
            case_id=case_id,
            field_key=field_key,
            table_id=table_id,
            row_id=row_id,
            columns=columns,
            old=old,
            new=new,
            created_at=created_at,
            change_set_id=change_set_id,
            overridden_id=overridden_id,
            overridden_old=overridden_old,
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
                old=self.overridden_old,
                value=self.overridden_value,
                created_at=self.overridden_at,
                actor=actors[self.overridden_change_set_id],
            ),
        )
