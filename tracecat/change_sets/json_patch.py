"""Diff two JSON documents as a JSON Patch (RFC 6902)."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict


class JsonPatchOperation(TypedDict):
    """One JSON Patch operation. ``value`` is absent for ``remove``."""

    op: Literal["add", "remove", "replace"]
    path: str
    value: NotRequired[Any]


def json_patch(old: Any, new: Any) -> list[JsonPatchOperation]:
    """Return the operations that turn ``old`` into ``new``.

    Objects are diffed key by key and arrays index by index: changed elements
    are replaced, extra new elements are appended and extra old elements are
    removed from the end. Anything else that differs is replaced whole, so
    ``json_patch(None, {"a": 1})`` replaces the document root (path ``""``).

    Args:
        old: The JSON document before the change.
        new: The JSON document after the change.
    """
    ops: list[JsonPatchOperation] = []
    _diff(old, new, "", ops)
    return ops


def _diff(old: Any, new: Any, path: str, ops: list[JsonPatchOperation]) -> None:
    if isinstance(old, dict) and isinstance(new, dict):
        for key in old:
            if key not in new:
                ops.append({"op": "remove", "path": _child(path, key)})
        for key, value in new.items():
            if key in old:
                _diff(old[key], value, _child(path, key), ops)
            else:
                ops.append({"op": "add", "path": _child(path, key), "value": value})
        return
    if isinstance(old, list) and isinstance(new, list):
        common = min(len(old), len(new))
        for index in range(common):
            _diff(old[index], new[index], f"{path}/{index}", ops)
        for index in range(common, len(new)):
            ops.append({"op": "add", "path": f"{path}/{index}", "value": new[index]})
        # Highest index first, so each removal leaves the lower indexes in place.
        for index in range(len(old) - 1, common - 1, -1):
            ops.append({"op": "remove", "path": f"{path}/{index}"})
        return
    # The type check keeps 1 -> true and 1 -> 1.0 as changes.
    if type(old) is not type(new) or old != new:
        ops.append({"op": "replace", "path": path, "value": new})


def _child(path: str, key: str) -> str:
    """Append an object key to a JSON Pointer, escaping ``~`` and ``/``."""
    return f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
