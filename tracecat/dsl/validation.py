from __future__ import annotations

import hashlib
import math
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import orjson
from cachetools import TTLCache
from pydantic import BaseModel

from tracecat.dsl.schemas import TriggerInputs
from tracecat.expressions.expectations import (
    ExpectedField,
    create_expectation_model,
)
from tracecat.validation.schemas import ValidationDetail

_EXPECTATION_MODEL_CACHE_MAXSIZE = 1024
_EXPECTATION_MODEL_CACHE_TTL_SECONDS = 3600.0
_MAX_EXPECTATION_CACHE_FIELDS = 128
_MAX_EXPECTATION_CACHE_KEY_BYTES = 64 * 1024
_CACHE_KEY_ORJSON_OPTIONS = (
    orjson.OPT_SORT_KEYS
    | orjson.OPT_PASSTHROUGH_DATETIME
    | orjson.OPT_PASSTHROUGH_DATACLASS
)
_EXPECTATION_MODEL_CACHE_LOCK = threading.Lock()
_EXPECTATION_MODEL_CACHE: TTLCache[bytes, type[BaseModel]] = TTLCache(
    maxsize=_EXPECTATION_MODEL_CACHE_MAXSIZE,
    ttl=_EXPECTATION_MODEL_CACHE_TTL_SECONDS,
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
    """Build canonical serialized schema bytes for cache lookup/compilation."""
    if len(validated_fields) > _MAX_EXPECTATION_CACHE_FIELDS:
        return None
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


def _get_cached_expectation_model(cache_key: bytes) -> type[BaseModel]:
    """Compile and cache a runtime validation model keyed by SHA-256 digest.

    Keying by the 32-byte digest avoids pinning full serialized schema/default
    bytes in the cache index, while TTL eviction bounds long-term retention.
    """
    digest = hashlib.sha256(cache_key).digest()
    with _EXPECTATION_MODEL_CACHE_LOCK:
        cached = _EXPECTATION_MODEL_CACHE.get(digest)
        if cached is not None:
            return cached

    model_name, field_specs = orjson.loads(cache_key)
    schema: dict[str, ExpectedField] = {
        field_name: (
            ExpectedField(type=field_type, default=default)
            if has_default
            else ExpectedField(type=field_type)
        )
        for field_name, field_type, has_default, default in field_specs
    }
    model = create_expectation_model(
        schema,
        model_name=model_name,
        include_ui_metadata=False,
    )
    with _EXPECTATION_MODEL_CACHE_LOCK:
        _EXPECTATION_MODEL_CACHE[digest] = model
    return model


def clear_expectation_model_cache() -> None:
    """Clear the compiled expectation model TTL/LRU cache."""
    with _EXPECTATION_MODEL_CACHE_LOCK:
        _EXPECTATION_MODEL_CACHE.clear()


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
