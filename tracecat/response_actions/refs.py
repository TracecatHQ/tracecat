"""Refs: the slugs response actions are named by."""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from typing import Annotated

from pydantic import BeforeValidator, StringConstraints
from slugify import slugify

REF_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
REF_MAX_LENGTH = 64
_REF_RE = re.compile(REF_PATTERN)
_FALLBACK_REF = "response_action"


def is_ref(value: str) -> bool:
    return _REF_RE.match(value) is not None


def parse_identifier(value: str | uuid.UUID) -> uuid.UUID | str:
    """Read a response action identifier as its UUID, else as a ref.

    A ref is at most 64 characters of ``[a-z0-9_]`` and a UUID string has
    hyphens or 32 hex characters, so only a 32-character hex ref could be
    read as a UUID. Refs are checked against that on write.
    """
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except ValueError:
        return value


ResponseActionRef = Annotated[str, StringConstraints(pattern=REF_PATTERN)]
"""Slug a response action is named by, for example `isolate_host`."""

ResponseActionIdentifier = Annotated[
    uuid.UUID | ResponseActionRef, BeforeValidator(parse_identifier)
]
"""A response action's ref or its ID."""


def looks_like_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def derive_ref(source: str, *, taken: Collection[str] = ()) -> str:
    """Build a ref from a title, alias or action name that is not in ``taken``."""
    base = slugify(source, separator="_")
    if not base:
        base = _FALLBACK_REF
    elif not base[0].isalpha():
        base = f"ra_{base}"
    base = base[:REF_MAX_LENGTH].rstrip("_")
    if looks_like_uuid(base):
        base = f"ra_{base}"[:REF_MAX_LENGTH]
    candidate = base
    suffix = 2
    while candidate in taken:
        tail = f"_{suffix}"
        candidate = f"{base[: REF_MAX_LENGTH - len(tail)].rstrip('_')}{tail}"
        suffix += 1
    return candidate
