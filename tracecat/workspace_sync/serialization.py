"""Canonical serialization helpers for workspace sync specs."""

from __future__ import annotations

from typing import Any

import meteorjson as orjson
import yaml
from pydantic import BaseModel
from pydantic_core import to_jsonable_python


def canonical_data(value: Any) -> Any:
    """Convert a value into JSON-compatible data with omitted null model fields."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    return to_jsonable_python(value)


def canonical_json_bytes(value: Any, *, pretty: bool = False) -> bytes:
    """Serialize JSON deterministically."""
    option = orjson.OPT_SORT_KEYS
    if pretty:
        option |= orjson.OPT_INDENT_2
    return orjson.dumps(canonical_data(value), option=option)


def canonical_json_text(value: Any, *, pretty: bool = True) -> str:
    """Serialize JSON deterministically as UTF-8 text with a trailing newline."""
    return canonical_json_bytes(value, pretty=pretty).decode("utf-8") + "\n"


def serialize_yaml_model(model: BaseModel) -> str:
    """Serialize a spec model to YAML, omitting null fields and keeping key order."""
    return yaml.safe_dump(
        model.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    )
