"""Record table row changes in the statement that writes the rows.

Every row write to a workspace table also inserts one ``table_row_change``
line per changed row, in the same statement, so the lines commit or roll back
with the rows and cost no extra round trip. ``wrap_row_write`` turns the
write into::

    WITH __tc_written AS (<insert, update, upsert or delete> RETURNING ...),
         __tc_old_rows AS (<the rows before the write>),   -- updates only
         queued AS (INSERT INTO event_outbox ...),         -- table triggers
         __tc_audited AS (INSERT INTO table_row_change ...)
    SELECT <output> FROM __tc_written

A line is:

- insert: ``new`` is the whole visible row, ``old`` is null;
- update: ``old`` and ``new`` hold only the columns the write set that now
  hold a different value; a row where none did gets no line;
- delete: ``old`` is the whole visible row, ``new`` is null.

A person's direct write also sets each line's ``supersedes_change_id`` to
the line it replaced, and ``is_override`` when that line is automated (see
``_superseded``), in the same statement; other writes skip that lookup.

An upsert writes an insert or an update line per row, by the row's ``xmax``.
Update and upsert paths lock their rows first (``triggers.lock_rows``), so the
old values are the ones the write replaced, even with concurrent writers.

Values are capped per column: a line whose JSON is over 64 KB has each value
over 64 KB replaced by ``{"truncated": true, "sha256": ..., "bytes": ...}``
(the hash is over Postgres's JSON text of the value). Capping per column keeps
the other columns of a row with one large value readable; checking the whole
line first keeps that work off the common, small lines.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import LateralFromClause

from tracecat.change_sets.service import is_automated
from tracecat.change_sets.values import MAX_VALUE_BYTES
from tracecat.db.models import ChangeSet, TableRowChange
from tracecat.tables.enums import RowChangeOperation
from tracecat.tables.triggers import TableTriggerPlan, queue_trigger_events

# Names the statement adds. User columns cannot start with the internal
# prefix, so these never collide with the written row's columns.
_OLD_ID = "__tc_old_id"
_OLD = "__tc_old_"
_OLD_ROW = "__tc_old_row"
_OLD_SRC = "__tc_old_src"
_INSERTED = "__tc_inserted"
_WRITTEN = "__tc_written"
_OLD_ROWS = "__tc_old_rows"
_LINES = "__tc_lines"
_EACH = "__tc_each"
_PRIOR = "__tc_prior"
_PRIOR_CHANGE_SET = "__tc_prior_change_set"
_KEYS = "__tc_keys"
_LATEST = "__tc_latest"
_SUPERSEDED = "__tc_superseded"

_MAX_BYTES = sa.literal_column(str(MAX_VALUE_BYTES))
_NULL_JSON = sa.cast(sa.null(), JSONB)


@dataclass(frozen=True, slots=True)
class RowAudit:
    """Where a write's history lines go, and the change set that made them."""

    workspace_id: uuid.UUID
    table_id: uuid.UUID
    change_set_id: uuid.UUID
    human: bool
    """A person's direct write: each line records the line it supersedes."""


