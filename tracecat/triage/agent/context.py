"""The case context the triage agent investigates, rendered as untrusted data."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.service import CasesService
from tracecat.exceptions import TracecatNotFoundError
from tracecat.triage.agent.sanitize import Untrusted, UntrustedTag, wrap_untrusted

MAX_TITLE_CHARS = 1_000
MAX_DESCRIPTION_CHARS = 20_000
MAX_PAYLOAD_CHARS = 60_000
MAX_TAGS_CHARS = 2_000
MAX_FIELDS_CHARS = 10_000
MAX_LINKED_ROWS_CHARS = 30_000
MAX_LINKED_ROWS = 50


@dataclass(frozen=True, slots=True)
class LinkedRow:
    link_id: uuid.UUID
    """``case_table_row.id``: what a linked-row citation names."""
    table_id: uuid.UUID
    table_name: str | None
    row_id: uuid.UUID
    row_data: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class CaseContext:
    case_id: uuid.UUID
    short_id: str
    severity: CaseSeverity
    priority: CasePriority
    status: CaseStatus
    title: str
    description: str
    payload: dict[str, Any] | None
    tags: tuple[str, ...]
    fields: dict[str, Any]
    field_names: tuple[str, ...]
    """Custom fields the workspace defines, set on this case or not."""
    linked_rows: tuple[LinkedRow, ...]


async def load_case_context(cases: CasesService, case_id: uuid.UUID) -> CaseContext:
    """Read a case's title, description, payload, tags, fields and linked rows.

    Raises:
        TracecatNotFoundError: The case does not exist.
    """
    case = await cases.get_case(case_id)
    if case is None:
        raise TracecatNotFoundError(f"Case '{case_id}' not found")
    tags = await cases.tags.list_tags_for_case(case.id)
    columns = await cases.fields.get_columns() or []
    fields = await cases.fields.get_fields(case) or {}
    rows = await CaseTableRowsService(cases.session, cases.role).list_rows(
        case_id=case.id, limit=MAX_LINKED_ROWS
    )
    return CaseContext(
        case_id=case.id,
        short_id=case.short_id,
        severity=case.severity,
        priority=case.priority,
        status=case.status,
        title=case.summary,
        description=case.description,
        payload=case.payload,
        tags=tuple(tag.name for tag in tags),
        fields={name: value for name, value in fields.items() if value is not None},
        field_names=tuple(column["name"] for column in columns),
        linked_rows=tuple(
            LinkedRow(
                link_id=row.id,
                table_id=row.table_id,
                table_name=row.table_name,
                row_id=row.row_id,
                row_data=row.row_data,
            )
            for row in rows.items
        ),
    )


def case_context_blocks(context: CaseContext) -> dict[UntrustedTag, Untrusted]:
    """Each part of the case as its own untrusted block, by tag."""
    tags = (
        UntrustedTag.CASE_TITLE,
        UntrustedTag.CASE_DESCRIPTION,
        UntrustedTag.CASE_PAYLOAD,
        UntrustedTag.CASE_TAGS,
        UntrustedTag.CASE_FIELDS,
        UntrustedTag.LINKED_ROWS,
    )
    return dict(zip(tags, _case_context_blocks(context), strict=True))


def _case_context_blocks(context: CaseContext) -> tuple[Untrusted, ...]:
    rows = [
        {
            "link_id": str(row.link_id),
            "table_id": str(row.table_id),
            "table_name": row.table_name,
            "row_id": str(row.row_id),
            "row_data": row.row_data,
        }
        for row in context.linked_rows
    ]
    fields = {"defined_fields": list(context.field_names), "values": context.fields}
    return (
        wrap_untrusted(
            UntrustedTag.CASE_TITLE, context.title, max_chars=MAX_TITLE_CHARS
        ),
        wrap_untrusted(
            UntrustedTag.CASE_DESCRIPTION,
            context.description,
            max_chars=MAX_DESCRIPTION_CHARS,
        ),
        wrap_untrusted(
            UntrustedTag.CASE_PAYLOAD,
            context.payload or {},
            max_chars=MAX_PAYLOAD_CHARS,
        ),
        wrap_untrusted(
            UntrustedTag.CASE_TAGS, list(context.tags), max_chars=MAX_TAGS_CHARS
        ),
        wrap_untrusted(UntrustedTag.CASE_FIELDS, fields, max_chars=MAX_FIELDS_CHARS),
        wrap_untrusted(UntrustedTag.LINKED_ROWS, rows, max_chars=MAX_LINKED_ROWS_CHARS),
    )


def render_case_context(context: CaseContext) -> str:
    """The case as delimited, escaped, size-capped untrusted blocks."""
    return "\n".join(block.xml for block in _case_context_blocks(context))


def case_context_signals(context: CaseContext) -> list[str]:
    """Prompt-injection patterns found anywhere in the case context."""
    found = {
        signal.value
        for block in _case_context_blocks(context)
        for signal in block.signals
    }
    return sorted(found)
