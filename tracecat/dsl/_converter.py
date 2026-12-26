import json
from datetime import datetime
from typing import Any, TypeAliasType

import orjson
from pydantic import BaseModel
from pydantic_core import to_jsonable_python
from temporalio.api.common.v1 import Payload
from temporalio.converter import (
    CompositePayloadConverter,
    DataConverter,
    DefaultFailureConverter,
    DefaultFailureConverterWithEncodedAttributes,
    DefaultPayloadConverter,
    JSONPlainPayloadConverter,
    JSONTypeConverter,
    value_to_type,
)

from tracecat import config
from tracecat.temporal.codec import get_payload_codec


def _serializer(obj: Any) -> Any:
    """Serializer for arbitrary objects.

    This is used to serialize arbitrary objects to JSON.
    """
    if isinstance(obj, BaseModel):
        # We exclude unset values to avoid sending them to Temporal
        # as after serialization they will are treated as set values.
        return obj.model_dump(exclude_unset=True)
    return to_jsonable_python(obj, fallback=str)


def _format_type_hint(type_hint: type[Any] | None) -> str:
    """Return a stable, non-data-bearing label for a payload type hint."""
    if type_hint is None:
        return "untyped payload"
    if name := getattr(type_hint, "__name__", None):
        return f"type {name}"
    return f"type {type_hint}"


class WorkflowJSONTypeConverter(JSONTypeConverter):
    """Decode Python 3.12 aliases and ISO timestamps in workflow dataclasses."""

    def to_typed_value(self, hint: type, value: Any) -> Any:
        # Temporal's default JSON decoder handles dataclasses but not datetime.
        # ORJSON already writes datetime as ISO strings; keep that wire format.
        if isinstance(hint, TypeAliasType):
            return value_to_type(hint.__value__, value, [self])
        if hint is datetime and isinstance(value, str):
            return datetime.fromisoformat(value)
        return JSONTypeConverter.Unhandled


class PydanticORJSONPayloadConverter(JSONPlainPayloadConverter):
    """Pydantic ORJSON payload converter.

    This extends the :py:class:`JSONPlainPayloadConverter` to override
    :py:meth:`to_payload` and :py:meth:`from_payload` using ``orjson`` and
    the Pydantic encoder.
    """

    def __init__(self) -> None:
        super().__init__(custom_type_converters=[WorkflowJSONTypeConverter()])

    def to_payload(self, value: Any) -> Payload | None:
        """Convert all values with Pydantic encoder or fail.

        Like the base class, we fail if we cannot convert. This payload
        converter is expected to be the last in the chain, so it can fail if
        unable to convert.
        """
        try:
            data = orjson.dumps(
                value,
                default=_serializer,
                option=orjson.OPT_SORT_KEYS | orjson.OPT_NON_STR_KEYS,
            )
        except Exception as error:
            # orjson wraps BaseExceptions raised by ``default`` (such as
            # Temporal's deadlock interrupt or cancellation) in an encode error.
            if (cause := error.__cause__) is not None and not isinstance(
                cause, Exception
            ):
                raise cause from None
            raise RuntimeError(
                f"Failed to encode payload value of type {type(value).__name__}"
            ) from None
        return Payload(
            metadata={"encoding": self.encoding.encode()},
            data=data,
        )

    def from_payload(
        self,
        payload: Payload,
        type_hint: type[Any] | None = None,
    ) -> Any:
        """Decode payloads with orjson without surfacing raw payload data in errors."""
        try:
            try:
                obj = orjson.loads(payload.data)
            except orjson.JSONDecodeError:
                # Fall back to stdlib json for legacy non-strict payloads (e.g. NaN/Infinity/BOM).
                obj = json.loads(payload.data, cls=self._decoder)
            if type_hint:
                obj = value_to_type(type_hint, obj, self._custom_type_converters)
            return obj
        except Exception:
            raise RuntimeError(
                f"Failed to decode payload for {_format_type_hint(type_hint)}"
            ) from None


class PydanticPayloadConverter(CompositePayloadConverter):
    """Payload converter that replaces Temporal JSON conversion with Pydantic
    JSON conversion.
    """

    def __init__(self) -> None:
        super().__init__(
            *(
                c
                if not isinstance(c, JSONPlainPayloadConverter)
                else PydanticORJSONPayloadConverter()
                for c in DefaultPayloadConverter.default_encoding_payload_converters
            )
        )


def get_data_converter(*, compression_enabled: bool = False) -> DataConverter:
    """Data converter using Pydantic JSON conversion with optional compression."""
    return DataConverter(
        payload_converter_class=PydanticPayloadConverter,
        payload_codec=get_payload_codec(compression_enabled=compression_enabled),
        failure_converter_class=(
            DefaultFailureConverterWithEncodedAttributes
            if config.TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED
            else DefaultFailureConverter
        ),
    )
