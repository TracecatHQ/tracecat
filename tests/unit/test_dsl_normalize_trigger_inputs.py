"""Unit tests for expectation model caching and normalize_trigger_inputs_activity fast-paths."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import meteorjson as orjson
import pytest
from pydantic import ValidationError

from tracecat.dsl.action import (
    DSLActivities,
    NormalizeTriggerInputsActivityInputs,
)
from tracecat.dsl.validation import (
    clear_expectation_model_cache,
    format_input_schema_validation_error,
    normalize_trigger_inputs,
)
from tracecat.expressions.expectations import (
    ExpectedField,
    create_expectation_model,
)
from tracecat.storage.backends.inline import InlineObjectStorage
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.object import ExternalObject, InlineObject, ObjectRef
from tracecat.storage.utils import compute_sha256, serialize_object
from tracecat.validation.schemas import ValidationDetail


def test_normalize_trigger_inputs_caches_compiled_model_and_handles_unhashable_defaults() -> (
    None
):
    clear_expectation_model_cache()
    schema_a = {
        "name": ExpectedField(type="str"),
        "tags": ExpectedField(type="list[str]", default=["alpha"]),
        "meta": ExpectedField(type="dict[str, Any]", default={"b": 2, "a": 1}),
    }
    schema_b = {
        "name": ExpectedField(type="str"),
        "tags": ExpectedField(type="list[str]", default=["alpha"]),
        # Different dict key order in default must still produce the same canonical key.
        "meta": ExpectedField(type="dict[str, Any]", default={"a": 1, "b": 2}),
    }

    with patch(
        "tracecat.dsl.validation.create_expectation_model",
        wraps=create_expectation_model,
    ) as spy:
        first = normalize_trigger_inputs(schema_a, {"name": "first"})
        second = normalize_trigger_inputs(schema_b, {"name": "second"})

    assert spy.call_count == 1
    assert spy.call_args.kwargs["include_ui_metadata"] is False
    assert first == {"name": "first", "tags": ["alpha"], "meta": {"b": 2, "a": 1}}
    assert second == {"name": "second", "tags": ["alpha"], "meta": {"a": 1, "b": 2}}

    # Mutating returned defaults or the caller's original default objects must not corrupt the cache.
    first["tags"].append("mutated")
    first["meta"]["c"] = 3
    schema_a["tags"].default.append("caller-mutated")
    schema_a["meta"].default["caller"] = 99
    third = normalize_trigger_inputs(schema_b, {"name": "third"})
    assert third == {"name": "third", "tags": ["alpha"], "meta": {"a": 1, "b": 2}}


def test_normalize_trigger_inputs_cache_distinguishes_schemas_and_defaults() -> None:
    clear_expectation_model_cache()
    required_none = {"x": ExpectedField(type="int | None")}
    optional_none = {"x": ExpectedField(type="int | None", default=None)}
    optional_int = {"x": ExpectedField(type="int", default=7)}
    optional_str = {"x": ExpectedField(type="str", default="7")}

    assert normalize_trigger_inputs(optional_none, {}) == {"x": None}
    with pytest.raises(ValidationError):
        normalize_trigger_inputs(required_none, {})

    assert normalize_trigger_inputs(optional_int, {}) == {"x": 7}
    assert normalize_trigger_inputs(optional_str, {}) == {"x": "7"}

    # Distinct model_name values must not collide.
    with pytest.raises(ValidationError) as err_a:
        normalize_trigger_inputs(required_none, {}, model_name="ModelA")
    with pytest.raises(ValidationError) as err_b:
        normalize_trigger_inputs(required_none, {}, model_name="ModelB")
    assert "ModelA" in str(err_a.value)
    assert "ModelB" in str(err_b.value)


def test_normalize_trigger_inputs_validation_errors_match_uncached_byte_for_byte() -> (
    None
):
    clear_expectation_model_cache()
    schema = {
        "z_required": ExpectedField(type="int"),
        "a_required": ExpectedField(type="str"),
        "b_enum": ExpectedField(type='enum["low", "high"]', default="low"),
    }
    bad_payload = {"b_enum": "invalid", "extra_key": 123}

    uncached_model = create_expectation_model(
        schema, model_name="TriggerInputsNormalizer"
    )
    with pytest.raises(ValidationError) as uncached_exc:
        uncached_model(**bad_payload)
    expected_msg = format_input_schema_validation_error(
        ValidationDetail.list_from_pydantic(uncached_exc.value)
    )

    for _ in range(2):
        with pytest.raises(ValidationError) as cached_exc:
            normalize_trigger_inputs(schema, bad_payload)
        actual_msg = format_input_schema_validation_error(
            ValidationDetail.list_from_pydantic(cached_exc.value)
        )
        assert actual_msg == expected_msg


def test_normalize_trigger_inputs_handles_non_json_defaults_via_uncached_fallback() -> (
    None
):
    clear_expectation_model_cache()
    ts = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    schema_dt = {"ts": ExpectedField(type="datetime", default=ts)}
    assert normalize_trigger_inputs(schema_dt, {}) == {"ts": "2026-01-01T12:00:00Z"}

    schema_nan = {"score": ExpectedField(type="float", default=float("nan"))}
    result = normalize_trigger_inputs(schema_nan, {})
    assert math.isnan(result["score"])

    # Oversized default schemas bypass the bounded cache to avoid memory bloat.
    oversized_default = "x" * (70 * 1024)
    schema_large = {"blob": ExpectedField(type="str", default=oversized_default)}
    with patch(
        "tracecat.dsl.validation.create_expectation_model",
        wraps=create_expectation_model,
    ) as spy:
        assert normalize_trigger_inputs(schema_large, {}) == {"blob": oversized_default}
        assert normalize_trigger_inputs(schema_large, {}) == {"blob": oversized_default}
    assert spy.call_count == 2

    # Excessively wide schemas also bypass caching to bound dynamic model cost.
    wide_schema = {f"f_{i}": ExpectedField(type="int", default=i) for i in range(130)}
    with patch(
        "tracecat.dsl.validation.create_expectation_model",
        wraps=create_expectation_model,
    ) as spy:
        assert normalize_trigger_inputs(wide_schema, {})["f_0"] == 0
        assert normalize_trigger_inputs(wide_schema, {})["f_129"] == 129
    assert spy.call_count == 2


def test_create_expectation_model_ui_metadata_flag() -> None:
    schema = {
        "flag": ExpectedField(
            type="bool", default=True, description="UI-only description"
        )
    }
    with_ui = create_expectation_model(schema)
    without_ui = create_expectation_model(schema, include_ui_metadata=False)

    assert "x-tracecat-component" in with_ui.model_json_schema()["properties"]["flag"]
    assert with_ui.model_fields["flag"].description == "UI-only description"
    assert (
        "x-tracecat-component"
        not in without_ui.model_json_schema()["properties"]["flag"]
    )
    assert without_ui.model_fields["flag"].description is None


def test_normalize_activity_inline_fast_path_skips_run_sync_for_inline_storage() -> (
    None
):
    storage = InlineObjectStorage()
    inputs = NormalizeTriggerInputsActivityInputs(
        input_schema={
            "name": ExpectedField(type="str"),
            "count": ExpectedField(type="int", default=3),
        },
        trigger_inputs=InlineObject(data={"name": "alert"}),
        key="ws/exec/trigger.json",
    )

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        patch(
            "tracecat.dsl.action.run_sync",
            side_effect=AssertionError("run_sync must not be called for InlineObject"),
        ),
    ):
        result = DSLActivities.normalize_trigger_inputs_activity(inputs)

    assert isinstance(result, InlineObject)
    assert result.data == {"name": "alert", "count": 3}


def test_normalize_activity_inline_fast_path_skips_run_sync_for_small_s3_payload() -> (
    None
):
    storage = S3ObjectStorage(bucket="test-bucket", threshold_bytes=1024)
    inputs = NormalizeTriggerInputsActivityInputs(
        input_schema={
            "name": ExpectedField(type="str"),
            "count": ExpectedField(type="int", default=5),
        },
        trigger_inputs=InlineObject(data={"name": "small"}),
        key="ws/exec/trigger.json",
    )

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        patch(
            "tracecat.dsl.action.run_sync",
            side_effect=AssertionError(
                "run_sync must not be called when S3 payload stays inline"
            ),
        ),
    ):
        result = DSLActivities.normalize_trigger_inputs_activity(inputs)

    assert isinstance(result, InlineObject)
    assert result.data == {"name": "small", "count": 5}


def test_normalize_activity_externalizes_when_normalized_exceeds_s3_threshold() -> None:
    storage = S3ObjectStorage(bucket="test-bucket", threshold_bytes=32)
    uploaded: dict[str, bytes] = {}

    async def _fake_upload(
        content: bytes,
        key: str,
        bucket: str,
        content_type: str = "application/json",
    ) -> None:
        del bucket, content_type
        uploaded[key] = content

    async def _fake_ensure_bucket(bucket: str) -> None:
        del bucket

    inputs = NormalizeTriggerInputsActivityInputs(
        input_schema={
            "name": ExpectedField(type="str"),
            "padding": ExpectedField(type="str", default="x" * 64),
        },
        trigger_inputs=InlineObject(data={"name": "grows"}),
        key="ws/exec/trigger.json",
    )

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        patch(
            "tracecat.dsl.action.serialize_object", wraps=serialize_object
        ) as action_serialize_spy,
        patch(
            "tracecat.storage.backends.s3.serialize_object", wraps=serialize_object
        ) as s3_serialize_spy,
        patch(
            "tracecat.storage.backends.s3.blob.upload_file", side_effect=_fake_upload
        ),
        patch(
            "tracecat.storage.backends.s3.blob.ensure_bucket_exists_once",
            side_effect=_fake_ensure_bucket,
        ),
    ):
        result = DSLActivities.normalize_trigger_inputs_activity(inputs)

    assert isinstance(result, ExternalObject)
    assert result.ref.key in uploaded
    assert action_serialize_spy.call_count == 1
    assert s3_serialize_spy.call_count == 0


def _make_external_object(payload: dict[str, Any]) -> tuple[ExternalObject, bytes]:
    raw = serialize_object(payload)
    digest = compute_sha256(raw)
    ext = ExternalObject(
        ref=ObjectRef(
            bucket="test-bucket",
            key=f"ws/exec/trigger.{digest}.json",
            size_bytes=len(raw),
            sha256=digest,
        ),
        typename="dict",
    )
    return ext, raw


def test_normalize_activity_unchanged_external_object_short_circuits_upload() -> None:
    payload = {
        "name": "already-normalized",
        "count": 42,
        "flag": True,
        "blob": "x" * 64,
    }
    ext, raw = _make_external_object(payload)
    storage = S3ObjectStorage(bucket="test-bucket", threshold_bytes=32)

    async def _fake_download(key: str, bucket: str) -> bytes:
        assert key == ext.ref.key
        assert bucket == "test-bucket"
        return raw

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        patch("tracecat.storage.utils.blob.download_file", side_effect=_fake_download),
        patch(
            "tracecat.storage.backends.s3.blob.upload_file",
            side_effect=AssertionError("unchanged ExternalObject must not upload"),
        ),
    ):
        result = DSLActivities.normalize_trigger_inputs_activity(
            NormalizeTriggerInputsActivityInputs(
                input_schema={
                    "name": ExpectedField(type="str"),
                    "count": ExpectedField(type="int", default=1),
                    "flag": ExpectedField(type="bool", default=False),
                    "blob": ExpectedField(type="str"),
                },
                trigger_inputs=ext,
                key="ws/exec/trigger.json",
            )
        )

    assert result is ext


@pytest.mark.parametrize(
    ("payload", "input_schema", "expected_field", "expected_value"),
    [
        (
            {"name": "needs-default", "blob": "x" * 64},
            {
                "name": ExpectedField(type="str"),
                "count": ExpectedField(type="int", default=9),
                "blob": ExpectedField(type="str"),
            },
            "count",
            9,
        ),
        (
            # Python considers 1 == True, but JSON types differ so upload is required.
            {"flag": 1, "blob": "x" * 64},
            {
                "flag": ExpectedField(type="bool"),
                "blob": ExpectedField(type="str"),
            },
            "flag",
            True,
        ),
        (
            # Python considers 1 == 1.0, but JSON float coercion changed the type.
            {"ratio": 1, "blob": "x" * 64},
            {
                "ratio": ExpectedField(type="float"),
                "blob": ExpectedField(type="str"),
            },
            "ratio",
            1.0,
        ),
    ],
)
def test_normalize_activity_changed_external_object_uploads_new_blob(
    payload: dict[str, Any],
    input_schema: dict[str, ExpectedField],
    expected_field: str,
    expected_value: Any,
) -> None:
    ext, raw = _make_external_object(payload)
    storage = S3ObjectStorage(bucket="test-bucket", threshold_bytes=32)
    uploaded: dict[str, bytes] = {}

    async def _fake_download(key: str, bucket: str) -> bytes:
        del key, bucket
        return raw

    async def _fake_upload(
        content: bytes,
        key: str,
        bucket: str,
        content_type: str = "application/json",
    ) -> None:
        del bucket, content_type
        uploaded[key] = content

    async def _fake_ensure_bucket(bucket: str) -> None:
        del bucket

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        patch("tracecat.storage.utils.blob.download_file", side_effect=_fake_download),
        patch(
            "tracecat.storage.backends.s3.blob.upload_file", side_effect=_fake_upload
        ),
        patch(
            "tracecat.storage.backends.s3.blob.ensure_bucket_exists_once",
            side_effect=_fake_ensure_bucket,
        ),
    ):
        result = DSLActivities.normalize_trigger_inputs_activity(
            NormalizeTriggerInputsActivityInputs(
                input_schema=input_schema,
                trigger_inputs=ext,
                key="ws/exec/trigger.json",
            )
        )

    assert isinstance(result, ExternalObject)
    assert result is not ext
    assert result.ref.key in uploaded
    assert result.ref.sha256 != ext.ref.sha256
    stored_payload = orjson.loads(uploaded[result.ref.key])
    assert stored_payload[expected_field] == expected_value
    assert type(stored_payload[expected_field]) is type(expected_value)