def wrap_row_write(
    write: sa.Insert | sa.Update | sa.Delete,
    *,
    output: Sequence[str],
    plan: TableTriggerPlan | None,
    audit: RowAudit | None,
    old_rows: sa.Select[Any] | None = None,
    compared: Sequence[str] = (),
    upsert: bool = False,
) -> sa.Select[Any]:
    """Wrap a row write so the same statement records its changes.

    Args:
        write: The insert, update, upsert or delete, returning the visible
            columns.
        output: Which columns the statement returns, as ``write`` did.
        plan: The table triggers to queue events for, if any.
        audit: Where to write history lines, if the table records them.
        old_rows: For updates and upserts, a select of the visible columns
            over the rows the write may change, read after they are locked.
            None means every written row is an insert (or, for a delete, a
            removed row).
        compared: The columns the write sets. An update counts as a change
            only when one of them now holds a different value.
        upsert: ``write`` is an ``INSERT ... ON CONFLICT``. Each row is an
            insert or an update by its ``xmax``, which is exact even when
            another writer inserted the key after this statement's snapshot.
            Such an update has no old row to compare, so it counts as changed:
            its trigger event has ``previous`` null, and its history line has
            ``old`` null and ``new`` the non-null values it set.

    Returns:
        The statement; it selects ``output`` from the written rows. With
        neither ``plan`` nor ``audit`` it does nothing else, and ``old_rows``
        is not read.
    """
    if plan is None and audit is None:
        bare = write.cte(_WRITTEN)
        return sa.select(*(bare.c[name] for name in output))
    if upsert:
        # A row the statement inserted has xmax 0; one it updated, its own xid.
        write = write.returning(sa.literal_column("xmax = 0").label(_INSERTED))
    written = write.cte(_WRITTEN)
    source: sa.FromClause = written
    delete = isinstance(write, sa.Delete)
    inserted: ColumnElement[bool] = (
        written.c[_INSERTED]
        if upsert
        else (sa.true() if old_rows is None and not delete else sa.false())
    )
    # Trigger payloads take the same values (``TableTriggerOperation``).
    operation: ColumnElement[str] = (
        sa.literal(RowChangeOperation.DELETE.value, sa.Text)
        if delete
        else sa.case(
            (inserted, sa.literal(RowChangeOperation.INSERT.value, sa.Text)),
            else_=sa.literal(RowChangeOperation.UPDATE.value, sa.Text),
        )
    )
    row: ColumnElement[Any] = sa.func.to_jsonb(written.table_valued())
    if upsert:
        row = row.op("-")(sa.literal(_INSERTED, sa.Text))

    old: sa.CTE | None = None
    changed: ColumnElement[bool] = sa.true()
    if old_rows is not None:
        # Prefixed names, so the filters' unqualified columns can only mean
        # the written row. The whole old row rides along as one record for
        # trigger payloads; a row with no old row (inserted, or written
        # concurrently) gets null.
        old_src = old_rows.subquery(_OLD_SRC)
        old_columns: list[ColumnElement[Any]] = [
            old_src.c.id.label(_OLD_ID),
            *(old_src.c[name].label(f"{_OLD}{i}") for i, name in enumerate(compared)),
        ]
        if plan is not None:
            old_columns.append(old_src.table_valued().label(_OLD_ROW))
        old = sa.select(*old_columns).cte(_OLD_ROWS)
        changed = sa.or_(
            inserted,
            # Updated, but not in the snapshot: written concurrently.
            old.c[_OLD_ID].is_(None),
            *(
                old.c[f"{_OLD}{i}"].is_distinct_from(written.c[name])
                for i, name in enumerate(compared)
            ),
        )
        source = written.outerjoin(old, old.c[_OLD_ID] == written.c.id)

    stmt = sa.select(*(written.c[name] for name in output))
    if plan is not None:
        previous = sa.func.to_jsonb(old.c[_OLD_ROW]) if old is not None else sa.null()
        payload = sa.func.jsonb_build_object(
            "operation", operation, "row", row, "previous", previous
        )
        stmt = stmt.add_cte(
            queue_trigger_events(
                plan, source, inserted=inserted, changed=changed, payload=payload
            )
        )
    if audit is not None:
        lines = _lines(
            written,
            source,
            old,
            row=row,
            operation=operation,
            inserted=inserted,
            changed=changed,
            compared=compared,
        )
        stmt = stmt.add_cte(_audited(audit, lines))
    return stmt


