"""JSON Patch (RFC 6902): the operation model, and a diff that produces one."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

type JsonPatchScalar = None | bool | int | float | str
type JsonPatchValue = JsonPatchScalar | list[JsonPatchValue] | dict[str, JsonPatchValue]


class JsonPatchOperation(BaseModel):
    """One JSON Patch operation.

    Used for workflow edits (MCP and the internal API) and for the payload
    changes case events record.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    op: Literal["add", "remove", "replace", "move", "copy", "test"]
    path: str
    # Left out when unset, so operations without it serialize as RFC 6902 has them.
    from_: str | None = Field(
        default=None, alias="from", exclude_if=lambda value: value is None
    )
    value: JsonPatchValue | None = None

    @model_validator(mode="after")
    def validate_operation_shape(self) -> JsonPatchOperation:
        has_value = "value" in self.model_fields_set
        match self.op:
            case "add" | "replace" | "test":
                if not has_value:
                    raise ValueError(
                        f"Patch operation {self.op!r} requires field 'value'"
                    )
            case "move" | "copy":
                if self.from_ is None:
                    raise ValueError(
                        f"Patch operation {self.op!r} requires field 'from'"
                    )
        return self

    @model_serializer(mode="wrap")
    def serialize_value(self, handler: SerializerFunctionWrapHandler):
        """Keep ``value`` on operations that require it, even when null.

        Without this, ``exclude_none`` (as API responses use) would drop a
        ``null`` value and leave an invalid operation.
        """
        data = handler(self)
        if self.op in ("add", "replace", "test") and isinstance(data, dict):
            data.setdefault("value", self.value)
        return data


class JsonPatchOperationDict(TypedDict):
    """One operation ``json_patch`` produces, as plain JSON."""

    op: Literal["add", "remove", "replace"]
    path: str
    value: NotRequired[Any]


def json_patch(old: Any, new: Any) -> list[JsonPatchOperationDict]:
    """Return the operations that turn ``old`` into ``new``.

    Objects are diffed key by key and arrays index by index: changed elements
    are replaced, extra new elements are appended and extra old elements are
    removed from the end. Anything else that differs is replaced whole, so
    ``json_patch(None, {"a": 1})`` replaces the document root (path ``""``).

    The operations are plain dicts, not ``JsonPatchOperation`` models: the
    values already are JSON, and validating a deeply nested one would hit
    Pydantic's recursion limit.

    Args:
        old: The JSON document before the change.
        new: The JSON document after the change.
    """
    ops: list[JsonPatchOperationDict] = []
    _diff(old, new, "", ops)
    return ops


def _diff(old: Any, new: Any, path: str, ops: list[JsonPatchOperationDict]) -> None:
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
