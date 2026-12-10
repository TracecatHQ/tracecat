"""Expressions in case type task and task group text.

This is deliberately not the workflow expression engine. Text may contain only
two forms, matched by one anchored regular expression:

    ${{ case.fields.<field> }}
    ${{ case.tables.<table> }}

Rendering replaces each form with a value looked up by name in data the caller
passes in. Nothing is evaluated, no attribute is traversed and no function is
called, so text cannot execute code or read anything but the named field or
table of the case being rendered. Substituted values are never rendered again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import meteorjson as orjson

MAX_TABLE_ROWS = 20
"""Rows of a linked table rendered into a description."""
MAX_TABLE_COLUMNS = 20
MAX_CELL_LENGTH = 200
MAX_VALUE_LENGTH = 1000
MAX_RENDERED_TITLE_LENGTH = 500
MAX_RENDERED_DESCRIPTION_LENGTH = 20_000

_OPEN = "${{"
_BLOCK = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_REFERENCE = re.compile(r"\A\s*case\.(fields|tables)\.([A-Za-z_][A-Za-z0-9_]*)\s*\Z")
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+\-!|~$])")
_WHITESPACE = re.compile(r"\s+")


class ExpressionKind(StrEnum):
    FIELD = "fields"
    TABLE = "tables"


class CaseTypeExpressionError(ValueError):
    """Text holds an expression outside the allowed forms."""


@dataclass(frozen=True, slots=True)
class Reference:
    """One ``${{ case.<kind>.<name> }}`` occurrence."""

    kind: ExpressionKind
    name: str

    @property
    def path(self) -> str:
        return f"case.{self.kind.value}.{self.name}"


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


def parse_references(text: str, *, allow_tables: bool) -> list[Reference]:
    """Return the references in ``text``, in order, or reject the text.

    Raises:
        CaseTypeExpressionError: If a ``${{`` is not one of the allowed forms,
            is not closed, or names a table where tables are not allowed.
    """
    references: list[Reference] = []
    for match in _BLOCK.finditer(text):
        inner = match.group(1)
        reference = _REFERENCE.match(inner)
        if reference is None:
            raise CaseTypeExpressionError(
                f"Unsupported expression '${{{{{inner}}}}}'. Only "
                "${{ case.fields.<field> }} and ${{ case.tables.<table> }} are allowed."
            )
        kind = ExpressionKind(reference.group(1))
        if kind is ExpressionKind.TABLE and not allow_tables:
            raise CaseTypeExpressionError(
                f"'case.tables.{reference.group(2)}' is only allowed in a task description."
            )
        references.append(Reference(kind=kind, name=reference.group(2)))
    remainder = _BLOCK.sub("", text)
    if _OPEN in remainder:
        raise CaseTypeExpressionError("Expression '${{' is not closed with '}}'.")
    return references


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(value: Any) -> str:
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


def placeholder(reference: Reference) -> str:
    """Text shown for an expression when there is no case to read values from."""
    return "{" + reference.name + "}"


def render(text: str, values: RenderValues | None, *, markdown: bool) -> str:
    """Replace each expression in ``text`` with its value.

    Args:
        text: Text already accepted by ``parse_references``. A form that is not
            allowed is left as written rather than raising, so a read never
            fails on stored text.
        values: The case's values, or None to render placeholders.
        markdown: True for a description: values are escaped for Markdown and
            tables are allowed. False for a title: plain one-line text.
    """

    def replace(match: re.Match[str]) -> str:
        parsed = _REFERENCE.match(match.group(1))
        if parsed is None:
            return match.group(0)
        reference = Reference(
            kind=ExpressionKind(parsed.group(1)), name=parsed.group(2)
        )
        if values is None:
            return placeholder(reference)
        if reference.kind is ExpressionKind.TABLE:
            if not markdown or (table := values.tables.get(reference.name)) is None:
                return ""
            return _markdown_table(table)
        value = _truncate(_plain(values.fields.get(reference.name)), MAX_VALUE_LENGTH)
        return _escape_markdown(value) if markdown else value

    rendered = _BLOCK.sub(replace, text)
    limit = MAX_RENDERED_DESCRIPTION_LENGTH if markdown else MAX_RENDERED_TITLE_LENGTH
    return _truncate(rendered, limit)
