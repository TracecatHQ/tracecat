"""Capture the SQL statements a block of test code runs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine


@contextmanager
def capture_statements(target: Engine | type[Engine] = Engine) -> Iterator[list[str]]:
    """Collect every statement sent to the database inside the block.

    Args:
        target: The engine to listen on. The default, the ``Engine`` class,
            listens on every engine, so sessions that code opens on its own
            are captured too.

    Yields:
        The statements, in the order they ran.
    """
    statements: list[str] = []

    def record(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(target, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(target, "before_cursor_execute", record)