def _lines(
    written: sa.CTE,
    source: sa.FromClause,
    old: sa.CTE | None,
    *,
    row: ColumnElement[Any],
    operation: ColumnElement[str],
    inserted: ColumnElement[bool],
    changed: ColumnElement[bool],
    compared: Sequence[str],
) -> sa.Subquery:
    """One line per changed row, before values are capped."""
    old_json: ColumnElement[Any]
    new_json: ColumnElement[Any]
    if old is None:
        # Every row is an insert (the whole new row) or, for a delete, a
        # removed row (the whole old row).
        old_json = sa.case((inserted, _NULL_JSON), else_=row)
        new_json = sa.case((inserted, row), else_=_NULL_JSON)
    else:
        old_values = [old.c[f"{_OLD}{i}"] for i in range(len(compared))]
        new_values = [written.c[name] for name in compared]
        old_json = sa.case(
            (sa.or_(inserted, old.c[_OLD_ID].is_(None)), _NULL_JSON),
            else_=_changed_values(compared, old_values, new_values),
        )
        new_json = sa.case(
            (inserted, row),
            else_=_changed_values(compared, new_values, old_values),
        )
    # OFFSET 0 keeps Postgres from inlining this select, so each line's JSON
    # is built once, not once per use in the cap.
    return (
        sa.select(
            written.c.id.label("row_id"),
            operation.label("operation"),
            old_json.label("old"),
            new_json.label("new"),
        )
        .select_from(source)
        .where(changed)
        .offset(0)
        .subquery(_LINES)
    )


def _changed_values(
    names: Sequence[str],
    values: Sequence[ColumnElement[Any]],
    others: Sequence[ColumnElement[Any]],
) -> ColumnElement[Any]:
    """``{name: value}`` for each column whose value differs from the other."""
    result: ColumnElement[Any] = sa.literal_column("'{}'::jsonb")
    for name, value, other in zip(names, values, others, strict=True):
        result = result.op("||")(
            sa.case(
                (
                    value.is_distinct_from(other),
                    sa.func.jsonb_build_object(name, sa.func.to_jsonb(value)),
                ),
                else_=sa.literal_column("'{}'::jsonb"),
            )
        )
    return result


def _audited(audit: RowAudit, lines: sa.Subquery) -> sa.CTE:
    """``INSERT INTO table_row_change`` the lines, with large values capped."""
    source: sa.FromClause = lines
    supersedes: ColumnElement[Any] = sa.cast(sa.null(), UUID(as_uuid=True))
    is_override: ColumnElement[bool] = sa.false()
    if audit.human:
        superseded = _superseded(audit, lines)
        source = lines.outerjoin(superseded, sa.true())
        supersedes = superseded.c.id
        is_override = sa.func.coalesce(superseded.c.automated, sa.false())
    return (
        sa.insert(TableRowChange)
        .from_select(
            [
                "workspace_id",
                "table_id",
                "row_id",
                "operation",
                "old",
                "new",
                "change_set_id",
                "supersedes_change_id",
                "is_override",
                "created_at",
            ],
            sa.select(
                sa.literal(audit.workspace_id, UUID(as_uuid=True)),
                sa.literal(audit.table_id, UUID(as_uuid=True)),
                lines.c.row_id,
                lines.c.operation,
                _capped(lines.c.old),
                _capped(lines.c.new),
                sa.literal(audit.change_set_id, UUID(as_uuid=True)),
                supersedes,
                is_override,
                # Read as each line is written, after the write took its row
                # locks: a write that waited for another on the same row is
                # later than it, and lines of one transaction keep their order.
                sa.func.clock_timestamp(),
            ).select_from(source),
            include_defaults=False,
        )
        .cte("__tc_audited")
    )


