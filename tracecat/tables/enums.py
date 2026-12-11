from enum import StrEnum


class SqlType(StrEnum):
    """Supported SQL types."""

    TEXT = "TEXT"
    INTEGER = "INTEGER"  # Maps to BIGINT (8 bytes)
    NUMERIC = "NUMERIC"
    DATE = "DATE"
    BOOLEAN = "BOOLEAN"
    TIMESTAMPTZ = "TIMESTAMPTZ"
    JSONB = "JSONB"
    SELECT = "SELECT"
    MULTI_SELECT = "MULTI_SELECT"


class TableSchemaEventType(StrEnum):
    """Kinds of change to a table's schema, recorded in ``table_schema_event``.

    Stored as text with a CHECK constraint, so a new kind needs no enum
    migration, only a new constraint.
    """

    TABLE_CREATED = "table_created"
    """``data``: ``name`` and ``columns`` (each column's definition)."""
    TABLE_UPDATED = "table_updated"
    """``data``: ``old`` and ``new`` values of the settings that changed
    (``name``, ``audit_enabled``)."""
    TABLE_DELETED = "table_deleted"
    """``data``: the final ``name`` and ``columns``."""
    COLUMN_CREATED = "column_created"
    """``data``: ``column``, the new column's definition."""
    COLUMN_UPDATED = "column_updated"
    """``data``: ``column_id``, ``column_name`` and ``old``/``new`` values of the
    settings that changed (``name``, ``type``, ``nullable``, ``default``,
    ``options``, or ``is_index`` for the column's unique index)."""
    COLUMN_DELETED = "column_deleted"
    """``data``: ``column``, the deleted column's definition."""


class RowChangeOperation(StrEnum):
    """What a table row history line records."""

    INSERT = "insert"
    UPDATE = "update"
    DELETE = "delete"


class TableErrorCode(StrEnum):
    """Machine-readable error codes raised by table services."""

    RESERVED_BUILTIN_PREFIX = "reserved_builtin_prefix"
