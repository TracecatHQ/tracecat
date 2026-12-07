from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from typing import Any

import orjson
from pydantic import BaseModel

from tracecat.dsl.schemas import TriggerInputs
from tracecat.expressions.expectations import (
    ExpectedField,
    create_expectation_model,
)
from tracecat.validation.schemas import ValidationDetail

_EXPECTATION_MODEL_CACHE_MAXSIZE = 1024
_MAX_EXPECTATION_CACHE_KEY_BYTES = 64 * 1024
_CACHE_KEY_ORJSON_OPTIONS = (
    orjson.OPT_SORT_KEYS
    | orjson.OPT_PASSTHROUGH_DATETIME
    | orjson.OPT_PASSTHROUGH_DATACLASS
)


def _contains_non_finite_float(value: Any) -> bool:
    """Return True if value contains NaN/Inf, which orjson coerces to null."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, float):
            if not math.isfinite(current):
                return True
        elif isinstance(current, list | tuple):
            stack.extend(current)
        elif isinstance(current, dict):
            stack.extend(current.values())
    return False


def _build_expectation_model_cache_key(
    validated_fields: Sequence[tuple[str, ExpectedField]],
    model_name: str,
) -> bytes | None:
    """Build a canonical immutable cache key for a runtime expectation model."""
    field_specs: list[tuple[str, str, bool, Any]] = []
    for field_name, field in validated_fields:
        has_default = field.has_default()
        default = field.default if has_default else None
        if has_default and _contains_non_finite_float(default):
            return None
        field_specs.append((field_name, field.type, has_default, default))
    try:
        cache_key = orjson.dumps(
            (model_name, field_specs),
            option=_CACHE_KEY_ORJSON_OPTIONS,
        )
    except TypeError:
        return None
    if len(cache_key) > _MAX_EXPECTATION_CACHE_KEY_BYTES:
        return None
    return cache_key


@lru_cache(maxsize=_EXPECTATION_MODEL_CACHE_MAXSIZE)
def _get_cached_expectation_model(cache_key: bytes) -> type[BaseModel]:
    """Compile and cache a runtime validation model without UI metadata."""
    model_name, field_specs = orjson.loads(cache_key)
    schema: dict[str, ExpectedField] = {
        field_name: (
            ExpectedField(type=field_type, default=default)
            if has_default
            else ExpectedField(type=field_type)
        )
        for field_name, field_type, has_default, default in field_specs
    }
    return create_expectation_model(
        schema,
        model_name=model_name,
        include_ui_metadata=False,
    )


def clear_expectation_model_cache() -> None:
    """Clear the compiled expectation model LRU cache."""
    _get_cached_expectation_model.cache_clear()


def normalize_trigger_inputs(
    input_schema: Mapping[str, ExpectedField | Mapping[str, Any]],
    payload: TriggerInputs,
    *,
    model_name: str = "TriggerInputsNormalizer",
) -> TriggerInputs:
    """Apply defaults from the DSL `entrypoint.expects` to trigger inputs.

    Returns a new dict with defaults filled where not provided.
    If no expects schema is present, returns the original payload or `{}`.
    """
    # If there's no expects schema or the payload is not a dict, return the original payload
    if not isinstance(payload, dict) or not input_schema:
        return payload

    validated_fields = [
        (
            field_name,
            field_schema
            if isinstance(field_schema, ExpectedField)
            else ExpectedField.model_validate(field_schema),
        )
        for field_name, field_schema in input_schema.items()
    ]
    # Build (or reuse cached) pydantic model from schema and dump with defaults applied
    cache_key = _build_expectation_model_cache_key(validated_fields, model_name)
    if cache_key is not None:
        validator = _get_cached_expectation_model(cache_key)
    else:
        validator = create_expectation_model(
            dict(validated_fields),
            model_name=model_name,
            include_ui_metadata=False,
        )
    model = validator(**payload)
    return model.model_dump(mode="json")


def format_input_schema_validation_error(details: list[ValidationDetail]) -> str:
    lines = ["Failed to validate trigger inputs:\n"]
    for i, d in enumerate(details):
        loc = d.loc or ["<root>"]
        if handler := PYDANTIC_ERR_TYPE_HANDLER.get(d.type):
            message = handler(loc)
        else:
            message = f"The attribute '{'.'.join(str(s) for s in loc)}' does not match the input schema:\n{d.msg}.\n({d.type})"
        lines.append(f"{i + 1}. {message}")
    return "\n".join(lines)


PYDANTIC_ERR_TYPE_HANDLER: dict[str, Callable[[Sequence[int | str]], str]] = {
    "pydantic.extra_forbidden": lambda loc: (
        f"The attribute '{'.'.join(str(s) for s in loc)}' is not allowed in the input schema."
    ),
    "pydantic.missing": lambda loc: (
        f"Missing required field(s): '{'.'.join(str(s) for s in loc)}'."
    ),
    "pydantic.invalid_type": lambda loc: (
        f"Invalid type at '{'.'.join(str(s) for s in loc)}'."
    ),
}
