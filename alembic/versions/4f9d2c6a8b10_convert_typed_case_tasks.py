"""Freeze typed case tasks as plain tasks before retiring case types.

Revision ID: 4f9d2c6a8b10
Revises: a984e994a98e
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

import meteorjson as orjson
import sqlalchemy as sa

from alembic import op
from tracecat.identifiers.workflow import WorkspaceUUID

revision: str = "4f9d2c6a8b10"
down_revision: str = "a984e994a98e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MAX_TABLE_ROWS = 20
MAX_TABLE_COLUMNS = 20
MAX_CELL_LENGTH = 200
MAX_VALUE_LENGTH = 1000
MAX_RENDERED_TITLE_LENGTH = 500
MAX_RENDERED_DESCRIPTION_LENGTH = 20_000

_BLOCK = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_REFERENCE = re.compile(r"\A\s*case\.(fields|tables)\.([A-Za-z_][A-Za-z0-9_]*)\s*\Z")
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+\-!|~$])")
_WHITESPACE = re.compile(r"\s+")


class ExpressionKind(StrEnum):
    FIELD = "fields"
    TABLE = "tables"


@dataclass(frozen=True, slots=True)
class Reference:
    """One ``${{ case.<kind>.<name> }}`` occurrence."""

    kind: ExpressionKind
    name: str


@dataclass(frozen=True, slots=True)
class TableData:
    """Rows of a table linked to a case, already capped by the caller."""

    columns: Sequence[str]
    rows: Sequence[Mapping[str, Any]]
    total: int


@dataclass(frozen=True, slots=True)
class RenderValues:
    """What expressions resolve against. A missing name renders as empty text."""

    fields: Mapping[str, Any]
    tables: Mapping[str, TableData]


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(value: object) -> str:
    """One-line text for a field value."""
    match value:
        case None:
            return ""
        case str():
            text = value
        case bool():
            text = "true" if value else "false"
        case list() | tuple():
            text = ", ".join(_plain(item) for item in value)
        case dict():
            text = orjson.dumps(value, default=str).decode()
        case _:
            text = str(value)
    return _WHITESPACE.sub(" ", text).strip()


def _escape_markdown(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


def _markdown_table(table: TableData) -> str:
    columns = list(table.columns)[:MAX_TABLE_COLUMNS]
    if not columns:
        return "_No rows_"
    lines = [
        "| " + " | ".join(_escape_markdown(column) for column in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    rows = list(table.rows)[:MAX_TABLE_ROWS]
    for row in rows:
        cells = [
            _escape_markdown(_truncate(_plain(row.get(column)), MAX_CELL_LENGTH))
            for column in columns
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if not rows:
        return "\n".join(lines) + "\n\n_No rows_"
    if (hidden := table.total - len(rows)) > 0:
        lines.append(f"\n_{hidden} more rows not shown_")
    return "\n".join(lines)


def render(text: str, values: RenderValues, *, markdown: bool) -> str:

    def replace(match: re.Match[str]) -> str:
        parsed = _REFERENCE.match(match.group(1))
        if parsed is None:
            return match.group(0)
        reference = Reference(
            kind=ExpressionKind(parsed.group(1)), name=parsed.group(2)
        )
        if reference.kind is ExpressionKind.TABLE:
            if not markdown or (table := values.tables.get(reference.name)) is None:
                return ""
            return _markdown_table(table)
        value = _truncate(_plain(values.fields.get(reference.name)), MAX_VALUE_LENGTH)
        return _escape_markdown(value) if markdown else value

    rendered = _BLOCK.sub(replace, text)
    limit = MAX_RENDERED_DESCRIPTION_LENGTH if markdown else MAX_RENDERED_TITLE_LENGTH
    return _truncate(rendered, limit)


def _reflect(conn: sa.Connection, schema: str, name: str) -> sa.Table | None:
    if not sa.inspect(conn).has_table(name, schema=schema):
        return None
    return sa.Table(
        name, sa.MetaData(), schema=schema, autoload_with=conn, resolve_fks=False
    )


def _values(
    conn: sa.Connection,
    workspace_id: UUID,
    case_id: UUID,
    definition: Mapping[str, Any],
    texts: Sequence[str],
) -> RenderValues:
    suffix = WorkspaceUUID.new(workspace_id).short()
    names: set[str] = set()
    tables: set[str] = set()
    for text in texts:
        for block in _BLOCK.finditer(text):
            if match := _REFERENCE.match(block[1]):
                (names if match[1] == "fields" else tables).add(match[2])
    fields: dict[str, Any] = {}
    names.intersection_update(definition.get("fields", []))
    if names:
        source = _reflect(conn, f"custom_fields_{suffix}", "case_fields")
        if source is not None:
            columns = [source.c[name] for name in sorted(names) if name in source.c]
            if columns:
                result = conn.execute(
                    sa.select(*columns).where(source.c.case_id == case_id)
                ).first()
                if result is not None:
                    fields.update(
                        zip((column.name for column in columns), result, strict=True)
                    )
    table_values: dict[str, TableData] = {}
    for name in sorted(tables.intersection(definition.get("tables", []))):
        table_id = conn.scalar(
            sa.text("SELECT id FROM tables WHERE workspace_id = :ws AND name = :name"),
            {"ws": workspace_id, "name": name},
        )
        if table_id is None:
            continue
        columns = list(
            conn.execute(
                sa.text("SELECT name FROM table_column WHERE table_id = :id"),
                {"id": table_id},
            ).scalars()
        )
        params = {"ws": workspace_id, "case": case_id, "table": table_id}
        link_filter = "workspace_id = :ws AND case_id = :case AND table_id = :table"
        links = (
            conn.execute(
                sa.text(
                    "SELECT row_id FROM case_table_row WHERE "
                    + link_filter
                    + " ORDER BY created_at DESC, id DESC LIMIT 20"
                ),
                params,
            )
            .scalars()
            .all()
        )
        total = (
            conn.scalar(
                sa.text("SELECT count(*) FROM case_table_row WHERE " + link_filter),
                params,
            )
            or 0
        )
        rows: list[dict[str, Any]] = []
        source = _reflect(conn, f"tables_{suffix}", name) if links else None
        if source is not None:
            visible = [source.c[col] for col in columns if col in source.c]
            found = {
                row[0]: dict(
                    zip((column.name for column in visible), row[1:], strict=True)
                )
                for row in conn.execute(
                    sa.select(source.c.id, *visible).where(source.c.id.in_(links))
                )
            }
            rows = [found[row_id] for row_id in links if row_id in found]
        table_values[name] = TableData(columns, rows, total)
    return RenderValues(fields, table_values)


def upgrade() -> None:
    conn = op.get_bind()
    # Enforce the cutover at the write boundary, including old pods during rollout.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.alter_column(
        "case_task", "title", existing_type=sa.String(255), type_=sa.String(500)
    )
    op.alter_column(
        "case_task",
        "description",
        existing_type=sa.String(1000),
        type_=sa.String(20_000),
    )
    op.execute(
        'ALTER TABLE "case" ADD CONSTRAINT ck_case_retired_type_pin '
        "CHECK (case_type_version_id IS NULL) NOT VALID"
    )
    op.execute(
        "ALTER TABLE case_task ADD CONSTRAINT ck_case_task_retired_type_position "
        "CHECK (position IS NULL) NOT VALID"
    )
    last_id = 0
    while (
        cases := conn.execute(
            sa.text("""
            SELECT c.surrogate_id, c.id, c.workspace_id, v.definition
            FROM "case" c
            JOIN case_type_version v ON c.case_type_version_id = v.id
                                    AND c.workspace_id = v.workspace_id
            WHERE c.surrogate_id > :last_id
            ORDER BY c.surrogate_id
            LIMIT 250
        """),
            {"last_id": last_id},
        )
        .tuples()
        .all()
    ):
        last_id = cases[-1][0]
        for _, case_id, workspace_id, definition in cases:
            ordered = [
                task
                for group in definition.get("task_groups", [])
                for task in group["tasks"]
            ] + definition.get("tasks", [])
            tasks = (
                conn.execute(
                    sa.text("""
                    SELECT id, position FROM case_task
                    WHERE workspace_id = :workspace_id AND case_id = :case_id
                      AND position IS NOT NULL
                """),
                    {"workspace_id": workspace_id, "case_id": case_id},
                )
                .tuples()
                .all()
            )
            if not tasks:
                continue
            if any(not 0 <= position < len(ordered) for _, position in tasks):
                raise RuntimeError(
                    "A case task position is outside its pinned definition"
                )
            specs = [ordered[position] for _, position in tasks]
            values = _values(
                conn,
                workspace_id,
                case_id,
                definition,
                [
                    text
                    for spec in specs
                    for text in (spec["title"], spec.get("description"))
                    if text is not None
                ],
            )
            updates = []
            for (task_id, _), spec in zip(tasks, specs, strict=True):
                description = spec.get("description")
                updates.append(
                    {
                        "id": task_id,
                        "title": render(spec["title"], values, markdown=False),
                        "description": None
                        if description is None
                        else render(description, values, markdown=True),
                    }
                )
            conn.execute(
                sa.text("""
                    UPDATE case_task SET title = :title, description = :description,
                        position = NULL WHERE id = :id
                """),
                updates,
            )
    op.execute(
        'UPDATE "case" SET case_type_version_id = NULL WHERE case_type_version_id IS NOT NULL'
    )
    op.execute('ALTER TABLE "case" VALIDATE CONSTRAINT ck_case_retired_type_pin')
    op.execute(
        "ALTER TABLE case_task VALIDATE CONSTRAINT ck_case_task_retired_type_position"
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Converted tasks cannot be repinned or unrendered. Restore a database "
        "snapshot from before this revision to recover typed cases."
    )
