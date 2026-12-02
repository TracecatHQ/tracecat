"""Errors raised building or calling resource tools."""

from __future__ import annotations

from tracecat.agent.resources.enums import ResourceToolErrorCode


class ResourceToolError(Exception):
    """A resource tool cannot be built or called."""

    def __init__(self, message: str, *, code: ResourceToolErrorCode) -> None:
        super().__init__(message)
        self.code = code
