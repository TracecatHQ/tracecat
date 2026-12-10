"""Size cap for the old and new values that change lines store."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from typing import Any, Literal, TypedDict

import meteorjson as orjson
from pydantic_core import to_jsonable_python

from tracecat.change_sets.types import ChangedValues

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
    encoded = _encode(value)
    if len(encoded) <= MAX_VALUE_BYTES:
        return value
    return _stub(encoded)


def json_equal(a: Any, b: Any) -> bool:
    """Whether two values are equal as JSON, telling booleans from numbers.

    Like ``==``, except that a boolean never equals a number, at any depth:
    Python treats ``True == 1``, which JSON (and JSONB) keep apart. Numbers
    still compare by value, so ``1``, ``1.0`` and ``Decimal("1")`` are equal,
    as they are in JSONB; a string enum equals its value; and a tuple equals
    the list with the same items, as both are JSON arrays. Walks the values
    with a loop, not recursion, so any depth works.

    Args:
        a: A value.
        b: Another value.
    """
    # One lazy iterator of child pairs per level: only the path being
    # compared is held, and the first mismatch stops the walk.
    frames: list[Iterator[tuple[Any, Any]]] = [iter(((a, b),))]
    while frames:
        pair = next(frames[-1], None)
        if pair is None:
            frames.pop()
            continue
        x, y = pair
        if isinstance(x, bool) or isinstance(y, bool):
            if not (isinstance(x, bool) and isinstance(y, bool) and x == y):
                return False
        elif isinstance(x, dict) and isinstance(y, dict):
            if x.keys() != y.keys():
                return False
            frames.append(_dict_pairs(x, y))
        elif isinstance(x, list | tuple) and isinstance(y, list | tuple):
            if len(x) != len(y):
                return False
            frames.append(zip(x, y, strict=True))
        elif isinstance(x, dict | list | tuple) or isinstance(y, dict | list | tuple):
            return False
        elif x != y:
            return False
    return True


def changed_values(
    old: Mapping[str, Any], new: Mapping[str, Any]
) -> ChangedValues | None:
    """The keys whose values differ as JSON, before and after; None if none do.

    A key on one side only reads as None on the other.

    Args:
        old: Each key's value before.
        new: Each key's value after.
    """
    keys = [
        key
        for key in dict.fromkeys([*old, *new])
        if not json_equal(old.get(key), new.get(key))
    ]
    if not keys:
        return None
    return ChangedValues(
        old={key: old.get(key) for key in keys},
        new={key: new.get(key) for key in keys},
    )


def _dict_pairs(
    left: dict[Any, Any], right: dict[Any, Any]
) -> Iterator[tuple[Any, Any]]:
    """Each key's two values, from dicts bound here so later frames can't swap them."""
    for key in left:
        yield left[key], right[key]


def cap_jsonable(value: Any) -> Any:
    """Convert a value to JSON and cap it, or stub it if it is nested too deeply.

    Pydantic stops converting and serializing at a nesting depth that a
    valid JSON payload can exceed. Such a value could be stored but never
    served back, so it gets the same stub as one that is too large.

    Args:
        value: A value Pydantic can convert to JSON, such as a model, an ID,
            an enum or plain JSON.
    """
    try:
        jsonable = to_jsonable_python(value)
    except ValueError:
        return truncation_stub(value)
    return cap_value(jsonable)


def stub_if_unserializable(value: Any) -> Any:
    """Return the value, or its truncation stub if Pydantic cannot serialize it.

    For values kept whole in event data, which Pydantic serializes when the
    event is written and served. A value nested past its depth limit would
    fail both.

    Args:
        value: A JSON-serializable value.
    """
    try:
        to_jsonable_python(value)
    except ValueError:
        return truncation_stub(value)
    return value


def stub_unserializable_cells(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Apply ``stub_if_unserializable`` to each cell of a table row change.

    Table lines are written in SQL, which caps a cell by size but cannot see
    how deeply it nests, so a cell is checked when it is served instead.

    Args:
        row: Column names and values, or None.
    """
    if row is None:
        return None
    return {column: stub_if_unserializable(value) for column, value in row.items()}


def truncation_stub(value: Any) -> TruncatedValue:
    """Return the stub ``cap_value`` stores for a value, whatever its size.

    For a value that can be stored but not modeled, such as one nested too
    deeply for Pydantic to validate.

    Args:
        value: A JSON-serializable value.
    """
    return _stub(_encode(value))


def _encode(value: Any) -> bytes:
    try:
        return orjson.dumps(value, option=orjson.OPT_SORT_KEYS)
    except TypeError:
        # orjson rejects integers outside 64 bits, which JSONB accepts, and
        # values nested deeper than 255 levels.
        pass
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    except RecursionError:
        # Nested near Python's recursion limit: encode with a loop instead.
        return _encode_iteratively(value)


def _encode_iteratively(value: Any) -> bytes:
    """Compact JSON with sorted keys, built without recursion; other types as text."""
    parts: list[str] = []
    # Each entry is a value to write, or a literal piece of text.
    pending: list[tuple[bool, Any]] = [(False, value)]
    while pending:
        is_text, item = pending.pop()
        if is_text:
            parts.append(item)
        elif isinstance(item, dict):
            entries = sorted(item.items(), key=lambda entry: str(entry[0]))
            pending.append((True, "}"))
            for index in range(len(entries) - 1, -1, -1):
                key, child = entries[index]
                pending.append((False, child))
                pending.append((True, json.dumps(str(key)) + ":"))
                if index:
                    pending.append((True, ","))
            pending.append((True, "{"))
        elif isinstance(item, list | tuple):
            pending.append((True, "]"))
            for index in range(len(item) - 1, -1, -1):
                pending.append((False, item[index]))
                if index:
                    pending.append((True, ","))
            pending.append((True, "["))
        elif item is None or isinstance(item, bool | int | float | str):
            parts.append(json.dumps(item))
        else:
            parts.append(json.dumps(str(item)))
    return "".join(parts).encode()


def _stub(encoded: bytes) -> TruncatedValue:
    return {
        "truncated": True,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
    }
