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
    TABLE_RENAMED = "table_renamed"
    """``data``: ``old`` and ``new``, each ``{"name": ...}``."""
    TABLE_UPDATED = "table_updated"
    """``data``: ``old`` and ``new`` values of the other settings that changed."""
    TABLE_DELETED = "table_deleted"
    """``data``: the final ``name`` and ``columns``. Rows are not kept."""
    COLUMN_CREATED = "column_created"
    """``data``: ``column``, the new column's definition."""
    COLUMN_RENAMED = "column_renamed"
    """``data``: ``column_id``, ``column_name`` and ``old``/``new`` ``name``."""
    COLUMN_TYPE_CHANGED = "column_type_changed"
    """``data``: ``column_id``, ``column_name`` and ``old``/``new`` ``type``."""
    COLUMN_UPDATED = "column_updated"
    """``data``: ``column_id``, ``column_name`` and ``old``/``new`` values of the
    other settings that changed (``nullable``, ``default``, ``options``,
    ``is_index``)."""
    COLUMN_DELETED = "column_deleted"
    """``data``: ``column``, the deleted column's definition. Values are not kept."""


class RowChangeOperation(StrEnum):
    """What a table row history line records."""

    INSERT = "insert"
    UPDATE = "update"
    DELETE = "delete"
