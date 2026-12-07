"""Enums for agent resource bindings and their tools."""

from __future__ import annotations

from enum import StrEnum


class ResourceKind(StrEnum):
    """Kind of workspace resource an agent can be bound to."""

    TABLE = "table"
    CASE = "case"


class ResourceAccess(StrEnum):
    """Access an agent has to a bound resource. Write includes read."""

    READ = "read"
    WRITE = "write"


class ResourceToolErrorCode(StrEnum):
    RESOURCE_NOT_FOUND = "resource_not_found"
    UNKNOWN_OPERATION = "unknown_operation"
    UNSUPPORTED_COLUMN_TYPE = "unsupported_column_type"
    PINNED_ARGUMENT = "pinned_argument"
    INVALID_ARGUMENTS = "invalid_arguments"
    TEMPLATE_EXPRESSION = "template_expression"
