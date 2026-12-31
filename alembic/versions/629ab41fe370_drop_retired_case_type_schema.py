"""Drop retired case type schema after the case type removal release.

Revision ID: 629ab41fe370
Revises: 4f9d2c6a8b10

Restore a pre-upgrade database backup to recover retired metadata.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

import meteorjson as orjson
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.identifiers.workflow import WorkspaceUUID

revision: str = "629ab41fe370"
down_revision: str = "4f9d2c6a8b10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MAX_TABLE_ROWS = 20
MAX_TABLE_COLUMNS = 20
MAX_CELL_LENGTH = 200
MAX_VALUE_LENGTH = 1000
MAX_RENDERED_TITLE_LENGTH = 255
MAX_RENDERED_DESCRIPTION_LENGTH = 1000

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
    if rendered == text:
        return text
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
    definition: Mapping[str, Any] | None,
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
    if definition is not None:
        names.intersection_update(definition.get("fields", []))
        tables.intersection_update(definition.get("tables", []))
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
    for name in sorted(tables):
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


def _convert_remaining_tasks() -> None:
    conn = op.get_bind()
    last_id = 0
    while (
        cases := conn.execute(
            sa.text("""
            SELECT c.surrogate_id, c.id, c.workspace_id, v.definition
            FROM "case" c
            LEFT JOIN case_type_version v ON c.case_type_version_id = v.id
                                    AND c.workspace_id = v.workspace_id
            WHERE c.surrogate_id > :last_id
              AND (c.case_type_version_id IS NOT NULL OR EXISTS (
                  SELECT 1 FROM case_task t WHERE t.case_id = c.id
                    AND t.workspace_id = c.workspace_id AND t.position IS NOT NULL
              ))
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
            tasks = (
                conn.execute(
                    sa.text("""
                    SELECT id, title, description FROM case_task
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
            values = _values(
                conn,
                workspace_id,
                case_id,
                definition,
                [
                    text
                    for _, title, description in tasks
                    for text in (title, description)
                    if text is not None
                ],
            )
            updates = []
            for task_id, title, description in tasks:
                updates.append(
                    {
                        "id": task_id,
                        "title": render(title, values, markdown=False),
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


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DELETE FROM managed_resource WHERE resource_type = 'case_type'")
    op.execute("DELETE FROM managed_detached_copy WHERE resource_type = 'case_type'")
    op.execute(
        "DELETE FROM workspace_sync_resource_mapping WHERE resource_type = 'case_type'"
    )
    for key in ("changes", "conflicts", "delete_warnings"):
        op.get_bind().execute(
            sa.text("""
                UPDATE managed_rollout AS rollout
                SET preview = jsonb_set(preview, ARRAY[CAST(:key AS text)], (
                    SELECT coalesce(jsonb_agg(entry ORDER BY ordinal), '[]'::jsonb)
                    FROM jsonb_array_elements(rollout.preview -> CAST(:key AS text))
                        WITH ORDINALITY AS items(entry, ordinal)
                    WHERE entry ->> 'resource_type' IS DISTINCT FROM 'case_type'
                ))
                WHERE preview -> CAST(:key AS text) @> '[{"resource_type":"case_type"}]'
            """),
            {"key": key},
        )
    op.execute("""
        UPDATE case_event
        SET data = jsonb_set(data, '{snapshot}', (data -> 'snapshot') - 'case_type_version_id')
        WHERE type IN ('CASE_CREATED', 'CASE_DELETED')
          AND jsonb_typeof(data -> 'snapshot') = 'object'
          AND (data -> 'snapshot') ? 'case_type_version_id'
    """)
    op.execute("""
        UPDATE case_event_change
        SET old_value = CASE WHEN jsonb_typeof(old_value) = 'object'
                THEN old_value - 'case_type_version_id' ELSE old_value END,
            new_value = CASE WHEN jsonb_typeof(new_value) = 'object'
                THEN new_value - 'case_type_version_id' ELSE new_value END
        WHERE field_key = 'case'
          AND ((jsonb_typeof(old_value) = 'object' AND old_value ? 'case_type_version_id')
            OR (jsonb_typeof(new_value) = 'object' AND new_value ? 'case_type_version_id'))
    """)
    op.execute(
        'LOCK TABLE "case", case_task, case_task_run, case_type_version, case_type '
        "IN ACCESS EXCLUSIVE MODE"
    )
    conn = op.get_bind()
    if conn.scalar(
        sa.text("""
            SELECT EXISTS (SELECT 1 FROM "case" WHERE case_type_version_id IS NOT NULL)
                OR EXISTS (SELECT 1 FROM case_task WHERE position IS NOT NULL)
        """)
    ):
        _convert_remaining_tasks()
    op.drop_column("case", "case_type_version_id")
    op.drop_column("case_task", "position")
    op.drop_table("case_task_run")
    op.drop_table("case_type_version")
    op.drop_table("case_type")


def _record_columns() -> Sequence[
    sa.Column[UUID] | sa.Column[int] | sa.Column[datetime]
]:
    return [
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "case_type",
        *_record_columns(),
        sa.Column("ref", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("icon", sa.String(length=255), nullable=True),
        sa.Column("icon_color", sa.String(length=7), nullable=True),
        sa.Column("latest_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_type_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_type")),
        sa.UniqueConstraint(
            "workspace_id", "ref", name=op.f("uq_case_type_workspace_id_ref")
        ),
    )
    op.create_index(op.f("ix_case_type_id"), "case_type", ["id"], unique=True)
    op.execute(enable_workspace_table_rls("case_type"))
    op.create_table(
        "case_type_version",
        *_record_columns(),
        sa.Column("case_type_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_type_version_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["case_type_id"],
            ["case_type.id"],
            name=op.f("fk_case_type_version_case_type_id_case_type"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_type_version")),
        sa.UniqueConstraint(
            "case_type_id",
            "version",
            name=op.f("uq_case_type_version_case_type_id_version"),
        ),
    )
    op.create_index(
        op.f("ix_case_type_version_id"), "case_type_version", ["id"], unique=True
    )
    op.execute(enable_workspace_table_rls("case_type_version"))

    op.create_table(
        "case_task_run",
        *_record_columns(),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("wf_exec_id", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_task_run_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["case_task.id"],
            name=op.f("fk_case_task_run_task_id_case_task"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_task_run")),
        sa.UniqueConstraint(
            "workspace_id",
            "wf_exec_id",
            name=op.f("uq_case_task_run_workspace_id_wf_exec_id"),
        ),
    )
    op.create_index(op.f("ix_case_task_run_id"), "case_task_run", ["id"], unique=True)
    op.create_index(op.f("ix_case_task_run_task_id"), "case_task_run", ["task_id"])
    op.execute(enable_workspace_table_rls("case_task_run"))
    op.add_column("case_task", sa.Column("position", sa.Integer(), nullable=True))
    op.add_column("case", sa.Column("case_type_version_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_case_case_type_version_id_case_type_version",
        "case",
        "case_type_version",
        ["case_type_version_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_case_case_type_version_id",
        "case",
        ["case_type_version_id"],
        postgresql_where=sa.text("case_type_version_id IS NOT NULL"),
    )