def _superseded(audit: RowAudit, lines: sa.Subquery) -> LateralFromClause:
    """The line each of a person's lines supersedes, and whether it is automated.

    A lateral subquery, so the lookup runs in the same statement as the write.
    Each column the line touches (the changed columns of an update, every
    column of an insert or a delete) has a predecessor: the row's latest line
    from another change set that touched that column. The line supersedes
    the most recent automated predecessor if there is one, else the most
    recent. So a column a person last wrote does not hide another column an
    agent last wrote. If two different automated lines are predecessors, only
    the most recent is credited; the override lists the columns whose
    predecessor it is. Lines of this transaction's own change set are skipped,
    so a row changed twice in one request still points at the value from
    before it.

    Update paths lock their rows before this statement starts, so its snapshot
    already holds every line a concurrent writer committed for them. One case
    is not covered: an upsert whose key another writer inserts after this
    statement's snapshot updates that row without seeing its insert line, so
    the person's line supersedes nothing. That needs two writers to race on a
    new key, and the history lines themselves stay correct.
    """
    prior = TableRowChange.__table__.alias(_PRIOR)
    keys = (
        sa.func.jsonb_object_keys(sa.func.coalesce(lines.c.new, lines.c.old))
        .table_valued("key")
        .render_derived(name=_KEYS)
    )
    latest = (
        sa.select(prior.c.id, prior.c.created_at, prior.c.change_set_id)
        .where(
            # Leads the (workspace_id, table_id, row_id, created_at) index.
            prior.c.workspace_id == sa.literal(audit.workspace_id, UUID(as_uuid=True)),
            prior.c.table_id == sa.literal(audit.table_id, UUID(as_uuid=True)),
            prior.c.row_id == lines.c.row_id,
            prior.c.change_set_id.is_distinct_from(
                sa.literal(audit.change_set_id, UUID(as_uuid=True))
            ),
            sa.or_(prior.c.new.has_key(keys.c.key), prior.c.old.has_key(keys.c.key)),
        )
        .order_by(prior.c.created_at.desc(), prior.c.id.desc())
        .limit(1)
        # Two levels down from the lines, so not correlated automatically.
        .correlate(lines, keys)
        .lateral(_LATEST)
    )
    change_set = aliased(ChangeSet, name=_PRIOR_CHANGE_SET)
    automated = sa.func.coalesce(is_automated(change_set), sa.false())
    return (
        sa.select(latest.c.id, automated.label("automated"))
        .select_from(keys)
        .join(latest, sa.true())
        .outerjoin(
            change_set,
            (change_set.id == latest.c.change_set_id)
            & (
                change_set.workspace_id
                == sa.literal(audit.workspace_id, UUID(as_uuid=True))
            ),
        )
        .order_by(automated.desc(), latest.c.created_at.desc(), latest.c.id.desc())
        .limit(1)
        .lateral(_SUPERSEDED)
    )


def _capped(line: ColumnElement[Any]) -> ColumnElement[Any]:
    """The line, with each top-level value over the cap replaced by a stub.

    Only a line over the cap as a whole can hold such a value, so smaller
    lines skip the per-value pass.
    """
    each = sa.func.jsonb_each(line).table_valued("key", "value").alias(_EACH)
    value_text = sa.cast(each.c.value, sa.Text)
    per_value = (
        sa.select(
            sa.func.jsonb_object_agg(
                each.c.key,
                sa.case(
                    (sa.func.octet_length(value_text) > _MAX_BYTES, _stub(value_text)),
                    else_=each.c.value,
                ),
            )
        )
        .select_from(each)
        .scalar_subquery()
    )
    return sa.case(
        (sa.func.octet_length(sa.cast(line, sa.Text)) > _MAX_BYTES, per_value),
        else_=line,
    )


def _stub(value_text: ColumnElement[str]) -> ColumnElement[Any]:
    """The stub ``tracecat.change_sets.values.cap_value`` stores, built in SQL."""
    return sa.func.jsonb_build_object(
        sa.literal_column("'truncated'"),
        sa.true(),
        sa.literal_column("'sha256'"),
        sa.func.encode(
            sa.func.sha256(sa.func.convert_to(value_text, sa.literal_column("'UTF8'"))),
            sa.literal_column("'hex'"),
        ),
        sa.literal_column("'bytes'"),
        sa.func.octet_length(value_text),
    )
