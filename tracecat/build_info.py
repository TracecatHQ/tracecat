"""Platform build metadata parsing and version resolution."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from tracecat import __version__ as APP_VERSION
from tracecat import config

_COMMIT_SHA_PATTERN = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)
_BUILD_VERSION_PATTERN = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,127}")


class AppVersionRead(BaseModel):
    """Version and build metadata of the running Tracecat deployment."""

    version: str
    commit: str | None = Field(default=None)
    built_at: datetime | None = Field(default=None)


def parse_build_version(value: str | None) -> str:
    """Return the baked-in build version when valid, else the package version."""
    if value is None:
        return APP_VERSION
    stripped = value.strip()
    if not stripped or not _BUILD_VERSION_PATTERN.fullmatch(stripped):
        return APP_VERSION
    return stripped


def parse_build_commit(value: str | None) -> str | None:
    """Return the baked-in commit if it is a Git SHA, else None."""
    if value is None or not _COMMIT_SHA_PATTERN.fullmatch(value):
        return None
    return value


def parse_build_time(value: str | None) -> datetime | None:
    """Parse the baked-in build time as UTC, ignoring values that are not ISO 8601.

    A value without an offset is read as UTC, which is how the image builds
    stamp it.
    """
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def get_app_version_info() -> AppVersionRead:
    """Resolve the running deployment's version, commit, and build timestamp."""
    return AppVersionRead(
        version=parse_build_version(config.TRACECAT__BUILD_VERSION),
        commit=parse_build_commit(config.TRACECAT__BUILD_COMMIT),
        built_at=parse_build_time(config.TRACECAT__BUILD_TIME),
    )
