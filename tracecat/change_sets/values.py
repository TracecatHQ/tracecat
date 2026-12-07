"""Size cap for the old and new values that change lines store."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, TypedDict

import orjson

MAX_VALUE_BYTES = 64 * 1024
"""Values whose JSON encoding is larger than this are stored as a stub."""


class TruncatedValue(TypedDict):
    """The stub ``cap_value`` stores in place of a value that is too large."""

    truncated: Literal[True]
    sha256: str
    bytes: int


def cap_value(value: Any) -> Any:
    """Return the value, or a stub naming its hash when it is too large to store.

    The stub is ``{"truncated": true, "sha256": "<hex>", "bytes": <size>}``.
    The hash is over the value's JSON encoding, so two equal large values
    stored by this function have the same hash.

    Args:
        value: A JSON-serializable value.
    """
    try:
        encoded = orjson.dumps(value, option=orjson.OPT_SORT_KEYS)
    except TypeError:
        # orjson rejects integers outside 64 bits, which JSONB accepts.
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    if len(encoded) <= MAX_VALUE_BYTES:
        return value
    return {
        "truncated": True,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
    }
